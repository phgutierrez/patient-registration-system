"""Controle de cirurgias (somente leitura, somente administradores).

Lê Ocorrencias_SS no Access em **segundo plano** (``access_surgery_service``).
As rotas nunca esperam o Access: respondem com o último snapshot ou com um painel
de carregamento que se atualiza sozinho. Nada é gravado.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import Blueprint, abort, current_app, make_response, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from src.extensions import limiter
from src.htmx_utils import is_htmx_partial_request, render_page_or_partial
from src.routes.today import _access_config
from src.runtime_security import require_admin
from src.services.access_surgery_service import (
    STATUS_CANCELED, STATUS_DONE, STATUS_LABELS, STATUS_NO_ANSWER, STATUS_UNKNOWN,
    access_surgery_service, build_calendar, count_by_status, detailed_report, filter_list,
    period_bounds, rows_in_period, shift_anchor, suspension_summary, synthetic_report,
)

logger = logging.getLogger(__name__)
surgery_control_bp = Blueprint('surgery_control', __name__, url_prefix='/controle-cirurgias')

VIEWS = ('month', 'week')
STATUS_FILTERS = (STATUS_NO_ANSWER, STATUS_CANCELED, STATUS_DONE, STATUS_UNKNOWN)
LIST_LIMIT = 300
POLL_SECONDS = 3  # painel de carga inicial/período (ainda sem dados)
SYNC_POLL_SECONDS = 5  # indicador de atualização em segundo plano (dados já na tela)
REPORT_TYPES = ('sintetico', 'detalhado')
MAX_REPORT_DAYS = 731  # 24 meses
YEARS = range(1950, 2101)
MONTHS = ('janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho', 'julho', 'agosto',
          'setembro', 'outubro', 'novembro', 'dezembro')
WEEKDAYS = ('Segunda', 'Terça', 'Quarta', 'Quinta', 'Sexta', 'Sábado', 'Domingo')


def _parse_iso(value, default: date) -> date:
    try:
        parsed = datetime.strptime((value or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return default
    return parsed if parsed.year in YEARS else default


def _period_title(view: str, start: date, end: date) -> str:
    if view == 'week':
        return f'{start.strftime("%d/%m/%Y")} a {end.strftime("%d/%m/%Y")}'
    return f'{MONTHS[start.month - 1].capitalize()} de {start.year}'


def _prepare_service():
    """Define a pasta da cópia local (instance/access_cache) e devolve a config do Access."""
    base = current_app.config.get('INSTANCE_PATH') or current_app.instance_path
    access_surgery_service.configure(Path(base) / 'access_cache')
    return _access_config()


def _params(source) -> dict:
    today = date.today()
    view = source.get('view') if source.get('view') in VIEWS else 'month'
    status = source.get('status') if source.get('status') in STATUS_FILTERS else ''
    return {
        'view': view,
        'anchor': _parse_iso(source.get('date'), today),
        'status': status,
        'query': (source.get('q') or '').strip()[:80],
        'only_undated': source.get('sem_data') == '1',
        'today': today,
    }


def _view_args(params: dict) -> dict:
    """Parâmetros da tela atual, para montar URLs (só valores já validados)."""
    return {'view': params['view'], 'date': params['anchor'].isoformat(),
            'status': params['status'] or None, 'q': params['query'] or None,
            'sem_data': '1' if params['only_undated'] else None}


def _sync_context(params: dict, state, shown_version: int) -> dict:
    """Indicador de atualização para uma tela que já mostra dados (nunca troca a página sozinho)."""
    snapshot = state.snapshot
    if state.status == 'loading':
        sync = 'loading'
    elif snapshot is None or snapshot.version != shown_version:
        sync = 'new'
    elif state.error:
        sync = 'error'
    else:
        sync = 'idle'
    args = _view_args(params)
    return {
        'sync_state': sync, 'sync_phase': state.phase, 'sync_error': state.error,
        'sync_seconds': SYNC_POLL_SECONDS, 'self_url': url_for('surgery_control.index', **args),
        'sync_url': url_for('surgery_control.load_status', v=shown_version, **args),
    }


def _render_index(params: dict, config, retry: bool = False):
    today, view, anchor = params['today'], params['view'], params['anchor']
    start, end = period_bounds(view, anchor)
    state = access_surgery_service.get_view(config, today)
    snapshot = state.snapshot
    if snapshot is not None and not params['only_undated'] and not access_surgery_service.is_covered(start):
        state = access_surgery_service.ensure_range(config, start, force=retry)
        snapshot = state.snapshot
    period_pending = (snapshot is not None and not params['only_undated']
                      and not access_surgery_service.is_covered(start))
    ready = snapshot is not None and not period_pending
    waiting = not ready and state.status == 'loading'
    args = _view_args(params)
    context = {
        'view': view, 'anchor': anchor, 'today': today, 'status_filter': params['status'],
        'query': params['query'], 'only_undated': params['only_undated'], 'start': start, 'end': end,
        'title_period': _period_title(view, start, end),
        'prev_date': shift_anchor(view, anchor, -1), 'next_date': shift_anchor(view, anchor, 1),
        'status_labels': STATUS_LABELS, 'weekdays': WEEKDAYS,
        'load_state': 'ready' if ready else ('loading' if waiting else 'error'),
        'poll_seconds': POLL_SECONDS, 'phase': state.phase, 'elapsed': int(state.elapsed),
        'period_pending': period_pending, 'error': None if ready else state.error,
        'retry_url': url_for('surgery_control.index', retry=1, **args) if period_pending else None,
        'wait_url': url_for('surgery_control.load_status', modo='aguardando', **args),
        'age_minutes': None if state.age is None else int(state.age // 60),
        'warnings': (), 'synced_at': None, 'origin': '', 'calendar': None, 'counts': None,
        'list_rows': [], 'list_total': 0, 'undated_total': 0, 'undated_since': None, 'suspensions': None,
    }
    context.update(_sync_context(params, state, snapshot.version if ready else 0))
    if ready:
        period_rows = rows_in_period(snapshot.rows, start, end)
        undated = [row for row in snapshot.rows if row.programada is None]
        listed = filter_list(undated if params['only_undated'] else period_rows,
                             params['status'], params['query'])
        context.update(
            warnings=snapshot.warnings, synced_at=snapshot.synced_at, origin=snapshot.origin,
            calendar=build_calendar(view, anchor, snapshot.rows, today),
            counts=count_by_status(period_rows),
            list_rows=listed[:LIST_LIMIT], list_total=len(listed),
            undated_total=len(undated), undated_since=snapshot.undated_since,
            suspensions=suspension_summary(period_rows),
        )
    return render_page_or_partial('surgery_control/index.html', 'surgery_control/_app.html', **context)


@surgery_control_bp.route('/', methods=['GET'])
@login_required
@require_admin
@limiter.limit('120 per minute')
def index():
    return _render_index(_params(request.args), _prepare_service(), retry=request.args.get('retry') == '1')


@surgery_control_bp.route('/estado', methods=['GET'])
@login_required
@require_admin
@limiter.limit('120 per minute')
def load_status():
    """Fragmento consultado pela tela enquanto há uma leitura em andamento.

    ``modo=aguardando``: tela ainda sem dados; atualiza só o texto de progresso e,
    quando termina, troca a tela uma única vez. Sem ``modo``: a tela já mostra
    dados; devolve apenas o indicador, e o usuário decide quando atualizar.
    """
    params = _params(request.args)
    if not is_htmx_partial_request():
        return redirect(url_for('surgery_control.index', **_view_args(params)))
    config = _prepare_service()
    state = access_surgery_service.get_view(config, params['today'])
    if request.args.get('modo') != 'aguardando':
        shown = request.args.get('v', default=0, type=int)
        return render_template('surgery_control/_sync.html', **_sync_context(params, state, shown))
    start, _ = period_bounds(params['view'], params['anchor'])
    covered = state.snapshot is not None and (params['only_undated'] or access_surgery_service.is_covered(start))
    if state.status == 'loading' and not covered:
        return render_template(
            'surgery_control/_loading.html', phase=state.phase, elapsed=int(state.elapsed),
            period_pending=state.snapshot is not None, poll_seconds=POLL_SECONDS,
            wait_url=url_for('surgery_control.load_status', modo='aguardando', **_view_args(params)))
    response = make_response(_render_index(params, config))
    response.headers['HX-Retarget'] = '#scApp'
    response.headers['HX-Reswap'] = 'outerHTML'
    return response


def _report_options(source, params: dict) -> tuple[dict, list[str]]:
    start, end = period_bounds(params['view'], params['anchor'])
    first, last = _parse_iso(source.get('de'), start), _parse_iso(source.get('ate'), end)
    notes = []
    if last < first:
        first, last = last, first
        notes.append('As datas estavam invertidas e foram reordenadas.')
    if (last - first).days > MAX_REPORT_DAYS:
        last = first + timedelta(days=MAX_REPORT_DAYS)
        notes.append('O período foi limitado a 24 meses.')
    kind = source.get('tipo') if source.get('tipo') in REPORT_TYPES else 'sintetico'
    return {'tipo': kind, 'de': first, 'ate': last, 'status': params['status'],
            # a busca por paciente só vale no detalhado: o sintético não identifica ninguém
            'q': params['query'] if kind == 'detalhado' else ''}, notes


@surgery_control_bp.route('/relatorio', methods=['GET'])
@login_required
@require_admin
@limiter.limit('60 per minute')
def report():
    """Relatório para impressão (sintético ou detalhado). Nunca sai com período incompleto."""
    params = _params(request.args)
    options, notes = _report_options(request.args, params)
    first, last = options['de'], options['ate']
    config = _prepare_service()
    state = access_surgery_service.get_view(config, params['today'])
    if state.snapshot is not None and not access_surgery_service.is_covered(first):
        state = access_surgery_service.ensure_range(config, first, force=request.args.get('retry') == '1')
    snapshot = state.snapshot
    args = {'tipo': options['tipo'], 'de': first.isoformat(), 'ate': last.isoformat(),
            'status': options['status'] or None, 'q': options['q'] or None}
    back_url = url_for('surgery_control.index', date=first.isoformat())
    if snapshot is None or not access_surgery_service.is_covered(first):
        return render_template(
            'surgery_control/report_wait.html', loading=state.status == 'loading', phase=state.phase,
            elapsed=int(state.elapsed), error=state.error, back_url=back_url,
            reload_url=url_for('surgery_control.report', **args),
            retry_url=url_for('surgery_control.report', retry=1, **args))
    rows = filter_list(rows_in_period(snapshot.rows, first, last), options['status'], options['q'])
    undated = filter_list([r for r in snapshot.rows if r.programada is None], options['status'], options['q'])
    data = (detailed_report if options['tipo'] == 'detalhado' else synthetic_report)(rows)
    return render_template(
        'surgery_control/report.html', options=options, notes=notes, data=data,
        undated_total=len(undated), undated_since=snapshot.undated_since, warnings=snapshot.warnings,
        synced_at=snapshot.synced_at, origin=snapshot.origin, generated_at=datetime.now(),
        generated_by=current_user.full_name or current_user.username, status_labels=STATUS_LABELS,
        weekdays=WEEKDAYS, back_url=back_url,
        other_url=url_for('surgery_control.report', **dict(
            args, tipo='sintetico' if options['tipo'] == 'detalhado' else 'detalhado', q=None)))


@surgery_control_bp.route('/atualizar', methods=['POST'])
@login_required
@require_admin
@limiter.limit('10 per minute')
def refresh():
    """Pede nova leitura do Access (em segundo plano) e volta à tela."""
    params = _params(request.form)
    config = _prepare_service()
    access_surgery_service.refresh(config, params['today'])
    if is_htmx_partial_request():
        return _render_index(params, config)
    return redirect(url_for('surgery_control.index', view=params['view'], date=params['anchor'].isoformat()), code=303)


@surgery_control_bp.route('/dia/<day>', methods=['GET'])
@login_required
@require_admin
@limiter.limit('240 per minute')
def day_detail(day: str):
    try:
        selected = datetime.strptime(day, '%Y-%m-%d').date()
    except ValueError:
        abort(404)
    view = request.args.get('view') if request.args.get('view') in VIEWS else 'month'
    state = access_surgery_service.get_view(_prepare_service())  # só memória: nunca espera o Access
    rows, notice = [], ''
    if state.snapshot is None:
        notice = 'Os dados ainda estão sendo carregados. Tente novamente em instantes.'
    elif not access_surgery_service.is_covered(selected):
        notice = 'Este período ainda não foi carregado. Navegue até ele no calendário para carregá-lo.'
    else:
        rows = rows_in_period(state.snapshot.rows, selected, selected)
    return render_template('surgery_control/_day.html', day=selected, rows=rows, error=None,
                           notice=notice, weekdays=WEEKDAYS, view=view)
