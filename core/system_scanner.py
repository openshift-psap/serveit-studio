"""
ServeIt Studio System Scanner

Scans Kubernetes cluster for available resources (GPUs, RDMA NICs, nodes).
"""

import json
import logging
import re
from typing import Dict, List, Optional, Any
from dataclasses import dataclass, asdict
from core.k8s_utils import KubectlRunner
from core.utils import next_power_of_2
from core.cloud_constraints import CloudProvider, CloudConstraints

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

_STORAGE_MULT = {'Ki': 2**10, 'Mi': 2**20, 'Gi': 2**30, 'Ti': 2**40, 'Pi': 2**50, 'Ei': 2**60,
                 'K': 1000, 'M': 1000**2, 'G': 1000**3, 'T': 1000**4, 'P': 1000**5, 'E': 1000**6}


def _storage_gib(quantity) -> int:
    """Parse a Kubernetes storage quantity (Ki/Mi/Gi/Ti/.../bytes) into GiB."""
    import re as _re
    m = _re.match(r'^([0-9]+(?:\.[0-9]+)?)([KMGTPE]i?)?$', str(quantity or '').strip())
    if not m:
        return 0
    value = float(m.group(1))
    unit = m.group(2) or ''
    mult = _STORAGE_MULT.get(unit, 1)
    gib = (value * mult) / (2**30)
    return int(gib + 0.5)



@dataclass
class NetworkInterface:
    """Network interface information."""
    name: str
    type: str  # ethernet, infiniband, roce
    vendor: str  # Mellanox, Intel, Broadcom, etc.
    model: str  # ConnectX-5, ConnectX-6, mlx5, etc.
    count: int  # Physical NIC count (not device plugin pool size)
    pool_size: int = 0  # Device plugin pool size from allocatable (e.g., rdmaHcaMax)
    speed_gbps: float = 0.0  # Per-port link speed in Gbps (0 = unknown)

@dataclass
class NodeResources:
    """Resources available on a single node."""
    name: str
    gpus: int
    gpu_type: str  # e.g., "nvidia.com/gpu", "amd.com/gpu"
    gpu_vendor: str  # e.g., "NVIDIA", "AMD", "Intel"
    gpu_model: str  # e.g., "H100-80GB-HBM3", "A100-SXM4-80GB"
    gpu_memory_mb: int  # Total GPU VRAM in MB
    cpu_cores: int  # Total CPU cores
    cpu_model: str  # CPU model name
    memory_gb: int  # Total RAM in GB
    has_rdma: bool
    rdma_devices: List[str]
    network_interfaces: List[NetworkInterface]
    labels: Dict[str, str]
    status: str = 'Unknown'  # Ready, NotReady, Unknown
    numa_nodes: int = 1  # Number of NUMA nodes
    gpu_memory_source: str = 'unknown'  # nvidia-label, coreweave-label, estimated, or no-gpu


@dataclass
class StorageClassInfo:
    """Storage class information."""
    name: str
    provisioner: str
    reclaim_policy: str
    volume_binding_mode: str
    allow_volume_expansion: bool
    is_local: bool = False  # True for local-disk/hostPath provisioners
    gpu_nodes_covered: int = 0  # How many GPU nodes have available PVs for this SC
    access_mode: str = 'ReadWriteOnce'  # Inferred: ReadWriteOnce or ReadWriteMany
    local_path: str = ''  # hostPath base directory for local-disk SCs (e.g. /var/hpvolumes/local-nvme)

@dataclass
class ClusterResources:
    """Aggregated cluster resources."""
    total_gpus: int
    gpus_per_node: Dict[str, int]
    max_gpus_per_node: int
    min_gpus_per_node: int
    total_gpu_memory_gb: int  # Total GPU VRAM across cluster in GB
    gpu_memory_per_gpu_mb: int  # Average VRAM per GPU in MB
    total_cpu_cores: int
    total_memory_gb: int
    node_count: int
    gpu_node_count: int  # Number of nodes with GPUs
    has_rdma: bool
    rdma_capable_nodes: int
    gpu_type: str
    gpu_vendor: str  # Most common GPU vendor
    gpu_model: str  # Most common GPU model
    total_network_interfaces: int
    network_interfaces_by_type: Dict[str, int]  # e.g., {'infiniband': 3, 'roce': 2, 'ethernet': 4}
    network_interfaces_by_vendor: Dict[str, int]  # e.g., {'mellanox': 5, 'intel': 2}
    storage_classes: List[StorageClassInfo]
    nodes: List[NodeResources]
    cloud_provider: CloudProvider = CloudProvider.UNKNOWN  # Detected cloud provider
    cpu_model: str = 'unknown'  # CPU model name or vendor
    host_model: str = 'unknown'  # Host/instance type
    nic_models: List[str] = None  # List of NIC model names
    nic_speeds: Dict[str, float] = None  # NIC name -> speed in Gbps
    persistent_volume_claims: Optional[Dict[str, Any]] = None  # PVCs in the scanner's namespace

    def get_max_tp(self) -> int:
        """Get maximum tensor parallelism value based on max GPUs per node."""
        return self.max_gpus_per_node

    def get_tp_options(self) -> List[int]:
        """Get available TP options (powers of 2 up to max_gpus_per_node)."""
        options = []
        tp = 1
        while tp <= self.max_gpus_per_node:
            options.append(tp)
            tp *= 2
        return options

    def get_multi_node_tp_options(self) -> List[int]:
        """Get TP options that span multiple nodes (powers of 2 from 2*gpus_per_node up to total_gpus)."""
        if self.gpu_node_count < 2 or self.max_gpus_per_node <= 0:
            return []
        options = []
        tp = self.max_gpus_per_node * 2
        while tp <= self.total_gpus:
            options.append(tp)
            tp *= 2
        return options

    def estimate_model_gpu_requirement(self, model_size_gb: float, dtype: str = 'fp16',
                                        is_moe: bool = False,
                                        model_config: dict = None,
                                        seq_len: int = 0,
                                        min_concurrency: int = 4,
                                        extra_reserve_pct: float = 0.0,
                                        gpu_memory_utilization: float = 0.80,
                                        gpu_memory_per_gpu_mb: Optional[int] = None) -> int:
        """
        Estimate minimum number of GPUs needed to load a model AND serve
        a workload with reasonable concurrency.

        Accounts for:
        - Model weights
        - Framework/CUDA overhead (5% of VRAM)
        - KV cache for min_concurrency users at seq_len tokens each
        - gpu_memory_utilization budget (vLLM only uses this fraction of VRAM)

        Args:
            model_size_gb: Model weight size in GB
            dtype: Weight data type (fp16, fp8)
            is_moe: MoE model flag (unused, kept for API compat)
            model_config: Model config dict from HuggingFace (for KV cache sizing)
            seq_len: Total sequence length per user (ISL + OSL)
            min_concurrency: Minimum concurrent users to support (default 4)
            gpu_memory_utilization: vLLM memory budget fraction (0.80 for prefill, 0.90 for decode)

        Returns:
            Minimum number of GPUs required (power of 2)
        """
        gpu_memory_gb = (gpu_memory_per_gpu_mb if gpu_memory_per_gpu_mb is not None
                         else self.gpu_memory_per_gpu_mb) / 1024

        # Framework/CUDA overhead: ~5% of VRAM
        overhead_gb = gpu_memory_gb * 0.05

        # KV cache requirement from model architecture and workload
        kv_cache_gb = 0
        if model_config and seq_len > 0 and min_concurrency > 0:
            layers = model_config.get('num_hidden_layers', 0)
            kv_heads = model_config.get('num_key_value_heads')
            if kv_heads is None:
                kv_heads = model_config.get('num_attention_heads', 0)
            hidden_size = model_config.get('hidden_size', 0)
            num_attention_heads = model_config.get('num_attention_heads', 1)
            head_dim = model_config.get('head_dim', hidden_size // num_attention_heads if num_attention_heads else 128)

            # 2 tensors (K + V) × layers × kv_heads × head_dim × dtype_bytes per token
            kv_dtype_bytes = 1 if dtype == 'fp8' else 2
            bytes_per_token = 2 * layers * kv_heads * head_dim * kv_dtype_bytes
            total_tokens = seq_len * min_concurrency
            kv_cache_gb = (bytes_per_token * total_tokens) / (1024 ** 3)

        required_memory_gb = model_size_gb + overhead_gb + kv_cache_gb
        # User-specified extra safety margin
        if extra_reserve_pct > 0:
            required_memory_gb *= (1 + extra_reserve_pct / 100.0)
        usable_gpu_memory_gb = gpu_memory_gb * gpu_memory_utilization
        min_gpus = int(required_memory_gb / usable_gpu_memory_gb) + 1

        tp = next_power_of_2(min_gpus)

        # Check if model fits in a single node
        if tp > self.max_gpus_per_node:
            raise ValueError(
                f"Model requires TP={tp} but cluster only has {self.max_gpus_per_node} GPUs per node. "
                f"Model is too large for this cluster."
            )

        return tp


class SystemScanner:
    """Scans Kubernetes cluster for available resources."""

    def __init__(self, namespace: str = 'serveit', kubeconfig: Optional[str] = None):
        """
        Initialize SystemScanner.

        Args:
            namespace: Kubernetes namespace to scan
            kubeconfig: Path to kubeconfig file (uses default if None)
        """
        self.namespace = namespace
        # A separate read-only credential prevents inventory scans from using
        # the workload provisioner's write privileges. Explicit credentials
        # (used by launcher scans) always take precedence.
        import os
        scan_config = kubeconfig or os.environ.get('SERVEIT_SCAN_KUBECONFIG')
        self.kubectl = KubectlRunner(kubeconfig=scan_config, namespace=namespace)

    def _get_gpu_count(self, node_data: Dict) -> tuple[int, str, str, str]:
        """
        Extract GPU count, type, vendor, and model from node data.

        Args:
            node_data: Node data from kubectl

        Returns:
            Tuple of (gpu_count, gpu_type, gpu_vendor, gpu_model)
        """
        allocatable = node_data.get('status', {}).get('allocatable', {})
        labels = node_data.get('metadata', {}).get('labels', {})

        gpu_vendor = 'unknown'
        gpu_model = 'unknown'

        # Check for NVIDIA GPUs — device plugin (allocatable) or DRA (NFD labels)
        nvidia_gpu_count = int(allocatable.get('nvidia.com/gpu', 0))
        if nvidia_gpu_count == 0:
            nvidia_gpu_count = int(labels.get('nvidia.com/gpu.count', 0))

        if nvidia_gpu_count > 0:
            gpu_count = nvidia_gpu_count
            gpu_vendor = 'NVIDIA'
            gpu_type = 'nvidia.com/gpu'
            if labels.get('nvidia.com/dra-kubelet-plugin') == 'true':
                gpu_type = 'nvidia.com/gpu (DRA)'

            gpu_product = labels.get('nvidia.com/gpu.product', '')
            if gpu_product:
                gpu_model = gpu_product.replace('-', ' ')
                for prefix in ['NVIDIA ', 'AMD ', 'Intel ']:
                    if gpu_model.startswith(prefix):
                        gpu_model = gpu_model[len(prefix):]
                        break
            else:
                for label_key, label_value in labels.items():
                    if 'gpu' in label_key.lower() and any(x in label_value.upper() for x in ['H100', 'H200', 'B200', 'A100', 'V100', 'T4', 'L4', 'L40', 'A10']):
                        gpu_model = label_value
                        break

            return gpu_count, gpu_type, gpu_vendor, gpu_model

        # Check for AMD GPUs
        if 'amd.com/gpu' in allocatable:
            gpu_count = int(allocatable['amd.com/gpu'])
            gpu_vendor = 'AMD'

            # Try to get AMD GPU model
            for label_key, label_value in labels.items():
                if 'gpu' in label_key.lower() or 'amd' in label_key.lower():
                    if any(x in label_value.upper() for x in ['MI300', 'MI250', 'MI210', 'MI100']):
                        gpu_model = label_value
                        break

            return gpu_count, 'amd.com/gpu', gpu_vendor, gpu_model

        # Check for Intel GPUs
        if 'gpu.intel.com/i915' in allocatable:
            gpu_count = int(allocatable['gpu.intel.com/i915'])
            gpu_vendor = 'Intel'

            # Try to get Intel GPU model
            for label_key, label_value in labels.items():
                if 'gpu' in label_key.lower() or 'intel' in label_key.lower():
                    if any(x in label_value.upper() for x in ['ATS', 'PVC', 'FLEX']):
                        gpu_model = label_value
                        break

            return gpu_count, 'gpu.intel.com/i915', gpu_vendor, gpu_model

        return 0, 'unknown', 'unknown', 'unknown'

    def _get_cpu_model(self, node_data: Dict) -> str:
        """
        Extract CPU model from node labels.

        Args:
            node_data: Node data from kubectl

        Returns:
            CPU model string
        """
        labels = node_data.get('metadata', {}).get('labels', {})

        # CoreWeave-specific CPU labels
        cw_cpu_family = labels.get('cpu.coreweave.cloud/family', '').strip()
        cw_cpu_cores = labels.get('cpu.coreweave.cloud/cores', '').strip()
        if cw_cpu_family:
            cpu_name = cw_cpu_family.capitalize()
            if cw_cpu_cores:
                return f'Intel {cpu_name} ({cw_cpu_cores} cores)'
            return f'Intel {cpu_name}'

        # Standard NFD labels
        cpu_vendor = labels.get('feature.node.kubernetes.io/cpu-model.vendor_id', '').strip()
        cpu_family = labels.get('feature.node.kubernetes.io/cpu-model.family', '').strip()
        cpu_model_id = labels.get('feature.node.kubernetes.io/cpu-model.id', '').strip()

        if not cpu_vendor:
            return 'unknown'

        if cpu_vendor in ('GenuineIntel', 'Intel') and cpu_family == '6':
            if cpu_model_id == '143':
                return 'Intel Xeon (Sapphire Rapids)'
            elif cpu_model_id in ['106', '108']:
                return 'Intel Xeon (Ice Lake)'
            elif cpu_model_id == '85':
                return 'Intel Xeon (Cascade Lake)'
            elif cpu_model_id == '79':
                return 'Intel Xeon (Broadwell)'
            else:
                return f'Intel Xeon (Family {cpu_family}, Model {cpu_model_id})'
        elif cpu_vendor in ('AuthenticAMD', 'AMD'):
            return f'AMD (Family {cpu_family}, Model {cpu_model_id})'

        return cpu_vendor

    def _check_rdma_support(self, node_data: Dict) -> tuple[bool, List[str]]:
        """
        Check if node has RDMA support.

        Args:
            node_data: Node data from kubectl

        Returns:
            Tuple of (has_rdma, rdma_device_list)
        """
        allocatable = node_data.get('status', {}).get('allocatable', {})
        rdma_devices = []

        # Check for RDMA resources (rdma/ib, nvidia.com/roce, etc.)
        for key in allocatable.keys():
            key_lower = key.lower()
            if 'rdma' in key_lower or 'roce' in key_lower or ('ib' in key_lower and '/' in key):
                rdma_devices.append(key)

        # Also check node labels for RDMA capability
        if not rdma_devices:
            labels = node_data.get('metadata', {}).get('labels', {})
            for lk, lv in labels.items():
                if 'rdma.capable' in lk and lv == 'true':
                    rdma_devices.append('rdma-capable (label)')
                    break

        return len(rdma_devices) > 0, rdma_devices

    def _detect_network_interfaces(self, node_data: Dict) -> List[NetworkInterface]:
        """
        Detect network interfaces from node allocatable resources.

        Args:
            node_data: Node data from kubectl

        Returns:
            List of NetworkInterface objects
        """
        allocatable = node_data.get('status', {}).get('allocatable', {})
        labels = node_data.get('metadata', {}).get('labels', {})
        interfaces = []

        # Check allocatable resources for network devices
        for key, value in allocatable.items():
            interface_name = None
            interface_type = 'unknown'
            vendor = 'unknown'
            model = 'unknown'

            # Detect InfiniBand/RoCE devices
            if 'rdma' in key.lower() or 'ib' in key.lower() or 'infiniband' in key.lower() or 'roce' in key.lower():
                interface_name = key
                if 'roce' in key.lower():
                    interface_type = 'RoCE'
                elif 'ib' in key.lower() or 'infiniband' in key.lower():
                    interface_type = 'InfiniBand'
                else:
                    interface_type = 'RDMA'

                # Detect vendor and model from key name
                key_lower = key.lower()
                if 'mlx5' in key_lower:
                    vendor = 'Mellanox'
                    model = 'ConnectX-5/6/7 (mlx5)'
                elif 'mlx4' in key_lower:
                    vendor = 'Mellanox'
                    model = 'ConnectX-3/4 (mlx4)'
                elif 'mlx' in key_lower or 'mellanox' in key_lower:
                    vendor = 'Mellanox'
                    model = 'ConnectX Series'
                elif 'nvidia.com/roce' in key_lower:
                    vendor = 'Mellanox'
                    model = 'VirtIO RoCE'
                elif 'intel' in key_lower:
                    vendor = 'Intel'
                    if 'e810' in key_lower:
                        model = 'E810'
                    elif 'x722' in key_lower:
                        model = 'X722'
                elif 'broadcom' in key_lower or 'bcm' in key_lower:
                    vendor = 'Broadcom'

                # Check labels for additional vendor/model info
                for label_key, label_value in labels.items():
                    if 'network' in label_key.lower() or 'nic' in label_key.lower() or 'rdma' in label_key.lower():
                        if 'mellanox' in label_value.lower():
                            vendor = 'Mellanox'
                            if 'connectx-6' in label_value.lower():
                                model = 'ConnectX-6'
                            elif 'connectx-7' in label_value.lower():
                                model = 'ConnectX-7'
                            elif 'connectx-5' in label_value.lower():
                                model = 'ConnectX-5'
                        elif 'intel' in label_value.lower():
                            vendor = 'Intel'

                # For generic "rdma/ib" resources (e.g., CoreWeave), infer from
                # RDMA capability labels and GPU family — H100/H200 nodes
                # typically have Mellanox ConnectX-7 NICs
                if vendor == 'unknown' and key == 'rdma/ib':
                    rdma_available = labels.get('feature.node.kubernetes.io/custom-rdma.available', '')
                    gpu_family = labels.get('nvidia.com/gpu.family', '')
                    if rdma_available == 'true' or gpu_family in ('hopper', 'blackwell'):
                        vendor = 'NVIDIA/Mellanox'
                        model = 'ConnectX-7'

            # Detect Ethernet devices
            elif 'net' in key.lower() and 'nvidia.com/gpu' not in key:
                interface_name = key
                interface_type = 'Ethernet'

                # Check labels for vendor info
                for label_key, label_value in labels.items():
                    if 'network' in label_key.lower() or 'nic' in label_key.lower():
                        if 'mellanox' in label_value.lower() or 'mlx' in label_value.lower():
                            vendor = 'Mellanox'
                        elif 'intel' in label_value.lower():
                            vendor = 'Intel'
                        elif 'broadcom' in label_value.lower():
                            vendor = 'Broadcom'

            if interface_name:
                # Parse pool size from allocatable (device plugin virtual count, NOT physical NICs)
                try:
                    pool_size = int(value)
                except (ValueError, TypeError):
                    pool_size = 1

                # Detect actual physical NIC count
                physical_count = self._count_physical_nics(node_data, interface_name, interface_type)

                # Unknown until a negotiated rate can be read.
                speed = 0.0

                interfaces.append(NetworkInterface(
                    name=interface_name,
                    type=interface_type,
                    vendor=vendor,
                    model=model,
                    count=physical_count,
                    pool_size=pool_size,
                    speed_gbps=speed
                ))

        return interfaces

    @staticmethod
    def _read_rdma_port_rates(runner, pod):
        """Return (rates, source) where source is 'ib-sysfs' or 'netdev'.

        netdev (plain Ethernet link speed) is a *fallback* of unknown fabric
        semantics — callers must not apply it to IB-typed NICs."""
        meta = pod['metadata']
        try:
            result = runner.run(['exec', meta['name'], '-n', meta['namespace'], '--', 'sh', '-c',
                'for f in /sys/class/infiniband/*/ports/*/rate; do [ -r "$f" ] && cat "$f"; done'],
                check=False, timeout=5)
        except Exception:
            return [], 'none'
        rates = [float(m.group(1)) for line in result.stdout.splitlines()
                 if (m := re.match(r'\s*(\d+(?:\.\d+)?)\s+Gb/sec\b', line))
                 and float(m.group(1)) > 0]
        if result.returncode == 0 and rates:
            return rates, 'ib-sysfs'
        # Fallback for non-IB fabrics (e.g. Ethernet/RoCE on plain netdevs):
        # read host netdev link speeds; keep only rail-class links (>=25G),
        # since container veths are typically 10G and carry no fabric meaning.
        try:
            result = runner.run(['exec', meta['name'], '-n', meta['namespace'], '--', 'sh', '-c',
                'for f in /sys/class/net/*/speed; do [ -r "$f" ] && cat "$f"; done'],
                check=False, timeout=5)
        except Exception:
            return [], 'none'
        if result.returncode:
            return [], 'none'
        netdev_rates = []
        for line in result.stdout.splitlines():
            try:
                mbps = float(line.strip())
            except ValueError:
                continue
            if mbps >= 25000:  # Mbits/s -> 25G rail class or faster
                netdev_rates.append(mbps / 1000.0)
        return netdev_rates, 'netdev'

    @staticmethod
    def _uniform_port_rate(measured, expected):
        if measured and len(measured) == expected and len(set(measured)) == 1:
            return measured[0]
        return None

    def _rdma_port_rates(self, kubectl=None):
        """Read negotiated port rates visible to running pods.

        No probe pods or GPU allocations are created. IB sysfs rates are
        read from any running pod that yields them (the workload pod sees
        host infiniband sysfs even inside the container); checking every
        pod covers multi-node clusters where several pods see the host.
        Missing permissions or inaccessible sysfs leave rates unknown
        rather than guessing a speed.
        """
        rates = {}
        runner = kubectl or self.kubectl
        try:
            pods = runner.run_json(['get', 'pods', '-n', self.namespace])
            # Prefer ServeIt's own workload pod but accept any pod whose
            # sysfs yields rates (gaie pods etc.) — exec failures are cheap.
            pod_items = pods.get('items', [])
            pod_items.sort(key=lambda p: 0 if (p.get('metadata', {}).get('labels', {}).get('app') == 'serveit-workload') else 1)
            probed = 0
            for pod in pod_items:
                if probed >= 3 and rates:
                    break
                node = pod.get('spec', {}).get('nodeName')
                if not node or pod.get('status', {}).get('phase') != 'Running':
                    continue
                meta = pod['metadata']
                if meta.get('namespace') != self.namespace:
                    continue
                if node in rates:
                    continue
                probed += 1
                try:
                    values, source = self._read_rdma_port_rates(runner, pod)
                except Exception:
                    continue
                if values:
                    rates[node] = (values, source)
        except Exception as exc:
            logger.debug('RDMA port-rate discovery unavailable: %s', exc)
        return rates

    @staticmethod
    def _apply_node_rates(node, measured, source):
        """Apply a uniform measured rate to the node's RDMA/RoCE NICs.

        The same physical ports usually appear as two virtual groups (device
        plugin + DRA names) with identical counts — both describe the same
        hardware, so every RDMA/RoCE entry whose count matches the measured
        rate applies.  Never overwrites an existing speed.

        Non-uniform measurements apply the *slowest* rail (never claim a
        fabric faster than its weakest measured member) and log a warning.
        netdev-derived rates are never applied to IB-typed NICs."""
        if not measured:
            return False
        rate = measured[0] if len(set(measured)) == 1 else min(measured)
        if len(set(measured)) != 1:
            logger.warning(
                f"NIC speed(s) {sorted(set(measured))}Gb/s on {node.name} are non-uniform; "
                f"applying {rate}Gb/s (slowest) as a conservative floor")
        ib_typed = any(nic.type.lower() == 'infiniband' for nic in node.network_interfaces)
        if source.startswith('netdev') and ib_typed:
            logger.debug(
                f"Skipping netdev-derived speed for {node.name}: node has IB-typed NICs; "
                "plain Ethernet link speed says nothing about the IB fabric")
            return False
        nics = [nic for nic in node.network_interfaces
                if nic.type.lower() in ('roce', 'infiniband', 'rdma')
                and not nic.speed_gbps and nic.count == len(measured)]
        for nic in nics:
            nic.speed_gbps = rate
        if nics:
            logger.info(f"NIC speed {rate}Gbps applied to {node.name} from {source}")
            return True
        return False

    def enrich_rdma_port_rates(self, nodes, kubectl=None):
        """Fill NIC speeds from sysfs reads; fill identical sibling GPU
        nodes from covered siblings (same GPU model + count)."""
        rates = self._rdma_port_rates(kubectl)  # node -> (values, source)
        gpu_nodes = [n for n in nodes if n.gpus]
        # Group identical GPU nodes — identical hardware implies identical NICs
        by_hw = {}
        for node in gpu_nodes:
            by_hw.setdefault((node.gpu_model, node.gpus), []).append(node)

        for (_model, _gpus), group in by_hw.items():
            measured = None
            source_node = None
            measured_source = None
            for node in group:
                if rates.get(node.name):
                    measured, measured_source = rates[node.name]
                    source_node = node.name
                    break
            for node in group:
                if measured and node.name == source_node:
                    self._apply_node_rates(node, measured, measured_source or 'sysfs rate')
                elif measured:
                    if self._apply_node_rates(node, measured, f'{measured_source or "sysfs"} sibling node {source_node} (identical hardware)'):
                        logger.warning(f"NIC speed assumed for {node.name} from sibling {source_node} (identical GPU model/count); no sysfs read possible on that node")

    def _count_physical_nics(self, node_data: Dict, resource_name: str, interface_type: str) -> int:
        """
        Detect the number of physical NICs behind an RDMA device plugin resource.

        The device plugin allocatable (e.g., rdma/ib: 64) is a virtual pool size,
        not the physical NIC count. This method uses multiple strategies to find
        the real count.

        Strategies (in priority order):
        1. IB port labels — count distinct port identifiers in node labels
        2. Total IB speed ÷ per-port speed — from node speed labels
        3. RDMA shared device plugin ConfigMap — parse configList
        4. Fallback — use GPUs per node (1:1 GPU:NIC is standard on modern GPU servers)

        Works on CoreWeave, OpenShift, and bare metal.
        """
        labels = node_data.get('metadata', {}).get('labels', {})

        # Strategy 1: Count distinct IB port labels
        # Matches patterns like: *.ibp0.*, *.ib0.*, *.port0.*, etc.
        # Works for CoreWeave (ib.coreweave.cloud/neighbors.current.ibp0..ibp7)
        # Works for OpenShift with NFD (feature.node.kubernetes.io/network-sriov.device-*)
        if interface_type in ('InfiniBand', 'RoCE', 'RDMA'):
            ib_ports = set()
            import re
            for label_key in labels:
                # CoreWeave pattern: *.ibpN.* or *.ibN.*
                match = re.search(r'\.ibp?(\d+)\.', label_key)
                if match:
                    ib_ports.add(match.group(1))
                # OpenShift/generic pattern: *sriov.device-* or *rdma-device-*
                match = re.search(r'sriov\.device-(\d+)', label_key)
                if match:
                    ib_ports.add(match.group(1))

            if ib_ports:
                count = len(ib_ports)
                logger.info(f"Physical NIC count from port labels: {count} ports detected")
                return count

        # Strategy 2: Total speed ÷ per-port speed
        # CoreWeave: ib.coreweave.cloud/speed: 3200G → 3200/400 = 8 ports
        # OpenShift: may have similar labels
        total_speed = 0
        for label_key, label_value in labels.items():
            if label_key in ('ib.coreweave.cloud/speed', 'ib.coreweave.cloud/speed.current',
                             'ib.coreweave.cloud/speed.expected'):
                speed_str = label_value.rstrip('Gg')
                try:
                    total_speed = int(speed_str)
                    break
                except ValueError:
                    pass

        if total_speed > 0:
            per_port = 400  # NDR default
            gpu_family = labels.get('nvidia.com/gpu.family', '')
            if gpu_family == 'ampere':
                per_port = 200  # HDR
            count = total_speed // per_port
            if count > 0:
                logger.info(f"Physical NIC count from speed: {total_speed}G / {per_port}G = {count} ports")
                return count

        # Strategy 3: RDMA shared device plugin ConfigMap
        count = self._count_nics_from_device_plugin_config(resource_name)
        if count > 0:
            return count

        # Strategy 4: Fallback — GPUs per node (1:1 GPU:NIC is standard)
        allocatable = node_data.get('status', {}).get('allocatable', {})
        gpu_count = 0
        for key, val in allocatable.items():
            if 'gpu' in key.lower() and 'nvidia' in key.lower():
                try:
                    gpu_count = int(val)
                except ValueError:
                    pass
        if gpu_count > 0:
            logger.info(f"Physical NIC count from GPU count fallback: {gpu_count} (1:1 GPU:NIC assumed)")
            return gpu_count

        # Last resort
        logger.warning(f"Could not determine physical NIC count for {resource_name}, defaulting to 1")
        return 1

    def _count_nics_from_device_plugin_config(self, resource_name: str) -> int:
        """
        Try to find and parse the RDMA shared device plugin ConfigMap
        to determine the number of physical NICs.

        The k8s-rdma-shared-dev-plugin stores its config in a ConfigMap
        with a configList. Each entry in configList with a different
        resourceName maps to a separate allocatable resource. If there
        are multiple entries, the physical count = number of entries
        matching this resource.
        """
        try:
            result = self.kubectl.run(
                ['get', 'daemonset', '--all-namespaces', '-o', 'json'],
                check=False
            )
            if result.returncode != 0:
                return 0

            import json as json_mod
            ds_data = json_mod.loads(result.stdout)

            for ds in ds_data.get('items', []):
                ds_ns = ds['metadata']['namespace']

                # Find RDMA shared device plugin DaemonSets
                is_rdma_dp = False
                for container in ds['spec']['template']['spec'].get('containers', []):
                    image = container.get('image', '')
                    if 'rdma-shared' in image or 'rdma_shared' in image:
                        is_rdma_dp = True
                        break

                if not is_rdma_dp:
                    continue

                # Find ConfigMap volumes
                for volume in ds['spec']['template']['spec'].get('volumes', []):
                    cm_ref = volume.get('configMap', {})
                    cm_name = cm_ref.get('name', '')
                    if not cm_name:
                        continue

                    cm_result = self.kubectl.run(
                        ['get', 'configmap', cm_name, '-n', ds_ns, '-o', 'json'],
                        check=False
                    )
                    if cm_result.returncode != 0:
                        continue

                    cm_data = json_mod.loads(cm_result.stdout)
                    config_json = cm_data.get('data', {}).get('config.json', '')
                    if not config_json:
                        continue

                    config = json_mod.loads(config_json)
                    config_list = config.get('configList', [])

                    # Count entries matching this resource name
                    # resource_name is like "rdma/ib", config entry has "resourceName": "ib"
                    resource_suffix = resource_name.split('/')[-1] if '/' in resource_name else resource_name

                    matching = [e for e in config_list if e.get('resourceName') == resource_suffix]
                    if matching:
                        # Multiple config entries = multiple distinct resources
                        # Single entry = shared pool (physical count unknown from config alone)
                        if len(config_list) > 1:
                            count = len(matching)
                            logger.info(f"Physical NIC count from device plugin config: {count} entries for {resource_suffix}")
                            return count
                        # Single entry — can't determine physical count from config
                        logger.info(f"Single RDMA device plugin entry for {resource_suffix}, rdmaHcaMax={matching[0].get('rdmaHcaMax', '?')}")
                        return 0

        except Exception as e:
            logger.debug(f"Could not read RDMA device plugin config: {e}")

        return 0

    def _get_cpu_memory(self, node_data: Dict) -> tuple[int, int]:
        """
        Extract CPU and memory from node data.

        Args:
            node_data: Node data from kubectl

        Returns:
            Tuple of (cpu_cores, memory_gb)
        """
        allocatable = node_data.get('status', {}).get('allocatable', {})

        # Parse CPU (can be in cores like "32" or with suffix like "32000m")
        cpu_str = allocatable.get('cpu', '0')
        if 'm' in cpu_str:  # milliCPU
            cpu_cores = int(cpu_str.replace('m', '')) // 1000
        else:
            cpu_cores = int(cpu_str)

        # Parse memory (usually in Ki, Mi, Gi)
        memory_str = allocatable.get('memory', '0Ki')
        if 'Ki' in memory_str:
            memory_gb = int(memory_str.replace('Ki', '')) / (1024 * 1024)
        elif 'Mi' in memory_str:
            memory_gb = int(memory_str.replace('Mi', '')) / 1024
        elif 'Gi' in memory_str:
            memory_gb = int(memory_str.replace('Gi', ''))
        else:
            memory_gb = 0

        return cpu_cores, int(memory_gb)

    def _estimate_gpu_memory(self, gpu_type: str, gpu_count: int, node_labels: Dict[str, str]) -> int:
        """
        Estimate GPU VRAM based on GPU type and node labels.

        Args:
            gpu_type: Type of GPU
            gpu_count: Number of GPUs
            node_labels: Node labels that might contain GPU info

        Returns:
            Total GPU memory in MB
        """
        # Prefer exact VRAM from nvidia labels (MB)
        gpu_memory_label = node_labels.get('nvidia.com/gpu.memory', '')
        if gpu_memory_label:
            try:
                per_gpu_mb = int(gpu_memory_label)
                logger.info(f"GPU VRAM from nvidia.com/gpu.memory label: {per_gpu_mb} MB per GPU")
                return per_gpu_mb * gpu_count
            except ValueError:
                pass

        # Try CoreWeave vram label (GB)
        cw_vram = node_labels.get('gpu.nvidia.com/vram', '')
        if cw_vram:
            try:
                per_gpu_gb = int(cw_vram)
                logger.info(f"GPU VRAM from gpu.nvidia.com/vram label: {per_gpu_gb} GB per GPU")
                return per_gpu_gb * 1024 * gpu_count
            except ValueError:
                pass

        # Fall back to the SKU catalog — exact product match, no guessing
        from core.gpu_catalog import match_gpu
        sku = match_gpu(node_labels.get('nvidia.com/gpu.product', ''))
        if sku is not None:
            logger.info(f"GPU SKU match ({sku.id}, {sku.source}): {sku.vram_mb} MB per GPU")
            return sku.vram_mb * gpu_count

        if gpu_count > 0:
            logger.warning(f"Unrecognized GPU product {node_labels.get('nvidia.com/gpu.product')!r}; "
                           f"assuming 80GB per GPU")
        return 81920 * gpu_count

    def scan_nodes(self) -> List[NodeResources]:
        """
        Scan all nodes in the cluster for GPU and RDMA resources.
        Tries to read from hardware-discovery ConfigMaps first, falls back to node allocatable.

        Returns:
            List of NodeResources
        """
        logger.info("Scanning nodes in cluster...")

        nodes_data = self.kubectl.run_json(['get', 'nodes'])
        nodes = []
        # DRA exposes node-local NIC identities even when allocatable RDMA
        # resources are zero. Speed is used only when advertised explicitly.
        dra_nics = {}
        port_rates = self._rdma_port_rates()
        try:
            slices = self.kubectl.run_json(['get', 'resourceslices'])
            for item in slices.get('items', []):
                spec = item.get('spec', {})
                if spec.get('driver') != 'dra.net' or not spec.get('nodeName'):
                    continue
                for device in spec.get('devices', []):
                    attrs = device.get('attributes', {})
                    if not attrs.get('dra.net/rdma', {}).get('bool'):
                        continue
                    def value(key, default=''):
                        field = attrs.get('dra.net/' + key, {})
                        return field.get('string', field.get('int', default))
                    speed = value('speedGbps', 0) or 0
                    try:
                        speed = float(speed)
                    except (ValueError, TypeError):
                        speed = 0
                    encap = value('encapsulation').lower()
                    if encap == 'ether':
                        nic_type = 'RoCE'
                    elif encap in ('infiniband', 'ib', 'ibu'):
                        nic_type = 'InfiniBand'
                    else:
                        # Unrecognized encapsulation — cannot distinguish RoCE from IB
                        nic_type = 'RDMA'
                    dra_nics.setdefault(spec['nodeName'], []).append({
                        'type': nic_type,
                        'vendor': value('pciVendor', 'unknown'),
                        'model': value('pciDevice', 'unknown'),
                        'numa': value('numaNode', None), 'speed': speed,
                    })
        except Exception as exc:
            logger.debug('DRA ResourceSlice discovery unavailable: %s', exc)

        for node_data in nodes_data.get('items', []):
            node_name = node_data['metadata']['name']
            labels = node_data['metadata'].get('labels', {})

            # Node allocatable + GPU-operator labels (the hardware-discovery
            # DaemonSet ConfigMap path was never wired up and has been removed)
            gpu_count, gpu_type, gpu_vendor, gpu_model = self._get_gpu_count(node_data)
            cpu_cores, memory_gb = self._get_cpu_memory(node_data)
            cpu_model = self._get_cpu_model(node_data)
            gpu_memory_mb = self._estimate_gpu_memory(gpu_type, gpu_count, labels)
            memory_source = 'no-gpu' if gpu_count == 0 else 'estimated'
            if gpu_count > 0:
                for key, source in (('nvidia.com/gpu.memory', 'nvidia-label'),
                                    ('gpu.nvidia.com/vram', 'coreweave-label')):
                    try:
                        if int(labels.get(key, 0)) > 0:
                            memory_source = source
                            break
                    except (ValueError, TypeError):
                        pass
            has_rdma, rdma_devices = self._check_rdma_support(node_data)
            network_interfaces = self._detect_network_interfaces(node_data)
            numa_nodes = 1
            if dra_nics.get(node_name):
                discovered = dra_nics[node_name]
                groups = {}
                measured = port_rates.get(node_name, [])
                rate = self._uniform_port_rate(measured, len(discovered))
                if rate is not None and all(not nic['speed'] for nic in discovered):
                    for nic in discovered:
                        nic['speed'] = rate
                for nic in discovered:
                    key = (nic['type'], nic['vendor'], nic['model'], nic['speed'])
                    groups[key] = groups.get(key, 0) + 1
                network_interfaces += [NetworkInterface(name='dra.net', type=k[0], vendor=k[1],
                                                        model=k[2], count=count, speed_gbps=k[3])
                                       for k, count in groups.items()]
                has_rdma = True
                numa = {nic['numa'] for nic in discovered if nic['numa'] is not None}
                numa_nodes = len(numa) or 1

            # Extract node status from conditions
            node_status = 'Unknown'
            for cond in node_data.get('status', {}).get('conditions', []):
                if cond.get('type') == 'Ready':
                    node_status = 'Ready' if cond.get('status') == 'True' else 'NotReady'
                    break

            node_resources = NodeResources(
                name=node_name,
                gpus=gpu_count,
                gpu_type=gpu_type,
                gpu_vendor=gpu_vendor,
                gpu_model=gpu_model,
                gpu_memory_mb=gpu_memory_mb,
                gpu_memory_source=memory_source,
                cpu_cores=cpu_cores,
                cpu_model=cpu_model,
                memory_gb=memory_gb,
                numa_nodes=numa_nodes,
                has_rdma=has_rdma,
                rdma_devices=rdma_devices,
                network_interfaces=network_interfaces,
                labels=labels,
                status=node_status
            )

            nodes.append(node_resources)

            total_physical_nics = sum(nic.count for nic in network_interfaces)
            nic_summary = f"{total_physical_nics} NICs"
            if network_interfaces:
                nic_parts = []
                for nic in network_interfaces:
                    speed_str = f" {nic.speed_gbps}Gbps" if nic.speed_gbps > 0 else ""
                    pool_str = f" pool={nic.pool_size}" if nic.pool_size != nic.count else ""
                    nic_parts.append(f"{nic.count}× {nic.type}{speed_str}{pool_str}")
                nic_summary = f"{total_physical_nics} NICs ({', '.join(nic_parts)})"

            gpu_desc = f"{gpu_vendor} {gpu_model}" if gpu_model != 'unknown' else gpu_vendor
            logger.info(
                f"Node: {node_name}, GPUs: {gpu_count} × {gpu_desc}, "
                f"VRAM: {gpu_memory_mb}MB, CPU: {cpu_cores} cores, RAM: {memory_gb}GB, "
                f"RDMA: {has_rdma}, {nic_summary}"
            )

        return nodes

    def scan_storage_classes(self) -> List[StorageClassInfo]:
        """
        Scan available storage classes in the cluster.
        Detects local-disk provisioners and checks GPU node coverage.

        Returns:
            List of StorageClassInfo
        """
        logger.info("Scanning storage classes...")

        LOCAL_PROVISIONERS = {
            'kubernetes.io/no-provisioner', 'rancher.io/local-path',
            'microk8s.io/hostpath', 'openebs.io/local', 'local.csi.k8s.io',
            'kubevirt.io.hostpath-provisioner', 'kubevirt.io/hostpath-provisioner',
            'topolvm.io', 'topolvm.cybozu.com', 'topolvm.io/topolvm',
        }

        try:
            sc_data = self.kubectl.run_json(['get', 'storageclasses'])
            storage_classes = []

            # Get GPU node names for local disk coverage check
            gpu_nodes = set()
            try:
                r = self.kubectl.run([
                    'get', 'nodes', '-l', 'nvidia.com/gpu.present=true',
                    '-o', 'jsonpath={range .items[*]}{.metadata.name}{"\\n"}{end}'
                ], check=False)
                if r.returncode == 0:
                    gpu_nodes = {n.strip() for n in r.stdout.strip().splitlines() if n.strip()}
            except Exception:
                pass

            # Get PVs to check local disk availability per node
            pv_by_sc = {}
            try:
                pv_data = self.kubectl.run_json(['get', 'pv'])
                for pv in pv_data.get('items', []):
                    sc_name = pv.get('spec', {}).get('storageClassName', '')
                    phase = pv.get('status', {}).get('phase', '')
                    if phase != 'Available':
                        continue
                    # Extract node from nodeAffinity
                    na = pv.get('spec', {}).get('nodeAffinity', {})
                    terms = na.get('required', {}).get('nodeSelectorTerms', [])
                    for term in terms:
                        for expr in term.get('matchExpressions', []):
                            if expr.get('key') == 'kubernetes.io/hostname':
                                for node in expr.get('values', []):
                                    pv_by_sc.setdefault(sc_name, set()).add(node)
            except Exception:
                pass

            # Also check HPP backing PVCs for hostpath provisioners
            try:
                hpp_pvcs = self.kubectl.run_json(['get', 'pvc', '-n', 'hostpath-provisioner'])
                for pvc in hpp_pvcs.get('items', []):
                    sc_name = pvc.get('spec', {}).get('storageClassName', '')
                    phase = pvc.get('status', {}).get('phase', '')
                    if phase != 'Bound':
                        continue
                    # HPP PVC names contain the node name
                    pvc_name = pvc['metadata']['name']
                    for node in gpu_nodes:
                        short = node.split('.', 1)[0] if '.' in node else node
                        if short in pvc_name or node in pvc_name:
                            # Find which SC this HPP pool serves
                            for sc_item in sc_data.get('items', []):
                                prov = sc_item.get('provisioner', '')
                                if 'hostpath-provisioner' in prov:
                                    pv_by_sc.setdefault(sc_item['metadata']['name'], set()).add(node)
            except Exception:
                pass

            for sc in sc_data.get('items', []):
                name = sc['metadata']['name']
                provisioner = sc.get('provisioner', 'unknown')
                reclaim_policy = sc.get('reclaimPolicy', 'Delete')
                volume_binding_mode = sc.get('volumeBindingMode', 'Immediate')
                allow_expansion = sc.get('allowVolumeExpansion', False)
                is_local = provisioner in LOCAL_PROVISIONERS or provisioner.endswith('/local-path') or 'hostpath' in provisioner.lower()
                gpu_covered = len(pv_by_sc.get(name, set()) & gpu_nodes) if is_local and gpu_nodes else len(pv_by_sc.get(name, set())) if is_local else 0

                # Infer access mode from provisioner type
                RWX_PROVISIONERS = {'nfs', 'example.com/nfs', 'nfs.csi.k8s.io',
                    'openshift-storage.cephfs.csi.ceph.com', 'efs.csi.aws.com',
                    'file.csi.azure.com', 'filestore.csi.storage.gke.io',
                    'ibm.io/ibmc-file', 'ibm-spectrum-scale-csi',
                    'csi.vastdata.com',  # VAST — shared NVMe-over-fabric, native RWX
                }
                access_mode = 'ReadWriteMany' if (provisioner in RWX_PROVISIONERS or
                    'nfs' in provisioner.lower() or 'file' in provisioner.lower() or
                    'cephfs' in provisioner.lower() or 'spectrum-scale' in provisioner.lower() or
                    'vast' in provisioner.lower() or 'weka' in provisioner.lower() or
                    'lustre' in provisioner.lower() or 'gpfs' in provisioner.lower()
                ) else 'ReadWriteOnce'

                # Detect hostPath base for local provisioners
                local_path = ''
                if is_local and 'hostpath-provisioner' in provisioner.lower():
                    pool_name = sc.get('parameters', {}).get('storagePool', '')
                    if pool_name:
                        local_path = f'/var/hpvolumes/{pool_name}'
                # For no-provisioner (static PVs), read local_path from SC parameters
                if is_local and not local_path:
                    local_path = sc.get('parameters', {}).get('localPath', '')

                sc_info = StorageClassInfo(
                    name=name,
                    provisioner=provisioner,
                    reclaim_policy=reclaim_policy,
                    volume_binding_mode=volume_binding_mode,
                    allow_volume_expansion=allow_expansion,
                    is_local=is_local,
                    gpu_nodes_covered=gpu_covered,
                    access_mode=access_mode,
                    local_path=local_path
                )

                storage_classes.append(sc_info)
                local_tag = f" [LOCAL DISK - {gpu_covered}/{len(gpu_nodes)} GPU nodes]" if is_local else ""
                logger.info(f"StorageClass: {name} (provisioner: {provisioner}){local_tag}")

            return storage_classes

        except Exception as e:
            logger.warning(f"Failed to scan storage classes: {e}")
            return []

    def scan_pvcs(self) -> Dict[str, Any]:
        """Scan PVCs in the scanner's namespace.

        Returns a summary dict with total counts, per-phase/per-class
        breakdowns, aggregate capacity, and a bounded item list. Always
        returns a dict (on error the dict carries an 'error' key) so callers
        never have to special-case failure.
        """
        namespace = self.namespace or 'default'
        logger.info(f"Scanning persistent volume claims in namespace {namespace!r}...")
        summary: Dict[str, Any] = {'namespace': namespace, 'total': 0, 'by_phase': {},
                                   'by_storage_class': {}, 'total_capacity_gib': 0,
                                   'items': []}
        try:
            data = self.kubectl.run_json(['get', 'pvc', '-n', namespace])
        except Exception as exc:
            logger.warning(f"Could not scan PVCs in {namespace}: {exc}")
            summary['error'] = str(exc)[:300]
            return summary

        total_capacity = 0
        for item in data.get('items', []):
            meta = item.get('metadata', {}) or {}
            spec = item.get('spec', {}) or {}
            status = item.get('status', {}) or {}
            name = meta.get('name', 'unknown')
            phase = status.get('phase') or 'Unknown'
            sc = spec.get('storageClassName') or '(default)'
            capacity_raw = ((status.get('capacity') or {}).get('storage')
                            or ((spec.get('resources') or {}).get('requests') or {}).get('storage')
                            or '0')
            capacity_gib = _storage_gib(capacity_raw)
            total_capacity += capacity_gib
            summary['by_phase'][phase] = summary['by_phase'].get(phase, 0) + 1
            summary['by_storage_class'][sc] = summary['by_storage_class'].get(sc, 0) + 1
            summary['items'].append({
                'name': name,
                'phase': phase,
                'capacity': capacity_raw,
                'capacity_gib': capacity_gib,
                'storage_class': sc,
                'volume': spec.get('volumeName') or '',
                'access_modes': spec.get('accessModes') or [],
            })

        summary['total'] = len(summary['items'])
        summary['total_capacity_gib'] = total_capacity
        summary['items'].sort(key=lambda item: item['name'])
        summary['items_truncated'] = len(summary['items']) > 200
        summary['items'] = summary['items'][:200]
        return summary

    def scan_cluster(self) -> ClusterResources:
        """
        Scan entire cluster and aggregate resource information.

        Returns:
            ClusterResources with aggregated data
        """
        logger.info("=" * 60)
        logger.info("Starting cluster resource scan")
        logger.info("=" * 60)

        nodes = self.scan_nodes()
        storage_classes = self.scan_storage_classes()
        persistent_volume_claims = self.scan_pvcs()

        if not nodes:
            logger.warning("No nodes found in cluster!")
            return ClusterResources(
                total_gpus=0,
                gpus_per_node={},
                max_gpus_per_node=0,
                min_gpus_per_node=0,
                total_gpu_memory_gb=0,
                gpu_memory_per_gpu_mb=0,
                total_cpu_cores=0,
                total_memory_gb=0,
                node_count=0,
                gpu_node_count=0,
                has_rdma=False,
                rdma_capable_nodes=0,
                gpu_type='unknown',
                gpu_vendor='unknown',
                gpu_model='unknown',
                total_network_interfaces=0,
                network_interfaces_by_type={},
                network_interfaces_by_vendor={},
                storage_classes=storage_classes,
                nodes=[],
                cloud_provider=CloudProvider.UNKNOWN,
                persistent_volume_claims=persistent_volume_claims
            )

        total_gpus = sum(node.gpus for node in nodes if node.status == 'Ready')
        gpus_per_node = {node.name: node.gpus for node in nodes}
        gpu_nodes = [node for node in nodes if node.gpus > 0 and node.status == 'Ready']

        max_gpus_per_node = max((node.gpus for node in gpu_nodes), default=0)
        min_gpus_per_node = min((node.gpus for node in gpu_nodes), default=0) if gpu_nodes else 0

        total_gpu_memory_mb = sum(node.gpu_memory_mb for node in gpu_nodes)
        total_gpu_memory_gb = total_gpu_memory_mb // 1024
        gpu_memory_per_gpu_mb = total_gpu_memory_mb // total_gpus if total_gpus > 0 else 0

        # Schedulable totals: only GPU nodes can run ServeIt workloads (masters are
        # tainted, small workers have no GPUs). Using the full cluster total
        # overestimates per-pod CPU/memory and causes FailedScheduling (Janus
        # 352 vs 319 CPU, 3668 vs 3524 GiB). Scope to gpu_nodes.
        total_cpu_cores = sum(node.cpu_cores for node in gpu_nodes)
        total_memory_gb = sum(node.memory_gb for node in gpu_nodes)

        rdma_capable_nodes = sum(1 for node in nodes if node.has_rdma)
        has_rdma = rdma_capable_nodes > 0

        gpu_types = [node.gpu_type for node in gpu_nodes if node.gpu_type != 'unknown']
        gpu_type = gpu_types[0] if gpu_types else 'unknown'

        gpu_vendors = [node.gpu_vendor for node in gpu_nodes if node.gpu_vendor != 'unknown']
        gpu_vendor = gpu_vendors[0] if gpu_vendors else 'unknown'

        gpu_models = [node.gpu_model for node in gpu_nodes if node.gpu_model != 'unknown']
        gpu_model = gpu_models[0] if gpu_models else 'unknown'

        gpu_node_count = len(gpu_nodes)

        total_network_interfaces = 0
        network_interfaces_by_type = {}
        network_interfaces_by_vendor = {}

        for node in nodes:
            for nic in node.network_interfaces:
                nic_count = getattr(nic, 'count', 1)
                total_network_interfaces += nic_count
                network_interfaces_by_type[nic.type] = network_interfaces_by_type.get(nic.type, 0) + nic_count
                network_interfaces_by_vendor[nic.vendor] = network_interfaces_by_vendor.get(nic.vendor, 0) + nic_count

        # Detect cloud provider from cluster infrastructure
        cloud_provider = CloudConstraints.detect_cloud_provider(self.kubectl)

        # Extract CPU model, host model, and NIC models from nodes
        cpu_model = 'unknown'
        host_model = 'unknown'
        nic_models = []

        # Get CPU model from first GPU node if available
        for node in gpu_nodes:
            if node.cpu_model and node.cpu_model != 'unknown':
                cpu_model = node.cpu_model
                break

        # Get host/instance type from first GPU node
        host_machine = 'unknown'
        for node in gpu_nodes:
            labels = node.labels
            for label_key in ['node.kubernetes.io/instance-type', 'beta.kubernetes.io/instance-type']:
                if label_key in labels:
                    host_model = labels[label_key]
                    break
            machine = labels.get('nvidia.com/gpu.machine', '')
            if machine:
                host_machine = machine
            if host_model != 'unknown':
                break
        if host_model != 'unknown' and host_machine != 'unknown':
            host_model = f"{host_model} ({host_machine})"

        # Collect unique NIC models and speeds
        nic_model_set = set()
        nic_speeds = {}
        for node in nodes:
            for nic in node.network_interfaces:
                if nic.model and nic.model != 'unknown':
                    nic_model_set.add(nic.model)
                if nic.speed_gbps > 0:
                    nic_speeds[nic.name] = nic.speed_gbps
        nic_models = sorted(list(nic_model_set))

        cluster_resources = ClusterResources(
            total_gpus=total_gpus,
            gpus_per_node=gpus_per_node,
            max_gpus_per_node=max_gpus_per_node,
            min_gpus_per_node=min_gpus_per_node,
            total_gpu_memory_gb=total_gpu_memory_gb,
            gpu_memory_per_gpu_mb=gpu_memory_per_gpu_mb,
            total_cpu_cores=total_cpu_cores,
            total_memory_gb=total_memory_gb,
            node_count=len(nodes),
            gpu_node_count=gpu_node_count,
            has_rdma=has_rdma,
            rdma_capable_nodes=rdma_capable_nodes,
            gpu_type=gpu_type,
            gpu_vendor=gpu_vendor,
            gpu_model=gpu_model,
            total_network_interfaces=total_network_interfaces,
            network_interfaces_by_type=network_interfaces_by_type,
            network_interfaces_by_vendor=network_interfaces_by_vendor,
            storage_classes=storage_classes,
            nodes=nodes,
            cloud_provider=cloud_provider,
            cpu_model=cpu_model,
            host_model=host_model,
            nic_models=nic_models,
            nic_speeds=nic_speeds,
            persistent_volume_claims=persistent_volume_claims
        )

        logger.info("=" * 60)
        logger.info("Cluster Resource Summary")
        logger.info("=" * 60)
        logger.info(f"Cloud Provider: {cloud_provider.value}")
        logger.info(f"Total Nodes: {cluster_resources.node_count} ({gpu_node_count} with GPUs)")
        logger.info(f"Total GPUs: {cluster_resources.total_gpus}")
        gpu_desc = f"{gpu_vendor} {gpu_model}" if gpu_model != 'unknown' else gpu_vendor
        logger.info(f"GPU: {gpu_desc}")
        logger.info(f"GPUs per Node (min/max): {min_gpus_per_node}/{max_gpus_per_node}")
        logger.info(f"Total GPU Memory: {total_gpu_memory_gb} GB")
        logger.info(f"GPU Memory per GPU: {gpu_memory_per_gpu_mb // 1024} GB")
        logger.info(f"Total CPU Cores: {total_cpu_cores}")
        logger.info(f"Total System RAM: {total_memory_gb} GB")
        logger.info(f"Max TP Value: {cluster_resources.get_max_tp()}")
        logger.info(f"TP Options: {cluster_resources.get_tp_options()}")
        logger.info(f"RDMA Support: {has_rdma} ({rdma_capable_nodes} nodes)")
        logger.info(f"Network Interfaces: {total_network_interfaces} total")
        if network_interfaces_by_type:
            nic_summary = ", ".join([f"{count}× {ntype}" for ntype, count in network_interfaces_by_type.items()])
            logger.info(f"  By Type: {nic_summary}")
        if network_interfaces_by_vendor:
            vendor_summary = ", ".join([f"{count}× {vendor}" for vendor, count in network_interfaces_by_vendor.items()])
            logger.info(f"  By Vendor: {vendor_summary}")
        logger.info(f"Storage Classes: {len(storage_classes)}")
        logger.info("=" * 60)

        return cluster_resources

    def to_json(self, cluster_resources: ClusterResources) -> str:
        """
        Convert ClusterResources to JSON string.

        Args:
            cluster_resources: ClusterResources to serialize

        Returns:
            JSON string
        """
        def _json_default(obj):
            if hasattr(obj, 'value'):  # Enum
                return obj.value
            if isinstance(obj, set):
                return sorted(obj)
            return str(obj)

        return json.dumps(asdict(cluster_resources), indent=2, default=_json_default)


def main():
    """Main entry point for standalone execution."""
    import argparse

    parser = argparse.ArgumentParser(
        description='Scan Kubernetes cluster for GPU and RDMA resources'
    )
    parser.add_argument(
        '--namespace',
        default='serveit',
        help='Kubernetes namespace to scan (default: llm-d)'
    )
    parser.add_argument(
        '--kubeconfig',
        help='Path to kubeconfig file (default: ~/.kube/kubeconfig)'
    )
    parser.add_argument(
        '--output',
        help='Output file path (format follows --format; default: stdout)'
    )
    parser.add_argument(
        '--format',
        choices=['json', 'yaml'],
        default='json',
        help='Output format for the full cluster document (default: json). '
             'yaml emits the serveit.cluster-scan v1 document.'
    )
    parser.add_argument(
        '--verbose',
        action='store_true',
        help='Enable verbose logging'
    )

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    # Scan cluster
    scanner = SystemScanner(namespace=args.namespace, kubeconfig=args.kubeconfig)
    resources = scanner.scan_cluster()

    # Output results
    if args.format == 'yaml':
        from core.cluster_scan_yaml import cluster_scan_yaml
        from core.cluster_scan_service import (
            count_gpus_in_use, get_infra_warnings,
            scan_versions_safe, zero_gpu_warning)
        envelope = {}
        gpus_in_use = count_gpus_in_use(scanner.kubectl)
        envelope['gpus_in_use'] = gpus_in_use
        envelope['gpus_available'] = (max(0, resources.total_gpus - gpus_in_use)
                                      if gpus_in_use is not None else None)
        warnings = get_infra_warnings(scanner.kubectl)
        if warnings:
            envelope['infra_warnings'] = warnings
        versions = scan_versions_safe(scanner.kubectl)
        if versions:
            envelope['infra_versions'] = versions
        gpu_warning = zero_gpu_warning(resources.total_gpus, versions)
        if gpu_warning:
            envelope['gpu_warning'] = gpu_warning
        output = cluster_scan_yaml(resources,
                                   envelope=envelope,
                                   target={'cluster': 'unknown', 'namespace': args.namespace},
                                   namespace=args.namespace)
    else:
        output = scanner.to_json(resources)

    if args.output:
        with open(args.output, 'w') as f:
            f.write(output)
        logger.info(f"Results saved to {args.output}")
    else:
        print(output)


if __name__ == '__main__':
    main()
