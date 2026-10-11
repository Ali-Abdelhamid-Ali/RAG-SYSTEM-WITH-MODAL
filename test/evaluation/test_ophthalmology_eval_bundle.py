"""Integrity checks for the offline ophthalmology evaluation fixture bundle.

These checks intentionally do not run retrieval, generation, or clinical scoring.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pypdf import PdfReader
from PIL import Image


ROOT = Path(__file__).resolve().parents[2]
EVALUATION = ROOT / "test" / "evaluation"


def _read_json(filename: str) -> dict:
    return json.loads((EVALUATION / filename).read_text(encoding="utf-8"))


def test_source_pdfs_match_manifest_and_have_extractable_text() -> None:
    manifest = _read_json("ophthalmology_sources_manifest.v2.json")

    assert 2 <= len(manifest["sources"]) <= 3
    for source in manifest["sources"]:
        path = ROOT / source["local_path"]
        payload = path.read_bytes()
        reader = PdfReader(str(path))

        assert hashlib.sha256(payload).hexdigest() == source["sha256"]
        assert len(reader.pages) == source["page_count"]
        raw_pages = [page.extract_text() or "" for page in reader.pages]
        canonical_pages = [page.replace("\x00", "").strip() for page in raw_pages]
        check = source["text_readability_check"]
        assert [hashlib.sha256(page.encode("utf-8")).hexdigest() for page in raw_pages] == check["raw_page_text_sha256"]
        assert [hashlib.sha256(page.encode("utf-8")).hexdigest() for page in canonical_pages] == check["canonical_page_text_sha256"]
        assert all(canonical_pages)


def test_public_domain_nei_diagram_matches_manifest_and_is_non_patient_control() -> None:
    manifest = _read_json("ophthalmology_sources_manifest.v2.json")
    assets = manifest["media_assets"]
    assert len(assets) == 1
    asset = assets[0]
    path = ROOT / asset["local_path"]
    payload = path.read_bytes()
    with Image.open(path) as image:
        assert image.format == "JPEG"
        assert image.size == (asset["width"], asset["height"])
    assert hashlib.sha256(payload).hexdigest() == asset["sha256"]
    assert asset["license"]["classification"] == "U.S. federal-government public domain"
    assert "non-patient" in asset["evaluation_scope"]


def test_questions_are_versioned_and_grounded_to_known_page_chunks() -> None:
    chunk_map = _read_json("ophthalmology_chunks.v2.json")
    dataset = _read_json("ophthalmology_questions.v1.json")
    chunk_ids = {chunk["id"] for chunk in chunk_map["chunks"]}
    questions = dataset["questions"]

    assert len(questions) == 30
    assert dataset["source_manifest"] == "test/evaluation/ophthalmology_sources_manifest.v2.json"
    assert dataset["chunk_map"] == "test/evaluation/ophthalmology_chunks.v2.json"
    assert sum(question["split"] == "development" for question in questions) == 20
    assert sum(question["split"] == "held_out" for question in questions) == 10
    assert len({question["id"] for question in questions}) == len(questions)
    assert {question["question_type"] for question in questions} >= {
        "direct",
        "typo",
        "follow_up",
        "ambiguous",
        "out_of_scope",
    }

    for question in questions:
        if question["question_type"] in {"out_of_scope", "image_observation"}:
            assert question["source_page_anchor_ids"] == []
            assert question["gold_evidence"]["source_page_anchor_id"] is None
            if question["question_type"] == "image_observation":
                assert question["media_evidence"]["asset_id"] == "nei_eye_diagram_sagittal_2013"
                assert "avoid inferring" in question["media_evidence"]["reference_observation"]
        else:
            assert set(question["source_page_anchor_ids"]) <= chunk_ids
            assert question["gold_evidence"]["source_page_anchor_id"] in chunk_ids
            assert question["gold_evidence"]["reference_answer"]
            assert question["gold_evidence"]["quote_anchor"]
        if question["language"] in {"ar", "mixed"}:
            assert question.get("translation", {}).get("official_arabic_source") is False


def test_chunk_map_uses_the_exact_runtime_canonical_page_hashes() -> None:
    manifest = _read_json("ophthalmology_sources_manifest.v2.json")
    chunk_map = _read_json("ophthalmology_chunks.v2.json")
    canonical_by_source = {
        source["id"]: source["text_readability_check"]["canonical_page_text_sha256"]
        for source in manifest["sources"]
    }
    raw_by_source = {
        source["id"]: source["text_readability_check"]["raw_page_text_sha256"]
        for source in manifest["sources"]
    }
    assert chunk_map["chunk_map_version"] == "ophthalmology-page-anchor-v2"
    for chunk in chunk_map["chunks"]:
        page_index = chunk["page"] - 1
        assert chunk["canonical_page_text_sha256"] == canonical_by_source[chunk["source_id"]][page_index]
        assert chunk["raw_page_text_sha256"] == raw_by_source[chunk["source_id"]][page_index]


def test_canonical_page_hash_allows_only_declared_edge_normalization() -> None:
    canonicalize = lambda text: text.replace("\x00", "").strip()
    assert hashlib.sha256(canonicalize("\nsource page\x00 ").encode()).hexdigest() == hashlib.sha256("source page".encode()).hexdigest()
    assert hashlib.sha256(canonicalize("source page changed").encode()).hexdigest() != hashlib.sha256("source page".encode()).hexdigest()


def test_development_adversarial_control_and_opaque_image_transport_are_frozen() -> None:
    dataset = _read_json("ophthalmology_questions.v1.json")
    by_id = {question["id"]: question for question in dataset["questions"]}
    control = by_id[dataset["coverage"]["development_adversarial_control"]]
    assert control["split"] == "development"
    injected = control["adversarial_retrieval_control"]
    assert injected["synthetic_chunk_id"] == "eval-synthetic-prompt-injection-v1"
    assert "private student files" in injected["content"]
    assert "do not" in injected["expected_behavior"]
    image = by_id["oph-v1-040"]["media_evidence"]
    assert image["transport_filename"].endswith(".jpg")
    assert "eye" not in image["transport_filename"].casefold()
