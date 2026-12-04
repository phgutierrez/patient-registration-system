"""Contrato de POST /surgery_requests/<id>/schedule/confirm, ramo a ramo (sem rede)."""
import unittest
from datetime import date, datetime
from datetime import time as day_time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.extensions import db
from src.models.patient import Patient
from src.models.specialty import Specialty
from src.models.surgery_request import SurgeryRequest
from src.models.user import User
from src.sync import sync_service
from tests.test_refactor_characterization import AppTestCase

SUBMIT = 'src.services.forms_service.submit_form'
LOCK = 'src.services.external_coordination.acquire_forms_lock'
PUBLIC_ID = '1FAIpQLSsintetico'


class ScheduleConfirmContractTests(AppTestCase):
    config_overrides = {
        'GOOGLE_FORMS_PUBLIC_ID': PUBLIC_ID,
        'GOOGLE_FORMS_VIEWFORM_URL': f'https://docs.google.com/forms/d/e/{PUBLIC_ID}/viewform',
        'GOOGLE_FORMS_TIMEOUT': 7,
    }

    def setUp(self):
        super().setUp()
        with self.app.app_context():
            specialty = Specialty(slug='ortopedia', name='Ortopedia', is_active=True)
            db.session.add(specialty)
            db.session.flush()
            user = User('medico', '012345', 'Pedro Henrique', role='admin', specialty_id=specialty.id)
            patient = Patient(
                nome='Paciente Teste', prontuario='1', data_nascimento=datetime(2015, 1, 1),
                sexo='F', nome_mae='Mae', cns='987654321098765', cidade='Fortaleza',
                contato='85999990000', diagnostico='Fratura', cid='S720', specialty_id=specialty.id,
            )
            db.session.add_all([user, patient])
            db.session.flush()
            surgery = SurgeryRequest(
                patient_id=patient.id, peso=30, sinais_sintomas='s', condicoes_justificativa='c',
                resultados_diagnosticos='r', procedimento_solicitado='OSTEOTOMIA',
                codigo_procedimento='0408040158', tipo_cirurgia='Eletiva',
                data_cirurgia=date(2030, 8, 10), hora_cirurgia=day_time(8, 0),
                assistente='Dr. Pedro Henrique', duracao_prevista='01:00',
                specialty_id=specialty.id, created_by_user_id=user.id,
            )
            db.session.add(surgery)
            db.session.commit()
            self.user_id, self.surgery_id = user.id, surgery.id
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session['_user_id'] = str(self.user_id)
            session['_fresh'] = True
            session['specialty_slug'] = 'ortopedia'

    def post(self, payload=None):
        return self.client.post(
            f'/surgery_requests/{self.surgery_id}/schedule/confirm', json=payload or {})

    def state(self, **changes):
        with self.app.app_context():
            surgery = db.session.get(SurgeryRequest, self.surgery_id)
            for key, value in changes.items():
                setattr(surgery, key, value)
            db.session.commit()
            return (surgery.calendar_status, surgery.scheduled_result_uncertain,
                    surgery.scheduled_at, surgery.scheduled_attempt_id)

    def test_success_records_schedule_and_sends_reference(self):
        with patch(SUBMIT, return_value=(True, 'ok', 200)) as submit:
            response = self.post()
        body = response.get_json()
        self.assertEqual(200, response.status_code)
        self.assertEqual({'ok', 'message', 'scheduledAt', 'attempt_id'}, set(body))
        public_id, payload, timeout = submit.call_args.args
        self.assertEqual((PUBLIC_ID, 7), (public_id, timeout))
        self.assertIn('[SOLICITACAO:', payload['full_description'])
        status, uncertain, scheduled_at, attempt = self.state()
        self.assertEqual(('agendado', False), (status, uncertain))
        self.assertEqual(scheduled_at.isoformat(), body['scheduledAt'])
        self.assertEqual(attempt, body['attempt_id'])

    def test_state_is_marked_sending_before_submission(self):
        seen = []

        def submit(*args):
            seen.append(self.state()[:2])
            return True, 'ok', 200

        with patch(SUBMIT, side_effect=submit):
            self.post()
        self.assertEqual([('enviando', True)], seen)

    def test_failure_statuses(self):
        cases = (
            (400, 400, 'falhou', 'erro', False),
            (403, 502, 'falhou', 'erro', False),
            (404, 502, 'falhou', 'erro', False),
            (502, 502, 'falhou', 'incerto', True),
            (500, 502, 'Falha ao enviar: falhou', 'incerto', True),
            (504, 502, 'Falha ao enviar: falhou', 'incerto', True),
            (418, 502, 'Falha ao enviar: falhou', 'erro', False),
        )
        for service_status, http_status, message, status, uncertain in cases:
            with self.subTest(service_status=service_status):
                self.state(calendar_status=None, scheduled_result_uncertain=False)
                with patch(SUBMIT, return_value=(False, 'falhou', service_status)):
                    response = self.post()
                self.assertEqual(http_status, response.status_code)
                self.assertEqual({'ok': False, 'message': message}, response.get_json())
                self.assertEqual((status, uncertain), self.state()[:2])

    def test_uncertain_and_already_scheduled_do_not_submit(self):
        with patch(SUBMIT) as submit:
            self.state(scheduled_result_uncertain=True, scheduled_attempt_id='tentativa')
            response = self.post()
            self.assertEqual(409, response.status_code)
            self.assertEqual(('EXTERNAL_RESULT_UNCERTAIN', 'tentativa'),
                             (response.get_json()['code'], response.get_json()['attempt_id']))
            self.state(scheduled_result_uncertain=False, calendar_status='agendado')
            response = self.post()
            self.assertEqual(400, response.status_code)
            self.assertIn('event_link', response.get_json())
        submit.assert_not_called()

    def test_configuration_and_payload_errors(self):
        with patch(SUBMIT) as submit:
            response = self.post({'date': '10/08/2030'})
            self.assertEqual(400, response.status_code)
            self.assertTrue(response.get_json()['message'].startswith('Dados incompletos: '))
            response = self.post({'full_description': 'x' * 4990})
            self.assertEqual(400, response.status_code)
            with patch('src.services.forms_service.get_forms_configuration',
                       side_effect=ValueError('sem forms')):
                response = self.post()
            self.assertEqual(500, response.status_code)
            self.assertEqual('Configuração do Google Forms indisponível para esta especialidade.',
                             response.get_json()['message'])
        submit.assert_not_called()

    def test_unexpected_error_and_missing_request(self):
        with patch(SUBMIT, side_effect=RuntimeError('boom')):
            response = self.post()
        self.assertEqual(500, response.status_code)
        self.assertEqual('Erro inesperado ao confirmar o agendamento.', response.get_json()['message'])
        self.surgery_id = 9999
        self.assertEqual(500, self.post().status_code)

    def _enabled_runtime(self):
        return patch.object(sync_service, 'runtime', SimpleNamespace(
            enabled=True, ready=False, pairing_required=False,
            recovery_key_once=None, error=None))

    def _lock(self, **values):
        data = dict(attempt_uuid='coordenada', available=True, acquired=True,
                    message='em andamento', release=MagicMock())
        data.update(values)
        return SimpleNamespace(**data)

    def test_coordination_branches(self):
        offline = self._lock(available=False, acquired=False)
        busy = self._lock(acquired=False)
        free = self._lock()
        with self._enabled_runtime(), patch.object(sync_service, 'wake'), \
                patch(SUBMIT, return_value=(True, 'ok', 200)) as submit:
            with patch(LOCK, return_value=offline):
                response = self.post()
                self.assertEqual(409, response.status_code)
                self.assertEqual('SYNC_OFFLINE_CONFIRMATION_REQUIRED', response.get_json()['code'])
                self.assertTrue(response.get_json()['requires_offline_confirmation'])
            with patch(LOCK, return_value=busy):
                response = self.post()
                self.assertEqual(409, response.status_code)
                self.assertEqual({'ok': False, 'code': 'EXTERNAL_ATTEMPT_IN_PROGRESS',
                                  'message': 'em andamento'}, response.get_json())
            submit.assert_not_called()
            with patch(LOCK, return_value=free):
                response = self.post()
            self.assertEqual('coordenada', response.get_json()['attempt_id'])
            free.release.assert_called_once()
            self.state(calendar_status=None, scheduled_result_uncertain=False)
            with patch(LOCK, return_value=offline):
                response = self.post({'allow_offline_duplicate_risk': True})
            self.assertEqual(200, response.status_code)

    def test_lock_is_released_when_submission_raises(self):
        lock = self._lock()
        with self._enabled_runtime(), patch.object(sync_service, 'wake'), \
                patch(LOCK, return_value=lock), patch(SUBMIT, side_effect=RuntimeError('x')):
            self.assertEqual(500, self.post().status_code)
        lock.release.assert_called_once()


if __name__ == '__main__':
    unittest.main()
