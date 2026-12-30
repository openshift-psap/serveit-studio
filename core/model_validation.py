"""Strict validation for HuggingFace model names before they reach shell
commands, curl payloads, vLLM CLI args, or YAML manifests.

Model names look like "Qwen/Qwen2.5-72B-Instruct" — a `org/name` pair (or a
bare name) with alphanumerics, dots, underscores and dashes. Anything else —
quotes, whitespace, semicolons, dollar signs, backticks, newlines — is a
shell-injection or YAML-injection vector when the value is interpolated into
commands or manifests, so we reject rather than escape.

Use `require_model_name(value, kind=...)` at every boundary where the value
transitions from user/API input into a command line, manifest, or payload.
"""

import re

# Segments separated by a single forward slash (e.g. "org/model"). Each
# segment: alphanumerics, dot, underscore, dash; no leading/trailing dots.
_SEGMENT = r'[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9_-])?'
_MODEL_RE = re.compile(r'^' + _SEGMENT + r'(/' + _SEGMENT + r')*$')

MAX_MODEL_NAME_LEN = 256


def is_valid_model_name(value):
    """True if value is a safe HF-style model id (e.g. 'Qwen/Qwen2.5-7B-Instruct')."""
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value or len(value) > MAX_MODEL_NAME_LEN:
        return False
    if '..' in value or value.startswith('/') or value.endswith('/'):
        return False
    return bool(_MODEL_RE.match(value))


def require_model_name(value, kind='model_name'):
    """Return the stripped model name if safe, else raise ValueError."""
    if not is_valid_model_name(value):
        raise ValueError(f'invalid {kind}: {value!r} '
                         f'(expected HF-style id like "org/model-name"; '
                         f'allowed: letters, digits, / . _ -)')
    return value.strip()
