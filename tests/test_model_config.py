import json

import pytest

from core.model_config import load_for_optimizer, load_model_config


def test_model_metadata_reads_json_without_importing_remote_code(monkeypatch, tmp_path):
    import huggingface_hub
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'model_type': 'custom', 'auto_map': {'AutoConfig': 'remote.Config'}, 'hidden_size': 64}))
    calls = []
    monkeypatch.setattr(huggingface_hub, 'hf_hub_download', lambda **kw: calls.append(kw) or str(path))
    result = load_model_config('org/model', token='test-token')
    assert result['hidden_size'] == 64
    assert calls == [{'repo_id': 'org/model', 'filename': 'config.json', 'token': 'test-token'}]
    path.write_text('[]')
    with pytest.raises(ValueError, match='object'):
        load_model_config('org/model')


def test_optimizer_fails_closed_when_remote_and_pvc_unavailable(monkeypatch):
    monkeypatch.setattr('core.model_config.load_model_config', lambda *a, **k: (_ for _ in ()).throw(PermissionError('401')))
    with pytest.raises(RuntimeError, match='No deployment was started'):
        load_for_optimizer('org/gated', local_loader=lambda: None)
    config, source = load_for_optimizer('org/gated', local_loader=lambda: {'model_type': 'llama'})
    assert config['model_type'] == 'llama'
    assert source == 'model PVC'
    with pytest.raises(RuntimeError, match='No deployment was started'):
        load_for_optimizer('org/gated', local_loader=lambda: {'not_model_metadata': True})


def test_model_token_can_be_supplied_by_environment(monkeypatch, tmp_path):
    import huggingface_hub
    path = tmp_path / 'config.json'
    path.write_text('{"model_type":"llama"}')
    calls = []
    monkeypatch.setenv('HF_TOKEN', 'environment-token')
    monkeypatch.setattr(huggingface_hub, 'hf_hub_download', lambda **kw: calls.append(kw) or str(path))
    load_model_config('org/model')
    assert calls[0]['token'] == 'environment-token'
