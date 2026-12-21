"""Unit tests for the hourly budget-capped CourtListener v4 backfill queue."""

from __future__ import annotations

import datetime as dt
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import hourly_cl_queue as hq  # noqa: E402
import sync_courtlistener as cl  # noqa: E402


def _fake_rec(wid: str) -> dict:
    return {"work_id": wid, "chunks": [{"chunk_id": f"{wid}:0"}]}


def test_budget_cap_stops_cleanly_at_limit(monkeypatch):
    cursor_state = {"idx": 0, "done": 0}
    monkeypatch.setattr(hq, "load_cursor", lambda *a: (cursor_state["idx"], cursor_state["done"]))
    monkeypatch.setattr(hq, "save_cursor", lambda idx, done, *a: cursor_state.update(idx=idx, done=done))
    monkeypatch.setattr(hq, "clear_local_cache", lambda *a: 0)
    monkeypatch.setattr(cl, "write_v4_opinions", lambda recs, *a, **k: (len(recs), len(recs)))
    monkeypatch.setattr(cl, "fetch_v4_opinions", lambda court, tok, limit=5, **k: [_fake_rec(f"{court}-{i}") for i in range(limit)])

    tasks = [{"court": f"c{i}", "filed_after": "2025-01-01", "order": "dateFiled desc", "query": "", "per_court": 10, "stage": 1} for i in range(6)]
    res = hq.run_hourly("tok", "https://example", "ws", "key", budget=25, sleep_s=0, apply=True, tasks=tasks)
    assert res["mode"] == "backfill"
    assert res["spent"] <= 25
    assert cursor_state["idx"] > 0
    assert cursor_state["idx"] < len(tasks)
    assert res["throttled"] is False


def test_rate_limit_does_not_skip_unfinished_task(monkeypatch):
    cursor_state = {"idx": 1, "done": 5}
    calls = {"n": 0}
    monkeypatch.setattr(hq, "load_cursor", lambda *a: (cursor_state["idx"], cursor_state["done"]))
    monkeypatch.setattr(hq, "save_cursor", lambda idx, done, *a: cursor_state.update(idx=idx, done=done))
    monkeypatch.setattr(hq, "clear_local_cache", lambda *a: 0)
    monkeypatch.setattr(cl, "write_v4_opinions", lambda recs, *a, **k: (len(recs), len(recs)))

    def fake_fetch(court, tok, limit=5, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("CourtListener rate limit reached (retry in 1800s)")
        return [_fake_rec(f"{court}-0")]

    monkeypatch.setattr(cl, "fetch_v4_opinions", fake_fetch)
    tasks = [{"court": f"c{i}", "filed_after": "2025-01-01", "order": "dateFiled desc", "query": "", "per_court": 5, "stage": 1} for i in range(4)]
    res = hq.run_hourly("tok", "https://example", "ws", "key", budget=40, sleep_s=0, apply=True, tasks=tasks)
    assert res["throttled"] is True
    # Started at idx=1; task 1 succeeded (->2), task 2 hit rate limit -> cursor MUST stay at 2!
    assert cursor_state["idx"] == 2


def test_stage3_incremental_mode_runs_after_queue_finishes(monkeypatch):
    cursor_state = {"idx": 3, "done": 15}
    seen_courts = []
    monkeypatch.setattr(hq, "load_cursor", lambda *a: (cursor_state["idx"], cursor_state["done"]))
    monkeypatch.setattr(hq, "save_cursor", lambda idx, done, *a: cursor_state.update(idx=idx, done=done))
    monkeypatch.setattr(hq, "clear_local_cache", lambda *a: 0)
    monkeypatch.setattr(cl, "write_v4_opinions", lambda recs, *a, **k: (len(recs), len(recs)))

    def fake_fetch(court, tok, limit=5, **k):
        seen_courts.append(court)
        return [_fake_rec(f"{court}-new")]

    monkeypatch.setattr(cl, "fetch_v4_opinions", fake_fetch)
    tasks = [{"court": "x", "filed_after": "2025-01-01", "order": "dateFiled desc", "query": "", "per_court": 5, "stage": 1}] * 3
    now = dt.datetime(2026, 12, 21, 5, 0, tzinfo=dt.timezone.utc)
    res = hq.run_hourly("tok", "https://example", "ws", "key", budget=40, sleep_s=0, apply=True, tasks=tasks, now=now)
    assert res["mode"] == "incremental"
    assert seen_courts == hq.stage3_slice_for(now)
    assert res["written_works"] == len(seen_courts)
