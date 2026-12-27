"""Download-model fail-fast: a repo HF definitively can't serve must never
spawn download pods, and the job must print one actionable line instead of
a raw huggingface_hub traceback.

Pinned via source inspection — creating real pods or hitting the network
from the suite is off the table.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REALTIME = (ROOT / 'web' / 'realtime.py').read_text()
TEMPLATE = (ROOT / 'core' / 'templates' / 'prereq' /
            'model-download-job.yaml.j2').read_text()

NOT_ACCESSIBLE = {'GatedRepoError', 'RepositoryNotFoundError',
                  'RevisionNotFoundError', 'EntryNotFoundError',
                  'RepoNotFoundError', 'AccessDeniedError', 'AuthorizationError'}


def test_probe_runs_before_any_storage_or_job_work():
    i = REALTIME.index('def _download_model_now_inner')
    j = REALTIME.index('saved_cfg = _load_saved_config_from_db()', i)
    body = REALTIME[i:j]
    assert '_probe_hf_access(model, hf_token)' in body
    assert "'not_accessible'" in body
    assert '_emit_download_failure' in body


def test_probe_requires_every_usable_credential_to_agree():
    i = REALTIME.index('def _probe_hf_access')
    j = REALTIME.index('\ndef ', i + 1)
    body = REALTIME[i:j]
    # Cluster fallback token (the one the job retries with) is probed too …
    assert '_get_hf_token_fallback' in body
    # … and a transient answer on any path suppresses blocking entirely.
    assert "return 'unknown'" in body
    # The not-accessible name set is defined module-level and referenced here.
    assert '_HF_NOT_ACCESSIBLE' in body
    c0 = REALTIME.index('_HF_NOT_ACCESSIBLE = {')
    c1 = REALTIME.index('}', c0)
    const = REALTIME[c0:c1]
    for name in NOT_ACCESSIBLE:
        assert name in const


def test_job_template_prints_one_line_and_exits_3_for_not_accessible():
    for name in NOT_ACCESSIBLE:
        assert name in TEMPLATE
    assert TEMPLATE.count('sys.exit(3)') >= 2
    # The full traceback survives only for non-HF-classified errors.
    assert 'traceback.print_exc()' in TEMPLATE
    assert "Pick a different model" in TEMPLATE


def test_hard_refresh_resume_asks_server_before_relocking():
    js = (ROOT / 'web' / 'static' / 'js' / 'modules' / 'model-cache.js').read_text()
    rt = (ROOT / 'web' / 'realtime.py').read_text()
    api = (ROOT / 'web' / 'routes_api.py').read_text()
    # Server exposes the in-flight truth…
    assert "/api/model-download/status" in rt
    assert "model_download_status" in rt
    assert "model_download_in_flight" in api
    # …and the browser-proven /api/status carries it (proxy-safe path).
    assert "fetch('/api/status')" in js
    assert "st.model_download_in_flight === true" in js
    # No live download -> drop the stale resume record instead of re-locking.
    assert "localStorage.removeItem('serveit-model-download')" in js
