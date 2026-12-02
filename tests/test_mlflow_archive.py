import os
import tarfile

from core.mlflow_exporter import archive_test_artifacts


def test_archive_bundles_disk_and_db_artifacts(tmp_path):
    test_id = "step14-lora-agg-tp2-n20"
    d = tmp_path / test_id
    d.mkdir()
    (d / "guidellm-raw.json").write_text('{"ok": true}')
    (d / "run.log").write_text("log line")
    archive = archive_test_artifacts(
        test_id, 999, artifact_dir=str(tmp_path),
        manifests_yaml="kind: ConfigMap\n", guidellm_raw='{"raw": 1}')
    try:
        with tarfile.open(archive, "r:gz") as tar:
            names = tar.getnames()
        assert any(n.endswith("guidellm-raw.json") for n in names)
        assert any(n.endswith("run.log") for n in names)
        assert f"{test_id}/manifests.yaml" in names
        assert f"{test_id}/guidellm-result.json" in names
    finally:
        os.unlink(archive)


def test_archive_returns_none_without_artifacts(tmp_path):
    assert archive_test_artifacts("nothing-here", 999, artifact_dir=str(tmp_path)) is None
