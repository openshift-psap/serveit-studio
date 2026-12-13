"""Credentials do not escape configuration responses or run snapshots."""

import json

from core.config_redaction import redact_config
from core.optimizer.config import RecipeOptimizerConfig


def test_redaction_preserves_token_count_settings_and_safe_environment():
    source = {
        'hf_token': 'private-hf-token', 'kubeconfig': '/secret/config',
        'max_num_batched_tokens': 8192, 'speculative_num_tokens': 3,
        'nested': {'password': 'password-value', 'prefix_tokens': 200},
        'extra_env_vars': [{'name': 'API_KEY', 'value': 'private-key'},
                           {'name': 'VLLM_LOGGING_LEVEL', 'value': 'INFO'},
                           {'name': 'HF_TOKEN', 'value': 'private-hf-token'}],
    }
    result = redact_config(source)
    assert result['max_num_batched_tokens'] == 8192
    assert result['nested'] == {'prefix_tokens': 200}
    assert result['extra_env_vars'] == [{'name': 'VLLM_LOGGING_LEVEL', 'value': 'INFO'}]
    assert 'private' not in json.dumps(result)
    assert source['hf_token'] == 'private-hf-token'


def test_optimizer_snapshot_does_not_store_credentials():
    config = RecipeOptimizerConfig(model_name='test/model', namespace='test', isl=32, osl=16, qps=1,
                                   hf_token='private-hf-token',
                                   extra_env_vars=[{'name': 'API_KEY', 'value': 'private-key'}])
    assert 'private' not in json.dumps(config.to_dict())
    assert config.hf_token == 'private-hf-token'


def test_config_api_does_not_echo_credentials():
    from web.app_context import app, state
    import web.routes_api  # noqa: F401
    import web.realtime  # noqa: F401
    client = app.test_client()
    old = state['current_config']
    try:
        state['current_config'] = {}
        response = client.post('/api/config', json={'hf_token': 'private-hf-token',
            'extra_env_vars': [{'name': 'API_KEY', 'value': 'private-key'}],
            'max_num_batched_tokens': 8192})
        assert response.status_code == 200
        assert b'private-' not in response.data
        response = client.get('/api/config')
        assert b'private-' not in response.data
        assert response.get_json()['max_num_batched_tokens'] == 8192
    finally:
        state['current_config'] = old
