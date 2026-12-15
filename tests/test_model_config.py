import json

import pytest

from core.model_config import load_model_config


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
