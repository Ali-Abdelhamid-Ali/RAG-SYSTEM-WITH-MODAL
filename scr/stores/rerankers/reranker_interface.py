from abc import ABC, abstractmethod


class RerankerInterface(ABC):
    @abstractmethod
    def score(self, query: str, documents: list[str]) -> list[float]:
        raise NotImplementedError
