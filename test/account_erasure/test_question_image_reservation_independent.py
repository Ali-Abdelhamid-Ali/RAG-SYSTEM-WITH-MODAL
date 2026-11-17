"""Synthetic SQLite/file race; no MariaDB or external services."""
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence
from scr.integrations.assistant_mobile.question_image_reservation import (
    GuardedQuestionImageStager, QuestionImageReservation, erase_reserved_image, reserve_image,
)
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, _key


class ReservationRaceTest(unittest.TestCase):
    def test_old_principal_epoch_is_rejected_before_reservation(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileMobileImageStore(directory, min_free_bytes=0, sweep_seconds=60)
            class Stager:
                _store = store
                def stage(self, **_): raise AssertionError('must not write')
            class Factory:
                def begin(self): raise AssertionError('must not open transaction')
            writer = GuardedQuestionImageStager(stager=Stager(), session_factory=Factory(), site='site',
                                                identity_epoch_resolver=lambda _: 'b' * 64)
            with self.assertRaisesRegex(RuntimeError, 'reservation unavailable'):
                writer.stage(owner_user_id='one@example.invalid', identity_epoch='a' * 64,
                    channel_id='mobile:' + 'a' * 64, message_id='mobile:' + str(uuid4()), content=b'synthetic')

    def test_active_retirement_blocks_reservation_before_any_file_write(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = create_engine('sqlite:///' + str(Path(directory) / 'db.sqlite'))
            self.addCleanup(engine.dispose)
            @event.listens_for(engine, 'connect')
            def collation(connection, _):
                connection.create_collation('utf8mb4_unicode_ci', lambda a, b: (a > b) - (a < b))
            for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, QuestionImageReservation):
                model.__table__.create(engine)
            factory = sessionmaker(engine)
            with factory.begin() as session:
                session.add(IdentityRetirementSubject(site='site', owner_user_id='one@example.invalid', active_reference='retire-001'))
            store = FileMobileImageStore(directory, min_free_bytes=0, sweep_seconds=60)
            class Stager:
                _store = store
                def stage(self, **_): raise AssertionError('must not write')
            writer = GuardedQuestionImageStager(stager=Stager(), session_factory=factory, site='site',
                                                identity_epoch_resolver=lambda _: 'a' * 64)
            with self.assertRaisesRegex(RuntimeError, 'reservation unavailable'):
                writer.stage(owner_user_id='one@example.invalid', identity_epoch='a' * 64, channel_id='mobile:' + 'a' * 64,
                             message_id='mobile:' + str(uuid4()), content=b'synthetic')
            with factory() as session:
                self.assertEqual(session.query(QuestionImageReservation).count(), 0)

    def test_crashed_reserved_temporary_file_is_removed_without_touching_other(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = create_engine('sqlite:///' + str(Path(directory) / 'db.sqlite'))
            self.addCleanup(engine.dispose)
            @event.listens_for(engine, 'connect')
            def collation(connection, _):
                connection.create_collation('utf8mb4_unicode_ci', lambda a, b: (a > b) - (a < b))
            for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, QuestionImageReservation):
                model.__table__.create(engine)
            factory = sessionmaker(engine)
            owner, site, epoch, reference = 'one@example.invalid', 'site', 'a' * 64, 'retire-001'
            evidence = QuestionImageEvidence('mobile:' + 'a' * 64, 'mobile:' + str(uuid4()), 0)
            with factory.begin() as session:
                rid = reserve_image(session, site=site, owner_user_id=owner, identity_epoch=epoch, evidence=evidence)
            with factory.begin() as session:
                subject = session.get(IdentityRetirementSubject, {'site': site, 'owner_user_id': owner})
                subject.active_reference = reference
                session.add(IdentityRetirementOperation(reference=reference, site=site, owner_user_id=owner,
                                                        identity_epoch=epoch, state='accepted'))
            temp = Path(directory) / ('.reserved-' + rid.hex)
            other = Path(directory) / ('.reserved-' + uuid4().hex)
            temp.write_bytes(b'synthetic'); other.write_bytes(b'other')
            store = FileMobileImageStore(directory, min_free_bytes=0, sweep_seconds=60)
            erase_reserved_image(factory, root=directory, store=store, reservation_id=rid, reference=reference)
            self.assertFalse(temp.exists()); self.assertEqual(other.read_bytes(), b'other')
            with factory() as session: self.assertEqual(session.get(QuestionImageReservation, rid).state, 'cleaned')

    def test_lost_sql_writer_lock_still_blocks_cleanup_until_put_finishes(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = create_engine('sqlite:///' + str(Path(directory) / 'db.sqlite'), connect_args={'check_same_thread': False})
            self.addCleanup(engine.dispose)
            @event.listens_for(engine, 'connect')
            def collation(connection, _):
                connection.create_collation('utf8mb4_unicode_ci', lambda a, b: (a > b) - (a < b))
            for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, QuestionImageReservation):
                model.__table__.create(engine)
            current = []
            class CapturingSession(Session):
                def __enter__(self): current.append(self); return super().__enter__()
            factory = sessionmaker(engine, class_=CapturingSession)
            owner, site, epoch, reference = 'one@example.invalid', 'site', 'a' * 64, 'retire-001'
            evidence = QuestionImageEvidence('mobile:' + 'a' * 64, 'mobile:' + str(uuid4()), 0)
            with factory.begin() as session:
                session.add(IdentityRetirementSubject(site=site, owner_user_id=owner))
                rid = reserve_image(session, site=site, owner_user_id=owner, identity_epoch=epoch, evidence=evidence)
            store = FileMobileImageStore(directory, min_free_bytes=0, sweep_seconds=60)
            entered, resume, finished = threading.Event(), threading.Event(), threading.Event()
            class Stager:
                _store = store
                def stage(self, **_):
                    # Simulate SQL transaction loss while the file writer still holds flock.
                    current[-1].rollback(); entered.set(); self.assert_wait()
                    store.put(_key(evidence.channel_id, evidence.message_id, 0), b'synthetic', ttl_seconds=600)
                def assert_wait(self):
                    if not resume.wait(3): raise RuntimeError('test timed out')
            writer = GuardedQuestionImageStager(stager=Stager(), session_factory=factory, site=site,
                                                identity_epoch_resolver=lambda _: epoch)
            errors = []
            def write():
                try: writer.stage(owner_user_id=owner, identity_epoch=epoch, channel_id=evidence.channel_id,
                                  message_id=evidence.message_id, content=b'synthetic', index=0)
                except Exception as exc: errors.append(exc)
            thread = threading.Thread(target=write); thread.start(); self.assertTrue(entered.wait(3))
            with factory.begin() as session:
                subject = session.get(IdentityRetirementSubject, {'site': site, 'owner_user_id': owner})
                subject.active_reference = reference
                session.add(IdentityRetirementOperation(reference=reference, site=site, owner_user_id=owner,
                                                        identity_epoch=epoch, state='accepted'))
            def clean():
                try: erase_reserved_image(factory, root=directory, store=store, reservation_id=rid, reference=reference)
                finally: finished.set()
            cleaner = threading.Thread(target=clean); cleaner.start()
            self.assertFalse(finished.wait(0.15))
            resume.set(); thread.join(3); cleaner.join(3)
            self.assertFalse(thread.is_alive()); self.assertFalse(cleaner.is_alive()); self.assertTrue(finished.is_set())
            self.assertIsNone(store.get(_key(evidence.channel_id, evidence.message_id, 0)))
            with factory() as session: self.assertEqual(session.get(QuestionImageReservation, rid).state, 'cleaned')


if __name__ == '__main__': unittest.main()
