"""Fluxo de confirmação do agendamento via Google Forms.

Recebe a solicitação já autorizada e devolve ``(corpo_json, status_http)``.
O Apps Script da planilha (onFormSubmit) cria o evento no calendário.
"""
import logging
import re
import uuid
from datetime import datetime

from flask import current_app

from src.extensions import db

logger = logging.getLogger(__name__)


def confirm_schedule(surgery_request, patient, request_payload: dict) -> tuple[dict, int]:
    from src.services.forms_service import (
        build_forms_payload, submit_form, get_forms_configuration,
        validate_schedule_payload,
    )
    from src.sync import sync_service

    runtime = sync_service.runtime
    if runtime and runtime.ready:
        try:
            sync_service.sync_once()
            db.session.refresh(surgery_request)
        except Exception:
            logger.warning(
                'Sincronização prévia indisponível para surgery_id=%s', surgery_request.id
            )

    if surgery_request.scheduled_result_uncertain:
        return {
            'ok': False,
            'code': 'EXTERNAL_RESULT_UNCERTAIN',
            'message': (
                'Uma tentativa anterior ficou com resultado incerto. '
                'Verifique o Google Forms antes de tentar novamente.'
            ),
            'attempt_id': surgery_request.scheduled_attempt_id,
        }, 409

    # Verificar se já foi agendado
    if surgery_request.calendar_status == 'agendado':
        return {
            'ok': False,
            'message': 'Esta cirurgia já foi agendada anteriormente',
            'event_link': surgery_request.scheduled_event_link
        }, 400

    try:
        public_id, view_url = get_forms_configuration()
        logger.info(f"Using Forms configuration: {public_id[:8]}...")
    except ValueError as e:
        logger.error(f"Forms configuration error: {e}")
        return {
            'ok': False,
            'message': 'Configuração do Google Forms indisponível para esta especialidade.'
        }, 500

    # Timeout configurável
    timeout = current_app.config.get('GOOGLE_FORMS_TIMEOUT', 10)

    # Montar payload
    try:
        defaults = build_forms_payload(surgery_request, patient)
        payload = validate_schedule_payload(request_payload, defaults)
        reference = f'[SOLICITACAO:{surgery_request.sync_uuid}]'
        if reference not in payload['full_description']:
            referenced_description = (
                payload['full_description'].rstrip() + '\n\n' + reference
            )
            if len(referenced_description) > 5000:
                raise ValueError(
                    'Descrição muito longa para incluir a referência interna da solicitação.'
                )
            payload['full_description'] = referenced_description
    except ValueError as e:
        return {'ok': False, 'message': f'Dados incompletos: {str(e)}'}, 400

    # Determinar public_id para submissão
    form_public_id = None
    if public_id:
        form_public_id = public_id
    else:
        # tentar extrair do view_url
        m = re.search(r"/d/e/([A-Za-z0-9_-]+)/", view_url or '')
        if m:
            form_public_id = m.group(1)

    coordination = None
    attempt_id = str(uuid.uuid4())
    if runtime and runtime.enabled:
        from src.services.external_coordination import acquire_forms_lock
        coordination = acquire_forms_lock(surgery_request.sync_uuid)
        attempt_id = coordination.attempt_uuid
        if not coordination.available and not request_payload.get(
            'allow_offline_duplicate_risk', False
        ):
            return {
                'ok': False,
                'code': 'SYNC_OFFLINE_CONFIRMATION_REQUIRED',
                'requires_offline_confirmation': True,
                'message': (
                    'A pasta de sincronização está indisponível. O envio '
                    'pode ser duplicado por outra estação. Confirme para continuar.'
                ),
            }, 409
        if coordination.available and not coordination.acquired:
            return {
                'ok': False,
                'code': 'EXTERNAL_ATTEMPT_IN_PROGRESS',
                'message': coordination.message,
            }, 409

    # Marca como incerto antes do envio: uma queda aqui não pode gerar duplicata.
    surgery_request.scheduled_attempt_id = attempt_id
    surgery_request.scheduled_result_uncertain = True
    surgery_request.calendar_status = 'enviando'
    db.session.commit()
    sync_service.wake()

    try:
        success, message, status_code = submit_form(form_public_id, payload, timeout)
    finally:
        if coordination is not None:
            coordination.release()

    if success:
        surgery_request.calendar_status = 'agendado'
        surgery_request.scheduled_at = datetime.utcnow()
        surgery_request.scheduled_event_link = None  # Será criado pelo Apps Script
        surgery_request.scheduled_result_uncertain = False
        db.session.commit()
        logger.info(f"Cirurgia {surgery_request.id} enviada ao Google Forms com sucesso")
        return {
            'ok': True,
            'message': 'Agendamento enviado com sucesso! O evento será criado automaticamente no Google Calendar.',
            'scheduledAt': surgery_request.scheduled_at.isoformat(),
            'attempt_id': attempt_id
        }, 200

    surgery_request.scheduled_result_uncertain = status_code in (500, 502, 504)
    surgery_request.calendar_status = (
        'incerto' if surgery_request.scheduled_result_uncertain else 'erro'
    )
    db.session.commit()
    logger.error(
        f"Falha ao enviar cirurgia {surgery_request.id} ao Forms: {message} (status {status_code})"
    )
    # Erro de configuração do Forms (400 no serviço) é devolvido como 400.
    if status_code == 400:
        return {'ok': False, 'message': message}, 400
    if status_code in (403, 404, 502):
        return {'ok': False, 'message': message}, 502
    return {'ok': False, 'message': f'Falha ao enviar: {message}'}, 502
