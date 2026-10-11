"""Lightweight extraction-policy identity; imports no document/model toolkit."""
from hashlib import sha256
from pathlib import Path
import json

PDF_ARABIC_QUALITY_POLICY = "arabic-sensitive-cross-parser-v1"
PDF_QUALITY_TIMEOUT_SECONDS = 60
PDF_QUALITY_MAX_OUTPUT_BYTES = 8 * 1024 * 1024
ARABIC_LETTER_PATTERN = r"[\u0620-\u064a\u066e-\u06d3\u06fa-\u06fc]"
NUMERIC_LEXEME_PATTERN = r"[+−-]?[0-9٠-٩۰-۹]+(?:[.٫٬,][0-9٠-٩۰-۹]+)*"
NEGATION_LEXEME_PATTERN = r"(?<!\w)(?:لا|ليس|ليست|لم|لن)(?!\w)"


def _implementation_source_digest() -> str:
    # Version binding, not runtime attestation. The complete extractor is used
    # conservatively: even unrelated extraction edits require a new receipt.
    hasher = sha256()
    for name in ("pdf_quality_policy.py", "extraction.py"):
        try:
            with Path(__file__).with_name(name).open("rb") as handle:
                content = handle.read(1024 * 1024 + 1)
        except OSError as error:
            raise ValueError("extraction policy implementation evidence is unavailable") from error
        if not content or len(content) > 1024 * 1024:
            raise ValueError("extraction policy implementation evidence is invalid")
        hasher.update(name.encode("ascii") + b"\0" + content + b"\0")
    return hasher.hexdigest()


def pdf_extraction_quality_policy_evidence() -> dict:
    policy = {
        "version": PDF_ARABIC_QUALITY_POLICY,
        "timeout_seconds": PDF_QUALITY_TIMEOUT_SECONDS,
        "max_output_bytes": PDF_QUALITY_MAX_OUTPUT_BYTES,
        "arabic_pattern": ARABIC_LETTER_PATTERN,
        "numeric_pattern": NUMERIC_LEXEME_PATTERN,
        "negation_pattern": NEGATION_LEXEME_PATTERN,
        "comparator": "pdftotext-default-utf8-per-page",
        "trigger": "text-layer-arabic-and-sensitive-token",
        "comparison": "exact-ordered-lexemes-no-normalization",
        "agreement": "not-proof-of-correctness",
        "uncertainty_code": "extraction_quality_uncertain",
    }
    return {"enabled": True, "version": PDF_ARABIC_QUALITY_POLICY,
            "implementation_sha256": _implementation_source_digest(),
            "config_sha256": sha256(json.dumps(policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()}
