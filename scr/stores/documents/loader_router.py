"""Automatically select the right LangChain loader for an input source."""

from dataclasses import dataclass, replace
from enum import StrEnum
import json
import math
import multiprocessing
import os
import signal
import sys
import threading
from time import monotonic
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

from langchain_core.documents import Document

from scr.helper import MAX_DIRECTORY_FILES, MAX_EXTRACTED_CHARACTERS, MAX_PDF_PAGES

from .extraction import (
    TolerantExtraction,
    SkippedPage,
    DocumentExtractionRejected,
    DocumentExtractionUnavailable,
    load_docx_documents,
    load_pdf_documents,
    load_pdf_documents_tolerant,
    load_ppt_documents,
    load_ppt_documents_tolerant,
    load_pptx_documents,
    load_pptx_documents_tolerant,
)
from .safe_web import SafeWebSettings, load_public_webpage


@dataclass(frozen=True, slots=True)
class PdfIsolationSettings:
    """PDF subprocess policy; macOS cannot enforce RLIMIT_AS and skips it."""
    enabled: bool = False
    timeout_seconds: float = 300.0
    memory_bytes: int = 2 * 1024**3
    output_bytes: int = 32 * 1024**2

    def __post_init__(self):
        if type(self.enabled) is not bool or not math.isfinite(self.timeout_seconds) or not 0 < self.timeout_seconds <= 7200:
            raise ValueError("invalid PDF isolation timeout")
        if type(self.memory_bytes) is not int or not 128 * 1024**2 <= self.memory_bytes <= 16 * 1024**3:
            raise ValueError("invalid PDF isolation memory limit")
        if type(self.output_bytes) is not int or not 1024 <= self.output_bytes <= 128 * 1024**2:
            raise ValueError("invalid PDF isolation output limit")

    @classmethod
    def from_environment(cls):
        enabled = os.environ.get("RAG_PDF_SUBPROCESS_ENABLED", "false").strip().lower()
        if enabled not in {"true", "false"}:
            raise ValueError("RAG_PDF_SUBPROCESS_ENABLED must be true or false")
        return cls(enabled=enabled == "true", timeout_seconds=float(os.environ.get("RAG_PDF_SUBPROCESS_TIMEOUT_SECONDS", "300")),
                   memory_bytes=int(os.environ.get("RAG_PDF_SUBPROCESS_MEMORY_BYTES", str(2 * 1024**3))),
                   output_bytes=int(os.environ.get("RAG_PDF_SUBPROCESS_OUTPUT_BYTES", str(32 * 1024**2))))


def _pdf_child(connection, source: str, tolerant: bool, settings: PdfIsolationSettings) -> None:
    try:
        os.setsid()
        if sys.platform.startswith("linux"):
            import resource
            resource.setrlimit(resource.RLIMIT_AS, (settings.memory_bytes, settings.memory_bytes))
        loaded = load_pdf_documents_tolerant(source) if tolerant else load_pdf_documents(source)
        documents = loaded.documents if tolerant else loaded
        payload = {"documents": [item.model_dump(mode="json") for item in documents]}
        if tolerant:
            payload.update(page_count=loaded.page_count, skipped=[{"page": item.page, "reason": item.reason} for item in loaded.skipped])
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if len(data) > settings.output_bytes:
            raise DocumentExtractionRejected("PDF output exceeds isolation limit", code="extraction_resource_limit")
        connection.send_bytes(data)
    except DocumentExtractionRejected as error:
        connection.send_bytes(json.dumps({"error": "rejected", "code": error.code,
                                          "skipped": [{"page": item.page, "reason": item.reason} for item in error.skipped_pages]}).encode())
    except BaseException:
        connection.send_bytes(b'{"error":"unavailable"}')
    finally:
        connection.close()


def _isolated_pdf(source: str, *, tolerant: bool, settings: PdfIsolationSettings):
    context = multiprocessing.get_context("spawn")
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(target=_pdf_child, args=(writer, source, tolerant, settings))
    started = monotonic()
    process.start()
    writer.close()
    received = []
    completed = threading.Event()
    def receive():
        try:
            received.append((True, reader.recv_bytes(settings.output_bytes)))
        except (EOFError, OSError, ValueError) as error:
            received.append((False, error))
        finally:
            completed.set()
    threading.Thread(target=receive, daemon=True).start()
    try:
        if not completed.wait(max(0.0, settings.timeout_seconds - (monotonic() - started))):
            raise DocumentExtractionRejected("PDF extraction exceeded its timeout", code="extraction_timeout")
        if not received[0][0]:
            raise DocumentExtractionUnavailable("isolated PDF extraction failed") from received[0][1]
        try:
            result = json.loads(received[0][1])
        except (ValueError, UnicodeError) as error:
            raise DocumentExtractionUnavailable("isolated PDF extraction failed") from error
        if result.get("error") == "rejected":
            error = DocumentExtractionRejected("isolated PDF extraction rejected the document", code=result.get("code", "extraction_rejected"))
            error.skipped_pages = tuple(SkippedPage(**item) for item in result.get("skipped", []))
            raise error
        if result.get("error"):
            raise DocumentExtractionUnavailable("isolated PDF extraction failed")
        documents = [Document.model_validate(item) for item in result["documents"]]
        if tolerant:
            return TolerantExtraction(documents=documents, skipped=tuple(SkippedPage(**item) for item in result["skipped"]), page_count=result["page_count"])
        return documents
    finally:
        if process.is_alive():
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                process.kill()
        process.join()
        reader.close()


class InputKind(StrEnum):
    PDF = "pypdf"
    TEXT = "text"
    DIRECTORY = "directory"
    WEB = "web"
    PPTX = "pptx"
    PPT = "ppt"
    UNSTRUCTURED = "unstructured"


def _bounded_documents(
    documents: Iterable[Document], *, max_pages: int | None = None
) -> list[Document]:
    """Stop consuming loader output as soon as an extraction limit is hit."""
    loaded: list[Document] = []
    characters = 0
    for document in documents:
        if max_pages is not None and len(loaded) >= max_pages:
            raise ValueError("PDF exceeds MAX_PDF_PAGES")
        characters += len(document.page_content)
        if characters > MAX_EXTRACTED_CHARACTERS:
            raise ValueError("Extracted document exceeds MAX_EXTRACTED_CHARACTERS")
        loaded.append(document)
    return loaded


class DocumentLoaderRouter:
    """Routes a URL or trusted local path to one LangChain document loader."""

    def __init__(self, *, pdf_isolation: PdfIsolationSettings | None = None, web_settings: SafeWebSettings | None = None):
        self._pdf_isolation = pdf_isolation or PdfIsolationSettings.from_environment()
        self._web_settings = web_settings or SafeWebSettings.from_environment()

    def _pdf_policy(self, remaining: float | None) -> PdfIsolationSettings:
        if remaining is None:
            return self._pdf_isolation
        if remaining <= 0:
            raise DocumentExtractionRejected("PDF extraction exceeded its timeout", code="extraction_timeout")
        return replace(self._pdf_isolation, timeout_seconds=min(remaining, self._pdf_isolation.timeout_seconds))

    text_extensions = {".txt", ".md", ".csv", ".json", ".html", ".htm", ".xml"}

    def detect(
        self,
        *,
        source: str,
        content_type: str | None = None,
        requested_kind: str = "auto",
    ) -> InputKind:
        if requested_kind != "auto":
            try:
                return InputKind(requested_kind)
            except ValueError as error:
                raise ValueError(f"Unsupported input kind: {requested_kind}") from error

        parsed = urlparse(source)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return InputKind.WEB

        path = Path(source)
        if path.is_dir():
            return InputKind.DIRECTORY
        if path.suffix.lower() == ".pdf" or content_type == "application/pdf":
            return InputKind.PDF
        if path.suffix.lower() == ".pptx" or content_type == "application/vnd.openxmlformats-officedocument.presentationml.presentation":
            return InputKind.PPTX
        if path.suffix.lower() == ".ppt" or content_type == "application/vnd.ms-powerpoint":
            return InputKind.PPT
        if path.suffix.lower() in self.text_extensions or (content_type or "").startswith("text/"):
            return InputKind.TEXT
        return InputKind.UNSTRUCTURED

    def load_tolerant(self, *, kind: InputKind, source: str, timeout_seconds: float | None = None) -> TolerantExtraction | list[Document]:
        """LMS content only (decision ق-K): paginated files leave unreadable pages out.

        A PDF or PPTX is read by the tolerant loader, which returns the
        readable pages and the pages it left out; every other kind is the
        ordinary ``load`` (one document, nothing to leave out).
        """
        if kind is InputKind.PDF:
            policy = self._pdf_policy(timeout_seconds)
            loaded = (_isolated_pdf(source, tolerant=True, settings=policy)
                      if self._pdf_isolation.enabled else load_pdf_documents_tolerant(source))
        elif kind is InputKind.PPTX:
            loaded = load_pptx_documents_tolerant(source)
        elif kind is InputKind.PPT:
            loaded = load_ppt_documents_tolerant(source)
        else:
            return self.load(kind=kind, source=source)
        return TolerantExtraction(
            documents=_bounded_documents(loaded.documents, max_pages=MAX_PDF_PAGES),
            skipped=loaded.skipped,
            page_count=loaded.page_count,
        )

    def load(self, *, kind: InputKind, source: str, timeout_seconds: float | None = None) -> list[Document]:
        """Load into LangChain Documents; splitting deliberately happens later."""
        if kind is InputKind.PDF:
            policy = self._pdf_policy(timeout_seconds)
            loaded = (_isolated_pdf(source, tolerant=False, settings=policy)
                      if self._pdf_isolation.enabled else load_pdf_documents(source))
            return _bounded_documents(loaded, max_pages=MAX_PDF_PAGES)
        if kind is InputKind.PPTX:
            return _bounded_documents(load_pptx_documents(source), max_pages=MAX_PDF_PAGES)
        if kind is InputKind.PPT:
            return _bounded_documents(load_ppt_documents(source), max_pages=MAX_PDF_PAGES)
        if kind is InputKind.TEXT:
            from langchain_community.document_loaders import TextLoader

            # DataController admits only UTF-8 text uploads.  Keeping the
            # loader equally strict avoids a runtime chardet dependency and
            # prevents an expensive best-effort decode before the extraction
            # bound below can stop it.
            return _bounded_documents(
                TextLoader(source, encoding="utf-8", autodetect_encoding=False).load()
            )
        if kind is InputKind.DIRECTORY:
            root = Path(source)
            if not root.is_dir():
                raise ValueError("Directory input must be an existing directory")
            paths: list[Path] = []
            for path in root.rglob("*"):
                # Match the existing loader policy of excluding hidden files.
                if any(part.startswith(".") for part in path.relative_to(root).parts):
                    continue
                if path.is_file():
                    paths.append(path)
                    if len(paths) > MAX_DIRECTORY_FILES:
                        raise ValueError("Directory exceeds MAX_DIRECTORY_FILES")

            def load_files():
                for path in sorted(paths):
                    yield from self.load(kind=self.detect(source=str(path)), source=str(path))

            return _bounded_documents(load_files())
        if kind is InputKind.WEB:
            return _bounded_documents(load_public_webpage(source, settings=self._web_settings))

        # Local bounded XML extraction retains simple table columns without
        # downloading a model or treating Word blocks as physical pages.
        if Path(source).suffix.lower() == ".docx":
            return _bounded_documents(load_docx_documents(source))

        from langchain_community.document_loaders import UnstructuredFileLoader

        try:
            return _bounded_documents(UnstructuredFileLoader(source, mode="elements").load())
        except RuntimeError as error:
            raise RuntimeError(
                "Unstructured could not extract this document. Install the "
                "required local Unstructured extras/models during deployment; "
                "the API will not download models at request time."
            ) from error
