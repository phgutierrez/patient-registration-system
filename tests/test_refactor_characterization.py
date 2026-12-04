"""Comportamentos que a refatoração de desempenho precisa preservar."""
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta
from datetime import time as day_time
from pathlib import Path
from unittest.mock import patch

import requests

from src.app import create_app
from src.extensions import db
from src.models.patient import Patient
from src.models.specialty import Specialty
from src.models.surgery_request import SurgeryRequest
from src.models.sync import GeneratedDocumentSnapshot, SyncDeviceState, SyncOutbox
from src.models.user import User
from src.pdf.snapshots import migrate_legacy_document_snapshots
from src.services.calendar_cache_service import CalendarCacheService
from src.sync import sync_service

ICS = (
    'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:{uid}\r\n'
    'DTSTART:20300101T120000Z\r\nDTEND:20300101T130000Z\r\nSUMMARY:Teste\r\n'
    'END:VEVENT\r\nEND:VCALENDAR\r\n'
)


def build_config(root: Path, **overrides):
    values = {
        'TESTING': True,
        'SECRET_KEY': 'characterization-test-key',
        'BASE_DIR': root,
        'INSTANCE_PATH': root / 'instance',
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{root / "test.db"}',
        'SQLALCHEMY_TRACK_MODIFICATIONS': False,
        'WTF_CSRF_ENABLED': False,
        'RATELIMIT_ENABLED': False,
        'PROTECTED_PDF_DIR': root / 'protected_pdfs',
        'ADMIN_BOOTSTRAP_USERNAME': '',
        'ADMIN_BOOTSTRAP_PASSWORD': '',
        'SECURITY_HEADERS_ENABLED': False,
        'DESKTOP_MODE': False,
        'SYNC_ENABLED': False,
    }
    values.update(overrides)
    return type('CharacterizationConfig', (), values)


class AppTestCase(unittest.TestCase):
    config_overrides: dict = {}

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        overrides = dict(self.config_overrides)
        if overrides.get('SYNC_ENABLED'):
            overrides['SYNC_ROOT'] = str(self.root / 'shared')
        self.app = create_app(build_config(self.root, **overrides))
        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        sync_service.stop()
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.tempdir.cleanup()


class FakeResponse:
    status_code = 200
    headers: dict = {}

    def __init__(self, uid):
        self.text = ICS.format(uid=uid)

    def raise_for_status(self):
        return None


class SlowCalendar:
    """Substitui requests.get: a resposta só chega quando o teste liberar."""

    def __init__(self):
        self.release = threading.Event()
        self.started = threading.Event()
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        self.started.set()
        self.release.wait(5)
        return FakeResponse(f'novo-{self.calls}')


class CalendarRefreshTests(AppTestCase):
    def _stale_service(self):
        service = CalendarCacheService('caracterizacao', 'https://calendar.invalid/a.ics')
        with patch('src.services.calendar_cache_service.requests.get',
                   return_value=FakeResponse('antigo')):
            service.get_calendar_data()
        service._memory_cache = service._memory_cache._replace(
            fetched_at=datetime.utcnow() - timedelta(days=1))
        return service

    def _wait_refresh(self, service):
        deadline = time.monotonic() + 5
        while service._refresh_in_progress and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(service._refresh_in_progress)

    def test_stale_reads_do_not_wait_for_the_network(self):
        with self.app.app_context():
            service = self._stale_service()
            slow = SlowCalendar()
            with patch('src.services.calendar_cache_service.requests.get', slow):
                service.get_calendar_data()
                self.assertTrue(slow.started.wait(2))
                started = time.monotonic()
                during = service.get_calendar_data()
                elapsed = time.monotonic() - started
                slow.release.set()
                self._wait_refresh(service)
            self.assertLess(elapsed, 1.0)
            self.assertEqual('stale', during.source_status)
            self.assertEqual('antigo', during.events[0]['uid'])
            self.assertEqual(1, slow.calls)
            after = service.get_calendar_data()
            self.assertEqual(('ok', 'novo-1'), (after.source_status, after.events[0]['uid']))

    def test_forced_refresh_returns_new_data_and_failure_keeps_cache(self):
        with self.app.app_context():
            service = self._stale_service()
            with patch('src.services.calendar_cache_service.requests.get',
                       return_value=FakeResponse('forcado')):
                forced = service.get_calendar_data(force_refresh=True)
            self.assertEqual(('ok', 'forcado'), (forced.source_status, forced.events[0]['uid']))
            with patch('src.services.calendar_cache_service.requests.get',
                       side_effect=requests.ConnectionError()):
                failed = service.get_calendar_data(force_refresh=True)
            self.assertEqual(('stale', 'forcado'), (failed.source_status, failed.events[0]['uid']))

    def test_concurrent_cold_reads_fetch_only_once(self):
        service = CalendarCacheService('frio', 'https://calendar.invalid/b.ics')
        slow, results = SlowCalendar(), []

        def read():
            with self.app.app_context():
                results.append(service.get_calendar_data())

        with patch('src.services.calendar_cache_service.requests.get', slow):
            threads = [threading.Thread(target=read) for _ in range(3)]
            for thread in threads:
                thread.start()
            self.assertTrue(slow.started.wait(2))
            time.sleep(0.2)
            slow.release.set()
            for thread in threads:
                thread.join(10)
        self.assertEqual(1, slow.calls)
        self.assertEqual(['ok'] * 3, [item.source_status for item in results])

    def test_cold_failure_without_cache_reports_error(self):
        with self.app.app_context():
            service = CalendarCacheService('sem-cache', 'https://calendar.invalid/c.ics')
            with patch('src.services.calendar_cache_service.requests.get',
                       side_effect=requests.Timeout()):
                result = service.get_calendar_data()
            self.assertEqual(('error', []), (result.source_status, result.events))


class LegacySnapshotMigrationTests(AppTestCase):
    def _surgery(self, patient, user, **values):
        data = dict(
            patient_id=patient.id, peso=30, sinais_sintomas='s', condicoes_justificativa='c',
            resultados_diagnosticos='r', procedimento_solicitado='OSTEOTOMIA',
            codigo_procedimento='0408040158', tipo_cirurgia='Eletiva',
            data_cirurgia=date(2026, 8, 10), hora_cirurgia=day_time(8, 0), assistente='a',
            duracao_prevista='01:00', created_by_user_id=user.id,
            specialty_id=user.specialty_id,
        )
        data.update(values)
        surgery = SurgeryRequest(**data)
        db.session.add(surgery)
        db.session.flush()
        return surgery

    def test_creates_only_missing_snapshots_and_is_idempotent(self):
        with self.app.app_context():
            specialty = Specialty(slug='ortopedia', name='Ortopedia', is_active=True)
            db.session.add(specialty)
            db.session.flush()
            user = User('medico', '012345', 'Medico Teste', role='admin',
                        cns='123456789012345', crm='CRM 1', specialty_id=specialty.id)
            patient = Patient(
                nome='Paciente Teste', prontuario='1', data_nascimento=datetime(2015, 1, 1),
                sexo='F', nome_mae='Mae', cns='987654321098765', cidade='Fortaleza',
                endereco='Rua', estado='CE', contato='85999990000', diagnostico='Fratura',
                cid='S720', specialty_id=specialty.id,
            )
            db.session.add_all([user, patient])
            db.session.flush()
            internacao = self._surgery(patient, user, pdf_filename='a.pdf')
            both = self._surgery(patient, user, pdf_filename='b.pdf', reserva_sangue=True,
                                 quantidade_sangue='1', pdf_hemocomponente='bh.pdf')
            self._surgery(patient, user)
            self._surgery(patient, user, pdf_filename='')
            self._surgery(patient, user, pdf_hemocomponente='sem-reserva.pdf')
            self._surgery(patient, user, pdf_filename='apagada.pdf', sync_deleted=True)
            db.session.commit()

            self.assertEqual(3, migrate_legacy_document_snapshots())
            pairs = sorted(
                (item.surgery_request_id, item.document_type, item.revision)
                for item in GeneratedDocumentSnapshot.query.all()
            )
            self.assertEqual(sorted([
                (internacao.id, 'internacao', 1),
                (both.id, 'internacao', 1),
                (both.id, 'hemocomponente', 1),
            ]), pairs)
            self.assertEqual(0, migrate_legacy_document_snapshots())

            # Snapshot removido logicamente volta a ser criado como nova revisão.
            snapshot = GeneratedDocumentSnapshot.query.filter_by(
                surgery_request_id=internacao.id).one()
            snapshot.sync_deleted = True
            db.session.commit()
            self.assertEqual(1, migrate_legacy_document_snapshots())
            self.assertEqual([1, 2], sorted(
                item.revision for item in GeneratedDocumentSnapshot.query.filter_by(
                    surgery_request_id=internacao.id)))


class FormsCacheLocationTests(AppTestCase):
    def test_mapping_cache_is_written_with_the_local_data(self):
        from src.services.forms_service import get_or_refresh_mapping, load_mapping_cache

        with self.app.app_context():
            mapping = get_or_refresh_mapping('sintetico')
            self.assertTrue((self.root / 'instance' / 'forms_mapping.json').is_file())
            self.assertEqual(mapping, load_mapping_cache())


class SyncSequenceTests(AppTestCase):
    config_overrides = {'SYNC_ENABLED': True, 'SYNC_START_WORKER': False,
                        'SYNC_INTERVAL_SECONDS': 5}
    SOURCE = '00000000-0000-0000-0000-000000000001'

    def _consume(self, *names, consumed=1):
        folder = self.root / 'origem'
        folder.mkdir()
        for name in names:
            (folder / name).write_bytes(b'')
        with self.app.app_context():
            db.session.add(SyncDeviceState(device_uuid=self.SOURCE,
                                           last_consumed_sequence=consumed))
            db.session.commit()
            return sync_service._consume_source(self.SOURCE, folder)

    def test_baseline_enqueues_only_entities_without_versions(self):
        with self.app.app_context():
            db.session.info['sync_applying'] = True  # grava como dado legado, sem eventos
            rows = [
                Specialty(slug=f'legado-{index}', name='Legado', sync_field_versions=raw)
                for index, raw in enumerate(('{}', '', 'invalido', '[1]'))
            ]
            rows.append(Specialty(slug='versionada', name='Ok',
                                  sync_field_versions='{"name":"0000000000001:0:a:b"}'))
            db.session.add_all(rows)
            db.session.commit()
            db.session.info.pop('sync_applying')
            expected = [row.sync_uuid for row in rows[:4]]

            self.assertEqual(4, sync_service.enqueue_baseline())
            queued = SyncOutbox.query.order_by(SyncOutbox.id).all()
            self.assertEqual(expected, [item.entity_uuid for item in queued])
            self.assertEqual(sorted(item.event_order for item in queued),
                             [item.event_order for item in queued])
            self.assertEqual(0, sync_service.enqueue_baseline())

    def test_nothing_new(self):
        self.assertFalse(self._consume('000000000001-a.event', 'ignorar.tmp'))

    def test_gap_is_reported(self):
        with self.assertRaisesRegex(RuntimeError, 'Sequência 2 ausente'):
            self._consume('000000000001-a.event', '000000000003-c.event')

    def test_duplicate_sequence_is_reported(self):
        with self.assertRaisesRegex(RuntimeError, 'Mais de um evento'):
            self._consume('000000000002-a.event', '000000000002-b.event')

    def test_invalid_name_is_reported_when_idle(self):
        with self.assertRaisesRegex(RuntimeError, 'Nome de evento inválido'):
            self._consume('intruso.event')

    def test_expected_event_is_read_before_other_names_are_checked(self):
        with self.assertRaisesRegex(RuntimeError, 'Evento inválido: 000000000002-a.event'):
            self._consume('000000000002-a.event', 'intruso.event')


if __name__ == '__main__':
    unittest.main()
