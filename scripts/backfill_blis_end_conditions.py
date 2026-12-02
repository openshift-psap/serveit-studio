#!/usr/bin/env python3
"""Fill end-condition metadata for BLIS (simulated) test rows.

BLIS does not use GuideLLM, so requests_exhausted/duration_exceeded are not
applicable. Set the configured duration from the run recipe and mark the end
reason as blis_simulation so charts can separate simulation from real runs.
"""
from __future__ import annotations
import argparse, json, shutil, sqlite3
from datetime import datetime


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/mnt/storage/serveit.db")
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    c = sqlite3.connect(a.db)
    c.row_factory = sqlite3.Row
    print("integrity:", c.execute("PRAGMA integrity_check").fetchone()[0])
    rows = c.execute(
        "select t.id, t.run_id, t.metrics_json, r.config_json "
        "from test_configurations t join optimization_runs r on r.id=t.run_id"
    ).fetchall()
    updates = []
    for r in rows:
        cfg = json.loads(r["config_json"] or "{}")
        if not cfg.get("use_blis"):
            continue
        m = json.loads(r["metrics_json"] or "{}")
        if m.get("configured_duration_s") is not None:
            continue
        m["configured_duration_s"] = cfg.get("test_duration")
        m["requests_exhausted"] = None
        m["duration_exceeded"] = None
        m["created_requests"] = None
        m["measurement_end_reason"] = "blis_simulation"
        updates.append((json.dumps(m), r["id"]))
    print("BLIS rows to update:", len(updates))
    if not a.write:
        print("dry-run: no changes written")
        return 0
    if updates:
        backup = f"{a.db}.bak-blis-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(a.db, backup)
        print("backup:", backup)
        with c:
            c.executemany("UPDATE test_configurations SET metrics_json=? WHERE id=?", updates)
        print("integrity after:", c.execute("PRAGMA integrity_check").fetchone()[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
