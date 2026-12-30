"""Model staging for recipe-driven runs.

Why this exists: real-GPU pods run HF_HUB_OFFLINE=1 against the model cache,
and nothing in the job path ever fetched weights — submitting a job for an
unstaged model produced a LocalEntryNotFoundError crash-loop on GPUs that
were already allocated. This module is the ``model-download`` stage of a
recipe run: it ensures the requested model is present in the run's model
cache *before* any GPU workload is created, reusing the same download-job
machinery as the Step-3 UI flow.

Storage selection (from the recipe's ``recipe:`` block, i.e. the wizard
config):

- ``use_blis`` (simulator aisim/blis): skipped entirely — no weights involved.
- ``local_disk_path`` set: one privileged hostPath staging job per scanned
  GPU-ready node (``nodeSelector`` on ``kubernetes.io/hostname``), no PVC.
  The vLLM pods mount the same path on their own node, so every node that
  can run an inference pod stages the weights before the run starts.
- ``per_node_storage``: the per-node PVC list is derived automatically
  (never hand-listed): a stated ``storage_class`` covers every node
  (suffix from the node name), otherwise ``nfs-<suffix>`` classes are
  matched to node names, otherwise the first RWX distributed-filesystem
  class with node-derived suffixes — the same algorithm as the UI's
  per-node detection and prereq_manager._ensure_per_node_pvcs. An
  explicit ``node_nfs_pvcs`` list, when present, wins over derivation.
  Missing per-node PVCs are created and awaited Bound before jobs are
  applied. The shared results PVC (``pvc_name``, default ``serveit-cache``)
  is ensured too. Derivation failing → loud warning + shared-PVC fallback
  (the UI's behavior).
- Otherwise: shared PVC (``pvc_name``, default ``serveit-cache``). A Bound PVC
  is used as-is; a missing PVC is created when ``storage_class`` is declared
  (e.g. ``nfs-rwx``); a Pending/Failed PVC fails the stage with the WHY
  instead of queueing a job that can never run.

NFS jobs render ``securityContext.runAsUser`` pinned to the namespace's
OpenShift uid-range start (read from the namespace annotation) and, by
default, a supplemental group for the export tree's gid (group-writable
server-side) so huggingface_hub's ``.locks/<repo>`` mkdir succeeds without
any server-side chown — set DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS='' to disable,
or a comma-separated gid list to override. See
docs/nfs-model-cache-ownership.md. The job image defaults to this repo's
workload image (python3.11 + huggingface_hub, known-good on tenant clusters);
override with DOWNLOAD_JOB_IMAGE.

On failure the run aborts at stage ``model-download`` with a short WHY — no
inference pods are created. Success is idempotent: an already-staged model
makes snapshot_download a fast no-op.
"""

import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from core.k8s_utils import KubectlRunner, bounded_name
from core.token_secret import (
    stage_user_token_secret, link_user_token_secret, delete_user_token_secret,
)

logger = logging.getLogger(__name__)

_MODEL_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}$')
_HF_TOKEN_RE = re.compile(r'hf_[A-Za-z0-9]{8,}')
_NODE_NAME_RE = re.compile(r'^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$')

# Poll cadence and ceiling — mirrors the UI watchdog (~6h). Tests monkeypatch these.
POLL_SECONDS = 10
WAIT_TIMEOUT_SECONDS = 6 * 3600
PVC_BOUND_TIMEOUT_SECONDS = 180
PVC_BOUND_POLL_SECONDS = 3

# gid that owns the Fire Athena NFS export trees (group-writable, server-side).
# A job uid outside that group cannot create the huggingface_hub `.locks/<repo>`
# dir — observed live (run #504 backoffLimitExceeded in ~50s, .locks drwxrwsr-x
# root:1001020000). Overridable via DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS
# (comma-separated gids, '' disables — clusters whose SCC rejects gids outside
# the namespace uid range).
_DEFAULT_SUPPLEMENTAL_GROUPS = '1001020000'


def _supplemental_groups() -> List[int]:
    raw = os.environ.get('DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS', _DEFAULT_SUPPLEMENTAL_GROUPS)
    groups: List[int] = []
    for part in str(raw).split(','):
        part = part.strip()
        if not part:
            continue
        try:
            gid = int(part)
        except ValueError:
            logger.warning('Ignoring unparsable gid %r in DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS', part)
            continue
        if gid < 0 or gid > 2**31 - 1:
            logger.warning('Ignoring out-of-range gid %d in DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS', gid)
            continue
        groups.append(gid)
    return groups


def _redact(text: str) -> str:
    return _HF_TOKEN_RE.sub('hf_[redacted]', text or '')


def _normalize_size(value, default='256') -> str:
    size = str(value or default).replace('Gi', '').replace('gi', '').strip()
    if not size.isdigit():
        logger.warning('Unparsable PVC size %r — defaulting to %sGi', value, default)
        return default
    return size


def _short(kc: KubectlRunner, args: List[str], timeout: int = 10) -> str:
    r = kc.run(args, check=False, timeout=timeout)
    return (r.stdout or '').strip() if r.returncode == 0 else ''


def _namespace_uid_range_start(kc: KubectlRunner) -> Optional[int]:
    """OpenShift uid-range start of the workload namespace.

    Pinning the download job to a fixed uid lets the NFS admin chown the
    export tree once and be done — OCP otherwise assigns a random uid per
    pod, which the server-side squash makes unwinnable for the job.
    None when the annotation is missing/unparsable (job renders without a
    pod securityContext then, i.e. today's behavior)."""
    import json as _json
    ns = getattr(kc, 'namespace', None)
    if not ns:
        return None
    r = kc.run(['get', 'namespace', ns, '-o', 'json'], check=False, timeout=15)
    if r.returncode != 0:
        logger.warning('could not read namespace %s for its uid range (rc=%s)', ns, r.returncode)
        return None
    try:
        annotations = (_json.loads(r.stdout or '{}').get('metadata') or {}).get('annotations') or {}
        raw = annotations.get('openshift.io/sa.scc.uid-range', '')
        return int(str(raw).split('/', 1)[0])
    except Exception:
        logger.warning('could not parse uid-range annotation of namespace %s', ns)
        return None


def download_job_pin(kc: KubectlRunner) -> Dict[str, Any]:
    """Render-kwarg pin for NFS download jobs: fix the pod to the namespace's
    uid-range start and grant the export tree's gid as a supplemental group.

    Without this, the SCC assigns a random per-pod uid and the NFS export is
    not writable by it (the huggingface_hub .locks mkdir dies with EACCES).
    Callers rendering local-disk (privileged uid-0 hostPath) jobs must NOT
    pin — they pass local_disk_path and no run_as_uid.

    Returns {} when the namespace uid range cannot be read — the job then
    renders without a pod securityContext (pre-pin behavior, caller should
    warn)."""
    pin: Dict[str, Any] = {}
    uid = _namespace_uid_range_start(kc)
    if not uid:
        return pin
    pin['run_as_uid'] = uid
    supp = _supplemental_groups()
    if supp:
        pin['run_as_supplemental_groups'] = supp
    return pin


RWX_PROVISIONERS = ('cephfs', 'nfs', 'efs', 'azurefile', 'filestore')
_NODE_LOCAL_PROVISIONERS = ('topolvm.io', 'rancher.io/local-path',
                            'kubernetes.io/no-provisioner',
                            'ebs.csi', 'disk.csi', 'vpc.block',
                            'pd.csi', 'cinder.csi', 'rbd.csi')


def node_suffix(node: str) -> str:
    """Node-name suffix used for per-node PVCs (worker-gpu-h200-66lrw -> 66lrw)."""
    return node.split('.')[0].split('-')[-1]


def find_rwx_class(kc: KubectlRunner, suffix: Optional[str] = None,
                   node_suffixes=()) -> Optional[str]:
    """Resolve the storage class to back per-node PVCs from the live cluster.

    Per-node PVCs must be multi-attach (RWX-capable) because every pod mounts
    all of them — node-local block classes are never eligible.

    Resolution order:
      1. exact purpose-built ``nfs-<suffix>`` class (when suffix is given),
      2. the first shared ``nfs-*`` class (sorted — 'rwx'-style names are the
         shared case). Classes named ``nfs-<other-node-suffix>`` are dedicated
         to that node and are never reused for a different node.
      3. the first RWX distributed-filesystem class by provisioner substring.

    ``node_suffixes`` — suffixes of every GPU node in play; their dedicated
    classes are excluded from the shared fallback when resolving for another
    node. Returns None when nothing suitable exists — callers must fail closed.
    """
    import json as _json
    r = kc.run(['get', 'sc', '-o', 'json'], check=False, timeout=15)
    if r.returncode != 0:
        return None
    try:
        items = (_json.loads(r.stdout or '{}') or {}).get('items') or []
    except ValueError:
        return None
    names = [((it.get('metadata') or {}).get('name') or '',
              (it.get('provisioner') or ''))
             for it in items]
    all_names = sorted(n for n, _ in names if n)
    nfs = [n for n in all_names if n.startswith('nfs-') and n != 'nfs']
    if suffix:
        exact = f'nfs-{suffix}'
        if exact in nfs:
            return exact
    # Other nodes' dedicated classes are not a shared pool.
    taken = {f'nfs-{s}' for s in node_suffixes if s and s != suffix}
    for n in nfs:
        if n not in taken:
            return n
    for n, prov in names:
        if n in taken:
            continue
        if any(p in (prov or '').lower() for p in RWX_PROVISIONERS):
            return n
    return None


def sc_exists(kc: KubectlRunner, storage_class: Optional[str]) -> bool:
    """True when the storage class exists on the cluster."""
    if not storage_class:
        return False
    r = kc.run(['get', 'sc', storage_class, '-o', 'name'], check=False, timeout=10)
    return r.returncode == 0


def is_node_local_class(kc: KubectlRunner, storage_class: Optional[str]) -> Optional[str]:
    """Node-local (RWO-only, node-pinned) provisioner for the class, else None.

    Per-node PVCs must be multi-attach RWX — a pod on node A cannot attach
    node B's local block volume, so such classes are never eligible. Unknown
    provisioners return None (treated as unknown, not as node-local).
    """
    if not storage_class:
        return None
    provisioner = _short(kc, ['get', 'sc', storage_class,
                              '-o', 'jsonpath={.provisioner}']).lower()
    if not provisioner:
        return None
    for p in _NODE_LOCAL_PROVISIONERS:
        if p in provisioner:
            return provisioner
    return None


def _derive_per_node_pvcs(kc: KubectlRunner, gpu_nodes: Optional[List[str]],
                          stated_storage_class: str, log: Callable[[str], None]) -> List[Dict[str, str]]:
    """Derive the per-node model-cache PVC list server-side — the same algorithm
    as the UI's node_nfs_classes detection and prereq_manager._ensure_per_node_pvcs.

    A user states ``per_node_storage: true`` (and optionally ``storage_class``);
    the PVCs are never hand-listed. Order of resolution:

    1. GPU node names from the cluster scan (DNS-validated); if the scan gave
       us none, ``kubectl get nodes -l nvidia.com/gpu.present=true``.
    2. A stated ``storage_class`` is used for every node (a shared RWX class
       like ``nfs-rwx`` — suffix derived from the node name).
    3. Otherwise: ``nfs-<suffix>`` storage classes matched to node names by
       substring; unmatched nodes fall back to the first ``nfs-*`` class with
       node-derived suffixes (the ``nfs-rwx`` case — 'rwx' is the access
       mode, not a node descriptor).
    4. Otherwise: any RWX distributed-filesystem class (cephfs/nfs/efs/
       azurefile/filestore provisioner) with node-derived suffixes.
    5. Otherwise: ``[]`` — the caller falls back to the shared PVC (with a
       loud warning), matching the UI's shared-fallback behavior.
    """
    import json as _json

    nodes = [n for n in (gpu_nodes or []) if n and _NODE_NAME_RE.match(n)]
    if not nodes:
        r = kc.run(['get', 'nodes', '-l', 'nvidia.com/gpu.present=true',
                    '-o', 'jsonpath={range .items[*]}{.metadata.name}{"\\n"}{end}'],
                   check=False, timeout=15)
        if r.returncode == 0:
            nodes = [l.strip() for l in (r.stdout or '').splitlines()
                     if l.strip() and _NODE_NAME_RE.match(l.strip())]
    if not nodes:
        return []

    if stated_storage_class:
        return [{'suffix': node_suffix(n), 'pvc_name': f'model-cache-{node_suffix(n)}',
                 'storage_class': stated_storage_class,
                 'sc_name': stated_storage_class} for n in nodes]

    r = kc.run(['get', 'sc', '-o', 'json'], check=False, timeout=15)
    if r.returncode != 0:
        log('⚠️ Could not list storage classes — cannot derive per-node caches')
        return []
    try:
        items = (_json.loads(r.stdout or '{}').get('items')) or []
    except ValueError:
        return []
    classes = [((it.get('metadata') or {}).get('name') or '',
                (it.get('provisioner') or '')) for it in items]
    nfs = {name[4:]: name for name, _ in classes
           if name.startswith('nfs-') and name != 'nfs'}
    resolved: List[Dict[str, str]] = []
    unmatched = []
    matched_suffixes = set()
    for node in nodes:
        hit = next((sfx for sfx in sorted(nfs) if sfx in node), None)
        if hit:
            matched_suffixes.add(hit)
            resolved.append({'suffix': hit, 'pvc_name': f'model-cache-{hit}',
                             'storage_class': nfs[hit],
                             'sc_name': nfs[hit]})
        else:
            unmatched.append(node)
    if unmatched:
        # Shared pool: first an unmatched nfs-* class; else the first RWX
        # distributed-filesystem class. Classes dedicated to nodes matched in
        # this loop are never a shared pool.
        taken = {nfs[sfx] for sfx in matched_suffixes}
        shared = sorted(cls for sfx, cls in nfs.items() if sfx not in matched_suffixes)
        shared_sc = shared[0] if shared else next(
            (name for name, prov in sorted(classes, key=lambda kv: kv[0])
             if name not in taken
             and any(p in (prov or '').lower() for p in RWX_PROVISIONERS)),
            None)
        if shared_sc:
            for node in unmatched:
                s = node_suffix(node)
                resolved.append({'suffix': s, 'pvc_name': f'model-cache-{s}',
                                 'storage_class': shared_sc,
                                 'sc_name': shared_sc})
        # else: nothing resolves for these nodes — fail closed (caller falls
        # back to the shared PVC path with a loud warning).
    if len(resolved) != len(nodes):
        # All-or-nothing: pods mount every per-node PVC and select their own
        # by node name — a partial set leaves pods on unbacked nodes with no
        # model. Fall back to the shared PVC path instead.
        log('⚠️ Per-node cache could not be derived for every GPU node '
            f'({len(resolved)}/{len(nodes)} resolvable) — refusing a partial set; '
            'falling back to the shared cache')
        return []
    if resolved:
        log(f'📦 Derived {len(resolved)} per-node cache PVC(s) from the cluster '
            f'({", ".join(sorted({e["storage_class"] for e in resolved}))}) — no hand-listing needed')
    return resolved


def _detect_access_mode(kc: KubectlRunner, storage_class: Optional[str]) -> str:
    """RWO for local/block provisioners, RWX otherwise (NFS/shared filesystems)."""
    if not storage_class:
        return 'ReadWriteMany'
    rwo = ('topolvm.io', 'rancher.io/local-path', 'kubernetes.io/no-provisioner',
           'ebs.csi', 'disk.csi', 'vpc.block')
    provisioner = _short(kc, ['get', 'sc', storage_class,
                              '-o', 'jsonpath={.provisioner}'])
    for p in rwo:
        if p in provisioner:
            return 'ReadWriteOnce'
    return 'ReadWriteMany'


def _wait_pvc_bound(kc: KubectlRunner, name: str, timeout_s: int, poll_s: int) -> bool:
    for _ in range(max(1, int(timeout_s // poll_s))):
        if _short(kc, ['get', 'pvc', name, '-o', 'jsonpath={.status.phase}']) == 'Bound':
            return True
        time.sleep(poll_s)
    return False


def _ensure_pvc(kc: KubectlRunner, *, name: str, namespace: str, storage_class: Optional[str],
                pvc_size: Optional[str], test_id: str, model_name: str,
                log: Callable[[str], None]) -> Optional[str]:
    """Guarantee the PVC exists and is Bound. Returns a WHY string on failure."""
    r = kc.run(['get', 'pvc', name, '-o', 'jsonpath={.status.phase}'], check=False, timeout=15)
    phase = (r.stdout or '').strip() if r.returncode == 0 else ''
    if phase == 'Bound':
        scc = _short(kc, ['get', 'pvc', name, '-o', 'jsonpath={.spec.storageClassName}'])
        log(f'   ✓ PVC {name} already exists (Bound, class: {scc or "unknown"})')
        return None
    if phase:
        sc = _short(kc, ['get', 'pvc', name, '-o', 'jsonpath={.spec.storageClassName}'])
        return (f'PVC {name} exists but is {phase} (storage class: {sc or "unknown"}) — '
                f'it cannot hold the model until it is Bound; fix it or declare a different '
                f'pvc_name/storage_class in the recipe')
    if not storage_class:
        return (f'PVC {name} does not exist and the recipe declares no storage_class — '
                f'a PVC cannot be created without one (e.g. nfs-rwx)')
    if not sc_exists(kc, storage_class):
        return (f'storage class {storage_class} does not exist — cannot create PVC {name}; '
                f'check the storage class configuration and ask your admin to create it')
    from core.template_manager import TemplateManager
    size = _normalize_size(pvc_size)
    pvc_yaml = TemplateManager().render_template(
        'prereq/model-cache-pvc.yaml.j2',
        pvc_name=name, namespace=namespace, test_id=test_id,
        model_name=model_name, storage_class=storage_class,
        storage_size=size, pvc_access_mode=_detect_access_mode(kc, storage_class))
    r = kc.run(['apply', '-f', '-'], input_data=pvc_yaml, check=False, timeout=60)
    if r.returncode != 0:
        return f'could not create PVC {name}: {_redact((r.stderr or "").strip())[:200]}'
    log(f'   ✅ Applied PVC {name} ({size}Gi, class: {storage_class}) — waiting for Bound…')
    if not _wait_pvc_bound(kc, name, PVC_BOUND_TIMEOUT_SECONDS, PVC_BOUND_POLL_SECONDS):
        return (f'PVC {name} did not become Bound within {PVC_BOUND_TIMEOUT_SECONDS}s — '
                f'download jobs would sit Pending; check the storage class / provisioner')
    log(f'   ✅ PVC {name} is Bound')
    return None


def _apply_download_job(kc: KubectlRunner, *, tm, namespace: str, test_id: str,
                        model_name: str, job_name: str, hf_token: Optional[str],
                        render_kwargs: Dict[str, Any],
                        log: Callable[[str], None]) -> Dict[str, Any]:
    """Render + apply one download job. Returns {'job': name, 'secret': name|None} or
    {'error': WHY}."""
    secret_name, tok_err = stage_user_token_secret(namespace, job_name, hf_token)
    if tok_err:
        return {'error': tok_err}
    image_override = os.environ.get('DOWNLOAD_JOB_IMAGE')
    if image_override:
        render_kwargs = {**render_kwargs, 'image': image_override}
    try:
        job_yaml = tm.render_template(
            'prereq/model-download-job.yaml.j2',
            job_name=job_name, namespace=namespace, test_id=test_id,
            model_name=model_name, hf_token_secret=secret_name,
            tolerate_all_taints=os.environ.get('DOWNLOAD_TOLERATE_ALL_TAINTS', '').lower() in ('1', 'true', 'yes'),
            **render_kwargs)
    except Exception as exc:
        delete_user_token_secret(namespace, secret_name)
        return {'error': f'could not render the download job: {_redact(str(exc))[:150]}'}
    kc.run(['delete', 'job', job_name, '--ignore-not-found'], check=False, timeout=15)
    r = kc.run(['apply', '-f', '-'], input_data=job_yaml, check=False, timeout=30)
    if r.returncode != 0:
        delete_user_token_secret(namespace, secret_name)
        return {'error': f'download job failed to apply: {_redact((r.stderr or "").strip())[:200]}'}
    link_user_token_secret(namespace, job_name, secret_name)
    log(f'   🚀 Model download job started: {job_name}')
    return {'job': job_name, 'secret': secret_name}


def _job_terminal_state(kc: KubectlRunner, job_name: str) -> str:
    out = _short(kc, ['get', 'job', job_name,
                      '-o', 'jsonpath={.status.succeeded},{.status.failed}'])
    parts = out.split(',') if out else []
    succeeded = parts[0] if parts else ''
    failed = parts[1] if len(parts) > 1 else ''
    try:
        failed_n = int(failed) if failed not in ('', 'None') else 0
    except ValueError:
        failed_n = 0
    if succeeded == '1':
        return 'succeeded'
    if failed_n > 0:
        return 'failed'
    return 'running'


def _log_tail(kc: KubectlRunner, job_name: str, lines: int = 12) -> str:
    r = kc.run(['logs', f'job/{job_name}', f'--tail={lines}'], check=False, timeout=45)
    if r.returncode != 0:
        err = _redact((r.stderr or '').strip())[:120] or 'unknown error'
        return f'pod logs unavailable ({err})'
    text = _redact((r.stdout or '').strip())
    tail = [l for l in text.splitlines() if l.strip()][-4:]
    return ' | '.join(tail) if tail else 'pod logs unavailable (empty)'


def _job_condition_tail(kc: KubectlRunner, job_name: str) -> str:
    """The job object survives its pods (TTL ~3h) — its terminal condition is
    the one WHY signal that is always retrievable while the job exists."""
    out = _short(kc, ['get', 'job', job_name,
                      '-o', 'jsonpath={.status.conditions[-1:].message}'])
    return out or 'no terminal condition recorded'


def ensure_model_staged(*, config, log: Callable[[str], None] = logger.info,
                        stop_check: Optional[Callable[[], bool]] = None,
                        db_path: Optional[str] = None,
                        run_id: Optional[int] = None,
                        gpu_nodes: Optional[List[str]] = None) -> Dict[str, Any]:
    """Ensure the model in ``config`` is present in the run's model cache.

    Returns a dict with status ``skipped`` (BLIS), ``ok``, ``stopped`` or
    ``failed``. On ``failed`` no inference workload should be created; the
    caller is responsible for marking the run failed at stage
    ``model-download``.
    """
    model = getattr(config, 'model_name', None) or ''
    if getattr(config, 'use_blis', False):
        log('🧮 Simulator run (aisim/blis) — skipping model staging')
        return {'status': 'skipped', 'stage': 'model-download', 'reason': 'simulator'}
    if not _MODEL_ID_RE.match(model):
        return {'status': 'failed', 'stage': 'model-download',
                'error': f'unsafe or missing model id {model!r} — refusing to stage'}

    namespace = getattr(config, 'namespace', None) or 'default'
    kubeconfig = getattr(config, 'kubeconfig', None)
    kc = KubectlRunner(kubeconfig=kubeconfig, namespace=namespace)

    from core.template_manager import TemplateManager
    tm = TemplateManager()

    storage_class = getattr(config, 'storage_class', None) or ''
    pvc_size = getattr(config, 'pvc_size', None)
    pvc_name = getattr(config, 'pvc_name', None) or 'serveit-cache'
    local_disk_path = getattr(config, 'local_disk_path', None) or None
    per_node = bool(getattr(config, 'per_node_storage', False))
    node_pvcs = getattr(config, 'node_nfs_pvcs', None) or []
    hf_token = getattr(config, 'hf_token', None) or None
    if not hf_token:
        log('   No user HF token on the recipe — using the cluster llm-d-hf-token fallback')

    lora_n = int(getattr(config, 'lora_num_adapters', 0) or 0)
    lora_args = {
        'lora_generate_adapters': bool(getattr(config, 'lora_enabled', False)) and lora_n > 0,
        'lora_num_adapters': lora_n,
        'lora_rank': int(getattr(config, 'lora_max_rank', 16) or 16),
    }

    run_tag = f'run{run_id}' if run_id else datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    test_id = f'model-stage-{run_tag}'
    jobs: List[str] = []

    # NFS jobs get a fixed uid so the export can be chowned once server-side.
    # The local-disk jobs run as uid 0 (privileged SA, hostPath) — no pin.
    pin: Dict[str, Any] = {}
    if not local_disk_path:
        pin = download_job_pin(kc)
        if pin:
            log(f'🔒 Pinning the download job(s) to uid {pin["run_as_uid"]} (namespace uid-range start) — '
                f'the NFS export must be chowned to this uid once (docs/nfs-model-cache-ownership.md)')
            if pin.get('run_as_supplemental_groups'):
                log(f'🔐 Adding supplemental group(s) {pin["run_as_supplemental_groups"]} — the export tree is group-writable server-side; '
                    f'the pinned uid is not in that group otherwise (huggingface_hub dies on .locks mkdir)')
        else:
            log('⚠️ Could not read the namespace uid-range annotation — the job renders '
                'without a pod uid (OCP assigns a random one; the NFS export must then be world-writable)')

    _set_notes(db_path, run_id, f'Staging model {model}…')

    # ---- storage selection -------------------------------------------------
    targets: List[Dict[str, Any]] = []  # (job_name, render_kwargs, pvc_desc)
    try:
        if local_disk_path:
            nodes = [n for n in (gpu_nodes or []) if n and _NODE_NAME_RE.match(n)]
            if nodes:
                log(f'💽 Staging {model} via local-disk path {local_disk_path} on {len(nodes)} GPU node(s): {", ".join(nodes)}')
            else:
                log(f'💽 Staging {model} via local-disk path {local_disk_path} — GPU node list unavailable; '
                    f'one unpinned job (weights will only exist where it lands)')
            for i, node in enumerate(nodes or [None]):
                name = bounded_name(f'model-download-local-{run_tag}-{i}' if node else f'model-download-local-{run_tag}')
                kw: Dict[str, Any] = {'local_disk_path': local_disk_path}
                if node:
                    kw['target_node'] = node
                targets.append((name, kw, f'local disk {node}' if node else 'local disk'))
        elif per_node:
            entries = [e for e in node_pvcs if isinstance(e, dict) and e.get('pvc_name')]
            if node_pvcs and not entries:
                return _fail('per-node NFS entry missing pvc_name in node_nfs_pvcs — cannot stage',
                             db_path, run_id, jobs)
            if not entries:
                entries = _derive_per_node_pvcs(kc, gpu_nodes, storage_class, log)
            if not entries:
                log('⚠️ Per-node storage requested but no per-node cache could be derived '
                    f'(no usable storage class) — staging into shared PVC {pvc_name} instead')
                err = _ensure_pvc(kc, name=pvc_name, namespace=namespace,
                                  storage_class=storage_class or None, pvc_size=pvc_size,
                                  test_id=test_id, model_name=model, log=log)
                if err:
                    return _fail(err, db_path, run_id, jobs)
                targets.append((bounded_name(f'model-download-shared-{run_tag}'),
                                {'pvc_name': pvc_name, **pin}, pvc_name))
            else:
                log(f'💽 Staging {model} into {len(entries)} per-node cache PVC(s)')
                for entry in entries:
                    name = entry.get('pvc_name')
                    suffix = entry.get('suffix')
                    if not name or not suffix:
                        return _fail('per-node entry missing suffix/pvc_name — cannot stage',
                                     db_path, run_id, jobs)
                    sc = (entry.get('sc_name') or entry.get('storage_class') or storage_class
                          or find_rwx_class(kc, suffix,
                                            [e.get('suffix') for e in entries]))
                    if not sc:
                        return _fail(f'no RWX-capable storage class for the per-node cache on '
                                     f'node suffix {suffix} — create an nfs-<suffix> or shared RWX '
                                     f'class, or stage into the shared PVC instead',
                                     db_path, run_id, jobs)
                    local_prov = is_node_local_class(kc, sc)
                    if local_prov:
                        return _fail(f'storage class {sc} is node-local ({local_prov}) — the per-node '
                                     f'cache requires multi-attach RWX storage; fix the per-node storage class',
                                     db_path, run_id, jobs)
                    err = _ensure_pvc(kc, name=name, namespace=namespace,
                                      storage_class=sc,
                                      pvc_size=pvc_size,
                                      test_id=test_id, model_name=model, log=log)
                    if err:
                        return _fail(err, db_path, run_id, jobs)
                    targets.append((bounded_name(f'model-download-{suffix}-{run_tag}'),
                                    {'pvc_name': name, **pin}, name))
            if entries:
                # Benchmark results live on the shared PVC — make sure it exists too.
                err = _ensure_pvc(kc, name=pvc_name, namespace=namespace,
                                  storage_class=storage_class or None, pvc_size=pvc_size,
                                  test_id=test_id, model_name=model, log=log)
                if err:
                    return _fail(err, db_path, run_id, jobs)
        else:
            log(f'💽 Staging {model} into shared PVC {pvc_name} ({storage_class or "class unknown"})')
            err = _ensure_pvc(kc, name=pvc_name, namespace=namespace,
                              storage_class=storage_class or None, pvc_size=pvc_size,
                              test_id=test_id, model_name=model, log=log)
            if err:
                return _fail(err, db_path, run_id, jobs)
            targets.append((bounded_name(f'model-download-shared-{run_tag}'),
                            {'pvc_name': pvc_name, **pin}, pvc_name))
    except Exception as exc:
        logger.exception('model staging: storage selection failed')
        return _fail(f'storage preparation crashed: {_redact(str(exc))[:200]}',
                     db_path, run_id, jobs)

    # ---- apply download jobs ------------------------------------------------
    for job_name, render_kwargs, _pvc_desc in targets:
        out = _apply_download_job(kc, tm=tm, namespace=namespace, test_id=test_id,
                                  model_name=model, job_name=job_name,
                                  hf_token=hf_token,
                                  render_kwargs={**render_kwargs, **lora_args},
                                  log=log)
        if out.get('error'):
            # Earlier-applied jobs keep running harmlessly; TTL reaps them.
            return _fail(out['error'], db_path, run_id, jobs)
        jobs.append(out['job'])

    # ---- wait for completion -------------------------------------------------
    log(f'⏳ Waiting for {len(jobs)} download job(s) to finish (up to '
        f'{WAIT_TIMEOUT_SECONDS // 3600}h; the model may already be staged — '
        f'snapshot_download no-ops in that case)…')
    deadline = time.time() + WAIT_TIMEOUT_SECONDS
    pending = list(jobs)
    while pending and time.time() < deadline:
        if stop_check and stop_check():
            log('⏹️ Stop requested — deleting the staging job(s)')
            for j in jobs:
                kc.run(['delete', 'job', j, '--ignore-not-found'], check=False, timeout=15)
            _set_notes(db_path, run_id, 'stopped during model staging')
            return {'status': 'stopped', 'stage': 'model-download', 'jobs': jobs}
        still = []
        for j in pending:
            state = _job_terminal_state(kc, j)
            if state == 'succeeded':
                log(f'   ✅ Download job {j} completed')
            elif state == 'failed':
                tail = _log_tail(kc, j)
                condition = _job_condition_tail(kc, j)
                return _fail(f'download job {j} failed ({condition}) — {tail}',
                             db_path, run_id, jobs)
            else:
                still.append(j)
        pending = still
        if pending:
            time.sleep(POLL_SECONDS)

    if pending:
        return _fail(f'timed out waiting for download job(s): {", ".join(pending)}',
                     db_path, run_id, jobs)
    log(f'✅ Model {model} is staged')
    _set_notes(db_path, run_id, f'model {model} staged')
    return {'status': 'ok', 'stage': 'model-download', 'jobs': jobs}


def _fail(error: str, db_path: Optional[str], run_id: Optional[int],
          jobs: List[str]) -> Dict[str, Any]:
    logger.error('model staging failed: %s', error)
    _set_notes(db_path, run_id, f'model-download failed: {error}')
    return {'status': 'failed', 'stage': 'model-download',
            'error': error, 'jobs': list(jobs)}


def _set_notes(db_path: Optional[str], run_id: Optional[int], note: str) -> None:
    if not db_path or not run_id:
        return
    try:
        from core.database_manager import DatabaseManager
        db = DatabaseManager(db_path=db_path)
        with db.get_connection() as conn:
            conn.execute('UPDATE optimization_runs SET notes = ? WHERE id = ?',
                         (note[:1000], run_id))
    except Exception:
        logger.warning('could not update run notes for run %s', run_id, exc_info=True)
