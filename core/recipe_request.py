"""
Recipe-request document handling.

``serveit.recipe-request`` v1 is the contract external callers use to ask ServeIt to run work on a specific target cluster. The
document binds the request to a target (a launcher-registered cluster or a
kubeconfig *path*), selects the run mode, and carries the recipe payload —
the same wizard-config shape the in-product flow consumes (see
``recipes/*.yaml``).

The workload namespace is **inherited from the deployment** (``TARGET_NAMESPACE``
env, set by ``deployment/deploy.py --pod <pod>``). Recipes no longer carry
``target.namespace`` — the instance always executes in its own namespace.

This module is pure: parsing, validation and the feasibility gate do no I/O
by default (``scan_target`` is the one entry point that touches a cluster).
Inline kubeconfig content is rejected outright — credentials come from the
launcher registry or an explicit path/environment variable, never from the
request document.
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import yaml

from core.recipe_manager import normalize_config_payload

logger = logging.getLogger(__name__)

CONTRACT = 'serveit.recipe-request'
VERSION = 1

TOP_KEYS = {'contract', 'version', 'request_id', 'target', 'run', 'requires', 'recipe'}
TARGET_KEYS = {'cluster', 'kubeconfig'}
RUN_KEYS = {'mode', 'objective', 'max_gpus', 'cleanup', 'dry_run', 'max_duration'}
REQUIRES_KEYS = {'min_gpus', 'gpu_memory_gb', 'gpu_model', 'network'}
SENSITIVE_KEYS = {'password', 'token', 'api_key', 'apikey', 'secret', 'authorization',
                  'kubeconfig', 'kubeconfig_data', 'client-certificate-data',
                  'client-key-data', 'ca-certificate-data'}

RUN_MODES = ('single_test', 'optimization')
KNOWN_NETWORKS = {'rdma'}
_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_NS_RE = re.compile(r'^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$')
MAX_DEPTH = 24
MAX_VALUES = 20000

RESERVED_NAMESPACES = frozenset({
    'default', 'kube-system', 'kube-public', 'kube-node-lease', 'kube-dns',
    'kube-proxy', 'kube-flannel', 'kube-apiserver', 'kube-controller-manager',
    'kube-scheduler', 'local-path-storage', 'cert-manager', 'metallb-system',
    'longhorn-system', 'istio-system', 'ingress-nginx', 'monitoring',
    'cattle-system', 'redhat-operators', 'rook-ceph', 'keda', 'operators',
    'redhat-operators-managed', 'kube-storage', 'tigera-operator',
    'calico-system', 'flux-system', 'argo', 'argo-rollouts', 'tekton-pipelines',
    'velero', 'openshift',
})


class RequestError(ValueError):
    """The request document is invalid; carries a machine-readable code."""

    def __init__(self, message: str, code: str = 'invalid_request'):
        super().__init__(message)
        self.code = code


@dataclass
class Blocker:
    code: str
    message: str
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {'code': self.code, 'message': self.message, 'evidence': self.evidence}


@dataclass
class RecipeRequest:
    request_id: str
    target: Dict[str, Any]
    run: Dict[str, Any]
    requires: Dict[str, Any]
    wizard: Dict[str, Any]
    raw: Dict[str, Any]
    warnings: List[str] = field(default_factory=list)

    @property
    def mode(self) -> str:
        return self.run['mode']

    @property
    def namespace(self) -> str:
        # Workload namespace is inherited from the deployment (TARGET_NAMESPACE
        # env, set by deployment/deploy.py --pod <pod>). Recipes must not pin
        # target.namespace — the instance always executes in its own namespace.
        import os as _os
        return _os.environ.get('TARGET_NAMESPACE') or 'serveit'

    @property
    def dry_run(self) -> bool:
        return bool(self.run.get('dry_run'))

    def to_dict(self) -> Dict[str, Any]:
        return {
            'contract': CONTRACT,
            'version': VERSION,
            'request_id': self.request_id,
            'target': dict(self.target),
            'run': dict(self.run),
            'requires': dict(self.requires),
            'recipe': dict(self.wizard),
            'warnings': list(self.warnings),
        }


def _mapping(value, path):
    if not isinstance(value, dict):
        raise RequestError(f'{path} must be a mapping')
    return value


def _unknown(value, allowed, path):
    extra = set(value) - allowed
    if extra:
        raise RequestError(f'{path} contains unsupported fields: {", ".join(sorted(extra))}',
                           code='unknown_key')


def _safe_content(value, path='$', depth=0, budget=None):
    if budget is None:
        budget = [MAX_VALUES]
    budget[0] -= 1
    if budget[0] < 0:
        raise RequestError('Request document contains too many values', code='too_large')
    if depth > MAX_DEPTH:
        raise RequestError('Request document is nested too deeply', code='too_deep')
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise RequestError(f'{path} keys must be strings')
            _safe_content(v, f'{path}.{k}', depth + 1, budget)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _safe_content(item, f'{path}[{i}]', depth + 1, budget)


def _reject_sensitive(value, path='recipe'):
    if isinstance(value, dict):
        for k, v in value.items():
            low = str(k).lower()
            if low in SENSITIVE_KEYS:
                raise RequestError(
                    f'{path}.{k} looks like a credential; recipes must not carry secrets '
                    f'(credentials come from the launcher registry or a kubeconfig path)',
                    code='credential_in_request')
            _reject_sensitive(v, f'{path}.{k}')
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _reject_sensitive(item, f'{path}[{i}]')


def reserved_namespace(name: str) -> bool:
    """Mirror of launcher.cluster_permissions.reserved_namespace (kept in core)."""
    if not name:
        return False
    if name == 'openshift' or name.startswith('openshift-'):
        return True
    return name in RESERVED_NAMESPACES


def _validate_namespace(name):
    if name is None:
        return 'serveit'
    if not isinstance(name, str) or len(name) > 63 or not _NS_RE.fullmatch(name):
        raise RequestError(f'target.namespace {name!r} is not a valid DNS-label namespace',
                           code='reserved_namespace')
    if reserved_namespace(name):
        raise RequestError(f'target.namespace {name!r} is a reserved namespace; '
                           f'choose a dedicated workload namespace',
                           code='reserved_namespace')
    return name


def _looks_inline_config(text: str) -> bool:
    """Detect an inline kubeconfig/credentials document smuggled into a path field."""
    tl = text.lower()
    return ('\n' in text or '\r' in text or 'apiversion' in tl
            or 'kind:' in tl and 'config' in tl
            or 'clusters:' in tl or 'users:' in tl or 'contexts:' in tl
            or 'certificate-authority-data' in tl or 'client-key-data' in tl
            or text.lstrip().startswith('{'))


def _validate_target(target):
    if target is None:
        return {}
    target = _mapping(target, 'target')
    # target.namespace was removed — workload namespace is inherited from
    # deployment (TARGET_NAMESPACE env). Warn and ignore for one release to
    # avoid breaking already-shared YAMLs, then reject as unknown_key.
    if 'namespace' in target:
        _ns = target.get('namespace')
        try:
            _validate_namespace(_ns)
        except RequestError:
            raise
        logger.warning(
            "target.namespace is deprecated and ignored — workload namespace is inherited from deployment "
            "(TARGET_NAMESPACE=%r); remove target.namespace from the document",
            __import__('os').environ.get('TARGET_NAMESPACE', 'serveit'))
        _dep_ns = _ns
        target = {k: v for k, v in target.items() if k != 'namespace'}
    else:
        _dep_ns = None
    _unknown(target, TARGET_KEYS, 'target')
    cluster = target.get('cluster')
    kubeconfig = target.get('kubeconfig')

    if cluster is not None and kubeconfig is not None:
        raise RequestError('target may set at most one of cluster (launcher cluster id) '
                           'and kubeconfig (path to a kubeconfig file). Neither means '
                           'the local/self cluster (in-cluster default auth)',
                           code='invalid_target')

    if cluster is not None:
        if isinstance(cluster, bool) or not isinstance(cluster, (int, str)):
            raise RequestError('target.cluster must be a launcher cluster id (int or name)',
                               code='invalid_target')
        if isinstance(cluster, str) and cluster:
            if _looks_inline_config(cluster) or not _NAME_RE.match(cluster):
                raise RequestError('target.cluster is not a valid cluster name',
                                   code='invalid_target')
        elif isinstance(cluster, int) and cluster < 0:
            raise RequestError('target.cluster must be non-negative',
                               code='invalid_target')
    elif kubeconfig is not None:
        if not isinstance(kubeconfig, str) or not kubeconfig.strip():
            raise RequestError('target.kubeconfig must be a non-empty path',
                               code='invalid_target')
        if _looks_inline_config(kubeconfig):
            raise RequestError('target.kubeconfig must be a path, not inline kubeconfig content; '
                               'register the cluster in the launcher or pass a file path',
                               code='credential_in_request')
        if kubeconfig.startswith('-') or '\x00' in kubeconfig:
            raise RequestError('target.kubeconfig is not a valid path',
                               code='invalid_target')
    # both absent: local/self cluster with default (in-cluster) auth
    out = dict(target)
    if _dep_ns is not None:
        out['_deprecated_namespace'] = _dep_ns
    return out


def _validate_run(run):
    run = _mapping(run, 'run')
    _unknown(run, RUN_KEYS, 'run')
    mode = run.get('mode')
    if mode not in RUN_MODES:
        raise RequestError(f'run.mode must be one of {", ".join(RUN_MODES)} (got {mode!r})',
                           code='invalid_mode')
    objective = run.get('objective')
    if objective is not None:
        if not isinstance(objective, str) or not re.fullmatch(r'[a-z0-9_]{1,32}', objective):
            raise RequestError('run.objective must match [a-z0-9_]{1,32}',
                               code='invalid_objective')
    max_gpus = run.get('max_gpus')
    if max_gpus is not None:
        if isinstance(max_gpus, bool) or not isinstance(max_gpus, int) or max_gpus < 1 or max_gpus > 4096:
            raise RequestError('run.max_gpus must be an integer between 1 and 4096',
                               code='invalid_max_gpus')
    max_duration = run.get('max_duration')
    if max_duration is not None:
        if isinstance(max_duration, bool) or not isinstance(max_duration, int) or max_duration < 1:
            raise RequestError('run.max_duration must be a positive integer (seconds)',
                               code='invalid_max_duration')
    cleanup = run.get('cleanup', False)
    dry_run = run.get('dry_run', False)
    if not isinstance(cleanup, bool) or not isinstance(dry_run, bool):
        raise RequestError('run.cleanup and run.dry_run must be booleans',
                           code='invalid_run')
    return {**run, 'cleanup': cleanup, 'dry_run': dry_run}


def _validate_requires(requires):
    if requires is None:
        return {}
    requires = _mapping(requires, 'requires')
    _unknown(requires, REQUIRES_KEYS, 'requires')
    out = {}
    for key in ('min_gpus', 'gpu_memory_gb'):
        value = requires.get(key)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise RequestError(f'requires.{key} must be a non-negative number',
                                   code='invalid_requires')
            out[key] = value
    gpu_model = requires.get('gpu_model')
    if gpu_model is not None:
        if not isinstance(gpu_model, str) or not gpu_model.strip() or len(gpu_model) > 64:
            raise RequestError('requires.gpu_model must be a non-empty short string',
                               code='invalid_requires')
        out['gpu_model'] = gpu_model.strip()
    network = requires.get('network')
    if network is not None:
        if not isinstance(network, list) or not all(isinstance(x, str) for x in network):
            raise RequestError('requires.network must be a list of strings',
                               code='invalid_requires')
        unknown = set(network) - KNOWN_NETWORKS
        if unknown:
            raise RequestError(f'requires.network contains unsupported networks: {", ".join(sorted(unknown))}',
                               code='invalid_requires')
        out['network'] = list(dict.fromkeys(network))
    return out


def _validate_recipe(recipe):
    recipe = _mapping(recipe, 'recipe')
    if not recipe:
        raise RequestError('recipe must not be empty', code='invalid_recipe')
    for k in recipe:
        low = str(k).lower()
        if low in SENSITIVE_KEYS:
            raise RequestError(f'recipe.{k} looks like a credential; recipes must not carry secrets',
                               code='credential_in_request')
    _reject_sensitive(recipe, 'recipe')

    # Simulator at the recipe top level: same semantics as engine.simulator.
    sim_top = recipe.pop('simulator', None)
    top_sim_warning = None
    if sim_top is not None:
        if isinstance(sim_top, bool):
            recipe['use_blis'] = bool(sim_top)
        else:
            sim_norm = str(sim_top).strip().lower()
            if sim_norm in ('aisim', 'blis', 'simulation', 'sim', 'true', 'yes', '1'):
                recipe['use_blis'] = True
            elif sim_norm in ('real', 'gpu', 'live', 'false', 'no', '0'):
                recipe['use_blis'] = False
            else:
                top_sim_warning = f'recipe.simulator: unrecognized {sim_top!r} (expected true/false or blis/real); ignored'

    # Structured engine block: expand onto advanced_vllm + wizard normalization.
    engine_raw = recipe.get('engine')
    engine_warnings: List[str] = []
    if engine_raw is not None:
        from core import engine_options
        try:
            expanded = engine_options.normalize_engine_map(engine_raw)
        except ValueError as exc:
            raise RequestError(str(exc), code='invalid_engine') from exc
        engine_warnings = expanded['warnings']
        recipe = dict(recipe)
        recipe.pop('engine', None)
        adv = dict(recipe.get('advanced_vllm') or {}) if isinstance(recipe.get('advanced_vllm'), dict) else {}
        adv.update(expanded['advanced_vllm'])
        recipe['advanced_vllm'] = adv
        for key, value in expanded['wizard'].items():
            recipe.setdefault(key, value)

    normalized = normalize_config_payload(recipe)
    # normalize renames qps -> users (concurrent mode semantics); for constant/
    # poisson rates the rate must survive, so restore it.
    rate = str(recipe.get('rate_type') or normalized.get('rate_type') or '').lower()
    if rate in ('constant', 'poisson') and 'qps' in recipe and 'qps' not in normalized:
        normalized['qps'] = recipe['qps']
    if not normalized.get('model'):
        raise RequestError('recipe must set a model (e.g. recipe.model: org/model-id)',
                           code='invalid_recipe')
    if not isinstance(normalized['model'], str) or len(normalized['model']) > 256:
        raise RequestError('recipe.model must be a string of at most 256 characters',
                           code='invalid_recipe')
    if top_sim_warning:
        engine_warnings = list(engine_warnings) + [top_sim_warning]
    normalized['_warnings'] = engine_warnings
    return normalized


def parse_request(raw: Any) -> RecipeRequest:
    """Validate a parsed YAML/JSON document (dict) and return a RecipeRequest."""
    doc = _mapping(raw, '$')
    _safe_content(doc, '$')
    _unknown(doc, TOP_KEYS, '$')

    if doc.get('contract') != CONTRACT:
        raise RequestError(f'contract must be {CONTRACT!r} (got {doc.get("contract")!r})',
                           code='contract_mismatch')
    if doc.get('version') != VERSION:
        raise RequestError(f'version must be {VERSION} (got {doc.get("version")!r})',
                           code='version_mismatch')

    request_id = doc.get('request_id')
    if request_id is None:
        import uuid
        request_id = uuid.uuid4().hex[:16]
    elif not isinstance(request_id, str) or not _NAME_RE.match(request_id):
        raise RequestError('request_id must match [A-Za-z0-9._-]{1,128}',
                           code='invalid_request_id')

    target = _validate_target(doc.get('target'))
    run = _validate_run(doc.get('run'))
    requires = _validate_requires(doc.get('requires'))
    wizard = _validate_recipe(doc.get('recipe'))
    warnings = wizard.pop('_warnings', [])
    # Surface deprecated target.namespace as a warning when present in raw
    _dep = target.pop('_deprecated_namespace', None)
    if _dep is not None:
        warnings.append(
            f"target.namespace { _dep!r} is deprecated and ignored — workload namespace is inherited from deployment "
            f"(TARGET_NAMESPACE={__import__('os').environ.get('TARGET_NAMESPACE', 'serveit')!r}); remove target.namespace from the document")

    return RecipeRequest(request_id=request_id, target=target, run=run,
                         requires=requires, wizard=wizard, raw=dict(doc),
                         warnings=warnings)


def load_request(source) -> RecipeRequest:
    """Load a request from a dict or a YAML/JSON document string/bytes."""
    if isinstance(source, dict):
        return parse_request(source)
    if isinstance(source, bytes):
        source = source.decode('utf-8', errors='replace')
    if isinstance(source, str):
        try:
            data = yaml.safe_load(source)
        except yaml.YAMLError as exc:
            raise RequestError(f'not valid YAML/JSON: {exc}', code='parse_error') from exc
        return parse_request(data)
    raise RequestError('source must be a dict, a string, or bytes', code='invalid_source')


def load_request_file(path: str) -> RecipeRequest:
    """Load a request from a YAML/JSON file path."""
    with open(path) as handle:
        return load_request(handle.read())


def _res(resources, key, default=None):
    if isinstance(resources, dict):
        return resources.get(key, default)
    value = getattr(resources, key, default)
    return _enum_value(value) if value is not None else default


def _enum_value(value):
    return getattr(value, 'value', value)


def scan_summary(resources) -> Dict[str, Any]:
    """Build the hardware summary dict consumed by the requires gate."""
    if isinstance(resources, dict) and 'totals' in resources:  # cluster-scan document
        totals = resources.get('totals') or {}
        return {
            'total_gpus': totals.get('total_gpus') or 0,
            'gpu_node_count': totals.get('gpu_node_count') or 0,
            'gpu_memory_per_gpu_mb': totals.get('gpu_memory_per_gpu_mb') or 0,
            'gpu_model': (resources.get('gpu') or {}).get('model') or '',
            'has_rdma': bool((resources.get('rdma') or {}).get('has_rdma')),
            'gpus_available': resources.get('gpus_available'),
        }
    gpus_in_use = _res(resources, 'gpus_in_use')  # not on ClusterResources; dict-only
    total_gpus = _res(resources, 'total_gpus', 0) or 0
    available = _res(resources, 'gpus_available') if _res(resources, 'gpus_available') is not None else None
    if available is None:
        if isinstance(gpus_in_use, int) and gpus_in_use >= 0:
            available = max(0, total_gpus - gpus_in_use)
    return {
        'total_gpus': total_gpus,
        'gpu_node_count': _res(resources, 'gpu_node_count', 0) or 0,
        'gpu_memory_per_gpu_mb': _res(resources, 'gpu_memory_per_gpu_mb', 0) or 0,
        'gpu_model': _res(resources, 'gpu_model', '') or '',
        'has_rdma': bool(_res(resources, 'has_rdma', False)),
        'gpus_available': available,
    }


def check_feasibility(request: RecipeRequest, resources) -> List[Blocker]:
    """Fail-closed feasibility gate. Empty list = OK to proceed."""
    blockers: List[Blocker] = []
    hw = scan_summary(resources)
    total_gpus = int(hw.get('total_gpus') or 0)
    available = hw.get('gpus_available')
    requires = request.requires or {}
    if isinstance(available, int):
        budget = available
    else:
        # fail-closed: unknown availability -> treat as 0 budget
        budget = 0
        if (requires.get('min_gpus') or 0) > 0:
            logger.warning("feasibility: gpus_available unknown (total=%s) — failing closed for min_gpus=%s", total_gpus, requires.get('min_gpus'))
            blockers.append(Blocker('gpus_available_unknown',
                                    'target cluster GPU availability unknown — cannot verify requires.min_gpus',
                                    {'available': available, 'total_gpus': total_gpus, 'required': requires.get('min_gpus')}))

    if total_gpus <= 0:
        blockers.append(Blocker('no_gpus',
                                'target cluster reports no GPUs',
                                {'total_gpus': total_gpus}))

    max_gpus = request.run.get('max_gpus')
    if max_gpus is not None and max_gpus > total_gpus:
        blockers.append(Blocker('max_gpus_exceeds_cluster',
                                f'run.max_gpus={max_gpus} exceeds the cluster total ({total_gpus})',
                                {'max_gpus': max_gpus, 'total_gpus': total_gpus}))
    # Live GPU-quota ledger guard: if kubectl is available, compare max_gpus to live allocatable
    if max_gpus is not None:
        try:
            from core.deployment_manager import get_live_gpu_budget
            ns = request.namespace
            kc = request.target.get('kubeconfig')
            # Try to get live budget via KubectlRunner (may fail gracefully to None)
            from core.k8s_utils import KubectlRunner
            live = None
            try:
                runner = KubectlRunner(namespace=ns, kubeconfig=kc)
                live = get_live_gpu_budget(runner, namespace=ns)
            except Exception:
                live = None
            if live is not None and live > 0 and max_gpus > live:
                blockers.append(Blocker('max_gpus_exceeds_live_budget',
                                        f'run.max_gpus={max_gpus} exceeds live allocatable GPUs ({live}) in namespace {ns} — '
                                        f'capped to {live} or choose smaller max_gpus',
                                        {'max_gpus': max_gpus, 'live_budget': live, 'namespace': ns}))
                logger.warning(f"GPU quota ledger: requested max_gpus {max_gpus} exceeds live budget {live} in ns {ns} — blocker added")
        except Exception as _e:
            # Live check is best-effort; never block on failure
            pass
    min_gpus = requires.get('min_gpus')
    if min_gpus and budget < min_gpus:
        blockers.append(Blocker('insufficient_gpus',
                                f'requires ≥{min_gpus} GPUs (cluster has {budget} available)',
                                {'required': min_gpus, 'available': budget,
                                 'total_gpus': total_gpus}))

    per_gpu_gb = (hw.get('gpu_memory_per_gpu_mb') or 0) / 1024.0
    min_vram = requires.get('gpu_memory_gb')
    if min_vram and per_gpu_gb < min_vram:
        blockers.append(Blocker('gpu_memory_insufficient',
                                f'requires ≥{min_vram}GB GPU memory per GPU '
                                f'(cluster has {per_gpu_gb:.0f}GB)',
                                {'required_gb': min_vram, 'per_gpu_gb': round(per_gpu_gb, 1)}))

    want_model = requires.get('gpu_model')
    if want_model:
        have_model = (hw.get('gpu_model') or '').lower()
        if not have_model:
            blockers.append(Blocker('gpu_model_unknown',
                                    f'requires {want_model} (cluster GPU model unknown)',
                                    {'required': want_model}))
        elif want_model.lower() not in have_model:
            blockers.append(Blocker('gpu_model_mismatch',
                                    f'requires {want_model} (cluster has {hw.get("gpu_model") or "unknown"})',
                                    {'required': want_model, 'cluster_model': hw.get('gpu_model')}))

    goal = str(request.wizard.get('goal') or request.wizard.get('objective') or '').lower()
    needs_rdma = goal in ('pd_only', 'dpep_only', 'full_coverage', 'balanced', 'throughput',
                          'ep_only', 'pd', 'ep', 'dpep')
    if needs_rdma and not hw.get('has_rdma'):
        blockers.append(Blocker('rdma_required',
                                f'goal {goal!r} needs disaggregated/EP fabric with RDMA; '
                                f'the cluster does not advertise RDMA',
                                {'goal': goal, 'has_rdma': False}))

    return blockers


def scan_target(target: Dict[str, Any], namespace: Optional[str] = None,
                kubeconfig: Optional[str] = None):
    """Run a live scan of the target cluster. Side effect: kubectl calls.

    ``kubeconfig`` overrides the path from the document — used when the
    target is a launcher-registered cluster whose credentials live in a
    Secret (the caller resolves and passes the temp path).

    Namespace is inherited from deployment (TARGET_NAMESPACE env) — the
    ``namespace`` arg overrides only for explicit callers; the recipe
    document no longer carries target.namespace.

    Returns (ClusterResources, None) or (None, error_string).
    """
    import os as _os
    namespace = namespace or _os.environ.get('TARGET_NAMESPACE') or 'serveit'
    kubeconfig = kubeconfig or target.get('kubeconfig')
    try:
        from core.system_scanner import SystemScanner
        scanner = SystemScanner(namespace=namespace, kubeconfig=kubeconfig)
        return scanner.scan_cluster(), None
    except Exception as exc:  # scanner already degrades; treat hard failure as fatal
        return None, str(exc)[:500]
