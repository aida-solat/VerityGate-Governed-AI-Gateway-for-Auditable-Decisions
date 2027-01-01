from ..config import Settings
from .base import EvidenceStore


def create_store(settings: Settings) -> EvidenceStore:
    if settings.retrieval_backend == "postgres":
        raise NotImplementedError("postgres retrieval")
    from .store import ReferenceStore
    return ReferenceStore()
