"""Split plain text or Markdown into overlapping chunks.

Sections never share a chunk. Within a section, whole sentences are packed up
to a token budget, and the last sentences of one chunk open the next one.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

CHUNKER_VERSION = "1"
MAX_TOKENS = 160
OVERLAP_TOKENS = 30
MAX_CHUNKS = 400


@dataclass(frozen=True)
class Chunk:
    heading: str
    text: str


def _sections(text: str) -> list[tuple[str, str]]:
    sections, heading, lines = [], "", []
    for line in text.replace("\r\n", "\n").split("\n"):
        match = re.fullmatch(r"#{1,6}\s+(.+?)\s*#*", line)
        if match:
            sections.append((heading, "\n".join(lines)))
            heading, lines = match.group(1), []
        else:
            lines.append(line)
    sections.append((heading, "\n".join(lines)))
    return [(h, t.strip()) for h, t in sections if t.strip()]


def _pieces(text: str, count: Callable[[str], int]) -> list[str]:
    """Sentences, with any that exceed the budget split at words."""
    pieces = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n{2,}", text):
        sentence = " ".join(sentence.split())
        if not sentence:
            continue
        if count(sentence) <= MAX_TOKENS:
            pieces.append(sentence)
            continue
        words, part = sentence.split(" "), []
        for word in words:
            # Very long "words" (URLs, base64) are cut so no piece is oversized.
            for bit in (word[i:i + 200] for i in range(0, len(word), 200)):
                if part and count(" ".join([*part, bit])) > MAX_TOKENS:
                    pieces.append(" ".join(part))
                    part = []
                part.append(bit)
        pieces.append(" ".join(part))
    return pieces


def chunk(title: str, text: str, count: Callable[[str], int]) -> list[Chunk]:
    chunks: list[Chunk] = []
    for heading, body in _sections(text):
        label = " - ".join(x for x in (title, heading) if x)
        current: list[str] = []
        for piece in _pieces(body, count):
            if current and count(" ".join([*current, piece])) > MAX_TOKENS:
                chunks.append(Chunk(label, " ".join(current)))
                overlap: list[str] = []
                for previous in reversed(current):
                    if count(" ".join([previous, *overlap])) > OVERLAP_TOKENS:
                        break
                    overlap.insert(0, previous)
                current = overlap if count(" ".join([*overlap, piece])) <= MAX_TOKENS else []
            current.append(piece)
        chunks.append(Chunk(label, " ".join(current)))
    return chunks
