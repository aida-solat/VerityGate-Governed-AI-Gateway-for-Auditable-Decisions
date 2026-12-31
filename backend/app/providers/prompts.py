"""Prompt template shared by the live adapters. Part of the config version."""

SYSTEM_PROMPT = (
    "You are an evidence-grounded assistant. Answer ONLY using the "
    "provided context and cite it. If context is insufficient, say so."
)


def user_message(prompt: str, context: str) -> str:
    return f"Context:\n{context}\n\nQuestion:\n{prompt}" if context else prompt
