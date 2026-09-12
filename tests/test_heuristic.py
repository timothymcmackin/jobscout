"""Heuristic prefilter: keyword scoring and threshold-based ranking."""

import unittest

import pathsetup  # noqa: F401
import heuristic as H


class TestKeywords(unittest.TestCase):
    def test_drops_stopwords_and_dedups(self):
        kws = H._keywords(["senior backend engineer", "backend platform"])
        self.assertIn("backend", kws)
        self.assertIn("platform", kws)
        self.assertNotIn("senior", kws)      # stopword
        self.assertNotIn("engineer", kws)    # stopword
        self.assertEqual(len(kws), len(set(kws)))  # no dupes

    def test_keeps_whole_phrase(self):
        self.assertIn("backend platform", H._keywords(["backend platform"]))


class TestScore(unittest.TestCase):
    def test_title_weighs_more_than_description(self):
        kws = ["backend"]
        self.assertEqual(H.score("Backend role", "", kws), H.TITLE_HIT)
        self.assertEqual(H.score("", "needs backend", kws), H.DESC_HIT)
        self.assertGreater(H.TITLE_HIT, H.DESC_HIT)

    def test_no_match_zero(self):
        self.assertEqual(H.score("Sales rep", "cold calling", ["backend"]), 0)


class TestRank(unittest.TestCase):
    def test_drops_below_threshold_and_orders(self):
        jobs = [
            {"title": "Backend platform engineer", "description": "backend platform"},
            {"title": "Backend role", "description": ""},
            {"title": "Barista", "description": "coffee"},
        ]
        ranked = H.rank(jobs, ["backend platform"], top_n=10)
        self.assertEqual(len(ranked), 2)  # barista dropped
        self.assertGreaterEqual(ranked[0]["_score"], ranked[1]["_score"])

    def test_respects_top_n(self):
        jobs = [{"title": "backend", "description": ""} for _ in range(5)]
        self.assertEqual(len(H.rank(jobs, ["backend"], top_n=2)), 2)


class _FakeEmbedder:
    """Maps each text to a fixed vector by a keyword the test controls."""
    def __init__(self, table, fail=False):
        self.table, self.fail = table, fail
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.fail:
            return None
        return [self.table.get(next((k for k in self.table if k in t), None), [0.0, 0.0, 1.0])
                for t in texts]


class TestSemanticRank(unittest.TestCase):
    JOBS = [
        {"title": "Backend platform engineer", "description": "backend platform"},
        {"title": "Documentation Engineer", "description": "you will write API docs"},
        {"title": "Barista", "description": "coffee"},
        {"title": "Sales rep", "description": "cold calling"},
        {"title": "Truck driver", "description": "routes"},
        {"title": "Nurse", "description": "ward"},
        {"title": "Chef", "description": "kitchen"},
        {"title": "Pilot", "description": "flights"},
    ]

    def _jobs(self):
        return [dict(j) for j in self.JOBS]

    def test_zero_keyword_outlier_is_rescued_and_ranked(self):
        # First matching key wins, so the job titles come before the intent
        # string (which job 0's description also contains).
        table = {"Backend platform engineer": [0.9, 0.1, 0.0],
                 "Documentation": [0.8, 0.2, 0.0],               # semantically close
                 "backend platform": [1.0, 0.0, 0.0]}            # the intent
        emb = _FakeEmbedder(table)
        ranked = H.rank(self._jobs(), ["backend platform"], top_n=10, embedder=emb)
        titles = [j["title"] for j in ranked]
        self.assertEqual(titles[0], "Backend platform engineer")   # keyword + meaning
        self.assertIn("Documentation Engineer", titles)              # rescued on meaning
        self.assertNotIn("Barista", titles)
        self.assertIn("_sim", ranked[0])
        # The intent string is embedded first, then one text per job.
        self.assertEqual(len(emb.calls[0]), 1 + len(self.JOBS))
        self.assertTrue(emb.calls[0][0].startswith("backend platform"))

    def test_embedding_failure_falls_back_to_keywords(self):
        emb = _FakeEmbedder({}, fail=True)
        ranked = H.rank(self._jobs(), ["backend platform"], top_n=10, embedder=emb)
        self.assertEqual([j["title"] for j in ranked], ["Backend platform engineer"])
        self.assertNotIn("_sim", ranked[0])

    def test_no_embedder_is_the_old_behaviour(self):
        plain = H.rank(self._jobs(), ["backend platform"], top_n=10)
        self.assertEqual([j["title"] for j in plain], ["Backend platform engineer"])

    def test_intent_text_includes_seniority(self):
        self.assertEqual(H.intent_text(["a", " ", "b"], " senior "), "a; b; senior")
        self.assertEqual(H.intent_text([], ""), "")

    def test_uniform_similarity_rescues_nothing(self):
        emb = _FakeEmbedder({})   # every text -> the same vector, std == 0
        ranked = H.rank(self._jobs(), ["backend platform"], top_n=10, embedder=emb)
        self.assertEqual([j["title"] for j in ranked], ["Backend platform engineer"])


class TestTrace(unittest.TestCase):
    """rank() returns survivors only, so `trace` is the audit log's one chance to
    learn why everything else was dropped."""

    JOBS = TestSemanticRank.JOBS

    def _jobs(self):
        return [dict(j) for j in self.JOBS]

    def test_changes_nothing_about_the_ranking(self):
        """The out-param must be inert — an audit that perturbs the thing it
        audits is worthless."""
        plain = H.rank(self._jobs(), ["backend platform"], top_n=3)
        traced = H.rank(self._jobs(), ["backend platform"], top_n=3, trace={})
        self.assertEqual([j["title"] for j in plain], [j["title"] for j in traced])
        self.assertEqual([j["_score"] for j in plain], [j["_score"] for j in traced])

    def test_one_entry_per_input_job_in_input_order(self):
        jobs = self._jobs()
        trace = {}
        H.rank(jobs, ["backend platform"], top_n=2, trace=trace)
        self.assertEqual(len(trace["jobs"]), len(jobs))
        self.assertEqual(trace["cap"], 2)
        self.assertEqual(trace["threshold"], H.PREFILTER_THRESHOLD)
        self.assertFalse(trace["embedded"])

    def test_keyword_and_semantic_components_are_separable(self):
        """_score += semantic destroys the keyword value, so the trace has to have
        captured it on the way past."""
        table = {"Backend platform engineer": [0.9, 0.1, 0.0],
                 "Documentation": [0.8, 0.2, 0.0],
                 "backend platform": [1.0, 0.0, 0.0]}
        jobs = self._jobs()
        trace = {}
        H.rank(jobs, ["backend platform"], top_n=10,
               embedder=_FakeEmbedder(table), trace=trace)
        self.assertTrue(trace["embedded"])
        keywords = H._keywords(["backend platform"])
        for job, entry in zip(jobs, trace["jobs"]):
            with self.subTest(title=job["title"]):
                self.assertEqual(entry["keyword_score"] + entry["semantic_points"],
                                 entry["score"])
                self.assertEqual(
                    entry["keyword_score"],
                    H.score(job["title"], job["description"], keywords))

    def test_marks_cleared_vs_over_cap(self):
        jobs = [{"title": "backend platform", "description": "backend platform"},
                {"title": "backend", "description": ""},
                {"title": "Barista", "description": "coffee"}]
        trace = {}
        returned = H.rank(jobs, ["backend platform"], top_n=1, trace=trace)
        by_title = {j["title"]: e for j, e in zip(jobs, trace["jobs"])}
        # Cleared the filter and was judged.
        self.assertTrue(by_title["backend platform"]["returned"])
        # Cleared the filter, lost the cap — the near-miss case.
        self.assertTrue(by_title["backend"]["cleared"])
        self.assertFalse(by_title["backend"]["returned"])
        # Never cleared the filter at all.
        self.assertFalse(by_title["Barista"]["cleared"])
        self.assertEqual(trace["cutoff_score"], returned[-1]["_score"])
        self.assertEqual(trace["kept"], 2)

    def test_cutoff_score_is_none_when_nothing_survives(self):
        trace = {}
        H.rank([{"title": "Barista", "description": "coffee"}],
               ["backend"], top_n=5, trace=trace)
        self.assertIsNone(trace["cutoff_score"])

    def test_rescued_marks_the_zero_keyword_outlier(self):
        table = {"Backend platform engineer": [0.9, 0.1, 0.0],
                 "Documentation": [0.8, 0.2, 0.0],
                 "backend platform": [1.0, 0.0, 0.0]}
        jobs = self._jobs()
        trace = {}
        H.rank(jobs, ["backend platform"], top_n=10,
               embedder=_FakeEmbedder(table), trace=trace)
        by_title = {j["title"]: e for j, e in zip(jobs, trace["jobs"])}
        docs = by_title["Documentation Engineer"]
        self.assertEqual(docs["keyword_score"], 0)
        self.assertTrue(docs["rescued"])        # kept on meaning alone
        self.assertTrue(docs["cleared"])
        # A keyword match is not a rescue.
        self.assertFalse(by_title["Backend platform engineer"]["rescued"])

    def test_a_high_final_score_can_still_be_dropped(self):
        """The trap the audit's wording depends on: rank() tests the KEYWORD score
        against the threshold before adding the semantic points, so a dropped job
        can carry a final _score far above the threshold. 'Below threshold' would
        be a lie; the disposition says 'no match' instead."""
        # Barista's similarity (0.75) is high enough to earn most of EMBED_WEIGHT
        # once min-max normalised, but still under the batch's mean + 1.5σ, so it
        # is NOT rescued — the exact corner where score and survival disagree.
        table = {"Backend platform engineer": [1.0, 0.0, 0.0],
                 "Barista": [0.75, 0.6614, 0.0],
                 "backend platform": [1.0, 0.0, 0.0]}
        jobs = self._jobs()
        trace = {}
        ranked = H.rank(jobs, ["backend platform"], top_n=10,
                        embedder=_FakeEmbedder(table), trace=trace)
        by_title = {j["title"]: e for j, e in zip(jobs, trace["jobs"])}
        barista = by_title["Barista"]
        self.assertNotIn("Barista", [j["title"] for j in ranked])
        self.assertFalse(barista["cleared"])
        self.assertEqual(barista["keyword_score"], 0)
        self.assertGreater(barista["score"], H.PREFILTER_THRESHOLD)


if __name__ == "__main__":
    unittest.main()
