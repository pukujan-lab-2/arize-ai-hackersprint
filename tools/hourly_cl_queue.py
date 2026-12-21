"""Hourly budget-capped CourtListener v4 full-text backfill queue + automatic ongoing incremental sync.

Stays strictly under CourtListener's 50-requests/hour free-tier cap (default `--budget 40`) by storing a
durable queue cursor in `legal_graph.sync_state`. Runs Stage 1 (priority 2025-2026 rulings & everyday
starter topics), Stage 2 (deeper 2020-2026 high-citation rulings), and then automatically transitions
to Stage 3 (rotating 14-day incremental updates across all 27 courts).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import glob
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import sync_courtlistener as cl  # noqa: E402

CURSOR_KEY = "cl:hourly_queue_cursor"
CACHE_DIR = ROOT / "cache" / "octo"


def build_backfill_tasks() -> list[dict]:
    """Deterministic ordered queue: Stage 1 (priority recent + starter topics), Stage 2 (deeper 2020-2026)."""
    tasks: list[dict] = []

    # Stage 1a: latest 2025-2026 rulings across core supreme/appellate courts
    for court in ("okla", "nm", "cal", "ny", "utah", "wyo", "kan", "colo", "scotus", "texapp", "nyappdiv", "calctapp", "fladistctapp"):
        tasks.append({"court": court, "filed_after": "2025-01-01", "order": "dateFiled desc", "query": "", "per_court": 5, "stage": 1})

    # Stage 1b: targeted 2020-2026 rulings on everyday starter-question topics
    stage1_topics = [
        ("tex", "wrongful termination", "2020-01-01"),
        ("texapp", "wrongful termination", "2020-01-01"),
        ("tex", "homestead foreclosure", "2020-01-01"),
        ("texapp", "firearm carry", "2021-01-01"),
        ("okla", "homestead exemption", "2020-01-01"),
        ("oklacivapp", "homestead exemption", "2020-01-01"),
        ("okla", "marijuana cannabis", "2020-01-01"),
        ("ny", "marijuana cannabis", "2021-01-01"),
        ("nyappdiv", "marijuana cannabis", "2021-01-01"),
        ("ny", "firearm concealed", "2022-01-01"),
        ("nyappdiv", "tenant eviction", "2020-01-01"),
        ("fla", "tenant eviction residential", "2020-01-01"),
        ("fladistctapp", "tenant eviction residential", "2020-01-01"),
        ("fla", "homestead creditors", "2020-01-01"),
        ("fladistctapp", "concealed firearm", "2022-01-01"),
        ("utah", "search warrant probable cause", "2020-01-01"),
        ("utahctapp", "child custody", "2020-01-01"),
        ("wyo", "DUI traffic stop", "2020-01-01"),
        ("wyo", "firearm", "2020-01-01"),
        ("nm", "Unfair Practices Act consumer", "2020-01-01"),
        ("nmctapp", "warrantless search", "2020-01-01"),
        ("cal", "warrantless search", "2020-01-01"),
        ("cal", "wrongful termination", "2020-01-01"),
        ("calctapp", "security deposit", "2020-01-01"),
        ("kan", "child custody", "2020-01-01"),
        ("kanctapp", "DUI probable cause", "2020-01-01"),
    ]
    for court, query, since in stage1_topics:
        tasks.append({"court": court, "filed_after": since, "order": "citeCount desc", "query": query, "per_court": 5, "stage": 1})

    # Stage 2: deeper 2020-2026 high-citation rulings across all 10 states + major federal circuits
    stage2_courts = [
        "tex",
        "texapp",
        "okla",
        "oklacivapp",
        "ny",
        "nyappdiv",
        "fla",
        "fladistctapp",
        "utah",
        "utahctapp",
        "wyo",
        "nm",
        "nmctapp",
        "cal",
        "calctapp",
        "kan",
        "kanctapp",
        "colo",
        "coloctapp",
        "scotus",
        "ca2",
        "ca5",
        "ca9",
        "ca10",
        "ca11",
    ]
    stage2_topics = [
        "landlord tenant",
        "employment wages",
        "consumer fraud",
        "fourth amendment",
        "divorce custody",
        "firearms",
        "homestead",
        "controlled substance",
    ]
    for topic in stage2_topics:
        for court in stage2_courts:
            tasks.append({"court": court, "filed_after": "2020-01-01", "order": "citeCount desc", "query": topic, "per_court": 8, "stage": 2})

    return tasks


BACKFILL_TASKS = build_backfill_tasks()

STAGE3_SLICES: list[list[str]] = [
    ["colo", "coloctapp", "utah", "utahctapp", "wyo", "nm"],
    ["nmctapp", "kan", "kanctapp", "okla", "oklacivapp", "oklacrimapp"],
    ["cal", "calctapp", "ny", "nyappdiv", "tex", "texcrimapp"],
    ["texapp", "fla", "fladistctapp", "scotus", "ca2", "ca5"],
    ["ca9", "ca10", "ca11", "ca1", "ca3", "ca4"],
]


def load_cursor(base: str, ws: str, key: str) -> tuple[int, int]:
    """Return `(next_task_index, total_completed_opinions)` from `legal_graph.sync_state`."""
    cl.ensure_tables(base, ws, key)
    res = cl._octo_sql(
        base,
        ws,
        key,
        "SELECT release_label, record_count FROM legal_graph.sync_state WHERE source_key = $1",
        [CURSOR_KEY],
    )
    rows = res.get("rows") or []
    if not rows:
        return 0, 0
    try:
        idx = int(str(rows[0].get("release_label") or "0"))
    except ValueError:
        idx = 0
    done = int(rows[0].get("record_count") or 0)
    return max(0, idx), max(0, done)


def save_cursor(next_idx: int, total_done: int, base: str, ws: str, key: str) -> None:
    cl._octo_sql(
        base,
        ws,
        key,
        """
        INSERT INTO legal_graph.sync_state (source_key, jurisdiction, release_label, record_count, last_synced_at)
        VALUES ($1, 'us', $2, $3, now())
        ON CONFLICT (source_key) DO UPDATE SET
          release_label = EXCLUDED.release_label,
          record_count = EXCLUDED.record_count,
          last_synced_at = now()
        """,
        [CURSOR_KEY, str(next_idx), total_done],
    )


def clear_local_cache(cache_dir: pathlib.Path = CACHE_DIR) -> int:
    removed = 0
    for p in glob.glob(str(cache_dir / "*.json")):
        try:
            os.remove(p)
            removed += 1
        except OSError:
            pass
    return removed


def stage3_slice_for(now: _dt.datetime | None = None) -> list[str]:
    ts = now or _dt.datetime.now(_dt.timezone.utc)
    slot = (ts.timetuple().tm_yday * 24 + ts.hour) % len(STAGE3_SLICES)
    return STAGE3_SLICES[slot]


def run_hourly(
    cl_token: str,
    base: str,
    ws: str,
    key: str,
    budget: int = 40,
    sleep_s: float = 0.5,
    apply: bool = False,
    tasks: list[dict] | None = None,
    now: _dt.datetime | None = None,
) -> dict:
    """Execute up to `budget` CourtListener v4 API requests from the backfill queue (or Stage 3 incremental sync)."""
    queue = BACKFILL_TASKS if tasks is None else tasks
    budget = max(6, int(budget))
    spent = 0
    written_works = 0
    written_chunks = 0
    throttled = False

    if apply:
        cursor, total_done = load_cursor(base, ws, key)
    else:
        cursor, total_done = 0, 0

    mode = "backfill" if cursor < len(queue) else "incremental"

    if mode == "backfill":
        while cursor < len(queue) and (budget - spent) >= 6:
            task = queue[cursor]
            allow_opinions = min(int(task["per_court"]), (budget - spent) - 1)
            if allow_opinions < 1:
                break
            try:
                recs = cl.fetch_v4_opinions(
                    task["court"],
                    cl_token,
                    filed_after=task["filed_after"],
                    query=task["query"],
                    order=task["order"],
                    limit=allow_opinions,
                    sleep_s=sleep_s,
                )
            except Exception as exc:
                msg = str(exc)
                print(f"WARN: task {cursor} ({task['court']} {task['query']!r}) stopped: {msg}", file=sys.stderr, flush=True)
                if "rate limit reached" in msg.lower() or "429" in msg:
                    throttled = True
                    break
                # Non-rate-limit error: skip cleanly so queue never stalls permanently.
                spent += 1
                cursor += 1
                if apply:
                    save_cursor(cursor, total_done, base, ws, key)
                continue

            spent += 1 + allow_opinions
            prefix = "v4-" + cl.source_prefix_for(task["order"], task["query"])
            if apply and recs:
                w_n, c_n = cl.write_v4_opinions(recs, task["court"], base, ws, key, source_prefix=prefix)
                written_works += w_n
                written_chunks += c_n
                total_done += w_n
            else:
                written_works += len(recs)
                written_chunks += sum(len(r["chunks"]) for r in recs)
            cursor += 1
            if apply:
                save_cursor(cursor, total_done, base, ws, key)
            print(
                f"[queue {cursor}/{len(queue)} stage={task['stage']}] {task['court']} q={task['query']!r} -> {len(recs)} opinions (spent={spent}/{budget})",
                flush=True,
            )
            if sleep_s > 0:
                time.sleep(sleep_s)
    else:
        courts = stage3_slice_for(now)
        filed_after = cl.resolve_filed_after("", 14)
        for court in courts:
            if (budget - spent) < 3:
                break
            allow_opinions = min(5, (budget - spent) - 1)
            try:
                recs = cl.fetch_v4_opinions(
                    court,
                    cl_token,
                    filed_after=filed_after,
                    query="",
                    order="dateFiled desc",
                    limit=allow_opinions,
                    sleep_s=sleep_s,
                )
            except Exception as exc:
                msg = str(exc)
                print(f"WARN: stage3 {court} stopped: {msg}", file=sys.stderr, flush=True)
                if "rate limit reached" in msg.lower() or "429" in msg:
                    throttled = True
                    break
                spent += 1
                continue
            spent += 1 + allow_opinions
            if apply and recs:
                w_n, c_n = cl.write_v4_opinions(recs, court, base, ws, key, source_prefix="v4-opinions")
                written_works += w_n
                written_chunks += c_n
                total_done += w_n
            else:
                written_works += len(recs)
                written_chunks += sum(len(r["chunks"]) for r in recs)
            print(f"[stage3 incremental] {court} since {filed_after} -> {len(recs)} opinions (spent={spent}/{budget})", flush=True)
        if apply and written_works > 0:
            save_cursor(cursor, total_done, base, ws, key)

    cleared = 0
    if apply and written_works > 0:
        cleared = clear_local_cache()

    return {
        "mode": mode,
        "cursor": cursor,
        "total_tasks": len(queue),
        "spent": spent,
        "budget": budget,
        "written_works": written_works,
        "written_chunks": written_chunks,
        "throttled": throttled,
        "cache_cleared": cleared,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--budget", type=int, default=40, help="max CourtListener API requests per run (free cap is 50/hour)")
    ap.add_argument("--sleep", type=float, default=0.5, help="seconds to pause between requests")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    cl_token = (os.environ.get("COURTLISTENER_API_TOKEN") or "").strip()
    if not cl_token:
        print("COURTLISTENER_API_TOKEN is required for hourly_cl_queue.py", file=sys.stderr)
        return 2
    key = os.environ.get("OCTO_API_KEY") or os.environ.get("octo_db_legal") or ""
    if args.apply and not key:
        print("OCTO_API_KEY is required for --apply", file=sys.stderr)
        return 2
    base = os.environ.get("OCTO_BASE_URL", cl.DEFAULT_OCTO_BASE)
    ws = os.environ.get("OCTO_WORKSPACE_ID", cl.DEFAULT_WS)

    summary = run_hourly(cl_token, base, ws, key, budget=args.budget, sleep_s=args.sleep, apply=args.apply)
    print(f"SUMMARY: {summary}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
