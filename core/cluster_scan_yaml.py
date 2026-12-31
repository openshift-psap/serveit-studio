"""
Cluster scan → YAML document.

Single canonical serializer for the ``serveit.cluster-scan`` v1 document:
the full structure of a live cluster scan (nodes, GPUs, NICs, storage
classes, infra versions) as YAML. Used by every surface that exposes a
scan (CLI, launcher REST, instance REST, MCP) so there is exactly one
place that defines the contract.

The scan itself is always live — nothing here reads cached scan data.
"""

import json
import logging
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

SCAN_CONTRACT = 'serveit.cluster-scan'
SCAN_VERSION = 1


def _enum_value(value):
    return getattr(value, 'value', value)


def _plain(value: Any) -> Any:
    """Recursively convert dataclasses/enums into YAML/JSON-safe structures."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    enum_value = _enum_value(value)
    if enum_value is not value:
        return enum_value
    if is_dataclass(value) and not isinstance(value, type):
        return {k: _plain(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return str(value)


def build_cluster_scan_document(
    resources,
    *,
    envelope: Optional[Dict[str, Any]] = None,
    target: Optional[Dict[str, Any]] = None,
    namespace: Optional[str] = None,
    scanned_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the ``serveit.cluster-scan`` document from a ClusterResources.

    Pure function — no I/O. ``envelope`` is the launcher scan envelope
    ({"summary": {...}, "infra_warnings": [...], "infra_versions": {...},
    "scan_warning": ...}) when available; without it the document still
    carries everything the bare SystemScanner collected.
    """
    if resources is None:
        raise ValueError('resources is required')

    envelope = envelope or {}
    env_summary = envelope.get('summary') or {}
    target = dict(target or {})
    # namespace is inherited from deployment (TARGET_NAMESPACE); keep compat
    # with old callers that still pass target.namespace, but default to env.
    import os as _os
    _default_ns = _os.environ.get('TARGET_NAMESPACE') or 'serveit'
    if namespace and 'namespace' not in target:
        target['namespace'] = namespace
    target.setdefault('cluster', 'unknown')
    target.setdefault('namespace', _default_ns)

    doc: Dict[str, Any] = {
        'contract': SCAN_CONTRACT,
        'version': SCAN_VERSION,
        'scanned_at': scanned_at or datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'target': target,
        'provider': {
            'cloud': _enum_value(getattr(resources, 'cloud_provider', 'unknown')) or 'unknown',
            'cpu_model': getattr(resources, 'cpu_model', 'unknown') or 'unknown',
            'host_model': getattr(resources, 'host_model', 'unknown') or 'unknown',
        },
        'totals': {
            'total_gpus': resources.total_gpus,
            'gpu_node_count': resources.gpu_node_count,
            'node_count': resources.node_count,
            'max_gpus_per_node': resources.max_gpus_per_node,
            'min_gpus_per_node': resources.min_gpus_per_node,
            'gpus_per_node': _plain(resources.gpus_per_node),
            'total_gpu_memory_gb': resources.total_gpu_memory_gb,
            'gpu_memory_per_gpu_mb': resources.gpu_memory_per_gpu_mb,
            'total_cpu_cores': resources.total_cpu_cores,
            'total_memory_gb': resources.total_memory_gb,
        },
        'rdma': {
            'has_rdma': bool(resources.has_rdma),
            'rdma_capable_nodes': resources.rdma_capable_nodes,
            'network_interfaces_by_type': _plain(resources.network_interfaces_by_type),
            'network_interfaces_by_vendor': _plain(resources.network_interfaces_by_vendor),
        },
        'gpu': {
            'model': resources.gpu_model,
            'vendor': resources.gpu_vendor,
            'memory_per_gpu_mb': resources.gpu_memory_per_gpu_mb,
            'type': resources.gpu_type,
            'tp_options': resources.get_tp_options(),
            'multi_node_tp_options': resources.get_multi_node_tp_options(),
            'max_tp': resources.get_max_tp(),
        },
        'fabric': {
            'total_network_interfaces': resources.total_network_interfaces,
            'nic_models': _plain(getattr(resources, 'nic_models', None) or []),
            'nic_speeds': _plain(getattr(resources, 'nic_speeds', None) or {}),
        },
        'storage_classes': _plain(resources.storage_classes),
        'pvcs': _plain(getattr(resources, 'persistent_volume_claims', None)
                       or {'namespace': namespace or target.get('namespace') or _default_ns,
                           'total': 0,
                           'by_phase': {}, 'by_storage_class': {},
                           'total_capacity_gib': 0, 'items': []}),
        'nodes': _plain(resources.nodes),
    }

    # Envelope may carry occupancy either nested under 'summary' (launcher
    # visualization shape) or flat at the top level — accept both.
    gpus_in_use = env_summary.get('gpus_in_use', envelope.get('gpus_in_use'))
    doc['gpus_in_use'] = gpus_in_use
    doc['gpus_available'] = env_summary.get('gpus_available', envelope.get('gpus_available'))

    versions = envelope.get('infra_versions') or {}
    if versions:
        doc['infra_versions'] = _plain(versions)
    warnings = envelope.get('infra_warnings') or []
    if warnings:
        doc['infra_warnings'] = _plain(warnings)
    gpu_warning = env_summary.get('gpu_warning', envelope.get('gpu_warning'))
    if gpu_warning:
        doc['gpu_warning'] = gpu_warning
    if envelope.get('scan_warning'):
        doc['scan_warning'] = str(envelope['scan_warning'])[:500]

    return doc


def cluster_scan_yaml(resources, **kwargs) -> str:
    """Serialize the cluster-scan document as YAML text."""
    import yaml

    document = build_cluster_scan_document(resources, **kwargs)
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True, width=120)


def cluster_scan_json(resources, **kwargs) -> str:
    """Serialize the cluster-scan document as JSON text (debug/testing aid)."""
    document = build_cluster_scan_document(resources, **kwargs)
    return json.dumps(document, indent=2)
