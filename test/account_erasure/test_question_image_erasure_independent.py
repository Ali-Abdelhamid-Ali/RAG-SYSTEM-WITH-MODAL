"""Synthetic file and fake Redis checks; caller authorization is separate."""
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, RedisMobileImageStore, _key
from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence, erase_question_images


class FakeRedis:
    def __init__(self): self.data = {}; self.fail = False
    def set(self, key, value, ex): self.data[key] = value
    def get(self, key): return self.data.get(key)
    def delete(self, key):
        if self.fail: raise OSError('synthetic outage')
        self.data.pop(key, None)


class QuestionImageErasureTest(unittest.TestCase):
    def setUp(self):
        self.channel = 'mobile:' + 'a' * 64
        self.other_channel = 'mobile:' + 'b' * 64
        self.message = 'mobile:' + str(uuid4())
        self.other_message = 'mobile:' + str(uuid4())
        self.row = QuestionImageEvidence(self.channel, self.message, 1)
        self.target = _key(self.channel, self.message, 1)
        self.siblings = [_key(self.channel, self.message, 0), _key(self.channel, self.other_message, 1),
                         _key(self.other_channel, self.message, 1)]

    def check_store(self, store):
        for key in [self.target, *self.siblings]: store.put(key, b'synthetic', ttl_seconds=600)
        erase_question_images(store, (self.row,))
        erase_question_images(store, (self.row,))
        self.assertIsNone(store.get(self.target))
        for key in self.siblings: self.assertEqual(store.get(key), b'synthetic')

    def test_file_store_replay_and_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            self.check_store(FileMobileImageStore(directory, min_free_bytes=0, sweep_seconds=60))

    def test_redis_store_replay_and_isolation(self):
        store = RedisMobileImageStore.__new__(RedisMobileImageStore)
        store._client = FakeRedis()
        self.check_store(store)

    def test_unknown_store_rejected_and_invalid_batch_has_no_writes(self):
        with self.assertRaisesRegex(ValueError, 'unknown'): erase_question_images(object(), (self.row,))
        store = RedisMobileImageStore.__new__(RedisMobileImageStore); store._client = FakeRedis()
        store.put(self.target, b'synthetic', ttl_seconds=600)
        bad = QuestionImageEvidence(self.channel, self.message, 9)
        with self.assertRaisesRegex(ValueError, 'evidence'): erase_question_images(store, (self.row, bad))
        self.assertEqual(store.get(self.target), b'synthetic')

    def test_store_failure_propagates_and_retry_can_finish(self):
        store = RedisMobileImageStore.__new__(RedisMobileImageStore); store._client = FakeRedis()
        store.put(self.target, b'synthetic', ttl_seconds=600); store._client.fail = True
        with self.assertRaisesRegex(OSError, 'outage'): erase_question_images(store, (self.row,))
        self.assertEqual(store.get(self.target), b'synthetic')
        store._client.fail = False; erase_question_images(store, (self.row,))
        self.assertIsNone(store.get(self.target))


if __name__ == '__main__': unittest.main()
