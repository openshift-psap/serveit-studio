import os
import tarfile

from core.mlflow_exporter import archive_run_artifacts


def test_run_archive_bundles_all_tests(tmp_path):
    t1, t2 = "step14-lora-agg-tp2-n20", "step14-lora-agg-tp2-n40"
    for tid in (t1, t2):
        d = tmp_path / tid
        d.mkdir()
        (d / "run.log").write_text("log")
    tests = [
        {"config_name": t1, "manifests_yaml": "kind: ConfigMap\n", "guidellm_raw_json": '{"a":1}'},
        {"config_name": t2, "manifests_yaml": "kind: ConfigMap\n", "guidellm_raw_json": None},
    ]
    archive = archive_run_artifacts(999, tests, artifact_dir=str(tmp_path), include_disk=True)
    try:
        with tarfile.open(archive, "r:gz") as tar:
            names = tar.getnames()
        assert "tests.csv" in names
        assert f"tests/{t1}/manifests.yaml" in names
        assert f"tests/{t1}/guidellm-result.json" in names
        assert any(n.startswith(f"tests/{t1}/files") for n in names)
        assert any(n.startswith(f"tests/{t2}/files") for n in names)
    finally:
        os.unlink(archive)
        os.rmdir(os.path.dirname(archive))


def test_run_archive_returns_none_without_tests(tmp_path):
    assert archive_run_artifacts(999, [], artifact_dir=str(tmp_path)) is None
