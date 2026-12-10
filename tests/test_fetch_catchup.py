"""Offline tests for the fetch catch-up cap (max_catchup_days).

fetch_source bounds the lower edge of the window to now - max_catchup_days when
no explicit since_ts is given, so a long pause cannot queue weeks of backlog.
The cap only ever narrows the window; an explicit since_ts is never capped.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from painminer import config
from painminer.pipeline import fetch as fetch_mod

DAY = 86400
SLACK = 5  # seconds of allowed drift between test clock and fetch_source clock

_REQUIRED = dict(
    SUPABASE_URL="u",
    SUPABASE_SERVICE_KEY="k",
    TELEGRAM_TOKEN="t",
    TELEGRAM_CHAT_ID="c",
    LLM_BASE_URL="http://x/v1",
    LLM_MODEL="m",
)


class _Resp:
    data: list = []


class _Upsert:
    def execute(self):
        return _Resp()


class _Table:
    def upsert(self, *args, **kwargs):
        return _Upsert()


class FakeDB:
    def __init__(self, watermark_iso):
        self._source = {
            "name": "src",
            "enabled": True,
            "last_successful_fetch_at": watermark_iso,
        }

    def get(self, table, **kwargs):
        assert table == "sources"
        assert kwargs == {"name": "src"}
        return self._source

    def table(self, name):
        return _Table()


class FakeAdapter:
    def __init__(self):
        self.calls = []

    def iter_items(self, since, until):
        self.calls.append((since, until))
        return iter(())


def _run(monkeypatch, watermark_epoch, **kwargs):
    """Run fetch_source against fakes; return (adapter, summary, now)."""
    adapter = FakeAdapter()
    monkeypatch.setattr(fetch_mod, "get_adapter", lambda source, client: adapter)
    wm_iso = datetime.fromtimestamp(watermark_epoch, tz=timezone.utc).isoformat()
    now = int(time.time())
    summary = fetch_mod.fetch_source(FakeDB(wm_iso), "src", **kwargs)
    return adapter, summary, now


def test_old_watermark_is_capped(monkeypatch):
    now = int(time.time())
    adapter, summary, now = _run(
        monkeypatch, now - 37 * DAY, max_catchup_days=2
    )
    assert len(adapter.calls) == 1
    since, until = adapter.calls[0]
    assert abs(since - (now - 2 * DAY)) <= SLACK
    assert until is None
    assert summary.since_ts == since


def test_recent_watermark_not_widened(monkeypatch):
    wm = int(time.time()) - 1 * DAY
    adapter, summary, _ = _run(monkeypatch, wm, max_catchup_days=2)
    since, _until = adapter.calls[0]
    assert since == wm
    assert summary.since_ts == wm


def test_zero_cap_uses_old_watermark_unchanged(monkeypatch):
    wm = int(time.time()) - 37 * DAY
    adapter, summary, _ = _run(monkeypatch, wm, max_catchup_days=0)
    since, _until = adapter.calls[0]
    assert since == wm
    assert summary.since_ts == wm


def test_default_kwarg_is_no_cap(monkeypatch):
    wm = int(time.time()) - 37 * DAY
    adapter, summary, _ = _run(monkeypatch, wm)
    assert adapter.calls[0][0] == wm
    assert summary.since_ts == wm


def test_explicit_since_ts_never_capped(monkeypatch):
    explicit = int(time.time()) - 20 * DAY
    adapter, summary, _ = _run(
        monkeypatch,
        int(time.time()) - 37 * DAY,
        since_ts=explicit,
        max_catchup_days=2,
    )
    since, _until = adapter.calls[0]
    assert since == explicit
    assert summary.since_ts == explicit


def _with_env(env, fn):
    old = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        return fn()
    finally:
        os.environ.clear()
        os.environ.update(old)


def test_config_default_is_two_days():
    # Direct construction: load_config() would also read the repo .env.
    cfg = config.Config(
        supabase_url="u",
        supabase_service_key="k",
        telegram_token="t",
        telegram_chat_id="c",
        llm_base_url="x",
        llm_model="m",
    )
    assert cfg.fetch_max_catchup_days == 2


def test_config_env_override():
    env = dict(_REQUIRED, FETCH_MAX_CATCHUP_DAYS="7")
    cfg = _with_env(env, config.load_config)
    assert cfg.fetch_max_catchup_days == 7


def test_config_env_zero_disables_cap():
    env = dict(_REQUIRED, FETCH_MAX_CATCHUP_DAYS="0")
    cfg = _with_env(env, config.load_config)
    assert cfg.fetch_max_catchup_days == 0
