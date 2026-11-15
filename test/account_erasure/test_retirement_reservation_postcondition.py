"""Reserved and temporary bytes must be absent before durable cleanup state."""
from unittest.mock import patch
from uuid import uuid4
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.integrations.assistant_mobile.question_image_reservation import erase_reserved_image
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, _key
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture


class ReservationPostconditionTests(SQLFinalizerFixture):
    def test_unbound_to_job_noop_deletes_cannot_commit_and_retry_succeeds(self):
        rid, channel, message = uuid4(), 'mobile:' + 'a'*64, 'mobile:' + str(uuid4())
        store = FileMobileImageStore(self.tmp.name, min_free_bytes=0, sweep_seconds=60)
        path = store._path(_key(channel, message, 0))
        temporary = store._root / f'.reserved-{rid.hex}'
        path.write_bytes(b'image'); temporary.write_bytes(b'temporary')
        with self.factory.begin() as session:
            session.add(QuestionImageReservation(id=rid, site='site', owner_user_id=self.owner,
                identity_epoch=self.epoch, channel_id=channel, message_id=message, image_index=0, state='reserved'))
        def erase():
            erase_reserved_image(self.factory, root=self.tmp.name, store=store,
                                 reservation_id=rid, reference='operation-123')
        with patch.object(store, 'delete', return_value=None):
            with self.assertRaises(ValueError): erase()
        self.assertTrue(path.exists() and temporary.exists())
        with patch.object(store, 'delete_reserved_temp', return_value=None):
            with self.assertRaises(ValueError): erase()
        self.assertFalse(path.exists()); self.assertTrue(temporary.exists())
        with self.factory() as session:
            self.assertEqual(session.get(QuestionImageReservation, rid).state, 'reserved')
        erase()
        self.assertFalse(path.exists() or temporary.exists())
        with self.factory() as session:
            self.assertEqual(session.get(QuestionImageReservation, rid).state, 'cleaned')

    def test_empty_mobile_scope_has_zero_counts_without_root_fingerprint(self):
        counts = self.run_final()
        self.assertEqual((counts['known_mobile_image_jobs'], counts['known_mobile_image_keys']), (0, 0))
        self.assertNotIn('known_mobile_image_root_fingerprint', counts)
