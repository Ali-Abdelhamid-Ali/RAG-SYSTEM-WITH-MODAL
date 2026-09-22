from abc import ABC, abstractmethod


class LLMInterface(ABC):
    @abstractmethod
    def predict(self, text: str, image_path: str | None = None) -> str:
        pass