"""Pure clustering decision (cluster.decide): merge / tiebreak / new (§8)."""

from painminer.pipeline.cluster import decide

MERGE = 0.90
TIEBREAK_LOW = 0.75


def test_none_is_new():
    assert decide(None, MERGE, TIEBREAK_LOW) == "new"


def test_below_tiebreak_low_is_new():
    assert decide(TIEBREAK_LOW - 0.01, MERGE, TIEBREAK_LOW) == "new"


def test_at_tiebreak_low_is_tiebreak():
    assert decide(TIEBREAK_LOW, MERGE, TIEBREAK_LOW) == "tiebreak"


def test_between_thresholds_is_tiebreak():
    assert decide(0.80, MERGE, TIEBREAK_LOW) == "tiebreak"


def test_at_merge_threshold_is_merge():
    assert decide(MERGE, MERGE, TIEBREAK_LOW) == "merge"


def test_above_merge_threshold_is_merge():
    assert decide(0.99, MERGE, TIEBREAK_LOW) == "merge"


# --- plan_clustering (in-memory pass) ----------------------------------------

from types import SimpleNamespace

import numpy as np

from painminer.pipeline.cluster import _Cluster, plan_clustering

_CFG = SimpleNamespace(cluster_merge_threshold=MERGE, cluster_tiebreak_low=TIEBREAK_LOW)


class _FakeLLM:
    def __init__(self, answer: bool = False) -> None:
        self.answer = answer
        self.calls: list[tuple[str, str]] = []

    def same_underlying_thing(self, a: str, b: str) -> bool:
        self.calls.append((a, b))
        return self.answer


def _finding(fid, vec, kind="pain", item_id=None, statement=None):
    return {
        "id": fid,
        "item_id": item_id if item_id is not None else fid * 10,
        "kind": kind,
        "statement": statement or f"finding {fid}",
        "embedding": vec,
    }


def _existing(cid, vec, statement="existing"):
    v = np.array(vec, dtype=float)
    return _Cluster(cid, v / np.linalg.norm(v), statement)


def _plan(findings, existing=None, llm=None, sources=None):
    existing = existing or {}
    llm = llm or _FakeLLM()
    sources = sources if sources is not None else {f["item_id"]: "hn" for f in findings}
    loads: list[str] = []

    def load_kind(kind):
        loads.append(kind)
        return list(existing.get(kind, []))

    rows, summary = plan_clustering(findings, sources, load_kind, llm, _CFG)
    return rows, summary, llm, loads


def test_plan_close_to_existing_auto_merges():
    f = _finding(1, "[1,0,0]")
    rows, s, llm, _ = _plan([f], {"pain": [_existing(7, [1, 0.1, 0])]})
    assert rows == [{"finding_id": 1, "source": "hn", "cluster_id": 7}]
    assert s.auto_merges == 1
    assert s.new_clusters == 0
    assert llm.calls == []


def test_plan_far_from_everything_founds_cluster():
    f = _finding(1, "[1,0,0]")
    rows, s, llm, _ = _plan([f], {"pain": [_existing(7, [0, 1, 0])]})
    assert len(rows) == 1
    assert rows[0]["anchor"] == 1
    assert "cluster_id" not in rows[0]
    assert s.new_clusters == 1
    assert llm.calls == []


def test_plan_second_finding_joins_first_founded_cluster():
    fs = [_finding(5, "[1,0,0]"), _finding(9, "[1,0.01,0]")]
    rows, s, _, _ = _plan(fs)
    assert [r["finding_id"] for r in rows] == [5, 9]
    assert rows[0]["anchor"] == 5 and "cluster_id" not in rows[0]
    assert rows[1]["anchor"] == 5 and "cluster_id" not in rows[1]
    assert s.new_clusters == 1
    assert s.auto_merges == 1


def test_plan_tiebreak_true_joins():
    f = _finding(1, "[0.8,0.6,0]")
    llm = _FakeLLM(True)
    rows, s, llm, _ = _plan([f], {"pain": [_existing(7, [1, 0, 0], "old")]}, llm)
    assert rows[0]["cluster_id"] == 7
    assert s.tiebreaks == 1 and s.tiebreak_merges == 1
    assert s.new_clusters == 0
    assert llm.calls == [("finding 1", "old")]


def test_plan_tiebreak_false_founds_new_cluster():
    f = _finding(1, "[0.8,0.6,0]")
    rows, s, llm, _ = _plan([f], {"pain": [_existing(7, [1, 0, 0])]}, _FakeLLM(False))
    assert rows[0]["anchor"] == 1 and "cluster_id" not in rows[0]
    assert s.tiebreaks == 1 and s.tiebreak_merges == 0
    assert s.new_clusters == 1
    assert len(llm.calls) == 1


def test_plan_kinds_never_match_and_load_once_per_kind():
    fs = [
        _finding(1, "[1,0,0]", kind="pain"),
        _finding(2, "[1,0,0]", kind="want"),
        _finding(3, "[1,0,0]", kind="pain"),
    ]
    rows, s, llm, loads = _plan(fs)
    assert rows[0]["anchor"] == 1
    assert rows[1]["anchor"] == 2
    assert rows[2]["anchor"] == 1          # joins the pain cluster, not want's
    assert s.new_clusters == 2
    assert sorted(loads) == ["pain", "want"]
    assert llm.calls == []


def test_plan_unknown_item_source():
    f = _finding(1, "[1,0,0]", item_id=999)
    rows, _, _, _ = _plan([f], sources={})
    assert rows[0]["source"] == "unknown"


def test_plan_summary_counts():
    fs = [_finding(i, "[1,0,0]") for i in range(1, 5)]
    rows, s, _, _ = _plan(fs)
    assert s.clustered == len(fs) == len(rows)
    assert s.new_mentions == 0
