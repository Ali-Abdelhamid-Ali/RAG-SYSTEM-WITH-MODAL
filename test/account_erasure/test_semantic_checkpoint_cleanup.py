"""Version-scoped semantic checkpoint deletion protects unrelated files."""
from pathlib import Path
from hashlib import sha256
import sys
import tempfile
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scr.stores.library.semantic_checkpoint import SemanticCheckpoint, checkpoint_scope, semantic_scope_directory
from scr.stores.library.semantic_checkpoint_cleanup import remove_semantic_checkpoint_scope


class SemanticCheckpointCleanupTests(unittest.TestCase):
    def test_directory_key_matches_the_captured_writer_contract(self):
        version, digest = uuid4(), "a" * 64
        self.assertEqual(semantic_scope_directory(version, digest),
                         sha256(f"{version}:{digest}".encode()).hexdigest())

    def test_removes_exact_version_idempotently_and_preserves_other_scope(self):
        with tempfile.TemporaryDirectory() as root:
            first, other, digest = uuid4(), uuid4(), "a" * 64
            checkpoint = SemanticCheckpoint(root, "profile")
            with checkpoint_scope(first, digest): checkpoint.write(["first"], [[1.0, 2.0]])
            with checkpoint_scope(other, digest): checkpoint.write(["other"], [[2.0, 3.0]])
            remove_semantic_checkpoint_scope(root=root, version_id=first, original_digest=digest)
            remove_semantic_checkpoint_scope(root=root, version_id=first, original_digest=digest)
            self.assertFalse((Path(root) / semantic_scope_directory(first, digest)).exists())
            with checkpoint_scope(other, digest): self.assertEqual(checkpoint.read(["other"]), [[2.0, 3.0]])

    def test_symlink_and_unexpected_entry_fail_without_unlink(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            version, digest = uuid4(), "a" * 64
            directory = Path(root) / semantic_scope_directory(version, digest)
            directory.mkdir()
            external = Path(outside) / "data"
            external.write_text("keep")
            link = directory / ("b" * 64 + ".json")
            link.symlink_to(external)
            with self.assertRaises(ValueError):
                remove_semantic_checkpoint_scope(root=root, version_id=version, original_digest=digest)
            self.assertTrue(link.is_symlink())
            self.assertEqual(external.read_text(), "keep")

    def test_missing_root_is_not_treated_as_an_empty_store(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(FileNotFoundError):
                remove_semantic_checkpoint_scope(root=str(Path(root) / "missing"),
                    version_id=uuid4(), original_digest=None)

    def test_scope_directory_symlink_is_not_followed(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            version = uuid4()
            (Path(root) / semantic_scope_directory(version, None)).symlink_to(outside, target_is_directory=True)
            with self.assertRaises(OSError):
                remove_semantic_checkpoint_scope(root=root, version_id=version, original_digest=None)
            self.assertTrue(Path(outside).is_dir())


if __name__ == "__main__": unittest.main()
