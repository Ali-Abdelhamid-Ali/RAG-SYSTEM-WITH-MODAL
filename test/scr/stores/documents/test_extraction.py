"""``scr/stores/documents/extraction.py``: bounded disagreement routing and the input fences.

Mirror of the extraction module (``test/inventory/non_rag_inventory.py``'s 1:1
rule).  The Arabic quality-gate tests moved here unchanged from
``test_pdf_quality_gate.py`` on 2026-10-06 (that file's policy-fingerprint test
went to ``test_pdf_quality_policy.py``, the mirror of the module it exercises).
The gate is bounded disagreement routing, not a general Arabic correctness
oracle.  ``test_pdf_logical_order.py`` and ``test_docx_review.py`` remain
feature suites for the same module.
"""
from zipfile import ZipFile
from pathlib import Path
import subprocess
import sys
from time import monotonic
import pytest
from scr.stores.documents import extraction as e

@pytest.mark.parametrize(('primary','comparison','reject'), [
    ('لا توجد حمى. الجرعة ١٢٫٥ ملغ.', 'لا توجد حمى. الجرعة ١٢٫٥ ملغ.', False),
    ('لا توجد حمى. الجرعة ٥٫٢١ ملغ.', 'لا توجد حمى. الجرعة ١٢٫٥ ملغ.', True),
    ('لا توجد حمى. الجرعة', 'لا توجد حمى. الجرعة 12.5 ملغ.', True),
    ('لا توجد حمى', 'ال توجد حمى', True),
    ('لا تستخدم 12 ملغ ثم 5 ملغ', 'لا تستخدم 5 ملغ ثم 12 ملغ', True),
    ('ال توجد حمى 12.5 ملغ', 'ال توجد حمى 12.5 ملغ', False), # shared error is NOT detected
])
def test_sensitive_text_compares_ordered_exact_tokens(monkeypatch, primary, comparison, reject):
    monkeypatch.setattr(e.shutil,'which',lambda _: '/usr/bin/pdftotext')
    calls=[]
    def run(command, **kwargs):
        calls.append(command);return comparison.encode()
    monkeypatch.setattr(e,'_bounded_pdf_comparison',run)
    if reject:
        with pytest.raises(e.DocumentExtractionRejected) as error:
            e._check_arabic_pdf_quality(Path('/tmp/input.pdf'),[primary],deadline=monotonic()+5)
        assert error.value.code=='extraction_quality_uncertain'
    else:e._check_arabic_pdf_quality(Path('/tmp/input.pdf'),[primary],deadline=monotonic()+5)
    assert len(calls)==1
    assert calls[0]==['/usr/bin/pdftotext','-enc','UTF-8','-f','1','-l','1' ,str(Path('/tmp/input.pdf').resolve()),'-']

@pytest.mark.parametrize('text',['No fever. Dose 12.5 mg.','مرحبا بالعالم'])
def test_nonsensitive_text_does_not_require_poppler(monkeypatch,text):
    monkeypatch.setattr(e.shutil,'which',lambda _: pytest.fail('must not require parser'))
    e._check_arabic_pdf_quality(Path('/tmp/input.pdf'),[text],deadline=monotonic()+5)

def test_sensitive_page_missing_comparator_fails_explicitly(monkeypatch):
    monkeypatch.setattr(e.shutil,'which',lambda _:None)
    with pytest.raises(e.DocumentExtractionRejected) as error:
        e._check_arabic_pdf_quality(Path('/tmp/input.pdf'),['الجرعة ١٢٫٥'],deadline=monotonic()+5)
    assert error.value.code=='extraction_quality_uncertain'

@pytest.mark.parametrize('script,cap,seconds',[
    ('import os;os.write(1,b"x"*10000)',32,5),
    ('import time;time.sleep(10)',32,0.1),
    ('raise SystemExit(3)',32,5),
])
def test_real_child_output_timeout_and_failure_are_bounded(script,cap,seconds):
    started=monotonic()
    with pytest.raises(e.DocumentExtractionRejected) as error:
        e._bounded_pdf_comparison([sys.executable,'-c',script],deadline=started+seconds,max_bytes=cap)
    assert error.value.code=='extraction_quality_uncertain'
    assert monotonic()-started<3

def test_bounded_child_returns_exact_bytes():
    assert e._bounded_pdf_comparison([sys.executable,'-c','print("ok",end="")'],deadline=monotonic()+5,max_bytes=2)==b'ok'

def test_document_deadline_and_output_budget_are_shared(monkeypatch):
    monkeypatch.setattr(e.shutil,'which',lambda _: '/bin/pdftotext')
    monkeypatch.setattr(e,'PDF_QUALITY_MAX_OUTPUT_BYTES',50)
    calls=[]
    def run(command,**kwargs):
        calls.append(kwargs);return 'الجرعة 1'.encode()
    monkeypatch.setattr(e,'_bounded_pdf_comparison',run)
    deadline=monotonic()+10
    e._check_arabic_pdf_quality(Path('/tmp/input.pdf'),['الجرعة 1']*2,deadline=deadline)
    assert [x['deadline'] for x in calls]==[deadline,deadline]
    assert calls[1]['max_bytes']==50-len('الجرعة 1'.encode())

@pytest.mark.parametrize('name',['quartz-arabic','fpdf-arabic','fpdf-ascii'])
def test_real_shaped_pdf_fixture_rejects_recorded_parser_disagreement(monkeypatch,name):
    # Public synthetic fixtures visually checked; comparator output recorded
    # from Poppler25.03.0. Live child bounds are tested separately above.
    root=Path(__file__).resolve().parents[3]/'fixtures'/'arabic_pdf_quality'
    monkeypatch.setattr(e.shutil,'which',lambda _: '/bin/pdftotext')
    monkeypatch.setattr(e,'_bounded_pdf_comparison',lambda *args,**kwargs:(root/(name+'-poppler.txt')).read_bytes())
    source=root/(name+'.pdf');before=source.read_bytes()
    with pytest.raises(e.DocumentExtractionRejected) as error:e.load_pdf_documents(str(source))
    assert error.value.code=='extraction_quality_uncertain'
    assert source.read_bytes()==before

def test_timeout_reaps_actual_child(tmp_path):
    import os
    pidfile=tmp_path/'pid'
    script='import os,time,pathlib;pathlib.Path('+repr(str(pidfile))+').write_text(str(os.getpid()));time.sleep(10)'
    with pytest.raises(e.DocumentExtractionRejected):
        e._bounded_pdf_comparison([sys.executable,'-c',script],deadline=monotonic()+0.3,max_bytes=100)
    with pytest.raises(ProcessLookupError):os.kill(int(pidfile.read_text()),0)



def test_rejection_codes_are_a_closed_vocabulary_and_never_carry_a_caller_string():
    assert e.DocumentExtractionRejected("x").code == "extraction_rejected"
    assert e.DocumentExtractionRejected("x", code="extraction_timeout").code == "extraction_timeout"
    # An unknown code -- a parser message, a path -- collapses to the generic one.
    assert e.DocumentExtractionRejected("x", code="/srv/private/notes.pdf").code == "extraction_rejected"
    assert issubclass(e.DocumentExtractionRejected, ValueError)
    assert not issubclass(e.DocumentExtractionUnavailable, ValueError)


def test_docx_archive_fence_rejects_absent_empty_and_malformed_sources_before_any_parser(tmp_path):
    with pytest.raises(e.DocumentExtractionRejected) as absent:
        e.validate_docx_archive(str(tmp_path / "absent.docx"))
    assert absent.value.code == "extraction_invalid_document"
    empty = tmp_path / "empty.docx"
    empty.write_bytes(b"")
    with pytest.raises(e.DocumentExtractionRejected) as zero:
        e.validate_docx_archive(str(empty))
    assert zero.value.code == "extraction_invalid_document"
    with pytest.raises(e.DocumentExtractionRejected) as directory:
        e.validate_docx_archive(str(tmp_path))
    assert directory.value.code == "extraction_invalid_document"
    not_zip = tmp_path / "plain.docx"
    not_zip.write_bytes(b"not a zip archive")
    with pytest.raises(e.DocumentExtractionRejected, match="archive is invalid"):
        e.validate_docx_archive(str(not_zip))
    missing_member = tmp_path / "missing.docx"
    with ZipFile(missing_member, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
    with pytest.raises(e.DocumentExtractionRejected, match="structure is invalid"):
        e.validate_docx_archive(str(missing_member))
    minimal = tmp_path / "minimal.docx"
    with ZipFile(minimal, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<w:document/>")
    assert e.validate_docx_archive(str(minimal)) is None


def test_source_size_bound_is_checked_from_metadata(monkeypatch, tmp_path):
    source = tmp_path / "large.docx"
    source.write_bytes(b"0123456789")
    monkeypatch.setattr(e, "MAX_DOCUMENT_SOURCE_BYTES", 9)
    with pytest.raises(e.DocumentExtractionRejected) as error:
        e.validate_docx_archive(str(source))
    assert error.value.code == "extraction_resource_limit"


# -- tracing coverage (2026-11-01): what an extraction notes for its trace -----

from subprocess import CompletedProcess  # noqa: E402

from scr.stores.documents.ingestion_graph import build_document_ingestion_graph  # noqa: E402
from test.scr.stores.documents.test_lms_tolerant_extraction import GOOD, GOOD_2, pdf_bytes  # noqa: E402
from test.scr.stores.documents.test_loader_router import _blank_pdf  # noqa: E402


def test_an_upload_pdf_notes_its_page_count_through_the_ingestion_graph(tmp_path):
    source = tmp_path / "lecture.pdf"
    source.write_bytes(pdf_bytes([GOOD, GOOD_2]))
    graph = build_document_ingestion_graph()
    without = graph.invoke({"source": str(source), "content_type": "application/pdf", "requested_kind": "auto"})
    with e.observe_extraction() as observation:
        state = graph.invoke({"source": str(source), "content_type": "application/pdf", "requested_kind": "auto"})
    # The graph's nodes see the observation, and nothing about the result moved.
    assert observation.page_count == 2 and observation.ocr_page_count is None
    assert [d.page_content for d in state["chunks"]] == [d.page_content for d in without["chunks"]]
    assert "source_page_count" not in state, "an upload's graph state (and manifest) is unchanged"


def test_ocr_notes_its_page_count_and_interval_without_changing_the_result(tmp_path, monkeypatch):
    source = tmp_path / "scan.pdf"
    source.write_bytes(_blank_pdf())
    monkeypatch.setattr(e, "require_ocr_capabilities", lambda: e.OcrCapabilities("renderer", "tesseract", ("eng",)))

    def run(command, **_kwargs):
        if command[0] == "renderer":
            Path(command[-1]).with_suffix(".png").write_bytes(b"fixture-image")
            return CompletedProcess(command, 0, "", "")
        return CompletedProcess(command, 0, _tsv("OCR page text"), "")

    monkeypatch.setattr(e, "_run_checked", run)
    plain = e.load_pdf_documents(str(source))
    with e.observe_extraction() as observation:
        observed = e.load_pdf_documents(str(source))
    assert [d.page_content for d in observed] == [d.page_content for d in plain] == ["OCR page text"]
    assert observation.page_count == 1 and observation.ocr_page_count == 1
    assert observation.ocr_started_at is not None and observation.ocr_ended_at >= observation.ocr_started_at


def test_a_note_outside_an_observation_is_a_no_op_and_never_raises():
    assert e._OBSERVATION.get() is None
    e.note_extraction(page_count=3, unknown_fact="ignored")
    with e.observe_extraction() as observation:
        e.note_extraction(page_count=3, unknown_fact="ignored")
    assert observation.page_count == 3 and not hasattr(observation, "unknown_fact")
    assert e._OBSERVATION.get() is None


def _tsv(text: str) -> str:
    """tesseract ``tsv`` output with every word at confidence 95 (the shape ``confident_text`` reads)."""

    rows = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
    for line_number, line in enumerate(text.splitlines(), start=1):
        for word_number, word in enumerate(line.split(), start=1):
            rows.append(f"5\t1\t1\t1\t{line_number}\t{word_number}\t0\t0\t1\t1\t95\t{word}")
    return "\n".join(rows) + "\n"


def test_ocr_retries_with_sauvola_when_otsu_keeps_no_word(tmp_path, monkeypatch):
    """Dark text on a coloured slide: Otsu reads nothing, Sauvola reads it (measured 2026-11-16)."""

    image = tmp_path / "page.png"
    image.write_bytes(b"png")
    methods: list[str] = []

    def run(command, **_kwargs):
        method = next(part for part in command if part.startswith("thresholding_method="))
        methods.append(method)
        return CompletedProcess(command, 0, _tsv("The lid margin is 2mm broad") if method.endswith("=2") else _tsv(""), "")

    monkeypatch.setattr(e, "_run_checked", run)
    text = e._confident_ocr("tesseract", image, ("eng",), min_words=1, started_at=e.monotonic(), failure="x")
    assert text == "The lid margin is 2mm broad"
    assert methods == ["thresholding_method=0", "thresholding_method=2"]

    methods.clear()
    monkeypatch.setenv("RAG_SLIDE_IMAGE_OCR_RETRY_THRESHOLDING_METHOD", "-1")
    assert e._confident_ocr("tesseract", image, ("eng",), min_words=1, started_at=e.monotonic(), failure="x") == ""
    assert methods == ["thresholding_method=0"]
