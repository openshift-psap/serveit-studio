"""
ServeIt Studio Configuration Generator

Generates test configurations based on user inputs and cluster resources.
Determines which architectures to test based on optimization priority.
"""

import logging
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass, asdict, field
from datetime import datetime
from .system_scanner import SystemScanner, ClusterResources
from .cloud_constraints import CloudProvider
from .resource_calculator import calculate_pod_resources
from .networking import detect_rdma_device_resources

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


# Speculative-config keys that belong to the DRAFT model's HF config, not the
# top-level vLLM SpeculativeConfig. vLLM's pydantic SpeculativeConfig rejects
# unknown top-level keys at startup (crashlooping every serving pod), and it
# has no spec-level override hook for draft HF attributes — the draft model's
# own config.json must carry them. Used to filter user extra-config entries.
DRAFT_HF_SPEC_KEYS = frozenset(
    {
        "mask_token_id",
        "dspark_noise_token_id",
        "pard_token",
        "ptd_token_id",
        "dflash_config",
    }
)


@dataclass
class TestConfig:
    """Configuration for a single test run."""

    test_id: str
    architecture: str  # 'aggregated', 'pd', 'ep'
    model_name: str
    namespace: str

    # Workload parameters
    isl: int
    osl: int
    num_users: int

    # Deployment parameters
    tensor_parallelism: int
    replicas: int

    # PD-specific (None for other architectures)
    prefill_replicas: Optional[int] = None
    decode_replicas: Optional[int] = None
    prefill_decode_ratio: Optional[str] = None
    prefill_tp: Optional[int] = None  # Separate TP for prefill pods
    decode_tp: Optional[int] = None  # Separate TP for decode pods

    # Resource parameters
    max_model_len: Optional[int] = None  # None = let vLLM use model's max_position_embeddings
    gpu_memory_utilization: Optional[float] = None  # None = vLLM default (0.90)
    gpu_vram_gb: Optional[float] = None  # GPU VRAM in GiB (for memory profiling)
    prefill_gpu_memory_utilization: Optional[float] = None  # For PD prefill pods
    decode_gpu_memory_utilization: Optional[float] = None  # For PD decode pods
    max_num_seqs: Optional[int] = None  # For aggregated/EP
    prefill_max_num_seqs: Optional[int] = None  # For PD prefill pods
    decode_max_num_seqs: Optional[int] = None  # For PD decode pods
    max_num_batched_tokens: Optional[int] = None  # Limits tokens per forward pass
    prefill_max_num_batched_tokens: Optional[int] = None  # For PD prefill pods
    decode_max_num_batched_tokens: Optional[int] = None  # For PD decode pods
    # Advanced vLLM flags
    enable_chunked_prefill: bool = False
    enable_prefix_caching: bool = True
    disable_custom_all_reduce: bool = False
    enable_auto_tool_choice: bool = False
    tool_call_parser: Optional[str] = None
    # LoRA serving: identical adapter set (agent-01..agent-N at /adapters) on
    # every rank and role — parity is mandatory for multi-node/PD serving.
    lora_enabled: bool = False
    lora_num_adapters: int = 0  # 0/None = disabled; N = agent-01..agent-N
    # Whether the benchmark targets adapters: round_robin = cycle across
    # base + all adapters; base_only = traffic hits the base model (LoRA
    # serving overhead baseline — adapters stay mounted on the pods).
    lora_benchmark_mode: str = "round_robin"
    lora_max_rank: int = 16  # acceptance ceiling for adapter rank (sizes GPU workspace)
    lora_max_loras: int = 4  # GPU-resident warm cap (LRU evicts beyond this)
    lora_adapter_size_mb: Optional[int] = None  # None = auto (rank x 20MB); user override for CPU staging math
    dtype: Optional[str] = None  # None = vLLM auto-detects
    kv_cache_dtype: Optional[str] = None  # None = auto
    pipeline_parallel_size: Optional[int] = None  # None = 1 (default)
    context_parallel_size: Optional[int] = None  # --context-parallel-size (aggregated)
    prefill_context_parallel_size: Optional[int] = None  # --prefill-context-parallel-size
    decode_context_parallel_size: Optional[int] = None  # --decode-context-parallel-size
    override_generation_config: Optional[str] = None  # JSON config to override generation parameters
    prefill_attention_config: Optional[str] = (
        None  # JSON attention config for prefill pod, e.g. '{"sparse_mla_force_mqa":true}'
    )
    decode_attention_config: Optional[str] = None  # JSON attention config for decode pod (and aggregated)
    block_size: int = 16  # KV cache block size (auto-tuned from ISL+OSL)
    trust_remote_code: bool = True
    disable_log_requests: bool = True
    vllm_debug_logs: bool = False
    nccl_debug_logs: bool = False
    memory_request: str = "64Gi"  # System RAM per pod (overridden by dynamic calculation)
    memory_limit: str = "64Gi"  # System RAM per pod (overridden by dynamic calculation)
    cpu_request: str = "16"  # CPUs per pod (overridden by dynamic calculation)
    cpu_limit: Optional[str] = None  # CPU limit (defaults to cpu_request if not set)

    # Infrastructure
    image: str = "vllm/vllm-openai:v0.31.0"
    scheduler_image: str = "ghcr.io/llm-d/llm-d-router-endpoint-picker@sha256:873179822ab0895a37ea09f2112ca39a6ae50a26612561c8bfad7f9a8c5af6f5"
    pvc_name: str = "model-cache"
    nccl_ib_hca: str = "mlx"
    kv_connector: str = "NixlConnector"

    # Networking
    network_type: str = "dra"  # 'dra', 'nad', 'shared_device', 'sriov_multinic', 'eth0'
    rdma_device_resources: List[str] = field(default_factory=list)  # RDMA resource keys from node allocatable
    rdma_nics_per_node: int = 0  # Physical NICs per node (from scanner, for RDMA request count)
    rdma_network_annotation: Optional[str] = None  # Multus NAD annotation JSON for sriov_multinic
    selected_dra_classes: Optional[List[str]] = None  # User-selected DRA device classes
    dra_gpu_resource_key: Optional[str] = None  # extendedResourceName from selected DeviceClass
    gateway_class: str = "istio"  # GatewayClass name (detected from cluster)
    exclusive_pf: bool = False  # 1 VF per PF — each pod gets dedicated NICs

    # Per-node storage (one NFS PVC per node, symlinked at runtime)
    per_node_storage: bool = False
    node_nfs_pvcs: List[dict] = field(default_factory=list)  # [{suffix, pvc_name}]
    storage_class: Optional[str] = None
    pvc_size: Optional[str] = None  # e.g. '50Gi'
    local_disk_path: Optional[str] = None  # hostPath mount for local-disk storage (e.g. '/mnt/local-storage')
    warmup_enabled: bool = True  # GuideLLM warmup phase before measurement (excluded from reported windows)
    warmup_duration_s: Optional[float] = None  # Warmup horizon in seconds; None = auto (min(60, test_duration - 30); 0 for dataset/weka-replay)

    # Benchmark load parameters
    request_type: str = "constant"  # 'constant', 'concurrent', 'throughput', 'poisson'
    request_rate: int = 1  # Requests per second (constant) or concurrent users (concurrent)

    # Test metadata
    optimization_goal: str = "balanced"  # 'throughput', 'response_time', 'balanced'
    test_duration: int = 300
    stop_mode: str = "duration"  # 'duration' or 'max_requests'
    max_requests: Optional[int] = None  # Alternative to test_duration
    isl_stdev: Optional[int] = None  # ISL standard deviation
    osl_stdev: Optional[int] = None  # OSL standard deviation
    # Parallel workloads: N guidellm shapes run simultaneously against the
    # same serving stack (one EPP/pool/gateway). Each entry:
    # {name, isl, osl, isl_stdev, osl_stdev, isl_min/max, osl_min/max,
    #  concurrency, rate_type}. None/absent = single workload from the
    # main fields (backward compatible).
    parallel_workloads: Optional[list] = None
    isl_min: Optional[int] = None  # ISL minimum (prompt_tokens_min)
    isl_max: Optional[int] = None  # ISL maximum (prompt_tokens_max)
    osl_min: Optional[int] = None  # OSL minimum (output_tokens_min)
    osl_max: Optional[int] = None  # OSL maximum (output_tokens_max)
    turns: int = 1  # Number of conversation turns (1 = single-turn)
    first_prompt_tokens: Optional[int] = None  # First turn prompt override (e.g., dynamic system prompt)
    first_prompt_tokens_stdev: Optional[int] = None
    first_prompt_tokens_min: Optional[int] = None
    first_prompt_tokens_max: Optional[int] = None
    first_output_tokens: Optional[int] = None  # First turn output override
    first_output_tokens_stdev: Optional[int] = None
    prefix_tokens: Optional[int] = None  # Shared system prompt token count
    prefix_count: Optional[int] = None  # Number of unique prefixes
    turn_delay: Optional[float] = None  # Inter-turn delay mean (seconds)
    turn_delay_stdev: Optional[float] = None
    turn_delay_min: Optional[float] = None
    turn_delay_max: Optional[float] = None

    # Node pinning
    selected_nodes: List[str] = field(default_factory=list)

    # Dataset workload (alternative to synthetic ISL/OSL)
    workload_mode: str = "synthetic"
    dataset_source_mode: str = "synthetic"  # synthetic, corpus, or wekatrace
    wekatrace_source: str = "/app/traces/cc-traces-weka.jsonl"
    wekatrace_max_traces: int = 0
    # Native guidellm trace replay (kind=weka): conversation graphs, session
    # timing, subagent chains and tool turns come from the trace itself.
    # When wekatrace_native is set the flat dataset pre-generation path is
    # bypassed and guidellm reads the corpus directly.
    wekatrace_native: bool = False
    wekatrace_max_context_len: Optional[int] = None
    wekatrace_schedule_turn: str = "idle_gap"      # idle_gap | timestamp
    wekatrace_max_wait: Optional[float] = 1.0
    wekatrace_min_concurrent_sessions: Optional[int] = None
    wekatrace_time_scale: Optional[float] = None
    wekatrace_copies: int = 1
    use_blis: bool = False
    workload_type: str = "continuous"  # UI workload selector: 'continuous' or 'multiturn'
    dataset_source: Optional[str] = None  # HF dataset ID or file path
    dataset_column: Optional[str] = None  # Column name for prompt text
    dataset_max_output: int = 256  # Max output tokens when using dataset

    # MoE / Expert Parallel
    enable_expert_parallel: bool = False
    enable_ep_weight_filter: bool = False  # DPEP: each GPU loads only its assigned experts
    enable_dbo: bool = False
    dbo_prefill_token_threshold: int = 32
    dbo_decode_token_threshold: int = 32
    enable_eplb: bool = False
    moe_backend: Optional[str] = None  # 'deep_gemm', 'cutlass', None
    all2all_backend: Optional[str] = None  # 'deepep_high_throughput', 'deepep_low_latency', 'nccl', None
    prefill_all2all_backend: Optional[str] = None  # For PD prefill pods
    decode_all2all_backend: Optional[str] = None  # For PD decode pods
    enable_scale_out: bool = False  # KV scale-out + lazy loading + long-prefill threshold (production DPEP flags)
    prefill_enable_scale_out: Optional[bool] = None  # per-role override (None = use enable_scale_out)
    decode_enable_scale_out: Optional[bool] = None  # per-role override (None = use enable_scale_out)
    decode_compilation_config: Optional[str] = None  # decode-only compilation config (e.g. cudagraph_mode)
    prefill_kernel_config: Optional[str] = None  # prefill-only kernel config (e.g. disable flashinfer autotune)
    prefill_kv_cache_memory_bytes: Optional[int] = None  # prefill-only fixed KV cache size
    moe_dp_chunk_size: Optional[int] = None  # MoE dispatch chunk size (default 256, upstream uses 384 for decode)
    nvshmem_symmetric_size: Optional[str] = None  # e.g. '6G' — computed from model architecture
    num_redundant_experts: Optional[int] = None  # EPLB redundant experts per EP rank
    use_deep_gemm: Optional[bool] = None  # None = let vLLM decide, True/False = explicit override
    has_hybrid_attention: bool = False  # Model uses mixed attention types (chunked/GDN + full)

    # Multi-node parallelism
    data_parallel_size: Optional[int] = None  # total DP world size (--data-parallel-size)
    data_parallel_size_local: Optional[int] = None  # per-node DP count (--data-parallel-size-local)
    nnodes: Optional[int] = None  # number of nodes for multi-node TP (--nnodes)
    lws_size: Optional[int] = None  # LWS leaderWorkerTemplate.size (pods per group)
    prefill_lws_size: Optional[int] = None  # per-role LWS group size (prefill); falls back to lws_size
    decode_lws_size: Optional[int] = None  # per-role LWS group size (decode); falls back to lws_size
    gpus_per_pod: Optional[int] = None  # GPU count per pod (when != TP, e.g. multi-node)
    prefill_gpus_per_pod: Optional[int] = None  # per-role GPU count per pod (prefill)
    decode_gpus_per_pod: Optional[int] = None  # per-role GPU count per pod (decode)

    # Decode KV cache memory control
    kv_cache_memory_bytes: Optional[str] = None  # e.g. '10GiB' — explicit KV cache budget for decode

    # Speculative decoding
    speculative_method: Optional[str] = None  # 'mtp', 'draft', None
    speculative_mask_token_id: Optional[int] = None  # kept for backward compat; use speculative_extra_config
    speculative_extra_config: Optional[list] = None  # extra --speculative-config JSON fields: [{key, value}]
    speculative_num_tokens: Optional[int] = None
    speculative_model: Optional[str] = None  # MTP assistant model (e.g., google/gemma-4-26B-A4B-it-assistant)
    prefill_speculative_num_tokens: Optional[int] = None  # PD/EP split only — prefill pod override

    # Model-specific flags
    reasoning_parser: Optional[str] = None
    chat_template_content_format: Optional[str] = None
    model_loader_extra_config: Optional[str] = None
    cpu_offload_gb: Optional[int] = None  # OffloadingConnector CPU KV cache (NIXL)
    weight_cpu_offload_gb: Optional[int] = None  # vLLM --cpu-offload-gb (model weights to CPU)
    shm_size_gb: Optional[int] = None  # /dev/shm GiB (auto: 1/TP-rank min 2, cpu-offload+210 when offloading)
    host_ipc: Optional[bool] = None  # use host IPC namespace for /dev/shm (unlimited)
    disk_offload_kv_path: Optional[str] = None  # NVMe/disk KV cache offload path
    disk_offload_kv_read_threads: int = 32
    disk_offload_kv_write_threads: int = 16
    http_timeout_keep_alive: Optional[int] = None
    prefix_cache_retention: Optional[int] = None
    ssm_conv_state_layout: Optional[str] = None
    enable_bidirectional_kv: Optional[bool] = None

    # Raw vLLM extra args (user-provided text, appended to vllm serve command)
    extra_vllm_args: Optional[str] = None
    # Raw extra env vars (list of {name, value} dicts, added to pod env)
    extra_env_vars: Optional[List[Dict[str, str]]] = None

    # Pod profiling: collect pprof profiles during the benchmark.
    # EPP profiles are always collected (no flag needed); this toggle
    # additionally probes vLLM pods for pprof endpoints (skips pods
    # whose vLLM image does not serve /debug/pprof).
    enable_epp_profile: bool = True
    enable_pprof: bool = False

    # Deployment identity: when set, all label-based pod selection and the
    # deployment-reuse check key on this instead of test_id. Used by the
    # long-run goal to run N cycles (distinct test_ids / DB rows / artifacts)
    # against ONE deployment. None everywhere else.
    deploy_key: Optional[str] = None

    @property
    def deploy_selector_id(self) -> str:
        """Pod-label selector identity: deploy_key when set, else test_id.

        Every llm-d.ai/test-id label lookup (deployment reuse, pod discovery,
        error scanning, metrics pod selection) must use this so long-run
        cycles find the shared deployment.
        """
        return self.deploy_key or self.test_id

    # EPP configuration (passed to prereq_manager for configmap generation)
    epp_calibrate_affinity: bool = False
    epp_config: Optional[Dict] = None
    epp_baseline_test_id: Optional[str] = None  # EPP evaluation's exact baseline test
    # Exact handoffs retain the producer's router bytes, including newlines.
    exact_router_content: Optional[str] = None
    exact_backend_version: Optional[str] = None
    # Exact split handoffs can state a different prefix-caching flag per role.
    prefill_enable_prefix_caching: Optional[bool] = None
    decode_enable_prefix_caching: Optional[bool] = None
    prefill_enable_chunked_prefill: Optional[bool] = None
    decode_enable_chunked_prefill: Optional[bool] = None
    prefill_kv_cache_dtype: Optional[str] = None
    decode_kv_cache_dtype: Optional[str] = None
    routing_proxy_image: Optional[str] = None
    prefill_expert_parallel: Optional[bool] = None
    decode_expert_parallel: Optional[bool] = None
    # Upstream-default era for the EPP ConfigMap ('auto' matches the image,
    # '3.5'/'3.6' pin it). Without this field prereq_manager always fell back
    # to 'auto' on real runs, so a 3.5 selection silently deployed 3.6.
    epp_default_version: str = "auto"


@dataclass
class OptimizationPlan:
    """Complete optimization plan with all test configurations."""

    run_name: str
    model_name: str
    isl: int
    osl: int
    num_users: int
    optimization_goal: str
    test_configs: List[TestConfig]
    cluster_resources: ClusterResources
    created_at: str


class ConfigGenerator:
    """Generates test configurations based on user inputs and cluster resources."""

    def __init__(self, namespace: str = "serveit", kubeconfig: Optional[str] = None):
        """
        Initialize ConfigGenerator.

        Args:
            namespace: Kubernetes namespace for deployments
            kubeconfig: Path to kubeconfig file
        """
        self.namespace = namespace
        self.scanner = SystemScanner(namespace=namespace, kubeconfig=kubeconfig)
        self.cluster_resources = None

    def _generate_test_id(
        self, architecture: str, tp: int, ratio: Optional[str] = None, timestamp: Optional[str] = None
    ) -> str:
        """
        Generate a unique test ID.

        Args:
            architecture: Architecture type
            tp: Tensor parallelism value
            ratio: Prefill/decode ratio (for PD only)
            timestamp: Optional timestamp string

        Returns:
            Unique test ID
        """
        if timestamp is None:
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")

        if architecture == "pd" and ratio:
            # For PD: test-pd-1-2-tp4-20240326-120000
            ratio_str = ratio.replace(":", "-")
            return f"test-{architecture}-{ratio_str}-tp{tp}-{timestamp}"
        else:
            # For aggregated/ep: test-aggregated-tp8-20240326-120000
            return f"test-{architecture}-tp{tp}-{timestamp}"

    def _parse_pd_ratio(self, ratio_str: str) -> Tuple[int, int]:
        """
        Parse prefill:decode ratio string.

        Args:
            ratio_str: Ratio string like "1:2"

        Returns:
            Tuple of (prefill_count, decode_count)
        """
        parts = ratio_str.split(":")
        if len(parts) != 2:
            raise ValueError(f"Invalid ratio format: {ratio_str}. Expected 'X:Y'")

        try:
            prefill = int(parts[0])
            decode = int(parts[1])
            return prefill, decode
        except ValueError:
            raise ValueError(f"Invalid ratio values: {ratio_str}. Must be integers")

    def _detect_network_type(self) -> str:
        """
        Detect network type based on cloud provider.

        Returns:
            'dra' for IBM Cloud (DRANET), 'nad' for bare metal or other providers
        """
        import os

        # Check for manual override
        force_nad = os.getenv("INFTUNE_FORCE_NAD", "false").lower() == "true"
        if force_nad:
            logger.info("Forcing NAD network type via INFTUNE_FORCE_NAD env var")
            return "nad"

        # Detect from cluster resources (cloud_provider is an Enum)
        if self.cluster_resources:
            if self.cluster_resources.cloud_provider == CloudProvider.IBM_CLOUD:
                logger.info("Detected IBM Cloud → Using DRA (DRANET) network type")
                return "dra"
            if self.cluster_resources.cloud_provider == CloudProvider.COREWEAVE:
                logger.info("Detected CoreWeave → Using SharedDevice (rdma/ib) network type")
                return "shared_device"

        logger.info("Non-IBM Cloud or unknown provider → Using NAD network type")
        return "nad"

    def _detect_rdma_device_resources(self) -> List[str]:
        if not self.cluster_resources:
            return []
        return detect_rdma_device_resources(self.cluster_resources.nodes, self._detect_network_type())

    def _detect_rdma_nics_per_node(self) -> int:
        """
        Get physical NIC count per node from scanner results.

        Returns the minimum physical NIC count across all RDMA-capable nodes,
        since pods may land on any node.
        """
        if not self.cluster_resources:
            return 0

        min_nics = None
        for node in self.cluster_resources.nodes:
            if not node.has_rdma:
                continue
            for nic in node.network_interfaces:
                if nic.type in ("InfiniBand", "RoCE", "RDMA"):
                    if min_nics is None or nic.count < min_nics:
                        min_nics = nic.count

        return min_nics or 0

    def _calculate_pod_resources(self, tp: int, total_pods: int) -> tuple:
        """Delegate to core.resource_calculator."""
        return calculate_pod_resources(tp, total_pods, self.cluster_resources)

    def _determine_architectures(self, optimization_goal: str) -> List[str]:
        """
        Determine which architectures to test based on optimization goal.

        Args:
            optimization_goal: 'throughput', 'response_time', or 'full_coverage'

        Returns:
            List of architecture names to test
        """
        if optimization_goal == "throughput":
            # Throughput optimization: Test Aggregated vs EP
            architectures = ["aggregated", "ep"]
            logger.info("Optimization goal: Throughput → Testing Aggregated vs EP")

        elif optimization_goal == "response_time":
            # Response time optimization: Test Aggregated vs PD
            architectures = ["aggregated", "pd"]
            logger.info("Optimization goal: Response Time → Testing Aggregated vs PD")

        else:  # balanced or any other
            # Balanced: Test all three
            architectures = ["aggregated", "pd", "ep"]
            logger.info("Optimization goal: Balanced → Testing Aggregated, PD, and EP")

        return architectures

    def _generate_aggregated_configs(
        self,
        tp_values: List[int],
        model_name: str,
        isl: int,
        osl: int,
        num_users: int,
        optimization_goal: str,
        max_model_len: int,
        test_duration: int,
        timestamp: str,
    ) -> List[TestConfig]:
        """Generate configurations for aggregated architecture."""
        configs = []

        # Detect network type and RDMA resource once
        network_type = self._detect_network_type()
        rdma_device_resources = self._detect_rdma_device_resources()
        rdma_nics_per_node = self._detect_rdma_nics_per_node()

        for tp in tp_values:
            test_id = self._generate_test_id("aggregated", tp, timestamp=timestamp)

            # Calculate resources for this specific TP and replica count
            replicas = 1  # Single replica for aggregated calibration
            memory_per_pod, cpu_per_pod = self._calculate_pod_resources(tp=tp, total_pods=replicas)

            config = TestConfig(
                test_id=test_id,
                architecture="aggregated",
                model_name=model_name,
                namespace=self.namespace,
                isl=isl,
                osl=osl,
                num_users=num_users,
                tensor_parallelism=tp,
                replicas=replicas,
                max_model_len=max_model_len,
                optimization_goal=optimization_goal,
                test_duration=test_duration,
                network_type=network_type,
                rdma_device_resources=rdma_device_resources,
                rdma_nics_per_node=rdma_nics_per_node,
                memory_request=memory_per_pod,
                memory_limit=memory_per_pod,
                cpu_request=cpu_per_pod,
                cpu_limit=cpu_per_pod,
            )
            configs.append(config)
            logger.info(f"Generated config: {test_id} (TP={tp}, Memory={memory_per_pod})")

        return configs

    def _generate_pd_configs(
        self,
        tp_values: List[int],
        pd_ratios: List[str],
        model_name: str,
        isl: int,
        osl: int,
        num_users: int,
        optimization_goal: str,
        max_model_len: int,
        test_duration: int,
        timestamp: str,
    ) -> List[TestConfig]:
        """Generate configurations for PD (Prefill/Decode) architecture."""
        configs = []

        # Detect network type and RDMA resource once
        network_type = self._detect_network_type()
        rdma_device_resources = self._detect_rdma_device_resources()
        rdma_nics_per_node = self._detect_rdma_nics_per_node()

        for tp in tp_values:
            for ratio_str in pd_ratios:
                prefill_count, decode_count = self._parse_pd_ratio(ratio_str)
                test_id = self._generate_test_id("pd", tp, ratio=ratio_str, timestamp=timestamp)

                # Calculate resources for this PD configuration
                total_pods = prefill_count + decode_count
                memory_per_pod, cpu_per_pod = self._calculate_pod_resources(tp=tp, total_pods=total_pods)

                config = TestConfig(
                    test_id=test_id,
                    architecture="pd",
                    model_name=model_name,
                    namespace=self.namespace,
                    isl=isl,
                    osl=osl,
                    num_users=num_users,
                    tensor_parallelism=tp,
                    replicas=1,  # Not used for PD
                    prefill_replicas=prefill_count,
                    decode_replicas=decode_count,
                    prefill_decode_ratio=ratio_str,
                    max_model_len=max_model_len,
                    optimization_goal=optimization_goal,
                    test_duration=test_duration,
                    network_type=network_type,
                    rdma_device_resources=rdma_device_resources,
                    rdma_nics_per_node=rdma_nics_per_node,
                    memory_request=memory_per_pod,
                    memory_limit=memory_per_pod,
                    cpu_request=cpu_per_pod,
                    cpu_limit=cpu_per_pod,
                )
                configs.append(config)
                logger.info(f"Generated config: {test_id} (TP={tp}, Ratio={ratio_str}, Memory={memory_per_pod})")

        return configs

    def _generate_ep_configs(
        self,
        tp_values: List[int],
        model_name: str,
        isl: int,
        osl: int,
        num_users: int,
        optimization_goal: str,
        max_model_len: int,
        test_duration: int,
        timestamp: str,
        max_gpus: Optional[int] = None,
    ) -> List[TestConfig]:
        """
        Generate configurations for EP (Expert Parallelism) architecture.

        Intelligently scales replicas based on TP and available GPUs:
        - For TP=1: Uses max replicas to maximize throughput (e.g., 16 experts)
        - For TP>1: Scales down replicas proportionally (e.g., TP=2 → 8 experts)
        """
        configs = []

        # Determine max_gpus from cluster resources if not provided
        if max_gpus is None and self.cluster_resources:
            # Use GPUs per node as baseline (typically 8 for H100 nodes)
            # Then scale up to total available
            max_gpus = min(
                self.cluster_resources.total_gpus,
                self.cluster_resources.max_gpus_per_node * 2,  # Use 2 nodes by default
            )

        # Detect network type and RDMA resource once
        network_type = self._detect_network_type()
        rdma_device_resources = self._detect_rdma_device_resources()
        rdma_nics_per_node = self._detect_rdma_nics_per_node()

        for tp in tp_values:
            # Calculate optimal replica count based on TP
            # Total GPUs = replicas × TP
            # For small models with TP=1, use many replicas (e.g., 16)
            # For larger TP, scale down (e.g., TP=8 → replicas=2)
            if max_gpus:
                replicas = max(1, max_gpus // tp)
            else:
                replicas = 1  # Fallback if no cluster info

            test_id = self._generate_test_id("ep", tp, timestamp=timestamp)

            total_gpus = replicas * tp

            # Calculate resources for this EP configuration
            memory_per_pod, cpu_per_pod = self._calculate_pod_resources(tp=tp, total_pods=replicas)

            config = TestConfig(
                test_id=test_id,
                architecture="ep",
                model_name=model_name,
                namespace=self.namespace,
                isl=isl,
                osl=osl,
                num_users=num_users,
                tensor_parallelism=tp,
                replicas=replicas,
                max_model_len=max_model_len,
                optimization_goal=optimization_goal,
                test_duration=test_duration,
                network_type=network_type,
                rdma_device_resources=rdma_device_resources,
                rdma_nics_per_node=rdma_nics_per_node,
                memory_request=memory_per_pod,
                memory_limit=memory_per_pod,
                cpu_request=cpu_per_pod,
                cpu_limit=cpu_per_pod,
            )
            configs.append(config)
            logger.info(
                f"Generated config: {test_id} (TP={tp}, Replicas={replicas}, Total GPUs={total_gpus}, Memory={memory_per_pod})"
            )

        return configs

    def generate_optimization_plan(
        self,
        run_name: str,
        model_name: str,
        isl: int,
        osl: int,
        num_users: int,
        optimization_goal: str = "full_coverage",
        tp_values: Optional[List[int]] = None,
        pd_ratios: Optional[List[str]] = None,
        max_model_len: int = 8192,
        test_duration: int = 300,
        scan_cluster: bool = True,
        max_gpus: Optional[int] = None,
    ) -> OptimizationPlan:
        """
        Generate a complete optimization plan with all test configurations.

        Args:
            run_name: Name for this optimization run
            model_name: HuggingFace model name
            isl: Input sequence length
            osl: Output sequence length
            num_users: Number of concurrent users
            optimization_goal: 'throughput', 'response_time', or 'full_coverage'
            tp_values: List of TP values to test (auto-detected if None)
            pd_ratios: List of prefill:decode ratios for PD (default: ['1:1', '1:2', '1:4', '2:1'])
            max_model_len: Maximum model sequence length
            test_duration: Test duration in seconds per configuration
            scan_cluster: Whether to scan cluster for resources
            max_gpus: Maximum GPUs to use (for scaling EP replicas)

        Returns:
            OptimizationPlan with all test configurations
        """
        logger.info("=" * 70)
        logger.info(f"Generating Optimization Plan: {run_name}")
        logger.info("=" * 70)
        logger.info(f"Model: {model_name}")
        logger.info(f"Workload: ISL={isl}, OSL={osl}, Users={num_users}")
        logger.info(f"Goal: {optimization_goal}")

        # Scan cluster if requested
        if scan_cluster:
            logger.info("Scanning cluster for available resources...")
            self.cluster_resources = self.scanner.scan_cluster()

        if self.cluster_resources is None:
            raise RuntimeError("Cluster resources not available. Run scan_cluster first.")

        # Determine TP values if not provided
        if tp_values is None:
            tp_values = self.cluster_resources.get_tp_options()
            logger.info(f"Auto-detected TP values: {tp_values}")
        else:
            logger.info(f"Using provided TP values: {tp_values}")

        # Set default PD ratios
        if pd_ratios is None:
            pd_ratios = ["1:1", "1:2", "1:4", "2:1"]
            logger.info(f"Using default PD ratios: {pd_ratios}")
        else:
            logger.info(f"Using provided PD ratios: {pd_ratios}")

        # Determine architectures to test
        architectures = self._determine_architectures(optimization_goal)

        # Generate timestamp for this run (all tests will share it)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")

        # Generate configurations for each architecture
        all_configs = []

        for arch in architectures:
            if arch == "aggregated":
                configs = self._generate_aggregated_configs(
                    tp_values,
                    model_name,
                    isl,
                    osl,
                    num_users,
                    optimization_goal,
                    max_model_len,
                    test_duration,
                    timestamp,
                )
                all_configs.extend(configs)

            elif arch == "pd":
                configs = self._generate_pd_configs(
                    tp_values,
                    pd_ratios,
                    model_name,
                    isl,
                    osl,
                    num_users,
                    optimization_goal,
                    max_model_len,
                    test_duration,
                    timestamp,
                )
                all_configs.extend(configs)

            elif arch == "ep":
                configs = self._generate_ep_configs(
                    tp_values,
                    model_name,
                    isl,
                    osl,
                    num_users,
                    optimization_goal,
                    max_model_len,
                    test_duration,
                    timestamp,
                    max_gpus=max_gpus,
                )
                all_configs.extend(configs)

        # Create optimization plan
        plan = OptimizationPlan(
            run_name=run_name,
            model_name=model_name,
            isl=isl,
            osl=osl,
            num_users=num_users,
            optimization_goal=optimization_goal,
            test_configs=all_configs,
            cluster_resources=self.cluster_resources,
            created_at=datetime.now().isoformat(),
        )

        logger.info("=" * 70)
        logger.info("Optimization Plan Summary")
        logger.info("=" * 70)
        logger.info(f"Total configurations: {len(all_configs)}")
        logger.info(f"Architectures: {', '.join(architectures)}")
        logger.info(f"TP values: {tp_values}")
        if "pd" in architectures:
            logger.info(f"PD ratios: {pd_ratios}")
        logger.info(f"Estimated total test time: {len(all_configs) * test_duration / 60:.1f} minutes")
        logger.info("=" * 70)

        return plan

    def to_dict(self, plan: OptimizationPlan) -> Dict:
        """Convert OptimizationPlan to dictionary."""
        plan_dict = asdict(plan)
        # Convert cluster_resources separately
        plan_dict["cluster_resources"] = asdict(plan.cluster_resources)
        return plan_dict


def main():
    """Main entry point for standalone execution."""
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Generate ServeIt Studio optimization plan")
    parser.add_argument("--run-name", required=True, help="Name for this optimization run")
    parser.add_argument("--model", required=True, help="HuggingFace model name")
    parser.add_argument("--isl", type=int, required=True, help="Input sequence length")
    parser.add_argument("--osl", type=int, required=True, help="Output sequence length")
    parser.add_argument("--users", type=int, required=True, help="Number of concurrent users")
    parser.add_argument(
        "--goal",
        choices=["throughput", "response_time", "full_coverage"],
        default="full_coverage",
        help="Optimization goal",
    )
    parser.add_argument("--namespace", default="serveit", help="Kubernetes namespace")
    parser.add_argument("--output", help="Output JSON file path")

    args = parser.parse_args()

    # Generate plan
    generator = ConfigGenerator(namespace=args.namespace)
    plan = generator.generate_optimization_plan(
        run_name=args.run_name,
        model_name=args.model,
        isl=args.isl,
        osl=args.osl,
        num_users=args.users,
        optimization_goal=args.goal,
    )

    # Output results
    plan_dict = generator.to_dict(plan)
    output_json = json.dumps(plan_dict, indent=2)

    if args.output:
        with open(args.output, "w") as f:
            f.write(output_json)
        logger.info(f"Plan saved to {args.output}")
    else:
        print(output_json)


if __name__ == "__main__":
    main()
