"""Ollama /api/embed client: validated output, fail-soft everywhere."""

import io
import json
import unittest
from unittest.mock import patch

import pathsetup  # noqa: F401
import embed as E


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _urlopen_returning(payload):
    def fake(req, timeout=None):
        fake.bodies.append(json.loads(req.data))
        return _Resp(json.dumps(payload).encode())
    fake.bodies = []
    return fake


class TestEmbedder(unittest.TestCase):
    def test_batches_and_returns_vectors_in_order(self):
        fake = _urlopen_returning({"embeddings": [[1.0, 0.0]] * E.EMBED_BATCH})
        emb = E.Embedder("m", "http://o/")
        texts = [f"t{i}" for i in range(E.EMBED_BATCH * 2)]
        with patch.object(E.urllib.request, "urlopen", fake):
            out = emb.embed(texts)
        self.assertEqual(len(out), len(texts))
        self.assertEqual(len(fake.bodies), 2)
        self.assertEqual(fake.bodies[0]["model"], "m")
        self.assertEqual(fake.bodies[0]["input"][:2], ["t0", "t1"])

    def test_caps_each_text(self):
        fake = _urlopen_returning({"embeddings": [[1.0]]})
        with patch.object(E.urllib.request, "urlopen", fake):
            E.Embedder("m", "http://o").embed(["x" * 10_000])
        self.assertEqual(len(fake.bodies[0]["input"][0]), E.MAX_EMBED_CHARS)

    def test_bad_shapes_fail_soft(self):
        emb = E.Embedder("m", "http://o")
        for payload in ({"embeddings": [[1.0]]},          # count mismatch (2 inputs)
                        {"embeddings": "nope"}, [], {"embeddings": [[1.0], []]},
                        {"embeddings": [[1.0], ["x"]]}, {"embeddings": [[1.0], [float("nan")]]}):
            with patch.object(E.urllib.request, "urlopen", _urlopen_returning(payload)):
                self.assertIsNone(emb.embed(["a", "b"]), payload)

    def test_network_error_fails_soft(self):
        def boom(req, timeout=None):
            raise E.urllib.error.URLError("down")
        with patch.object(E.urllib.request, "urlopen", boom):
            self.assertIsNone(E.Embedder("m", "http://o").embed(["a"]))
            self.assertFalse(E.Embedder("m", "http://o").available())

    def test_empty_input_needs_no_call(self):
        with patch.object(E.urllib.request, "urlopen", side_effect=AssertionError("called")):
            self.assertEqual(E.Embedder("m", "http://o").embed([]), [])

    def test_cosine(self):
        self.assertAlmostEqual(E.cosine([1, 0], [1, 0]), 1.0)
        self.assertAlmostEqual(E.cosine([1, 0], [0, 1]), 0.0)
        self.assertEqual(E.cosine([1, 0], [1]), 0.0)     # length mismatch
        self.assertEqual(E.cosine([0, 0], [1, 0]), 0.0)  # zero vector


if __name__ == "__main__":
    unittest.main()
