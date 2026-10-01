from .providers.Qdrantdbprovider import QdrantDBProvider
from .vectordbenums import VectorDatabaseProvider
from .vectordbinterface import VectorDatabaseInterface


def create_vector_database(
    provider: VectorDatabaseProvider = VectorDatabaseProvider.QDRANT,
) -> VectorDatabaseInterface:
    if provider is VectorDatabaseProvider.QDRANT:
        return QdrantDBProvider()
    raise ValueError(f"Unsupported vector database provider: {provider}")
