#!/usr/bin/env python3
"""Push every ServeIt run with completed tests to MLflow.

Reads the MLflow connection from the `mlflow_config` table unless overridden.
Run names and descriptions are built from the run's actual configuration
(real vs BLIS, workload, EPP version, alpha, LoRA, trace, fleet size), not
from the raw ISL/OSL fields.

Examples:
    python3 scripts/export_all_mlflow.py --dry-run
    python3 scripts/export_all_mlflow.py --limit 5
    python3 scripts/export_all_mlflow.py --ids 322,339,371
"""
import argparse
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.mlflow_exporter import export_all_to_mlflow  # noqa: E402


def load_config(db):
    try:
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM mlflow_config ORDER BY id DESC LIMIT 1").fetchone()
        c.close()
        return dict(row) if row else {}
    except sqlite3.Error:
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/mnt/storage/serveit.db")
    ap.add_argument("--tracking-uri", default=None)
    ap.add_argument("--username", default=None)
    ap.add_argument("--password", default=None)
    ap.add_argument("--experiment", default=None)
    ap.add_argument("--project", default=None)
    ap.add_argument("--artifact-dir", default="/mnt/storage/test-artifacts")
    ap.add_argument("--ids", default=None, help="comma-separated run ids")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--secure-tls", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verbose", action="store_true", help="print descriptions in dry-run")
    ap.add_argument("--no-artifacts", action="store_true", help="skip disk artifacts (metrics/params only)")
    ap.add_argument("--parents-only", action="store_true",
                    help="one MLflow run per ServeIt run; test rows go to tests.csv")
    a = ap.parse_args()

    cfg = load_config(a.db)
    uri = a.tracking_uri or cfg.get("tracking_uri")
    if not uri:
        ap.error("no tracking URI: pass --tracking-uri or configure MLflow in the UI")
    user = a.username if a.username is not None else cfg.get("username")
    password = a.password if a.password is not None else cfg.get("password")
    experiment = a.experiment or cfg.get("experiment_name") or "serveit-studio"
    project = a.project if a.project is not None else cfg.get("project_name")
    insecure = (not a.secure_tls) if a.secure_tls else bool(cfg.get("insecure_tls", True))
    ids = [int(x) for x in a.ids.split(",")] if a.ids else None

    if a.dry_run and a.verbose:
        import core.mlflow_exporter as _me
        import sqlite3 as _sq
        c = _sq.connect(a.db); c.row_factory = _sq.Row
        q = "SELECT * FROM optimization_runs"
        if ids:
            q += " WHERE id IN (%s)" % ",".join("?" * len(ids))
        rows = c.execute(q + " ORDER BY id", ids or []).fetchall()
        for r in rows[:5]:
            rd = dict(r)
            try: cfg = json.loads(rd.get("config_json") or "{}")
            except Exception: cfg = {}
            tests = [dict(t) for t in c.execute("SELECT * FROM test_configurations WHERE run_id=?", (rd["id"],)).fetchall()]
            name, desc, _ = _me._describe_run(rd, cfg, tests)
            print(f"\n=== {rd['id']} ===\n{name}\n{desc}")
        c.close()
        return

    res = export_all_to_mlflow(
        db_path=a.db, tracking_uri=uri, username=user, password=password,
        experiment_name=experiment, artifact_dir=a.artifact_dir,
        insecure_tls=insecure, project_name=project,
        run_ids=ids, limit=a.limit, dry_run=a.dry_run,
        include_artifacts=not a.no_artifacts,
        include_tests=not a.parents_only)
    if not a.dry_run:
        print(json.dumps({k: v for k, v in res.items() if k != "details"}, indent=1))
        bad = [d for d in res["details"] if d.get("error") or not d.get("result", {}).get("success")]
        if bad:
            print(f"{len(bad)} runs failed:", [d["run_id"] for d in bad])


if __name__ == "__main__":
    main()
