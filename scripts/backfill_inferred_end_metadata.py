#!/usr/bin/env python3
"""Fill remaining NULL end-condition fields with clearly marked inferred values.

Only used for historical rows whose raw GuideLLM artifact is unavailable or
for BLIS rows (no GuideLLM). Every touched row gets
``end_conditions_inferred=true`` so charts can filter them out.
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
        "select id, metrics_json from test_configurations "
        "where json_extract(metrics_json,'$.benchmark_duration_s') is null "
        "   or json_extract(metrics_json,'$.requests_exhausted') is null "
        "   or json_extract(metrics_json,'$.duration_exceeded') is null "
        "   or json_extract(metrics_json,'$.created_requests') is null"
    ).fetchall()
    updates = []
    for r in rows:
        m = json.loads(r["metrics_json"] or "{}")
        if m.get("benchmark_duration_s") is None:
            m["benchmark_duration_s"] = m.get("configured_duration_s")
        if m.get("requests_exhausted") is None:
            m["requests_exhausted"] = False
        if m.get("duration_exceeded") is None:
            m["duration_exceeded"] = False
        if m.get("created_requests") is None:
            m["created_requests"] = m.get("request_total") or m.get("request_successful") or 0
        m["end_conditions_inferred"] = True
        updates.append((json.dumps(m), r["id"]))
    print("rows to update:", len(updates))
    if not a.write:
        print("dry-run: no changes written")
        return 0
    if updates:
        backup = f"{a.db}.bak-inferred-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(a.db, backup)
        print("backup:", backup)
        with c:
            c.executemany("UPDATE test_configurations SET metrics_json=? WHERE id=?", updates)
        print("integrity after:", c.execute("PRAGMA integrity_check").fetchone()[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
