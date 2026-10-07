"""Cross-night repeat filter: stop the digest re-reporting last week's stories.

Newsletters recap the week, so the same launch arrives as a fresh finding on
several nights and was landing in several digests (OpenAI Dots three times in
a week, Gemini 4 Argon three times). Two checks, both by embedding similarity
against the last `repeat_window_days` of digests (the digest_items table):

  1. Before synthesis: tonight's findings that match a finding an earlier
     digest CITED are left out of the prompt. Matching against cited findings
     only, not every past finding, so a story we extracted but never reported
     can still surface.
  2. After synthesis: a written item that matches an earlier digest item is
     dropped. Catches a repeat whose findings slipped under check 1.

Similarity alone cannot decide: true repeats score 0.88-0.97 (bge-small), but
two different papers on one narrow topic score as high (OSCAR vs WUSH-KV, both
2-bit KV quantization: 0.924). So similarity only nominates candidates, and
`confirm` (LLM.same_story) makes the call on the closest few. A failed or
missing confirmation keeps the item, and at most `max_checks` confirmations
run per night, so the filter can only ever cost a bounded few seconds.

Every function here is best-effort: callers catch any exception and carry on
without the filter, so a missing table or an embedding outage can never cost
a night's digest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable

import numpy as np

from painminer.db import DB
from painminer.pipeline.embed import parse_vector

CHUNK = 100   # ids per PostgREST in_() request, as elsewhere
CANDIDATES = 3   # closest past texts confirmed per finding/item

Confirm = Callable[[str, str], bool]


@dataclass
class RecentDigests:
    """What the last week of digests covered."""
    item_headlines: list[str] = field(default_factory=list)
    item_texts: list[str] = field(default_factory=list)   # what was embedded
    item_vectors: np.ndarray | None = None      # (n_items, d), unit rows
    cited_statements: list[str] = field(default_factory=list)
    cited_vectors: np.ndarray | None = None     # (n_cited, d), unit rows


def _unit(rows: list) -> np.ndarray | None:
    if not rows:
        return None
    m = np.asarray(rows, dtype=np.float32)
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return m / norms


def _finding_vectors(db: DB, ids: list[int]) -> dict[int, tuple[str, np.ndarray]]:
    """id -> (statement, embedding) for findings that have an embedding."""
    out: dict[int, tuple[str, np.ndarray]] = {}
    ids = sorted(set(ids))
    for i in range(0, len(ids), CHUNK):
        rows = (
            db.table("findings")
            .select("id, statement, embedding")
            .in_("id", ids[i:i + CHUNK])
            .execute()
            .data
        )
        for r in rows:
            if r.get("embedding"):
                out[r["id"]] = (r.get("statement") or "", parse_vector(r["embedding"]))
    return out


def load_recent(db: DB, day: date, window_days: int) -> RecentDigests:
    """Digest items from the `window_days` before `day` (never `day` itself,
    so a same-day rerun isn't filtered against its own first attempt)."""
    since = (day - timedelta(days=window_days)).isoformat()
    rows = (
        db.table("digest_items")
        .select("headline, body, finding_ids, embedding")
        .gte("digest_date", since)
        .lt("digest_date", day.isoformat())
        .execute()
        .data
    )
    recent = RecentDigests()
    with_vec = [r for r in rows if r.get("embedding")]
    recent.item_headlines = [r["headline"] for r in with_vec]
    recent.item_texts = [item_text(r) for r in with_vec]
    recent.item_vectors = _unit([r["embedding"] for r in with_vec])
    cited = _finding_vectors(db, [f for r in rows for f in (r.get("finding_ids") or [])])
    recent.cited_statements = [s for s, _ in cited.values()]
    recent.cited_vectors = _unit([v for _, v in cited.values()])
    return recent


class _Budget:
    def __init__(self, n: int) -> None:
        self.left = n


def _match(
    vec, matrix: np.ndarray, texts: list[str], text: str, threshold: float,
    confirm: Confirm | None, budget: _Budget,
) -> tuple[int, float] | None:
    """Index and score of the past text `text` repeats, or None. Candidates
    are the closest few at or above `threshold`; with `confirm`, each must be
    confirmed (closest first) while the budget lasts."""
    v = np.asarray(vec, dtype=np.float32)
    sims = matrix @ (v / (np.linalg.norm(v) or 1.0))
    for k in np.argsort(-sims)[:CANDIDATES]:
        k = int(k)
        if sims[k] < threshold:
            break
        if confirm is None:
            return k, float(sims[k])
        if budget.left <= 0:
            return None
        budget.left -= 1
        if confirm(text, texts[k]):
            return k, float(sims[k])
    return None


def drop_repeat_findings(
    db: DB, findings: list[dict], recent: RecentDigests, threshold: float,
    confirm: Confirm | None = None, max_checks: int = 60,
) -> tuple[list[dict], list[tuple[dict, str, float]]]:
    """Split tonight's findings into (kept, dropped). A finding is dropped when
    it repeats a finding a recent digest cited: similarity >= threshold and,
    with `confirm`, confirmed as the same story. Findings without an
    embedding are kept. `dropped` carries the matched statement and score,
    for the run log."""
    if recent.cited_vectors is None or not findings:
        return findings, []
    vecs = _finding_vectors(db, [f["id"] for f in findings])
    budget = _Budget(max_checks)
    kept: list[dict] = []
    dropped: list[tuple[dict, str, float]] = []
    for f in findings:
        entry = vecs.get(f["id"])
        hit = None
        if entry is not None:
            hit = _match(entry[1], recent.cited_vectors, recent.cited_statements,
                         f.get("statement") or entry[0], threshold, confirm, budget)
        if hit is None:
            kept.append(f)
        else:
            dropped.append((f, recent.cited_statements[hit[0]], hit[1]))
    return kept, dropped


def item_text(item: dict) -> str:
    """The text an item is embedded by, for storing and for comparing."""
    return f"{item.get('headline', '')}. {item.get('body', '')}".strip()


def embed_items(llm, sections: dict[str, list[dict]]) -> dict[tuple[str, int], list[float]]:
    """(section, index) -> embedding for every item in the briefing."""
    keys = [(s, i) for s, items in sections.items() for i in range(len(items))]
    if not keys:
        return {}
    vecs = llm.embed([item_text(sections[s][i]) for s, i in keys])
    return dict(zip(keys, vecs))


def drop_repeat_items(
    sections: dict[str, list[dict]],
    vectors: dict[tuple[str, int], list[float]],
    recent: RecentDigests,
    threshold: float,
    confirm: Confirm | None = None,
    max_checks: int = 30,
) -> tuple[dict[str, list[dict]], dict[tuple[str, int], list[float]], list[tuple[dict, str, float]]]:
    """Drop items that repeat a recent digest item (similarity >= threshold
    and, with `confirm`, confirmed as the same story). Returns the new
    sections, the vectors re-keyed to the new positions, and what was dropped
    (item, matched headline, score). Items without a vector stay."""
    if recent.item_vectors is None:
        return sections, vectors, []
    budget = _Budget(max_checks)
    new_sections: dict[str, list[dict]] = {}
    new_vectors: dict[tuple[str, int], list[float]] = {}
    dropped: list[tuple[dict, str, float]] = []
    for section, items in sections.items():
        kept: list[dict] = []
        for i, item in enumerate(items):
            vec = vectors.get((section, i))
            if vec is not None:
                texts = recent.item_texts or recent.item_headlines
                hit = _match(vec, recent.item_vectors, texts, item_text(item),
                             threshold, confirm, budget)
                if hit is not None:
                    dropped.append((item, recent.item_headlines[hit[0]], hit[1]))
                    continue
                new_vectors[(section, len(kept))] = vec
            kept.append(item)
        new_sections[section] = kept
    return new_sections, new_vectors, dropped


def remember_digest(
    db: DB,
    sections: dict[str, list[dict]],
    vectors: dict[tuple[str, int], list[float]],
    day: date,
) -> int:
    """Record what went out on `day`, replacing any earlier rows for that day.
    Returns the number of rows written."""
    rows = [
        {
            "digest_date": day.isoformat(),
            "section": section,
            "headline": item.get("headline", ""),
            "body": item.get("body", ""),
            "finding_ids": [int(f) for f in item.get("finding_ids") or []],
            "embedding": (
                [float(x) for x in vectors[(section, i)]]
                if (section, i) in vectors else None
            ),
        }
        for section, items in sections.items()
        for i, item in enumerate(items)
    ]
    db.table("digest_items").delete().eq("digest_date", day.isoformat()).execute()
    if rows:
        db.table("digest_items").insert(rows).execute()
    return len(rows)
