"""Fresh per-node GPU accounting and cancellable deployment admission."""

import json
import logging
import time
from collections import Counter

logger = logging.getLogger(__name__)


class GPUAvailabilityError(RuntimeError):
    """The cluster did not provide a complete allocation snapshot."""


def _get_items(kubectl, resource, optional=False):
    args = ['get', resource, '-o', 'json']
    if resource in ('pods', 'resourceclaims'):
        args.insert(2, '--all-namespaces')
    result = kubectl.run(args, check=False, timeout=30)
    if result.returncode:
        if optional and "server doesn't have a resource type" in (result.stderr or '').lower():
            return []
        raise GPUAvailabilityError(f'Unable to list {resource}: {(result.stderr or "unknown error").strip()[:200]}')
    try:
        data = json.loads(result.stdout)
        if not isinstance(data.get('items'), list):
            raise ValueError('missing items')
        return data['items']
    except (ValueError, TypeError, AttributeError) as exc:
        raise GPUAvailabilityError(f'Invalid {resource} response') from exc


def _quantity(resources, plugin_only=False):
    requests = resources.get('requests') or {}
    limits = resources.get('limits') or {}
    keys = set(requests) | set(limits)
    total = 0
    for key in keys:
        if key in ('nvidia.com/gpu', 'amd.com/gpu') or (not plugin_only and key == 'composite.dra.io/gpu-nic-pair'):
            value = requests.get(key, limits.get(key, 0))
            total += int(value or 0)
    return total


def _pod_gpu_request(pod, plugin_only=False):
    spec = pod.get('spec') or {}
    regular = sum(_quantity(c.get('resources') or {}, plugin_only) for c in spec.get('containers', []))
    init = max((_quantity(c.get('resources') or {}, plugin_only) for c in spec.get('initContainers', [])), default=0)
    return max(regular, init) + _quantity(spec.get('overhead') or {}, plugin_only)


def _gpu_result(device):
    driver = (device.get('driver') or '').lower()
    name = (device.get('device') or '').lower()
    pool = (device.get('pool') or '').lower()
    return 'nvidia' in driver or 'gpu' in driver or (driver == 'composite.dra.io' and 'gpu' in name + ' ' + pool)


def scan_gpu_availability(kubectl, exclude_selector=None, exclude_namespace=None):
    """Count scheduled pods and allocated top-level claims on each node.

    Plugin and DRA allocations are added conservatively because they can
    overlap physically. A pod's explicit DRA claims are counted only once.
    """
    nodes = _get_items(kubectl, 'nodes')
    pods = _get_items(kubectl, 'pods')
    claims = _get_items(kubectl, 'resourceclaims', optional=True)
    slices = _get_items(kubectl, 'resourceslices', optional=True)
    plugin_used = Counter()
    for pod in pods:
        node = (pod.get('spec') or {}).get('nodeName')
        if node and (pod.get('status') or {}).get('phase') not in ('Succeeded', 'Failed'):
            plugin_used[node] += _pod_gpu_request(pod, plugin_only=True)
    capacity = {}
    for node in nodes:
        name = node['metadata']['name']
        spec, status = node.get('spec') or {}, node.get('status') or {}
        ready = any(c.get('type') == 'Ready' and c.get('status') == 'True' for c in status.get('conditions', []))
        if not ready or spec.get('unschedulable'):
            continue
        alloc = status.get('allocatable') or {}
        count = max((int(v) for k, v in alloc.items()
                     if k in ('nvidia.com/gpu', 'amd.com/gpu', 'composite.dra.io/gpu-nic-pair')), default=0)
        if count:
            capacity[name] = count

    pools = {}
    for item in slices:
        spec = item.get('spec') or {}
        node = spec.get('nodeName')
        pool = (spec.get('pool') or {}).get('name')
        if node and pool:
            pools[(spec.get('driver'), pool)] = node
            if spec.get('driver') == 'gpu.nvidia.com' and node in capacity:
                capacity[node] = max(capacity.get(node, 0), len(spec.get('devices') or []))

    excluded_uids = {p.get('metadata', {}).get('uid') for p in pods
                     if exclude_selector and p.get('metadata', {}).get('namespace') == exclude_namespace
                     and (p.get('metadata', {}).get('labels') or {}).get('llm-d.ai/test-id') == exclude_selector}
    allocated = Counter()
    claimed_pods = set()
    for claim in claims:
        if (claim.get('metadata', {}).get('labels') or {}).get('composite-claim-uid'):
            continue
        status = claim.get('status') or {}
        reserved = status.get('reservedFor') or []
        if reserved and all(owner.get('uid') in excluded_uids for owner in reserved):
            continue
        results = ((status.get('allocation') or {}).get('devices') or {}).get('results') or []
        gpu_results = [r for r in results if _gpu_result(r)]
        if not gpu_results:
            continue
        for owner in status.get('reservedFor') or []:
            if owner.get('resource') == 'pods' and owner.get('uid'):
                claimed_pods.add(owner['uid'])
        for result in gpu_results:
            node = pools.get((result.get('driver'), result.get('pool')))
            if not node:
                raise GPUAvailabilityError('An allocated GPU claim could not be mapped to a node')
            # DRA and device-plugin allocations can refer to the same GPU.
            # Their independent schedulers cannot safely share a partially
            # occupied node, even when the numeric sum appears to fit.
            if plugin_used[node]:
                raise GPUAvailabilityError(f'{node} has both DRA and device-plugin GPU allocations')
            allocated[node] += 1

    for pod in pods:
        spec, status = pod.get('spec') or {}, pod.get('status') or {}
        node = spec.get('nodeName') or (spec.get('nodeSelector') or {}).get('kubernetes.io/hostname')
        if not node or status.get('phase') in ('Succeeded', 'Failed'):
            continue
        if pod.get('metadata', {}).get('uid') in excluded_uids:
            continue
        try:
            count = _pod_gpu_request(pod)
        except (TypeError, ValueError) as exc:
            raise GPUAvailabilityError('Invalid GPU request on a scheduled pod') from exc
        # DRA webhook may leave a composite extended-resource request visible
        # alongside its allocated claim. Count the claim, not both.
        if pod.get('metadata', {}).get('uid') in claimed_pods:
            count = _pod_gpu_request(pod, plugin_only=True)
        allocated[node] += count
    return {node: max(0, count - allocated[node]) for node, count in capacity.items()}


def gpu_groups(config):
    """Required GPU counts per scheduled pod, largest first."""
    arch = (getattr(config, 'architecture', '') or '').lower()
    if arch in ('pd', 'ep') and getattr(config, 'prefill_replicas', None) and getattr(config, 'decode_replicas', None):
        groups = []
        for role in ('prefill', 'decode'):
            replicas = int(getattr(config, role + '_replicas') or 0)
            tp = int(getattr(config, role + '_tp', None) or config.tensor_parallelism or 1)
            size = int(getattr(config, role + '_lws_size', None) or 1)
            dp = int(getattr(config, 'data_parallel_size_local', None) or 1)
            per_pod = ((tp + size - 1) // size) * dp
            groups.extend([per_pod] * (replicas * size))
        return sorted(groups, reverse=True)
    size = int(getattr(config, 'lws_size', None) or 1)
    tp = int(getattr(config, 'tensor_parallelism', 1) or 1)
    dp = int(getattr(config, 'data_parallel_size_local', None) or 1)
    per_pod = int(getattr(config, 'gpus_per_pod', None) or ((tp + size - 1) // size) * dp)
    return [per_pod] * (int(getattr(config, 'replicas', 1) or 1) * size)


def fits_gpu_groups(available, groups):
    """Exact bin packing for the small GPU-node counts used by the optimizer."""
    capacities = tuple(sorted(available, reverse=True))
    groups = tuple(sorted(groups, reverse=True))
    seen = set()

    def place(index, remaining):
        if index == len(groups):
            return True
        key = (index, remaining)
        if key in seen:
            return False
        seen.add(key)
        for i, free in enumerate(remaining):
            if free < groups[index] or (i and free == remaining[i - 1]):
                continue
            next_free = list(remaining)
            next_free[i] -= groups[index]
            if place(index + 1, tuple(sorted(next_free, reverse=True))):
                return True
        return False

    return place(0, capacities)


def wait_for_gpu_capacity(kubectl, config, interval_seconds=300, stop_check=None, log_callback=None, sleep=time.sleep):
    groups = gpu_groups(config)
    selected = set(getattr(config, 'selected_nodes', None) or [])
    interval_seconds = max(1, int(interval_seconds))
    while not (stop_check and stop_check()):
        try:
            available = scan_gpu_availability(kubectl, getattr(config, 'deploy_selector_id', None),
                                               getattr(config, 'namespace', None))
            eligible = {node: free for node, free in available.items() if not selected or node in selected}
            if fits_gpu_groups(list(eligible.values()), groups):
                if log_callback:
                    log_callback(f'✅ GPU capacity available: {eligible}; requested pod GPU groups {groups}')
                return True
            message = f'GPU(s) currently in use or unavailable: need {sum(groups)} GPUs in groups {groups}; free by node: {eligible}'
        except (GPUAvailabilityError, ValueError, TypeError) as exc:
            message = f'GPU availability could not be verified: {exc}'
        if log_callback:
            log_callback(f'⏳ {message}. Rechecking in {interval_seconds} seconds; stop the run to cancel.')
        remaining = interval_seconds
        while remaining > 0:
            if stop_check and stop_check():
                return False
            duration = min(5, remaining)
            sleep(duration)
            remaining -= duration
    return False
