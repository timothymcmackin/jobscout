"""Optional embedding rerank for the candidate prefilter (local Ollama).

The keyword prefilter (heuristic.py) only sees postings that literally echo a
search term, so "Documentation Engineer" scores 0 against "technical writer"
and never reaches the judge. Embeddings rank by meaning instead: one vector
for the user's search intent, one per posting, cosine similarity between
them. This module is the Ollama /api/embed client; heuristic.rank does the
mixing. Everything fails SOFT — any error returns None and the keyword
ranking stands alone, exactly as before.

Trust: posting text is hostile but is only ever data to the embedding model
(no instructions are followed from it); the response is validated
field-by-field and shape-checked before use.
"""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.request

EMBED_BATCH = 64             # texts per /api/embed call
EMBED_TIMEOUT = 120          # per batch; a stalled model can't hang the run
MAX_EMBED_CHARS = 1_500      # title + head of the description is enough signal


class Embedder:
    """A resolved embedding model on a local Ollama."""

    def __init__(self, model: str, ollama_base: str):
        self.model = model
        self.base = ollama_base.rstrip("/")

    def _call(self, inputs: list[str]) -> list[list[float]] | None:
        body = {"model": self.model, "input": inputs}
        req = urllib.request.Request(
            f"{self.base}/api/embed",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=EMBED_TIMEOUT) as resp:
                payload = json.load(resp)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        vectors = payload.get("embeddings") if isinstance(payload, dict) else None
        if not isinstance(vectors, list) or len(vectors) != len(inputs):
            return None
        out: list[list[float]] = []
        for vec in vectors:
            if (not isinstance(vec, list) or not vec
                    or not all(isinstance(x, (int, float)) and math.isfinite(x) for x in vec)):
                return None
            out.append([float(x) for x in vec])
        return out

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        """Vectors for `texts` in order, or None on ANY failure (fail soft)."""
        if not texts:
            return []
        out: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH):
            chunk = [(t or " ")[:MAX_EMBED_CHARS] for t in texts[start:start + EMBED_BATCH]]
            vectors = self._call(chunk)
            if vectors is None:
                return None
            out.extend(vectors)
        return out

    def available(self) -> bool:
        """One tiny probe: is the model pulled and answering?"""
        return self._call(["ok"]) is not None


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)
