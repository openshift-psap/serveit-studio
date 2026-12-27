"""/api/model-info failure classification — drives the gated-model console message."""

import pytest


@pytest.fixture
def routes_api(monkeypatch, tmp_path):
    # Importing web.routes_api builds the Flask app; keep all of its
    # /mnt/storage side effects inside tmp_path on this dev machine.
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'instance.db'))
    monkeypatch.setenv('OPTIMIZATION_OUTPUT_DIR', str(tmp_path / 'runs'))
    import web.routes_api as ra
    return ra


def test_not_accessible_names(routes_api):
    for name in ('GatedRepoError', 'RepositoryNotFoundError', 'RevisionNotFoundError',
                 'EntryNotFoundError', 'RepoNotFoundError', 'AccessDeniedError',
                 'AuthorizationError'):
        err = type(name, (Exception,), {})()
        assert routes_api._classify_model_info_error(err) == 'not_accessible', name


def test_transient_names(routes_api):
    for name in ('LocalEntryNotFoundError', 'OfflineModeIsEnabled', 'ConnectTimeout',
                 'ReadTimeout', 'ConnectError', 'ConnectionError', 'Timeout',
                 'HfHubHTTPError', 'HTTPError'):
        err = type(name, (Exception,), {})()
        assert routes_api._classify_model_info_error(err) == 'transient', name


def test_unknown_and_invalid_config(routes_api):
    assert routes_api._classify_model_info_error(ValueError('nope')) == 'invalid_config'
    assert routes_api._classify_model_info_error(KeyError('nope')) == 'unknown'
