"""A cheap pre-filter — NOT a fit judgement.

The LLM judge is the real gate; this only bounds how many postings we fetch +
judge, by ranking on how well a posting's title/description echo the user's own
search terms. It is deliberately generic (derived from `config.search.queries`,
nothing personal) and lenient: a low threshold lets genuine matches with sparse
keyword overlap still reach the judge.

Optional semantic layer: when an `Embedder` is supplied, every posting is also
scored by cosine similarity to the search intent and the two signals are
mixed. Similarity scales differ between embedding models, so nothing here
depends on an absolute value: the similarity is min-max normalised within the
run for ranking, and a posting with NO keyword hit is rescued only when its
similarity is an outlier for the batch (mean + RESCUE_SIGMA·std). If embedding
fails for any reason the keyword ranking stands alone, as before.
"""

from __future__ import annotations

import re
import statistics

import embed as _embed

TITLE_HIT = 12
DESC_HIT = 3
# Words too generic to carry signal as a standalone keyword.
STOPWORDS = {
    "and", "or", "the", "a", "an", "of", "for", "to", "in", "with", "remote",
    "senior", "junior", "lead", "staff", "manager", "engineer", "specialist",
}
# Keep at least this score to be judged. Low on purpose (see module docstring).
PREFILTER_THRESHOLD = 3
# A perfect (batch-max) semantic match is worth this many points — about three
# title hits, so meaning can outrank a single echoed keyword but not a title
# that literally names the role.
EMBED_WEIGHT = 40
# Zero-keyword postings are rescued when their similarity sits this many
# standard deviations above the batch mean.
RESCUE_SIGMA = 1.5


def _keywords(queries: list[str]) -> list[str]:
    """Distinct lowercase keywords from the search queries: each whole phrase
    plus its non-stopword tokens."""
    kws: list[str] = []
    seen: set[str] = set()
    for q in queries:
        phrase = q.lower().strip()
        for term in [phrase] + re.findall(r"[a-z0-9+#]+", phrase):
            if len(term) < 2 or term in STOPWORDS or term in seen:
                continue
            seen.add(term)
            kws.append(term)
    return kws


def score(title: str, description: str, keywords: list[str]) -> int:
    t = (title or "").lower()
    d = (description or "").lower()
    s = 0
    for kw in keywords:
        if kw in t:
            s += TITLE_HIT
        if kw in d:
            s += DESC_HIT
    return s


def intent_text(queries: list[str], seniority: str = "") -> str:
    """The one string that stands for what the user is looking for."""
    parts = [q.strip() for q in queries if q and q.strip()]
    if seniority.strip():
        parts.append(seniority.strip())
    return "; ".join(parts)


def _posting_text(job: dict) -> str:
    return f"{job.get('title', '')}\n{(job.get('description') or '')[:_embed.MAX_EMBED_CHARS]}"


def _similarities(jobs: list[dict], intent: str, embedder) -> list[float] | None:
    """Cosine similarity of every job to the intent, or None (fail soft)."""
    if embedder is None or not intent.strip() or not jobs:
        return None
    vectors = embedder.embed([intent] + [_posting_text(j) for j in jobs])
    if vectors is None or len(vectors) != len(jobs) + 1:
        return None
    query = vectors[0]
    return [_embed.cosine(query, v) for v in vectors[1:]]


def rank(jobs: list[dict], queries: list[str], top_n: int,
         embedder=None, seniority: str = "",
         trace: dict | None = None) -> list[dict]:
    """Annotate each job with a heuristic `_score`, drop those below the
    threshold, and return the strongest `top_n`, best first.

    With an embedder, `_score` also carries a normalised semantic component
    (and `_sim` the raw cosine), and semantically outlying postings survive
    the threshold even with zero keyword hits.

    `trace`, when given, is filled with why EVERY input job did or didn't make
    the cut — this function is the pipeline's biggest discarder and the return
    value only carries survivors, so without the out-param the reasons are
    unrecoverable (see brain/audit.py). Filling it changes no ranking."""
    keywords = _keywords(queries)
    # Kept alongside `_score` because the embedding branch below does
    # `_score += semantic` — it DESTROYS the keyword component, so an audit that
    # wants to report "12 keyword + 13 meaning" has to capture it here or not at all.
    keyword_scores = []
    for j in jobs:
        j["_score"] = score(j.get("title", ""), j.get("description", ""), keywords)
        keyword_scores.append(j["_score"])

    sims = _similarities(jobs, intent_text(queries, seniority), embedder)
    if sims is None:
        kept = [j for j in jobs if j["_score"] >= PREFILTER_THRESHOLD]
    else:
        lo, hi = min(sims), max(sims)
        spread = hi - lo
        mean = statistics.fmean(sims)
        std = statistics.pstdev(sims) if len(sims) > 1 else 0.0
        rescue_at = mean + RESCUE_SIGMA * std
        kept = []
        for j, sim in zip(jobs, sims):
            j["_sim"] = round(sim, 4)
            semantic = ((sim - lo) / spread) if spread > 0 else 0.0
            keyword_hit = j["_score"] >= PREFILTER_THRESHOLD
            j["_score"] += int(round(semantic * EMBED_WEIGHT))
            if keyword_hit or (std > 0 and sim >= rescue_at):
                kept.append(j)
    kept.sort(key=lambda j: j["_score"], reverse=True)
    returned = kept[:top_n]
    if trace is not None:
        _fill_trace(trace, jobs, keyword_scores, kept, returned, top_n,
                    embedded=sims is not None)
    return returned


def _fill_trace(trace: dict, jobs: list[dict], keyword_scores: list[int],
                kept: list[dict], returned: list[dict], top_n: int,
                embedded: bool) -> None:
    """Record, per INPUT job, whether it cleared the prefilter and where it
    ranked — enough for the audit log to separate the two very different ways a
    job is dropped here: it never cleared the filter, or it cleared and then lost
    the top_n cap. Keyed by `id()`, which is safe only because every dict in
    `jobs` is still alive on this line."""
    rank_of = {id(j): i for i, j in enumerate(kept)}
    returned_ids = {id(j) for j in returned}
    trace["threshold"] = PREFILTER_THRESHOLD
    trace["cap"] = top_n
    trace["kept"] = len(kept)
    trace["embedded"] = embedded
    # The lowest score that still made it — the reference line for "near miss".
    trace["cutoff_score"] = returned[-1]["_score"] if returned else None
    trace["jobs"] = [
        {
            "keyword_score": kw,
            # _score is keyword + semantic by now, so the difference IS the
            # semantic contribution (0 when no embedder ran).
            "semantic_points": j["_score"] - kw,
            "score": j["_score"],
            "sim": j.get("_sim"),
            # Survived on meaning alone: no keyword hit, yet kept anyway.
            "rescued": embedded and kw < PREFILTER_THRESHOLD and id(j) in rank_of,
            "cleared": id(j) in rank_of,
            "returned": id(j) in returned_ids,
            "rank": rank_of.get(id(j)),
        }
        for j, kw in zip(jobs, keyword_scores)
    ]
