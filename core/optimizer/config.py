"""Optimizer configuration dataclasses."""

"""
Recipe-based exhaustive optimization.

Implements the step-by-step recipe approach:
- Step 2: Exhaustively test ALL valid decode TP values (powers of 2 up to GPUs/node)
- Step 3: Exhaustively test ALL valid prefill TP values (same search space)
- Steps 4-5: Mathematical calculation of ideal P/D ratio and feasible splits
- Step 6: Search for best aggregated configuration (full workload at each TP)
- Step 7: Exhaustively test feasible P/D splits near the ideal ratio
- Step 8: Architecture comparison (PD vs Aggregated, no new tests)
- Step 9: EPP Tuning (conditional, smart weight sweep)
- Step 10: Latency-bounded throughput maximization (conditional)
- Step 11: Calibrated load validation (conditional)

TP values that can't fit the model (based on model size and GPU VRAM) are skipped.
"""

import logging
from typing import Dict, List, Optional
from dataclasses import dataclass, field
from core.test_orchestrator import TestResult

logger = logging.getLogger(__name__)


@dataclass
class RecipeOptimizerConfig:
    """Configuration for recipe-based exhaustive optimization."""

    # Model and workload
    model_name: str
    namespace: str
    isl: int  # Input Sequence Length
    osl: int  # Output Sequence Length
    qps: float  # Concurrency or requests-per-second depending on rate_type
    rate_type: str = "concurrent"  # 'concurrent', 'constant', or 'poisson'

    # Resources
    total_gpus: int = 16
    gpu_wait_interval_seconds: int = 300  # configurable rescan interval while capacity is busy
    max_model_len: int = 8192
    gpu_memory_utilization: float = 0.95  # Dynamic, calculated based on max_model_len
    test_duration: int = 300
    stop_mode: str = "duration"  # 'duration' or 'max_requests'
    max_requests: Optional[int] = None  # Alternative to test_duration
    isl_stdev: Optional[int] = None  # ISL standard deviation (for guidellm)
    # Parallel workloads: N shapes run simultaneously on one deployment
    # (single-test / soak runs). Each entry: {name, isl, osl, isl_stdev,
    # osl_stdev, isl_min/max, osl_min/max, concurrency, rate_type}.
    parallel_workloads: Optional[list] = None
    osl_stdev: Optional[int] = None  # OSL standard deviation (for guidellm)
    isl_min: Optional[int] = None  # ISL minimum (prompt_tokens_min for guidellm)
    isl_max: Optional[int] = None  # ISL maximum (prompt_tokens_max for guidellm)
    osl_min: Optional[int] = None  # OSL minimum (output_tokens_min for guidellm)
    osl_max: Optional[int] = None  # OSL maximum (output_tokens_max for guidellm)
    turns: int = 1  # Number of conversation turns (1 = single-turn)
    first_prompt_tokens: Optional[int] = None  # First turn prompt override (dynamic system prompt)
    first_prompt_tokens_stdev: Optional[int] = None
    first_prompt_tokens_min: Optional[int] = None
    first_prompt_tokens_max: Optional[int] = None
    first_output_tokens: Optional[int] = None
    first_output_tokens_stdev: Optional[int] = None
    prefix_tokens: Optional[int] = None  # Shared system prompt token count
    prefix_count: Optional[int] = None  # Number of unique prefixes
    turn_delay: Optional[float] = None  # Inter-turn delay mean (seconds)
    turn_delay_stdev: Optional[float] = None
    turn_delay_min: Optional[float] = None
    turn_delay_max: Optional[float] = None

    # Step 7: P/D split search
    max_pd_splits: int = 0  # 0 = full coverage, >0 = limit splits
    tp_pair_top_n: int = 4  # Top-N prefill/decode TPs to cross-product (1=fast, 4=full)
    pd_search_mode: str = "smart"  # 'smart' (calculated ~3/pair) or 'exhaustive' (all splits)

    # Step 11: Calibrated load / Concurrency sweep
    calibrated_load_enabled: bool = False  # Re-test best configs at sustainable concurrency
    inferencex_sweep_enabled: bool = False  # Full concurrency sweep for Pareto charts
    concurrency_sweep_levels: Optional[List[int]] = None  # Explicit levels; None = auto
    concurrency_sweep_count: Optional[int] = None  # Number of levels to generate
    concurrency_sweep_step_pct: int = 20  # Step as % of calibrated load
    concurrency_sweep_all_configs: bool = False  # Legacy — mapped to sweep_mode='all'
    concurrency_sweep_mode: str = "architecture_aware"  # 'architecture_aware' | 'all_recommendations' | 'all'
    concurrency_sweep_use_epp_tuned: bool = False  # Re-run sweep with EPP-tuned weights if Step 9 improved

    # Step 13: Cache hit sweep
    cache_sweep_enabled: bool = False  # Sweep cache hit levels at user-defined concurrency
    cache_sweep_use_calibrated: bool = False  # Sweep cache hit levels at calibrated concurrency
    cache_sweep_mode: str = "identical"  # 'identical' | 'shared_prefix' | 'multi_group'
    cache_sweep_levels: Optional[List[int]] = None  # Explicit levels; None = auto
    cache_sweep_count: Optional[int] = None  # Number of levels to generate
    cache_sweep_step_pct: int = 10  # Step in percentage points
    cache_sweep_groups: int = 5  # Groups for multi_group mode
    cache_sweep_all_configs: bool = False  # Legacy — mapped to selection_mode='all'

    # Pod profiling: EPP pprof always collected; this additionally passes
    # --enable-pprof to vLLM pods and captures their profiles
    enable_epp_profile: bool = True
    enable_pprof: bool = False
    cache_sweep_selection_mode: str = "architecture_aware"  # 'architecture_aware' | 'all_recommendations' | 'all'

    # EPP configuration
    epp_custom_enabled: bool = False  # False = use llm-d default EPP config
    epp_preset: str = "balanced"  # 'auto', 'balanced', 'cache_optimized', 'queue_balanced', 'latency_aware', 'custom'
    epp_default_version: str = "3.6"  # upstream default era when preset is default: 3.5, 3.6 (auto→3.6)
    epp_calibrate_affinity: bool = True  # measure peakPrefillThroughput + set workload-aware maxTTFTPenaltyMs (recommended ON)
    epp_benchmark: bool = False  # Benchmark multiple EPP strategies
    epp_config: Optional[Dict] = None  # Custom plugin weights and parameters
    epp_max_evals: int = 12  # EPP search budget: benchmark evals per architecture (auto-promoted to 16 when all archs active)
    epp_screen_seconds: int = 0  # Screening run duration (0 = auto: min(150, duration/2))
    epp_apply_tuned: bool = True  # Persist tuned EPP profile for subsequent tests (wizard toggle)

    # Infrastructure
    thanos_url: Optional[str] = None
    image: str = "vllm/vllm-openai:v0.31.0"  # keep in sync with core/vllm_capabilities.py VLLM_VERSION
    scheduler_image: str = ""
    pvc_name: str = "serveit-cache"
    nccl_ib_hca: str = "mlx"
    hf_token: Optional[str] = None

    # Networking (auto-detected if not set)
    network_type: Optional[str] = None  # 'dra', 'nad', 'shared_device', 'sriov_multinic', 'eth0'
    rdma_device_resources: Optional[List[str]] = None  # RDMA resource keys from node allocatable, auto-detected
    rdma_nics_per_node: Optional[int] = None  # Physical NICs per node, auto-detected
    rdma_network_annotation: Optional[str] = None  # Multus NAD annotation JSON
    selected_sriov_policies: Optional[List[str]] = None  # User-selected SR-IOV policy resourceNames
    sriov_same_subnet: bool = False  # All NICs share one L2 subnet
    exclusive_pf: bool = False  # 1 VF per PF — each pod gets dedicated NICs
    selected_shared_device: Optional[str] = None  # Selected shared RDMA resource key
    selected_dra_classes: Optional[List[str]] = None  # User-selected DRA device classes
    dra_gpu_resource_key: Optional[str] = None  # extendedResourceName from selected DeviceClass
    gateway_class: str = "istio"  # GatewayClass name (detected from cluster)
    per_node_storage: bool = False  # Use per-node NFS PVCs with symlink
    node_nfs_pvcs: Optional[list] = None  # [{suffix, pvc_name}] per-node NFS PVC mapping
    storage_class: Optional[str] = None  # Storage class for per-node PVCs
    pvc_size: Optional[str] = None  # PVC size for per-node storage
    local_disk_path: Optional[str] = None  # hostPath for local-disk storage
    warmup_enabled: bool = True  # GuideLLM warmup phase (excluded from reported metric windows)
    warmup_duration_s: Optional[float] = None  # Warmup horizon in seconds; None = auto (min(60, test_duration - 30); 0 for dataset/weka)

    # Resources (auto-calculated if not set)
    memory_per_pod: Optional[str] = None  # e.g., '191Gi', auto-calculated from cluster resources
    cpu_per_pod: Optional[str] = None  # e.g., '16', auto-calculated from cluster resources

    # Headroom for resource sizing
    headroom: float = 1.3
    memory_reserve_pct: float = 0.0  # Extra GPU memory reserve (%) for TP estimation safety

    # TP options to explore
    tp_options: List[int] = field(default_factory=lambda: [1, 2, 4, 8])
    allow_asymmetric_tp: bool = False
    asymmetric_allow_decode_gt_prefill: bool = True
    asymmetric_allow_prefill_gt_decode: bool = True
    # Skip TP16 configs everywhere (TP sweeps, P/D pairs, multi-node combos).
    # On 8-GPU-per-node clusters TP16 always spans 2 nodes and needs full-node
    # capacity — skipped by default; uncheck in Test Config to include it.
    skip_tp16: bool = True
    # Sweep strictness (Steps 2-3). When False (default), a missing or
    # untrustworthy sweep result aborts the run before any downstream step —
    # every later step is derived from the sweep, so partial calibration
    # data is never silently tolerated. Set True only for clusters where an
    # infeasible TP is an expected, legitimate sweep outcome.
    allow_partial_sweep: bool = False
    # Per-architecture opt-out for the benchmark phases (full-coverage style
    # runs only; single_test / job modes ignore these). BLIS runs honor them
    # identically — the skipped phase is omitted from the simulated plan too.
    skip_aggregated: bool = False
    skip_pd: bool = False
    skip_ep: bool = False
    skip_dpep: bool = False
    skip_pp: bool = False
    # Same-node PP opt-in (default off): PP candidates whose whole pod
    # footprint (TP × PP) fits a single node — e.g. TP4×PP2 — valid with or
    # without RDMA. Replaces the multi-node PP tier entirely when enabled.
    # PP test configurations always get speculative decoding stripped — vLLM
    # cannot combine PP with speculative decoding.
    allow_intra_node_pp: bool = False

    # LoRA serving: mount N adapters (agent-01..agent-N) on every serving pod.
    # Deployment-level capability — identical adapter set on all ranks/roles
    # (adapter-list mismatch across ranks breaks multi-node serving).
    lora_enabled: bool = False
    lora_num_adapters: int = 20
    # How guidellm targets adapters when LoRA is enabled on the server:
    #   'round_robin' — requests cycle across base + all adapters (default,
    #                   the multi-tenant stress pattern)
    #   'base_only'   — all requests hit the base model; adapters are mounted
    #                   but idle. Measures the overhead of LoRA being enabled
    #                   (GPU workspace reservation) without adapter traffic.
    #   'off'         — guidellm ignores LoRA entirely (same as base_only for
    #                   benchmarking, explicit for clarity)
    lora_benchmark_mode: str = "round_robin"
    # Per-adapter CPU staging size in MB. None = auto-estimate from rank
    # (rank x 20MB, calibrated for GLM-5.3-class attention-only adapters).
    # Override when serving smaller bases or fatter adapters.
    lora_adapter_size_mb: Optional[int] = None
    # GPU-resident adapter cap (--max-loras). None = auto-size from free
    # VRAM (10% of what is left after model weights). Override to pin the
    # residency (e.g. force LRU swapping for worst-case stress tests).
    lora_max_loras: Optional[int] = None
    # Adapter rank ceiling (--max-lora-rank). None = 16 (matches the
    # rank-16 adapters ServeIt generates). Override when mounting adapters
    # with a higher rank.
    lora_max_rank: Optional[int] = None
    # LoRA adapter-count sweep (Step 14): re-test the best configuration
    # at multiple adapter counts to map the multi-tenant scaling curve.
    lora_sweep_enabled: bool = False
    # Explicit adapter counts (e.g. [1, 4, 16, 64]) or percentages of
    # lora_num_adapters (e.g. ['20%', '40%', '100%']); None = doubling
    # from 1 for lora_sweep_count levels.
    lora_sweep_levels: Optional[list] = None
    lora_sweep_count: int = 5
    # Step mode: count ("25") or % of N ("50%") — generates count levels
    # from 0 (N=100, count=5, step=50% -> [0, 50, 100, 150, 200]).
    lora_sweep_step: Optional[str] = None

    # Optimization objective for Step 7
    objective: str = "full_coverage"  # 'ttft', 'throughput', or 'full_coverage'

    # If True, scale down concurrent users to achievable concurrency when cluster capacity is insufficient
    use_achievable_qps: bool = False

    # Latency-bounded throughput maximization (Step 10)
    latency_constraint_enabled: bool = False
    latency_constraint_ms: int = 500
    latency_constraint_percentile: str = "p90"  # p50, p90, p95, p99

    # Node pinning (optional)
    selected_nodes: List[str] = field(default_factory=list)

    # Dataset workload (alternative to synthetic ISL/OSL)
    workload_mode: str = "synthetic"
    # UI workload selector: 'continuous' or 'multiturn' — persisted so
    # Apply Settings restores the exact selector state
    workload_type: str = "continuous"
    dataset_source: Optional[str] = None
    dataset_column: Optional[str] = None
    dataset_max_output: int = 256

    # Prefix cache simulation (0 = disabled, 1-100 = hit ratio percentage)
    prefix_cache_hit_pct: int = 0
    prefix_cache_mode: str = "identical"  # 'identical' = N% same prompt, 'shared_prefix' = all prompts share N% prefix, 'multi_group' = N groups
    prefix_cache_groups: int = 5  # Number of distinct prompt groups for multi_group mode
    prefix_cache_seed: Optional[int] = None  # Deterministic seed, stored in DB for reproducibility
    structured_prefix: bool = False  # Generate shared prefix + unique suffix instead of random tokens

    # Corpus-based dataset (wikitext-103 real prose instead of synthetic word salad)
    use_corpus: bool = False
    dataset_source_mode: str = "synthetic"  # 'synthetic' | 'corpus' | 'wekatrace'
    use_blis: bool = False  # run tests in BLIS simulation instead of on GPUs
    blis_cluster_nodes: int = 0  # fleet size override for simulation (capacity planning)
    blis_fabric: Optional[str] = None  # explicitly supplied BLIS network catalog identity
    blis_manual: bool = False  # simulate without a cluster scan; cluster described by hand
    blis_gpu_model: Optional[str] = None  # catalog GPU identity for the simulated cluster (e.g. 'h200')
    blis_gpus_per_node: int = 0  # GPUs per node in the simulated cluster
    blis_host_memory_gb: int = 0  # host RAM per simulated node (0 = BLIS default capacity model)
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

    # Speculative decoding
    speculative_config_method: Optional[str] = None  # 'mtp', 'draft', None
    speculative_config_num_tokens: int = 3
    speculative_config_enabled: bool = False  # User override (auto-detected if False)

    # Advanced vLLM settings (user overrides)
    advanced_vllm_custom_enabled: bool = True  # False = use llm-d upstream defaults
    advanced_vllm: Optional[Dict] = None
    extra_env_vars: Optional[List[Dict[str, str]]] = None

    # Cluster connectivity
    kubeconfig: Optional[str] = None  # Path to kubeconfig file for remote clusters

    # Single test mode (only used when objective='single_test')
    single_test_architecture: Optional[str] = None  # 'aggregated', 'pd', 'ep'
    single_test_tp: Optional[int] = None
    single_test_replicas: Optional[int] = None
    single_test_pipeline_parallelism: Optional[int] = None  # PP for aggregated single test
    single_test_prefill_tp: Optional[int] = None
    single_test_decode_tp: Optional[int] = None
    single_test_prefill_pods: Optional[int] = None
    single_test_decode_pods: Optional[int] = None

    # Long run / soak mode (only used when objective='long_run').
    # Deployment spec reuses the single_test_* fields above. N benchmarks
    # of the SAME workload against ONE deployment (no restarts), random
    # 1-5min settle pause between cycles. For leak/degradation detection.
    long_run_cycles: int = 10

    # Cleanup: whether to delete ServeIt workloads when the run stops/finishes.
    # Default False — pods left for investigation/resume; explicit cleanup=true
    # deletes fleets on stop.
    cleanup: bool = False

    def to_dict(self) -> dict:
        """Serialize config to dict for DB persistence (excludes secrets)."""
        from dataclasses import fields as dc_fields

        from core.config_redaction import redact_config

        d = {}
        for f in dc_fields(self):
            v = getattr(self, f.name)
            d[f.name] = v
        return redact_config(d)


@dataclass
class OptimalTP:
    """Result from TP optimization."""

    tp: int
    tpsg: float  # Tokens per second per GPU
    ttft_p90: Optional[float] = None
    throughput_p90: Optional[float] = None
    test_result: Optional[TestResult] = None


@dataclass
class FeasibleSplit:
    """A feasible P/D split configuration."""

    prefill_pods: int
    decode_pods: int
    prefill_tp: int
    decode_tp: int
    prefill_gpus: int
    decode_gpus: int
    total_gpus: int
    prefill_pct: float


@dataclass
class EPConfig:
    """An EP (Expert Parallelism) configuration."""

    tp: int
    replicas: int
    total_gpus: int
