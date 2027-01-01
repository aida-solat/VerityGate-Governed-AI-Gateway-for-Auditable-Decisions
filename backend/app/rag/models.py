"""Local ONNX models for retrieval: a text embedder and a cross-encoder.

Files are pinned by revision and SHA-256 in models.json and fetched by
scripts/fetch_models.py. Nothing is downloaded here, no text leaves the
process, and a missing or altered file is an error, never a silent substitute.

ONNX Runtime sends usage telemetry to Microsoft unless it is told not to. This
is the only module that may import it, because the switch must be set first.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Protocol

import numpy as np

MANIFEST: dict[str, dict] = json.loads((Path(__file__).parent / "models.json").read_text())


class ModelUnavailable(RuntimeError):
    pass


class Embedder(Protocol):
    name: str
    dimensions: int

    def embed_documents(self, texts: list[str]) -> np.ndarray: ...

    def embed_query(self, text: str) -> np.ndarray: ...

    def count_tokens(self, text: str) -> int: ...


class Reranker(Protocol):
    name: str

    def score(self, query: str, texts: list[str]) -> list[float]:
        """Relevance from 0 to 1 for each text."""


class _OnnxModel:
    def __init__(self, kind: str, folder: Path) -> None:
        spec = MANIFEST[kind]
        self.spec = spec
        self.name = f"{spec['id']}@{spec['revision'][:12]}"
        folder = folder / spec["directory"]
        for remote, expected in spec["files"].items():
            path = folder / Path(remote).name
            if not path.is_file():
                raise ModelUnavailable(f"{path} is missing; run scripts/fetch_models.py")
            with path.open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != expected:
                    raise ModelUnavailable(f"{path} does not match its pinned checksum")
        # Read once, when the library loads. Its API for this comes too late: one
        # event is sent anyway. Overwritten, because "" or "0" mean telemetry.
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"
        try:
            import onnxruntime
            from tokenizers import Padding, Tokenizer, Truncation
        except ImportError as exc:
            raise ModelUnavailable("onnxruntime and tokenizers are not installed") from exc
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 2  # leave cores for concurrent requests
        options.inter_op_num_threads = 1
        self._session = onnxruntime.InferenceSession(
            str(folder / "model.onnx"), options, providers=["CPUExecutionProvider"])
        self._inputs = {i.name for i in self._session.get_inputs()}
        tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        tokenizer.padding = Padding(pad_id=0, pad_token="[PAD]")
        tokenizer.truncation = Truncation(max_length=spec["max_tokens"])
        self._tokenizer = tokenizer.compile()
        # Bounds CPU use when many requests arrive together.
        self._slots = threading.BoundedSemaphore(2)

    def _run(self, inputs: list) -> np.ndarray:
        encoded = self._tokenizer.encode_batch(inputs)
        feed = {
            "input_ids": np.array([e.ids for e in encoded], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in encoded], dtype=np.int64),
            "token_type_ids": np.array([e.type_ids for e in encoded], dtype=np.int64),
        }
        with self._slots:
            return self._session.run(None, {k: v for k, v in feed.items()
                                            if k in self._inputs})[0]


class OnnxEmbedder(_OnnxModel):
    def __init__(self, folder: Path) -> None:
        super().__init__("embedding", folder)
        self.dimensions: int = self.spec["dimensions"]

    def _embed(self, texts: list[str]) -> np.ndarray:
        # First-token pooling, then unit length, as the model card specifies.
        vectors = np.concatenate([self._run(texts[i:i + 16])[:, 0]
                                  for i in range(0, len(texts), 16)])
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return self._embed(texts)

    def embed_query(self, text: str) -> np.ndarray:
        return self._embed([self.spec["query_prefix"] + text])[0]

    def count_tokens(self, text: str) -> int:
        return len(self._tokenizer.encode(text, add_special_tokens=False, padding=None,
                                          truncation=None).ids)


class OnnxReranker(_OnnxModel):
    def __init__(self, folder: Path) -> None:
        super().__init__("reranker", folder)

    def score(self, query: str, texts: list[str]) -> list[float]:
        logits = self._run([(query, t) for t in texts])[:, 0].astype(float)
        return [float(s) for s in 1.0 / (1.0 + np.exp(-logits))]
