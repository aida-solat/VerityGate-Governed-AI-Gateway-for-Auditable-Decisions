from pathlib import Path

from ..config import Settings
from .base import EvidenceStore


def create_store(settings: Settings) -> EvidenceStore:
    """The configured store, or an error. There is no fallback between them."""
    if settings.retrieval_backend == "reference":
        from .store import ReferenceStore
        return ReferenceStore()

    from .models import OnnxEmbedder, OnnxReranker
    from .postgres import PostgresStore, RetrievalOptions
    folder = Path(settings.models_dir)
    return PostgresStore(
        OnnxEmbedder(folder),
        OnnxReranker(folder) if settings.reranker_enabled else None,
        RetrievalOptions(top_k=settings.retrieval_top_k,
                         min_similarity=settings.retrieval_min_similarity))
