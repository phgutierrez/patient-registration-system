"""Leitura somente leitura das cirurgias de ortopedia no Access (Ocorrencias_SS).

Tabelas e colunas são constantes (nunca vêm de entrada do usuário) e a estrutura é
validada em tempo de execução por ``SELECT * ... WHERE 1=0``. A conexão, a
configuração e a classificação de erros são as de ``AccessPatientService``.
"""
from __future__ import annotations

import calendar as _calendar
import gzip
import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from src.services.access_local_copy import LocalCopyManager
from src.services.access_patient_service import (
    AccessConfig, AccessLookupError, access_patient_service,
)

logger = logging.getLogger(__name__)

SURGERY_TABLE = 'Ocorrencias_SS'
PROCEDURES_TABLE = 'tb_procedimentos_BC'
SUSPENSIONS_TABLE = 'tb_registro_bC'  # registro do bloco: cirurgias realizadas e canceladas
DEFAULT_REFRESH_MINUTES = 15  # snapshot mais velho que isto é servido e relido em segundo plano
ERROR_COOLDOWN = 30  # sem dados carregados: após erro, não tenta de novo antes disso
MAX_JOB_SECONDS = 600  # limite entre etapas de uma carga
STUCK_AFTER_SECONDS = 900  # carga "presa" é descartada
DEFAULT_HISTORY_MONTHS = 12
RANGE_CHUNK_MONTHS = 6  # ao voltar no tempo, carrega blocos de 6 meses
MAX_ROWS = 20000
FETCH_BATCH = 500
PROCEDURE_CAP = 100000  # tabela de referência: lida inteira (só código e nome)
PROCEDURE_TTL = 24 * 3600
REPORT_ROW_LIMIT = 3000
STORE_FILENAME = 'cirurgias-leitura.json.gz'  # última leitura, para abrir sem esperar o Access
STORE_FORMAT = 1
MIN_VALID_YEAR = 1950  # datas "zero" do Access (1899/1900) são tratadas como inválidas

STATUS_NO_ANSWER, STATUS_CANCELED, STATUS_DONE, STATUS_UNKNOWN = 'sem_resposta', 'cancelada', 'realizada', 'desconhecido'
STATUS_LABELS = {
    STATUS_NO_ANSWER: 'Sem resposta do bloco',
    STATUS_CANCELED: 'Cancelada',
    STATUS_DONE: 'Realizada',
    STATUS_UNKNOWN: 'Status desconhecido',
}
_STATUS_BY_CODE = {0: STATUS_CANCELED, 1: STATUS_DONE}  # nulo = sem resposta do bloco

LINK_CONFIRMED, LINK_MISSING, LINK_AMBIGUOUS, LINK_UNAVAILABLE = 'confirmado', 'nao_localizado', 'ambiguo', 'indisponivel'
LINK_DIVERGENT = 'divergente'
LINK_LABELS = {
    LINK_MISSING: 'Motivo não localizado',
    LINK_DIVERGENT: 'Divergência: o registro do bloco indica cirurgia realizada',
    LINK_AMBIGUOUS: 'Vínculo ambíguo: mais de uma suspensão corresponde a esta cirurgia',
    LINK_UNAVAILABLE: 'Motivos indisponíveis (tabela de suspensões não pôde ser lida)',
}
NO_GROUP_LABEL = 'Sem grupo informado'

SURGERY_ALIASES = {
    'prontuario': ('prontuario',),
    'nome': ('nome do paciente', 'nome_paciente', 'nome paciente', 'nome', 'paciente'),
    'cadastro': ('dt_atend_cons',),
    'medico': ('nome_medico_cons',),
    'especialidade': ('especialidade_cons',),
    'procedimento': ('procedimento_cir',),
    'programada': ('dt_prov_CIR',),
    'observacoes': ('orientaçao_ss', 'orientacao_ss', 'orientacao ss'),
    'status': ('CIRURGIA_agendada',),
}
SURGERY_REQUIRED = ('prontuario', 'nome', 'especialidade', 'programada', 'status')

# tb_procedimentos_BC: colunas reais cod_proced e PROCEDIMENTO (as demais são reserva).
PROCEDURE_CODE_ALIASES = ('cod_proced', 'codigo_sus', 'cod_sus', 'codigo', 'cod', 'co_procedimento')
PROCEDURE_NAME_ALIASES = ('PROCEDIMENTO', 'nome_procedimento', 'no_procedimento', 'nome', 'descricao')

# Nomes reais das colunas de tb_registro_bC (chave interna → coluna no Access).
# Obs.: Mot_Cancelam é o grupo (MOTIVO) e Obs_Cancelam o motivo específico.
SUSPENSION_ALIASES = {
    'nome': ('Nome_Paciente',),
    'especialidade': ('Especialidade',),
    'data': ('Data_da_Cirurgia',),
    'motivo': ('Mot_Cancelam',),
    'descricao': ('Obs_Cancelam',),
    'situacao': ('Situaçao',),  # opcional: CANCELADA, REALIZADA ou nulo
}
SUSPENSION_REQUIRED = ('nome', 'especialidade', 'data', 'motivo')


# ---------------------------------------------------------------- helpers puros

def normalize_text(value) -> str:
    """Sem acentos, caixa baixa, pontuação trocada por espaço e espaços colapsados."""
    text = unicodedata.normalize('NFKD', str(value if value is not None else ''))
    text = ''.join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text).split())


def _column_key(name) -> str:
    return normalize_text(name).replace(' ', '')


def is_orthopedics(value) -> bool:
    return 'ortoped' in normalize_text(value)


def parse_date(value) -> date | None:
    """Converte valores do Access/strings em ``date``; nulo, inválido ou "zero" → None."""
    if value is None:
        return None
    result = None
    if isinstance(value, datetime):
        result = value.date()
    elif isinstance(value, date):
        result = value
    else:
        raw = str(value).strip()
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d', '%d/%m/%Y %H:%M:%S', '%d/%m/%Y %H:%M', '%d/%m/%Y'):
            try:
                result = datetime.strptime(raw[:19], fmt).date()
                break
            except ValueError:
                continue
    if result is None or result.year < MIN_VALID_YEAR:
        return None
    return result


def classify_status(value) -> tuple[str, str]:
    """(status, valor_bruto): 0 cancelada, 1 realizada, nulo sem resposta do bloco.

    Qualquer outro valor (inclusive texto, decimais e booleanos) é desconhecido.
    """
    raw = '' if value is None else str(value).strip()
    if value is None or not raw:
        return STATUS_NO_ANSWER, ''
    if isinstance(value, bool):
        return STATUS_UNKNOWN, raw
    try:
        number = float(raw.replace(',', '.'))
    except ValueError:
        return STATUS_UNKNOWN, raw
    if number != number or number in (float('inf'), float('-inf')) or number != int(number):
        return STATUS_UNKNOWN, raw
    return _STATUS_BY_CODE.get(int(number), STATUS_UNKNOWN), str(int(number))


def _clean_id(value) -> str:
    text = str(value if value is not None else '').strip()
    return text[:-2] if text.endswith('.0') and text[:-2].isdigit() else text


def _text(value) -> str:
    return str(value if value is not None else '').strip()


def _code_key(value) -> str:
    """Chave de comparação de códigos de procedimento.

    Códigos numéricos comparam só os dígitos, sem zeros à esquerda: a mesma coluna
    pode ser texto em uma tabela ("0408060190") e número na outra (408060190).
    """
    text = _clean_id(value)
    if re.fullmatch(r'[\d\s.\-/]+', text) and any(ch.isdigit() for ch in text):
        return re.sub(r'\D', '', text).lstrip('0') or '0'
    return _column_key(text)


@dataclass(frozen=True)
class SuspensionLink:
    estado: str
    grupo: str = ''
    descricao: str = ''
    candidatas: int = 0

    @property
    def label(self) -> str:
        return LINK_LABELS.get(self.estado, '')


@dataclass(frozen=True)
class SurgeryRow:
    prontuario: str
    paciente: str
    cadastro: date | None
    medico: str
    especialidade: str
    procedimento_codigo: str
    procedimento_nome: str  # '' quando não localizado
    programada: date | None
    observacoes: str
    status: str
    status_bruto: str
    vinculo: SuspensionLink | None = None

    @property
    def status_label(self) -> str:
        if self.status == STATUS_UNKNOWN:
            return f'Status desconhecido ({self.status_bruto or "vazio"})'
        return STATUS_LABELS[self.status]

    @property
    def sem_data(self) -> bool:
        return self.programada is None


@dataclass(frozen=True)
class SurgerySnapshot:
    rows: tuple[SurgeryRow, ...]
    warnings: tuple[str, ...]
    synced_at: datetime
    covered_from: date | None = None  # primeira data programada carregada
    undated_since: date | None = None  # sem data: só cadastros a partir daqui
    origin: str = 'rede'  # 'rede' ou 'cópia local'
    version: int = 0  # muda a cada nova montagem; a tela usa para avisar que há dados novos
    timings: str = ''  # duração da última carga completa, para diagnosticar lentidão


def link_suspensions(rows: list[SurgeryRow], suspensions: list[dict] | None) -> list[SurgeryRow]:
    """Associa cancelamentos de tb_registro_bC (Nome_Paciente + Especialidade + Data_da_Cirurgia normalizados).

    ``suspensions=None`` indica tabela indisponível. Mais de uma correspondência é
    ambígua: nenhum motivo é confirmado.
    """
    index: dict[tuple, list[dict]] = defaultdict(list)
    done_index: set[tuple] = set()
    for item in suspensions or ():
        if item['data'] is None or not item['nome'] or not item['especialidade']:
            continue
        key = (item['nome'], item['especialidade'], item['data'])
        if item.get('tipo', 'cancelada') == 'realizada':
            done_index.add(key)
        else:
            index[key].append(item)
    linked = []
    for row in rows:
        if row.status != STATUS_CANCELED:
            linked.append(row)
            continue
        if suspensions is None:
            link = SuspensionLink(LINK_UNAVAILABLE)
        else:
            key = (normalize_text(row.paciente), normalize_text(row.especialidade), row.programada)
            matches = index.get(key, []) if row.programada else []
            if not matches:
                diverges = bool(row.programada) and key in done_index
                link = SuspensionLink(LINK_DIVERGENT if diverges else LINK_MISSING)
            elif len(matches) > 1:
                link = SuspensionLink(LINK_AMBIGUOUS, candidatas=len(matches))
            else:
                link = SuspensionLink(LINK_CONFIRMED, matches[0]['motivo'], matches[0]['descricao'], 1)
        linked.append(replace(row, vinculo=link))
    return linked


def registry_kind(situacao, motivo, descricao) -> str:
    """Classifica uma linha de tb_registro_bC: 'cancelada', 'realizada' ou '' (ignorar).

    ``Situaçao`` é a fonte principal. Quando está vazia ou desconhecida, a linha só
    é tratada como cancelamento se tiver motivo ou observação de cancelamento.
    """
    situation = normalize_text(situacao)
    if situation.startswith('cancel'):
        return 'cancelada'
    if situation.startswith('realiz'):
        return 'realizada'
    return 'cancelada' if (_text(motivo) or _text(descricao)) else ''


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())  # segunda-feira


def period_bounds(view: str, anchor: date) -> tuple[date, date]:
    """Primeiro e último dia (inclusive) do período. Semana: segunda a domingo."""
    if view == 'week':
        start = week_start(anchor)
        return start, start + timedelta(days=6)
    last = _calendar.monthrange(anchor.year, anchor.month)[1]
    return anchor.replace(day=1), anchor.replace(day=last)


def shift_anchor(view: str, anchor: date, direction: int) -> date:
    if view == 'week':
        return anchor + timedelta(days=7 * direction)
    year, month = divmod(anchor.year * 12 + anchor.month - 1 + direction, 12)
    return date(year, month + 1, 1)


def rows_in_period(rows, start: date, end: date) -> list[SurgeryRow]:
    selected = [r for r in rows if r.programada is not None and start <= r.programada <= end]
    selected.sort(key=lambda r: (r.programada, normalize_text(r.paciente)))
    return selected


def count_by_status(rows) -> dict[str, int]:
    counts = {STATUS_NO_ANSWER: 0, STATUS_CANCELED: 0, STATUS_DONE: 0, STATUS_UNKNOWN: 0}
    for row in rows:
        counts[row.status] += 1
    counts['total'] = sum(counts.values())
    return counts


def build_calendar(view: str, anchor: date, rows, today: date) -> dict[str, Any]:
    """Grade do calendário (semanas começando na segunda) com as cirurgias por dia."""
    start, end = period_bounds(view, anchor)
    by_day: dict[date, list[SurgeryRow]] = defaultdict(list)
    for row in rows_in_period(rows, start, end):
        by_day[row.programada].append(row)
    grid_end = week_start(end) + timedelta(days=6)
    weeks, day = [], week_start(start)
    while day <= grid_end:
        week = []
        for _ in range(7):
            day_rows = by_day.get(day, [])
            week.append({
                'date': day,
                'in_period': start <= day <= end,
                'is_today': day == today,
                'rows': day_rows,
                'counts': count_by_status(day_rows),
            })
            day += timedelta(days=1)
        weeks.append(week)
    return {'view': view, 'start': start, 'end': end, 'weeks': weeks}


def suspension_summary(rows) -> dict[str, Any]:
    """Resumo por motivo (Mot_Cancelam) das cirurgias canceladas do período (já filtradas)."""
    groups: dict[str, dict] = {}
    summary = {'total': 0, 'ambiguous': 0, 'missing': 0, 'unavailable': 0, 'divergent': 0}
    for row in rows:
        if row.status != STATUS_CANCELED:
            continue
        summary['total'] += 1
        link = row.vinculo
        if link is None or link.estado == LINK_MISSING:
            summary['missing'] += 1
        elif link.estado == LINK_AMBIGUOUS:
            summary['ambiguous'] += 1
        elif link.estado == LINK_UNAVAILABLE:
            summary['unavailable'] += 1
        elif link.estado == LINK_DIVERGENT:
            summary['divergent'] += 1
        else:
            label = link.grupo.strip() or NO_GROUP_LABEL
            group = groups.setdefault(normalize_text(label), {'grupo': label, 'cases': []})
            group['cases'].append(row)
    ordered = sorted(groups.values(), key=lambda g: (-len(g['cases']), normalize_text(g['grupo'])))
    for group in ordered:
        group['count'] = len(group['cases'])
    summary['groups'] = ordered
    return summary


def filter_list(rows, status: str = '', query: str = '') -> list[SurgeryRow]:
    needle = normalize_text(query)
    result = []
    for row in rows:
        if status and row.status != status:
            continue
        if needle and needle not in normalize_text(row.paciente) and needle not in normalize_text(row.prontuario):
            continue
        result.append(row)
    return result


# ------------------------------------------------------------------ relatórios

EMPTY_KEY = '-'  # médico, procedimento ou motivo não informado


def doctor_key(row: SurgeryRow) -> str:
    return normalize_text(row.medico) or EMPTY_KEY


def procedure_key(row: SurgeryRow) -> str:
    return _code_key(row.procedimento_codigo) or EMPTY_KEY


def reason_key(row: SurgeryRow) -> str | None:
    """Motivo confirmado do cancelamento; ``None`` quando não há motivo confirmado."""
    link = row.vinculo
    if row.status != STATUS_CANCELED or link is None or link.estado != LINK_CONFIRMED:
        return None
    return normalize_text(link.grupo) or EMPTY_KEY


def report_facets(rows) -> dict[str, list[tuple[str, str]]]:
    """Opções (chave, rótulo) dos filtros do relatório, em ordem alfabética."""
    doctors: dict[str, SurgeryRow] = {}
    procedures: dict[tuple, SurgeryRow] = {}
    reasons: dict[str, SurgeryRow] = {}
    for row in rows:  # primeiro os valores distintos: normalizar cada linha seria lento
        doctors.setdefault(row.medico, row)
        procedures.setdefault((row.procedimento_codigo, row.procedimento_nome), row)
        if row.vinculo is not None and row.vinculo.estado == LINK_CONFIRMED:
            reasons.setdefault(row.vinculo.grupo, row)

    def options(samples, key_of, label_of):
        found: dict[str, str] = {}
        for row in samples.values():
            found.setdefault(key_of(row), label_of(row))
        return sorted(found.items(), key=lambda item: (item[0] == EMPTY_KEY, normalize_text(item[1])))

    return {
        'medico': options(doctors, doctor_key, lambda r: r.medico or 'Médico não informado'),
        'proc': options(procedures, procedure_key, lambda r: (
            f'{r.procedimento_nome or "Procedimento não localizado"} ({r.procedimento_codigo})'
            if r.procedimento_codigo else 'Procedimento não informado')),
        'motivo': options(reasons, lambda r: normalize_text(r.vinculo.grupo) or EMPTY_KEY,
                          lambda r: r.vinculo.grupo.strip() or NO_GROUP_LABEL),
    }


def filter_report(rows, doctors=(), procedures=(), reasons=()) -> list[SurgeryRow]:
    """Dentro de cada filtro vale qualquer item marcado; os filtros se somam entre si."""
    return [
        row for row in rows
        if (not doctors or doctor_key(row) in doctors)
        and (not procedures or procedure_key(row) in procedures)
        and (not reasons or reason_key(row) in reasons)
    ]


def _tally(rows, key_of, label_of) -> list[dict]:
    groups: dict[str, dict] = {}
    for row in rows:
        group = groups.setdefault(key_of(row), {'label': label_of(row), 'rows': []})
        group['rows'].append(row)
    result = [{'label': g['label'], 'counts': count_by_status(g['rows']), 'sample': g['rows'][0]}
              for g in groups.values()]
    result.sort(key=lambda g: (-g['counts']['total'], normalize_text(g['label'])))
    return result


def synthetic_report(rows) -> dict[str, Any]:
    """Totais agregados, sem identificação de pacientes."""
    rows = list(rows)
    return {
        'counts': count_by_status(rows),
        'by_doctor': _tally(rows, lambda r: normalize_text(r.medico),
                            lambda r: r.medico or 'Médico não informado'),
        'by_procedure': _tally(
            rows, lambda r: _code_key(r.procedimento_codigo),
            lambda r: r.procedimento_nome or ('Procedimento não localizado' if r.procedimento_codigo
                                              else 'Procedimento não informado')),
        'reasons': suspension_summary(rows),
    }


def detailed_report(rows, limit: int | None = None) -> dict[str, Any]:
    """Cirurgias agrupadas por data programada; ``rows`` já ordenadas por ``rows_in_period``."""
    limit = REPORT_ROW_LIMIT if limit is None else limit
    rows = list(rows)
    by_day: dict[date, list[SurgeryRow]] = defaultdict(list)
    for row in rows:
        by_day[row.programada].append(row)
    days, shown = [], 0
    for day in sorted(by_day):
        if shown >= limit:
            break
        visible = by_day[day][:limit - shown]
        shown += len(visible)
        days.append({'date': day, 'rows': visible, 'counts': count_by_status(by_day[day])})
    return {'days': days, 'counts': count_by_status(rows), 'total': len(rows), 'shown': shown}


# ------------------------------------------------------------------ carregador

def add_months(day: date, months: int) -> date:
    """Primeiro dia do mês ``months`` meses a partir de ``day``."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, 1)


def _as_datetime(day: date) -> datetime:
    return datetime(day.year, day.month, day.day)


@dataclass(frozen=True)
class ViewState:
    """Estado devolvido imediatamente às rotas (nunca espera o Access)."""
    status: str  # 'loading' | 'ready' | 'error'
    snapshot: SurgerySnapshot | None = None
    phase: str = ''
    elapsed: float = 0.0
    reason: str = ''
    error: dict | None = None
    refreshing: bool = False
    age: float | None = None
    loading_range: bool = False


class AccessSurgeryService:
    """Mantém um snapshot em memória das cirurgias de ortopedia.

    As leituras do Access acontecem **em uma thread de segundo plano** (uma por
    vez), com conexão própria somente leitura e consultas filtradas por período.
    As rotas só consultam ``get_view``, que responde na hora.
    """

    def __init__(self, patient_service=None, clock=time.monotonic, background: bool = True,
                 copy_manager=None, history_months: int | None = None,
                 refresh_minutes: float | None = None):
        self._patients = patient_service or access_patient_service
        self.clock = clock
        self.background = background
        self._copy_manager = copy_manager
        self._history_months = history_months
        self._refresh_minutes = refresh_minutes
        self._store_path: Path | None = None
        self._version = 0  # não reinicia com a configuração
        self._lock = threading.RLock()
        self._reset_state()

    # -- estado -------------------------------------------------------------

    def _reset_state(self) -> None:
        self._generation = getattr(self, '_generation', 0) + 1
        self._proc_cache: tuple[dict[str, str], float] | None = None
        self._signature = None
        self._status = 'idle'
        self._phase = ''
        self._reason = ''
        self._started_at = 0.0
        self._error: dict | None = None
        self._error_at = 0.0
        self._loaded_at: float | None = None
        self._base_rows: list[SurgeryRow] = []
        self._registry: list[dict] | None = []
        self._warnings: tuple[str, ...] = ()
        self._covered_from: date | None = None
        self._undated_since: date | None = None
        self._origin = 'rede'
        self._synced_at: datetime | None = None
        self._snapshot: SurgerySnapshot | None = None
        self._loading_range = False
        self._progress_at = 0.0
        self._timings = ''
        self._restore_tried = False

    def invalidate(self) -> None:
        with self._lock:
            self._reset_state()

    def configure(self, cache_dir) -> None:
        """Define a pasta da cópia local (``instance/access_cache``)."""
        with self._lock:
            if self._copy_manager is None and cache_dir:
                self._copy_manager = LocalCopyManager(cache_dir)
            if cache_dir:
                self._store_path = Path(cache_dir) / STORE_FILENAME

    # -- última leitura em disco ----------------------------------------------

    @staticmethod
    def _store_key(config: AccessConfig) -> str:
        return hashlib.sha256(repr(config.signature).encode('utf-8')).hexdigest()

    def _save_store(self, config: AccessConfig, rows, registry, warnings, origin,
                    covered_from: date, undated_since: date | None, synced_at: datetime, timings: str) -> None:
        """Guarda a janela recente. Falhar aqui não afeta a tela."""
        path = self._store_path
        if path is None:
            return
        temporary = path.with_suffix('.tmp')
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                'format': STORE_FORMAT, 'config': self._store_key(config),
                'rows': [asdict(row) for row in rows], 'registry': registry,
                'warnings': list(warnings), 'origin': origin, 'covered_from': covered_from,
                'undated_since': undated_since, 'synced_at': synced_at, 'timings': timings,
            }
            with gzip.open(temporary, 'wt', encoding='utf-8', compresslevel=3) as handle:
                json.dump(data, handle, ensure_ascii=False, default=lambda value: value.isoformat())
            os.replace(temporary, path)
        except Exception as exc:
            logger.warning('Não foi possível guardar a última leitura de cirurgias (%s).', type(exc).__name__)
            temporary.unlink(missing_ok=True)

    def _restore_store(self, config: AccessConfig) -> None:
        """Recupera a última leitura desta mesma configuração do Access, se houver."""
        self._restore_tried = True
        if self._store_path is None or not self._store_path.is_file():
            return

        def day(value):
            return date.fromisoformat(value) if value else None

        try:
            with gzip.open(self._store_path, 'rt', encoding='utf-8') as handle:
                data = json.load(handle)
            if data['format'] != STORE_FORMAT or data['config'] != self._store_key(config):
                return
            rows = [SurgeryRow(**{**item, 'cadastro': day(item['cadastro']), 'programada': day(item['programada']),
                                  'vinculo': None}) for item in data['rows']]
            registry = data['registry']
            if registry is not None:
                registry = [{**item, 'data': day(item['data'])} for item in registry]
            synced_at = datetime.fromisoformat(data['synced_at'])
            covered, undated = day(data['covered_from']), day(data['undated_since'])
            warnings, origin, timings = tuple(data['warnings']), data['origin'], data['timings']
        except Exception as exc:  # arquivo de outra versão ou danificado: segue a carga normal
            logger.warning('Última leitura de cirurgias ignorada (%s).', type(exc).__name__)
            return
        self._base_rows, self._registry, self._warnings = rows, registry, warnings
        self._origin, self._covered_from, self._undated_since = origin, covered, undated
        self._timings = timings
        self._assemble(synced_at)
        self._status = 'ready'
        # Idade real da leitura; relógio adiantado/atrasado conta como leitura vencida.
        age = (datetime.now() - synced_at).total_seconds()
        self._loaded_at = self.clock() - (age if age >= 0 else self._refresh_after() + 1)

    def _history(self) -> int:
        if self._history_months is not None:
            return self._history_months
        try:
            return max(1, int(os.environ.get('SURGERY_HISTORY_MONTHS', DEFAULT_HISTORY_MONTHS)))
        except ValueError:
            return DEFAULT_HISTORY_MONTHS

    def _refresh_after(self) -> float:
        minutes = self._refresh_minutes
        if minutes is None:
            try:
                minutes = float(os.environ.get('SURGERY_REFRESH_MINUTES', DEFAULT_REFRESH_MINUTES))
            except ValueError:
                minutes = DEFAULT_REFRESH_MINUTES
        return max(1.0, minutes) * 60

    def _cooling(self, now: float) -> bool:
        """Após erro: espera curta sem dados; com dados na tela, espera o intervalo normal."""
        if self._status != 'error':
            return False
        wait = ERROR_COOLDOWN if self._snapshot is None else self._refresh_after()
        return now - self._error_at < wait

    def _check_signature(self, config: AccessConfig) -> None:
        if self._signature != config.signature:
            self._reset_state()
            self._signature = config.signature

    def _view(self) -> ViewState:
        now = self.clock()
        age = None if self._loaded_at is None else now - self._loaded_at
        if self._status == 'loading':
            return ViewState('loading', self._snapshot, self._phase, now - self._started_at, self._reason,
                             refreshing=self._snapshot is not None, age=age, loading_range=self._loading_range)
        if self._snapshot is not None:
            failed = self._error if self._status == 'error' else None
            return ViewState('ready', self._snapshot, age=age, error=failed)
        if self._status == 'error':
            return ViewState('error', error=self._error, reason=self._reason)
        return ViewState('loading', phase='Iniciando', reason=self._reason)

    # -- API usada pelas rotas ----------------------------------------------

    def get_view(self, config: AccessConfig, today: date | None = None) -> ViewState:
        """Estado atual. Inicia a carga inicial ou a atualização em segundo plano se preciso."""
        with self._lock:
            self._check_signature(config)
            now = self.clock()
            if self._status == 'loading' and now - self._progress_at > STUCK_AFTER_SECONDS:
                self._generation += 1  # o resultado da thread presa será descartado
                self._fail(self._generation, AccessLookupError(
                    'ACCESS_TIMEOUT', 'A leitura do banco do CPAM demorou demais e foi interrompida.',
                    'Verifique a rede e o tamanho do banco; use "Tentar novamente".', 504))
            if self._status != 'loading':
                if self._snapshot is None and not self._restore_tried:
                    self._restore_store(config)
                cooling = self._cooling(now)
                if self._snapshot is None and not cooling:
                    self._start_full(config, today or date.today(), 'Carga inicial')
                elif (self._snapshot is not None and self._loaded_at is not None
                      and now - self._loaded_at > self._refresh_after() and not cooling):
                    self._start_full(config, today or date.today(), 'Atualização', keep_older=True)
            return self._view()

    def refresh(self, config: AccessConfig, today: date | None = None) -> ViewState:
        """Atualização pedida pelo usuário (ignora o intervalo de espera após erro)."""
        with self._lock:
            self._check_signature(config)
            if self._status != 'loading':
                self._proc_cache = None  # pedido do usuário relê também os nomes de procedimentos
                self._start_full(config, today or date.today(), 'Atualização manual', force_copy=True)
            return self._view()

    def ensure_range(self, config: AccessConfig, start: date, force: bool = False) -> ViewState:
        """Garante que ``start`` esteja carregado; busca períodos anteriores em segundo plano.

        Depois de uma falha, só tenta de novo passados ``ERROR_COOLDOWN`` segundos
        (ou com ``force``, a pedido do usuário).
        """
        with self._lock:
            self._check_signature(config)
            covered = self._covered_from
            failed_now = self._status == 'error' and self.clock() - self._error_at < ERROR_COOLDOWN
            if (self._status != 'loading' and self._snapshot is not None and covered is not None
                    and start < covered and (force or not failed_now)):
                new_from = add_months(start, -(RANGE_CHUNK_MONTHS - 1))
                self._start_range(config, new_from, covered)
            return self._view()

    def is_covered(self, day: date) -> bool:
        with self._lock:
            return self._covered_from is not None and day >= self._covered_from

    # -- disparo das threads -------------------------------------------------

    def _begin(self, reason: str, phase: str) -> int:
        self._status, self._reason, self._phase = 'loading', reason, phase
        self._started_at = self._progress_at = self.clock()
        self._error = None
        return self._generation

    def _start_full(self, config: AccessConfig, today: date, reason: str, force_copy: bool = False,
                    keep_older: bool = False) -> None:
        generation = self._begin(reason, 'Preparando')
        self._loading_range = False
        window_start = add_months(today, -self._history())
        self._spawn(lambda: self._run_job(config, generation, window_start, None, True, force_copy, keep_older))

    def _start_range(self, config: AccessConfig, start: date, end: date) -> None:
        generation = self._begin('Período anterior', 'Preparando')
        self._loading_range = True
        self._spawn(lambda: self._run_job(config, generation, start, end, False, False, False))

    def _spawn(self, target) -> None:
        if not self.background:
            target()
            return
        thread = threading.Thread(target=target, name='surgery-loader', daemon=True)
        thread.start()

    def _set_phase(self, generation: int, phase: str) -> None:
        with self._lock:
            if generation == self._generation:
                self._phase = phase
                self._progress_at = self.clock()

    # -- execução da carga (thread própria) -----------------------------------

    def _run_job(self, config, generation, start, end, full: bool, force_copy: bool, keep_older: bool) -> None:
        began = self.clock()
        try:
            result = self._read_range(config, generation, start, end, full, force_copy, began)
        except AccessLookupError as exc:
            self._fail(generation, exc)
            return
        except ValueError:
            self._fail(generation, AccessLookupError(
                'ACCESS_CONFIG_INVALID', 'A configuração do banco Access é inválida.',
                'Revise o banco Access nas Configurações.', 503))
            return
        except Exception as exc:  # defesa final: a tela nunca deve ficar presa em "carregando"
            logger.exception('Falha inesperada ao carregar cirurgias (%s).', type(exc).__name__)
            self._fail(generation, AccessLookupError(
                'SURGERY_LOAD_FAILED', 'Não foi possível carregar as cirurgias.',
                'Tente novamente; se persistir, consulte o log do sistema.', 500))
            return
        with self._lock:
            if generation != self._generation:
                return  # resultado descartado (config mudou ou carga travada anterior)
            raw_rows, registry, registry_ok, warnings, origin, undated_since, timings = result
            if full:
                self._timings = timings
                base, linked = list(raw_rows), (registry if registry_ok else None)
                covered = start
                # Atualização automática: mantém períodos antigos que o usuário já carregou,
                # para a tela não voltar a "carregando" enquanto ele os consulta.
                if keep_older and self._covered_from is not None and self._covered_from < start:
                    base = [r for r in self._base_rows if r.programada and r.programada < start] + base
                    if linked is not None and self._registry is not None:
                        linked = [i for i in self._registry if i['data'] and i['data'] < start] + linked
                    covered = self._covered_from
                self._base_rows, self._registry = base, linked
                self._covered_from, self._undated_since = covered, undated_since
            else:
                self._base_rows = list(raw_rows) + self._base_rows
                if registry_ok and self._registry is not None:
                    self._registry = registry + self._registry
                elif not registry_ok:
                    self._registry = None
                self._covered_from = start
            self._warnings = tuple(dict.fromkeys(warnings))
            self._origin = origin
            self._assemble()
            self._status, self._phase, self._loading_range = 'ready', '', False
            self._loaded_at = self.clock()
            logger.info('Cirurgias carregadas (%s): %d linhas em %.1f s', 'completa' if full else 'período',
                        len(self._base_rows), self.clock() - began)
            synced_at = self._synced_at
        if full:  # só a janela recém-lida: períodos antigos não devem envelhecer no disco
            self._save_store(config, raw_rows, registry if registry_ok else None, dict.fromkeys(warnings),
                             origin, start, undated_since, synced_at, timings)

    def _fail(self, generation: int, exc: AccessLookupError) -> None:
        with self._lock:
            if generation != self._generation:
                return
            logger.warning('Carga de cirurgias falhou: %s', exc.code)
            self._status, self._phase, self._loading_range = 'error', '', False
            self._error = {'message': exc.message, 'hint': exc.hint, 'code': exc.code}
            self._error_at = self.clock()

    def _assemble(self, synced_at: datetime | None = None) -> None:
        rows = link_suspensions(list(self._base_rows), self._registry)
        self._synced_at = synced_at or datetime.now()
        self._version += 1
        self._snapshot = SurgerySnapshot(
            tuple(rows), self._warnings, self._synced_at, self._covered_from, self._undated_since,
            self._origin, self._version, self._timings)

    def _deadline(self, began: float) -> None:
        if self.clock() - began > MAX_JOB_SECONDS:
            raise AccessLookupError('ACCESS_TIMEOUT', 'A leitura do banco do CPAM demorou demais e foi interrompida.',
                                    'Verifique a rede e o tamanho do banco; use "Tentar novamente".', 504)

    def _read_range(self, config, generation, start: date, end: date | None, full: bool,
                    force_copy: bool, began: float):
        warnings: list[str] = []
        candidates: list[tuple[AccessConfig, str]] = []
        self._set_phase(generation, 'Copiando banco para o disco local')
        manager = self._copy_manager
        copy_text = ''
        if manager is not None:
            local, note, info = manager.prepare(config, force=force_copy, progress=lambda done, total: self._set_phase(
                generation, f'Copiando banco para o disco local: {done} de {total} MB'))
            if note:
                warnings.append(note)
            if local is not None:
                if info.get('copied'):
                    logger.info('Cópia local do Access: %.1f MB em %.1f s', info['megabytes'], info['seconds'])
                    copy_text = f'cópia de {info["megabytes"]:.0f} MB em {info["seconds"]:.0f} s, '
                else:
                    copy_text = 'cópia local reaproveitada, '
                candidates.append((local, 'cópia local'))
        candidates.append((config, 'rede'))
        # O limite vale para a leitura: uma cópia demorada não invalida dados bons.
        began = self.clock()
        base_warnings = list(warnings)
        last_error: Exception | None = None
        for index, (candidate, origin) in enumerate(candidates):
            try:
                with self._patients.open_readonly(candidate) as connection:
                    data = self._read_with(connection, generation, start, end, full, warnings, began)
                timings = f'{copy_text if origin != "rede" else "sem cópia local, "}leitura em {self.clock() - began:.0f} s'
                return (*data, warnings, origin, start if full else self._undated_since, timings)
            except Exception as exc:
                last_error = exc
                if index < len(candidates) - 1:
                    logger.warning('Leitura pela cópia local falhou (%s); usando a rede.', type(exc).__name__)
                    warnings[:] = base_warnings + ['Não foi possível ler a cópia local; consulta feita direto pela rede.']
                    base_warnings = list(warnings)
                    continue
                raise
        raise last_error  # pragma: no cover

    # -- consultas -------------------------------------------------------------

    @staticmethod
    def _close(cursor) -> None:
        try:
            cursor.close()
        except Exception:
            pass

    def _describe(self, connection, table: str) -> list[str]:
        cursor = connection.cursor()
        try:
            cursor.execute(f'SELECT * FROM {self._patients._quote(table)} WHERE 1=0')
            return [str(c[0]) for c in (cursor.description or []) if c and c[0]]
        finally:
            self._close(cursor)

    @staticmethod
    def _map_columns(names: list[str], aliases: dict[str, tuple[str, ...]]) -> dict[str, str]:
        by_key = {_column_key(name): name for name in names}
        mapping = {}
        for canonical, options in aliases.items():
            for option in options:
                if _column_key(option) in by_key:
                    mapping[canonical] = by_key[_column_key(option)]
                    break
        return mapping

    def _query(self, connection, table: str, columns: dict[str, str], where: str = '',
               params: tuple = (), cap: int | None = None) -> tuple[list[dict], bool]:
        """SELECT parametrizado, lido em lotes. ``where`` só contém identificadores
        já descobertos no schema (entre colchetes) e literais constantes."""
        cap = MAX_ROWS if cap is None else cap
        quote = self._patients._quote
        selected = list(columns.items())
        sql = f'SELECT {", ".join(quote(real) for _, real in selected)} FROM {quote(table)}'
        if where:
            sql += f' WHERE {where}'
        cursor = connection.cursor()
        try:
            cursor.execute(sql, *params)
            rows: list[dict] = []
            while True:
                batch = cursor.fetchmany(FETCH_BATCH)
                if not batch:
                    return rows, False
                rows.extend({name: raw[i] for i, (name, _) in enumerate(selected)} for raw in batch)
                if len(rows) >= cap:
                    return rows[:cap], True
        finally:
            self._close(cursor)

    def _ortho_filter(self, column: str) -> str:
        # vbTextCompare (1): sem diferenciar caixa. 'ortop' cobre ORTOPEDIA/ORTOPÉDICA.
        return f"InStr(1, {self._patients._quote(column)}, 'ortop', 1) > 0"

    def _read_with(self, connection, generation, start: date, end: date | None, full: bool,
                   warnings: list[str], began: float):
        quote = self._patients._quote
        stage = self.clock()

        def lap(name: str, count: int) -> None:
            now = self.clock()
            logger.info('Cirurgias etapa=%s linhas=%d segundos=%.1f', name, count, now - stage)

        # 1) cirurgias
        self._set_phase(generation, 'Lendo cirurgias')
        try:
            names = self._describe(connection, SURGERY_TABLE)
        except Exception as exc:
            if self._patients._is_missing_table_error(exc):
                raise AccessLookupError(
                    'ACCESS_SURGERY_TABLE_NOT_FOUND', 'A tabela de cirurgias não foi encontrada no banco do CPAM.',
                    'Verifique se o arquivo Access configurado é o correto e contém a tabela Ocorrencias_SS.', 502,
                ) from exc
            raise
        columns = self._map_columns(names, SURGERY_ALIASES)
        missing = [key for key in SURGERY_REQUIRED if key not in columns]
        if missing:
            raise AccessLookupError(
                'ACCESS_SURGERY_COLUMNS_MISSING', 'A tabela de cirurgias não possui as colunas esperadas.',
                'Colunas ausentes (nomes internos): ' + ', '.join(missing) + '.', 502,
            )
        prog, esp = columns['programada'], columns['especialidade']
        where = f'{quote(prog)} >= ?'
        params: list = [_as_datetime(start)]
        if end is not None:
            where += f' AND {quote(prog)} < ?'
            params.append(_as_datetime(end))
        raw_rows, truncated = self._query(connection, SURGERY_TABLE, columns,
                                          f'{where} AND {self._ortho_filter(esp)}', tuple(params))
        if truncated:
            warnings.append(f'Limite de {MAX_ROWS} cirurgias por consulta atingido: reduza o período ou procure a equipe técnica.')
        if full:  # sem data programada: só cadastros recentes (mesma janela do histórico)
            undated_where = f'{quote(prog)} IS NULL AND {self._ortho_filter(esp)}'
            undated_params: tuple = ()
            if 'cadastro' in columns:
                undated_where += f' AND {quote(columns["cadastro"])} >= ?'
                undated_params = (_as_datetime(start),)
            undated, undated_truncated = self._query(connection, SURGERY_TABLE, columns, undated_where, undated_params)
            raw_rows += [raw for raw in undated if raw.get('programada') is None]  # defesa: sem duplicar as já datadas
            if undated_truncated:
                warnings.append(f'Limite de {MAX_ROWS} cirurgias sem data atingido; a lista está incompleta.')
        lap('cirurgias', len(raw_rows))
        self._deadline(began)

        # 2) registro do bloco (opcional)
        self._set_phase(generation, 'Lendo registro do bloco')
        stage = self.clock()
        registry, registry_ok = self._read_registry(connection, start, end, warnings)
        lap('registro_bloco', len(registry))
        self._deadline(began)

        # 3) nomes dos procedimentos (tabela de referência, guardada por 24 h)
        self._set_phase(generation, 'Buscando nomes dos procedimentos')
        stage = self.clock()
        ortho = [raw for raw in raw_rows if is_orthopedics(raw.get('especialidade'))]
        names_by_code = self._read_procedures(connection, warnings) if ortho else {}
        lap('procedimentos', len(names_by_code))

        rows = []
        for raw in ortho:
            status, status_raw = classify_status(raw.get('status'))
            code = _clean_id(raw.get('procedimento'))
            rows.append(SurgeryRow(
                prontuario=_clean_id(raw.get('prontuario')),
                paciente=_text(raw.get('nome')),
                cadastro=parse_date(raw.get('cadastro')),
                medico=_text(raw.get('medico')),
                especialidade=_text(raw.get('especialidade')),
                procedimento_codigo=code,
                procedimento_nome=names_by_code.get(_code_key(code), '') if code else '',
                programada=parse_date(raw.get('programada')),
                observacoes=_text(raw.get('observacoes')),
                status=status,
                status_bruto=status_raw,
            ))
        return rows, registry, registry_ok

    def _read_registry(self, connection, start: date, end: date | None, warnings: list[str]):
        quote = self._patients._quote
        try:
            names = self._describe(connection, SUSPENSIONS_TABLE)
            columns = self._map_columns(names, SUSPENSION_ALIASES)
            missing = [key for key in SUSPENSION_REQUIRED if key not in columns]
            if missing:
                warnings.append('Motivos de cancelamento indisponíveis: colunas ausentes em tb_registro_bC (' + ', '.join(missing) + ').')
                return [], False
            date_col = quote(columns['data'])
            where = f'{date_col} >= ?'
            params: list = [_as_datetime(start)]
            if end is not None:
                where += f' AND {date_col} < ?'
                params.append(_as_datetime(end))
            data, truncated = self._query(connection, SUSPENSIONS_TABLE, columns,
                                          f'{where} AND {self._ortho_filter(columns["especialidade"])}', tuple(params))
            if truncated:
                warnings.append(f'Limite de {MAX_ROWS} registros do bloco atingido; alguns motivos podem faltar.')
        except Exception as exc:
            self._patients._log_odbc_failure('registro_bloco_cirurgias', exc)
            warnings.append('Motivos de cancelamento indisponíveis: não foi possível ler tb_registro_bC.')
            return [], False
        # tb_registro_bC também registra cirurgias realizadas. A coluna Situaçao
        # separa cancelamentos de realizadas; linhas sem situação só valem como
        # cancelamento se tiverem motivo ou observação (ver registry_kind).
        result = []
        for item in data:
            if not is_orthopedics(item.get('especialidade')):
                continue
            kind = registry_kind(item.get('situacao'), item.get('motivo'), item.get('descricao'))
            if not kind:
                continue
            result.append({
                'nome': normalize_text(item.get('nome')),
                'especialidade': normalize_text(item.get('especialidade')),
                'data': parse_date(item.get('data')),
                'tipo': kind,
                'motivo': _text(item.get('motivo')),
                'descricao': _text(item.get('descricao')),
            })
        return result, True

    def _read_procedures(self, connection, warnings: list[str]) -> dict[str, str]:
        """Código normalizado → nome. Lê só as duas colunas da tabela de referência.

        A comparação é feita em memória para não depender do tipo das colunas
        (texto x número) nem de zeros à esquerda.
        """
        now = self.clock()
        cached = self._proc_cache
        if cached is not None and now - cached[1] < PROCEDURE_TTL:
            return cached[0]
        try:
            names = self._describe(connection, PROCEDURES_TABLE)
            by_key = {_column_key(n): n for n in names}
            code_col = next((by_key[_column_key(a)] for a in PROCEDURE_CODE_ALIASES if _column_key(a) in by_key), None)
            name_col = next((by_key[_column_key(a)] for a in PROCEDURE_NAME_ALIASES
                             if _column_key(a) in by_key and by_key[_column_key(a)] != code_col), None)
            if not code_col or not name_col:
                warnings.append('Nomes de procedimentos indisponíveis: colunas cod_proced/PROCEDIMENTO '
                                'não identificadas em tb_procedimentos_BC.')
                return {}
            data, truncated = self._query(connection, PROCEDURES_TABLE,
                                          {'codigo': code_col, 'nome': name_col}, cap=PROCEDURE_CAP)
        except Exception as exc:
            self._patients._log_odbc_failure('procedimentos_cirurgias', exc)
            warnings.append('Nomes de procedimentos indisponíveis: não foi possível ler tb_procedimentos_BC.')
            return {}
        if truncated:
            warnings.append('A tabela de procedimentos é maior que o limite de leitura; alguns nomes podem faltar.')
        result: dict[str, str] = {}
        for item in data:
            key, name = _code_key(item['codigo']), _text(item['nome'])
            if key and name:
                result.setdefault(key, name)
        self._proc_cache = (result, now)
        return result


access_surgery_service = AccessSurgeryService()
