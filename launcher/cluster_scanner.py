"""Cluster resource scanner — scans nodes, GPUs, and network for visualization."""

import base64
import os
import subprocess
import tempfile
from typing import Dict


def resolve_kubeconfig(cluster: Dict, namespace: str):
    """Extract the scan kubeconfig for a remote cluster to a temp file.

    Returns (path, None) to use, or (None, None) for local clusters using
    in-cluster/default auth. Raises RuntimeError when the cluster is remote
    but its credentials are unavailable. Caller must unlink the temp file.
    """
    secret_name = cluster.get('scan_kubeconfig_secret') or cluster.get('kubeconfig_secret')
    if cluster.get('target_cluster') not in (None, '', 'local') and not secret_name:
        raise RuntimeError('Remote cluster credentials are unavailable; reconnect the cluster')
    if not secret_name:
        return None
    # Secret lives in the launcher namespace — single source of truth is
    # web.app_context.TARGET_NAMESPACE (defaults to serveit); fall back to env.
    try:
        from web.app_context import TARGET_NAMESPACE as _tns
        launcher_ns = _tns
    except Exception:
        launcher_ns = os.environ.get('TARGET_NAMESPACE', 'serveit')
    cmd = 'oc' if _is_oc() else 'kubectl'
    r = subprocess.run(
        [cmd, 'get', 'secret', secret_name, '-n', launcher_ns,
         '-o', 'jsonpath={.data.kubeconfig}'],
        capture_output=True, text=True, timeout=60
    )
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError('Could not read kubeconfig Secret')
    kubeconfig_data = base64.b64decode(r.stdout.strip()).decode()
    tmp = tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig', delete=False)
    tmp.write(kubeconfig_data)
    tmp.close()
    return tmp.name


def _make_scanner(cluster: Dict, namespace: str, proxy: str = None):
    """Build a SystemScanner with the cluster's credentials and proxy."""
    from core.system_scanner import SystemScanner
    scanner = SystemScanner(namespace=namespace, kubeconfig=cluster['_kubeconfig_path'])
    proxy_url = proxy or cluster.get('proxy')
    # Inject proxy into the scanner's kubectl env (not os.environ)
    if proxy_url and hasattr(scanner, 'kubectl') and hasattr(scanner.kubectl, '_env'):
        scanner.kubectl._env['HTTPS_PROXY'] = proxy_url
        scanner.kubectl._env['https_proxy'] = proxy_url
    return scanner


def _scan_envelope(scanner, resources) -> Dict:
    """Shared post-scan enrichment: infra warnings, GPUs in use, versions."""
    from core.cluster_scan_service import (
        get_infra_warnings, count_gpus_in_use, scan_versions_safe, zero_gpu_warning)
    envelope: Dict = {}
    warnings = get_infra_warnings(scanner.kubectl)
    if warnings:
        envelope['infra_warnings'] = warnings
    gpus_in_use = count_gpus_in_use(scanner.kubectl)
    envelope['gpus_in_use'] = gpus_in_use
    envelope['gpus_available'] = (max(0, resources.total_gpus - gpus_in_use)
                                  if gpus_in_use is not None else None)
    versions = scan_versions_safe(scanner.kubectl)
    if versions:
        envelope['infra_versions'] = versions
    gpu_warning = zero_gpu_warning(resources.total_gpus, versions)
    if gpu_warning:
        envelope['gpu_warning'] = gpu_warning
    return envelope


def scan_full_resources(cluster: Dict, namespace: str = 'serveit', proxy: str = None):
    """Full scan for the cluster-scan YAML document.

    Returns (ClusterResources, envelope, error) where exactly one of
    resources/error is set. Unlike scan_cluster_resources this keeps the raw
    ClusterResources (storage classes, per-node NICs, labels) instead of
    collapsing to the UI envelope.
    """
    kubeconfig_path = resolve_kubeconfig(cluster, namespace)
    try:
        cluster = dict(cluster)
        cluster['_kubeconfig_path'] = kubeconfig_path
        scanner = _make_scanner(cluster, namespace, proxy)
        try:
            resources = scanner.scan_cluster()
        except Exception as scan_err:
            return None, None, str(scan_err)[:500]
        envelope = _scan_envelope(scanner, resources)
        return resources, envelope, None
    finally:
        if kubeconfig_path:
            os.unlink(kubeconfig_path)


def scan_cluster_resources(cluster: Dict, namespace: str = 'serveit', proxy: str = None) -> Dict:
    """Scan a cluster's resources using the system scanner.

    For remote clusters, extracts the kubeconfig from the K8s Secret
    and passes it to the scanner. For local clusters, uses in-cluster auth.

    Returns a dict with nodes, summary, and GPU info for visualization.
    """
    kubeconfig_path = None

    try:
        kubeconfig_path = resolve_kubeconfig(cluster, namespace)
        cluster = dict(cluster)
        cluster['_kubeconfig_path'] = kubeconfig_path

        scanner = _make_scanner(cluster, namespace, proxy)

        try:
            resources = scanner.scan_cluster()
        except Exception as scan_err:
            # Permission denied or no nodes — return empty result
            return {
                'nodes': [],
                'summary': {
                    'total_gpus': 0,
                    'gpus_in_use': 0,
                    'gpus_available': 0,
                    'gpu_node_count': 0,
                    'node_count': 0,
                    'gpu_model': 'unknown',
                    'gpu_vendor': 'unknown',
                    'gpu_memory_per_gpu_mb': 0,
                    'total_cpu_cores': 0,
                    'total_memory_gb': 0,
                    'has_rdma': False,
                    'cloud_provider': 'unknown',
                    'cpu_model': 'unknown',
                },
                'scan_warning': f'Limited permissions: {str(scan_err)[:200]}',
            }

        envelope = _scan_envelope(scanner, resources)
        gpus_in_use = envelope.get('gpus_in_use')

        nodes = []
        for n in resources.nodes:
            nodes.append({
                'name': n.name,
                'gpus': n.gpus,
                'gpu_model': n.gpu_model,
                'gpu_memory_gb': round(n.gpu_memory_mb / 1024, 1) if n.gpu_memory_mb else 0,
                'cpu_cores': n.cpu_cores,
                'memory_gb': n.memory_gb,
                'has_rdma': n.has_rdma,
                'status': n.status,
            })

        result = {
            'nodes': nodes,
            'summary': {
                'total_gpus': resources.total_gpus,
                'gpus_in_use': gpus_in_use,
                'gpus_available': max(0, resources.total_gpus - gpus_in_use) if gpus_in_use is not None else None,
                'gpu_node_count': resources.gpu_node_count,
                'node_count': resources.node_count,
                'gpu_model': resources.gpu_model,
                'gpu_vendor': resources.gpu_vendor,
                'gpu_memory_per_gpu_mb': resources.gpu_memory_per_gpu_mb,
                'total_cpu_cores': resources.total_cpu_cores,
                'total_memory_gb': resources.total_memory_gb,
                'has_rdma': resources.has_rdma,
                'cloud_provider': resources.cloud_provider.value if resources.cloud_provider else 'unknown',
                'cpu_model': resources.cpu_model,
            }
        }
        if envelope.get('infra_warnings'):
            result['infra_warnings'] = envelope['infra_warnings']
        if envelope.get('infra_versions'):
            result['infra_versions'] = envelope['infra_versions']
        if envelope.get('gpu_warning'):
            result['summary']['gpu_warning'] = envelope['gpu_warning']

        return result
    finally:
        if kubeconfig_path:
            os.unlink(kubeconfig_path)


def _is_oc() -> bool:
    try:
        from launcher.instance_manager import _is_oc as _real_is_oc
        return _real_is_oc()
    except Exception:
        return False
