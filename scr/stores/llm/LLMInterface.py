from abc import ABC, abstractmethod

from scr.helper import MEDMO_DEFAULT_MAX_NEW_TOKENS


class LLMInterface(ABC):
    """The inference boundary.

    Implementations must only turn an already prepared text/image request into a
    response. Retrieval, embeddings, and memory intentionally live outside this
    interface.
    """

    @abstractmethod
    def predict(
        self,
        text: str | None = None,
        image_bytes: bytes | None = None,
        image_filename: str | None = None,
        max_new_tokens: int = MEDMO_DEFAULT_MAX_NEW_TOKENS,
    ) -> str:
        """Return a response for direct text and/or image input."""
        raise NotImplementedError
