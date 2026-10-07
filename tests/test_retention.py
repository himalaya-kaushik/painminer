"""Retention: scan.prune_old_items, the retention_days config, and a static
check of sql/retention.sql's safety guards. Offline; plain functions."""

from __future__ import annotations

import dataclasses
import inspect
import os
import re
from pathlib import Path

from painminer import config as config_mod
from painminer.config import Config
from painminer.pipeline import scan

SQL = Path(__file__).resolve().parent.parent / "sql" / "retention.sql"


class _Resp:
    def __init__(self, data):
        self.data = data


class _Client:
    def __init__(self, data=7, exc=None):
        self.calls = []
        self.data, self.exc = data, exc

    def rpc(self, name, params):
        self.calls.append((name, params))
        client = self

        class _R:
            def execute(self):
                if client.exc:
                    raise client.exc
                return _Resp(client.data)

        return _R()


class _DB:
    def __init__(self, **kw):
        self.client = _Client(**kw)


def _cfg(**over):
    base = Config(
        supabase_url="u", supabase_service_key="k", telegram_token="t",
        telegram_chat_id="c", llm_base_url="http://x/v1", llm_model="m",
    )
    return dataclasses.replace(base, **over)


def test_prune_calls_rpc_with_configured_days_and_reports_count():
    db, msgs = _DB(data=42), []
    scan.prune_old_items(db, _cfg(retention_days=30), msgs.append)
    assert db.client.calls == [("prune_old_items", {"p_days": 30, "p_dry_run": False})]
    assert len(msgs) == 1 and "42" in msgs[0] and "30" in msgs[0]


def test_prune_disabled_makes_no_rpc_call():
    for days in (0, -5):
        db, msgs = _DB(), []
        scan.prune_old_items(db, _cfg(retention_days=days), msgs.append)
        assert db.client.calls == [] and msgs == []


def test_prune_swallows_rpc_errors_and_reports():
    db, msgs = _DB(exc=RuntimeError("db down")), []
    scan.prune_old_items(db, _cfg(), msgs.append)
    assert len(msgs) == 1
    assert "FAILED" in msgs[0] and "RuntimeError" in msgs[0] and "db down" in msgs[0]


def test_run_scan_prunes_just_before_scan_complete():
    src = inspect.getsource(scan.run_scan)
    assert src.index("prune_old_items(db, config, progress)") < src.index('"Scan complete."')
    between = src[src.index("prune_old_items(db, config, progress)"):src.index('"Scan complete."')]
    assert between.count("\n") <= 3


def test_retention_days_default_and_env():
    assert _cfg().retention_days == 60
    base = dict(SUPABASE_URL="u", SUPABASE_SERVICE_KEY="k", TELEGRAM_TOKEN="t",
                TELEGRAM_CHAT_ID="c", LLM_BASE_URL="http://x/v1", LLM_MODEL="m")
    old = dict(os.environ)
    try:
        for raw, want in (("90", 90), ("0", 0)):
            os.environ.clear()
            os.environ.update(base, RETENTION_DAYS=raw)
            assert config_mod.load_config().retention_days == want
    finally:
        os.environ.clear()
        os.environ.update(old)


def test_retention_sql_guards():
    sql = SQL.read_text()
    body = re.sub(r"--[^\n]*", "", sql)   # ignore comments
    norm = re.sub(r"\s+", " ", body.lower())
    guard = "not exists (select 1 from findings"
    dry = norm[norm.index("if p_dry_run then"):norm.index("return n;")]
    delete = norm[norm.index("delete from items"):norm.index("get diagnostics")]
    assert guard in dry, "dry-run branch must exclude items with findings"
    assert guard in delete, "delete branch must exclude items with findings"
    assert norm.count(guard) == 2
    assert "processing" not in norm   # only done/duplicate/failed (+ready on disabled sources)
    assert "i.state in ('done', 'duplicate', 'failed')" in dry
    assert "i.state in ('done', 'duplicate', 'failed')" in delete
    assert "p_days < 14" in norm and "raise exception" in norm
    assert norm.index("raise exception") < norm.index("if p_dry_run then")
    assert "p_dry_run boolean default true" in norm
