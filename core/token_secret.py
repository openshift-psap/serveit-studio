"""Job-scoped Hugging Face token secrets.

A user-supplied HF token must never appear in the Job object itself — the
Job (and its pod spec) is readable by anyone with `get` on jobs in the
namespace (`kubectl get job -o yaml`, and the TTL controller keeps finished
Jobs around for hours). Stage the token in an Opaque Secret owned by the Job
instead; the TTL controller's cleanup of the finished Job cascade-deletes
this Secret via the ownerReference.

Applied with `kubectl apply` (not `create`) so pipeline retries — which
delete + re-apply the same-named Job — update the Secret in place.

Lifecycle: the Secret is owner-referenced to the Job after apply (best
effort) so the TTL controller's Job cleanup cascade-deletes it. A crash
between stage and apply, or a failed apply, must not strand the Secret:
stage_user_token_secret synchronously deletes the Secret when its own
apply fails (the client can't tell whether the object landed), and
_render_download_job / the CLI delete it when the render raises. The
remaining delete sites on apply-failure paths log on failure. The residual
unavoidable window is a hard process death mid-staging; the
serveit.io/temporary label identifies such Secrets for manual reaping.
"""
import json
import logging

from core.k8s_utils import KubectlRunner

logger = logging.getLogger(__name__)

_LABEL_TEMPORARY = 'serveit.io/temporary'


from core.k8s_utils import bounded_name as _bounded_name  # noqa: F401 — kept as a local alias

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
    # Every interpolated scalar goes through json.dumps (JSON == YAML flow
    # style) so a hostile charset in namespace/job_name can't break out of
    # its mapping and inject a new field/kind into the applied manifest.
    secret_yaml = (
        'apiVersion: v1\n'
        'kind: Secret\n'
        'metadata:\n'
        f'  name: {json.dumps(secret_name)}\n'
        f'  namespace: {json.dumps(namespace)}\n'
        '  labels:\n'
        '    app: llm-d\n'
        f'    {_LABEL_TEMPORARY}: "true"\n'
        f'    job-name: {json.dumps(job_name)}\n'
        'type: Opaque\n'
        'stringData:\n'
        f'  HF_TOKEN: {json.dumps(token)}\n'
    )
    try:
        r = KubectlRunner(namespace=namespace).run(
            ['apply', '-f', '-'], input_data=secret_yaml, check=False, timeout=20)
    except Exception:
        # Runner/timeout/unknown — the server may still have committed the
        # object; delete unconditionally (ignore-not-found) and report the
        # generic WHY. The token is never echoed either way. The cleanup
        # delete is itself exception-proof so the (None, WHY) contract holds.
        try:
            _d = KubectlRunner(namespace=namespace).run(
                ['delete', 'secret', secret_name, '--ignore-not-found'], check=False, timeout=10)
            if _d.returncode != 0:
                logger.warning('could not delete staged token Secret %s after apply exception — delete it manually: %s',
                               secret_name, (_d.stderr or '').strip()[:150])
        except Exception as _de:
            logger.warning('could not delete staged token Secret %s after apply exception — delete it manually: %s',
                           secret_name, _de)
        return None, f'could not stage the Hugging Face token Secret {secret_name} — check that this namespace allows Secret creation'
    if r.returncode != 0:
        # kubectl failing client-side says nothing about whether the object
        # landed — delete unconditionally (ignore-not-found) so a partially
        # applied Secret can't strand a token-bearing object unowned.
        try:
            _d = KubectlRunner(namespace=namespace).run(
                ['delete', 'secret', secret_name, '--ignore-not-found'], check=False, timeout=10)
            if _d.returncode != 0:
                logger.warning('could not delete staged token Secret %s after failed apply — delete it manually: %s',
                               secret_name, (_d.stderr or '').strip()[:150])
        except Exception as _de:
            logger.warning('could not delete staged token Secret %s after failed apply — delete it manually: %s',
                           secret_name, _de)
        # Never echo the token — and never echo kubectl's stderr either: a
        # strict decoder may quote the offending field value back, which
        # would fan the token out on the failure path. The secret name is
        # enough to act on (check RBAC / quota for Secret creation).
        return None, f'could not stage the Hugging Face token Secret {secret_name} — check that this namespace allows Secret creation'
    return secret_name, None


def link_user_token_secret(namespace, job_name, secret_name):
    """Best-effort ownerReference Job → Secret (GC with the TTL-cleaned Job).

    Call after the Job exists. The get-uid→patch sequence can lose to a
    TTL-bound Job that vanished in between — failures only cost the
    automatic cleanup; the Secret stays labelled serveit.io/temporary for
    manual reaping. (The Job, and the pod running it, keep working either
    way — this only controls when the Secret disappears.)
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


def delete_user_token_secret(namespace, secret_name):
    """Delete a staged Secret — for the failure-before-pin paths (Job failed
    to apply, or a sibling fan-out was abandoned before it could link).
    Best effort: never raises, never echoes the token."""
    if not secret_name:
        return
    try:
        r = KubectlRunner(namespace=namespace).run(
            ['delete', 'secret', secret_name, '--ignore-not-found'], check=False, timeout=10)
    except Exception as e:
        logger.warning('could not delete staged token Secret %s — delete it manually: %s', secret_name, e)
        return
    if r.returncode != 0:
        logger.warning('could not delete staged token Secret %s — delete it manually: %s',
                       secret_name, r.stderr.strip()[:150])
