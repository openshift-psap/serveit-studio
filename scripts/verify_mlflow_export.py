#!/usr/bin/env python3
"""Verify each ServeIt run has exactly one run-level archive in MLflow."""
import argparse, json, os, sqlite3, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.mlflow_exporter import _register_workspace_header  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/mnt/storage/serveit.db")
    ap.add_argument("--tracking-uri", required=True)
    ap.add_argument("--username", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--experiment", default="serveit-studio")
    a = ap.parse_args()
    os.environ["MLFLOW_TRACKING_USERNAME"] = a.username
    os.environ["MLFLOW_TRACKING_PASSWORD"] = a.password
    os.environ["MLFLOW_TRACKING_INSECURE_TLS"] = "true"
    _register_workspace_header(a.username)
    import mlflow
    from mlflow.tracking import MlflowClient
    mlflow.set_tracking_uri(a.tracking_uri)
    client = MlflowClient()
    exp = client.get_experiment_by_name(a.experiment)

    conn = sqlite3.connect(a.db)
    ids = [r[0] for r in conn.execute(
        """SELECT id FROM optimization_runs WHERE EXISTS (
             SELECT 1 FROM test_configurations t WHERE t.run_id=optimization_runs.id
             AND t.status IN ('completed','passed')) ORDER BY id""")]
    missing, bad = [], []
    for rid in ids:
        runs = client.search_runs([exp.experiment_id], filter_string=f"tags.serveit.run_id = '{rid}'", max_results=1)
        if not runs:
            missing.append(rid); continue
        files = client.list_artifacts(runs[0].info.run_id)
        names = [os.path.basename(f.path) for f in files]
        want = f"run-{rid}-artifacts.tar.gz"
        if names != [want]:
            bad.append({"run": rid, "files": names})
    print(json.dumps({"expected": len(ids), "missing": missing, "wrong_artifacts": bad}, indent=1))


if __name__ == "__main__":
    main()
