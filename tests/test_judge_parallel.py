"""Parallel judge (llm_concurrency > 1): same results as the serial loop,
triage-before-deep-read ordering per cycle, real overlap, error handling, and
the per-thread cap across a concurrently judged batch. Fully offline, with a
thread-safe fake LLM and a multi-source fake DB. Plain functions, no pytest.
"""

from __future__ import annotations

import dataclasses
import json
import os
import threading
import time

import openai

from painminer import config as config_mod
from painminer.config import Config
from painminer.pipeline.judge import (
    MAX_CONSECUTIVE_LLM_ERRORS,
    MAX_FINDINGS_PER_THREAD,
    PreflightError,
    _run_parallel,
    run_judge,
)


class _Resp:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, db, table):
        self.db = db
        self.table_name = table
        self._update = None

    def select(self, *_a, **_k):
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def update(self, values):
        self._update = values
        return self

    def eq(self, field, value):
        if self._update is not None and field == "id":
            self.db.items[value]["state"] = self._update["state"]
        return self

    def execute(self):
        if self.table_name == "sources":
            return _Resp([{"name": n} for n in self.db.sources])
        return _Resp([])


class _Rpc:
    def __init__(self, db, name, params):
        self.db, self.name, self.params = db, name, params

    def execute(self):
        db = self.db
        if self.name == "claim_items":
            batch = [
                it for it in db.items.values()
                if it["state"] == "ready"
                and self.params.get("p_source") in (None, it["source"])
            ][: self.params["batch_size"]]
            for it in batch:
                it["state"] = "processing"
                it["attempts"] += 1
            return _Resp([dict(it) for it in batch])
        if self.name == "record_judgement":
            iid = self.params["p_item_id"]
            db.items[iid]["state"] = "done"
            n = len(self.params["p_findings"])
            db.committed.append((iid, n))
            return _Resp(n)
        raise AssertionError(self.name)


class _Client:
    def __init__(self, db):
        self.db = db

    def rpc(self, name, params):
        return _Rpc(self.db, name, params)


class FakeDB:
    def __init__(self, n_items, sources=("s1", "s2"), thread_id=None):
        self.sources = list(sources)
        self.items = {
            i: {"id": i, "source": self.sources[i % len(self.sources)],
                "raw_text": f"item {i} text", "state": "ready",
                "thread_id": thread_id, "metadata": None, "attempts": 0}
            for i in range(1, n_items + 1)
        }
        self.committed: list[tuple[int, int]] = []
        self.client = _Client(self)

    def table(self, name):
        return _Query(self, name)


def _finding(tag):
    return {"kind": "pain", "statement": f"stmt {tag}", "why_it_matters": "w",
            "domain": "d", "evidence_quote": "q", "confidence": 0.8}


class FakeLLM:
    """Thread-safe. Triages out items whose number % 3 == 0; deep read returns
    `n_findings` valid findings. Records an ordered call log and the max
    number of calls in flight at once."""

    def __init__(self, sleep=0.0, n_findings=1,
                 fail_on=frozenset(), always_fail=False, exc=None):
        self.lock = threading.Lock()
        self.log: list[str] = []
        self.sleep = sleep
        self.n_findings = n_findings
        self.fail_on = fail_on          # 1-indexed complete() call numbers
        self.always_fail = always_fail
        self.exc = exc
        self.deep_calls = 0
        self.inflight = 0
        self.max_inflight = 0

    def list_models(self):
        return ["m", "e"]

    def warmup(self):
        return 0.0

    def _enter(self):
        with self.lock:
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)

    def _exit(self):
        with self.lock:
            self.inflight -= 1

    def triage(self, text):
        self._enter()
        try:
            if self.sleep:
                time.sleep(self.sleep)
            with self.lock:
                self.log.append("triage")
            num = int(text.split()[1])
            return {"worth_reading": num % 3 != 0}
        finally:
            self._exit()

    def complete(self, messages):
        self._enter()
        try:
            if self.sleep:
                time.sleep(self.sleep)
            with self.lock:
                self.log.append("deep")
                self.deep_calls += 1
                n = self.deep_calls
            if self.exc is not None:
                raise self.exc
            if self.always_fail or n in self.fail_on:
                raise openai.APITimeoutError(request=None)
            return json.dumps([_finding(f"{n}-{k}") for k in range(self.n_findings)])
        finally:
            self._exit()


def _config(workers):
    base = Config(
        supabase_url="u", supabase_service_key="k", telegram_token="t",
        telegram_chat_id="c", llm_base_url="http://x/v1", llm_model="m",
        embed_model="e",
    )
    return dataclasses.replace(base, llm_concurrency=workers)


def _counts(s):
    return (s.items_judged, s.triaged_out, s.deep_reads, s.findings_created)


def test_parallel_drains_queue_and_matches_serial_summary():
    results = {}
    for workers in (1, 4):
        db = FakeDB(23)
        s = run_judge(db, FakeLLM(), _config(workers), context_fetcher=None)
        assert all(it["state"] == "done" for it in db.items.values()), workers
        assert s.items_judged == 23
        results[workers] = _counts(s)
    assert results[1] == results[4]
    judged, out, deep, created = results[4]
    assert out == 7            # 3,6,...,21
    assert deep == 16
    assert created == 16


def test_triage_calls_precede_deep_reads_within_each_cycle():
    for workers in (1, 4):
        db = FakeDB(10)   # 5 per source -> exactly one cycle of 10
        llm = FakeLLM()
        run_judge(db, llm, _config(workers), context_fetcher=None)
        first_deep = llm.log.index("deep")
        assert llm.log[:first_deep] == ["triage"] * 10, workers
        assert "triage" not in llm.log[first_deep:], workers

    # multi-cycle: every cycle's triage block comes before its deep block
    db = FakeDB(30)
    llm = FakeLLM()
    run_judge(db, llm, _config(4), context_fetcher=None)
    runs = []
    for tag in llm.log:
        if not runs or runs[-1][0] != tag:
            runs.append([tag, 0])
        runs[-1][1] += 1
    kinds = [r[0] for r in runs]
    assert kinds[0] == "triage"
    assert all(kinds[i] != kinds[i + 1] for i in range(len(kinds) - 1))
    # alternating strictly triage, deep, triage, deep...
    assert kinds == ["triage", "deep"] * (len(kinds) // 2) + (["triage"] if len(kinds) % 2 else [])


def test_calls_overlap_only_with_multiple_workers():
    llm4 = FakeLLM(sleep=0.03)
    run_judge(FakeDB(10), llm4, _config(4), context_fetcher=None)
    assert llm4.max_inflight > 1
    assert llm4.max_inflight <= 4

    llm1 = FakeLLM(sleep=0.005)
    run_judge(FakeDB(10), llm1, _config(1), context_fetcher=None)
    assert llm1.max_inflight == 1


def test_single_transient_error_with_workers_does_not_abort():
    db = FakeDB(10)
    llm = FakeLLM(fail_on={2})
    s = run_judge(db, llm, _config(4), context_fetcher=None)
    assert all(it["state"] == "done" for it in db.items.values())
    assert s.items_judged == 10
    assert s.items_failed == 0
    # items 3,6,9 are triaged out -> 7 survivors; the released one is claimed again and deep-read a second time
    assert llm.deep_calls == 8
    assert s.deep_reads == 8 and s.triaged_out == 3
    assert any(it["attempts"] == 2 for it in db.items.values())


def test_sustained_errors_abort_only_after_workers_times_threshold():
    db = FakeDB(30)
    llm = FakeLLM(always_fail=True)
    try:
        run_judge(db, llm, _config(4), context_fetcher=None)
        assert False, "expected PreflightError"
    except PreflightError as exc:
        n = MAX_CONSECUTIVE_LLM_ERRORS * 4
        assert f"{n} consecutive" in str(exc)
    # one cycle holds only 10 items (~7 survivors), so reaching 12 consecutive
    # errors takes a second cycle; a threshold of 3 would have stopped sooner.
    assert llm.deep_calls >= MAX_CONSECUTIVE_LLM_ERRORS * 4
    assert llm.log.count("triage") > 10   # a second cycle was started

    # serial: still the plain threshold
    db1 = FakeDB(30)
    llm1 = FakeLLM(always_fail=True)
    try:
        run_judge(db1, llm1, _config(1), context_fetcher=None)
        assert False, "expected PreflightError"
    except PreflightError as exc:
        assert f"{MAX_CONSECUTIVE_LLM_ERRORS} consecutive" in str(exc)
    assert llm1.deep_calls == MAX_CONSECUTIVE_LLM_ERRORS


def test_non_openai_exception_in_worker_propagates():
    db = FakeDB(10)
    llm = FakeLLM(exc=ValueError("boom"))
    try:
        run_judge(db, llm, _config(4), context_fetcher=None)
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "boom" in str(exc)


def test_thread_cap_holds_across_a_concurrently_judged_batch():
    db = FakeDB(4, sources=("only",), thread_id="T1")
    llm = FakeLLM(n_findings=2)
    # make every item survive triage (texts "item 1..4"; 3 would be triaged out)
    llm.triage = lambda text: {"worth_reading": True}
    s = run_judge(db, llm, _config(4), context_fetcher=None)
    total = sum(n for _, n in db.committed)
    assert total <= MAX_FINDINGS_PER_THREAD
    assert total == MAX_FINDINGS_PER_THREAD
    assert s.findings_created == MAX_FINDINGS_PER_THREAD
    assert s.capped_items == 3
    assert all(it["state"] == "done" for it in db.items.values())


def test_run_parallel_yields_in_input_order_even_if_later_finish_first():
    items = [{"id": i} for i in range(6)]

    def fn(item):
        time.sleep(0.05 * (6 - item["id"]) / 6)   # earlier items are slower
        if item["id"] == 2:
            raise RuntimeError("two")
        return item["id"] * 10

    out = list(_run_parallel(fn, items, 6))
    assert [o[0]["id"] for o in out] == list(range(6))
    for item, res, exc in out:
        if item["id"] == 2:
            assert res is None and isinstance(exc, RuntimeError)
        else:
            assert res == item["id"] * 10 and exc is None

    serial = list(_run_parallel(fn, items, 1))
    assert [o[0]["id"] for o in serial] == list(range(6))


def test_llm_concurrency_env_var_is_parsed():
    env = dict(SUPABASE_URL="u", SUPABASE_SERVICE_KEY="k", TELEGRAM_TOKEN="t",
               TELEGRAM_CHAT_ID="c", LLM_BASE_URL="http://x/v1", LLM_MODEL="m",
               LLM_CONCURRENCY="6")
    old = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        cfg = config_mod.load_config()
    finally:
        os.environ.clear()
        os.environ.update(old)
    assert cfg.llm_concurrency == 6
