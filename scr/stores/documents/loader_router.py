"""Automatically select the right LangChain loader for an input source."""

from enum import StrEnum
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

from langchain_core.documents import Document

from scr.helper import MAX_DIRECTORY_FILES, MAX_EXTRACTED_CHARACTERS, MAX_PDF_PAGES

from .extraction import (
    TolerantExtraction,
    load_docx_documents,
    load_pdf_documents,
    load_pdf_documents_tolerant,
    load_ppt_documents,
    load_ppt_documents_tolerant,
    load_pptx_documents,
    load_pptx_documents_tolerant,
)
from .safe_web import load_public_webpage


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

    def load_tolerant(self, *, kind: InputKind, source: str) -> TolerantExtraction | list[Document]:
        """LMS content only (decision ق-K): paginated files leave unreadable pages out.

        A PDF or PPTX is read by the tolerant loader, which returns the
        readable pages and the pages it left out; every other kind is the
        ordinary ``load`` (one document, nothing to leave out).
        """
        if kind is InputKind.PDF:
            loaded = load_pdf_documents_tolerant(source)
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

    def load(self, *, kind: InputKind, source: str) -> list[Document]:
        """Load into LangChain Documents; splitting deliberately happens later."""
        if kind is InputKind.PDF:
            return _bounded_documents(load_pdf_documents(source), max_pages=MAX_PDF_PAGES)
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
            return _bounded_documents(load_public_webpage(source))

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
