"""Liveness probe for vLLM pods.

Shared by the runner's reuse paths and the EPP sweep's sibling-deployment
reuse logic. The probe hits /health inside the pod directly — vLLM serves
200 on /health only once the server is up. (An older check grepped for the
"Application startup complete" startup log line, which scrolls out of the
log window on busy pods and wrongly condemned healthy deployments.)
"""

PROBE = (
    "import urllib.request\n"
    "ok = False\n"
    "for p in (8000, 8200):\n"
    "    try:\n"
    "        if urllib.request.urlopen(f'http://localhost:{p}/health', timeout=10).status == 200:\n"
    "            ok = True\n"
    "            break\n"
    "    except Exception:\n"
    "        pass\n"
    "raise SystemExit(0 if ok else 1)"
)


def probe_pod(kubectl, namespace, pod, timeout=45):
    r = kubectl.run(
        ["exec", pod, "-n", namespace, "-c", "vllm", "--",
         "python3", "-c", PROBE],
        check=False, timeout=timeout)
    return bool(r) and r.returncode == 0


def pods_serving(kubectl, namespace, pod_names, timeout=45):
    """True iff every pod answers /health. Anything not serving → False."""
    names = [p for p in pod_names if p]
    if not names:
        return False
    for pod in names:
        if not probe_pod(kubectl, namespace, pod, timeout=timeout):
            return False
    return True
