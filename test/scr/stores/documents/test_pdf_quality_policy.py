"""``scr/stores/documents/pdf_quality_policy.py``: the extraction-policy identity.

Mirror of the policy module (``test/inventory/non_rag_inventory.py``'s 1:1
rule).  ``test_policy_fingerprint_tracks_actual_lexeme_configuration`` moved
here unchanged from ``test_pdf_quality_gate.py`` (now ``test_extraction.py``)
on 2026-10-06.  The implementation-byte binding is also exercised end to end
through the evaluation entrypoint in
``test/scr/stores/library/test_evaluation_entrypoint.py``.
"""
from hashlib import sha256
from pathlib import Path
import json
import subprocess
import sys

import pytest

from scr.stores.documents import extraction as e
from scr.stores.documents import pdf_quality_policy as policy


def _copy_sources(tmp_path: Path) -> Path:
    for name in ("pdf_quality_policy.py", "extraction.py"):
        (tmp_path / name).write_bytes(Path(policy.__file__).with_name(name).read_bytes())
    return tmp_path / "pdf_quality_policy.py"


def test_policy_fingerprint_tracks_actual_lexeme_configuration(monkeypatch):
    original=policy.pdf_extraction_quality_policy_evidence()
    assert original['enabled'] is True
    assert original['version']==e.PDF_ARABIC_QUALITY_POLICY
    monkeypatch.setattr(policy,'NUMERIC_LEXEME_PATTERN','different')
    assert policy.pdf_extraction_quality_policy_evidence()['config_sha256'] != original['config_sha256']


def test_evidence_is_deterministic_and_carries_only_digests_not_patterns() -> None:
    first = policy.pdf_extraction_quality_policy_evidence()
    assert first == policy.pdf_extraction_quality_policy_evidence()
    assert set(first) == {"enabled", "version", "implementation_sha256", "config_sha256"}
    assert first["version"] == "arabic-sensitive-cross-parser-v1"
    for key in ("implementation_sha256", "config_sha256"):
        assert len(first[key]) == 64 and set(first[key]) <= set("0123456789abcdef")
    # The extractor gates with the very same constants the evidence fingerprints.
    assert e.PDF_ARABIC_QUALITY_POLICY == policy.PDF_ARABIC_QUALITY_POLICY
    assert e.PDF_QUALITY_MAX_OUTPUT_BYTES == policy.PDF_QUALITY_MAX_OUTPUT_BYTES


def test_implementation_digest_binds_both_source_files_by_name_and_bytes(monkeypatch, tmp_path) -> None:
    copied = _copy_sources(tmp_path)
    monkeypatch.setattr(policy, "__file__", str(copied))
    expected = sha256()
    for name in ("pdf_quality_policy.py", "extraction.py"):
        expected.update(name.encode("ascii") + b"\0" + (tmp_path / name).read_bytes() + b"\0")
    assert policy._implementation_source_digest() == expected.hexdigest()

    before = policy._implementation_source_digest()
    copied.write_bytes(copied.read_bytes() + b"\n# a comment-only edit still needs a new receipt\n")
    assert policy._implementation_source_digest() != before


@pytest.mark.parametrize("fault, message", [
    ("missing_policy", "unavailable"),
    ("empty_extractor", "invalid"),
    ("oversized_policy", "invalid"),
])
def test_implementation_digest_fails_closed_on_missing_empty_or_oversized_sources(monkeypatch, tmp_path, fault, message) -> None:
    copied = _copy_sources(tmp_path)
    monkeypatch.setattr(policy, "__file__", str(copied))
    if fault == "missing_policy":
        copied.unlink()
    elif fault == "empty_extractor":
        (tmp_path / "extraction.py").write_bytes(b"")
    else:
        copied.write_bytes(b"#" * (1024 * 1024 + 1))
    with pytest.raises(ValueError, match=message):
        policy._implementation_source_digest()


def test_policy_module_imports_no_document_toolkit_in_a_fresh_interpreter() -> None:
    """The module docstring's promise: identity only, no parser or model stack."""

    result = subprocess.run(
        [sys.executable, "-c",
         "import sys, json\n"
         "import scr.stores.documents.pdf_quality_policy as p\n"
         "p.pdf_extraction_quality_policy_evidence()\n"
         "heavy = sorted(n for n in sys.modules if n.split('.')[0] in "
         "{'pypdf', 'docx', 'pptx', 'langchain_community', 'torch', 'transformers'})\n"
         "print(json.dumps(heavy))\n"],
        capture_output=True, text=True, cwd=Path(__file__).resolve().parents[4], timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == []
