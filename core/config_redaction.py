"""Remove known credentials from configuration responses and run snapshots."""

import re


_SECRET_NAME = re.compile(
    r'(?:^|[_-])(?:hf[_-]?token|access[_-]?token|auth[_-]?token|bearer[_-]?token|'
    r'token|secret|password|passwd|credential|api[_-]?key|private[_-]?key)(?:$|[_-])',
    re.I,
)


def redact_config(value):
    """Return a copy without credential fields; preserve non-secret settings.

    Missing fields are omitted rather than replaced with a string that could be
    mistaken for a real token when a saved configuration is reapplied.
    """
    if isinstance(value, list):
        return [redact_config(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key == 'kubeconfig' or _SECRET_NAME.search(str(key)):
            continue
        if key == 'extra_env_vars' and isinstance(item, list):
            result[key] = [redact_config(env) for env in item
                           if isinstance(env, dict) and not _SECRET_NAME.search(str(env.get('name', '')))]
        else:
            result[key] = redact_config(item)
    return result
