"""Liveness probe for vLLM pods.

Shared by the runner's reuse paths and the EPP sweep's sibling-deployment
reuse logic. Ground truth is the vLLM container's own readiness status
(.status.containerStatuses[name=vllm].ready) — the exact signal the
deployment-ready wait itself uses. An in-pod HTTP probe answered /health
on port 8000, which the routing-proxy sidecar serves with 200 even when
the engine is dead — that recycled a crashed deployment into every sweep
variant (502's PD EPP sweep) and produced HTTP 503 cascades.
"""


def _vllm_ready_status(kubectl, namespace, pod_names, timeout=15):
    r = kubectl.run(
        ["get", "pods", "-n", namespace, "-l", "llm-d.ai/test-id",
         "-o", "jsonpath={range .items[*]}{.metadata.name}{'='}{.status.containerStatuses[?(@.name=='vllm')].ready}{'\\n'}{end}"],
        check=False, timeout=timeout)
    if r is None or r.returncode != 0:
        return None
    by_name = {}
    for line in (r.stdout or "").splitlines():
        if "=" in line:
            name, ready = line.rsplit("=", 1)
            by_name[name] = ready.strip().lower() == "true"
    return by_name


def probe_pod(kubectl, namespace, pod, timeout=45):
    status = _vllm_ready_status(kubectl, namespace, [pod], timeout=timeout)
    return bool(status) and status.get(pod) is True


def pods_serving(kubectl, namespace, pod_names, timeout=45):
    """True iff every pod's vLLM container reports ready."""
    wanted = [p for p in pod_names if p]
    if not wanted:
        return False
    status = _vllm_ready_status(kubectl, namespace, wanted, timeout=timeout)
    if status is None:
        return False
    return all(status.get(p) is True for p in wanted)
