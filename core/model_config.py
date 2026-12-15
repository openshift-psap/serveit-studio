"""Read model metadata without executing repository-provided Python code."""

import json


def load_model_config(model_name, token=None):
    from huggingface_hub import hf_hub_download
    options = {'repo_id': model_name, 'filename': 'config.json'}
    if token:
        options['token'] = token
    path = hf_hub_download(**options)
    with open(path, encoding='utf-8') as source:
        config = json.load(source)
    if not isinstance(config, dict):
        raise ValueError('Model config.json must contain an object')
    return config
