import pytest
import requests

from core.mlflow_exporter import _get_or_create_experiment


def test_forbidden_experiment_does_not_trigger_create(monkeypatch):
    response = requests.Response()
    response.status_code = 403
    response.url = 'https://mlflow.example/api/2.0/mlflow/experiments/get-by-name'
    monkeypatch.setattr(requests, 'get', lambda *a, **k: response)
    calls = []
    monkeypatch.setattr(requests, 'post', lambda *a, **k: calls.append(a))
    with pytest.raises(requests.HTTPError):
        _get_or_create_experiment('https://mlflow.example', 'experiment', 'workspace', 'user', 'password', False)
    assert calls == []
