"""Read model metadata without executing repository-provided Python code."""

import json
import os


def validate_model_config(config):
    if not isinstance(config, dict) or not config:
        raise ValueError('Model config.json must contain a non-empty object')
    text = config.get('text_config') if isinstance(config.get('text_config'), dict) else config
    if not any(text.get(key) for key in ('model_type', 'architectures', 'hidden_size', 'num_hidden_layers')):
        raise ValueError('Model config.json lacks model architecture metadata')
    return config


def load_model_config(model_name, token=None):
    from huggingface_hub import hf_hub_download
    options = {'repo_id': model_name, 'filename': 'config.json'}
    token = token or os.environ.get('HF_TOKEN')
    if token:
        options['token'] = token
    path = hf_hub_download(**options)
    with open(path, encoding='utf-8') as source:
        config = json.load(source)
    return validate_model_config(config)


def load_for_optimizer(model_name, token=None, local_loader=None):
    """Load authenticated metadata, falling back only to the requested model's PVC."""
    try:
        return load_model_config(model_name, token=token), 'Hugging Face'
    except Exception as remote_error:
        if local_loader:
            try:
                local = local_loader()
                if local:
                    return validate_model_config(local), 'model PVC'
            except Exception:
                pass
        raise RuntimeError(
            f'Could not load verified model configuration for {model_name} '
            f'({type(remote_error).__name__}); provide an authorized Hugging Face token '
            'or stage the model config on the selected PVC. No deployment was started.'
        ) from remote_error
