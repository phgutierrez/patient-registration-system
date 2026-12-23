"""Publicação e consumo de eventos criptografados no compartilhamento."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from sqlalchemy.exc import IntegrityError

from src.extensions import db
from src.models.sync import (
    SyncAppliedEvent,
    SyncAuditRevision,
    SyncDeviceState,
    SyncEntityAlias,
    SyncOutbox,
    SyncRetryEvent,
)

from .adapters import DeferredDependency, adapters_by_name, decode_value, encode_value
from .clock import HybridLogicalClock
from .crypto import SyncCryptoError, decrypt_json, encrypt_json
from .runtime import SyncRuntime, initialize_runtime, replace_device_uuid


logger = logging.getLogger(__name__)


def _canonical_json(value: dict) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':')
    ).encode('utf-8')


RETRY_INTERVAL_SECONDS = 60

# Falhas de um evento específico: ele vai para a retentativa e a fila segue.
# Erros do banco (ex.: "database is locked") ficam de fora de propósito: são
# passageiros e o mesmo evento deve ser relido no próximo ciclo.
EVENT_ERRORS = (RuntimeError, ValueError, KeyError, TypeError)


class SyncService:
    def __init__(self):
        self.app = None
        self.runtime: SyncRuntime | None = None
        self.clock = HybridLogicalClock('local')
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._run_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._last_error: str | None = None
        self._problem: str | None = None  # 'share', 'publish' ou 'partial'
        self._last_success_at: datetime | None = None
        self._cycle = threading.local()
        self._last_retry = 0.0
        self._tables_ready_for = None
        self._references_checked_for = None

    def configure(self, app) -> SyncRuntime:
        self.app = app
        self.runtime = initialize_runtime(app.config)
        self.clock = HybridLogicalClock(self.runtime.device_uuid)
        app.extensions['offline_sync'] = self
        with self._status_lock:
            self._last_error = self._problem = None
        self._last_retry = 0.0
        if (
            self.runtime.ready
            and app.config.get('SYNC_START_WORKER', True)
            and not app.config.get('TESTING', False)
        ):
            self.start()
        return self.runtime

    def next_event_identity(self) -> tuple[str, str]:
        return self.clock.next()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._worker,
            name='patient-registration-sync',
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout)

    def wake(self) -> None:
        self._wake.set()

    def in_cycle(self) -> bool:
        """Verdadeiro na thread que está executando um ciclo de sincronização."""
        return getattr(self._cycle, 'active', False)

    def _ensure_local_tables(self) -> None:
        """Cria as tabelas locais novas em bancos de versões anteriores."""
        if self._tables_ready_for is self.app:
            return
        for model in (SyncEntityAlias, SyncRetryEvent):
            model.__table__.create(db.engine, checkfirst=True)
        self._tables_ready_for = self.app

    def pair(self, recovery_key: str) -> None:
        if not self.runtime:
            raise RuntimeError('Sincronização ainda não inicializada.')
        self.runtime.pair(recovery_key)
        self.clock = HybridLogicalClock(self.runtime.device_uuid)

    def enqueue_baseline(self) -> int:
        """Coloca registros legados ainda sem versão na outbox inicial.

        O método é idempotente: entidades que já possuem qualquer versão de
        campo foram criadas localmente pelos hooks ou recebidas da rede.
        """
        if not self.app or not self.runtime or not self.runtime.ready:
            return 0
        from src.models.sync import new_sync_uuid

        created = 0
        db.session.info['sync_applying'] = True
        try:
            for adapter in adapters_by_name().values():
                model = adapter.model
                # Roda a cada inicialização: lê só id e versões e carrega o
                # objeto completo apenas para o que ainda precisa entrar na fila.
                pending = [
                    row_id for row_id, raw in db.session.query(
                        model.id, model.sync_field_versions,
                    ).order_by(model.id).all()
                    if not model.parse_field_versions(raw)
                ]
                for row_id in pending:
                    obj = db.session.get(model, row_id)
                    if not obj.sync_uuid:
                        obj.sync_uuid = new_sync_uuid()
                    event_order, event_uuid = self.next_event_identity()
                    selected = set(adapter.event_fields)
                    changes = adapter.export(obj, selected)
                    changes['_deleted'] = bool(obj.sync_deleted)
                    versions = {name: event_order for name in changes}
                    obj.set_sync_field_versions(versions)
                    obj.sync_updated_at = datetime.utcnow()
                    payload = {
                        'event_uuid': event_uuid,
                        'event_order': event_order,
                        'entity_type': adapter.entity_type,
                        'entity_uuid': obj.sync_uuid,
                        'changes': changes,
                        'field_versions': versions,
                    }
                    db.session.add(SyncOutbox(
                        event_uuid=event_uuid,
                        event_order=event_order,
                        entity_type=adapter.entity_type,
                        entity_uuid=obj.sync_uuid,
                        payload_json=json.dumps(
                            payload, ensure_ascii=False, sort_keys=True,
                            separators=(',', ':'),
                        ),
                    ))
                    created += 1
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        finally:
            db.session.info.pop('sync_applying', None)
        if created:
            logger.info('Baseline de sincronização criado com %s entidade(s).', created)
            self.wake()
        return created

    def republish_missing_references(self) -> int:
        """Reenvia itens que versões até a 3.1.1 publicaram sem as referências.

        Solicitações novas saíam sem paciente, especialidade e autor, e as outras
        estações não conseguiam gravá-las. O item vai completo, com as versões
        originais de cada campo; só as referências corrigidas recebem versão
        nova. Por isso rodar de novo não reenvia nada.
        """
        rows = db.session.query(SyncOutbox.entity_type, SyncOutbox.payload_json).filter(
            SyncOutbox.published_at.isnot(None),
            SyncOutbox.payload_json.like('%\\_uuid":null%', escape='\\'),
        ).all()
        suspects: dict[str, dict[str, dict[str, str]]] = {}
        for entity_type, raw in rows:
            payload = json.loads(raw)
            adapter = adapters_by_name().get(entity_type)
            for name in (adapter._reference_by_event if adapter else ()):
                if name in payload['changes'] and payload['changes'][name] is None:
                    suspects.setdefault(entity_type, {}).setdefault(
                        payload['entity_uuid'], {},
                    )[name] = payload['field_versions'].get(name)
        created = 0
        # Mesma ordem dos adaptadores: o item referenciado vai antes.
        for entity_type, adapter in adapters_by_name().items():
            for entity_uuid, published in suspects.get(entity_type, {}).items():
                obj = adapter.find(entity_uuid)
                if obj is None:
                    continue
                versions = obj.get_sync_field_versions()
                changes = adapter.export(obj, set(adapter.event_fields))
                fixed = [
                    name for name, version in published.items()
                    if changes[name] is not None and versions.get(name) == version
                ]
                if not fixed:
                    continue
                event_order, event_uuid = self.next_event_identity()
                versions.update({name: event_order for name in fixed})
                changes = {name: value for name, value in changes.items() if name in versions}
                if '_deleted' in versions:
                    changes['_deleted'] = bool(obj.sync_deleted)
                db.session.info['sync_applying'] = True
                try:
                    obj.set_sync_field_versions(versions)
                    db.session.add(SyncOutbox(
                        event_uuid=event_uuid,
                        event_order=event_order,
                        entity_type=entity_type,
                        entity_uuid=obj.sync_uuid,
                        payload_json=_canonical_json({
                            'event_uuid': event_uuid,
                            'event_order': event_order,
                            'entity_type': entity_type,
                            'entity_uuid': obj.sync_uuid,
                            'changes': changes,
                            'field_versions': {name: versions[name] for name in changes},
                        }).decode('utf-8'),
                    ))
                    db.session.commit()
                finally:
                    db.session.info.pop('sync_applying', None)
                created += 1
        if created:
            logger.info('Reenvio de referências ausentes: %s item(ns).', created)
        return created

    def _worker(self) -> None:
        interval = max(
            2,
            int(self.app.config.get('SYNC_INTERVAL_SECONDS', 5)),
        )
        while not self._stop.is_set():
            try:
                self.sync_once()
            except Exception:
                logger.exception('Ciclo de sincronização falhou.')
            self._wake.wait(interval)
            self._wake.clear()

    def sync_once(self) -> dict:
        if not self.app or not self.runtime or not self.runtime.ready:
            return self.status()
        if not self._run_lock.acquire(blocking=False):
            return self.status()
        try:
            self._cycle.active = True
            with self.app.app_context():
                self._ensure_local_tables()
                if self._references_checked_for is not self.app:
                    self.republish_missing_references()
                    self._references_checked_for = self.app
                self._run_cycle()
        finally:
            self._cycle.active = False
            self._run_lock.release()
        return self.status()

    def _run_cycle(self) -> None:
        """Publica e consome. Falha ao publicar não impede receber dados."""
        publish_error = None
        try:
            self._publish_pending()
        except Exception as exc:
            db.session.rollback()
            publish_error = exc
        try:
            failures = self._consume_available()
            retrying = self._retry_events()
            if publish_error is None:
                self._maybe_write_checkpoint()
        except Exception as exc:
            db.session.rollback()
            self._set_status('share' if isinstance(exc, OSError) else 'partial', exc)
            raise
        if publish_error is not None:
            self._set_status('publish', publish_error)
            raise publish_error
        if failures:
            self._set_status('partial', next(iter(failures.values())))
        elif retrying:
            self._set_status(
                'partial', f'{retrying} alteração(ões) recebida(s) aguardando nova tentativa.'
            )
        else:
            self._set_status(None, None)

    def _set_status(self, problem: str | None, error) -> None:
        with self._status_lock:
            self._problem = problem
            self._last_error = str(error)[:500] if error else None
            if problem is None:
                self._last_success_at = datetime.utcnow()

    def _checkpoint_payload(self) -> dict:
        entities = []
        for adapter in adapters_by_name().values():
            for obj in adapter.model.query.order_by(adapter.model.id).all():
                selected = set(adapter.event_fields)
                changes = adapter.export(obj, selected)
                changes['_deleted'] = bool(obj.sync_deleted)
                versions = obj.get_sync_field_versions()
                event_order = max(versions.values(), default=self.clock.next()[0])
                synthetic_uuid = str(uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f'{self.runtime.deployment_id}:{adapter.entity_type}:{obj.sync_uuid}:checkpoint',
                ))
                entities.append({
                    'event_uuid': synthetic_uuid,
                    'event_order': event_order,
                    'entity_type': adapter.entity_type,
                    'entity_uuid': obj.sync_uuid,
                    'changes': changes,
                    'field_versions': {
                        name: versions.get(name, event_order) for name in changes
                    },
                })
        return {
            'format': 1,
            'deployment_id': self.runtime.deployment_id,
            'created_at': datetime.utcnow().isoformat() + 'Z',
            'entities': entities,
        }

    def _maybe_write_checkpoint(self) -> None:
        assert self.runtime and self.runtime.shared_root and self.runtime.master_key
        checkpoint_dir = self.runtime.shared_root / 'checkpoints'
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        latest = max(checkpoint_dir.glob('*.checkpoint'), key=lambda p: p.stat().st_mtime, default=None)
        if latest and time.time() - latest.stat().st_mtime < 3600:
            return
        lock = checkpoint_dir / '.checkpoint-lock'
        try:
            lock.mkdir()
        except FileExistsError:
            return
        try:
            latest = max(checkpoint_dir.glob('*.checkpoint'), key=lambda p: p.stat().st_mtime, default=None)
            if latest and time.time() - latest.stat().st_mtime < 3600:
                return
            payload = self._checkpoint_payload()
            header = {
                'format': 1,
                'deployment_id': self.runtime.deployment_id,
                'source_device_uuid': self.runtime.device_uuid,
                'kind': 'checkpoint',
            }
            outer = {
                'header': header,
                'encrypted': encrypt_json(self.runtime.master_key, payload, header),
            }
            stamp = datetime.utcnow().strftime('%Y%m%dT%H%M%S%fZ')
            final_path = checkpoint_dir / (
                f'{stamp}-{self.runtime.device_uuid}.checkpoint'
            )
            temporary = checkpoint_dir / f'.{uuid.uuid4().hex}.tmp'
            encoded = _canonical_json(outer)
            with temporary.open('wb') as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, final_path)
            logger.info('Checkpoint criptografado criado com %s entidade(s).', len(payload['entities']))
        finally:
            try:
                lock.rmdir()
            except OSError:
                pass

    def restore_latest_checkpoint(self, force: bool = False) -> int:
        """``force`` reaplica entidades já restauradas de um checkpoint anterior."""
        if not self.runtime or not self.runtime.ready:
            return 0
        self._ensure_local_tables()
        checkpoint_dir = self.runtime.shared_root / 'checkpoints'
        if not checkpoint_dir.is_dir():
            return 0
        candidates = sorted(checkpoint_dir.glob('*.checkpoint'), reverse=True)
        if not candidates:
            return 0
        path = candidates[0]
        try:
            outer = json.loads(path.read_text(encoding='utf-8'))
            header = outer['header']
            if header.get('deployment_id') != self.runtime.deployment_id:
                raise RuntimeError('Checkpoint pertence a outra implantação.')
            payload = decrypt_json(self.runtime.master_key, outer['encrypted'], header)
        except (OSError, ValueError, KeyError, SyncCryptoError) as exc:
            raise RuntimeError('Checkpoint ausente, truncado ou adulterado.') from exc
        entities = payload.get('entities')
        if not isinstance(entities, list):
            raise RuntimeError('Checkpoint não contém uma lista de entidades válida.')
        applied = 0
        for sequence, entity in enumerate(entities, start=1):
            if self._apply_or_queue(entity, 'checkpoint', sequence, force=force):
                applied += 1
            db.session.commit()
        logger.info('Checkpoint restaurado com %s entidade(s).', applied)
        return applied

    def status(self) -> dict:
        pending = retrying = None
        if self.app:
            try:
                with self.app.app_context():
                    pending = SyncOutbox.query.filter_by(published_at=None).count()
                    if self._tables_ready_for is self.app:
                        retrying = SyncRetryEvent.query.count()
            except Exception:
                logger.debug('Contagem da fila de sincronização indisponível.', exc_info=True)
        runtime = self.runtime
        with self._status_lock:
            return {
                'enabled': bool(runtime and runtime.enabled),
                'ready': bool(runtime and runtime.ready),
                'pairing_required': bool(runtime and runtime.pairing_required),
                'pending': pending,
                'retrying': retrying,
                'problem': self._problem,
                'last_error': self._last_error or (runtime.error if runtime else None),
                'last_success_at': (
                    self._last_success_at.isoformat() + 'Z'
                    if self._last_success_at else None
                ),
                'device_uuid': runtime.device_uuid if runtime else None,
            }

    def _device_state(self, device_uuid: str) -> SyncDeviceState:
        state = SyncDeviceState.query.filter_by(device_uuid=device_uuid).first()
        if state is None:
            state = SyncDeviceState(device_uuid=device_uuid)
            db.session.add(state)
            db.session.flush()
        return state

    def _publish_pending(self) -> None:
        assert self.runtime and self.runtime.shared_root and self.runtime.master_key
        event_dir = (
            self.runtime.shared_root / 'events' / self.runtime.device_uuid
        )
        event_dir.mkdir(parents=True, exist_ok=True)
        pending = (
            SyncOutbox.query
            .filter_by(published_at=None)
            .order_by(SyncOutbox.id.asc())
            .all()
        )
        if not pending:
            return
        event_dir = self._reconcile_own_directory(event_dir, pending[0])
        for row in pending:
            state = self._device_state(self.runtime.device_uuid)
            sequence = state.last_published_sequence + 1
            header = {
                'format': 1,
                'deployment_id': self.runtime.deployment_id,
                'source_device_uuid': self.runtime.device_uuid,
                'sequence': sequence,
                'previous_hash': state.last_published_hash,
                'event_uuid': row.event_uuid,
            }
            payload = json.loads(row.payload_json)
            outer = {
                'header': header,
                'encrypted': encrypt_json(
                    self.runtime.master_key, payload, header
                ),
            }
            encoded = _canonical_json(outer)
            current_hash = hashlib.sha256(encoded).hexdigest()
            final_path = event_dir / f'{sequence:012d}-{row.event_uuid}.event'

            if final_path.exists():
                # Publicação interrompida antes do commit local: o arquivo já
                # está na pasta (cada cifragem gera bytes diferentes).
                encoded = final_path.read_bytes()
                published, _ = self._open_event(final_path, encoded)
                if published != header:
                    raise RuntimeError(
                        f'Colisão de sequência no dispositivo {self.runtime.device_uuid}.'
                    )
                current_hash = hashlib.sha256(encoded).hexdigest()
            else:
                temporary = event_dir / (
                    f'.{sequence:012d}-{uuid.uuid4().hex}.tmp'
                )
                with temporary.open('wb') as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, final_path)

            state.last_published_sequence = sequence
            state.last_published_hash = current_hash
            state.last_seen_at = datetime.utcnow()
            row.published_at = datetime.utcnow()
            row.publish_attempts += 1
            row.last_error = None
            db.session.commit()

    def _reconcile_own_directory(self, event_dir: Path, first_pending) -> Path:
        """Confere se a pasta desta estação continua de onde o banco local parou.

        Se houver eventos que este banco não publicou (banco restaurado de um
        backup ou perfil do Windows clonado), a identidade não é mais exclusiva:
        a estação passa a publicar com uma nova e lê os eventos antigos como os
        de qualquer outra.
        """
        state = self._device_state(self.runtime.device_uuid)
        last = state.last_published_sequence
        ahead = [
            path for sequence, paths in self._index_events(event_dir)[0].items()
            if sequence > last for path in paths
        ]
        resumed = f'{last + 1:012d}-{first_pending.event_uuid}.event'
        if not ahead or [path.name for path in ahead] == [resumed]:
            return event_dir
        state.last_consumed_sequence = last
        state.last_consumed_hash = state.last_published_hash
        db.session.commit()
        self.runtime.device_uuid = replace_device_uuid(self.runtime.local_root)
        self.clock.device_uuid = self.runtime.device_uuid
        logger.warning('A identidade desta estação já estava em uso; uma nova foi criada.')
        event_dir = event_dir.with_name(self.runtime.device_uuid)
        event_dir.mkdir(parents=True, exist_ok=True)
        return event_dir

    @staticmethod
    def _index_events(source_dir: Path) -> tuple[dict[int, list[Path]], list[str]]:
        """Lista a pasta uma única vez: (sequência → arquivos, nomes inválidos)."""
        index: dict[int, list[Path]] = {}
        invalid = []
        with os.scandir(source_dir) as entries:
            names = sorted(entry.name for entry in entries if entry.name.endswith('.event'))
        for name in names:
            try:
                index.setdefault(int(name.split('-', 1)[0]), []).append(source_dir / name)
            except ValueError:
                invalid.append(name)
        return index, invalid

    def _foreign_sources(self) -> list[Path]:
        """Pastas de eventos das outras estações (os próprios já estão no banco)."""
        events_root = self.runtime.shared_root / 'events'
        events_root.mkdir(parents=True, exist_ok=True)
        return sorted(
            (path for path in events_root.iterdir()
             if path.is_dir() and path.name != self.runtime.device_uuid),
            key=lambda path: path.name,
        )

    def _consume_available(self) -> dict[str, str]:
        """Lê os eventos novos de cada estação. Devolve as falhas por estação."""
        assert self.runtime and self.runtime.shared_root
        remaining = max(
            100,
            int(self.app.config.get('SYNC_MAX_EVENTS_PER_CYCLE', 5000)),
        )
        failures: dict[str, str] = {}
        for source_dir in self._foreign_sources():
            source = source_dir.name
            try:
                index = self._index_events(source_dir)
                while remaining > 0 and self._consume_source(source, source_dir, index):
                    remaining -= 1
                    self._last_retry = 0.0  # chegou dado novo: vale tentar os pendentes
                self._record_source_error(source, None)
            except Exception as exc:
                # O problema de uma estação não pode parar a leitura das outras.
                db.session.rollback()
                failures[source] = str(exc)[:500]
                logger.warning('Leitura da estação %s interrompida: %s', source, failures[source])
                self._record_source_error(source, failures[source])
        if remaining <= 0:
            logger.info('Limite de eventos do ciclo atingido; o restante segue no próximo.')
        return failures

    def _record_source_error(self, source_uuid: str, message: str | None) -> None:
        state = self._device_state(source_uuid)
        if state.last_error != message or db.session.new:
            state.last_error = message
            db.session.commit()

    def _open_event(self, path: Path, encoded: bytes) -> tuple[dict, dict]:
        """Valida a autenticidade do arquivo e devolve (cabeçalho, conteúdo)."""
        try:
            outer = json.loads(encoded.decode('utf-8'))
            header, encrypted = outer['header'], outer['encrypted']
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f'Evento inválido: {path.name}') from exc
        try:
            return header, decrypt_json(self.runtime.master_key, encrypted, header)
        except (KeyError, SyncCryptoError) as exc:
            raise RuntimeError(f'Falha de integridade em {path.name}: {exc}') from exc

    def _consume_source(self, source_uuid: str, source_dir: Path, index=None) -> bool:
        by_sequence, invalid = index or self._index_events(source_dir)
        state = self._device_state(source_uuid)
        sequence = state.last_consumed_sequence + 1
        candidates = by_sequence.get(sequence, [])
        if not candidates:
            if invalid:
                raise RuntimeError(f'Nome de evento inválido em {source_uuid}: {invalid[0]}')
            if any(value > sequence for value in by_sequence):
                raise RuntimeError(
                    f'Sequência {sequence} ausente ou removida em {source_uuid}.'
                )
            return False
        if len(candidates) != 1:
            raise RuntimeError(
                f'Mais de um evento ocupa a sequência {sequence} de {source_uuid}.'
            )

        path = candidates[0]
        encoded = path.read_bytes()
        header, payload = self._open_event(path, encoded)
        expected = {
            'deployment_id': self.runtime.deployment_id,
            'source_device_uuid': source_uuid,
            'sequence': sequence,
            'previous_hash': state.last_consumed_hash,
        }
        for key, value in expected.items():
            if header.get(key) != value:
                raise RuntimeError(
                    f'Cadeia de eventos inválida em {source_uuid}, sequência {sequence}.'
                )

        self.clock.observe(payload.get('event_order', ''))
        self._apply_or_queue(payload, source_uuid, sequence)
        self._advance(source_uuid, sequence, hashlib.sha256(encoded).hexdigest())
        return True

    def _advance(self, source_uuid: str, sequence: int, current_hash: str) -> None:
        state = self._device_state(source_uuid)
        state.last_consumed_sequence = sequence
        state.last_consumed_hash = current_hash
        state.last_seen_at = datetime.utcnow()
        state.last_error = None
        db.session.commit()

    def _apply_or_queue(
        self, payload: dict, source_uuid: str, sequence: int, force: bool = False,
    ) -> bool:
        """Aplica o evento ou o guarda para nova tentativa, sem perdê-lo.

        Não faz commit: quem chama grava junto o avanço da sequência.
        """
        try:
            self._apply_payload(payload, source_uuid, sequence, force=force)
            return True
        except EVENT_ERRORS as exc:
            db.session.rollback()
            event_uuid = str(payload.get('event_uuid') or f'{source_uuid[:20]}:{sequence}')
            reason = str(exc)[:500] or type(exc).__name__
            row = SyncRetryEvent.query.filter_by(event_uuid=event_uuid).first()
            if row is None:
                row = SyncRetryEvent(
                    event_uuid=event_uuid,
                    source_device_uuid=source_uuid,
                    source_sequence=sequence,
                )
                db.session.add(row)
            row.payload_json = json.dumps(payload, ensure_ascii=False)
            row.reason = reason
            logger.warning(
                'Evento de %s guardado para nova tentativa: %s',
                payload.get('entity_type'), reason,
            )
            return False

    def _retry_events(self, force: bool = False) -> int:
        """Tenta de novo os eventos guardados. Devolve quantos continuam pendentes."""
        ids = [row_id for (row_id,) in db.session.query(SyncRetryEvent.id).order_by(SyncRetryEvent.id)]
        now = time.monotonic()
        if not ids or (not force and self._last_retry and now - self._last_retry < RETRY_INTERVAL_SECONDS):
            return len(ids)
        self._last_retry = now
        progress = True
        while ids and progress:  # um evento aplicado pode liberar outro
            progress = False
            for row_id in list(ids):
                row = db.session.get(SyncRetryEvent, row_id)
                try:
                    self._apply_payload(
                        json.loads(row.payload_json), row.source_device_uuid,
                        row.source_sequence, force=row.source_device_uuid == 'checkpoint',
                    )
                    db.session.delete(row)
                    db.session.commit()
                    ids.remove(row_id)
                    progress = True
                except EVENT_ERRORS as exc:
                    db.session.rollback()
                    row = db.session.get(SyncRetryEvent, row_id)
                    reason = str(exc)[:500] or type(exc).__name__
                    if row.reason != reason:
                        row.reason = reason
                        db.session.commit()
        return len(ids)

    def repair(self) -> dict:
        """Recupera a leitura de estações com arquivos faltando ou repetidos.

        Reaplica o checkpoint mais recente e todo evento autenticado ainda não
        lido, mesmo fora da sequência; as versões por campo garantem o resultado
        em qualquer ordem. Nenhum arquivo é alterado ou apagado.
        """
        if not self.app or not self.runtime or not self.runtime.ready:
            raise RuntimeError('A sincronização não está pronta nesta estação.')
        if not self._run_lock.acquire(timeout=60):
            raise RuntimeError('Há uma sincronização em andamento. Tente novamente em instantes.')
        result = {'events': 0, 'unreadable': 0, 'sources': 0}
        try:
            self._cycle.active = True
            with self.app.app_context():
                self._ensure_local_tables()
                try:
                    self.restore_latest_checkpoint(force=True)
                except RuntimeError as exc:  # os eventos ainda podem bastar
                    db.session.rollback()
                    logger.warning('Reparo sem checkpoint: %s', exc)
                for source_dir in self._foreign_sources():
                    index = self._index_events(source_dir)
                    try:
                        while self._consume_source(source_dir.name, source_dir, index):
                            result['events'] += 1
                    except RuntimeError as exc:
                        db.session.rollback()
                        logger.warning('Reparando %s: %s', source_dir.name, exc)
                        self._salvage_source(source_dir, index[0], result)
                        result['sources'] += 1
                self._retry_events(force=True)
                logger.info('Reparo da sincronização concluído: %s', result)
        finally:
            self._cycle.active = False
            self._run_lock.release()
        self.sync_once()
        return result

    def _salvage_source(self, source_dir: Path, by_sequence: dict, result: dict) -> None:
        source = source_dir.name
        consumed = self._device_state(source).last_consumed_sequence
        for sequence in sorted(value for value in by_sequence if value > consumed):
            last_hash = ''
            for path in by_sequence[sequence]:
                encoded = path.read_bytes()
                last_hash = hashlib.sha256(encoded).hexdigest()
                try:
                    header, payload = self._open_event(path, encoded)
                    if (
                        header.get('deployment_id') != self.runtime.deployment_id
                        or header.get('source_device_uuid') != source
                        or header.get('sequence') != sequence
                    ):
                        raise RuntimeError(f'Cabeçalho não confere: {path.name}')
                except RuntimeError as exc:
                    logger.warning('Evento ignorado no reparo: %s', exc)
                    result['unreadable'] += 1
                    continue
                self.clock.observe(payload.get('event_order', ''))
                self._apply_or_queue(payload, source, sequence)
                db.session.commit()
                result['events'] += 1
            self._advance(source, sequence, last_hash)

    def overview(self) -> dict:
        """Situação de cada estação para o painel do administrador."""
        runtime = self.runtime
        data = {'status': self.status(), 'shared_root': str(runtime.shared_root or ''),
                'devices': [], 'retries': [], 'share_error': None}
        if not runtime.ready:
            return data
        self._ensure_local_tables()
        states = {state.device_uuid: state for state in SyncDeviceState.query.all()}
        own = states.get(runtime.device_uuid)
        data['own_published'] = own.last_published_sequence if own else 0
        try:
            for source_dir in self._foreign_sources():
                state = states.get(source_dir.name)
                data['devices'].append({
                    'uuid': source_dir.name,
                    'available': max(self._index_events(source_dir)[0], default=0),
                    'consumed': state.last_consumed_sequence if state else 0,
                    'last_seen_at': state.last_seen_at if state else None,
                    'error': state.last_error if state else None,
                })
        except OSError as exc:
            data['share_error'] = str(exc)
        data['retries'] = SyncRetryEvent.query.order_by(SyncRetryEvent.id).limit(50).all()
        return data

    def _apply_payload(
        self, payload: dict, source_uuid: str, sequence: int, force: bool = False,
    ) -> None:
        event_uuid = str(payload['event_uuid'])
        already_applied = SyncAppliedEvent.query.filter_by(event_uuid=event_uuid).first()
        if already_applied and not force:
            return
        adapter = adapters_by_name().get(payload.get('entity_type'))
        if adapter is None:
            raise RuntimeError(
                f"Tipo de entidade desconhecido: {payload.get('entity_type')}"
            )
        changes = payload.get('changes')
        incoming_versions = payload.get('field_versions')
        if not isinstance(changes, dict) or not isinstance(incoming_versions, dict):
            raise RuntimeError('Evento sem alterações ou versões válidas.')

        db.session.info['sync_applying'] = True
        try:
            obj, _ = adapter.find_or_create(str(payload['entity_uuid']), changes)
            versions = obj.get_sync_field_versions()
            for field_name, encoded_value in changes.items():
                incoming_order = str(
                    incoming_versions.get(field_name) or payload['event_order']
                )
                previous_order = versions.get(field_name)
                accepted = previous_order is None or incoming_order > previous_order
                previous_value = None
                if field_name == '_deleted':
                    previous_value = bool(obj.sync_deleted)
                elif field_name in adapter._reference_by_event:
                    reference = adapter._reference_by_event[field_name]
                    previous_value = adapter.reference_uuid(obj, reference)
                elif field_name in adapter.fields:
                    previous_value = getattr(obj, field_name)

                if accepted:
                    resolved_value = self._prepare_unique_value(
                        adapter.entity_type,
                        obj,
                        field_name,
                        decode_value(encoded_value),
                        incoming_order,
                    )
                    if field_name == '_deleted':
                        obj.sync_deleted = bool(encoded_value)
                    elif field_name in adapter._reference_by_event:
                        adapter.apply_reference(obj, field_name, encoded_value)
                    elif field_name in adapter.fields:
                        setattr(obj, field_name, resolved_value)
                    versions[field_name] = incoming_order

                if (
                    previous_order and previous_order != incoming_order
                    and previous_value != decode_value(encoded_value)
                ):
                    db.session.add(SyncAuditRevision(
                        event_uuid=event_uuid,
                        entity_type=adapter.entity_type,
                        entity_uuid=obj.sync_uuid,
                        field_name=field_name,
                        previous_value_json=json.dumps(
                            encode_value(previous_value), ensure_ascii=False
                        ),
                        incoming_value_json=json.dumps(
                            encoded_value, ensure_ascii=False
                        ),
                        previous_order=previous_order,
                        incoming_order=incoming_order,
                        accepted=accepted,
                    ))

            obj.set_sync_field_versions(versions)
            obj.sync_updated_at = datetime.utcnow()
            if adapter.entity_type == 'generated_document':
                self._rank_revisions(obj)
            db.session.flush()
            if adapter.entity_type == 'patient':
                self._canonicalize_patient(obj, payload['event_order'])
            if not already_applied:
                db.session.add(SyncAppliedEvent(
                    event_uuid=event_uuid,
                    source_device_uuid=source_uuid,
                    source_sequence=sequence,
                    event_order=str(payload['event_order']),
                ))
            db.session.flush()
        except IntegrityError as exc:
            db.session.rollback()
            constraint = str(getattr(exc, 'orig', exc)).split('[SQL:', 1)[0][:240]
            logger.warning(
                'Restrição local ao aplicar sync: entidade=%s motivo=%s',
                adapter.entity_type,
                constraint,
            )
            raise RuntimeError(
                f'Não foi possível restaurar {adapter.entity_type}: {constraint}'
            ) from exc
        finally:
            db.session.info.pop('sync_applying', None)

    @staticmethod
    def _rank_revisions(snapshot) -> None:
        """Numera os PDFs da mesma solicitação pela ordem de criação.

        Duas estações podem emitir a "revisão N" ao mesmo tempo. A ordem dos
        eventos é igual em todas, portanto a numeração final também é.
        """
        from src.models.sync import GeneratedDocumentSnapshot as Snapshot

        if snapshot.surgery_request_id is None or snapshot.document_type is None:
            return
        with db.session.no_autoflush:
            rows = Snapshot.query.filter_by(
                surgery_request_id=snapshot.surgery_request_id,
                document_type=snapshot.document_type,
            ).all()
            if snapshot not in rows:
                rows.append(snapshot)
            rows.sort(key=lambda row: (
                row.get_sync_field_versions().get('revision', ''), row.sync_uuid,
            ))
            wanted = {row: number for number, row in enumerate(rows, start=1)}
            moved = [row for row, number in wanted.items()
                     if row is not snapshot and row.revision != number]
            if moved and snapshot.id is not None:
                moved.append(snapshot)
            # Duas etapas (negativo → final) para não repetir um número no caminho.
            for sign in (-1, 1):
                for row in moved:
                    db.session.execute(
                        db.update(Snapshot).where(Snapshot.id == row.id)
                        .values(revision=sign * wanted[row])
                        .execution_options(synchronize_session=False)
                    )
            for row in moved:
                db.session.refresh(row, ['revision'])
            snapshot.revision = wanted[snapshot]

    def _prepare_unique_value(
        self,
        entity_type: str,
        obj,
        field_name: str,
        value,
        incoming_order: str,
    ):
        if entity_type != 'user' or not value:
            return value
        from src.models.user import User

        if field_name not in {'username', 'cns', 'crm'}:
            return value
        other = User.query.filter(
            getattr(User, field_name) == value,
            User.sync_uuid != obj.sync_uuid,
        ).first()
        if other is None:
            return value
        other_versions = other.get_sync_field_versions()
        if other_versions.get(field_name, '') > incoming_order:
            if field_name == 'username':
                suffix = obj.sync_uuid.replace('-', '')[:10]
                return f'conflito-{suffix}'
            return None
        if field_name == 'username':
            suffix = other.sync_uuid.replace('-', '')[:10]
            other.username = f'conflito-{suffix}'
        else:
            setattr(other, field_name, None)
        other_versions[field_name] = incoming_order
        other.set_sync_field_versions(other_versions)
        return value

    def _canonicalize_patient(self, patient, event_order: str) -> None:
        if not patient.prontuario or patient.sync_deleted:
            return
        from src.models.patient import Patient

        other = Patient.query.filter(
            Patient.id != patient.id,
            Patient.specialty_id == patient.specialty_id,
            Patient.prontuario == patient.prontuario,
            Patient.sync_deleted.is_(False),
        ).first()
        if other is None:
            return
        other_versions = other.get_sync_field_versions()
        patient_versions = patient.get_sync_field_versions()
        canonical_order = max(
            event_order,
            other_versions.get('prontuario', ''),
            patient_versions.get('prontuario', ''),
        )
        if other_versions.get('prontuario', '') > patient_versions.get(
            'prontuario', event_order
        ):
            winner, loser = other, patient
        else:
            winner, loser = patient, other

        loser.superseded_by_uuid = winner.sync_uuid
        loser.sync_deleted = True
        loser_versions = loser.get_sync_field_versions()
        loser_versions['superseded_by_uuid'] = canonical_order
        loser_versions['_deleted'] = canonical_order
        loser.set_sync_field_versions(loser_versions)
        loser.sync_updated_at = datetime.utcnow()

        # Limpa uma referência antiga caso o registro vencedor tenha sido
        # comparado anteriormente com outra cópia. O mesmo order em todas as
        # estações mantém a decisão convergente.
        winner.superseded_by_uuid = None
        winner_versions = winner.get_sync_field_versions()
        winner_versions['superseded_by_uuid'] = canonical_order
        winner.set_sync_field_versions(winner_versions)
        winner.sync_updated_at = datetime.utcnow()


sync_service = SyncService()
