#!/usr/bin/env python3
"""Fill what is knowable for tests whose raw GuideLLM artifact is missing.

Some historical test ids reused artifact paths, so the raw JSON was
overwritten. We can still fill the configured duration from the run recipe and
mark the end reason as artifact_missing. GuideLLM-only flags are left NULL
rather than guessed.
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
        "select t.id, t.metrics_json, r.config_json "
        "from test_configurations t join optimization_runs r on r.id=t.run_id "
        "where json_extract(t.metrics_json,'$.configured_duration_s') is null "
        "   or (json_extract(t.metrics_json,'$.measurement_end_reason')='artifact_missing' "
        "       and json_extract(t.metrics_json,'$.requests_exhausted') is null)"
    ).fetchall()
    updates = []
    for r in rows:
        cfg = json.loads(r["config_json"] or "{}")
        m = json.loads(r["metrics_json"] or "{}")
        m["configured_duration_s"] = cfg.get("test_duration")
        _cfg = m.get("configured_duration_s")
        _act = m.get("benchmark_duration_s")
        # With no raw artifact, infer only what follows from the observed
        # duration: a completed run shorter than its cap did not hit the
        # duration limit. Mark the values as inferred so charts can exclude
        # or flag them.
        if _cfg is not None and _act is not None:
            m["duration_exceeded"] = bool(_act >= _cfg)
            m["requests_exhausted"] = not m["duration_exceeded"]
            m["created_requests"] = m.get("request_total") or m.get("request_successful")
            m["end_conditions_inferred"] = True
        m["measurement_end_reason"] = "artifact_missing"
        updates.append((json.dumps(m), r["id"]))
    print("rows to update:", len(updates))
    if not a.write:
        print("dry-run: no changes written")
        return 0
    if updates:
        backup = f"{a.db}.bak-missingmeta-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(a.db, backup)
        print("backup:", backup)
        with c:
            c.executemany("UPDATE test_configurations SET metrics_json=? WHERE id=?", updates)
        print("integrity after:", c.execute("PRAGMA integrity_check").fetchone()[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
