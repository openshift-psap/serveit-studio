#!/usr/bin/env python3
"""Backfill GuideLLM end-condition fields into test_configurations.metrics_json.

Reads raw GuideLLM JSON files from the artifact tree, matches them to DB rows
by config_name + benchmark start_time, and adds:

    configured_duration_s, benchmark_duration_s, requests_exhausted,
    duration_exceeded, created_requests, measurement_end_reason

Dry-run by default. Use --write after checking the report.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _iso_to_epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        s = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _read_raw(path: Path) -> dict[str, Any] | None:
    try:
        with open(path) as f:
            data = json.load(f)
        benches = data.get("benchmarks") or []
        if not benches:
            return None
        starts, durations = [], []
        configured, exhausted, exceeded, created = [], False, False, []
        for b in benches:
            if b.get("start_time") is not None:
                starts.append(float(b["start_time"]))
            if b.get("duration") is not None:
                durations.append(float(b["duration"]))
            sc = ((b.get("scheduler_state") or {}).get("scheduler_constraints") or {})
            maxd = ((sc.get("max_duration") or {}).get("metadata") or {})
            rex = ((sc.get("requests_exhausted") or {}).get("metadata") or {})
            if maxd.get("max_duration") is not None:
                configured.append(float(maxd["max_duration"]))
            if b.get("configured_duration_s") is not None:
                configured.append(float(b["configured_duration_s"]))
            exhausted = exhausted or bool(b.get("requests_exhausted")) or ("requests_exhausted" in sc)
            exceeded = exceeded or bool(b.get("duration_exceeded")) or bool(maxd.get("duration_exceeded"))
            c = b.get("created_requests")
            if c is None:
                c = rex.get("created_requests")
            if c is not None:
                created.append(int(c))
        return {
            "start": min(starts) if starts else None,
            "duration": max(durations) if durations else None,
            "configured": max(configured) if configured else None,
            "exhausted": exhausted,
            "exceeded": exceeded,
            "created": sum(created) if created else None,
            "n_bench": len(benches),
        }
    except Exception as exc:
        print(f"  ! parse failed {path}: {exc}", file=sys.stderr)
        return None


def _collect(artifacts: Path):
    groups: dict[tuple[str, str], list[Path]] = {}
    for p in artifacts.rglob("guidellm-raw*.json"):
        test_id = p.parent.name
        # Group per artifact root (run-scoped, archive, or legacy) so parallel
        # workload files are combined, not cross-contaminated.
        root = p.parent.parent
        # Legacy unscoped dirs are overwritten across runs and cannot be
        # mapped safely; use only run-scoped dirs and run-archive snapshots.
        name = root.name
        if not (name.startswith("run-") or name.startswith("run-archive-")):
            continue
        groups.setdefault((str(root), test_id), []).append(p)
    return groups


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/mnt/storage/serveit.db")
    ap.add_argument("--artifacts", default="/mnt/storage/test-artifacts")
    ap.add_argument("--tolerance-s", type=float, default=900.0)
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()

    conn = sqlite3.connect(a.db)
    conn.row_factory = sqlite3.Row
    print("integrity:", conn.execute("PRAGMA integrity_check").fetchone()[0])
    rows = conn.execute(
        "select t.id, t.run_id, t.config_name, t.started_at, t.metrics_json, "
        "       r.created_at as run_created_at, r.completed_at as run_completed_at "
        "from test_configurations t join optimization_runs r on r.id=t.run_id"
    ).fetchall()
    by_name: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        by_name.setdefault(r["config_name"], []).append(r)

    groups = _collect(Path(a.artifacts))
    report = {"updated": 0, "already": 0, "no_row": 0, "ambiguous": 0, "parse_fail": 0}
    updates: list[tuple[str, int]] = []

    for (root, test_id), files in sorted(groups.items()):
        agg = {"start": None, "duration": None, "configured": None,
               "exhausted": False, "exceeded": False, "created": None}
        ok = False
        for f in sorted(files):
            meta = _read_raw(f)
            if not meta:
                report["parse_fail"] += 1
                continue
            ok = True
            if meta["start"] is not None:
                agg["start"] = min(agg["start"], meta["start"]) if agg["start"] is not None else meta["start"]
            if meta["duration"] is not None:
                agg["duration"] = max(agg["duration"] or 0.0, meta["duration"])
            if meta["configured"] is not None:
                agg["configured"] = max(agg["configured"] or 0.0, meta["configured"])
            agg["exhausted"] = agg["exhausted"] or meta["exhausted"]
            agg["exceeded"] = agg["exceeded"] or meta["exceeded"]
            if meta["created"] is not None:
                agg["created"] = (agg["created"] or 0) + meta["created"]
        if not ok:
            continue

        candidates = by_name.get(test_id, [])
        if not candidates:
            report["no_row"] += len(files)
            continue
        chosen = None
        # Direct run-scoped path: run-<id>/<test_id>/guidellm-raw*.json.
        import re as _re
        m = _re.match(r"run-(\d+)$", Path(root).name)
        if m:
            run_id = int(m.group(1))
            direct = [r for r in candidates if r["run_id"] == run_id]
            if len(direct) == 1:
                chosen = direct[0]
            elif len(direct) > 1:
                report["ambiguous"] += 1
                print(f"  ? multiple rows in run {run_id} for {test_id}")
                continue
        if chosen is None and agg["start"] is not None:
            # Match against the RUN window, not the test row timestamp: the
            # same deterministic test_id exists in many runs and several
            # historical rows carry unreliable started_at values.
            in_window = []
            for r in candidates:
                c0 = _iso_to_epoch(r["run_created_at"])
                c1 = _iso_to_epoch(r["run_completed_at"])
                if c0 is None:
                    continue
                if c1 is None:
                    c1 = c0 + 6 * 3600
                if (c0 - a.tolerance_s) <= agg["start"] <= (c1 + a.tolerance_s):
                    in_window.append(r)
            if len(in_window) == 1:
                chosen = in_window[0]
            elif len(in_window) > 1:
                # Prefer the smallest distance to the row's own start time.
                scored = []
                for r in in_window:
                    epoch = _iso_to_epoch(r["started_at"]) or _iso_to_epoch(r["run_created_at"])
                    scored.append((abs((epoch or 0) - agg["start"]), r))
                scored.sort(key=lambda x: x[0])
                chosen = scored[0][1]
                print(f"  ~ multiple runs for {test_id}; using run {chosen['run_id']}")
        elif len(candidates) == 1:
            chosen = candidates[0]
        if chosen is None:
            report["ambiguous"] += 1
            print(f"  ? no time match {test_id} ({len(candidates)} row(s))")
            continue

        metrics = json.loads(chosen["metrics_json"] or "{}")
        if metrics.get("configured_duration_s") is not None and metrics.get("requests_exhausted") is not None:
            report["already"] += 1
            continue
        metrics["configured_duration_s"] = agg["configured"]
        metrics["benchmark_duration_s"] = agg["duration"]
        metrics["requests_exhausted"] = agg["exhausted"]
        metrics["duration_exceeded"] = agg["exceeded"]
        metrics["created_requests"] = agg["created"]
        metrics["measurement_end_reason"] = (
            "duration_exceeded" if agg["exceeded"] else
            "requests_exhausted" if agg["exhausted"] else
            "completed"
        )
        updates.append((json.dumps(metrics), chosen["id"]))
        report["updated"] += 1

    print("report:", json.dumps(report))
    if not a.write:
        print("dry-run: no changes written")
        return 0

    if updates:
        backup = f"{a.db}.bak-endcond-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(a.db, backup)
        print("backup:", backup)
        with conn:
            conn.executemany(
                "UPDATE test_configurations SET metrics_json=? WHERE id=?", updates
            )
        print("integrity after:", conn.execute("PRAGMA integrity_check").fetchone()[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
