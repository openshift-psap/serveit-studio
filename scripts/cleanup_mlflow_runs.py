#!/usr/bin/env python3
"""Delete ServeIt MLflow runs (parents and their nested children).

Used before a clean re-export: the older per-test artifacts cannot be deleted
through this MLflow server's artifact API (405), so runs are removed and
re-created with one run-level archive each.
"""
import argparse, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.mlflow_exporter import _register_workspace_header  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tracking-uri", required=True)
    ap.add_argument("--username", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--experiment", default="serveit-studio")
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
    exp = client.get_experiment_by_name(a.experiment)
    if not exp:
        sys.exit("experiment not found")

    runs = []
    token = None
    while True:
        page = client.search_runs([exp.experiment_id], max_results=1000, page_token=token)
        runs.extend(page)
        token = getattr(page, "token", None)
        if not token or not page:
            break
    parents = [r for r in runs if "serveit.run_id" in r.data.tags]
    parent_ids = {r.info.run_id for r in parents}
    children = [r for r in runs if r.data.tags.get("mlflow.parentRunId") in parent_ids]
    print(f"parents={len(parents)} children={len(children)}")
    if a.dry_run:
        return
    n = 0
    for r in children + parents:
        try:
            client.delete_run(r.info.run_id); n += 1
        except Exception as e:
            print("failed", r.info.run_id, e)
    print(f"deleted {n}")


if __name__ == "__main__":
    main()
