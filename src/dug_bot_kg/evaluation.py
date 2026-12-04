"""Helpers for comparing two KG builds: full-text query terms, ranking metrics, agreement and sampling.

The evaluation scripts live in ``eval/``; this module holds the parts worth unit-testing.
"""

import hashlib
import math
import random
import re
from collections.abc import Hashable, Iterable, Sequence

from . import biolink

# Nodes that aren't concepts, for excluding them from concept searches.
NON_CONCEPT_LABELS = (biolink.STUDY_VARIABLE, biolink.STUDY, biolink.DATASET)
_TERM_RE = re.compile(r"[^\W_]+")


def fts_terms(text: str) -> str:
    """A full-text query that matches the words of ``text``.

    FalkorDB's full-text indexes split text on punctuation, so "Crohn's" is indexed as "crohn" and "s".
    Passing the raw string would make the punctuation query syntax (or a syntax error); joining the
    words with spaces asks for all of them, as the index tokenized them.
    """
    return " ".join(_TERM_RE.findall(text))


def normalized(text: str) -> str:
    """Lower-cased words joined by single spaces, for comparing a query with names and synonyms."""
    return " ".join(_TERM_RE.findall(text.lower()))


def exact_first(query: str, hits: Sequence[tuple[str, str | None, Sequence[str] | None]]) -> list[str]:
    """Re-rank search hits so concepts whose name or a synonym equals the query come first.

    ``hits`` are (id, name, synonyms) in the index's order; the order is kept otherwise.
    """
    want = normalized(query)

    def exact(hit) -> bool:
        _, name, synonyms = hit
        return any(normalized(term) == want for term in [name or "", *(synonyms or [])])

    return [hit[0] for hit in sorted(hits, key=lambda hit: not exact(hit))]


def rank_of(ranked: Sequence[str], expected: Iterable[str]) -> int | None:
    """1-based position of the first expected id in ``ranked``, or None."""
    want = set(expected)
    return next((i for i, item in enumerate(ranked, 1) if item in want), None)


def search_metrics(ranks: Sequence[int | None], ks: Sequence[int] = (1, 10)) -> dict:
    """hit@k and mean reciprocal rank over queries, given each query's rank (None = not found)."""
    n = len(ranks)
    if not n:
        return {"queries": 0}
    out = {"queries": n}
    for k in ks:
        out[f"hit@{k}"] = round(sum(1 for r in ranks if r is not None and r <= k) / n, 4)
    out["mrr"] = round(sum(1 / r for r in ranks if r) / n, 4)
    return out


def precision_at_k(gains: Sequence[float], k: int, threshold: float = 1) -> float:
    """Share of the first k results with gain >= threshold (missing results count as not relevant)."""
    return sum(1 for g in gains[:k] if g >= threshold) / k


def dcg(gains: Sequence[float]) -> float:
    return sum(g / math.log2(i + 1) for i, g in enumerate(gains, 1))


def ndcg_at_k(gains: Sequence[float], pool: Iterable[float], k: int) -> float:
    """nDCG@k against the best ordering of every judged result in the pool."""
    ideal = dcg(sorted(pool, reverse=True)[:k])
    return dcg(gains[:k]) / ideal if ideal else 0.0


def wilson_ci(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a proportion (95% by default)."""
    if not n:
        return (0.0, 1.0)
    p = successes / n
    centre = p + z * z / (2 * n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    scale = 1 + z * z / n
    return (round(max(0.0, (centre - half) / scale), 4), round(min(1.0, (centre + half) / scale), 4))


def cohen_kappa(a: Sequence[Hashable], b: Sequence[Hashable]) -> float | None:
    """Cohen's kappa between two raters' labels for the same items (None if undefined)."""
    if len(a) != len(b):
        raise ValueError("raters labelled different numbers of items")
    n = len(a)
    if not n:
        return None
    observed = sum(x == y for x, y in zip(a, b)) / n
    labels = set(a) | set(b)
    expected = sum((list(a).count(label) / n) * (list(b).count(label) / n) for label in labels)
    return None if expected == 1 else round((observed - expected) / (1 - expected), 4)


def sign_test(wins: int, losses: int) -> float:
    """Two-sided exact sign test p-value (ties excluded)."""
    n = wins + losses
    if not n:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(wins, losses) + 1)) / 2 ** n
    return round(min(1.0, 2 * tail), 4)


def allocate(total: int, weights: dict[Hashable, int]) -> dict[Hashable, int]:
    """Split ``total`` across strata in proportion to ``weights`` (largest remainder, ties by key)."""
    size = sum(weights.values())
    if not size:
        return {key: 0 for key in weights}
    exact = {key: total * w / size for key, w in weights.items()}
    out = {key: math.floor(v) for key, v in exact.items()}
    by_remainder = sorted(weights, key=lambda key: (-(exact[key] - out[key]), str(key)))
    for key in by_remainder[:total - sum(out.values())]:
        out[key] += 1
    return out


class Reservoirs:
    """Seeded uniform samples of fixed size per stratum, from one pass over a stream."""

    def __init__(self, sizes: dict[Hashable, int], seed: int):
        self.sizes = sizes
        self.seen: dict[Hashable, int] = {}
        self.samples: dict[Hashable, list] = {key: [] for key in sizes}
        self.rng = random.Random(seed)

    def offer(self, stratum: Hashable, item) -> None:
        k = self.sizes.get(stratum, 0)
        if not k:
            return
        seen = self.seen[stratum] = self.seen.get(stratum, 0) + 1
        sample = self.samples[stratum]
        if len(sample) < k:
            sample.append(item)
        else:
            j = self.rng.randrange(seen)
            if j < k:
                sample[j] = item


def item_id(seed: int, key: str) -> str:
    """A short opaque id, so judges can't read an item's origin from its id."""
    return hashlib.sha1(f"{seed}:{key}".encode()).hexdigest()[:10]
