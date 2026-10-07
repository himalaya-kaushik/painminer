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
        self.same_calls = []

    def same_story(self, a, b):
        self.same_calls.append((a, b))
        return True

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
    assert base.repeat_finding_threshold == 0.86
    assert base.repeat_item_threshold == 0.85
    assert base.repeat_max_checks == 60
    env = dict(SUPABASE_URL="u", SUPABASE_SERVICE_KEY="k", TELEGRAM_TOKEN="t",
               TELEGRAM_CHAT_ID="c", LLM_BASE_URL="http://x/v1", LLM_MODEL="m",
               REPEAT_WINDOW_DAYS="3", REPEAT_FINDING_THRESHOLD="0.95",
               REPEAT_ITEM_THRESHOLD="0.91", REPEAT_MAX_CHECKS="5")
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
    assert cfg.repeat_max_checks == 5


# --- LLM confirmation ----------------------------------------------------------

class _Confirm:
    """Records calls; answers from a list (cycled to False when exhausted)."""

    def __init__(self, answers=()):
        self.answers = list(answers)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, a, b):
        self.calls.append((a, b))
        return self.answers.pop(0) if self.answers else False


def _cos_vec(c):
    """Unit vector at cosine c from [1, 0]."""
    return [c, (1 - c * c) ** 0.5]


def _item_recent(cosines, texts=None, headlines=None):
    n = len(cosines)
    r = _recent(item_vecs=[_cos_vec(c) for c in cosines],
                headlines=headlines or [f"H{i}" for i in range(n)])
    r.item_texts = texts or [f"T{i}" for i in range(n)]
    return r


def _one_item():
    return {"s": [{"headline": "New", "body": "body"}]}, {("s", 0): [1.0, 0.0]}


def test_items_confirm_false_keeps_and_true_drops():
    recent = _item_recent([0.95])
    for answer, expect_kept in ((False, 1), (True, 0)):
        sections, vectors = _one_item()
        c = _Confirm([answer])
        s, v, d = repeats.drop_repeat_items(sections, vectors, recent, 0.85, confirm=c)
        assert len(s["s"]) == expect_kept and len(d) == 1 - expect_kept
        assert len(c.calls) == 1
        assert (v == {}) == (expect_kept == 0)


def test_items_confirm_receives_item_text_and_matched_past_text():
    recent = _item_recent([0.95], texts=["past headline. past body"])
    sections, vectors = _one_item()
    c = _Confirm([True])
    repeats.drop_repeat_items(sections, vectors, recent, 0.85, confirm=c)
    assert c.calls == [(repeats.item_text(sections["s"][0]), "past headline. past body")]
    assert c.calls[0][0] == "New. body"


def test_items_candidates_closest_first_second_confirmed_after_first_rejected():
    recent = _item_recent([0.90, 0.97, 0.93],
                          texts=["far", "closest", "middle"],
                          headlines=["Hfar", "Hclosest", "Hmid"])
    sections, vectors = _one_item()
    c = _Confirm([False, True])
    s, v, d = repeats.drop_repeat_items(sections, vectors, recent, 0.85, confirm=c)
    assert [x[1] for x in c.calls] == ["closest", "middle"]
    assert s["s"] == [] and len(d) == 1
    assert d[0][1] == "Hmid" and abs(d[0][2] - 0.93) < 1e-4


def test_items_candidates_limited_and_stop_below_threshold():
    n = repeats.CANDIDATES
    recent = _item_recent([0.99 - 0.01 * i for i in range(n + 2)])
    sections, vectors = _one_item()
    c = _Confirm()   # always False
    s, _, d = repeats.drop_repeat_items(sections, vectors, recent, 0.5, confirm=c)
    assert len(c.calls) == n and d == [] and len(s["s"]) == 1

    # only one candidate clears the threshold -> only one confirm call
    recent = _item_recent([0.95, 0.80, 0.70])
    sections, vectors = _one_item()
    c = _Confirm()
    repeats.drop_repeat_items(sections, vectors, recent, 0.85, confirm=c)
    assert len(c.calls) == 1

    # none clears -> confirm never called
    recent = _item_recent([0.5])
    sections, vectors = _one_item()
    c = _Confirm([True])
    s, _, d = repeats.drop_repeat_items(sections, vectors, recent, 0.85, confirm=c)
    assert c.calls == [] and d == [] and len(s["s"]) == 1


def test_items_budget_exhausted_keeps_remaining_and_stops_calling_confirm():
    recent = _item_recent([0.95])
    sections = {"s": [{"headline": f"N{i}", "body": ""} for i in range(4)]}
    vectors = {("s", i): [1.0, 0.0] for i in range(4)}
    c = _Confirm([True, True, True, True])
    s, v, d = repeats.drop_repeat_items(sections, vectors, recent, 0.85,
                                        confirm=c, max_checks=2)
    assert len(c.calls) == 2
    assert [i["headline"] for i in d_items(d)] == ["N0", "N1"]
    assert [i["headline"] for i in s["s"]] == ["N2", "N3"]
    assert set(v) == {("s", 0), ("s", 1)}


def d_items(dropped):
    return [x[0] for x in dropped]


def test_items_budget_is_shared_across_candidates_of_one_item():
    recent = _item_recent([0.95, 0.94, 0.93])
    sections, vectors = _one_item()
    c = _Confirm([False, False, True])
    s, _, d = repeats.drop_repeat_items(sections, vectors, recent, 0.85,
                                        confirm=c, max_checks=2)
    assert len(c.calls) == 2 and d == [] and len(s["s"]) == 1


def test_items_confirm_none_is_pure_threshold():
    recent = _item_recent([0.95])
    sections, vectors = _one_item()
    s, _, d = repeats.drop_repeat_items(sections, vectors, recent, 0.85, confirm=None)
    assert s["s"] == [] and len(d) == 1
    sections, vectors = _one_item()
    s, _, d = repeats.drop_repeat_items(sections, vectors, recent, 0.99, confirm=None)
    assert len(s["s"]) == 1 and d == []


def _finding_db(n=1):
    return FakeDB(findings=[
        {"id": i, "statement": f"tonight {i}", "embedding": _pg([1.0, 0.0])}
        for i in range(1, n + 1)
    ])


def _finding_recent(cosines, statements=None):
    return _recent(cited_vecs=[_cos_vec(c) for c in cosines],
                   statements=statements or [f"P{i}" for i in range(len(cosines))])


def test_findings_confirm_false_keeps_true_drops_and_gets_texts():
    recent = _finding_recent([0.95], ["past statement"])
    c = _Confirm([False])
    kept, dropped = repeats.drop_repeat_findings(
        _finding_db(), [{"id": 1, "statement": "tonight 1"}], recent, 0.86, confirm=c)
    assert [f["id"] for f in kept] == [1] and dropped == []
    assert c.calls == [("tonight 1", "past statement")]
    c = _Confirm([True])
    kept, dropped = repeats.drop_repeat_findings(
        _finding_db(), [{"id": 1, "statement": "tonight 1"}], recent, 0.86, confirm=c)
    assert kept == [] and dropped[0][1] == "past statement"


def test_findings_candidates_second_confirmed_and_budget():
    recent = _finding_recent([0.90, 0.97, 0.93], ["far", "closest", "mid"])
    c = _Confirm([False, True])
    kept, dropped = repeats.drop_repeat_findings(
        _finding_db(), [{"id": 1, "statement": "t"}], recent, 0.86, confirm=c)
    assert [x[1] for x in c.calls] == ["closest", "mid"]
    assert kept == [] and dropped[0][1] == "mid" and abs(dropped[0][2] - 0.93) < 1e-4

    recent = _finding_recent([0.95])
    c = _Confirm([True, True, True])
    findings = [{"id": i, "statement": f"t{i}"} for i in (1, 2, 3)]
    kept, dropped = repeats.drop_repeat_findings(
        _finding_db(3), findings, recent, 0.86, confirm=c, max_checks=1)
    assert len(c.calls) == 1
    assert [d[0]["id"] for d in dropped] == [1] and [f["id"] for f in kept] == [2, 3]


def test_findings_confirm_none_is_pure_threshold():
    recent = _finding_recent([0.95])
    kept, dropped = repeats.drop_repeat_findings(
        _finding_db(), [{"id": 1, "statement": "t"}], recent, 0.86)
    assert kept == [] and len(dropped) == 1


def test_load_recent_fills_item_texts():
    db = FakeDB(
        digest_items=[
            {"headline": "H1", "body": "B1", "finding_ids": [], "embedding": [1.0, 0.0]},
            {"headline": "H2", "body": "B2", "finding_ids": [], "embedding": None},
            {"headline": "H3", "body": None, "finding_ids": [], "embedding": [0.0, 1.0]},
        ],
    )
    r = repeats.load_recent(db, date(2026, 10, 7), 7)
    assert r.item_texts[0] == "H1. B1"
    assert len(r.item_texts) == len(r.item_headlines) == 2
    sel = [o for o in db.executed[0][1] if o[0] == "select"][0]
    assert "body" in sel[1]


def test_synthesize_night_passes_same_story_and_max_checks():
    recent = _item_recent([0.95], headlines=["old"])
    llm = SynthLLM()
    with _Patch((synthesize, "gather_tonight", _tonight()),
                (synthesize, "shortlist_block", lambda db, c: ""),
                (repeats, "load_recent", lambda *a: recent)):
        r = synthesize.synthesize_night(object(), llm, _cfg(repeat_max_checks=1),
                                        day=date(2026, 10, 7))
    assert len(llm.same_calls) == 1          # budget of 1 respected
    assert len(r.sections["worth_reading"]) == 1


# --- LLM.same_story --------------------------------------------------------------

import httpx
import openai

from painminer import llm as llm_mod


class _FakeClient:
    def __init__(self, behaviours):
        self.behaviours = list(behaviours)
        self.calls = 0
        self.kwargs = None
        outer = self

        class _Comp:
            def create(self, **kw):
                outer.calls += 1
                outer.kwargs = kw
                b = outer.behaviours.pop(0)
                if isinstance(b, BaseException):
                    raise b
                msg = type("M", (), {"content": b})()
                return type("R", (), {"choices": [type("C", (), {"message": msg})()]})()

        self.chat = type("Chat", (), {"completions": _Comp()})()


def _llm(behaviours):
    llm = llm_mod.LLM(_cfg())
    llm.client = _FakeClient(behaviours)
    return llm


def _timeout():
    return openai.APITimeoutError(request=httpx.Request("POST", "http://x"))


def _bad_request():
    req = httpx.Request("POST", "http://x")
    return openai.BadRequestError("bad", response=httpx.Response(400, request=req), body=None)


def test_same_story_true_false_from_json():
    assert _llm(['{"same": true}']).same_story("a", "b") is True
    assert _llm(['{"same": false}']).same_story("a", "b") is False
    llm = _llm(['{"same": true}'])
    llm.same_story("text a", "text b")
    kw = llm.client.kwargs
    assert kw["temperature"] == 0
    assert "text a" in kw["messages"][1]["content"] and "text b" in kw["messages"][1]["content"]
    assert kw["messages"][0]["content"] == llm_mod.SAME_STORY_PROMPT


def test_same_story_non_retryable_errors_return_false_without_retry():
    for exc in (_bad_request(), ValueError("x")):
        llm = _llm([exc, '{"same": true}'])
        assert llm.same_story("a", "b") is False
        assert llm.client.calls == 1


def test_same_story_retries_timeouts_then_gives_up():
    saved = llm_mod.time.sleep
    llm_mod.time.sleep = lambda s: None
    try:
        llm = _llm([_timeout()] * llm_mod.MAX_NETWORK_ATTEMPTS)
        assert llm.same_story("a", "b") is False
        assert llm.client.calls == llm_mod.MAX_NETWORK_ATTEMPTS
        # recovers if a retry succeeds
        llm = _llm([_timeout(), '{"same": true}'])
        assert llm.same_story("a", "b") is True
        assert llm.client.calls == 2
    finally:
        llm_mod.time.sleep = saved


def test_same_story_garbled_json_returns_false():
    for raw in ("not json", "", None, "[1]"):
        llm = _llm([raw])
        assert llm.same_story("a", "b") is False, raw
        assert llm.client.calls == 1
