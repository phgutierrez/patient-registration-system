"""Um evento problemático não pode impedir as estações de trocar solicitações."""
import json
import shutil
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import patch

from src.app import create_app
from src.extensions import db
from src.models.calendar_event_status import CalendarEventStatus
from src.models.patient import Patient
from src.models.specialty import Specialty, SpecialtySettings
from src.models.surgery_request import SurgeryRequest
from src.models.sync import (
    DocumentTemplateArchive, GeneratedDocumentSnapshot, SyncDeviceState, SyncOutbox,
)
from src.models.user import User
from src.sync import sync_service
from src.sync.adapters import SyncAdapter
from tests.test_offline_sync import station_config


class StationsTestCase(unittest.TestCase):
    """Estações reais (um SQLite cada) alternadas no mesmo serviço de sincronização."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.shared = self.root / 'shared'
        self.apps, self.key = {}, None
        self.start('a')
        with self.on('a'):
            specialty = Specialty(slug='ortopedia', name='Ortopedia', is_active=True)
            db.session.add(specialty)
            db.session.flush()
            db.session.add(User('medico', '012345', 'Médico', role='admin', specialty_id=specialty.id))
            db.session.commit()
            sync_service.sync_once()
        self.start('b')
        self.start('c')

    def tearDown(self):
        sync_service.stop()
        for app in self.apps.values():
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
        self.tempdir.cleanup()

    def start(self, name):
        app = create_app(station_config(self.root / name, self.shared))
        self.apps[name] = app
        with app.app_context():
            db.create_all()
        runtime = sync_service.runtime
        if self.key is None:
            self.key = runtime.recovery_key_once
        elif runtime.pairing_required:
            sync_service.pair(self.key)
            with app.app_context():
                sync_service.restore_latest_checkpoint()
                sync_service.sync_once()
        (runtime.local_root / 'recovery.confirmed').write_text('ok', encoding='utf-8')

    def on(self, name):
        sync_service.configure(self.apps[name])
        return self.apps[name].app_context()

    def sync(self, *names):
        result = None
        for name in names:
            with self.on(name):
                result = sync_service.sync_once()
        return result

    def device(self, name):
        path = self.root / name / 'device.json'
        return json.loads(path.read_text(encoding='utf-8'))['device_uuid']

    def events(self, name):
        return sorted((self.shared / 'events' / self.device(name)).glob('*.event'))

    def add_request(self, name, prontuario):
        with self.on(name):
            specialty = Specialty.query.filter_by(slug='ortopedia').one()
            patient = Patient(
                nome=f'Paciente {prontuario}', prontuario=prontuario, data_nascimento=datetime(2015, 1, 1),
                sexo='F', nome_mae='Mãe', cns='987654321098765', cidade='Fortaleza', contato='85',
                diagnostico='d', cid='S720', specialty_id=specialty.id)
            db.session.add(patient)
            db.session.flush()
            surgery = SurgeryRequest(
                patient_id=patient.id, peso=30, sinais_sintomas='s', condicoes_justificativa='c',
                resultados_diagnosticos='r', procedimento_solicitado='p', codigo_procedimento='1',
                tipo_cirurgia='Eletiva', data_cirurgia=date(2026, 12, 1), hora_cirurgia=time(8, 0),
                assistente='a', duracao_prevista='1h', specialty_id=specialty.id,
                created_by_user_id=User.query.filter_by(username='medico').one().id)
            db.session.add(surgery)
            db.session.commit()

    def add_snapshot(self, name, text):
        with self.on(name):
            surgery = SurgeryRequest.query.first()
            revision = GeneratedDocumentSnapshot.query.filter_by(surgery_request_id=surgery.id).count() + 1
            db.session.add(GeneratedDocumentSnapshot(
                surgery_request_id=surgery.id, document_type='internacao', revision=revision,
                output_filename='x.pdf', payload_json=json.dumps({'t': text}), template_id='t',
                template_sha256='h', renderer_version='1'))
            db.session.commit()

    def requests(self, name):
        with self.on(name):
            return sorted(item.patient.prontuario for item in SurgeryRequest.query.all())


class CollisionTests(StationsTestCase):
    def test_same_calendar_event_marked_on_two_stations(self):
        for name, status in (('a', 'REALIZADA'), ('b', 'SUSPENSA')):
            with self.on(name):
                db.session.add(CalendarEventStatus(event_uid='evento-1', status=status))
                db.session.commit()
        self.add_request('a', '100')
        self.add_request('b', '200')
        self.sync('a', 'b', 'c', 'a')
        for name in 'abc':
            with self.subTest(name=name):
                self.assertEqual(['100', '200'], self.requests(name))
                with self.on(name):
                    self.assertEqual('SUSPENSA', CalendarEventStatus.query.one().status)
        # Alterações posteriores continuam chegando, qualquer que seja a origem.
        with self.on('a'):
            CalendarEventStatus.query.one().status = 'PENDENTE'
            db.session.commit()
        self.sync('a', 'b', 'c')
        for name in 'bc':
            with self.on(name):
                self.assertEqual('PENDENTE', CalendarEventStatus.query.one().status)

    def test_same_settings_and_template_created_on_two_stations(self):
        for name in 'ab':
            with self.on(name):
                db.session.add(SpecialtySettings(specialty_id=Specialty.query.one().id, agenda_url=name))
                db.session.add(DocumentTemplateArchive(
                    document_type='internacao', template_id='t', template_sha256='igual', pdf_bytes=b'1'))
                db.session.commit()
        self.add_request('b', '300')
        self.sync('a', 'b', 'c', 'a')
        for name in 'abc':
            with self.subTest(name=name), self.on(name):
                self.assertEqual('b', SpecialtySettings.query.one().agenda_url)
                self.assertEqual(1, DocumentTemplateArchive.query.count())
                self.assertEqual(1, SurgeryRequest.query.count())

    def test_same_pdf_revision_converges_without_losing_documents(self):
        self.add_request('a', '100')
        self.sync('a', 'b', 'c')
        for name in 'cab':
            self.add_snapshot(name, name)
        self.add_snapshot('a', 'a2')
        self.sync('a', 'b', 'c', 'b', 'a', 'c')
        for name in 'abc':
            with self.subTest(name=name), self.on(name):
                rows = GeneratedDocumentSnapshot.query.order_by(GeneratedDocumentSnapshot.revision).all()
                self.assertEqual([(1, 'c'), (2, 'a'), (3, 'b'), (4, 'a2')],
                                 [(row.revision, json.loads(row.payload_json)['t']) for row in rows])


class IsolationTests(StationsTestCase):
    def test_missing_dependency_waits_without_holding_the_queue(self):
        with self.on('a'):
            db.session.info['sync_applying'] = True  # especialidade que nunca foi publicada
            hidden = Specialty(slug='oculta', name='Oculta')
            db.session.add(hidden)
            db.session.commit()
            db.session.info.pop('sync_applying')
            db.session.add(SpecialtySettings(specialty_id=hidden.id, agenda_url='x'))
            db.session.commit()
        self.add_request('a', '100')
        status = self.sync('a', 'b')
        self.assertEqual(['100'], self.requests('b'))
        self.assertEqual((1, 'partial'), (status['retrying'], status['problem']))
        with self.on('a'):
            sync_service.enqueue_baseline()
        self.sync('a')
        status = self.sync('b')
        self.assertEqual((0, None), (status['retrying'], status['problem']))
        with self.on('b'):
            self.assertEqual('x', SpecialtySettings.query.one().agenda_url)

    def test_gap_in_one_station_does_not_block_the_others_and_repair_recovers(self):
        self.add_request('a', '100')
        self.sync('a')
        self.events('a')[-1].rename(self.root / 'perdido')
        self.add_request('a', '101')
        self.sync('a')
        self.add_request('c', '300')
        self.sync('c')
        status = self.sync('b')
        self.assertEqual(['300'], self.requests('b'))
        self.assertEqual('partial', status['problem'])
        with self.on('b'):
            result = sync_service.repair()
            self.assertEqual(0, result['unreadable'])
            self.assertIsNone(sync_service.status()['last_error'])
        self.assertEqual(['101', '300'], self.requests('b'))
        self.add_request('a', '102')
        self.sync('a', 'b')
        self.assertEqual(['101', '102', '300'], self.requests('b'))

    def test_repair_never_accepts_a_tampered_event(self):
        self.add_request('a', '100')
        self.sync('a')
        for path in self.events('a')[-2:]:
            outer = json.loads(path.read_text())
            text = outer['encrypted']['ciphertext']
            outer['encrypted']['ciphertext'] = ('A' if text[0] != 'A' else 'B') + text[1:]
            path.write_text(json.dumps(outer))
        self.assertEqual('partial', self.sync('b')['problem'])
        with self.on('b'):
            self.assertEqual(2, sync_service.repair()['unreadable'])
        self.assertEqual([], self.requests('b'))

    def test_repair_restores_missing_event_from_a_newer_checkpoint(self):
        self.add_request('a', '100')
        for path in (self.shared / 'checkpoints').iterdir():
            path.unlink()
        self.sync('a')
        self.events('a')[-2].unlink()
        self.sync('b')
        self.assertEqual([], self.requests('b'))
        with self.on('b'):
            sync_service.repair()
        self.assertEqual(['100'], self.requests('b'))


def legacy_export(_adapter, obj, reference):
    """Como a v3.1.1 exportava: relacionamento ainda vazio em objeto novo."""
    return getattr(getattr(obj, reference.relationship, None), 'sync_uuid', None)


class MissingReferenceTests(StationsTestCase):
    def test_new_request_carries_patient_specialty_and_author(self):
        self.add_request('a', '100')
        self.sync('a', 'b')
        with self.on('b'):
            surgery = SurgeryRequest.query.one()
            self.assertEqual('100', surgery.patient.prontuario)
            self.assertEqual('ortopedia', surgery.specialty.slug)
            self.assertEqual('ortopedia', surgery.patient.specialty.slug)
            self.assertEqual('medico', surgery.created_by_user.username)

    def test_requests_published_incomplete_by_old_version_are_recovered(self):
        with patch.object(SyncAdapter, 'reference_uuid', legacy_export):
            self.add_request('a', '100')
            self.sync('a')
        with self.on('a'):  # edição posterior não pode ser desfeita pelo reenvio
            SurgeryRequest.query.one().peso = 42
            db.session.commit()
        # O passo de recuperação roda na primeira vez que o sistema atualizado abre.
        with patch.object(sync_service, 'republish_missing_references', return_value=0):
            sync_service._references_checked_for = None
            self.sync('b')
        self.assertEqual([], self.requests('b'))
        sync_service._references_checked_for = None
        self.sync('a')
        status = self.sync('b')
        self.assertEqual((0, None), (status['retrying'], status['problem']))
        with self.on('b'):
            surgery = SurgeryRequest.query.one()
            self.assertEqual(('100', 'ortopedia', 'medico', 42), (
                surgery.patient.prontuario, surgery.patient.specialty.slug,
                surgery.created_by_user.username, surgery.peso))
        with self.on('a'):
            self.assertEqual(0, sync_service.republish_missing_references())


class PublishTests(StationsTestCase):
    def test_restored_database_publishes_with_a_new_identity(self):
        database = self.root / 'a' / 'instance' / 'station.db'
        with self.on('a'):
            db.session.remove()
            db.engine.dispose()
        shutil.copy2(database, self.root / 'backup.db')
        self.add_request('a', '100')
        self.sync('a')
        old = self.device('a')
        with self.on('a'):
            db.session.remove()
            db.engine.dispose()
        shutil.copy2(self.root / 'backup.db', database)
        self.add_request('a', '200')
        self.sync('a', 'b', 'c', 'a')
        self.assertNotEqual(old, self.device('a'))
        for name in 'abc':
            self.assertEqual(['100', '200'], self.requests(name))

    def test_interrupted_publication_resumes(self):
        self.add_request('a', '100')
        with self.on('a'), patch.object(db.session, 'commit', side_effect=RuntimeError('queda')):
            with self.assertRaises(RuntimeError):
                sync_service.sync_once()
        identity = self.device('a')
        self.sync('a', 'b')
        self.assertEqual(identity, self.device('a'))
        self.assertEqual(['100'], self.requests('b'))

    def test_reading_continues_when_writing_is_denied(self):
        self.add_request('a', '100')
        self.sync('a')
        self.add_request('b', '200')
        with self.on('b'), patch.object(sync_service, '_publish_pending', side_effect=PermissionError('negado')):
            with self.assertRaises(PermissionError):
                sync_service.sync_once()
            status = sync_service.status()
        self.assertEqual(('publish', 2), (status['problem'], status['pending']))
        self.assertEqual(['100', '200'], self.requests('b'))

    def test_unreachable_folder_is_reported(self):
        with self.on('b'):
            sync_service.runtime.shared_root = self.root / 'arquivo'
            (self.root / 'arquivo').write_text('x')
            with self.assertRaises(OSError):
                sync_service.sync_once()
            self.assertEqual('share', sync_service.status()['problem'])

    def test_worker_commits_do_not_wake_the_worker(self):
        self.add_request('a', '100')
        with self.on('a'):
            sync_service._wake.clear()
            sync_service.sync_once()
            self.assertFalse(sync_service._wake.is_set())
            db.session.add(CalendarEventStatus(event_uid='x', status='PENDENTE'))
            db.session.commit()
            self.assertTrue(sync_service._wake.is_set())


class AdminPanelTests(StationsTestCase):
    def client(self, role='admin'):
        with self.on('b'):
            user = User.query.one()
            user.role = role
            db.session.commit()
            user_id = user.id
        client = self.apps['b'].test_client()
        with client.session_transaction() as session:
            session['_user_id'], session['_fresh'] = str(user_id), True
            session['desktop_runtime_id'] = self.apps['b'].config['DESKTOP_RUNTIME_ID']
        return client

    def test_panel_explains_the_problem_and_repair_button_works(self):
        self.add_request('a', '100')
        self.sync('a')
        self.events('a')[-1].unlink()
        self.add_request('a', '101')
        self.sync('a', 'b')
        client = self.client()
        page = client.get('/sincronizacao/historico').get_data(as_text=True)
        self.assertIn('Falta um arquivo', page)
        self.assertIn(str(self.shared), page)
        response = client.post('/sincronizacao/reparar', follow_redirects=True)
        self.assertEqual(200, response.status_code)
        self.assertNotIn('Falta um arquivo', response.get_data(as_text=True))
        self.assertEqual(['101'], self.requests('b'))

    def test_repair_requires_administrator(self):
        self.assertEqual(403, self.client('solicitante').post('/sincronizacao/reparar').status_code)


if __name__ == '__main__':
    unittest.main()
