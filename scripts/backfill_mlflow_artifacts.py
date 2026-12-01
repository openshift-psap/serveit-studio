#!/usr/bin/env python3
"""Attach per-test artifacts to existing MLflow runs (no new runs created).

Defaults to artifacts stored in the database (manifests + guidellm raw JSON).
Use --disk to also upload the test-artifact directories (can be gigabytes).

Matches MLflow runs by tag serveit.run_id.
"""
import argparse, json, os, sqlite3, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.mlflow_exporter import _register_workspace_header  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/mnt/storage/serveit.db")
    ap.add_argument("--tracking-uri", required=True)
    ap.add_argument("--username", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--experiment-name", default="serveit-studio")
    ap.add_argument("--ids", default=None)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--disk", action="store_true", help="also upload test-artifacts directories")
    ap.add_argument("--artifact-dir", default="/mnt/storage/test-artifacts")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    os.environ["MLFLOW_TRACKING_USERNAME"] = a.username
    os.environ["MLFLOW_TRACKING_PASSWORD"] = a.password
    os.environ["MLFLOW_TRACKING_INSECURE_TLS"] = "true"
    _register_workspace_header(a.username)

    import mlflow
    from mlflow.tracking import MlflowClient
    mlflow.set_tracking_uri(a.tracking_uri)
    client = MlflowClient()
    exp = client.get_experiment_by_name(a.experiment_name)
    if not exp:
        sys.exit(f"experiment not found: {a.experiment_name}")

    conn = sqlite3.connect(a.db); conn.row_factory = sqlite3.Row
    q = """SELECT id FROM optimization_runs
           WHERE EXISTS (SELECT 1 FROM test_configurations t
                         WHERE t.run_id=optimization_runs.id AND t.status IN ('completed','passed'))
           ORDER BY id"""
    ids = [r[0] for r in conn.execute(q).fetchall()]
    if a.ids:
        want = {int(x) for x in a.ids.split(",")}
        ids = [i for i in ids if i in want]
    if a.limit:
        ids = ids[:a.limit]

    uploaded = 0; skipped = 0
    for rid in ids:
        runs = client.search_runs([exp.experiment_id], filter_string=f"tags.serveit.run_id = '{rid}'",
                                  max_results=1)
        if not runs:
            skipped += 1
            continue
        mlrun = runs[0].info.run_id
        rows = conn.execute("SELECT * FROM test_configurations WHERE run_id=? AND status IN ('completed','passed')",
                            (rid,)).fetchall()
        for t in rows:
            name = t["config_name"]
            if t["manifests_yaml"]:
                if not a.dry_run:
                    client.log_text(mlrun, t["manifests_yaml"], f"manifests/{name}.yaml")
                uploaded += 1
            if t["guidellm_raw_json"]:
                if not a.dry_run:
                    client.log_text(mlrun, t["guidellm_raw_json"], f"guidellm/{name}.json")
                uploaded += 1
            if a.disk:
                d = os.path.join(a.artifact_dir, name)
                if os.path.isdir(d):
                    if not a.dry_run:
                        client.log_artifacts(mlrun, d, artifact_path="test-artifacts")
                    uploaded += 1
    print(json.dumps({"runs": len(ids), "skipped_no_mlflow": skipped,
                      "artifacts": uploaded, "dry_run": a.dry_run}))


if __name__ == "__main__":
    main()
