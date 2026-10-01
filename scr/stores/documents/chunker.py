"""LangChain chunking policy used for every loader output."""

from langchain_core.documents import Document

from .token_count import count_tokens


class LangChainDocumentChunker:
    def __init__(self, *, chunk_size: int = 700, chunk_overlap: int = 200):
        if chunk_size <= 0 or chunk_overlap < 0 or chunk_overlap >= chunk_size:
            raise ValueError("chunk_size must be positive and greater than chunk_overlap")
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def split(self, documents: list[Document]) -> list[Document]:
        from langchain_text_splitters import RecursiveCharacterTextSplitter

        splitter = RecursiveCharacterTextSplitter(
            # (b) Token-aware chunks preserve context across boundaries while
            # keeping each BGE embedding within a predictable budget.
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
            length_function=count_tokens,
            separators=["\n\n", "\n", ". ", " ", ""],
        )
        return splitter.split_documents(documents)
