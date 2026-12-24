"""
ServeIt Studio Test Orchestrator

Orchestrates the complete test flow: deploy → run guidellm → collect metrics → cleanup.
Coordinates between deployment_manager, metrics_collector, and database.
"""

import logging
from typing import Optional
from dataclasses import dataclass


# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


@dataclass
class TestResult:
    """Result of a single test run."""
    test_id: str
    architecture: str
    deployment_success: bool
    deployment_ready: bool
    guidellm_success: bool
    metrics_collected: bool

    # Timing
    deployment_start_time: str
    deployment_ready_time: Optional[str] = None
    test_start_time: Optional[str] = None
    test_end_time: Optional[str] = None
    cleanup_time: Optional[str] = None

    # Results
    service_endpoint: Optional[str] = None
    guidellm_output: Optional[str] = None
    metrics_file: Optional[str] = None
    error_message: Optional[str] = None

    # Parsed metrics from guidellm results (percentiles)
    ttft_p50: Optional[float] = None
    ttft_p90: Optional[float] = None
    ttft_p95: Optional[float] = None
    ttft_p99: Optional[float] = None
    itl_p50: Optional[float] = None
    itl_p90: Optional[float] = None
    itl_p95: Optional[float] = None
    itl_p99: Optional[float] = None
    throughput_p50: Optional[float] = None
    throughput_p90: Optional[float] = None
    throughput_p95: Optional[float] = None
    throughput_p99: Optional[float] = None

    # Extended guidellm metrics
    guidellm_raw_json: Optional[str] = None

    # Request counts
    request_total: Optional[int] = None
    request_successful: Optional[int] = None
    request_incomplete: Optional[int] = None
    request_errored: Optional[int] = None
    # Bodiless guidellm warmup probes that the gateway rejected (phantom errors).
    # Counted in the raw request_totals but excluded from request_errored.
    warmup_probe_errors: Optional[int] = None

    # Benchmark timing
    benchmark_duration_s: Optional[float] = None
    warmup_duration_s: Optional[float] = None
    # Why the benchmark ended before its configured duration
    configured_duration_s: Optional[float] = None
    requests_exhausted: Optional[bool] = None
    duration_exceeded: Optional[bool] = None
    created_requests: Optional[int] = None
    measurement_end_reason: Optional[str] = None

    # TPOT (Time Per Output Token) — avg time per decoded token
    tpot_mean: Optional[float] = None
    tpot_p50: Optional[float] = None
    tpot_p90: Optional[float] = None
    tpot_p95: Optional[float] = None
    tpot_p99: Optional[float] = None

    # E2E request latency (seconds)
    e2e_latency_mean: Optional[float] = None
    e2e_latency_p50: Optional[float] = None
    e2e_latency_p90: Optional[float] = None
    e2e_latency_p95: Optional[float] = None
    e2e_latency_p99: Optional[float] = None

    # Token throughput (tokens/sec)
    output_tps_mean: Optional[float] = None
    output_tps_p50: Optional[float] = None
    output_tps_p90: Optional[float] = None
    output_tps_p95: Optional[float] = None
    output_tps_p99: Optional[float] = None

    # Token counts
    prompt_tokens_mean: Optional[float] = None
    output_tokens_mean: Optional[float] = None

    # Window-exact total token throughput (prompt+output over the
    # benchmark's own elapsed window) — comparable across tests
    tokens_per_second: Optional[float] = None

    # Concurrency
    concurrency_mean: Optional[float] = None
    concurrency_p50: Optional[float] = None
    concurrency_p90: Optional[float] = None

    # Extended TTFT/ITL percentiles (full distribution)
    ttft_mean: Optional[float] = None
    ttft_min: Optional[float] = None
    ttft_max: Optional[float] = None
    ttft_std_dev: Optional[float] = None
    ttft_p25: Optional[float] = None
    ttft_p75: Optional[float] = None
    itl_mean: Optional[float] = None
    itl_min: Optional[float] = None
    itl_max: Optional[float] = None
    itl_std_dev: Optional[float] = None

    # Throughput (req/s) extended stats
    throughput_mean: Optional[float] = None

    # Metrics from Prometheus/Thanos
    gpu_utilization: Optional[float] = None
    kv_cache_usage: Optional[float] = None

    # vLLM memory profiling (measured from pod logs after startup)
    vllm_gpu_blocks: Optional[int] = None
    vllm_available_kv_gb: Optional[float] = None
    vllm_fixed_overhead_gb: Optional[float] = None

    # Pod error scanning
    pod_errors_detected: bool = False
    pod_errors_json: Optional[str] = None
    nixl_errors: int = 0
    nixl_degraded: bool = False
    guidellm_retries: int = 0
    model_load_time_s: Optional[int] = None
    pod_timings: Optional[dict] = None

    # Prefix cache hit rate (from Prometheus metrics)
    cache_hit_pct: Optional[float] = None

    # Parallel workloads: per-workload results when a test ran multiple
    # guidellm shapes simultaneously (same serving stack). The main
    # percentile fields carry the request-weighted combined view; each
    # entry carries {name, isl, osl, concurrency, percentiles, throughput}.
    workloads: Optional[list] = None

    # Pod pprof profiles collected during the benchmark:
    # {epp: {pod, cpu_pct, functions[...]}, vllm: [{pod, ...}],
    #  files: [{kind, pod, ptype, path, size}]} — blobs ride along as
    # base64 in each CPU entry for report downloads.
    profiles: Optional[dict] = None

    # Long-run leak signal: pod RSS/CPU sampled right after the benchmark
    # (kubectl top pods, label-selected via deploy_key)
    resource_snapshot: Optional[dict] = None

    # Per-pod CPU/memory time series during the benchmark (downsampled
    # from Prometheus container metrics) — rendered in the Resources tab
    resource_series: Optional[dict] = None


