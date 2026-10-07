"""Cross-night repeat filter (pipeline/repeats.py) and its wiring into
synthesize_night, scan.remember_digest, config and db.TABLES. Fully offline:
recording fake DBs and LLMs. Plain functions, no pytest.
"""

from __future__ import annotations

import dataclasses
import json
import os
from datetime import date

import numpy as np

from painminer import config as config_mod
from painminer import db as db_mod
from painminer.config import Config
from painminer.pipeline import repeats, scan, synthesize
from painminer.pipeline.repeats import RecentDigests


class _Resp:
    def __init__(self, data):
        self.data = data


class _Q:
    def __init__(self, db, table):
        self.db, self.table, self.ops = db, table, []

    def _rec(self, op, *args):
        self.ops.append((op, *args))
        return self

    def select(self, *a):
        return self._rec("select", *a)

    def gte(self, *a):
        return self._rec("gte", *a)

    def lt(self, *a):
        return self._rec("lt", *a)

    def in_(self, *a):
        return self._rec("in_", *a)

    def eq(self, *a):
        return self._rec("eq", *a)

    def delete(self):
        return self._rec("delete")

    def insert(self, rows):
        return self._rec("insert", rows)

    def execute(self):
        self.db.executed.append((self.table, list(self.ops)))
        return _Resp(self.db.rows.get(self.table, []))


class FakeDB:
    def __init__(self, **rows):
        self.rows = rows
        self.executed: list[tuple[str, list]] = []

    def table(self, name):
        return _Q(self, name)


def _pg(vec):
    """Embedding as it comes back from pgvector: text '[a,b,...]'."""
    return "[" + ",".join(str(x) for x in vec) + "]"


def _recent(item_vecs=None, headlines=None, cited_vecs=None, statements=None):
    return RecentDigests(
        item_headlines=headlines or [],
        item_vectors=repeats._unit(item_vecs) if item_vecs else None,
        cited_statements=statements or [],
        cited_vectors=repeats._unit(cited_vecs) if cited_vecs else None,
    )


# --- drop_repeat_findings -----------------------------------------------------

def test_drop_repeat_findings_drops_at_or_above_threshold_keeps_below():
    db = FakeDB(findings=[
        {"id": 1, "statement": "same", "embedding": _pg([1.0, 0.0])},
        {"id": 2, "statement": "close", "embedding": _pg([0.8, 0.6])},     # cos 0.8
        {"id": 3, "statement": "scaled dup", "embedding": _pg([5.0, 0.0])},  # unnormalised
    ])
    recent = _recent(cited_vecs=[[1.0, 0.0]], statements=["old story"])
    findings = [{"id": 1}, {"id": 2}, {"id": 3}]
    kept, dropped = repeats.drop_repeat_findings(db, findings, recent, 0.9)
    assert [f["id"] for f in kept] == [2]
    assert [d[0]["id"] for d in dropped] == [1, 3]
    assert dropped[0][1] == "old story"
    assert abs(dropped[0][2] - 1.0) < 1e-6
    # exactly at threshold counts as a repeat
    kept, dropped = repeats.drop_repeat_findings(db, [{"id": 2}], recent, 0.8 - 1e-6)
    assert kept == [] and len(dropped) == 1


def test_drop_repeat_findings_keeps_findings_without_embedding():
    db = FakeDB(findings=[
        {"id": 1, "statement": "x", "embedding": None},
        {"id": 2, "statement": "y", "embedding": _pg([1.0, 0.0])},
    ])
    recent = _recent(cited_vecs=[[1.0, 0.0]], statements=["s"])
    kept, dropped = repeats.drop_repeat_findings(
        db, [{"id": 1}, {"id": 2}, {"id": 99}], recent, 0.9)
    assert [f["id"] for f in kept] == [1, 99]
    assert [d[0]["id"] for d in dropped] == [2]


def test_drop_repeat_findings_noop_without_cited_vectors():
    db = FakeDB(findings=[])
    findings = [{"id": 1}]
    kept, dropped = repeats.drop_repeat_findings(db, findings, RecentDigests(), 0.9)
    assert kept is findings and dropped == []
    assert db.executed == []   # didn't even query


def test_drop_repeat_findings_picks_best_match_statement():
    db = FakeDB(findings=[{"id": 1, "statement": "q", "embedding": _pg([0.0, 1.0])}])
    recent = _recent(cited_vecs=[[1.0, 0.0], [0.0, 1.0]], statements=["a", "b"])
    kept, dropped = repeats.drop_repeat_findings(db, [{"id": 1}], recent, 0.9)
    assert dropped[0][1] == "b"


# --- drop_repeat_items --------------------------------------------------------

def test_drop_repeat_items_drops_rekeys_and_keeps_vectorless():
    sections = {
        "papers": [{"headline": "A"}, {"headline": "B"}, {"headline": "C"}],
        "shipped": [{"headline": "D"}, {"headline": "E"}],
    }
    vectors = {
        ("papers", 0): [1.0, 0.0],      # repeat -> dropped
        ("papers", 1): [0.0, 1.0],      # kept, becomes index 0
        # ("papers", 2) has no vector -> kept, becomes index 1, no vector
        ("shipped", 0): [0.0, 1.0],     # kept, stays 0
        ("shipped", 1): [2.0, 0.0],     # repeat (unnormalised) -> dropped
    }
    recent = _recent(item_vecs=[[1.0, 0.0]], headlines=["old"])
    new_s, new_v, dropped = repeats.drop_repeat_items(sections, vectors, recent, 0.88)
    assert [i["headline"] for i in new_s["papers"]] == ["B", "C"]
    assert [i["headline"] for i in new_s["shipped"]] == ["D"]
    assert new_v == {("papers", 0): [0.0, 1.0], ("shipped", 0): [0.0, 1.0]}
    assert [d[0]["headline"] for d in dropped] == ["A", "E"]
    assert dropped[0][1] == "old"
    # input not mutated
    assert len(sections["papers"]) == 3


def test_drop_repeat_items_noop_without_item_vectors():
    sections = {"papers": [{"headline": "A"}]}
    vectors = {("papers", 0): [1.0, 0.0]}
    s, v, d = repeats.drop_repeat_items(sections, vectors, RecentDigests(), 0.88)
    assert s is sections and v is vectors and d == []


# --- load_recent ---------------------------------------------------------------

def test_load_recent_queries_window_and_excludes_vectorless_rows():
    db = FakeDB(
        digest_items=[
            {"headline": "H1", "finding_ids": [10, 11], "embedding": [1.0, 0.0]},
            {"headline": "H2", "finding_ids": [12], "embedding": None},
            {"headline": "H3", "finding_ids": None, "embedding": [0.0, 2.0]},
        ],
        findings=[
            {"id": 10, "statement": "s10", "embedding": _pg([1.0, 0.0])},
            {"id": 12, "statement": "s12", "embedding": _pg([0.0, 1.0])},
            {"id": 11, "statement": "s11", "embedding": None},
        ],
    )
    r = repeats.load_recent(db, date(2026, 10, 7), 7)
    table, ops = db.executed[0]
    assert table == "digest_items"
    assert ("gte", "digest_date", "2026-09-30") in ops
    assert ("lt", "digest_date", "2026-10-07") in ops
    # vectorless row excluded from items, but its finding id was still looked up
    assert r.item_headlines == ["H1", "H3"]
    assert r.item_vectors.shape == (2, 2)
    assert np.allclose(np.linalg.norm(r.item_vectors, axis=1), 1.0)
    in_ops = [o for t, ops_ in db.executed if t == "findings" for o in ops_ if o[0] == "in_"]
    assert in_ops == [("in_", "id", [10, 11, 12])]
    assert sorted(r.cited_statements) == ["s10", "s12"]
    assert r.cited_vectors.shape == (2, 2)


def test_load_recent_empty_history():
    r = repeats.load_recent(FakeDB(digest_items=[]), date(2026, 10, 7), 7)
    assert r.item_vectors is None and r.cited_vectors is None
    assert r.item_headlines == [] and r.cited_statements == []


# --- remember_digest -----------------------------------------------------------

def test_remember_digest_deletes_day_then_inserts_rows():
    db = FakeDB()
    sections = {
        "papers": [{"headline": "A", "body": "ba", "finding_ids": [1.0, 2]},
                   {"headline": "B", "body": "bb"}],
        "shipped": [{"headline": "C", "body": "bc", "finding_ids": []}],
    }
    vectors = {("papers", 0): [0.5, 0.25], ("shipped", 0): [1, 0]}
    n = repeats.remember_digest(db, sections, vectors, date(2026, 10, 7))
    assert n == 3
    kinds = [(t, [o[0] for o in ops]) for t, ops in db.executed]
    assert kinds == [("digest_items", ["delete", "eq"]),
                     ("digest_items", ["insert"])]
    assert ("eq", "digest_date", "2026-10-07") in db.executed[0][1]
    rows = db.executed[1][1][0][1]
    assert [r["headline"] for r in rows] == ["A", "B", "C"]
    assert all(r["digest_date"] == "2026-10-07" for r in rows)
    assert rows[0]["finding_ids"] == [1, 2]
    assert all(isinstance(x, int) for x in rows[0]["finding_ids"])
    assert rows[0]["embedding"] == [0.5, 0.25]
    assert rows[1]["embedding"] is None and rows[1]["finding_ids"] == []
    assert rows[2]["embedding"] == [1.0, 0.0]
    assert all(isinstance(x, float) for x in rows[2]["embedding"])


def test_remember_digest_empty_only_deletes():
    db = FakeDB()
    assert repeats.remember_digest(db, {"papers": []}, {}, date(2026, 10, 7)) == 0
    assert [[o[0] for o in ops] for _, ops in db.executed] == [["delete", "eq"]]


def test_embed_items_keys_and_text():
    seen = {}

    class L:
        def embed(self, texts):
            seen["texts"] = texts
            return [[float(i)] for i in range(len(texts))]

    out = repeats.embed_items(L(), {"a": [{"headline": "H", "body": "B"}],
                                    "b": [{"headline": "X", "body": ""}, {"headline": "Y"}]})
    assert seen["texts"] == ["H. B", "X.", "Y."]
    assert out == {("a", 0): [0.0], ("b", 0): [1.0], ("b", 1): [2.0]}
    assert repeats.embed_items(L(), {"a": []}) == {}


# --- synthesize_night wiring ---------------------------------------------------

def _cfg(**over):
    base = Config(
        supabase_url="u", supabase_service_key="k", telegram_token="t",
        telegram_chat_id="c", llm_base_url="http://x/v1", llm_model="m",
        embed_model="e",
    )
    return dataclasses.replace(base, **over)


def _briefing():
    item = lambda h, ids: {"headline": h, "body": f"body of {h}", "topic": "t",
                           "finding_ids": ids}
    return json.dumps({
        "night_summary": "A night.",
        "patterns": [], "papers": [], "shipped": [], "market": [], "gaps": [],
        "someone_built": [],
        "worth_reading": [item("Dots launch", [1]), item("Other thing", [2])],
    })


class SynthLLM:
    def __init__(self):
        self.embed_calls = 0

    def synthesize(self, messages, schema):
        return _briefing()

    def embed(self, texts):
        self.embed_calls += 1
        return [[1.0, 0.0] if "Dots" in t else [0.0, 1.0] for t in texts]


class _Patch:
    """Context manager that swaps module attributes and restores them."""

    def __init__(self, *triples):
        self.triples = triples

    def __enter__(self):
        self.saved = [(m, n, getattr(m, n)) for m, n, _ in self.triples]
        for m, n, v in self.triples:
            setattr(m, n, v)

    def __exit__(self, *exc):
        for m, n, v in self.saved:
            setattr(m, n, v)


def _tonight():
    findings = [{"id": 1, "kind": "x", "statement": "s1", "confidence": 0.9},
                {"id": 2, "kind": "x", "statement": "s2", "confidence": 0.9}]
    return lambda db, since: (findings, {f["id"]: f for f in findings})


def _boom(*_a, **_k):
    raise RuntimeError("repeat infra down")


def test_synthesize_night_is_fail_soft_when_repeat_calls_raise():
    with _Patch((synthesize, "gather_tonight", _tonight()),
                (synthesize, "shortlist_block", lambda db, c: ""),
                (repeats, "load_recent", _boom),
                (repeats, "embed_items", _boom)):
        r = synthesize.synthesize_night(object(), SynthLLM(), _cfg(), day=date(2026, 10, 7))
    assert r.night_summary == "A night."
    assert [i["headline"] for i in r.sections["worth_reading"]] == ["Dots launch", "Other thing"]
    assert r.item_vectors == {}


def test_synthesize_night_drops_repeated_item_and_keeps_vectors_aligned():
    recent = _recent(item_vecs=[[1.0, 0.0]], headlines=["Dots, last Tuesday"])
    seen = {}

    def load(db, day, window):
        seen["args"] = (day, window)
        return recent

    with _Patch((synthesize, "gather_tonight", _tonight()),
                (synthesize, "shortlist_block", lambda db, c: ""),
                (repeats, "load_recent", load)):
        r = synthesize.synthesize_night(object(), SynthLLM(), _cfg(), day=date(2026, 10, 7))
    assert seen["args"] == (date(2026, 10, 7), 7)
    assert [i["headline"] for i in r.sections["worth_reading"]] == ["Other thing"]
    assert r.item_vectors == {("worth_reading", 0): [0.0, 1.0]}


def test_synthesize_night_finding_prefilter_leaves_repeats_out_of_prompt():
    recent = _recent(cited_vecs=[[1.0, 0.0]], statements=["old"])
    db = FakeDB(findings=[
        {"id": 1, "statement": "s1", "embedding": _pg([1.0, 0.0])},
        {"id": 2, "statement": "s2", "embedding": _pg([0.0, 1.0])},
    ])
    prompts = []

    class L(SynthLLM):
        def synthesize(self, messages, schema):
            prompts.append(messages[-1]["content"])
            return super().synthesize(messages, schema)

    with _Patch((synthesize, "gather_tonight", _tonight()),
                (synthesize, "shortlist_block", lambda d, c: ""),
                (repeats, "load_recent", lambda *a: recent)):
        synthesize.synthesize_night(db, L(), _cfg(), day=date(2026, 10, 7))
    assert "[1] " not in prompts[0] and "[2] " in prompts[0]


def test_window_zero_disables_all_repeat_calls():
    called = []
    rec = lambda name: (lambda *a, **k: called.append(name))
    with _Patch((synthesize, "gather_tonight", _tonight()),
                (synthesize, "shortlist_block", lambda db, c: ""),
                (repeats, "load_recent", rec("load_recent")),
                (repeats, "drop_repeat_findings", rec("drop_repeat_findings")),
                (repeats, "embed_items", rec("embed_items")),
                (repeats, "drop_repeat_items", rec("drop_repeat_items"))):
        llm = SynthLLM()
        r = synthesize.synthesize_night(object(), llm, _cfg(repeat_window_days=0),
                                        day=date(2026, 10, 7))
    assert called == []
    assert llm.embed_calls == 0
    assert r.item_vectors == {}
    assert len(r.sections["worth_reading"]) == 2


# --- scan.remember_digest -----------------------------------------------------

def _result(empty=False):
    return synthesize.SynthesisResult(
        night_summary="x",
        sections={} if empty else {"worth_reading": [{"headline": "H", "body": "b",
                                                      "finding_ids": [1]}]},
        item_vectors={} if empty else {("worth_reading", 0): [1.0, 0.0]},
    )


def test_scan_remember_digest_writes_and_reports():
    msgs, calls = [], []
    with _Patch((repeats, "remember_digest",
                 lambda db, s, v, d: calls.append((s, v, d)) or 1)):
        scan.remember_digest(object(), _cfg(), _result(), date(2026, 10, 7), msgs.append)
    assert len(calls) == 1 and calls[0][2] == date(2026, 10, 7)
    assert any("Remembered 1" in m for m in msgs)


def test_scan_remember_digest_swallows_exceptions():
    msgs = []
    with _Patch((repeats, "remember_digest", _boom)):
        scan.remember_digest(object(), _cfg(), _result(), date(2026, 10, 7), msgs.append)
    assert any("FAILED (non-fatal)" in m for m in msgs)


def test_scan_remember_digest_skips_when_empty_or_disabled():
    calls = []
    with _Patch((repeats, "remember_digest", lambda *a: calls.append(a))):
        scan.remember_digest(object(), _cfg(), _result(empty=True), date(2026, 10, 7), print)
        scan.remember_digest(object(), _cfg(repeat_window_days=0), _result(),
                             date(2026, 10, 7), print)
        scan.remember_digest(object(), _cfg(repeat_window_days=-1), _result(),
                             date(2026, 10, 7), print)
    assert calls == []


# --- db + config ---------------------------------------------------------------

def test_digest_items_is_a_known_table():
    assert "digest_items" in db_mod.TABLES


def test_repeat_config_defaults_and_env_parsing():
    base = _cfg()
    assert base.repeat_window_days == 7
    assert base.repeat_finding_threshold == 0.90
    assert base.repeat_item_threshold == 0.88
    env = dict(SUPABASE_URL="u", SUPABASE_SERVICE_KEY="k", TELEGRAM_TOKEN="t",
               TELEGRAM_CHAT_ID="c", LLM_BASE_URL="http://x/v1", LLM_MODEL="m",
               REPEAT_WINDOW_DAYS="3", REPEAT_FINDING_THRESHOLD="0.95",
               REPEAT_ITEM_THRESHOLD="0.91")
    old = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        cfg = config_mod.load_config()
    finally:
        os.environ.clear()
        os.environ.update(old)
    assert cfg.repeat_window_days == 3
    assert cfg.repeat_finding_threshold == 0.95
    assert cfg.repeat_item_threshold == 0.91
