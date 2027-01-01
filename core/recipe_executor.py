"""
Recipe-request executor.

Maps a validated ``serveit.recipe-request`` document onto the existing
execution machinery: a fresh scan, the fail-closed feasibility gate, a
``RecipeOptimizerConfig`` built from the recipe payload, and a single
``RecipeOptimizer`` run whose results persist exactly like a UI-driven run.
Both ``single_test`` and ``optimization`` modes go through this path —
in single_test mode the optimizer short-circuits to a single deployment.

No silent degradation: any feasibility blocker stops the request before a
run row is created or anything is deployed.
"""

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from core.recipe_request import (
    RecipeRequest, check_feasibility, scan_target,
)

logger = logging.getLogger(__name__)


def _gi(wizard, key, default=None):
    value = wizard.get(key)
    if value is None or value == '':
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _gf(wizard, key, default=None):
    value = wizard.get(key)
    if value is None or value == '':
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _gb(wizard, key, default=False):
    value = wizard.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _gs(wizard, key, default=None):
    value = wizard.get(key)
    if value is None:
        return default
    return str(value)


def _glist(wizard, key):
    value = wizard.get(key)
    return list(value) if isinstance(value, list) else None


def _tolerant_int(raw, default, field='value', log=None):
    """Parse raw to int with warning fallback — no crash on bad recipe strings."""
    try:
        return int(raw)
    except (TypeError, ValueError) as _e:
        if log:
            try:
                log(f'⚠️ invalid integer for {field}: {raw!r} — falling back to {default} ({_e})')
            except Exception:
                pass
        else:
            logger.warning('invalid integer for %s: %r — falling back to %s (%s)', field, raw, default, _e)
        return default


def build_optimizer_config(request: RecipeRequest,
                           *,
                           namespace: Optional[str] = None,
                           kubeconfig: Optional[str] = None,
                           tp_options: Optional[List[int]] = None,
                           thanos_url: Optional[str] = None):
    """Translate a recipe payload into a RecipeOptimizerConfig.

    Keys not documented in the recipe contract fall back to engine defaults;
    everything the recipe carries is applied on top.
    """
    from core.optimizer.config import RecipeOptimizerConfig

    wizard = request.wizard
    goal = _gs(wizard, 'objective') or _gs(wizard, 'goal') or 'full_coverage'
    goal = str(goal).strip().lower()
    if request.mode == 'single_test':
        goal = 'single_test'
    elif goal in ('balanced', 'ttft', 'throughput'):
        goal = 'full_coverage'

    num_users = _gi(wizard, 'num_users')
    if num_users is None:
        num_users = _gi(wizard, 'users', 100)
    rate_type = str(wizard.get('rate_type') or wizard.get('request_type') or 'concurrent').lower()
    if rate_type in ('constant', 'poisson'):
        qps_val = _gi(wizard, 'qps')
        if qps_val is not None:
            num_users = qps_val
    if num_users is None:
        num_users = 100

    advanced = wizard.get('advanced_vllm') if isinstance(wizard.get('advanced_vllm'), dict) else {}

    def _custom_float(setting_key, default):
        setting = advanced.get(setting_key) or {}
        if setting.get('mode') == 'custom' and setting.get('value') not in (None, ''):
            try:
                return float(setting['value'])
            except (TypeError, ValueError):
                return default
        return default

    max_duration = request.run.get('max_duration')

    try:
        _lc_ms = int(float(_gi(wizard, 'latency_constraint_ms', 500) or 500))
    except (TypeError, ValueError):
        _lc_ms = 500
    _lc_ms = max(1, min(_lc_ms, 60000))
    _lc_pctl = _gs(wizard, 'latency_constraint_percentile', 'p90')
    if _lc_pctl not in ('p50', 'p90', 'p95', 'p99'):
        _lc_pctl = 'p90'
    try:
        _mml = int(float(_gi(wizard, 'max_model_len', 8192) or 8192))
    except (TypeError, ValueError):
        _mml = 8192
    _mml = max(1, min(_mml, 131072))
    _use_blis_val = _gb(wizard, 'use_blis')
    if goal == 'single_test' and _use_blis_val:
        _pp_val = _gi(wizard, 'single_test_pipeline_parallelism')
        if _pp_val and _pp_val > 1:
            logger.warning('single_test with BLIS and PP=%s not simulatable — the run will report an error result (pipeline parallelism is not modeled)', _pp_val)
        else:
            logger.warning('single_test with BLIS enabled — ensure configuration is simulatable (PP>1 not supported)')
    if goal == 'config_gen':
        _dep_vals = [
            wizard.get('single_test_architecture'), wizard.get('single_test_tp'),
            wizard.get('single_test_replicas'), wizard.get('single_test_pipeline_parallelism'),
            wizard.get('single_test_prefill_tp'), wizard.get('single_test_decode_tp'),
            wizard.get('single_test_prefill_pods'), wizard.get('single_test_decode_pods'),
        ]
        if any(v not in (None, '', 0, '0') for v in _dep_vals):
            logger.warning('config_gen ignores deployment Single Test settings — YAMLs rendered but no pods deployed')

    return RecipeOptimizerConfig(
        model_name=wizard['model'],
        namespace=namespace or request.namespace,
        kubeconfig=kubeconfig if kubeconfig is not None else (
            request.target.get('kubeconfig') if request.target.get('cluster') is None else None),
        isl=_gi(wizard, 'isl', 3000),
        osl=_gi(wizard, 'osl', 100),
        qps=float(num_users),
        rate_type=rate_type,
        total_gpus=int(request.run.get('max_gpus') or _gi(wizard, 'max_gpus', 16)),
        gpu_wait_interval_seconds=_gi(wizard, 'gpu_wait_interval_seconds', 300),
        max_model_len=_mml,
        test_duration=int(max_duration) if max_duration else _gi(wizard, 'test_duration',
                                                                 _gi(wizard, 'duration', 300)),
        stop_mode=_gs(wizard, 'stop_mode', 'duration'),
        max_requests=_gi(wizard, 'max_requests'),
        isl_stdev=_gi(wizard, 'isl_stdev'),
        osl_stdev=_gi(wizard, 'osl_stdev'),
        isl_min=_gi(wizard, 'isl_min'),
        isl_max=_gi(wizard, 'isl_max'),
        osl_min=_gi(wizard, 'osl_min'),
        osl_max=_gi(wizard, 'osl_max'),
        parallel_workloads=_glist(wizard, 'parallel_workloads'),
        turns=_gi(wizard, 'turns', 1),
        first_prompt_tokens=_gi(wizard, 'first_prompt_tokens'),
        first_prompt_tokens_stdev=_gi(wizard, 'first_prompt_tokens_stdev'),
        first_prompt_tokens_min=_gi(wizard, 'first_prompt_tokens_min'),
        first_prompt_tokens_max=_gi(wizard, 'first_prompt_tokens_max'),
        first_output_tokens=_gi(wizard, 'first_output_tokens'),
        first_output_tokens_stdev=_gi(wizard, 'first_output_tokens_stdev'),
        prefix_tokens=_gi(wizard, 'prefix_tokens'),
        prefix_count=_gi(wizard, 'prefix_count'),
        turn_delay=_gf(wizard, 'turn_delay'),
        turn_delay_stdev=_gf(wizard, 'turn_delay_stdev'),
        turn_delay_min=_gf(wizard, 'turn_delay_min'),
        turn_delay_max=_gf(wizard, 'turn_delay_max'),
        max_pd_splits=_gi(wizard, 'max_pd_splits', 0),
        tp_pair_top_n=_gi(wizard, 'tp_pair_top_n', 4),
        pd_search_mode=_gs(wizard, 'pd_search_mode', 'smart'),
        allow_asymmetric_tp=_gb(wizard, 'allow_asymmetric_tp'),
        asymmetric_allow_decode_gt_prefill=_gb(wizard, 'asymmetric_allow_decode_gt_prefill', True),
        asymmetric_allow_prefill_gt_decode=_gb(wizard, 'asymmetric_allow_prefill_gt_decode', True),
        skip_tp16=_gb(wizard, 'skip_tp16', True),
        skip_aggregated=_gb(wizard, 'skip_aggregated'),
        skip_pd=_gb(wizard, 'skip_pd'),
        skip_ep=_gb(wizard, 'skip_ep'),
        skip_dpep=_gb(wizard, 'skip_dpep'),
        skip_pp=_gb(wizard, 'skip_pp'),
        allow_intra_node_pp=_gb(wizard, 'allow_intra_node_pp'),
        lora_enabled=_gb(wizard, 'lora_enabled'),
        lora_num_adapters=_gi(wizard, 'lora_num_adapters', 20),
        lora_adapter_size_mb=_gi(wizard, 'lora_adapter_size_mb'),
        lora_max_loras=_gi(wizard, 'lora_max_loras'),
        lora_max_rank=_gi(wizard, 'lora_max_rank'),
        lora_sweep_enabled=_gb(wizard, 'lora_sweep_enabled'),
        lora_sweep_levels=_glist(wizard, 'lora_sweep_levels'),
        lora_sweep_count=_gi(wizard, 'lora_sweep_count', 5),
        lora_sweep_step=_gs(wizard, 'lora_sweep_step') or None,
        lora_benchmark_mode=_gs(wizard, 'lora_benchmark_mode', 'round_robin'),
        objective=goal,
        use_achievable_qps=_gb(wizard, 'use_achievable_qps'),
        calibrated_load_enabled=_gb(wizard, 'calibrated_load_enabled'),
        inferencex_sweep_enabled=_gb(wizard, 'inferencex_sweep_enabled'),
        concurrency_sweep_levels=_glist(wizard, 'concurrency_sweep_levels'),
        concurrency_sweep_count=_gi(wizard, 'concurrency_sweep_count'),
        concurrency_sweep_step_pct=_gi(wizard, 'concurrency_sweep_step_pct', 20),
        concurrency_sweep_all_configs=_gb(wizard, 'concurrency_sweep_all_configs'),
        concurrency_sweep_use_epp_tuned=_gb(wizard, 'concurrency_sweep_use_epp_tuned'),
        cache_sweep_enabled=_gb(wizard, 'cache_sweep_enabled'),
        cache_sweep_use_calibrated=_gb(wizard, 'cache_sweep_use_calibrated'),
        cache_sweep_mode=_gs(wizard, 'cache_sweep_mode', 'identical'),
        cache_sweep_levels=_glist(wizard, 'cache_sweep_levels'),
        cache_sweep_count=_gi(wizard, 'cache_sweep_count'),
        cache_sweep_step_pct=_gi(wizard, 'cache_sweep_step_pct', 10),
        cache_sweep_groups=_gi(wizard, 'cache_sweep_groups', 5),
        cache_sweep_all_configs=_gb(wizard, 'cache_sweep_all_configs'),
        enable_epp_profile=_gb(wizard, 'enable_epp_profile', True),
        enable_pprof=_gb(wizard, 'enable_pprof'),
        epp_custom_enabled=_gb(wizard, 'epp_custom_enabled', False),
        epp_preset=_gs(wizard, 'epp_preset', 'balanced'),
        epp_default_version=_gs(wizard, 'epp_default_version', '3.6') or '3.6',
        epp_calibrate_affinity=_gb(wizard, 'epp_calibrate_affinity', True),
        epp_benchmark=_gb(wizard, 'epp_benchmark'),
        epp_config=wizard.get('epp_config') if isinstance(wizard.get('epp_config'), (dict, str)) else None,
        epp_max_evals=_gi(wizard, 'epp_max_evals', 12),
        thanos_url=thanos_url or _gs(wizard, 'thanos_url') or os.environ.get('THANOS_URL'),
        image=_gs(wizard, 'image', 'vllm/vllm-openai:v0.31.0'),
        scheduler_image=_gs(wizard, 'scheduler_image',
                            'ghcr.io/llm-d/llm-d-router-endpoint-picker:v1.1.0'),
        pvc_name=_gs(wizard, 'pvc_name', 'serveit-cache'),
        nccl_ib_hca=_gs(wizard, 'nccl_ib_hca', 'mlx'),
        network_type=wizard.get('network_type'),
        hf_token=wizard.get('hf_token') or os.environ.get('HF_TOKEN'),
        tp_options=tp_options or [1, 2, 4, 8, 16],
        latency_constraint_enabled=_gb(wizard, 'latency_constraint_enabled'),
        latency_constraint_ms=_lc_ms,
        latency_constraint_percentile=_lc_pctl,
        selected_nodes=_glist(wizard, 'selected_nodes') or [],
        workload_mode=_gs(wizard, 'workload_mode', 'synthetic'),
        workload_type=_gs(wizard, 'workload_type', 'continuous'),
        dataset_source=wizard.get('dataset_source'),
        dataset_column=wizard.get('dataset_column'),
        dataset_max_output=_gi(wizard, 'dataset_max_output', 256),
        prefix_cache_hit_pct=_gi(wizard, 'prefix_cache_hit_pct', 0),
        prefix_cache_mode=_gs(wizard, 'prefix_cache_mode', 'identical'),
        prefix_cache_groups=_gi(wizard, 'prefix_cache_groups', 5),
        structured_prefix=_gb(wizard, 'structured_prefix'),
        use_corpus=_gb(wizard, 'use_corpus'),
        dataset_source_mode=_gs(wizard, 'dataset_source_mode', 'synthetic'),
        use_blis=_use_blis_val,
        blis_cluster_nodes=_gi(wizard, 'blis_cluster_nodes', 0),
        blis_fabric=wizard.get('blis_fabric'),
        blis_manual=bool(wizard.get('blis_manual', False)),
        blis_gpu_model=wizard.get('blis_gpu_model') or None,
        blis_gpus_per_node=_gi(wizard, 'blis_gpus_per_node', 0),
        blis_host_memory_gb=_gi(wizard, 'blis_host_memory_gb', 0),
        wekatrace_source=_gs(wizard, 'wekatrace_source', '/app/traces/cc-traces-weka.jsonl'),
        wekatrace_max_traces=_gi(wizard, 'wekatrace_max_traces', 0),
        wekatrace_native=_gb(wizard, 'wekatrace_native'),
        wekatrace_max_context_len=_gi(wizard, 'wekatrace_max_context_len'),
        wekatrace_schedule_turn=_gs(wizard, 'wekatrace_schedule_turn', 'idle_gap'),
        wekatrace_max_wait=_gf(wizard, 'wekatrace_max_wait', 1.0),
        wekatrace_min_concurrent_sessions=_gi(wizard, 'wekatrace_min_concurrent_sessions'),
        wekatrace_time_scale=_gf(wizard, 'wekatrace_time_scale'),
        wekatrace_copies=_gi(wizard, 'wekatrace_copies', 1),
        headroom=_custom_float('headroom', 1.3),
        memory_reserve_pct=_custom_float('memory-reserve-pct', 0.0),
        rdma_network_annotation=wizard.get('rdma_network_annotation'),
        selected_sriov_policies=_glist(wizard, 'selected_sriov_policies') or [],
        sriov_same_subnet=_gb(wizard, 'sriov_same_subnet'),
        exclusive_pf=_gb(wizard, 'exclusive_pf'),
        selected_shared_device=wizard.get('selected_shared_device'),
        selected_dra_classes=_glist(wizard, 'selected_dra_classes') or [],
        dra_gpu_resource_key=wizard.get('dra_gpu_resource_key'),
        gateway_class=_gs(wizard, 'gateway_class', 'istio'),
        per_node_storage=_gb(wizard, 'per_node_storage'),
        node_nfs_pvcs=_glist(wizard, 'node_nfs_pvcs') or [],
        storage_class=wizard.get('storage_class'),
        pvc_size=wizard.get('pvc_size'),
        local_disk_path=wizard.get('local_disk_path'),
        advanced_vllm_custom_enabled=_gb(wizard, 'advanced_vllm_custom_enabled', True),
        advanced_vllm=wizard.get('advanced_vllm'),
        extra_env_vars=wizard.get('extra_env_vars') if isinstance(wizard.get('extra_env_vars'), list) else None,
        single_test_architecture=wizard.get('single_test_architecture'),
        single_test_tp=_gi(wizard, 'single_test_tp'),
        single_test_replicas=_gi(wizard, 'single_test_replicas'),
        single_test_pipeline_parallelism=_gi(wizard, 'single_test_pipeline_parallelism'),
        single_test_prefill_tp=_gi(wizard, 'single_test_prefill_tp'),
        single_test_decode_tp=_gi(wizard, 'single_test_decode_tp'),
        single_test_prefill_pods=_gi(wizard, 'single_test_prefill_pods'),
        single_test_decode_pods=_gi(wizard, 'single_test_decode_pods'),
        long_run_cycles=_gi(wizard, 'long_run_cycles', 10),
        warmup_enabled=_gb(wizard, 'warmup_enabled', True),
        warmup_duration_s=_gf(wizard, 'warmup_duration_s'),
        cleanup=bool(request.run.get('cleanup', False)),
    )


def _gpu_node_names(resources) -> List[str]:
    """Names of scanned GPU-ready nodes (the fan-out targets for local-disk staging)."""
    try:
        return [n.name for n in (getattr(resources, 'nodes', None) or [])
                if getattr(n, 'gpus', 0) and getattr(n, 'status', '') == 'Ready']
    except Exception:
        return []


def _attach_gpu_occupancy(resources, target, kubeconfig=None):
    """Best-effort: attach in-use GPU count onto a ClusterResources for reporting."""
    try:
        from core.k8s_utils import KubectlRunner
        from core.cluster_scan_service import count_gpus_in_use
        import os as _os
        ns = _os.environ.get('TARGET_NAMESPACE') or target.get('namespace') or 'default'
        kc = KubectlRunner(kubeconfig=kubeconfig or target.get('kubeconfig'), namespace=ns)
        used = count_gpus_in_use(kc)
        if used is not None:
            resources.gpus_in_use = used
    except Exception:
        pass


def _now():
    return datetime.now(timezone.utc).isoformat()


def _sanitize_hardware_summary(hw: Dict[str, Any]) -> Dict[str, Any]:
    """Strip node names/IPs from hardware summary for dry-run exfiltration protection."""
    if not isinstance(hw, dict):
        return hw
    allowed = {'total_gpus', 'gpu_node_count', 'gpu_memory_per_gpu_mb', 'gpu_model', 'has_rdma', 'gpus_available', 'total_gpus_available', 'simulated'}
    sanitized = {k: v for k, v in hw.items() if k in allowed}
    # Redact any remaining topology-like keys
    for k in list(sanitized.keys()):
        if any(x in k.lower() for x in ('node', 'ip', 'address', 'hostname', 'host')) and k not in allowed:
            sanitized.pop(k, None)
    return sanitized


def _redact_sensitive_value(obj):
    """Redact sensitive keys recursively for safe YAML storage/display."""
    sensitive = {
        'hf_token', 'hf-token', 'token', 'password', 'secret', 'api_key', 'apikey',
        'authorization', 'kubeconfig', 'kubeconfig_data', 'client-certificate-data',
        'client-key-data', 'certificate-authority-data', 'ca-certificate-data',
    }
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in sensitive or any(s in lk for s in ('password', 'token', 'secret')):
                out[k] = '***'
            else:
                out[k] = _redact_sensitive_value(v)
        return out
    if isinstance(obj, list):
        return [_redact_sensitive_value(x) for x in obj]
    return obj


def _dump_recipe_yaml(raw: Dict[str, Any]) -> Optional[str]:
    """YAML dump of the raw request (redacted) for report storage."""
    if not isinstance(raw, dict) or not raw:
        return None
    try:
        import yaml as _yaml
        redacted = _redact_sensitive_value(raw)
        return _yaml.safe_dump(redacted, sort_keys=False, allow_unicode=True)
    except Exception:
        try:
            return str(raw)
        except Exception:
            return None


def _is_manual_blis(wizard: Dict[str, Any]) -> bool:
    return bool(wizard.get('use_blis') and wizard.get('blis_manual'))


def _synthetic_resources_from_wizard(wizard: Dict[str, Any]):
    """Build a simulated ClusterResources from a recipe wizard dict (BLIS manual mode).

    Mirrors ``core.optimizer.pipeline._synthetic_blis_resources`` so API/MCP
    callers get the same simulation as the in-product wizard's
    "Describe a simulated cluster manually" checkbox. Uses the GPU catalog
    as the single source of truth for VRAM; unknown models fall back to
    80 GB with a warning, matching the pipeline behaviour.
    """
    from core.system_scanner import ClusterResources, NodeResources, NetworkInterface, CloudProvider

    model = wizard.get('blis_gpu_model') or 'h200'
    try:
        mem_gb = int(wizard.get('blis_host_memory_gb') or 0)
    except (TypeError, ValueError):
        mem_gb = 0
    chip = str(model).lower().replace('_', '-').replace(' ', '-')
    try:
        from core.gpu_catalog import match_gpu
        _sku = match_gpu(chip)
    except Exception:
        _sku = None
    if _sku is not None:
        vram = _sku.vram_mb
    else:
        logger.warning(
            f'BLIS synthetic cluster: GPU model {model!r} not recognized by the '
            'GPU catalog — simulating 80 GB per GPU. Select a known SKU for '
            'accurate simulation.')
        vram = 81920
    _raw_gpus = wizard.get('blis_gpus_per_node')
    if _raw_gpus not in (None, '', 0, '0'):
        try:
            gpus = int(_raw_gpus)
        except (TypeError, ValueError):
            gpus = 8
            logger.warning(f'blis_gpus_per_node {_raw_gpus!r} invalid — simulating 8 GPUs/node')
    elif _sku is not None and getattr(_sku, 'gpus_per_node', None):
        gpus = int(_sku.gpus_per_node)
        logger.warning(
            f'blis_gpus_per_node not set — using catalog default {gpus} GPUs/node for {model!r}. '
            f'Set it explicitly in the recipe if this does not match your cluster.')
    else:
        gpus = 8
        logger.warning(
            'blis_gpus_per_node not set — simulating 8 GPUs/node (H200-class '
            'default). Set it explicitly in the recipe to match your cluster.')
    try:
        nodes_req = int(wizard.get('blis_cluster_nodes') or 0)
    except (TypeError, ValueError):
        nodes_req = 0
    if not nodes_req:
        logger.warning('blis_cluster_nodes not set — simulating a single node.')
    fab = (wizard.get('blis_fabric') or '').lower()
    nic = None
    if fab:
        kind, _, rest = fab.partition('-')
        rest_clean = rest.rstrip('g')
        speed = int(rest_clean) if rest_clean.isdigit() else 0
        if speed <= 0:
            logger.warning(f'BLIS fabric {fab!r}: could not parse link speed; simulated fabric will carry 0 Gb/s — pick a listed fabric.')
        if speed >= 800:
            logger.warning(f'BLIS fabric {fab!r}: 800G exceeds vendor 400G per-port max — clamping to 400G (NDR400/ConnectX-7)')
            speed = 400
        if kind == 'roce':
            _roce_model = 'ConnectX-8' if speed >= 800 else 'ConnectX-7'
            nic = NetworkInterface(name='efa0', type='roce', vendor='Mellanox', model=_roce_model, count=8, speed_gbps=float(speed))
        elif kind == 'ib':
            _ib_model = 'Quantum-X800 (XDR)' if speed >= 800 else 'Quantum-2 (NDR)'
            nic = NetworkInterface(name='hfi1_0', type='infiniband', vendor='NVIDIA', model=_ib_model, count=8, speed_gbps=float(speed))
        elif kind == 'ethernet':
            nic = NetworkInterface(name='eth0', type='ethernet', vendor='Mellanox', model='CX-6', count=1, speed_gbps=100.0)
    nodes = max(nodes_req, 1)
    synthetic_nodes = [
        NodeResources(
            name=f'blis-node-{i + 1}',
            gpus=gpus,
            gpu_type='nvidia.com/gpu',
            gpu_vendor='NVIDIA',
            gpu_model=model,
            gpu_memory_mb=vram * gpus,
            cpu_cores=192,
            cpu_model='simulated',
            memory_gb=mem_gb,
            has_rdma=bool(nic and nic.type in ('roce', 'infiniband')),
            rdma_devices=([nic.name] if nic else []),
            network_interfaces=([nic] if nic else []),
            labels={'nvidia.com/gpu.count': str(gpus), 'nvidia.com/gpu.product': model},
            status='Ready',
            gpu_memory_source='nvidia-label',
        )
        for i in range(nodes)
    ]
    resources = ClusterResources(
        total_gpus=gpus * nodes,
        gpus_per_node={f'blis-node-{i + 1}': gpus for i in range(nodes)},
        max_gpus_per_node=gpus,
        min_gpus_per_node=gpus,
        total_gpu_memory_gb=(vram * gpus * nodes) // 1024,
        gpu_memory_per_gpu_mb=vram,
        total_cpu_cores=192 * nodes,
        total_memory_gb=(mem_gb or 0) * nodes,
        node_count=nodes,
        gpu_node_count=nodes,
        has_rdma=bool(nic and nic.type in ('roce', 'infiniband')),
        rdma_capable_nodes=nodes if (nic and nic.type in ('roce', 'infiniband')) else 0,
        gpu_type='nvidia.com/gpu',
        gpu_vendor='NVIDIA',
        gpu_model=model,
        total_network_interfaces=len([n for n in synthetic_nodes if n.network_interfaces]),
        network_interfaces_by_type=({'roce': nodes} if nic and nic.type == 'roce' else ({'infiniband': nodes} if nic and nic.type == 'infiniband' else {'ethernet': nodes})),
        network_interfaces_by_vendor={'Mellanox': nodes},
        storage_classes=[],
        nodes=synthetic_nodes,
        cloud_provider=CloudProvider.UNKNOWN,
        cpu_model='simulated',
        host_model='simulated',
        nic_models=([nic.model] if nic else None),
        nic_speeds=({nic.name: nic.speed_gbps} if nic else None),
    )
    # Make scan_summary compute gpus_available = total_gpus (no occupancy for synthetic)
    try:
        resources.gpus_in_use = 0  # type: ignore[attr-defined]
    except Exception:
        pass
    return resources


def _resolve_hardware(request: RecipeRequest, kubeconfig: Optional[str]):
    """Return (resources, error, is_manual). Manual BLIS skips the live scan."""
    wizard = request.wizard or {}
    if _is_manual_blis(wizard):
        try:
            resources = _synthetic_resources_from_wizard(wizard)
            return resources, None, True
        except Exception as exc:
            return None, f'Failed to build simulated cluster: {exc}', True
    return (*scan_target(request.target, kubeconfig=kubeconfig), False)


def _dry_run_report(request: RecipeRequest, kubeconfig: Optional[str]) -> Dict[str, Any]:
    resources, error, is_manual = _resolve_hardware(request, kubeconfig)
    if error:
        return {'status': 'failed', 'request_id': request.request_id,
                'stage': 'scan', 'error': error}
    if not is_manual:
        _attach_gpu_occupancy(resources, request.target, kubeconfig)
    blockers = check_feasibility(request, resources)
    hw = _sanitize_hardware_summary(_hw_summary(resources))
    if is_manual:
        hw['simulated'] = True
    # Also sanitize blocker evidence to remove node names/IPs
    sanitized_blockers = []
    for b in blockers:
        d = b.to_dict()
        ev = d.get('evidence')
        if isinstance(ev, dict):
            for lk in list(ev.keys()):
                if any(x in lk.lower() for x in ('node', 'ip', 'address', 'hostname')):
                    ev[lk] = '[redacted]'
        sanitized_blockers.append(d)
    return {
        'status': 'ok' if not blockers else 'blocked',
        'request_id': request.request_id,
        'dry_run': True,
        'blockers': sanitized_blockers,
        'hardware': hw,
        'warnings': list(request.warnings),
    }


def prepare_recipe_request(request: RecipeRequest,
                           *,
                           db_path: str,
                           run_name: Optional[str] = None,
                           kubeconfig: Optional[str] = None,
                           log: Callable[[str], None] = logger.info) -> Dict[str, Any]:
    """Validate, scan, gate, and create the run row.

    Returns {'status': 'prepared', 'run_id': ..., 'config': ...} on success,
    or {'status': 'blocked'|'failed', ...} without creating anything.
    """
    if request.dry_run:
        return _dry_run_report(request, kubeconfig)

    resources, error, is_manual = _resolve_hardware(request, kubeconfig)
    if error:
        return {'status': 'failed', 'request_id': request.request_id,
                'stage': 'scan', 'error': error}
    if not is_manual:
        _attach_gpu_occupancy(resources, request.target, kubeconfig)
    blockers = check_feasibility(request, resources)
    if blockers:
        hw = _hw_summary(resources)
        if is_manual:
            hw['simulated'] = True
        return {'status': 'blocked', 'request_id': request.request_id,
                'blockers': [b.to_dict() for b in blockers],
                'hardware': hw,
                'warnings': list(request.warnings)}

    wizard = request.wizard
    run_name = run_name or f'recipe-{request.request_id}'

    gpu_node_names = _gpu_node_names(resources)
    selected = [str(s) for s in (wizard.get('selected_nodes') or [])]
    if selected:
        intersection = [n for n in gpu_node_names if n in set(selected)]
        if intersection:
            gpu_node_names = intersection
        else:
            log('⚠️ selected_nodes match no scanned GPU-ready nodes — staging will fan out across all GPU nodes')

    # Tolerant int parsing — raw int() crashes on bad recipe strings (e.g. "all")
    try:
        num_users = int(wizard.get('num_users') or wizard.get('users') or 100)
    except (TypeError, ValueError) as _e:
        logger.warning('invalid num_users value %r/%r: %s — falling back to 100',
                       wizard.get('num_users'), wizard.get('users'), _e)
        log(f'⚠️ invalid num_users {wizard.get("num_users")!r}/{wizard.get("users")!r} — using 100')
        num_users = 100
    # Loud warning when workload_mode=dataset has no dataset_source (would silently fall back to synthetic)
    if str(wizard.get('workload_mode') or '').lower() == 'dataset' and not wizard.get('dataset_source'):
        _msg = '⚠️ workload_mode=dataset but dataset_source is missing — will fall back to synthetic/corpus; set dataset_source to an HF dataset ID or file path'
        logger.warning(_msg)
        try:
            log(_msg)
        except Exception:
            pass
        # surface via request warnings so dry_run reports it
        try:
            if hasattr(request, 'warnings'):
                request.warnings.append(_msg)
        except Exception:
            pass

    from core.database_manager import DatabaseManager

    try:
        tp_options = resources.get_tp_options()
    except Exception:
        tp_options = None

    config = build_optimizer_config(request,
                                    namespace=request.namespace,
                                    kubeconfig=kubeconfig,
                                    tp_options=tp_options)

    db = DatabaseManager(db_path=db_path)
    # tolerant isl/osl — raw int() on bad strings would abort the request with no useful message
    _isl = _tolerant_int(wizard.get('isl', 3000), 3000, field='isl', log=log)
    _osl = _tolerant_int(wizard.get('osl', 100), 100, field='osl', log=log)
    recipe_yaml = _dump_recipe_yaml(getattr(request, 'raw', None))
    try:
        run_id = db.create_optimization_run(
            run_name=run_name,
            model=wizard['model'],
            isl=_isl,
            osl=_osl,
            num_users=num_users,
            notes=f'Recipe request {request.request_id}',
            config_dict=config.to_dict(),
            recipe_request_yaml=recipe_yaml,
        )
    except Exception as exc:
        if 'UNIQUE' not in str(exc).upper():
            raise
        import uuid
        run_name = f'{run_name}-{uuid.uuid4().hex[:6]}'
        run_id = db.create_optimization_run(
            run_name=run_name,
            model=wizard['model'],
            isl=_isl,
            osl=_osl,
            num_users=num_users,
            notes=f'Recipe request {request.request_id}',
            config_dict=config.to_dict(),
            recipe_request_yaml=recipe_yaml,
        )
    with db.get_connection() as conn:
        conn.execute('UPDATE optimization_runs SET config_json = ? WHERE id = ?',
                     (json.dumps(config.to_dict()), run_id))
        if recipe_yaml:
            try:
                conn.execute('UPDATE optimization_runs SET recipe_request_yaml = ? WHERE id = ?',
                             (recipe_yaml, run_id))
            except Exception:
                pass

    log(f'ServeIt: starting {request.mode} run #{run_id} for {wizard["model"]}')
    return {
        'status': 'prepared',
        'warnings': list(getattr(request, 'warnings', []) or []),
        'request_id': request.request_id,
        'run_id': run_id,
        'run_name': run_name,
        'mode': request.mode,
        'objective': config.objective,
        'config': config,
        'db_path': db_path,
        'gpu_node_names': gpu_node_names,
    }


def run_prepared(prepared: Dict[str, Any],
                 *,
                 log: Callable[[str], None] = logger.info,
                 stop_check: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
    """Run an already-prepared request to completion; always updates run status."""
    from core.recipe_optimizer import RecipeOptimizer
    from core.database_manager import DatabaseManager

    request_id = prepared.get('request_id')
    run_id = prepared['run_id']
    config = prepared['config']
    db_path = prepared['db_path']

    db = DatabaseManager(db_path=db_path)

    # Model-download stage: real runs need their weights in the model cache
    # before any GPU workload is created (vLLM is HF_HUB_OFFLINE=1). BLIS runs
    # skip; failures abort here with no vLLM pods ever created.
    from core.model_staging import ensure_model_staged
    stage = ensure_model_staged(config=config, log=log, stop_check=stop_check,
                                db_path=db_path, run_id=run_id,
                                gpu_nodes=prepared.get('gpu_node_names'))
    if stage.get('status') == 'failed':
        with db.get_connection() as conn:
            conn.execute('UPDATE optimization_runs SET status=?, completed_at=?, notes=? WHERE id=?',
                         ('failed', _now(), f'model-download failed: {stage.get("error")}'[:1000], run_id))
        return {'status': 'failed', 'request_id': request_id,
                'run_id': run_id, 'stage': 'model-download',
                'error': stage.get('error'), 'jobs': stage.get('jobs')}
    if stage.get('status') == 'stopped':
        with db.get_connection() as conn:
            conn.execute('UPDATE optimization_runs SET status=?, completed_at=?, notes=? WHERE id=?',
                         ('failed', _now(), 'stopped during model staging', run_id))
        return {'status': 'stopped', 'request_id': request_id,
                'run_id': run_id, 'stage': 'model-download'}

    optimizer = RecipeOptimizer(
        config=config,
        log_callback=lambda message, *_: log(str(message)),
        run_id=run_id,
        db_path=db_path,
        stop_check=stop_check,
    )
    try:
        results = optimizer.optimize(resume=False)
    except Exception as exc:
        logger.exception('Recipe request %s failed', request_id)
        with db.get_connection() as conn:
            conn.execute('UPDATE optimization_runs SET status=?, completed_at=?, notes=? WHERE id=?',
                         ('failed', _now(), f'Failed: {exc}'[:1000], run_id))
        return {'status': 'failed', 'request_id': request_id,
                'run_id': run_id, 'stage': 'optimize', 'error': str(exc)[:1000]}

    # Final status honesty: never report 'completed' for a run whose tests
    # failed or which the user stopped. Mirrors the UI
    # (web/optimization.py) path, which sets stopped/completed_with_errors.
    _stopped = bool((results or {}).get('stopped'))
    with db.get_connection() as conn:
        try:
            _failed_count = conn.execute(
                "SELECT COUNT(*) FROM test_configurations WHERE run_id = ? AND status = 'failed'",
                (run_id,),
            ).fetchone()[0]
        except Exception:
            _failed_count = 0
        if _stopped:
            _final_status = 'stopped'
        elif _failed_count:
            _final_status = 'completed_with_errors'
        else:
            _final_status = 'completed'
        from core.run_finalize import persist_constraint_notes_and_optimal_config
        persist_constraint_notes_and_optimal_config(
            conn, run_id, results, _final_status, log=lambda m: log(m))

    return {
        'status': 'ok',
        'request_id': request_id,
        'run_id': run_id,
        'run_status': _final_status,
        'warnings': list(prepared.get('warnings') or []),
        'run_name': prepared.get('run_name'),
        'mode': prepared.get('mode'),
        'objective': prepared.get('objective'),
        'results': {k: v for k, v in (results or {}).items()
                    if isinstance(v, (str, int, float, bool)) or v is None},
    }


def execute_recipe_request(request: RecipeRequest,
                           *,
                           db_path: str,
                           run_name: Optional[str] = None,
                           kubeconfig: Optional[str] = None,
                           log: Callable[[str], None] = logger.info,
                           stop_check: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
    """Synchronous prepare + run (CLI path)."""
    prepared = prepare_recipe_request(request, db_path=db_path,
                                      run_name=run_name, kubeconfig=kubeconfig, log=log)
    if prepared.get('status') != 'prepared':
        return prepared
    return run_prepared(prepared, log=log, stop_check=stop_check)


def _hw_summary(resources) -> Dict[str, Any]:
    from core.recipe_request import scan_summary
    return scan_summary(resources)
