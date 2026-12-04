"""Linha de base de desempenho com dados sintéticos (ferramenta de desenvolvimento).

Cria e usa somente pastas temporárias próprias; não aceita um diretório de dados
externo, para nunca tocar em uma instalação real.

Uso:  python scripts/medir_desempenho.py [--volumes 100 2000 10000]
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import date, datetime, time as day_time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ICS = (
    b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//sintetico//PT\r\nBEGIN:VEVENT\r\n'
    b'UID:1@sintetico\r\nSUMMARY:Cirurgia sintetica\r\nDTSTART:20260110T100000Z\r\n'
    b'DTEND:20260110T110000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'
)
SLOW_SECONDS = 8


class _CalendarHandler(BaseHTTPRequestHandler):
    delay = 0.0

    def do_GET(self):  # noqa: N802 - assinatura da biblioteca padrão
        time.sleep(type(self).delay)
        self.send_response(200)
        self.send_header('Content-Type', 'text/calendar')
        self.end_headers()
        self.wfile.write(ICS)

    def log_message(self, *args):
        pass


def start_calendar_server() -> str:
    server = ThreadingHTTPServer(('127.0.0.1', 0), _CalendarHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f'http://127.0.0.1:{server.server_port}/agenda.ics'


def isolated_environment(data_dir: Path, calendar_url: str) -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith(('PRS_', 'SYNC_', 'GOOGLE_', 'ADMIN_', 'ORTOPEDIA_'))
    }
    environment.update({
        'APP_DATA_DIR': str(data_dir),
        'SECRET_KEY': 'medicao-' + 'x' * 40,
        'SYNC_ENABLED': 'false',
        # Definido (vazio) para que nenhum .env aponte para um compartilhamento real.
        'SYNC_ROOT': '',
        # O .env gerado liga o modo desktop, que descartaria a sessão do cliente de teste.
        'DESKTOP_MODE': 'false',
        'ORTOPEDIA_AGENDA_URL': calendar_url,
        'GOOGLE_CALENDAR_ICS_URL': calendar_url,
        'PYTHONDONTWRITEBYTECODE': '1',
    })
    return environment


def summary(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    p95 = ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]
    return {
        'mediana_ms': round(statistics.median(ordered) * 1000, 1),
        'p95_ms': round(p95 * 1000, 1),
        'n': len(ordered),
    }


def timed(function) -> float:
    started = time.perf_counter()
    function()
    return time.perf_counter() - started


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def measure_boot(environment: dict, data_dir: Path, repetitions: int) -> dict:
    samples, memory = [], []
    for _ in range(repetitions):
        port = free_port()
        started = time.perf_counter()
        process = subprocess.Popen(
            [sys.executable, str(ROOT / 'server.py'), '--no-browser', '--data-dir', str(data_dir)],
            env={**environment, 'SERVER_PORT': str(port)},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f'O servidor encerrou durante a medição ({process.returncode}).')
                if time.perf_counter() - started > 120:
                    raise RuntimeError('O servidor não respondeu em 120 s.')
                try:
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=1):
                        break
                except OSError:
                    time.sleep(0.02)
            samples.append(time.perf_counter() - started)
            status = Path(f'/proc/{process.pid}/status')
            if status.exists():
                line = next(x for x in status.read_text().splitlines() if x.startswith('VmRSS'))
                memory.append(int(line.split()[1]) / 1024)
        finally:
            process.terminate()
            process.wait(timeout=30)
    result = summary(samples)
    if memory:
        result['rss_repouso_mib'] = round(statistics.median(memory), 1)
    return result


# --- Processo filho: roda com APP_DATA_DIR já isolado ---------------------------

def seed(app, volume: int) -> None:
    from src.extensions import db
    from src.models.patient import Patient
    from src.models.specialty import Specialty
    from src.models.surgery_request import SurgeryRequest
    from src.models.sync import GeneratedDocumentSnapshot
    from src.models.user import User

    specialty = Specialty.query.filter_by(slug='ortopedia').first()
    user = User(username='medicao', password='Senha-Sintetica-1', full_name='Medico Sintetico',
                role='admin', specialty_id=specialty.id)
    db.session.add(user)
    db.session.flush()
    for index in range(volume):
        patient = Patient(
            nome=f'Paciente Sintetico {index:05d}', prontuario=str(100000 + index),
            data_nascimento=datetime(2015, 1, 1), sexo='F', nome_mae='Mae Sintetica',
            cns='000000000000000', cidade='Cidade', contato='0000000000',
            diagnostico='Diagnostico sintetico', cid='M000', specialty_id=specialty.id,
        )
        surgery = SurgeryRequest(
            patient=patient, peso=20.0, sinais_sintomas='s', condicoes_justificativa='c',
            resultados_diagnosticos='r', procedimento_solicitado='Procedimento',
            codigo_procedimento='0000000000', tipo_cirurgia='Eletiva',
            data_cirurgia=date.today() + timedelta(days=index % 60), hora_cirurgia=day_time(7, 0),
            assistente='a', duracao_prevista='01:00', specialty_id=specialty.id,
            created_by_user_id=user.id, pdf_filename=f'Internacao_{index}.pdf',
        )
        db.session.add(surgery)
        db.session.flush()
        db.session.add(GeneratedDocumentSnapshot(
            surgery_request_id=surgery.id, document_type='internacao', revision=1,
            output_filename=surgery.pdf_filename, payload_json='{}', template_id='sintetico',
            template_sha256='0' * 64, renderer_version='sintetico', created_by_user_id=user.id,
        ))
        if index % 500 == 499:
            db.session.commit()
    db.session.commit()


def child_requests(volume: int) -> dict:
    sys.path.insert(0, str(ROOT))
    import server

    app = server.initialize_app(os.environ['APP_DATA_DIR'])
    from src.models.user import User
    from src.pdf.snapshots import migrate_legacy_document_snapshots

    with app.app_context():
        seed(app, volume)
        user_id = User.query.filter_by(username='medicao').first().id

    result: dict = {}
    with app.app_context():
        result['boot_migracao_snapshots'] = summary(
            [timed(migrate_legacy_document_snapshots) for _ in range(5)])

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['specialty_slug'] = 'ortopedia'
    for label, url in (
        ('inicio', '/index'), ('busca_pacientes', '/patients/patients?q=Sintetico+0000'),
        ('pendencias', '/pendencias'), ('agenda', '/agenda'),
    ):
        statuses, samples = set(), []
        for _ in range(20):
            samples.append(timed(lambda: statuses.add(client.get(url).status_code)))
        result[label] = {**summary(samples), 'status': sorted(statuses)}
    return result


def child_calendar(slow_url: str) -> dict:
    """Tempo de uma leitura aquecida enquanto o refresh em segundo plano está lento."""
    sys.path.insert(0, str(ROOT))
    from src.app import create_app
    from src.extensions import db
    from src.services.calendar_cache_service import CalendarCacheService

    app = create_app()
    with app.app_context():
        db.create_all()
        service = CalendarCacheService('medicao', slow_url + '?rapido')
        service.get_calendar_data()  # popula o cache com resposta imediata
        service._memory_cache = service._memory_cache._replace(
            fetched_at=datetime.utcnow() - timedelta(days=1))
        _CalendarHandler.delay = SLOW_SECONDS
        first = timed(service.get_calendar_data)
        time.sleep(0.5)
        second = timed(service.get_calendar_data)
    return {
        'atraso_simulado_s': SLOW_SECONDS,
        'leitura_que_dispara_refresh_s': round(first, 3),
        'leitura_durante_refresh_s': round(second, 3),
    }


def child_sync(events: int) -> dict:
    """Custo de um ciclo sem novidades com ``events`` arquivos já consumidos no share."""
    sys.path.insert(0, str(ROOT))
    from src.app import create_app
    from src.config import Config
    from src.extensions import db
    from src.models.sync import SyncDeviceState
    from src.sync import sync_service

    shared = Path(os.environ['APP_DATA_DIR']) / 'compartilhado'

    class StationConfig(Config):
        SYNC_ENABLED = True
        SYNC_ROOT = str(shared)
        SYNC_START_WORKER = False

    app = create_app(StationConfig)
    with app.app_context():
        db.create_all()
    sync_service.sync_once()  # cria a estrutura e o checkpoint inicial
    source = '00000000-0000-0000-0000-000000000001'
    folder = shared / 'events' / source
    folder.mkdir(parents=True, exist_ok=True)
    for sequence in range(1, events + 1):
        (folder / f'{sequence:012d}-sintetico.event').touch()
    with app.app_context():
        db.session.add(SyncDeviceState(device_uuid=source, last_consumed_sequence=events))
        db.session.commit()
    result = summary([timed(sync_service.sync_once) for _ in range(10)])
    sync_service.stop()
    return result


def child_imports(environment: dict) -> dict:
    completed = subprocess.run(
        [sys.executable, '-X', 'importtime', '-c', 'import src.app'],
        cwd=ROOT, env=environment, capture_output=True, text=True, check=True,
    )
    totals = {}
    for line in completed.stderr.splitlines():
        parts = line.removeprefix('import time:').split('|')
        if len(parts) == 3 and parts[1].strip().isdigit():
            totals[parts[2].strip()] = int(parts[1]) / 1000
    watched = ('src.app', 'pymupdf', 'flask', 'sqlalchemy', 'flask_migrate', 'requests', 'icalendar')
    return {f'{name}_ms': round(totals[name], 1) for name in watched if name in totals}


def run_child(kind: str, argument: str, environment: dict) -> dict:
    with tempfile.NamedTemporaryFile(suffix='.json', delete=False) as handle:
        output = Path(handle.name)
    try:
        subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), '--child', kind, argument, str(output)],
            env=environment, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return json.loads(output.read_text(encoding='utf-8'))
    finally:
        output.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--volumes', type=int, nargs='+', default=[100, 2000, 10000])
    parser.add_argument('--eventos', type=int, nargs='+', default=[1000, 20000])
    parser.add_argument('--boots', type=int, default=10)
    parser.add_argument('--child', nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.child:
        kind, argument, output = args.child
        if kind == 'calendar':
            url = start_calendar_server()
            result = child_calendar(url)
        elif kind == 'sync':
            result = child_sync(int(argument))
        else:
            result = child_requests(int(argument))
        Path(output).write_text(json.dumps(result), encoding='utf-8')
        return 0

    calendar_url = start_calendar_server()
    report: dict = {'python': sys.version.split()[0], 'plataforma': sys.platform}
    with tempfile.TemporaryDirectory(prefix='prs-medicao-') as temporary:
        base = Path(temporary)
        report['importacao'] = child_imports(isolated_environment(base / 'imports', calendar_url))
        for volume in args.volumes:
            data_dir = base / f'volume-{volume}'
            data_dir.mkdir()
            environment = isolated_environment(data_dir, calendar_url)
            entry = run_child('requests', str(volume), environment)
            entry['boot_ate_health'] = measure_boot(environment, data_dir, args.boots)
            report[f'solicitacoes_{volume}'] = entry
        data_dir = base / 'agenda'
        data_dir.mkdir()
        report['agenda_com_google_lento'] = run_child(
            'calendar', '-', isolated_environment(data_dir, calendar_url))
        for events in args.eventos:
            data_dir = base / f'sync-{events}'
            data_dir.mkdir()
            report[f'sync_sem_novidade_{events}_eventos'] = run_child(
                'sync', str(events), isolated_environment(data_dir, calendar_url))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
