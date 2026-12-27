"""Job-scoped Hugging Face token secrets.

A user-supplied HF token must never appear in the Job object itself — the
Job (and its pod spec) is readable by anyone with `get` on jobs in the
namespace (`kubectl get job -o yaml`, and the TTL controller keeps finished
Jobs around for hours). Stage the token in an Opaque Secret owned by the Job
instead; the TTL controller's cleanup of the finished Job cascade-deletes
this Secret via the ownerReference.

Applied with `kubectl apply` (not `create`) so pipeline retries — which
delete + re-apply the same-named Job — update the Secret in place.
"""
import json
import logging
import hashlib

from core.k8s_utils import KubectlRunner

logger = logging.getLogger(__name__)

_LABEL_TEMPORARY = 'serveit.io/temporary'


def _bounded_name(name, limit=63):
    if len(name) <= limit:
        return name
    digest = hashlib.sha1(name.encode()).hexdigest()[:8]
    return f'{name[:limit - 9]}-{digest}'


def stage_user_token_secret(namespace, job_name, hf_token):
    """Create/re-apply an Opaque Secret carrying hf_token for job_name.

    Returns (secret_name, error): secret_name is set and error is None on
    success; on failure secret_name is None and error is a short WHY string.
    (None, None) when no user token was supplied — callers render the
    cluster-level llm-d-hf-token fallback branch instead.
    """
    token = (hf_token or '').strip()
    if not token:
        return None, None
    secret_name = _bounded_name(f'hf-token-{job_name}')
    # stringData keeps the value out of base64 gymnastics; json.dumps produces
    # a YAML-safe double-quoted scalar for typical hub tokens.
    secret_yaml = (
        'apiVersion: v1\n'
        'kind: Secret\n'
        'metadata:\n'
        f'  name: {secret_name}\n'
        f'  namespace: {namespace}\n'
        '  labels:\n'
        '    app: llm-d\n'
        f'    {_LABEL_TEMPORARY}: "true"\n'
        f'    job-name: {job_name}\n'
        'type: Opaque\n'
        'stringData:\n'
        f'  HF_TOKEN: {json.dumps(token)}\n'
    )
    r = KubectlRunner(namespace=namespace).run(
        ['apply', '-f', '-'], input_data=secret_yaml, check=False, timeout=20)
    if r.returncode != 0:
        # Never echo the token — only the secret name and the API's reason.
        return None, f'could not stage the Hugging Face token Secret {secret_name}: {r.stderr.strip()[:150]}'
    return secret_name, None


def pin_user_token_secret(namespace, job_name, secret_name):
    """Best-effort ownerReference Job → Secret (GC with the TTL-cleaned Job).

    Call after the Job exists. Failures only cost the automatic cleanup —
    the Secret stays labelled serveit.io/temporary for manual/janitor reaping.
    """
    if not secret_name:
        return
    u = KubectlRunner(namespace=namespace).run(
        ['get', 'job', job_name, '-o', 'jsonpath={.metadata.uid}'], check=False, timeout=10)
    uid = (u.stdout or '').strip()
    if not uid:
        logger.warning('token secret %s not owner-referenced (job uid lookup failed)', secret_name)
        return
    patch = json.dumps({'metadata': {'ownerReferences': [{
        'apiVersion': 'batch/v1', 'kind': 'Job',
        'name': job_name, 'uid': uid,
        'controller': False, 'blockOwnerDeletion': False,
    }]}})
    r = KubectlRunner(namespace=namespace).run(
        ['patch', 'secret', secret_name, '-p', patch], check=False, timeout=10)
    if r.returncode != 0:
        logger.warning('token secret %s not owner-referenced: %s', secret_name, r.stderr.strip()[:150])
