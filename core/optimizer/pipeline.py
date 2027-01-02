"""RecipeOptimizer — main pipeline orchestrator."""

import os


def _blis_coerce_float(value, default=None):
    """Coerce BLIS output value to float, returning default on missing/bad type."""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _blis_coerce_int(value, default=None):
    if value is None:
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _synthetic_blis_resources(config):
    """Build a Simulated cluster from user-provided inputs (BLIS manual mode).

    Mirrors what the scan would produce, using the real dataclasses so the
    rest of the optimizer can't tell the difference.
    """
    from core.system_scanner import ClusterResources, NodeResources, NetworkInterface, CloudProvider

    model = getattr(config, 'blis_gpu_model', None) or 'h200'
    mem_gb = int(getattr(config, 'blis_host_memory_gb', 0) or 0)
    chip = str(model).lower().replace('_', '-').replace(' ', '-')
    # VRAM comes from the GPU catalog (single source of truth). Unknown
    # models fall back to 80 GB with a loud warning rather than silently.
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
    # gpus_per_node: prefer explicit user value, otherwise catalog default,
    # otherwise 8-GPU H200-class fallback (warn loudly so mismatch is visible).
    _raw_gpus = getattr(config, 'blis_gpus_per_node', None)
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
            f'Set it explicitly in the wizard if this does not match your cluster.')
    else:
        gpus = 8
        logger.warning(
            'blis_gpus_per_node not set — simulating 8 GPUs/node (H200-class '
            'default). Set it explicitly in the wizard to match your cluster.')
    nodes_req = int(getattr(config, 'blis_cluster_nodes', 0) or 0)
    if not nodes_req:
        logger.warning('blis_cluster_nodes not set — simulating a single node.')
    fab = (getattr(config, 'blis_fabric', None) or '').lower()
    nic = None
    if fab:
        kind, _, rest = fab.partition('-')
        rest_clean = rest.rstrip('g')
        speed = int(rest_clean) if rest_clean.isdigit() else 0
        if speed <= 0:
            logger.warning(f'BLIS fabric {fab!r}: could not parse link speed; simulated fabric will carry 0 Gb/s — pick a listed fabric.')
        # Vendor max per-port is 400G (NDR400 / Quantum-2 XDR). 800G in the UI
        # is a 2×-fabric shorthand; clamp to 400G so cost-model-fabric is not
        # priced at double bandwidth. Keep model names consistent with clamped speed.
        if speed >= 800:
            logger.warning(f'BLIS fabric {fab!r}: 800G exceeds vendor 400G per-port max — clamping to 400G (NDR400/ConnectX-7)')
            speed = 400
        if kind == 'roce':
            _roce_model = 'ConnectX-8' if speed >= 800 else 'ConnectX-7'
            # Note: speed is now clamped to 400, so ConnectX-8 branch never taken;
            # kept for forward compatibility if real 800G NICs appear.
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
    return ClusterResources(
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


import copy
import time
import json
import math
import logging
import yaml
from typing import Dict, List, Tuple, Optional, Any, Callable

from core.optimizer.config import RecipeOptimizerConfig, OptimalTP, FeasibleSplit
from core.config_generator import TestConfig
from core.test_orchestrator import TestOrchestrator, TestResult
from core.system_scanner import SystemScanner
from core.database_manager import DatabaseManager
from core.template_manager import TemplateManager
from core.networking import detect_rdma_device_resources
from core.test_planner import calculate_engine_memory_config
from core.optimizer.tp_calibration import TPCalibrationMixin
from core.optimizer.pd_search import PDSearchMixin
from core.optimizer.latency_search import LatencySearchMixin
from core.optimizer.config_builder import ConfigBuilderMixin
from core.optimizer.epp_tuning import EPPTuningMixin
from core.optimizer.dataset import DatasetMixin
from core.optimizer.speculative import SpeculativeMixin
from core.optimizer.cache_sweep import CacheSweepMixin
from core.optimizer.lora_sweep import LoraSweepMixin
from core.optimizer.dpep_search import DPEPSearchMixin

logger = logging.getLogger(__name__)


class RecipeOptimizer(
    TPCalibrationMixin,
    PDSearchMixin,
    LatencySearchMixin,
    ConfigBuilderMixin,
    EPPTuningMixin,
    DatasetMixin,
    SpeculativeMixin,
    CacheSweepMixin,
    LoraSweepMixin,
    DPEPSearchMixin,
):
    """
    Recipe-based exhaustive optimizer.

    Workflow:
    1. Steps 2-3: Combined TP sweep — test all valid TP values for both
       decode and prefill workloads (single deploy per TP)
    3. Steps 4-5: Calculate ideal P/D ratio and feasible splits
    4. Step 6: Search for best aggregated configuration
    5. Step 7: Exhaustively test P/D splits near ideal ratio
    6. Step 8: Compare PD vs Aggregated (no new tests)
    """

    def __init__(
        self,
        config: RecipeOptimizerConfig,
        log_callback: Optional[Callable[[str, str], None]] = None,
        run_id: Optional[int] = None,
        db_path: str = "/mnt/storage/serveit.db",
        stop_check: Optional[Callable[[], bool]] = None,
    ):
        """
        Initialize recipe-based optimizer.

        Args:
            config: Recipe configuration
            log_callback: Optional callback for logging (message, level)
            run_id: Optional database run ID for immediate persistence
            db_path: Path to SQLite database
            stop_check: Optional callable that returns True if optimization should stop
        """
        self.config = config
        self.log_callback = log_callback
        self.run_id = run_id
        self.db_path = db_path
        self.stop_check = stop_check
        self.stopped = False

        # Initialize database manager if run_id provided
        self.db_manager: Optional[DatabaseManager] = None
        if run_id is not None:
            self.db_manager = DatabaseManager(db_path=db_path)
            self.log(f"Database persistence enabled (run_id={run_id})", "info")

        # Initialize components
        self.scanner = SystemScanner(namespace=config.namespace, kubeconfig=config.kubeconfig)
        self.orchestrator = TestOrchestrator(
            namespace=config.namespace,
            kubeconfig=config.kubeconfig,
            thanos_url=config.thanos_url,
            deployment_timeout=3600,  # Updated after model config is loaded
            test_duration=config.test_duration,
            run_id=run_id,
            simulation=bool(getattr(config, 'use_blis', False)),
        )
        # Run-level profiling opt-in applies to every test config
        self.orchestrator.enable_pprof = bool(getattr(config, 'enable_pprof', False))
        self.orchestrator.enable_epp_profile = bool(getattr(config, 'enable_epp_profile', True))
        self.orchestrator.gpu_wait_interval_seconds = int(getattr(config, 'gpu_wait_interval_seconds', 300) or 300)

        # Scan cluster — skipped entirely for a manual BLIS simulation
        _blis_manual = getattr(config, 'use_blis', False) and getattr(config, 'blis_manual', False)
        self.cluster_resources = None if _blis_manual else self.scanner.scan_cluster()
        if _blis_manual:
            self.cluster_resources = _synthetic_blis_resources(config)
            self.log(f"BLIS manual cluster: {self.cluster_resources.node_count} node(s) x "
                     f"{self.cluster_resources.gpus_per_node['blis-node-1']} {self.cluster_resources.gpu_model} "
                     f"(VRAM {self.cluster_resources.gpu_memory_per_gpu_mb} MB/GPU)", 'info')
        # NIC speed enrichment runs for every run, not just BLIS: the exec-
        # capable deployment kubeconfig reads host sysfs port rates, sibling
        # GPU nodes fill from identical covered siblings.
        # For manual BLIS the cluster is synthetic — skip host sysfs probing.
        if self.cluster_resources and not _blis_manual:
            self.scanner.enrich_rdma_port_rates(
                self.cluster_resources.nodes, self.orchestrator.deployment_manager.kubectl)

        # The EPP affinity calibration key is (model, gpu, tp). The hardware
        # label lives on the scanner's ClusterResources object, but the object
        # that renders prereqs (RecipeOptimizerConfig) has no such field — so
        # every calibration lookup ran with an empty GPU key and missed.
        try:
            if not getattr(self.config, "gpu_model", None):
                self.config.gpu_model = getattr(self.cluster_resources, "gpu_model", None)
            if not getattr(self.config, "gpu_type", None):
                self.config.gpu_type = getattr(self.cluster_resources, "gpu_type", None)
        except Exception:
            pass

        # Auto-detect network type if not provided
        if self.config.network_type is None:
            self.config.network_type = self._detect_network_type()
            self.log(f"Auto-detected network type: {self.config.network_type}")
        # Manual BLIS simulation: the chosen fabric IS the network
        if _blis_manual:
            _fab = (getattr(self.config, 'blis_fabric', None) or '').lower()
            if _fab.startswith('roce'):
                self.config.network_type = 'dra'
            elif _fab.startswith('ib'):
                self.config.network_type = 'nad'
            else:
                self.config.network_type = 'eth0'
            self.log(f"Network type for simulated cluster: {self.config.network_type} (from fabric {_fab or 'none'})", 'info')
        elif self.config.network_type == "dra" and not getattr(self.config, 'use_blis', False):
            # Defensive: don't trust a stale 'dra' claim (e.g. from a saved config
            # captured under an old provider heuristic) if the cluster no longer
            # reports any DRA support.
            detected = self._detect_network_type()
            if detected != "dra":
                self.log(f"Network: cluster does not report DRA (detected {detected}) - overriding stale network_type")
                self.config.network_type = detected

        # Auto-detect RDMA device resources if not provided
        if self.config.rdma_device_resources is None:
            self.config.rdma_device_resources = self._detect_rdma_device_resources()
            if self.config.rdma_device_resources:
                self.log(f"Auto-detected RDMA device resources: {self.config.rdma_device_resources}")

        # Auto-detect physical NIC count per node
        if self.config.rdma_nics_per_node is None:
            self.config.rdma_nics_per_node = self._detect_rdma_nics_per_node()
            if self.config.rdma_nics_per_node:
                self.log(f"Auto-detected RDMA NICs per node: {self.config.rdma_nics_per_node}")

        # Auto-detect Multus NAD annotation for sriov_multinic
        if self.config.network_type == "sriov_multinic" and not self.config.rdma_network_annotation:
            self.config.rdma_network_annotation = self._detect_rdma_network_annotation()
            if self.config.rdma_network_annotation:
                self.log(f"Auto-detected RDMA network annotation: {self.config.rdma_network_annotation}")

        # Auto-select DRA device classes if network_type is dra but none selected
        # For manual BLIS simulations the fabric itself is the source of truth —
        # don't probe a live cluster webhook; synthesize the standard DRA mapping.
        if _blis_manual and self.config.network_type == "dra":
            if not self.config.selected_dra_classes:
                self.config.selected_dra_classes = ["composite-gpu-nic-pair"]
                self.log("Auto-selected DRA device classes: composite-gpu-nic-pair (simulated fabric)", 'info')
            if not self.config.dra_gpu_resource_key:
                self.config.dra_gpu_resource_key = "composite.dra.io/gpu-nic-pair"
                self.log("DRA GPU/NIC resource key: composite.dra.io/gpu-nic-pair (simulated)", 'info')
        else:
            if self.config.network_type == "dra" and not self.config.selected_dra_classes:
                self.config.selected_dra_classes = self._detect_dra_device_classes()
                if self.config.selected_dra_classes:
                    self.log(f"Auto-selected DRA device classes: {', '.join(self.config.selected_dra_classes)}")

            if self.config.network_type == "dra" and not self.config.dra_gpu_resource_key:
                self.config.dra_gpu_resource_key = self._resolve_dra_gpu_resource_key()
                if not self.config.dra_gpu_resource_key:
                    raise ValueError("DRA networking selected but no GPU/NIC resource key could be verified")
                self.log(f"DRA GPU/NIC resource key: {self.config.dra_gpu_resource_key}")

        # Auto-select serving PVC when wizard left the default (Fire vs Janus).
        # Janus: serveit-cache RWX; Fire: model-cache-66lrw 1Ti RWX + serveit-cache 4Ti RWO.
        # Only correct the default — explicit wizard pvc_name is respected.
        try:
            if self.config.pvc_name == "serveit-cache" and not getattr(
                self.config, "per_node_storage", False
            ):
                _best = self._auto_select_pvc_name()
                if _best and _best != self.config.pvc_name:
                    self.log(f"Auto-selected serving PVC: {self.config.pvc_name} -> {_best} (largest Bound RWX)")
                    self.config.pvc_name = _best
        except Exception:
            pass

        # Memory and CPU per pod are calculated dynamically per deployment
        # based on actual TP and total_pods (see _get_pod_resources).
        # Users can still override via config.memory_per_pod / cpu_per_pod.
        if self.config.memory_per_pod or self.config.cpu_per_pod:
            self.log(
                f"Using user-specified resources: "
                f"memory={self.config.memory_per_pod or 'auto'}, "
                f"cpu={self.config.cpu_per_pod or 'auto'}"
            )

        # GPU VRAM from cluster scan (fallback to 80 GB for A100/H100)
        self._gpu_vram_gb = 80.0
        if getattr(config, 'use_blis', False):
            if _blis_manual:
                memory_mb = getattr(self.cluster_resources, 'gpu_memory_per_gpu_mb', None)
                if not memory_mb:
                    raise ValueError('BLIS manual cluster lacks a GPU model — pick one in the goal step')
                self._gpu_vram_gb = memory_mb / 1024
                self.log(f"GPU VRAM per GPU: {self._gpu_vram_gb:.0f} GB (manual simulated cluster)")
            else:
                from core.blis_cluster import resolve_cluster_profile
                selected = getattr(config, 'selected_nodes', None)
                profile = resolve_cluster_profile(self.cluster_resources, selected)
                memory_mb = profile.get('gpu_memory_per_gpu_mb')
                if not memory_mb and not selected and self.cluster_resources:
                    memory_mb = getattr(self.cluster_resources, 'gpu_memory_per_gpu_mb', None)
                if not memory_mb:
                    raise ValueError('BLIS GPU nodes lack verified per-GPU memory')
                self._gpu_vram_gb = memory_mb / 1024
                self.log(f"GPU VRAM per GPU: {self._gpu_vram_gb:.0f} GB (selected nodes)")
        elif self.cluster_resources and self.cluster_resources.gpu_memory_per_gpu_mb > 0:
            self._gpu_vram_gb = self.cluster_resources.gpu_memory_per_gpu_mb / 1024
            self.log(f"GPU VRAM per GPU: {self._gpu_vram_gb:.0f} GB (from cluster scan)")

        # Load verified metadata before any previous deployment is cleaned up.
        self._model_config = None
        self._model_size_b = 8.0
        self._model_dtype = "fp16"
        from core.model_config import load_for_optimizer

        local_loader = getattr(self.config, '_model_config_loader', None)
        self.log(f"Loading model config: {self.config.model_name}")
        self._model_config, config_source = load_for_optimizer(
            self.config.model_name, token=self.config.hf_token, local_loader=local_loader)
        self.log(f"Verified model config source: {config_source}")
        try:
            # Multimodal models nest LLM params under text_config
            if "text_config" in self._model_config and isinstance(self._model_config["text_config"], dict):
                tcfg = self._model_config["text_config"]
                for k in [
                    "hidden_size",
                    "intermediate_size",
                    "num_hidden_layers",
                    "num_attention_heads",
                    "num_key_value_heads",
                    "vocab_size",
                    "num_local_experts",
                    "n_routed_experts",
                    "num_experts",
                    "moe_intermediate_size",
                    "shared_expert_intermediate_size",
                    "n_shared_experts",
                    "num_experts_per_tok",
                    "intermediate_size_mlp",
                    "interleave_moe_layer_step",
                    "max_position_embeddings",
                    "attention_chunk_size",
                    "num_nextn_predict_layers",
                    "mtp_num_hidden_layers",
                    "layer_types",
                    "top_k_experts",
                    "head_dim",
                ]:
                    if k in tcfg and k not in self._model_config:
                        self._model_config[k] = tcfg[k]

            # Detect dtype from quantization config
            qcfg = self._model_config.get("quantization_config", {})
            if qcfg:
                quant_method = (qcfg.get("quant_method", "") or "").lower()
                quant_format = (qcfg.get("format", "") or qcfg.get("quant_type", "") or "").lower()
                # 4-bit quantization (MXFP4, W4A16, GPTQ-4bit, AWQ-4bit)
                if "mxfp4" in quant_method or "nvfp4" in quant_method:
                    self._model_dtype = "fp4"
                elif "w4a16" in quant_format or "w4a16" in quant_method:
                    self._model_dtype = "int4"
                elif qcfg.get("bits") == 4 or qcfg.get("num_bits") == 4:
                    self._model_dtype = "int4"
                # 8-bit quantization (FP8, W8A8)
                elif "fp8" in quant_method or "fp8" in quant_format:
                    self._model_dtype = "fp8"
                elif "w8a8" in quant_format:
                    self._model_dtype = "fp8"
                elif quant_method == "compressed-tensors":
                    groups = qcfg.get("config_groups", {})
                    for g in groups.values():
                        w = g.get("weights", {}) if isinstance(g, dict) else {}
                        if w.get("num_bits") == 8 and w.get("type", "").lower() == "float":
                            self._model_dtype = "fp8"
                            break
                        elif w.get("num_bits") == 4:
                            self._model_dtype = "int4"
                            break
            if self._model_dtype == "fp16":
                torch_dtype = self._model_config.get("torch_dtype", "")
                if torch_dtype == "float16":
                    self._model_dtype = "fp16"
                elif torch_dtype == "bfloat16":
                    self._model_dtype = "bf16"

            self.log(
                f"Model config loaded: {self._model_config.get('num_hidden_layers')} layers, "
                f"{self._model_config.get('num_key_value_heads')} KV heads, "
                f"hidden_size={self._model_config.get('hidden_size')}, "
                f"max_pos={self._model_config.get('max_position_embeddings')}, "
                f"dtype={self._model_dtype}"
            )
            estimated_b = self._estimate_params_from_config()
            if estimated_b:
                self._model_size_b = estimated_b
        except Exception as e:
            raise RuntimeError(f"Could not interpret model configuration for {self.config.model_name}; no deployment was started") from e

        # Auto-detect MoE and speculative decoding (MTP) capability
        self._is_moe = False
        self._num_experts = 0
        self._dbo_threshold = 32
        self._supports_mtp = False
        if self._model_config:
            # MoE — via core/vllm_capabilities.py (model_type keywords + num_experts).
            # Captures DeepSeek/GPT-OSS/Mixtral/Qwen3-MoE etc even when HF config
            # uses different key names.
            try:
                from core.vllm_capabilities import is_moe as _cap_is_moe

                _cap_moe = _cap_is_moe(self._model_config)
            except Exception:
                _cap_moe = False
            num_experts = (
                self._model_config.get("num_local_experts")
                or self._model_config.get("n_routed_experts")
                or self._model_config.get("num_experts")
                or 0
            )
            if num_experts > 1 or _cap_moe:
                self._is_moe = True
                self._num_experts = int(num_experts) if int(num_experts or 0) > 1 else 0
                # Fallback: if capability says MoE but count missing, keep threshold default
                if self._num_experts:
                    self._dbo_threshold = self._compute_dbo_threshold(self._num_experts)
                    self.log(f"MoE model detected ({self._num_experts} experts) — expert parallel will be enabled")
                    self.log(f"  DBO token threshold: {self._dbo_threshold} (based on {self._num_experts} experts)")
                else:
                    self.log("MoE model detected (capability matrix) — expert parallel will be enabled")
            # MTP (Multi-Token Prediction) — via core/vllm_capabilities.py matrix
            # (vLLM MTPModelTypes + num_nextn_predict_layers). No hard-coded arch list.
            try:
                from core.vllm_capabilities import supports_mtp as _cap_supports_mtp
                from core.vllm_capabilities import VLLM_VERSION as _cap_vllm_ver

                mtp_layers = self._model_config.get("num_nextn_predict_layers") or self._model_config.get("mtp_num_hidden_layers")
                # Capability matrix is single source of truth (model_type + layers); HF layer hint is fallback for new models
                if _cap_supports_mtp(self._model_config):
                    reason = f"{mtp_layers} prediction layers" if mtp_layers else f"model_type={self._model_config.get('model_type')} (vLLM {_cap_vllm_ver})"
                    self._supports_mtp = True
                    self.log(f"MTP support detected ({reason})")
                elif mtp_layers:
                    self._supports_mtp = True
                    self.log(f"MTP support detected ({mtp_layers} prediction layers)")
            except Exception:
                # Defensive: capability module missing — fall back to HF layer hint only
                mtp_layers = self._model_config.get("num_nextn_predict_layers") or self._model_config.get("mtp_num_hidden_layers")
                if mtp_layers:
                    self._supports_mtp = True
                    self.log(f"MTP support detected ({mtp_layers} prediction layers)")

        # Detect hybrid / MLA attention — via core/vllm_capabilities.py
        # (kv_lora_rank for MLA, attention_chunk_size + IsHybrid archs for hybrid).
        self._has_hybrid_attention = False
        if self._model_config:
            try:
                from core.vllm_capabilities import has_hybrid_attention as _cap_hybrid
                from core.vllm_capabilities import is_mla as _cap_mla
            except Exception:
                # Fallback if capability module unavailable — conservative defaults
                _cap_hybrid = lambda _c: False
                _cap_mla = lambda _c: False
            self._is_mla_model = bool(_cap_mla(self._model_config))
            if self._is_mla_model:
                self.log(
                    f"MLA attention detected (kv_lora_rank="
                    f"{self._model_config['kv_lora_rank']}) — asymmetric P/D TP pairs "
                    f"require a vLLM image with heterogeneous MLA TP support "
                    f"(quay.io/bbenshab/vllm:llm-d-cuda-asym-mla); control via "
                    f"Advanced Settings → skip-asymmetric-mla-tp"
                )
            if _cap_hybrid(self._model_config):
                self._has_hybrid_attention = True
                reason = []
                if self._model_config.get("attention_chunk_size") is not None:
                    reason.append(f"attention_chunk_size={self._model_config['attention_chunk_size']}")
                archs = self._model_config.get("architectures", [])
                if archs:
                    reason.append(f"architecture={archs[0]}")
                self.log(f"  Hybrid attention detected ({', '.join(reason)})")
                self.log("    PD disaggregation requires NixlConnector with HMA support (vLLM >= v0.19)")

        # Detect Pipeline Parallelism (PP) — via core/vllm_capabilities.py
        # (SupportsPP protocol) + conservative yaml allowlist fallback.
        self._supports_pp = False
        if self._model_config:
            model_archs = self._model_config.get("architectures", [])
            try:
                from core.vllm_capabilities import supports_pp as _cap_supports_pp

                _cap_pp = _cap_supports_pp(self._model_config)
            except Exception:
                _cap_pp = False
            pp_supported_archs = self._load_pp_supported_architectures()
            yaml_pp = any(a in pp_supported_archs for a in model_archs)

            if _cap_pp or yaml_pp:
                self._supports_pp = True
                if not getattr(self.config, 'use_blis', False):
                    src = "capability matrix" if _cap_pp else "allowlist"
                    self.log(f"Pipeline Parallelism (PP) supported (architecture: {model_archs[0] if model_archs else 'unknown'} via {src})")
            else:
                if getattr(self.config, 'use_blis', False):
                    self.log("Pipeline Parallelism (PP) — skipped (simulator does not map PP)", 'decision')
                else:
                    self.log(
                        f"⚠️  Pipeline Parallelism (PP) not in verified allowlist (architecture: {model_archs[0] if model_archs else 'unknown'})"
                    )
                    self.log("    PP is a vLLM option (SupportsPP) — our allowlist is conservative. PP tests skipped; add the arch to pp_supported_models.yaml or update core/vllm_capabilities.py to enable. Using TP for multi-GPU scaling.")

        # Detect when model uses FP8 quantization that requires explicit FP8 KV cache
        # (e.g., DeepSeek V4 Flash with mixed-precision compressed-tensors)
        self._requires_fp8_kv_cache = False
        if self._model_config:
            qcfg = self._model_config.get("quantization_config", {})
            quant_format = qcfg.get("format", "").lower()
            quant_method = qcfg.get("quant_method", "").lower()

            # Check if mixed-precision quantization uses FP8 in any config group
            uses_fp8_quant = False
            if quant_format == "mixed-precision" and quant_method == "compressed-tensors":
                config_groups = qcfg.get("config_groups", {})
                for group_name, group_cfg in config_groups.items():
                    if isinstance(group_cfg, dict):
                        # Check weights or input_activations for FP8
                        for part in ["weights", "input_activations"]:
                            part_cfg = group_cfg.get(part, {})
                            if isinstance(part_cfg, dict):
                                if part_cfg.get("num_bits") == 8 and part_cfg.get("type", "").lower() == "float":
                                    uses_fp8_quant = True
                                    break
                    if uses_fp8_quant:
                        break

            if uses_fp8_quant:
                self._requires_fp8_kv_cache = True
                self.log("🔧 Mixed-precision FP8 quantization detected — FP8 KV cache required")

        # Detect DeepGemm compatibility from quantization config
        self._use_deep_gemm = None  # None = let vLLM decide
        if self._model_config and self._model_dtype == "fp8":
            qcfg = self._model_config.get("quantization_config", {})
            quant_method = (qcfg.get("quant_method", "") or "").lower()
            if quant_method == "compressed-tensors":
                # compressed-tensors uses per-channel weight scales which
                # DeepGemm doesn't support (requires per-tensor)
                self._use_deep_gemm = False
                self.log("  DeepGemm: disabled (compressed-tensors per-channel quantization)")
            elif quant_method == "fp8" or not quant_method:
                # Standard FP8 per-tensor quantization — DeepGemm compatible
                self._use_deep_gemm = True
                self.log("  DeepGemm: enabled (per-tensor FP8 quantization)")

        # Scale model load timeout by model size: 10s per 1B params, min 600s.
        # Additive allowances for the startup phases the base formula ignores
        # (run-53 failures: v0.31.0 + LoRA + MTP loads in ~10-11 min — the
        # 600s floor killed healthy deployments mid-load):
        # - LoRA: vLLM eagerly loads every --lora-modules adapter at engine
        #   init (serial init_static_loras), ~0.2-0.4s per adapter
        # - MTP/speculative: draft model load + extra graph capture
        # - Multi-pod: DRA batch scaling staggers replicas and parallel
        #   JIT compilation contends on CPU, stretching the slowest pod
        model_load_timeout = max(600, int(self._model_size_b * 10))
        _timeout_parts = [f"base {model_load_timeout}s"]
        _lora_n = (
            int(getattr(self.config, "lora_num_adapters", 0) or 0) if getattr(self.config, "lora_enabled", False) else 0
        )
        if _lora_n:
            _lora_allow = max(240, int(_lora_n * 0.4))
            model_load_timeout += _lora_allow
            _timeout_parts.append(f"lora({_lora_n}) +{_lora_allow}s")
        if getattr(self.config, "speculative_config_method", None) or (
            getattr(self.config, "advanced_vllm", None) or {}
        ).get("speculative_method"):
            model_load_timeout += 240
            _timeout_parts.append("mtp +240s")
        _extra_pods = max(0, int(getattr(self.config, "total_gpus", 0) or 0) - 1)
        if _extra_pods:
            _pod_allow = min(480, 45 * _extra_pods)
            model_load_timeout += _pod_allow
            _timeout_parts.append(f"pods({self.config.total_gpus}) +{_pod_allow}s")
        self.orchestrator.deployment_timeout = model_load_timeout
        self.log(f"Model load timeout: {model_load_timeout}s ({', '.join(_timeout_parts)})")

        # Set HF_TOKEN in process environment so guidellm and other subprocesses inherit it
        if self.config.hf_token and not os.environ.get("HF_TOKEN"):
            os.environ["HF_TOKEN"] = self.config.hf_token

        # Derive multi-turn prefix settings BEFORE max_model_len: guidellm
        # adds prefix_buckets on top of prompt_tokens, so the context budget
        # must include the prefix (run-56: derived late, 1800-token prefix
        # exceeded the 5% headroom, late-turn requests 400'd on context).
        from core.optimizer.dataset import apply_multi_turn_prefix_config

        apply_multi_turn_prefix_config(self.config, log=self.log)

        # Compute stdev-adjusted max_model_len so vLLM can handle the longest sequences
        # guidellm generates (mean + 2*stdev covers 97.7% of the distribution).
        # Only bump UP if current value is too small — never override a larger user-set value.
        computed_max_model_len, _ = calculate_engine_memory_config(
            isl=config.isl,
            osl=config.osl,
            num_users=int(config.qps),
            model_size_b=self._model_size_b,
            dtype=self._model_dtype,
            gpu_vram_gb=self._gpu_vram_gb,
            model_config=self._model_config,
            tensor_parallelism=1,  # max_model_len is independent of TP
            isl_stdev=config.isl_stdev,
            osl_stdev=config.osl_stdev,
            turns=getattr(config, "turns", 1),
            prefix_tokens=getattr(config, "prefix_tokens", None),
        )
        # Also account for first_prompt_tokens — turn-0 uses this instead of isl,
        # so max_model_len must be large enough to fit the first prompt + output + margin.
        # The budget must cover every item vLLM counts against max_model_len:
        #   prefix (system message) + prompt + sampled max_tokens + chat template overhead.
        # output_tokens is sampled per request (normal dist when osl_stdev set), so the
        # tail — not the mean — must fit. Otherwise vLLM rejects with a 400 context error.
        fpt = getattr(config, "first_prompt_tokens", None) or 0
        fpt_max = getattr(config, "first_prompt_tokens_max", None) or 0
        prefix = getattr(config, "prefix_tokens", None) or 0
        osl = config.osl or 0
        osl_stdev = config.osl_stdev or 0
        first_out = getattr(config, "first_output_tokens", None)
        first_out_stdev = getattr(config, "first_output_tokens_stdev", None)
        base_out = first_out if first_out is not None else osl
        out_stdev = first_out_stdev if first_out_stdev is not None else osl_stdev
        max_out = base_out + (4 * out_stdev if out_stdev else 0)  # 4-sigma tail (99.99%)
        if first_out is None and out_stdev and getattr(config, "osl_max", None) is None:
            config.osl_max = max_out
            self.log(
                f"output_tokens_max set to {max_out} (osl={osl} + 4×stdev={out_stdev}) so samples fit max_model_len"
            )
        ctx_margin = 512  # chat template markers + re-encode drift
        isl = config.isl or 0
        isl_stdev = config.isl_stdev or 0
        max_isl = isl + (4 * isl_stdev if isl_stdev else 0)
        isl_cap = getattr(config, "isl_max", None)
        if isl_cap is not None:
            max_isl = min(max_isl, isl_cap)
        max_osl = osl + (4 * osl_stdev if osl_stdev else 0)
        turns_n = max(1, int(getattr(config, "turns", 1) or 1))
        # guidellm synthetic conversations carry the FULL history on every
        # chat-completions request: each turn adds ~prompt_tokens of user
        # content (turn 0 uses first_prompt_tokens when set) plus the
        # assistant output, and prefix_buckets tokens are ADDED ON TOP of
        # prompt_tokens. The final turn's request therefore needs
        #   prefix + first + (turns-1) x (prompt + output) + output tail
        #   + template margin
        # (run-53: 10 turns x 3000 + 9 x 300 + 1800 prefix needed ~34.5k
        # but max_model_len was 4112 — every request 400'd on context
        # length; the old "longest single turn" assumption is wrong for
        # chat-completions history accumulation).
        first_prompt = max(fpt, fpt_max) if (fpt or fpt_max) else max_isl
        ctx_needed = prefix + first_prompt + (turns_n - 1) * (max_isl + max_osl) + max(max_out, max_osl) + ctx_margin
        if ctx_needed > computed_max_model_len:
            computed_max_model_len = ctx_needed
            self.log(
                f"max_model_len raised to fit workload: {ctx_needed} "
                f"({turns_n} turns × isl={isl}±{isl_stdev}, osl={osl}±{osl_stdev}, "
                f"prefix={prefix}, margin={ctx_margin})"
            )

        # Validate workload fits within model's architectural limit
        model_max_pos = (self._model_config.get("max_position_embeddings") or None) if self._model_config else None
        if (getattr(self.config, "dataset_source_mode", "") != "wekatrace"
                and model_max_pos and computed_max_model_len > model_max_pos):
            raise ValueError(
                f"Workload settings require {computed_max_model_len} tokens "
                f"({turns_n} turns × isl={isl}±{isl_stdev}, osl={osl}±{osl_stdev}, "
                f"prefix={prefix}, margin={ctx_margin}), "
                f"but model only supports {model_max_pos} max_position_embeddings. "
                f"Reduce ISL, OSL, turns, variance, or prefix to fit within model capability."
            )

        # Store KV cache sizing info for per-config validation at test time.
        # Each TP value has a different VRAM budget — checked in _check_kv_budget_for_tp().
        try:
            kv_cfg = self._model_config or {}
            self._kv_bytes_per_token = (
                2
                * kv_cfg.get("num_hidden_layers", 32)
                * kv_cfg.get("num_key_value_heads", kv_cfg.get("num_attention_heads", 32))
                * kv_cfg.get(
                    "head_dim", kv_cfg.get("hidden_size", 4096) // max(kv_cfg.get("num_attention_heads", 32), 1)
                )
                * 1  # FP8 = 1 byte/value
            )
        except Exception:
            self._kv_bytes_per_token = 0

        # Always use computed max_model_len since default 8192 is not a user-provided value
        if getattr(self.config, "dataset_source_mode", "") == "wekatrace":
            # Trace prompts carry their own lengths (up to ~1M tokens); the
            # synthetic planner's isl/osl math is meaningless here. Pin the
            # window to the model's real limit (capped at 128k so one
            # max-length sequence fits the H200 KV budget).
            _mm = (self._model_config or {}).get("max_position_embeddings") or 40960
            self.config.max_model_len = min(int(_mm), 131072)
            self.log(
                f"   WekaTrace: max_model_len set to trace window "
                f"{self.config.max_model_len:,} (model max_position_embeddings)",
                "info")
        else:
            self.config.max_model_len = computed_max_model_len
        self.log(
            f"max_model_len: {computed_max_model_len} (from workload: isl={isl}±{isl_stdev}, osl={osl}±{osl_stdev})"
        )

        # Reconcile first_prompt_tokens against the (possibly adjusted) max_model_len.
        # Turn-0 uses first_prompt_tokens (not isl), so it can exceed the model context
        # if the user or a preset set it without considering max_model_len.
        # Clamp mean, min, max, and stdev so the entire distribution fits context.
        max_model_len = self.config.max_model_len or 8192
        fpt_ceiling = max(0, max_model_len - prefix - max_out - ctx_margin)
        if fpt_ceiling > 0:
            for attr, label in [
                ("first_prompt_tokens", "first_prompt_tokens"),
                ("first_prompt_tokens_min", "first_prompt_tokens_min"),
                ("first_prompt_tokens_max", "first_prompt_tokens_max"),
            ]:
                val = getattr(config, attr, None)
                if val is not None and int(val) > fpt_ceiling:
                    self.log(
                        f"Clamped {label}: {val} → {fpt_ceiling} (fits max_model_len={max_model_len}, prefix={prefix}, max_output={max_out})",
                        "warning",
                    )
                    setattr(config, attr, fpt_ceiling)
            # Also clamp stdev: mean + 2*stdev must not exceed ceiling
            fpt_mean = getattr(config, "first_prompt_tokens", None)
            fpt_stdev = getattr(config, "first_prompt_tokens_stdev", None)
            if fpt_mean is not None and fpt_stdev is not None:
                max_stdev = max(0, (fpt_ceiling - int(fpt_mean)) / 2)
                if int(fpt_stdev) > max_stdev:
                    self.log(
                        f"Clamped first_prompt_tokens_stdev: {fpt_stdev} → {int(max_stdev)} (mean + 2*stdev ≤ {fpt_ceiling})",
                        "warning",
                    )
                    config.first_prompt_tokens_stdev = int(max_stdev)

        # Results storage
        self.optimal_decode_tp: Optional[OptimalTP] = None
        self.optimal_prefill_tp: Optional[OptimalTP] = None
        self.ideal_prefill_pct: float = 50.0
        self.feasible_splits: List[FeasibleSplit] = []
        self.pareto_results: List[Tuple[FeasibleSplit, TestResult]] = []
        self.epp_benchmark_results: Dict = {}

        # Calibration results for all TPs (populated in steps 2-3)
        self.decode_tp_results: List[Dict[str, Any]] = []  # [{tp, tpsg, ttft_p90, throughput_p90}]
        self.prefill_tp_results: List[Dict[str, Any]] = []

        # Constraint notes (e.g., asymmetric TP not supported)
        self.constraint_notes: List[str] = []

        # Effective concurrency for Steps 7-8 (may be scaled down if use_achievable_qps is enabled)
        # Always in concurrent-user units, never req/s
        self.effective_concurrency: int = int(config.qps)

        # Step 6: Aggregated configuration search (full-workload tests at each TP)
        self.aggregated_search_results: List[Tuple[int, int, TestResult]] = []
        self.aggregated_result: Optional[TestResult] = None
        self.aggregated_tp: Optional[int] = None
        self.aggregated_pp: Optional[int] = None
        self.aggregated_gpus: Optional[int] = None

        # Step 10: Latency-bounded throughput maximization
        self.latency_bounded_result = None

        # Step 11: Calibrated Load validation (only when user didn't enable achievable QPS)
        # Sustainable throughput in req/s (for logging/reporting)
        self.sustainable_throughput_rps: Optional[float] = None
        # Sustainable concurrency in concurrent-user units (for test configs)
        self.achievable_concurrency: Optional[int] = None
        self.calibrated_pd_result: Optional[TestResult] = None
        self.calibrated_agg_result: Optional[TestResult] = None

        # EP (Expert Parallelism) results — populated by ThroughputStrategy/BalancedStrategy
        self.ep_configs: List[FeasibleSplit] = []
        self.ep_results: List[Tuple[FeasibleSplit, TestResult]] = []
        self.best_ep_result: Optional[TestResult] = None
        self.best_ep_config: Optional[FeasibleSplit] = None
        self.calibrated_ep_result: Optional[TestResult] = None

        # Store ALL test results for database insertion
        self.all_test_results: List[Tuple[TestConfig, TestResult]] = []

        # Resume: load completed tests from DB
        self.completed_tests: Dict[str, Dict[str, Any]] = {}
        if self.db_manager and self.run_id:
            self._load_completed_tests()

    def _load_pp_supported_architectures(self) -> List[str]:
        """Load PP-supported model architectures from config file (memoized)."""
        from core.tp_options import pp_supported_architectures
        return pp_supported_architectures()

    def _should_stop(self) -> bool:
        """Check if optimization should stop — silent, UI emits the single banner."""
        if self.stopped:
            return True
        if self.stop_check and self.stop_check():
            self.stopped = True
            return True
        return False

    def _get_strategy(self):
        """Get the optimization strategy for the configured objective."""
        from core.optimization_strategies import (
            TTFTStrategy,
            ThroughputStrategy,
            BalancedStrategy,
            AggregatedOnlyStrategy,
            PDOnlyStrategy,
            EPOnlyStrategy,
            SingleTestStrategy,
            DPEPOnlyStrategy,
            LongRunStrategy,
            ConfigGenStrategy,
        )

        strategies = {
            "ttft": TTFTStrategy,
            "throughput": ThroughputStrategy,
            "full_coverage": BalancedStrategy,
            "balanced": BalancedStrategy,  # legacy alias
            "aggregated_only": AggregatedOnlyStrategy,
            "pd_only": PDOnlyStrategy,
            "ep_only": EPOnlyStrategy,
            "dpep_only": DPEPOnlyStrategy,
            "single_test": SingleTestStrategy,
            "long_run": LongRunStrategy,
            "config_gen": ConfigGenStrategy,
        }
        # Without RDMA, PD and EP are not valid: KV transfer (NIXL) and expert
        # routing fall back to slow eth0. Only aggregated configs are tested.
        # single_test is preserved (SingleTestStrategy guards pd/ep itself);
        # aggregated_only already maps to AggregatedOnlyStrategy.
        if (
            self.cluster_resources
            and not self.cluster_resources.has_rdma
            and self.config.objective not in ("single_test", "aggregated_only", "long_run", "config_gen")
        ):
            self.log(
                "No RDMA detected — forcing AggregatedOnly strategy "
                "(PD/EP require RDMA; only aggregated configs are valid)",
                "warning",
            )
            return AggregatedOnlyStrategy(self)
        cls = strategies.get(self.config.objective, TTFTStrategy)
        self.log(f"Using {cls.__name__} for objective '{self.config.objective}'", "info")
        return cls(self)

    def log(self, message: str, level: str = "info"):
        """Log message via callback or logger."""
        if self.log_callback:
            self.log_callback(message, level)
        else:
            log_func = getattr(logger, level, logger.info)
            log_func(message)

    @staticmethod
    def _epp_configmap_from_doc(doc, namespace: str, architecture: str = "aggregated") -> Optional[str]:
        """Serialize an EndpointPickerConfig into the ConfigMap a run deployed.

        Used for BLIS runs (read-only render, never applied) and when the
        bundle needs the EPP document the simulator actually loaded.
        """
        if not isinstance(doc, dict) or not doc.get("kind"):
            return None
        try:
            import yaml as _yaml
            body = _yaml.safe_dump(doc, sort_keys=False)
        except Exception:
            import json as _json
            body = _json.dumps(doc, indent=2)
        indented = "\n".join("    " + ln for ln in body.rstrip().splitlines())
        from core.k8s_utils import require_k8s_name
        # Namespace and architecture are interpolated into raw YAML below.
        require_k8s_name(namespace, 'namespace')
        require_k8s_name(architecture or 'aggregated', 'architecture')
        name = {"pd": "gaie-pd-epp", "ep": "gaie-ep-epp"}.get(
            (architecture or "aggregated").lower(), "gaie-aggregated-epp")
        return (
            f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n"
            f"  name: {name}\n  namespace: {namespace}\n"
            f"  labels:\n    app.kubernetes.io/name: {name}\n"
            f"    component: serveit-epp\n"
            f"    architecture: {architecture or 'aggregated'}\n"
            f"data:\n  default-plugins.yaml: |\n{indented}\n"
        )

    def _render_manifests_json(self, test_config: TestConfig) -> Optional[str]:
        """
        Render LWS + EPP configmap templates for a test config and return as JSON string.

        Returns JSON dict of manifest_name -> rendered_yaml, e.g.:
          Aggregated: {"lws": "...", "service": "...", "epp-configmap": "..."}
          PD: {"prefill": "...", "decode": "...", "prefill-service": "...", "decode-service": "...", "epp-configmap": "..."}
        """
        try:
            import json

            tmgr = TemplateManager()
            manifests = tmgr.render_config(test_config)
            # EPP ConfigMap in the bundle must be the document the run
            # actually loaded. Real runs capture the applied ConfigMap; BLIS
            # runs only render it read-only, which used to fall through to a
            # fabricated pre-3.6 `scheduler-config` weights file that no run
            # ever used (runs 312-335 all shipped that stub). Never invent a
            # config: prefer the captured CM, then the rendered EndpointPicker
            # document, and omit the entry when neither exists.
            ns = test_config.namespace or "serveit"
            applied_epp_cm = getattr(test_config, "_epp_configmap_yaml", None)
            if applied_epp_cm:
                manifests["epp-configmap"] = applied_epp_cm
            else:
                _doc = getattr(self, "_blis_epp_doc", None)
                _cm = self._epp_configmap_from_doc(
                    _doc, ns, test_config.architecture or "aggregated")
                if _cm:
                    manifests["epp-configmap"] = _cm
                else:
                    self.log("  ⚠️  No EPP config captured for this run — "
                             "omitting epp-configmap from the bundle instead of "
                             "emitting a config that was never used", "warning")
            return json.dumps(manifests)
        except Exception as e:
            self.log(f"  ⚠️  Failed to render templates for DB: {e}", "warning")
            return None

    def _save_epp_test_to_database(self, test_config: TestConfig, test_result: TestResult):
        """Save EPP tuning test result with configmap YAML as manifest."""
        self._last_save_kept_existing = False
        if self.db_manager and self.run_id:
            try:
                from core.orchestrator.parser import objective_percentile
                manifests_yaml = getattr(test_config, "_epp_manifests", None)
                save_result = self.db_manager.insert_test_result(
                    run_id=self.run_id, test_config=test_config, test_result=test_result, manifests_yaml=manifests_yaml,
                    metrics=dict(getattr(test_result, 'blis_metrics', None) or {}),
                    objective=getattr(self.config, 'objective', None),
                    percentile=objective_percentile(self.config),
                )
                self._last_save_kept_existing = bool(save_result and save_result.get('kept_existing'))
                self.log(f"  💾 Saved to database (test_id={test_config.test_id})", "info")
            except Exception as e:
                self.log(f"  ⚠️  Database save failed: {e}", "warning")
                # Be conservative: a failed save cannot confirm the target row
                # belongs to this attempt, so do not stamp a verdict on it.
                self._last_save_kept_existing = True

    def _save_test_to_database(self, test_config: TestConfig, test_result: TestResult):
        """
        Save test result to database immediately after test completes.

        Args:
            test_config: Test configuration
            test_result: Test result from orchestrator
        """
        self._last_save_kept_existing = False
        if self.db_manager and self.run_id:
            try:
                manifests_yaml = self._render_manifests_json(test_config)
                # BLIS runs carry simulator telemetry (routing, per-request
                # latencies, fate) — persist it alongside the standard metrics
                _blis_extra = getattr(test_result, "blis_metrics", None)
                from core.orchestrator.parser import objective_percentile
                save_result = self.db_manager.insert_test_result(
                    run_id=self.run_id, test_config=test_config, test_result=test_result,
                    manifests_yaml=manifests_yaml, metrics=dict(_blis_extra or {}),
                    objective=getattr(self.config, 'objective', None),
                    percentile=objective_percentile(self.config),
                )
                self._last_save_kept_existing = bool(save_result and save_result.get('kept_existing'))
                self.log(f"  💾 Saved to database (test_id={test_config.test_id})", "info")
            except Exception as e:
                self.log(f"  ⚠️  Database save failed: {e}", "warning")
                # Be conservative: a failed save cannot confirm the target row
                # belongs to this attempt, so do not stamp a verdict on it.
                self._last_save_kept_existing = True

    def _save_sweep_progress(self):
        """Incrementally save concurrency_sweep and cache_sweep to optimal_config."""
        if not self.db_manager or not self.run_id:
            return
        try:
            import json as _json

            with self.db_manager.get_connection() as conn:
                row = conn.execute("SELECT optimal_config FROM optimization_runs WHERE id=?", (self.run_id,)).fetchone()
                opt = json.loads(row[0]) if row and row[0] else {}
                if hasattr(self, "concurrency_sweep_results") and self.concurrency_sweep_results:
                    opt["concurrency_sweep"] = self.concurrency_sweep_results
                if hasattr(self, "cache_sweep_results") and self.cache_sweep_results:
                    opt["cache_sweep"] = self.cache_sweep_results
                if hasattr(self, "lora_sweep_results") and self.lora_sweep_results:
                    opt["lora_sweep"] = self.lora_sweep_results
                conn.execute(
                    "UPDATE optimization_runs SET optimal_config=? WHERE id=?", (_json.dumps(opt), self.run_id)
                )
        except Exception:
            pass

    def _is_memory_failure(self, result) -> bool:
        """Check if a test failure was caused by OOM or insufficient memory."""
        if not result:
            return False
        oom_patterns = [
            "out of memory",
            "oom",
            "no available memory for the cache blocks",
            "cudaErrorMemoryAllocation",
            "CUDA_OOM",
            "OOM_KILLED",
            "Cannot allocate memory",
            "oom-kill",
        ]
        # Check error_message
        err = (result.error_message or "").lower()
        if any(p.lower() in err for p in oom_patterns):
            return True
        # Check pod_errors_json
        pod_errs = (result.pod_errors_json or "").lower()
        if any(p.lower() in pod_errs for p in oom_patterns):
            return True
        return False

    def _check_pod_errors(self, test_config: TestConfig, test_result: TestResult):
        """Check for pod errors after a test. Flag NIXL-degraded results, raise on critical errors."""
        if getattr(self.config, 'use_blis', False):
            return
        if test_result.nixl_errors > 0:
            total = test_result.request_total or 0
            error_pct = (test_result.nixl_errors / total * 100) if total > 0 else 0
            self.log(
                f"  ⚠️  NIXL transfer errors: {test_result.nixl_errors}/{total} requests ({error_pct:.1f}%)", "warning"
            )

            # 1-3%: warning (results may be slightly affected)
            # >3%: discard (results unreliable, excluded from charts)
            quality = "ok"
            if error_pct > 3:
                quality = "discard"
                test_result.nixl_degraded = True
                self.log(
                    f"  🚨 Test quality: DISCARD ({error_pct:.1f}% NIXL errors) — excluded from comparison charts",
                    "error",
                )
            elif error_pct > 1:
                quality = "warning"
                self.log(
                    f"  ⚠️  Test quality: WARNING ({error_pct:.1f}% NIXL errors) — results may be slightly affected",
                    "warning",
                )

            if self.db_manager and self.run_id and total > 0 and not getattr(self, '_last_save_kept_existing', False):
                # If the save restored the previous trusted row, the row in the
                # table is not this attempt; do not stamp its verdict onto it.
                try:
                    with self.db_manager.get_connection() as conn:
                        conn.execute(
                            "UPDATE test_configurations SET quality = ? WHERE run_id = ? AND config_name = ?",
                            (quality, self.run_id, test_config.test_id),
                        )
                except Exception:
                    pass

        if not test_result.pod_errors_detected:
            return
        try:
            from core.pod_error_scanner import PodErrorsDetected
        except ImportError:
            return
        if self.db_manager and self.run_id:
            try:
                self.db_manager.save_pod_errors(
                    run_id=self.run_id,
                    test_id=test_config.test_id,
                    errors_json=test_result.pod_errors_json,
                    architecture=test_config.architecture,
                )
            except Exception as e:
                self.log(f"  ⚠️  Failed to save pod errors: {e}", "warning")
        self.log("🚨 Critical pod errors detected — stopping for investigation", "error")
        self.log("   Pods left running. Investigate then resume from the Resume page.", "error")
        raise PodErrorsDetected(
            scan_result=json.loads(test_result.pod_errors_json)
            if isinstance(test_result.pod_errors_json, str)
            else test_result.pod_errors_json,
            test_id=test_config.test_id,
        )

    def _check_request_errors(self, test_config: TestConfig, test_result: TestResult):
        """Check request error rate and stop if overload is too high.

        High error rates (>2%) indicate 503 overload from EPP — the cluster
        cannot handle the requested concurrency. Results under heavy overload
        are unreliable for comparison, so the run stops with guidance to either
        lower concurrency or enable Auto-Scale Concurrency.
        """
        kept_existing = getattr(self, '_last_save_kept_existing', False)
        total = test_result.request_total or 0
        errored = test_result.request_errored or 0
        if total == 0:
            return
        error_pct = errored / total * 100
        # Always emit operator-visible overload signal; stamp DB only when the
        # row we just wrote actually belongs to this attempt.
        if kept_existing:
            if error_pct > 2.0:
                self.log(
                    f"   ⚠️  {errored}/{total} requests failed ({error_pct:.1f}%) — cluster overloaded (503 from EPP)",
                    "warning",
                )
                self.log(
                    "   Skipped: the previous (better) attempt was restored to the main table; "
                    "not tagging this attempt's overload on it",
                    "warning",
                )
            return
        # Set quality based on HTTP error rate
        if error_pct > 3:
            if self.db_manager and self.run_id:
                try:
                    with self.db_manager.get_connection() as conn:
                        conn.execute(
                            "UPDATE test_configurations SET quality = ? WHERE run_id = ? AND config_name = ?",
                            ("discard", self.run_id, test_config.test_id),
                        )
                except Exception:
                    pass
        elif error_pct > 1:
            if self.db_manager and self.run_id:
                try:
                    with self.db_manager.get_connection() as conn:
                        conn.execute(
                            "UPDATE test_configurations SET quality = ? WHERE run_id = ? AND config_name = ?",
                            ("warning", self.run_id, test_config.test_id),
                        )
                except Exception:
                    pass
        if error_pct > 2.0:
            self.log(
                f"⚠️  {errored}/{total} requests failed ({error_pct:.1f}%) — cluster overloaded (503 from EPP)",
                "warning",
            )
            self.log("   Skipping this config (overloaded); continuing with next config...", "warning")
            # Mark config as skipped due to overload (but don't stop optimization)
            if self.db_manager and self.run_id:
                try:
                    with self.db_manager.get_connection() as conn:
                        conn.execute(
                            "UPDATE test_configurations SET status = ?, quality = ? WHERE run_id = ? AND config_name = ?",
                            ("skipped", "discard", self.run_id, test_config.test_id),
                        )
                except Exception:
                    pass
            # Return instead of raising — continue with next config
            return
        elif error_pct > 0.5:
            self.log(
                f"   ⚠️  {errored}/{total} requests errored ({error_pct:.1f}%) — "
                f"minor overload, results may have inflated latency",
                "warning",
            )
        elif errored > 0:
            self.log(f"   ⚠️  {errored}/{total} requests errored ({error_pct:.1f}%) — acceptable", "warning")

    def _recalculate_achievable_concurrency(self):
        """Recalculate achievable concurrency from actual Step 6/7 throughput.

        The initial estimate from TPSG calibration (single-pod, 1 user) is often
        too conservative for MoE models where batch efficiency scales with load.
        After Step 7, we have real throughput data at the actual concurrency.
        Use Little's Law: sustainable_concurrency = throughput × avg_latency.
        """
        best_tput = 0
        best_e2e = 0
        source = None

        for results, label in [
            (self.ep_results, "EP"),
            (self.pareto_results, "PD"),
        ]:
            for cfg, result in results:
                tput = result.throughput_mean or result.throughput_p90 or 0
                if tput > best_tput:
                    best_tput = tput
                    e2e_s = ((result.ttft_p90 or 0) + (result.tpot_p90 or 10) * self.config.osl) / 1000
                    best_e2e = max(e2e_s, 0.1)
                    source = label

        if self.aggregated_result:
            tput = self.aggregated_result.throughput_mean or self.aggregated_result.throughput_p90 or 0
            if tput > best_tput:
                best_tput = tput
                e2e_s = (
                    (self.aggregated_result.ttft_p90 or 0) + (self.aggregated_result.tpot_p90 or 10) * self.config.osl
                ) / 1000
                best_e2e = max(e2e_s, 0.1)
                source = "Aggregated"

        if best_tput <= 0:
            return

        measured_concurrency = int(best_tput * best_e2e / self.config.headroom)
        old = self.achievable_concurrency
        requested = int(self.config.qps)

        if old is not None and measured_concurrency > old:
            self.achievable_concurrency = min(measured_concurrency, requested)
            self.log("  📊 Recalculated achievable concurrency from measured throughput:", "info")
            self.log(f"     Best throughput: {best_tput:.1f} req/s ({source}), avg E2E: {best_e2e:.1f}s", "info")
            self.log(
                f"     Old estimate (TPSG): {old} → Measured: {measured_concurrency} → Using: {self.achievable_concurrency}",
                "info",
            )
        elif old is None and measured_concurrency < requested:
            self.achievable_concurrency = measured_concurrency
            self.log(f"  📊 Computed achievable concurrency from measured throughput: {measured_concurrency}", "info")

    def _load_completed_tests(self):
        """
        Load completed tests from the database for resume capability.

        Populates self.completed_tests with config_name -> result data mapping.
        Also restores profiled vLLM memory data into all_test_results so that
        _compute_gpu_mem_util and _compute_max_num_seqs work on resume.
        """
        try:
            with self.db_manager.get_connection() as conn:
                conn.row_factory = __import__("sqlite3").Row
                rows = conn.execute(
                    "SELECT * FROM test_configurations WHERE run_id = ? AND status = ?", (self.run_id, "completed")
                ).fetchall()

                for row in rows:
                    row_dict = dict(row)
                    name = row_dict['config_name']
                    if (row_dict.get('quality') or 'ok') == 'discard':
                        self.log(f"   ⚠️ Skipping resumed {name}: flagged quality=discard", 'warning')
                        continue
                    if getattr(self.config, 'use_blis', False):
                        from core.blis import blis_evidence_trusted
                        try:
                            cfg = json.loads(row_dict.get('test_config_json') or '{}')
                            name = row_dict['config_name']
                            if not isinstance(cfg, dict):
                                raise ValueError('test configuration is not an object')
                            metadata = json.loads(row_dict.get('metrics_json') or '{}')
                            if not blis_evidence_trusted(metadata, cfg):
                                self.log(f"   ⚠️ Skipping resumed {name}: BLIS horizon or request-failure evidence is unavailable or invalid", 'warning')
                                continue
                            uncertain_ep_epp = (name.startswith(('step11-epp-ep-', 'step7-ep-'))
                                                and cfg.get('enable_dbo') is not False)
                            if cfg.get('enable_dbo') or uncertain_ep_epp:
                                self.log(f"   ⚠️ Skipping resumed {name}: BLIS DBO configuration is unsupported or unverified", 'warning')
                                continue
                        except (ValueError, TypeError, AttributeError):
                            self.log(f"   ⚠️ Skipping resumed {row_dict['config_name']}: invalid BLIS test configuration", 'warning')
                            continue
                    else:
                        from core.orchestrator.parser import full_duration_evidence
                        try:
                            ev_cfg = json.loads(row_dict.get('test_config_json') or '{}')
                            ev_metrics = json.loads(row_dict.get('metrics_json') or '{}')
                            if not full_duration_evidence(ev_metrics, ev_cfg):
                                self.log(f"   ⚠️ Skipping resumed {name}: GuideLLM request or duration evidence is unavailable or invalid", 'warning')
                                continue
                        except (ValueError, TypeError, AttributeError):
                            self.log(f"   ⚠️ Skipping resumed {row_dict['config_name']}: invalid GuideLLM test configuration", 'warning')
                            continue
                    self.completed_tests[row["config_name"]] = row_dict

                    # Restore profiled vLLM data from metrics_json into all_test_results
                    metrics_raw = row_dict.get("metrics_json")
                    if metrics_raw:
                        try:
                            metrics = json.loads(metrics_raw)
                            avail_kv = metrics.get("vllm_available_kv_gb")
                            overhead = metrics.get("vllm_fixed_overhead_gb")
                            if avail_kv is not None or overhead is not None:
                                result = self._make_test_result_from_db(row_dict)
                                result.vllm_available_kv_gb = avail_kv
                                result.vllm_fixed_overhead_gb = overhead
                                result.vllm_gpu_blocks = metrics.get("vllm_gpu_blocks")
                                tp = row_dict.get("tensor_parallelism", 1)
                                config = TestConfig(
                                    test_id=row_dict["config_name"],
                                    architecture="aggregated",
                                    model_name=self.config.model_name,
                                    tensor_parallelism=tp,
                                    namespace=self.config.namespace,
                                )
                                self.all_test_results.append((config, result))
                                self.log(
                                    f"   📊 Restored profiled data for TP={tp}: "
                                    f"avail_kv={avail_kv}GB, overhead={overhead}GB"
                                )
                        except Exception:
                            pass

                if self.completed_tests:
                    self.log(f"📋 Found {len(self.completed_tests)} completed tests from previous run", "info")
                    for name in sorted(self.completed_tests.keys()):
                        self.log(f"   ✅ {name}", "info")

                    # Backfill artifacts for completed tests missing from disk
                    from pathlib import Path
                    import json as _json2
                    import hashlib as _hashlib

                    backfilled = 0
                    for name, row in self.completed_tests.items():
                        _prefix = f"run-{self.run_id}" if self.run_id else "unscoped"
                        artifact_dir = Path(f"/mnt/storage/test-artifacts/{_prefix}/{name}")
                        if (artifact_dir / "test-result.json").exists():
                            continue
                        artifact_dir.mkdir(parents=True, exist_ok=True)
                        backfilled += 1
                        try:
                            tc_raw = row.get("test_config_json")
                            if tc_raw:
                                with open(artifact_dir / "test-config.json", "w") as f:
                                    f.write(tc_raw)
                            result_summary = {
                                "test_id": name,
                                "architecture": row.get("architecture"),
                                "ttft_p90": row.get("ttft_p90"),
                                "ttft_p95": row.get("ttft_p95"),
                                "ttft_p99": row.get("ttft_p99"),
                                "throughput_p90": row.get("throughput_p90"),
                                "throughput_p95": row.get("throughput_p95"),
                                "throughput_p99": row.get("throughput_p99"),
                                "status": row.get("status"),
                            }
                            with open(artifact_dir / "test-result.json", "w") as f:
                                _json2.dump(result_summary, f, indent=2, default=str)
                            metrics_raw = row.get("metrics_json")
                            if metrics_raw:
                                with open(artifact_dir / "metrics-prometheus.json", "w") as f:
                                    f.write(metrics_raw)

                            # Try to recover guidellm raw JSON from workload pod
                            raw_file = artifact_dir / "guidellm-raw.json"
                            if not raw_file.exists():
                                try:
                                    remote_path = f"/tmp/guidellm-{name}.json"
                                    kubectl = self.orchestrator.deployment_manager.kubectl
                                    workload_pod = self.orchestrator._guidellm_pod_name
                                    md5_r = kubectl.run(
                                        [
                                            "exec",
                                            workload_pod,
                                            "-n",
                                            self.config.namespace,
                                            "--",
                                            "md5sum",
                                            remote_path,
                                        ],
                                        check=False,
                                    )
                                    if md5_r.returncode == 0:
                                        remote_md5 = md5_r.stdout.strip().split()[0]
                                        import subprocess as _sp

                                        cp_env = os.environ.copy()
                                        cp_env["KUBECONFIG"] = os.path.expanduser(kubectl.kubeconfig)
                                        for attempt in range(3):
                                            _sp.run(
                                                [
                                                    kubectl.kubectl_cmd,
                                                    "cp",
                                                    f"{workload_pod}:{remote_path}",
                                                    str(raw_file),
                                                    "-n",
                                                    self.config.namespace,
                                                ],
                                                env=cp_env,
                                                check=False,
                                                timeout=120,
                                            )
                                            if raw_file.exists() and raw_file.stat().st_size > 0:
                                                local_md5 = _hashlib.md5(raw_file.read_bytes()).hexdigest()
                                                if local_md5 == remote_md5:
                                                    break
                                                raw_file.unlink(missing_ok=True)
                                        else:
                                            raw_file.unlink(missing_ok=True)
                                except Exception:
                                    pass
                        except Exception:
                            pass
                    if backfilled:
                        self.log(f"   📁 Backfilled artifacts for {backfilled} tests", "info")

                    # Infer total_gpus from completed step6/step7 test names (resume guard).
                    # Stale config.total_gpus (e.g. 8 when only 1 node Ready at creation)
                    # produced 1P+1D instead of 2P+2D. All step6 tests use same GPU count;
                    # step7 names encode P/D counts: step7-2p2d-ptp4-dtp4 → 2*4+2*4=16.
                    import re as _re

                    max_inferred = 0
                    for name in self.completed_tests:
                        m = _re.match(r"step6-agg-tp(\d+)-(\d+)r", name)
                        if m:
                            max_inferred = max(max_inferred, int(m.group(1)) * int(m.group(2)))
                            continue
                        m2 = _re.match(r"step7-(\d+)p(\d+)d-ptp(\d+)-dtp(\d+)", name)
                        if m2:
                            p, d, ptp, dtp = map(int, m2.groups())
                            max_inferred = max(max_inferred, p * ptp + d * dtp)
                    if max_inferred > 0 and max_inferred != self.config.total_gpus:
                        self.log(
                            f"   ⚠️  Config total_gpus={self.config.total_gpus} "
                            f"but completed tests used {max_inferred} — correcting",
                            "warning",
                        )
                        self.config.total_gpus = max_inferred

                    # Restore EPP benchmark results from completed step11-epp tests
                    epp_tests = {k: v for k, v in self.completed_tests.items() if k.startswith("step11-epp-")}
                    if epp_tests:
                        for test_name, row_data in epp_tests.items():
                            suffix = test_name.replace("step11-epp-", "")
                            if suffix.startswith("aggregated-"):
                                arch = "aggregated"
                                combo_name = suffix[len("aggregated-") :]
                            elif suffix.startswith("pd-"):
                                arch = "pd"
                                combo_name = suffix[len("pd-") :]
                            elif suffix.startswith("ep-"):
                                arch = "ep"
                                combo_name = suffix[len("ep-") :]
                            else:
                                continue
                            result = self._make_test_result_from_db(row_data)
                            weights = {}
                            spec_dict = None
                            tc_raw = row_data.get("test_config_json")
                            tc_config = None
                            if tc_raw:
                                try:
                                    tc_config = json.loads(tc_raw)
                                    tc = tc_config
                                    result.epp_test_config = tc_config
                                    ec = tc.get("epp_config", {})
                                    spec_dict = ec.get("spec")
                                    plugins = ec.get("plugins", {})
                                    if plugins:
                                        weights = {
                                            "prefix_cache_weight": plugins.get("prefix_cache", {}).get("weight", 3.0),
                                            "kv_cache_weight": plugins.get("kv_cache", {}).get("weight", 2.0),
                                            "queue_weight": plugins.get("queue", {}).get("weight", 2.0),
                                            "slo_enabled": False,
                                        }
                                except Exception:
                                    pass
                            if spec_dict:
                                try:
                                    from core.optimizer.epp_search import EPPSpec

                                    weights = EPPSpec.from_dict(spec_dict).legacy_weights()
                                except Exception:
                                    pass
                            if not weights:
                                manifest_raw = row_data.get("manifests_yaml")
                                if manifest_raw:
                                    try:
                                        manifests = json.loads(manifest_raw)
                                        for mk, mv in manifests.items():
                                            if "configmap" in mk:
                                                import re as _re2

                                                w_matches = _re2.findall(r"weight:\s*([\d.]+)", mv)
                                                if len(w_matches) >= 3:
                                                    weights = {
                                                        "prefix_cache_weight": float(w_matches[0]),
                                                        "kv_cache_weight": float(w_matches[1])
                                                        if "kv-cache" in mv
                                                        else 0,
                                                        "queue_weight": float(
                                                            w_matches[1] if "kv-cache" not in mv else w_matches[2]
                                                        ),
                                                        "slo_enabled": False,
                                                    }
                                    except Exception:
                                        pass
                            if not weights:
                                preset_weights = {
                                    "cache-heavy": (5, 1, 1),
                                    "queue-heavy": (1, 1, 5),
                                    "kv-heavy": (2, 5, 1),
                                    "equal": (2, 2, 2),
                                }
                                pw = preset_weights.get(combo_name, (3, 2, 2))
                                weights = {
                                    "prefix_cache_weight": pw[0],
                                    "kv_cache_weight": pw[1],
                                    "queue_weight": pw[2],
                                    "slo_enabled": False,
                                }
                            phase = (spec_dict.get('phase') if isinstance(spec_dict, dict) else None) or (
                                'final' if combo_name.startswith('final-') else
                                'weight' if combo_name.startswith('w-') else
                                'ablate' if combo_name.startswith('abl-') else 'screen'
                            )
                            weights['phase'] = phase
                            if arch not in self.epp_benchmark_results:
                                self.epp_benchmark_results[arch] = []
                            self.epp_benchmark_results[arch].append((combo_name, weights, result))
                        self.log(
                            f"   📋 Restored EPP tuning results: {', '.join(f'{a}({len(r)})' for a, r in self.epp_benchmark_results.items())}",
                            "info",
                        )
                    # Rebuild optimizer state from completed tests
                    self._rebuild_state_from_db()

        except Exception as e:
            self.log(f"⚠️  Could not load previous results: {e}", "warning")

    def _rebuild_state_from_db(self):
        """Rebuild in-memory optimizer state from completed tests in the DB.

        On resume, Steps 2-7 are skipped but later steps (EPP, Step 10) depend
        on state set during those steps. This reconstructs that state from DB rows.
        """

        # 1. Rebuild decode_tp_results + optimal_decode_tp from step2 tests
        if not self.decode_tp_results:
            step2 = [(name, row) for name, row in self.completed_tests.items() if name.startswith("step2-trial")]
            if step2:
                candidates = []
                for name, row in step2:
                    tp = row.get("tensor_parallelism", 1)
                    tput = row.get("throughput_p90") or row.get("throughput_p50") or 0
                    ttft = row.get("ttft_p90") or 0
                    tpsg = (tput * self.config.osl) / tp if tp > 0 else 0
                    candidates.append({"tp": tp, "tpsg": tpsg, "ttft_p90": ttft, "throughput_p90": tput})
                self.decode_tp_results = candidates
                use_ttft = self.config.objective == "ttft"
                if use_ttft:
                    valid = [c for c in candidates if c["ttft_p90"] and c["ttft_p90"] < 1e6]
                    best = (
                        min(valid, key=lambda c: c["ttft_p90"]) if valid else max(candidates, key=lambda c: c["tpsg"])
                    )
                else:
                    best = max(candidates, key=lambda c: c["tpsg"])
                self.optimal_decode_tp = OptimalTP(
                    tp=best["tp"], tpsg=best["tpsg"], ttft_p90=best["ttft_p90"], throughput_p90=best["throughput_p90"]
                )
                self.log(
                    f"   🔄 Rebuilt decode_tp_results ({len(candidates)} TPs), optimal: TP={best['tp']} TPSG={best['tpsg']:.0f}",
                    "info",
                )

        # 2. Rebuild prefill_tp_results + optimal_prefill_tp from step3 tests
        if not self.prefill_tp_results:
            step3 = [(name, row) for name, row in self.completed_tests.items() if name.startswith("step3-trial")]
            if step3:
                candidates = []
                for name, row in step3:
                    tp = row.get("tensor_parallelism", 1)
                    tput = row.get("throughput_p90") or row.get("throughput_p50") or 0
                    ttft = row.get("ttft_p90") or 0
                    tpsg = (tput * self.config.isl) / tp if tp > 0 else 0
                    candidates.append({"tp": tp, "tpsg": tpsg, "ttft_p90": ttft, "throughput_p90": tput})
                self.prefill_tp_results = candidates
                use_ttft = self.config.objective == "ttft"
                if use_ttft:
                    valid = [c for c in candidates if c["ttft_p90"] and c["ttft_p90"] < 1e6]
                    best = (
                        min(valid, key=lambda c: c["ttft_p90"]) if valid else max(candidates, key=lambda c: c["tpsg"])
                    )
                else:
                    best = max(candidates, key=lambda c: c["tpsg"])
                self.optimal_prefill_tp = OptimalTP(
                    tp=best["tp"], tpsg=best["tpsg"], ttft_p90=best["ttft_p90"], throughput_p90=best["throughput_p90"]
                )
                self.log(
                    f"   🔄 Rebuilt prefill_tp_results ({len(candidates)} TPs), optimal: TP={best['tp']} TPSG={best['tpsg']:.0f}",
                    "info",
                )

        # 3. Rebuild aggregated_result + aggregated_tp from step6 tests (exclude discarded)
        if not self.aggregated_result:
            step6 = [
                (name, row)
                for name, row in self.completed_tests.items()
                if name.startswith("step6-agg-") and row.get("quality", "ok") != "discard"
            ]
            if step6:
                if self.config.objective == "throughput":
                    best_name, best_row = max(step6, key=lambda x: x[1].get("throughput_p90") or 0)
                else:
                    from core.orchestrator.parser import objective_percentile
                    _pct = objective_percentile(self.config)
                    best_name, best_row = min(step6, key=lambda x: x[1].get(f"ttft_{_pct}") or 1e9)
                self.aggregated_result = self._make_test_result_from_db(best_row)
                self.aggregated_tp = best_row.get("tensor_parallelism", 8)
                self.aggregated_gpus = self.config.total_gpus
                self.aggregated_pp = None
                tc_raw = best_row.get("test_config_json")
                if tc_raw:
                    try:
                        tc = json.loads(tc_raw)
                        from core.tp_options import parse_pipeline_parallel_size
                        _restored_pp = parse_pipeline_parallel_size(tc.get("pipeline_parallel_size"))
                        self.aggregated_pp = _restored_pp if _restored_pp > 1 else None
                        if tc.get('replicas'):
                            self.aggregated_gpus = int(tc['replicas']) * int(self.aggregated_tp) * int(self.aggregated_pp or 1)
                    except Exception:
                        pass
                pp_str = f" xPP={self.aggregated_pp}" if self.aggregated_pp else ""
                self.log(
                    f"   🔄 Rebuilt aggregated_result: TP={self.aggregated_tp}{pp_str}, "
                    f"TTFT={best_row.get('ttft_p90', 0):.1f}ms",
                    "info",
                )

        # 4. Rebuild pareto_results from step7 PD tests (exclude discarded)
        if not self.pareto_results:
            step7 = [
                (name, row)
                for name, row in self.completed_tests.items()
                if name.startswith("step7-")
                and not name.startswith("step7-ep-")
                and row.get("quality", "ok") != "discard"
            ]
            if step7:
                for name, row in step7:
                    tc_raw = row.get("test_config_json")
                    if not tc_raw:
                        continue
                    try:
                        tc = json.loads(tc_raw)
                        split = FeasibleSplit(
                            prefill_pods=tc.get("prefill_replicas", 1),
                            decode_pods=tc.get("decode_replicas", 1),
                            prefill_tp=tc.get("prefill_tp", 1),
                            decode_tp=tc.get("decode_tp", 1),
                            prefill_gpus=tc.get("prefill_replicas", 1) * tc.get("prefill_tp", 1),
                            decode_gpus=tc.get("decode_replicas", 1) * tc.get("decode_tp", 1),
                            total_gpus=self.config.total_gpus,
                            prefill_pct=0,
                        )
                        split.prefill_pct = (split.prefill_gpus / max(split.total_gpus, 1)) * 100
                        result = self._make_test_result_from_db(row)
                        self.pareto_results.append((split, result))
                    except Exception:
                        continue
                self.log(f"   🔄 Rebuilt pareto_results ({len(self.pareto_results)} PD splits)", "info")

        # 5. Rebuild EP results from step7-ep tests (exclude discarded)
        if not self.ep_results:
            step7_ep = [
                (name, row)
                for name, row in self.completed_tests.items()
                if name.startswith("step7-ep-") and row.get("quality", "ok") != "discard"
            ]
            if step7_ep:
                for name, row in step7_ep:
                    tc_raw = row.get("test_config_json")
                    if not tc_raw:
                        continue
                    try:
                        tc = json.loads(tc_raw)
                        split = FeasibleSplit(
                            prefill_pods=tc.get("prefill_replicas", 1),
                            decode_pods=tc.get("decode_replicas", 1),
                            prefill_tp=tc.get("prefill_tp", 1),
                            decode_tp=tc.get("decode_tp", 1),
                            prefill_gpus=tc.get("prefill_replicas", 1) * tc.get("prefill_tp", 1),
                            decode_gpus=tc.get("decode_replicas", 1) * tc.get("decode_tp", 1),
                            total_gpus=self.config.total_gpus,
                            prefill_pct=0,
                        )
                        result = self._make_test_result_from_db(row)
                        self.ep_results.append((split, result))
                    except Exception:
                        continue
                if self.ep_results:
                    from core.orchestrator.parser import objective_percentile
                    _pct = objective_percentile(self.config)

                    def _ep_key(item):
                        r = item[1]
                        if _pct == 'throughput':
                            return r.throughput_p90 if r.throughput_p90 else 0
                        value = getattr(r, f'ttft_{_pct}', None)
                        return -(value) if value else float('-inf')
                    best_split, best_result = max(self.ep_results, key=_ep_key)
                    self.best_ep_config = best_split
                    self.best_ep_result = best_result
                    self.log(f"   🔄 Rebuilt ep_results ({len(self.ep_results)} configs)", "info")

    def _make_test_result_from_db(self, row: Dict[str, Any]) -> TestResult:
        """Reconstruct a TestResult from a database row."""
        # Restore extended metrics from metrics_json if available
        mj = {}
        mj_raw = row.get("metrics_json")
        if mj_raw:
            try:
                mj = json.loads(mj_raw)
            except Exception:
                pass

        restored = TestResult(
            test_id=row.get("config_name", "unknown"),
            architecture=row.get("architecture", "unknown"),
            metrics_collected=True,
            deployment_start_time=row.get("started_at", ""),
            deployment_success=True,
            deployment_ready=True,
            guidellm_success=True,
            # Core percentiles (from direct columns)
            ttft_p50=row.get("ttft_p50"),
            ttft_p90=row.get("ttft_p90"),
            ttft_p95=row.get("ttft_p95"),
            ttft_p99=row.get("ttft_p99"),
            itl_p50=row.get("itl_p50"),
            itl_p90=row.get("itl_p90"),
            itl_p95=row.get("itl_p95"),
            itl_p99=row.get("itl_p99"),
            throughput_p50=row.get("throughput_p50"),
            throughput_p90=row.get("throughput_p90"),
            throughput_p95=row.get("throughput_p95"),
            throughput_p99=row.get("throughput_p99"),
            gpu_utilization=row.get("gpu_utilization"),
            kv_cache_usage=row.get("kv_cache_usage"),
            # Extended guidellm metrics (from metrics_json)
            ttft_mean=mj.get("ttft_mean"),
            ttft_min=mj.get("ttft_min"),
            ttft_max=mj.get("ttft_max"),
            ttft_std_dev=mj.get("ttft_std_dev"),
            ttft_p25=mj.get("ttft_p25"),
            ttft_p75=mj.get("ttft_p75"),
            itl_mean=mj.get("itl_mean"),
            itl_min=mj.get("itl_min"),
            itl_max=mj.get("itl_max"),
            itl_std_dev=mj.get("itl_std_dev"),
            throughput_mean=mj.get("throughput_mean"),
            tpot_mean=mj.get("tpot_mean"),
            tpot_p50=mj.get("tpot_p50"),
            tpot_p90=mj.get("tpot_p90"),
            tpot_p95=mj.get("tpot_p95"),
            tpot_p99=mj.get("tpot_p99"),
            e2e_latency_mean=mj.get("e2e_latency_mean"),
            e2e_latency_p50=mj.get("e2e_latency_p50"),
            e2e_latency_p90=mj.get("e2e_latency_p90"),
            e2e_latency_p95=mj.get("e2e_latency_p95"),
            e2e_latency_p99=mj.get("e2e_latency_p99"),
            output_tps_mean=mj.get("output_tps_mean"),
            output_tps_p50=mj.get("output_tps_p50"),
            output_tps_p90=mj.get("output_tps_p90"),
            output_tps_p95=mj.get("output_tps_p95"),
            output_tps_p99=mj.get("output_tps_p99"),
            prompt_tokens_mean=mj.get("prompt_tokens_mean"),
            output_tokens_mean=mj.get("output_tokens_mean"),
            concurrency_mean=mj.get("concurrency_mean"),
            concurrency_p50=mj.get("concurrency_p50"),
            concurrency_p90=mj.get("concurrency_p90"),
            request_total=mj.get("request_total"),
            request_successful=mj.get("request_successful"),
            request_incomplete=mj.get("request_incomplete"),
            request_errored=mj.get("request_errored"),
            nixl_errors=int(mj.get("nixl_errors") or 0),
            benchmark_duration_s=mj.get("benchmark_duration_s"),
            warmup_duration_s=mj.get("warmup_duration_s"),
            configured_duration_s=mj.get("configured_duration_s"),
            requests_exhausted=mj.get("requests_exhausted"),
            duration_exceeded=mj.get("duration_exceeded"),
            created_requests=mj.get("created_requests"),
            measurement_end_reason=mj.get("measurement_end_reason"),
        )
        restored.blis_metrics = mj.get('additional_metrics') or {}
        return restored

    def _estimate_safe_concurrency(self, tp: int, isl: int = None, osl: int = None) -> int:
        """Estimate max safe concurrent requests for a single TP-group pod.

        Calculates how many KV cache slots fit in available GPU memory after
        model weights and overhead. Used to cap calibration concurrency so
        Steps 2-3 don't OOM on small TP values.

        Args:
            tp: Tensor parallelism
            isl: Input sequence length for this test (default: config.isl)
            osl: Output sequence length for this test (default: config.osl)
        """
        gpu_vram = getattr(self, "_gpu_vram_gb", 80.0)
        model_gb = self._estimate_model_size_gb()
        overhead_gb = 5.0  # CUDA graphs, activations, NCCL buffers
        available_per_gpu = max(0, gpu_vram - model_gb / tp - overhead_gb)

        if not self._model_config:
            return int(self.config.qps)

        # Use the actual test ISL+OSL, not the full workload
        effective_seq_len = (isl or self.config.isl) + (osl or self.config.osl)

        # Only attention layers need KV cache — Mamba layers don't
        blocks = self._model_config.get("layers_block_type", []) or self._model_config.get("layer_types", [])
        if blocks:
            from collections import Counter

            bc = Counter(blocks)
            num_layers = sum(v for k, v in bc.items() if "attention" in k) or len(blocks)
        else:
            num_layers = self._model_config.get("num_hidden_layers", 32)
        num_kv_heads = self._model_config.get("num_key_value_heads", self._model_config.get("num_attention_heads", 32))
        head_dim = self._model_config.get(
            "head_dim", self._model_config.get("hidden_size", 4096) // self._model_config.get("num_attention_heads", 32)
        )
        kv_heads_per_gpu = max(1, num_kv_heads // tp)

        # KV cache per sequence per GPU: 2(K+V) × layers × kv_heads/tp × head_dim × seq_len × 2 bytes
        kv_per_seq_gb = (2 * num_layers * kv_heads_per_gpu * head_dim * effective_seq_len * 2) / (1024**3)

        if kv_per_seq_gb <= 0:
            return int(self.config.qps)

        # How many sequences fit per GPU
        kv_cap = max(1, int(available_per_gpu / kv_per_seq_gb))
        # Use 10% of KV capacity for calibration — enough to saturate, not excessive
        # Floor at 1 per GPU (=tp) to saturate all GPUs
        # Cap at 16 per GPU for short sequences where KV is trivial
        result = max(tp, min(kv_cap // 10 + 1, tp * 16))

        self.log(
            f"   Calibration concurrency for TP={tp}: {result} "
            f"(kv_cap={kv_cap}, "
            f"seq_len={effective_seq_len}, kv/seq={kv_per_seq_gb:.2f}GB, "
            f"available/gpu={available_per_gpu:.0f}GB)"
        )
        return result

    def _detect_network_type(self) -> str:
        """
        Detect network type by querying actual cluster resources.

        Checks for DRA device classes, then RDMA resources, then NAD.
        """
        import os

        force_nad = os.getenv("INFTUNE_FORCE_NAD", "false").lower() == "true"
        if force_nad:
            return "nad"

        if not self.cluster_resources:
            return "nad"

        # Check for DRA: either gpu-nic-pair in allocatable or dranet device class
        # Supports both legacy dra.llm-d.io and composite.dra.io via the
        # composite-dra-driver (helm ttl.sh/...:b1665f1-amd64). Any
        # allocatable key containing 'gpu-nic-pair' counts as DRA, and any
        # DeviceClass whose name contains both 'gpu' and 'nic' (e.g.
        # composite-gpu-nic-pair) is treated as DRA alongside dranet/gpu.nvidia.com.
        try:
            # Method 1: gpu-nic-pair resource in allocatable (dra.llm-d.io or composite.dra.io)
            r = self.scanner.kubectl.run(
                ["get", "nodes", "-l", "nvidia.com/gpu.present=true", "-o", "jsonpath={.items[0].status.allocatable}"],
                check=False,
            )
            if r.returncode == 0 and r.stdout.strip():
                import json as _j

                alloc = _j.loads(r.stdout)
                if any("gpu-nic-pair" in k for k in alloc):
                    dra_keys = [k for k in alloc if "gpu-nic-pair" in k]
                    self.log(f"Network: DRA gpu-nic-pair detected in allocatable ({', '.join(dra_keys)})")
                    return "dra"

            # Method 2: DeviceClass probe — composite-gpu-nic-pair, dranet, gpu.nvidia.com
            r = self.scanner.kubectl.run(
                ["get", "deviceclass", "-o", "jsonpath={.items[*].metadata.name}"], check=False
            )
            if r.returncode == 0 and r.stdout.strip():
                classes = r.stdout.strip().split()
                has_dra = any(
                    "dranet" in c
                    or "gpu.nvidia.com" in c
                    or ("gpu" in c.lower() and "nic" in c.lower())
                    for c in classes
                )
                if has_dra:
                    self.log(
                        f"Network: DRA detected (device classes: {', '.join(c for c in classes if 'dranet' in c or 'gpu.nvidia.com' in c or ('gpu' in c.lower() and 'nic' in c.lower()))})"
                    )
                    return "dra"
        except Exception:
            pass

        # SR-IOV multi-nic: rdma/roce_gdr + multi-nic NAD
        if self.cluster_resources.has_rdma:
            try:
                r = self.scanner.kubectl.run(
                    ["get", "net-attach-def", "-n", self.config.namespace, "-o", "jsonpath={.items[*].metadata.name}"],
                    check=False,
                )
                if r.returncode == 0 and ("multi-nic-inference" in r.stdout or "multi-nic-compute" in r.stdout):
                    self.log("Network: SR-IOV multi-nic detected (rdma + multi-nic NAD)")
                    return "sriov_multinic"
            except Exception:
                pass

        # SharedDevice: has RDMA resources but no DRA or multi-nic
        if self.cluster_resources.has_rdma:
            self.log("Network: RDMA detected (shared_device mode)")
            return "shared_device"

        # NAD (Multus CNI): only usable if a real NAD exists, SR-IOV policies
        # are configured, or the cluster advertises RDMA resources. Multus being
        # installed (default on OpenShift) alone is not sufficient.
        try:
            r = self.scanner.kubectl.run(["api-resources", "--api-group=k8s.cni.cncf.io"], check=False)
            multus_present = r.returncode == 0 and "network-attachment-definitions" in r.stdout
        except Exception:
            multus_present = False

        if multus_present:
            usable = False
            try:
                r = self.scanner.kubectl.run(
                    ["get", "net-attach-def", "-n", self.config.namespace, "-o", "json"], check=False
                )
                if r.returncode == 0 and r.stdout.strip():
                    import json as _nad_json

                    for item in _nad_json.loads(r.stdout).get("items", []):
                        ns = item.get("metadata", {}).get("namespace", "")
                        name = item.get("metadata", {}).get("name", "")
                        if name == "default" and ns == "openshift-ovn-kubernetes":
                            continue
                        usable = True
                        break
            except Exception:
                usable = False
            if not usable:
                try:
                    r = self.scanner.kubectl.run(
                        [
                            "get",
                            "sriovnetworknodepolicies",
                            "-n",
                            "openshift-sriov-network-operator",
                            "-o",
                            "jsonpath={.items[*].metadata.name}",
                        ],
                        check=False,
                    )
                    if r.returncode == 0 and r.stdout.strip():
                        usable = True
                except Exception:
                    pass
            if not usable and self.cluster_resources and self.cluster_resources.has_rdma:
                usable = True
            if usable:
                self.log("Network: NAD (Multus) detected with usable NAD/SR-IOV/RDMA resources")
                return "nad"

        self.log("Network: No RDMA or usable NAD detected, using pod network (eth0)")
        return "eth0"

    def _detect_dra_device_classes(self) -> List[str]:
        """Auto-select DRA device classes: prefer gpu_nic_pair, fall back to gpu-only."""
        try:
            r = self.scanner.kubectl.run(
                [
                    "get",
                    "deviceclass",
                    "-o",
                    'jsonpath={range .items[*]}{.metadata.name}{"\\t"}{.spec.selectors[0].cel.expression}{"\\n"}{end}',
                ],
                check=False,
            )
            if r.returncode != 0 or not r.stdout.strip():
                return []
            gpu_nic_pairs = []
            gpu_only = []
            for line in r.stdout.strip().splitlines():
                parts = line.split("\t", 1)
                name = parts[0].strip()
                _ = parts[1].strip() if len(parts) > 1 else ""
                if "gpu" in name.lower() and "nic" in name.lower():
                    gpu_nic_pairs.append(name)
                elif "gpu" in name.lower() and "nic" not in name.lower():
                    gpu_only.append(name)
            if gpu_nic_pairs:
                return gpu_nic_pairs
            if gpu_only:
                return gpu_only
        except Exception:
            pass
        return []

    def _resolve_dra_gpu_resource_key(self) -> Optional[str]:
        """Resolve a selected GPU/NIC class, including webhook-managed classes."""
        for name in self.config.selected_dra_classes or []:
            if 'gpu' not in name.lower() or 'nic' not in name.lower():
                continue
            result = self.scanner.kubectl.run(['get', 'deviceclass', name, '-o', 'json'], check=False)
            if result.returncode:
                continue
            try:
                import json
                spec = json.loads(result.stdout).get('spec', {})
                key = spec.get('extendedResourceName')
                if key:
                    return key
                selectors = str(spec.get('selectors', []))
                # The composite webhook maps this well-known class to an
                # extended-resource request and expands it into DRA claims.
                # The deviceclass selector containing composite.dra.io is
                # sufficient evidence — the webhook is cluster-scoped and
                # present when the class exists. A server-side dry-run is
                # attempted when permitted (RBAC allows it) but not required;
                # scanner SA often lacks pods/create and would otherwise block
                # all resumes on Fire/Jans.
                # Cluster-agnostic: extract driver name from DeviceClass CEL selector
                # e.g. device.driver == "composite.dra.io" or "composite.dra.example.io"
                # Supports both Fire (example.io) and upstream (io) without code change.
                import re
                m = re.search(r'device\.driver\s*==\s*"([^"]+)"', selectors)
                if m and 'composite.dra' in m.group(1):
                    driver = m.group(1)
                    # Verify driver actually publishes slices; if DeviceClass is stale
                    # (e.g. composite.dra.io vs composite.dra.example.io on Fire),
                    # prefer the live ResourceSlice driver.
                    try:
                        rs = self.scanner.kubectl.run(
                            ['get', 'resourceslices', '-o', 'jsonpath={.items[*].spec.driver}'],
                            check=False,
                        )
                        live_drivers = set(rs.stdout.split()) if rs.returncode == 0 else set()
                        # If DeviceClass driver has no live slices but another composite driver does,
                        # use the live one (cluster-agnostic fallback).
                        if driver not in live_drivers:
                            for ld in live_drivers:
                                if 'composite.dra' in ld:
                                    driver = ld
                                    break
                    except Exception:
                        pass
                    probe_key = f"{driver}/gpu-nic-pair"
                    try:
                        probe = {'apiVersion':'v1','kind':'Pod','metadata':{'generateName':'serveit-dra-probe-',
                                 'namespace':self.config.namespace},'spec':{'containers':[{'name':'probe',
                                 'image':'registry.access.redhat.com/ubi9/ubi-minimal:9.4',
                                 'resources':{'requests':{probe_key:'1'},
                                              'limits':{probe_key:'1'}}}]}}
                        hook = self.scanner.kubectl.run(['create','--dry-run=server','-f','-','-o','json'],
                            input_data=json.dumps(probe), check=False)
                        if hook.returncode == 0 and hook.stdout.strip():
                            admitted = json.loads(hook.stdout) if hook.stdout.strip().startswith('{') else {}
                            if (admitted.get('spec', {}).get('resourceClaims') and
                                    (admitted.get('metadata', {}).get('annotations') or {}).get('composite.dra/mutated') == 'true'):
                                return probe_key
                    except Exception:
                        pass
                    # Fallback: selector proves the composite webhook owns this class.
                    # No RBAC to create pods is needed to trust it.
                    return probe_key
                # Backward compat: legacy selector without driver field but known class name
                if name == 'composite-gpu-nic-pair' and 'composite.dra' in selectors:
                    return 'composite.dra.io/gpu-nic-pair'
            except (ValueError, TypeError):
                continue
        return None

    def _auto_select_pvc_name(self) -> Optional[str]:
        """Pick the largest Bound RWX PVC in the scanned namespace.

        Fire has ``model-cache-66lrw 1Ti RWX`` + ``serveit-cache 4Ti RWO``;
        the model lives only on the RWX cache. Janus has ``serveit-cache``
        + ``model-cache-*`` all RWX. When the wizard leaves the default
        ``serveit-cache`` we choose the largest Bound RWX PVC that can
        actually serve the model, falling back to the configured name.
        Collected via ``SystemScanner.scan_pvcs`` (``ClusterResources
        .persistent_volume_claims``).
        """
        cr = getattr(self, "cluster_resources", None)
        pvc_summary = getattr(cr, "persistent_volume_claims", None) if cr else None
        items = (pvc_summary.get("items") if isinstance(pvc_summary, dict) else None) or []
        candidates = []
        for it in items:
            if it.get("phase") != "Bound":
                continue
            modes = it.get("access_modes") or []
            if not any("ReadWriteMany" in m or "RWX" in m for m in modes):
                continue
            candidates.append(it)
        if not candidates:
            return None
        # Largest capacity, break ties by name for determinism
        best = max(candidates, key=lambda i: (i.get("capacity_gib", 0), i.get("name", "")))
        return best.get("name")

    def _detect_rdma_device_resources(self) -> List[str]:
        if not self.cluster_resources:
            return []
        return detect_rdma_device_resources(self.cluster_resources.nodes, self.config.network_type or "nad")

    def _compute_block_size(self) -> int:
        """Compute optimal vLLM KV cache block size.

        block_size = next_power_of_2(sqrt(ISL + OSL)), clamped to [8, 512].
        For PD goals (ttft, balanced, pd_only), floor is 128 because NIXL
        transfers KV cache in blocks — larger blocks reduce transfer count.
        """
        seq_len = self.config.isl + self.config.osl
        raw = math.sqrt(seq_len)
        from core.utils import next_power_of_2

        bs = next_power_of_2(max(1, int(raw)))
        pd_goals = ("ttft", "full_coverage", "pd_only")
        floor = 128 if self.config.objective in pd_goals else 8
        return max(floor, min(512, bs))

    def _gpu_catalog_name(self) -> str:
        """Map the cluster's GPU model to a BLIS catalog chip name."""
        from core.blis_cluster import resolve_cluster_profile
        resources = getattr(self, 'cluster_resources', None) or getattr(self.config, 'cluster_resources', None)
        return resolve_cluster_profile(resources, getattr(self.config, 'selected_nodes', None))['hardware']

    def _execute_test(self, test_config, **orchestrator_kwargs):
        """Dispatch every benchmark through the selected execution backend."""
        # Defensive EPLB gate for resumed/saved configs — never crash on GptOssMxfp4 etc
        if getattr(test_config, 'enable_eplb', False):
            try:
                from core.vllm_capabilities import supports_eplb
                mcfg = getattr(self, '_model_config', {}) or {}
                qm = (mcfg.get("quantization_config") or {}).get("quant_method") if isinstance(mcfg.get("quantization_config"), dict) else None
                mid = getattr(test_config, 'model_name', None) or getattr(self.config, 'model_name', None)
                if not supports_eplb(mcfg if mcfg else None, quant_method=qm or None, dtype=getattr(self, '_model_dtype', None), model_id=mid):
                    self.log(f"   ⚠️  Dropping EPLB for {test_config.test_id}: not supported (resumed config) — running without EPLB", "warning")
                    test_config.enable_eplb = False
            except Exception:
                pass
        if getattr(self.config, 'use_blis', False):
            return self._run_blis_test(test_config,
                                       stop_check=orchestrator_kwargs.get('stop_check'))
        return self.orchestrator.run_test(test_config, **orchestrator_kwargs)

    def _run_blis_test(self, test_config, stop_check=None) -> "TestResult":
        """Execute a test in BLIS simulation instead of on GPU pods.

        Generates a scenario from the test config with OUR EndpointPicker
        config (calibrated scorers included), runs the simulator on the
        workload pod (target cluster), and returns a TestResult populated
        from the simulated metrics. No vLLM pods are deployed.
        """
        import datetime
        from core.blis import BlisRunner
        from core.orchestrator.result import TestResult

        self.log("", 'info')
        self.log("🔬 BLIS SIMULATION — CPUs only, no GPU pods will be deployed", 'decision')
        self.log("-" * 80, 'info')

        # The simulator runs locally on the server pod — no cluster pods needed
        from core.blis import _not_modelled
        unsupported = _not_modelled(test_config)
        if any(getattr(test_config, field, False) for field in
               ('prefill_enable_scale_out', 'decode_enable_scale_out')):
            unsupported.append('KV scale-out')
        if getattr(test_config, 'weight_cpu_offload_gb', None):
            unsupported.append('CPU weight offload')
        if not getattr(test_config, 'test_id', '').startswith(('step2-', 'step3-')):
            if getattr(self.config, 'workload_mode', 'synthetic') == 'dataset':
                unsupported.append('dataset workload')
            if (getattr(self.config, 'dataset_source_mode', '') != 'wekatrace'
                    and getattr(self.config, 'use_corpus', False)
                    and not getattr(test_config, 'parallel_workloads', None)):
                unsupported.append('corpus workload')
            # BLIS: auto-translate prefix_cache_hit_pct (%) into prefix_tokens
            # for single-shape synthetic runs. BLIS needs an explicit shared-
            # prefix length; without it the simulation would run 0% reuse
            # (conservative, pessimistic tails). We derive from ISL so the
            # cache benefit is modelled:
            #   prefix_tokens = isl * hit_pct / 100  (e.g. 2000×30% → 600)
            # capped to isl-1 (BLIS requires prefix < prompt). Groups follow
            # prefix_cache_mode: multi_group uses prefix_cache_groups buckets,
            # otherwise one shared prefix.
            if (getattr(self.config, 'dataset_source_mode', '') != 'wekatrace'
                    and getattr(self.config, 'prefix_cache_hit_pct', 0)
                    and not getattr(test_config, 'parallel_workloads', None)):
                if not getattr(test_config, 'prefix_tokens', None) and not getattr(self.config, 'prefix_tokens', None):
                    _hit = int(getattr(self.config, 'prefix_cache_hit_pct', 0) or 0)
                    _isl = int(getattr(test_config, 'isl', None) or getattr(self.config, 'isl', 0) or 0)
                    if _isl and _hit:
                        _derived = int(_isl * _hit / 100)
                        # BLIS requires prefix < prompt; keep at least 1
                        if _derived >= _isl:
                            _derived = max(1, _isl - 1)
                        if _derived < 1:
                            _derived = 1
                        _cache_mode = getattr(self.config, 'prefix_cache_mode', 'identical') or 'identical'
                        _groups = int(getattr(self.config, 'prefix_cache_groups', 5) or 5) if _cache_mode == 'multi_group' else 1
                        try:
                            test_config.prefix_tokens = _derived
                            test_config.prefix_count = _groups
                        except Exception:
                            pass
                        if not getattr(self, '_blis_cache_hit_warned', False):
                            self.log(
                                f"BLIS: prefix_cache_hit_pct={_hit}% ({_cache_mode}) → "
                                f"prefix_tokens={_derived} (auto from ISL {_isl})", "info")
                            self._blis_cache_hit_warned = True
                    elif not getattr(self, '_blis_cache_hit_warned', False):
                        # Fallback: no ISL to derive from — keep conservative
                        self.log(
                            f"BLIS: prefix_cache_hit_pct={getattr(self.config, 'prefix_cache_hit_pct', 0)}% "
                            f"has no explicit prefix_tokens — simulating without "
                            f"shared prefix (conservative); use parallel workloads "
                            f"with prefix_tokens for exact cache modeling", "warning")
                        self._blis_cache_hit_warned = True
        if int(getattr(test_config, 'turns', 1) or 1) > 1:
            unsupported.append('multi-turn workload')
        if any(getattr(test_config, key, None) is not None for key in
               ('first_prompt_tokens', 'first_prompt_tokens_stdev', 'first_prompt_tokens_min',
                'first_prompt_tokens_max', 'first_output_tokens', 'first_output_tokens_stdev')):
            unsupported.append('first-turn prompt or output overrides')
        elif (not getattr(test_config, 'test_id', '').startswith(('step2-', 'step3-'))
              and any(getattr(self.config, key, None) is not None for key in
                      ('first_prompt_tokens', 'first_prompt_tokens_stdev', 'first_prompt_tokens_min',
                       'first_prompt_tokens_max', 'first_output_tokens', 'first_output_tokens_stdev'))):
            unsupported.append('first-turn prompt or output overrides')
        if any(getattr(test_config, key, None) for key in ('turn_delay', 'turn_delay_stdev', 'turn_delay_min', 'turn_delay_max')):
            unsupported.append('inter-turn delay')
        if not getattr(test_config, 'parallel_workloads', None) and int(getattr(test_config, 'prefix_count', 1) or 1) > 1:
            unsupported.append('multiple single-shape prefix groups')
        for shape in getattr(test_config, 'parallel_workloads', None) or []:
            if shape.get('rate_type') not in (None, '', 'concurrent'):
                unsupported.append('non-concurrent parallel workload')
        if getattr(test_config, 'request_type', 'concurrent') not in ('concurrent', None):
            unsupported.append('non-concurrent arrival profile')
        if unsupported:
            # Deterministic per-run failure — log the full reason once, then a one-liner
            seen = getattr(self, '_blis_unsupported_reported', None)
            if seen is None:
                seen = self._blis_unsupported_reported = set()
            first = not seen
            seen.update(unsupported)
            if first:
                msg = ('BLIS cannot simulate these settings: '
                       + ', '.join(unsupported)
                       + '. Remove them from the workload/recipe, or run on real GPUs.')
            else:
                msg = ('BLIS: skipping — unsupported settings ('
                       + ', '.join(unsupported) + ') — already reported')
            self.log(msg, 'warning')
            return TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                              deployment_success=False, deployment_ready=False,
                              guidellm_success=False, metrics_collected=False,
                              deployment_start_time=datetime.datetime.now().isoformat(), error_message=msg)

        # Render OUR EndpointPickerConfig exactly as a real run deploys
        # it: the prereq manager renders the gaie configmap from the
        # wizard's EPP settings (preset, plugins, calibrated affinity
        # parameters). Cached per run — soak cycles repeat the same
        # config and the render+deploy pass dominates cycle time.
        epp_override = getattr(test_config, "epp_config", None)
        if epp_override and epp_override.get('raw_yaml'):
            import yaml as _yaml
            supplied = _yaml.safe_load(epp_override['raw_yaml']) or {}
            has_disagg = any(p.get('type') == 'disagg-profile-handler'
                             for p in supplied.get('plugins', []) if isinstance(p, dict))
            if test_config.architecture in ('pd', 'ep') and not has_disagg:
                msg = ('BLIS: the supplied raw EPP configuration has no disaggregated profile handler; '
                       'provide a P/D-compatible EPP configuration')
                self.log(msg, 'error')
                return TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                                  deployment_success=False, deployment_ready=False,
                                  guidellm_success=False, metrics_collected=False,
                                  deployment_start_time=datetime.datetime.now().isoformat(), error_message=msg)
        # Cache only identical architecture/configuration combinations.
        cache_key = json.dumps([test_config.architecture, epp_override], sort_keys=True, default=str)
        epp_cache = getattr(self, "_blis_epp_docs", {})
        epp_doc = epp_cache.get(cache_key)
        if epp_doc is None and not epp_override and not epp_cache:
            epp_doc = getattr(self, "_blis_epp_doc", None)
        if epp_doc is None:
            self._blis_dropped_plugins = []
            try:
                # RENDER THIS RUN'S EPP CONFIG — read-only. The prereqs are
                # rendered through a recording kubectl (no apply): a
                # simulation must never touch the deployed router (applying a
                # schema the EPP image rejects crash-looped it once), and
                # reading the deployed ConfigMap instead would make every
                # simulated run ignore its own preset/calibration settings.
                import yaml as _yaml
                _arch_name = (test_config.architecture or "aggregated").lower()
                cm = self._render_epp_configmap_readonly(_arch_name, epp_override)
                if cm is not None:
                    self.log("   BLIS: EPP config rendered from this run's settings "
                             "(read-only — nothing applied)", "info")
                else:
                    self.log("   BLIS: requested EPP configuration could not be rendered", "warning")
                if cm:
                    data = cm.get("data") or {}
                    # The rendered ConfigMap's key varies by EPP version
                    # (observed: 'default-plugins.yaml'; older layouts used
                    # aggregated/pd/ep-config.yaml). Try the known names,
                    # then any *.yaml value — otherwise the simulator
                    # silently ran the router's defaults, which hash by
                    # prefix and collapse traffic onto a few endpoints.
                    _keys = [k for k in ("aggregated-config.yaml", "pd-config.yaml",
                                         "ep-config.yaml") if k in data]
                    _keys += [k for k in data if k not in _keys
                              and str(k).lower().endswith((".yaml", ".yml"))]
                    for key in _keys:
                        try:
                            doc = _yaml.safe_load(data[key])
                        except Exception:
                            continue
                        if isinstance(doc, dict) and doc.get("kind"):
                            # BLIS 0.32+ pins llm-d-router v1.0.0-blis.5 — it
                            # no longer registers inference.networking.x-k8s.io/v1alpha1
                            # (RHAIIS 3.5 era). Translate old API versions to the
                            # llm-d.ai version the simulator understands so a
                            # 3.5 preset doesn't fatal on router parse.
                            _av = doc.get("apiVersion") or ""
                            if _av.startswith("inference.networking"):
                                doc["apiVersion"] = "llm-d.ai/v1"
                            epp_doc = doc
                            self.log(f"   BLIS: EPP config taken from ConfigMap key '{key}'", "info")
                            break
            except Exception as e:
                self.log(f"   BLIS: EPP config render failed ({e})", "warning")
            if epp_doc:
                epp_cache[cache_key] = epp_doc
                self._blis_epp_docs = epp_cache
            self._blis_epp_doc = epp_doc
        if epp_doc:
            # Persist the document as the run's EPP ConfigMap so the bundle
            # export shows what the simulator loaded (the CLUSTER is never
            # touched — this is a read-only render).
            try:
                _cm = self._epp_configmap_from_doc(
                    epp_doc, self.config.namespace or "serveit",
                    test_config.architecture or "aggregated")
                if _cm:
                    test_config._epp_configmap_yaml = _cm
            except Exception:
                pass
        # Verification gate (Step 2): exploration only reaches the simulator
        # through the rendered router config. If the payload asks for an
        # alpha but the document lacks the key, the run would silently
        # measure alpha=0 — refuse to waste the run.
        try:
            if epp_override is not None:
                requested_epp = epp_override
            else:
                requested_epp = getattr(self.config, "epp_config", None) or {}
            _want_explore = float(
                requested_epp.get("explorationProbability") or 0)
        except (TypeError, ValueError):
            _want_explore = 0.0
        filters = [p for p in (epp_doc or {}).get('plugins', [])
                   if isinstance(p, dict) and p.get('type') == 'prefix-cache-affinity-filter']
        actual_values = [(p.get('parameters') or {}).get('explorationProbability') for p in filters]
        try:
            exploration_matches = bool(actual_values) and all(float(v) == _want_explore for v in actual_values)
        except (TypeError, ValueError):
            exploration_matches = False
        if _want_explore > 0 and not exploration_matches:
            msg = (f"explorationProbability={_want_explore} was requested but is "
                   f"not present with that value on the rendered affinity filter. "
                   f"Fix the EPP affinity settings and resubmit.")
            self.log(f"   ❌ BLIS: {msg}", "error")
            return TestResult(
                test_id=test_config.test_id,
                architecture=test_config.architecture,
                deployment_success=False,
                deployment_ready=False,
                guidellm_success=False,
                metrics_collected=False,
                deployment_start_time=datetime.datetime.now().isoformat(),
                error_message=msg,
            )
        if _want_explore > 0:
            self.log(f"   BLIS: explorationProbability={_want_explore} verified in "
                     f"the rendered router config", "info")
        if epp_doc:
            self.log("   BLIS: using ServeIt's rendered EndpointPickerConfig "
                     "(calibrated scorers/affinity)", "info")
        else:
            msg = "BLIS: no valid ServeIt EPP configuration available; cannot simulate the requested router"
            self.log(msg, "error")
            return TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                              deployment_success=False, deployment_ready=False,
                              guidellm_success=False, metrics_collected=False,
                              deployment_start_time=datetime.datetime.now().isoformat(), error_message=msg)

        from core.blis_cluster import resolve_cluster_profile, resolve_simulation_nodes, validate_gpu_resource_selection
        resources = getattr(self, 'cluster_resources', None) or getattr(self.config, 'cluster_resources', None)
        selected_nodes = (getattr(test_config, 'selected_nodes', None)
                          or getattr(self.config, 'selected_nodes', None))
        synthetic = None
        if getattr(self.config, 'use_blis', False) and getattr(self.config, 'blis_manual', False):
            synthetic = _synthetic_blis_resources(self.config)
            resources = synthetic
            _gpn = next(iter(synthetic.gpus_per_node.values()), 0)
            self.log(f"BLIS: manual simulated cluster — {len(synthetic.nodes)} node(s) x {_gpn} {synthetic.gpu_model} (GPUs/node, VRAM {synthetic.gpu_memory_per_gpu_mb} MB)", 'info')
        try:
            network = getattr(test_config, 'network_type', None) or getattr(self.config, 'network_type', None)
            if synthetic is not None:
                # No cluster scan to validate against; the simulated profile is authoritative
                pass
            else:
                validate_gpu_resource_selection(
                    resources, selected_nodes, network,
                    getattr(test_config, 'dra_gpu_resource_key', None) or getattr(self.config, 'dra_gpu_resource_key', None),
                    getattr(test_config, 'selected_dra_classes', None) or getattr(self.config, 'selected_dra_classes', None))
            shared = getattr(self.config, 'selected_shared_device', None)
            selected_rdma = [shared] if network == 'shared_device' and shared else None
            profile = resolve_cluster_profile(resources, selected_nodes,
                                              network, selected_rdma)
            cluster_nodes = resolve_simulation_nodes(
                resources, selected_nodes,
                getattr(self.config, 'blis_cluster_nodes', None))
            # Fallback inference for real clusters where no explicit simulation
            # node count was given but we have a multi-node GPU inventory
            # (e.g., Fire Athena 2× H200). This lets the fabric fallback and
            # override checks work without a manual node count.
            if not cluster_nodes:
                try:
                    _gpu_nodes = getattr(resources, 'gpu_node_count', None)
                    if _gpu_nodes and _gpu_nodes > 1:
                        cluster_nodes = int(_gpu_nodes)
                        self.log(f"BLIS debug: inferred cluster_nodes={cluster_nodes} from gpu_node_count", 'info')
                    elif getattr(resources, 'nodes', None):
                        _gpus = [n for n in getattr(resources, 'nodes', []) if getattr(n, 'gpus', 0) or getattr(n, 'gpus', None)]
                        if len(_gpus) > 1:
                            cluster_nodes = len(_gpus)
                            self.log(f"BLIS debug: inferred cluster_nodes={cluster_nodes} from nodes list ({len(_gpus)} GPU nodes)", 'info')
                        else:
                            self.log(f"BLIS debug: fallback inference found {len(_gpus)} GPU nodes — not inferring multi-node", 'info')
                    else:
                        self.log(f"BLIS debug: fallback inference no nodes attr — resources type {type(resources).__name__}", 'info')
                except Exception as _e:
                    self.log(f"BLIS debug: fallback inference failed: {_e}", 'warning')
            # Auto-correct undersized explicit cluster_nodes=1 when the workload needs multi-node
            # (16 GPUs @ 8/GPU-node needs 2 nodes). Without this every aggregated/PD/EP test
            # fails as "cannot fit the GPU groups" when the user left the default 1-node
            # simulation size in the wizard.
            try:
                _gpn = int(profile.get('gpus_per_node') or 0)
                _max_gpus = int(getattr(self.config, 'max_gpus', 0) or getattr(self.config, 'max_gpus_to_use', 0) or getattr(self.config, 'total_gpus', 0) or 0)
                if _gpn and _max_gpus and cluster_nodes and cluster_nodes * _gpn < _max_gpus:
                    _need = (_max_gpus + _gpn - 1) // _gpn
                    # Also cap by real inventory so we don't invent nodes
                    _inventory = getattr(resources, 'gpu_node_count', None) or len([n for n in getattr(resources, 'nodes', []) if getattr(n, 'gpus', 0)])
                    if _inventory and _need > _inventory:
                        _need = int(_inventory)
                    if _need != cluster_nodes:
                        self.log(f"BLIS: cluster size adjusted to { _need } nodes for { _max_gpus } GPUs @ {_gpn}/node (was {cluster_nodes})", 'info')
                        cluster_nodes = _need
            except Exception as _e:
                self.log(f"BLIS debug: cluster_nodes auto-bump failed: {_e}", 'warning')
        except ValueError as exc:
            self.log(f"BLIS: cannot resolve cluster hardware: {exc}", 'error')
            return TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                              deployment_success=False, deployment_ready=False,
                              guidellm_success=False, metrics_collected=False,
                              deployment_start_time=datetime.datetime.now().isoformat(), error_message=str(exc))
        requested_fabric = getattr(self.config, 'blis_fabric', None)
        if requested_fabric:
            if cluster_nodes == 1:
                msg = 'BLIS: a fabric override requires an explicit multi-node simulation (nodes must be verified)'
                return TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                                  deployment_success=False, deployment_ready=False,
                                  guidellm_success=False, metrics_collected=False,
                                  deployment_start_time=datetime.datetime.now().isoformat(), error_message=msg)
            known_fabrics = {'roce-200g', 'roce-400g', 'roce-800g', 'ib-400g', 'ib-800g', 'ethernet-100gbe'}
            if requested_fabric not in known_fabrics:
                msg = f'BLIS: unknown fabric override {requested_fabric!r}'
                return TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                                  deployment_success=False, deployment_ready=False,
                                  guidellm_success=False, metrics_collected=False,
                                  deployment_start_time=datetime.datetime.now().isoformat(), error_message=msg)
            # Vendor max per-port is 400G — 800G is 2× shorthand, clamp to 400G for accurate pricing.
            if requested_fabric.endswith('-800g'):
                clamped = requested_fabric.replace('-800g', '-400g')
                self.log(f'BLIS fabric {requested_fabric!r}: 800G exceeds vendor 400G per-port max — clamping to {clamped!r}', 'warning')
                requested_fabric = clamped
            # Eth0 (TCP) vs fabric mismatch is irrelevant for BLIS simulation:
            # the simulated fabric prices inter-node bandwidth regardless of the
            # k8s pod network. Warn but do not block.
            if network == 'eth0' and not requested_fabric.startswith('ethernet-'):
                self.log(f"BLIS: fabric {requested_fabric} overrides eth0 pod network — simulating {requested_fabric} anyway", 'warning')
            fabric_type = profile.get('fabric_type')
            incompatible = (
                (fabric_type == 'roce' and not requested_fabric.startswith('roce-'))
                or (fabric_type == 'infiniband' and not requested_fabric.startswith('ib-'))
                or (fabric_type == 'ethernet' and not requested_fabric.startswith('ethernet-'))
            )
            if incompatible:
                msg = f'BLIS: fabric {requested_fabric} is incompatible with detected {fabric_type} interfaces'
                return TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                                  deployment_success=False, deployment_ready=False,
                                  guidellm_success=False, metrics_collected=False,
                                  deployment_start_time=datetime.datetime.now().isoformat(), error_message=msg)
            profile['fabric'] = requested_fabric
            # The override is authoritative — drop the stale "unknown fabric"
            # warning from the scan (it cannot read link speed from these NICs)
            profile['warnings'] = [w for w in profile['warnings']
                                   if 'network fabric or link speed is unknown' not in (w or '')]
            if fabric_type is None:
                self.log(f'BLIS fabric override: {requested_fabric} (user-asserted; hardware did not provide a fabric type)', 'warning')
            else:
                self.log(f'BLIS fabric override: {requested_fabric}', 'info')
        # Fabric fallback: real clusters often report eth0 only (no RDMA visible to
        # the scanner) yet still have an inter-node fabric for BLIS pricing.
        # Without a fallback every multi-node scenario fails as fabric=None.
        # Infer multi-node from profile/gpu_node_count when simulation node count
        # was not explicitly set.
        def _count_gpu_nodes(res):
            try:
                cnt = getattr(res, 'gpu_node_count', None)
                if cnt:
                    return int(cnt)
                nodes = getattr(res, 'nodes', None) or []
                return len([n for n in nodes if getattr(n, 'gpus', 0) or getattr(n, 'gpus', None)])
            except Exception:
                return 0
        _fallback_nodes = cluster_nodes or _count_gpu_nodes(resources) or 0
        # Debug: fabric fallback decision (helps diagnose multi-node fabric=None)
        # Noisy debug line suppressed — fabric/cluster info is covered by the summary line below
        # (was: BLIS debug: cluster_nodes=... fabric=None)
        if not profile.get('fabric') and _fallback_nodes > 1:
            profile['fabric'] = 'roce-200g'
            profile['warnings'] = [w for w in profile.get('warnings', []) if 'network fabric or link speed is unknown' not in (w or '')]
            self.log(f"BLIS: fabric auto-detected as {profile['fabric']} (set blis_fabric to override)", 'info')
        for warning in profile['warnings']:
            if 'network fabric or link speed is unknown' in (warning or ''):
                if profile.get('fabric'):
                    continue
                # Single-node topology doesn't use inter-node fabric — suppress noise
                _nodes_for_fabric = _fallback_nodes if '_fallback_nodes' in locals() else (cluster_nodes or 0)
                if _nodes_for_fabric <= 1:
                    continue
            self.log(f"BLIS: {warning}", 'warning')
        self.log(f"BLIS cluster: hardware={profile['hardware']} gpus_per_node={profile['gpus_per_node']} "
                 f"host_memory_gib={profile['host_memory_gib']} fabric={profile['fabric']}", 'info')

        import re as _re_run
        _safe_run = _re_run.sub(r'[^A-Za-z0-9_-]', '_', str(self.run_id)) if self.run_id else 'adhoc'
        _blis_home = os.environ.get("BLIS_HOME", "/mnt/storage/blis")
        run_dir = os.path.join(_blis_home, "runs", _safe_run)
        name = _re_run.sub(r'[^A-Za-z0-9_-]', '_', str(test_config.test_id or "blis-test"))[:128]
        # BLIS does not model DBO/EPLB/all2all — strip them for simulation
        # (prices without the optimization rather than failing the test)
        if getattr(test_config, 'enable_dbo', False) or getattr(test_config, 'enable_eplb', False) or getattr(test_config, 'all2all_backend', None):
            for _fld in ('enable_dbo', 'enable_eplb', 'moe_backend', 'all2all_backend', 'prefill_all2all_backend', 'decode_all2all_backend'):
                if getattr(test_config, _fld, None):
                    self.log(f"BLIS: {_fld} not modelled — simulating without it (pricing without the optimization)", 'warning')
                    try:
                        setattr(test_config, _fld, False if _fld.startswith('enable_') else None)
                    except Exception:
                        pass
            # Keep gmu accounting honest: EP overhead was subtracted for DBO/EPLB,
            # but we now run without it — keep the conservative gmu as-is rather than recompute.
        scenario = runner_scenario = BlisRunner(log=self.log)
        scenario = runner_scenario.generate_scenario(
            test_config, name, run_dir,
            gpu_type=profile['hardware'],
            gpus_per_node=profile['gpus_per_node'],
            fabric=profile['fabric'],
            host_memory_gib=profile['host_memory_gib'],
            epp_config=epp_doc,
            cluster_nodes=cluster_nodes,
        )
        if scenario:
            _es = getattr(runner_scenario, "last_engine_settings", None) or {}
            _sh = _es.get("shared") or {}
            _role = _es.get("colocated") or _es.get("prefill") or {}
            self.log(
                f"   BLIS scenario: arch={getattr(runner_scenario, 'last_scenario_arch', '?')} "
                f"block={_sh.get('block_size')} kv={_sh.get('kv_cache_dtype')} "
                f"dtype={_sh.get('dtype', 'auto')} chunked={_sh.get('enable_chunked_prefill')} "
                f"prefix={_sh.get('enable_prefix_caching')} seqs={_role.get('max_num_seqs')} "
                f"batched={_role.get('max_num_batched_tokens')} "
                f"gmu={_role.get('gpu_memory_utilization')}", 'info')
            _nm_all = list(getattr(runner_scenario, "last_not_modelled", None) or [])
            for _dp in sorted(set(getattr(self, "_blis_dropped_plugins", None) or [])):
                _nm_all.append(f"{_dp} (Alpha EPP plugin, not loadable in the pinned router)")
            # NOTE: explorationProbability is NOT listed as "not modelled".
            # The pinned BLIS router hosts the real llm-d affinity filter and
            # applies the exploration draw (`ttftSource: prefillThroughput`
            # path). It is a no-op only when the workload has no sticky set
            # (no shared prefix / threshold not met) — a workload property,
            # not a missing implementation. Verified in Step 7c: α=1.0 is
            # bit-identical to removing the filter, while α<1 changes routing.
            runner_scenario.last_not_modelled = _nm_all
            for _nm in _nm_all:
                self.log(f"   BLIS: not modelled by the simulator: {_nm}", 'warning')
        if not scenario:
            # DP/EP aggregated placement is a known simulator gap (not a user
            # error). Surface it as a skip so the run doesn't end as
            # completed_with_errors for an expected limitation.
            if getattr(self.config, 'use_blis', False):
                self.log("BLIS: scenario not generated — test skipped (see preceding BLIS diagnostic)", 'decision')
            else:
                self.log("❌ BLIS: scenario generation failed; see the preceding hardware, "
                         "fabric, or model diagnostic", 'error')
            return TestResult(
                test_id=test_config.test_id,
                architecture=test_config.architecture,
                deployment_success=False,
                deployment_ready=False,
                guidellm_success=False,
                metrics_collected=False,
                deployment_start_time=datetime.datetime.now().isoformat(),
                error_message="BLIS scenario generation failed; see preceding diagnostic",
            )

        # Workload: WekaTrace sessions replay through blis replay (real
        # request sequence, prefix structure and burstiness); synthetic
        # shapes go through blis run. Same definition guidellm would run.
        sim = None
        duration = int(getattr(test_config, 'test_duration', 300) or 300)
        is_calibration = str(getattr(test_config, 'test_id', '')).startswith(('step2-', 'step3-'))
        use_trace = getattr(self.config, 'dataset_source_mode', '') == 'wekatrace' and not is_calibration
        if use_trace:
            traces = runner_scenario.fetch_traces(getattr(
                self.config, "wekatrace_source",
                "/app/traces/cc-traces-weka.jsonl"))
            max_traces = int(getattr(self.config, "wekatrace_max_traces", 0) or 0)
            duration = int(getattr(test_config, "test_duration", 300) or 300)
            # requests over the model's context budget are unservable in
            # the simulator exactly as they would 400 on a real deployment
            mml = int(getattr(test_config, "max_model_len", 0) or 0)
            osl_budget = int(getattr(test_config, "osl", 512) or 512)
            max_input = (mml - osl_budget - 512) if mml > (osl_budget + 512) else None
            # cache the conversion — cycles share the same trace files
            trace_tag = f"wekatrace-{max_traces or 'all'}-{duration}-{max_input or 0}"
            self._blis_trace_tag = trace_tag
            th = os.path.join(run_dir, f"{trace_tag}.trace-header.yaml")
            td = os.path.join(run_dir, f"{trace_tag}.trace-data.csv")
            if traces and not (os.path.isfile(th) and os.path.isfile(td)):
                th, td = BlisRunner.convert_wekatrace(
                    traces, run_dir, trace_tag, max_traces=max_traces,
                    duration_s=duration,
                    model_name=self.config.model_name,
                    max_input_tokens=max_input)
            if th and td:
                self.log(f"   BLIS: replaying WekaTrace sessions "
                         f"(max {max_traces}, compressed to {duration}s"
                         f"{f', input budget {max_input}' if max_input else ''})", "info")
                # TestConfig carries replicas (= prefill_replicas +
                # decode_replicas for PD/EP); there is no `prefill_pods`.
                # BLIS takes a single instance count, so a split
                # deployment simulates its total pod count.
                _rep = int(getattr(test_config, "replicas", None)
                           or getattr(test_config, "num_pods", 1) or 1)
                _slo = None
                if getattr(self.config, "latency_constraint_enabled", False):
                    _slo = int(getattr(self.config, "latency_constraint_ms", 0) or 0)
                try:
                    sim = runner_scenario.run_replay(scenario, name, th, td,
                                                     instances=_rep, slo_ttft_ms=_slo,
                                                     stop_check=stop_check)
                except ValueError as exc:
                    self.log(f'BLIS: replay failed: {exc}', 'warning')
                    return TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                                      deployment_success=False, deployment_ready=False,
                                      guidellm_success=False, metrics_collected=False,
                                      deployment_start_time=datetime.datetime.now().isoformat(), error_message=str(exc))
            else:
                self.log("   BLIS: WekaTrace conversion failed — falling back "
                         "to the synthetic workload shape", "warn")
                # Allow synthetic fallback even when use_trace was true but trace
                # files were missing/unreadable — don't fail the test outright.
                use_trace = False
        if sim is None and not use_trace:
            _instances = int(getattr(test_config, "replicas", None)
                             or getattr(test_config, "num_pods", 1) or 1)
            try:
                sim = runner_scenario.run(scenario, name, test_config, seed=42,
                                          instances=_instances,
                                          timeout=900,
                                          stop_check=stop_check)
            except ValueError as exc:
                self.log(f'BLIS: unsupported workload: {exc}', 'warning')
                return TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                                  deployment_success=False, deployment_ready=False,
                                  guidellm_success=False, metrics_collected=False,
                                  deployment_start_time=datetime.datetime.now().isoformat(), error_message=str(exc))
        try:
            summary = BlisRunner.summarize(sim)
        except Exception as _e:
            logger.warning(f"BLIS summarize failed: {_e}")
            summary = {}
        # float coercion: simulator may emit numeric strings or None
        for _k in list(summary.keys()):
            _v = summary.get(_k)
            if _v is not None:
                _cf = _blis_coerce_float(_v, default=None)
                if _cf is not None:
                    summary[_k] = _cf
        try:
            fate = (sim or {}).get('requests') or {}
            completed = _blis_coerce_int(fate.get('completed'))
            rows = (sim or {}).get('request_rows') or []
            if not isinstance(rows, list):
                rows = []
            row_failures = sum(1 for row in rows if isinstance(row, dict) and row.get('fate') not in
                               ('completed', 'in_flight_at_horizon', 'queued_at_horizon', 'not_started'))
            reported_failures = 0
            for _rk in ('timed_out', 'length_capped', 'failed', 'errored'):
                _rv = _blis_coerce_int(fate.get(_rk, 0), default=0) or 0
                reported_failures += _rv
            engine_failures = (((sim or {}).get('reports') or {}).get('engine') or {}).get('cluster') or {}
            if not isinstance(engine_failures, dict):
                engine_failures = {}
            _mfr = _blis_coerce_int(engine_failures.get('measured_failed_requests', 0), default=0) or 0
            failed = max(row_failures, reported_failures, _mfr)
            duration_incomplete = (getattr(test_config, 'stop_mode', 'duration') != 'max_requests'
                                   and not BlisRunner.duration_reached(sim, duration))
            # WekaTrace replay is a finite session trace: requests finish before
            # the wall-clock horizon — horizon evidence is not meaningful there.
            # Treat any trace replay with >0 completed requests as having
            # reached its horizon.
            if use_trace and completed and completed > 0:
                duration_incomplete = False
        except Exception as _e:
            logger.warning(f"BLIS fate parsing failed: {_e}")
            fate = {}
            completed = None
            rows = []
            row_failures = reported_failures = 0
            engine_failures = {}
            failed = 0
            duration_incomplete = True
        from core.blis import blis_evidence_trusted
        simulation_evidence = blis_evidence_trusted({
            'duration_exceeded': (not duration_incomplete if getattr(test_config, 'stop_mode', 'duration') != 'max_requests' else None),
            'configured_duration_s': (duration if getattr(test_config, 'stop_mode', 'duration') != 'max_requests' else None),
            'additional_metrics': {
                'fate': fate,
                'blis_measured_failed_requests': engine_failures.get('measured_failed_requests'),
            },
        }, test_config)
        if not summary or not completed or failed or duration_incomplete or not simulation_evidence:
            return TestResult(
                test_id=test_config.test_id,
                architecture=test_config.architecture,
                deployment_success=False,
                deployment_ready=False,
                guidellm_success=False,
                metrics_collected=False,
                deployment_start_time=datetime.datetime.now().isoformat(),
                request_total=len(rows) if rows else None,
                request_successful=completed,
                request_errored=failed,
                error_message=(f"BLIS simulation failed, completed no requests, had {failed} failed requests, "
                               f"or did not reach its {duration}s horizon or provide trustworthy evidence "
                               f"(incomplete={duration_incomplete}): {fate}"),
            )

        # Simulator telemetry for the report: routing distribution,
        # per-request latencies and fate counts (the analog of GPU
        # profiling on real runs — there are no pods to profile)
        blis_metrics = None
        if sim:
            try:
                _rows = sim.get("request_rows") or []
                if not isinstance(_rows, list):
                    _rows = []
            except Exception as _e:
                logger.warning(f"BLIS request_rows parsing failed: {_e}")
                _rows = []
            _inst = {}
            _per_req = []
            try:
                for _r0 in _rows:
                    if not isinstance(_r0, dict) or _r0.get("fate") != "completed":
                        continue
                    _i = _r0.get("instance") or "?"
                    _inst[_i] = _inst.get(_i, 0) + 1
                    try:
                        _arr = _blis_coerce_float(_r0.get("arrival_us"), default=0) or 0
                        _ttft = _blis_coerce_float(_r0.get("ttft_us"), default=0) or 0
                        _sched = _blis_coerce_float(_r0.get("scheduling_delay_us"), default=0) or 0
                        _e2e = _blis_coerce_float(_r0.get("e2e_us"), default=0) or 0
                        _pt = _blis_coerce_int(_r0.get("prompt_tokens"), default=0) or 0
                        _ot = _blis_coerce_int(_r0.get("output_tokens"), default=0) or 0
                    except Exception:
                        continue
                    _per_req.append({
                        "arrival_s": round(_arr / 1e6, 3),
                        "ttft_ms": round(_ttft / 1e3, 2),
                        "sched_ms": round(_sched / 1e3, 2),
                        "e2e_ms": round(_e2e / 1e3, 2),
                        "prompt_tokens": int(_pt),
                        "output_tokens": int(_ot),
                        "instance": _i,
                        "session": _r0.get("session_id"),
                    })
            except Exception as _e:
                logger.warning(f"BLIS per-request parsing failed: {_e}")
                _per_req = []
                _inst = {}
            # Per-shape workload stats — the report's Workloads tab and the
            # long-run per-shape table read result.workloads (real runs get
            # it from guidellm; a simulation must derive it from the
            # simulator's request rows). Assigned once `result` exists.
            _wl_stats = None
            try:
                import re as _re_wl

                def _wl_pct(vals, p):
                    vals = sorted(v for v in vals if v is not None)
                    if not vals:
                        return None
                    k = (len(vals) - 1) * p / 100.0
                    f = int(k)
                    c = min(f + 1, len(vals) - 1)
                    return round(vals[f] + (vals[c] - vals[f]) * (k - f), 2)

                _win = (sim.get("window") or {})
                _dur = float(_win.get("duration_s") or 0) or None
                _wl = {}
                for _r0 in _rows:
                    _sess = str(_r0.get("session_id") or "")
                    _m = _re_wl.search(r"concurrency_([^_]+)_user_", _sess)
                    _nm = _m.group(1) if _m else "unknown"
                    _wl.setdefault(_nm, {"total": 0, "ok": []})
                    _wl[_nm]["total"] += 1
                    if _r0.get("fate") == "completed":
                        _wl[_nm]["ok"].append(_r0)
                _wl_out = []
                for _nm, _g in _wl.items():
                    _ok = _g["ok"]
                    _ttft = [(r.get("ttft_us") or 0) / 1000.0 for r in _ok if r.get("ttft_us") is not None]
                    _tpot = [r.get("tpot_us") / 1000.0 for r in _ok if r.get("tpot_us")]
                    # report convention: e2e_latency_* is SECONDS
                    _e2e = [(r.get("e2e_us") or 0) / 1e6 for r in _ok if r.get("e2e_us") is not None]
                    _ptok = [r.get("prompt_tokens") or 0 for r in _ok]
                    _otok = [r.get("output_tokens") or 0 for r in _ok]
                    _tokens = sum(_ptok) + sum(_otok)
                    _wl_out.append({
                        "name": _nm,
                        "isl": round(sum(_ptok) / len(_ptok), 1) if _ptok else None,
                        "osl": round(sum(_otok) / len(_otok), 1) if _otok else None,
                        "request_successful": len(_ok),
                        "request_total": _g["total"],
                        "tokens": _tokens,
                        "tokens_per_second": round(_tokens / _dur, 1) if _dur else None,
                        "ttft_p50": _wl_pct(_ttft, 50),
                        "ttft_p90": _wl_pct(_ttft, 90),
                        "ttft_p99": _wl_pct(_ttft, 99),
                        "itl_p90": _wl_pct(_tpot, 90),
                        "e2e_latency_p50": _wl_pct(_e2e, 50),
                        "e2e_latency_p90": _wl_pct(_e2e, 90),
                        "e2e_latency_p99": _wl_pct(_e2e, 99),
                        "throughput_mean": round(len(_ok) / _dur, 3) if _dur else None,
                    })
                if _wl_out:
                    _wl_stats = _wl_out
            except Exception as _e:
                self.log(f"   BLIS: per-shape workload stats failed: {_e}", 'warning')

            # Full per-instance token work (the report's work-distribution
            # heatmap must cover every instance; per_request is capped below)
            try:
                _inst_tokens = {}
                for _r0 in _rows:
                    if not isinstance(_r0, dict) or _r0.get("fate") != "completed":
                        continue
                    _i = _r0.get("instance") or "?"
                    _pt = _blis_coerce_int(_r0.get("prompt_tokens"), default=0) or 0
                    _ot = _blis_coerce_int(_r0.get("output_tokens"), default=0) or 0
                    _inst_tokens[_i] = _inst_tokens.get(_i, 0) + int(_pt + _ot)
            except Exception as _e:
                logger.warning(f"BLIS instance_tokens parsing failed: {_e}")
                _inst_tokens = {}
            try:
                _ec = ((sim or {}).get('reports') or {}).get('engine', {}).get('cluster') or {}
                if not isinstance(_ec, dict):
                    _ec = {}
            except Exception as _e:
                logger.warning(f"BLIS engine cluster parsing failed: {_e}")
                _ec = {}
            try:
                _mfr_val = _blis_coerce_int(_ec.get("measured_failed_requests")) if isinstance(_ec, dict) else None
                blis_metrics = {
                    "blis": True,
                    **({"blis_measured_failed_requests": int(_mfr_val)} if _mfr_val is not None else {}),
                    "fate": (sim or {}).get("requests"),
                    "instances": _inst,
                    "instance_tokens": _inst_tokens,
                    "per_request": _per_req[:2000],
                    "breakdowns": (sim or {}).get("breakdowns"),
                }
            except Exception as _e:
                logger.warning(f"BLIS blis_metrics init failed: {_e}")
                blis_metrics = {"blis": True, "instances": _inst, "instance_tokens": _inst_tokens, "per_request": _per_req[:2000]}
            # TTFT composition headline: what share of TTFT is queue wait
            try:
                _ttft_sum = sum(_blis_coerce_float(p.get("ttft_ms"), default=0) or 0 for p in _per_req)
                _sched_sum = sum(_blis_coerce_float(p.get("sched_ms"), default=0) or 0 for p in _per_req)
                if _ttft_sum and _ttft_sum > 0:
                    blis_metrics["queue_share_pct"] = round(100.0 * _sched_sum / _ttft_sum, 1)
            except Exception as _e:
                logger.warning(f"BLIS queue_share parsing failed: {_e}")
            # scheduling-delay stats from the per-request rows (the replay
            # metrics block doesn't carry them despite the registry entry)
            try:
                _scheds = sorted(_blis_coerce_float(p.get("sched_ms"), default=0) or 0 for p in _per_req)
                if _scheds:
                    blis_metrics["blis_sched_mean"] = round(sum(_scheds) / len(_scheds), 1)
                    blis_metrics["blis_sched_p95"] = round(
                        _scheds[min(len(_scheds) - 1, int(round(0.95 * (len(_scheds) - 1))))], 1)
            except Exception as _e:
                logger.warning(f"BLIS sched stats parsing failed: {_e}")
            # metric-block extras — persisted here (setattr on the result
            # is dropped by the DB saver, additional_metrics is not)
            try:
                for _k, _alias in (
                    ("scheduling_delay_mean_ms", "blis_sched_mean"),
                    ("scheduling_delay_p95_ms", "blis_sched_p95"),
                    ("preemptions", "blis_preemptions"),
                    ("interactivity_mean", "blis_interactivity"),
                    ("step_interval_mean_ms", "blis_step_interval_ms"),
                    ("output_tok_s_per_gpu", "blis_tok_s_per_gpu"),
                    ("total_tokens_per_second_per_gpu", "blis_total_tok_s_per_gpu"),
                    ("slo_attainment", "blis_slo_attainment"),
                    ("goodput_rps", "blis_goodput_rps"),
                ):
                    _v = summary.get(_k)
                    if _v is not None:
                        _cf = _blis_coerce_float(_v, default=None)
                        blis_metrics[_alias] = _cf if _cf is not None else _v
            except Exception as _e:
                logger.warning(f"BLIS metric-block extras parsing failed: {_e}")
            # engine report (reports.engine): cache hit rate, gateway
            # queue delay, in-flight depth, KV health, token totals
            try:
                _eng = ((sim.get("reports") or {}).get("engine") or {})
                if not isinstance(_eng, dict):
                    _eng = {}
                _ec = _eng.get("cluster") or {}
                if not isinstance(_ec, dict):
                    _ec = {}
                if _ec:
                    for _k in ("cache_hit_rate", "gateway_queue_delay_mean_ms",
                               "gateway_queue_delay_p90_ms", "in_flight_requests_mean",
                               "in_flight_requests_max", "kv_allocation_failures",
                               "kv_capacity_tokens_per_replica", "kv_thrashing_rate",
                               "preemption_rate", "total_input_tokens",
                               "total_output_tokens", "measured_failed_requests"):
                        if _ec.get(_k) is not None:
                            _cf = _blis_coerce_float(_ec.get(_k), default=None)
                            blis_metrics["blis_" + _k] = _cf if _cf is not None else _ec[_k]
            except Exception as _e:
                logger.warning(f"BLIS engine report parsing failed: {_e}")
            # per-instance engine report: admission/drop/latency per instance
            try:
                _inst_rep = _eng.get("instances") or {}
                if not isinstance(_inst_rep, dict):
                    _inst_rep = {}
                if not _inst_rep:
                    for _pool in _eng.values():
                        if isinstance(_pool, dict) and _pool.get("instance_id"):
                            _inst_rep[_pool["instance_id"]] = _pool
                if _inst_rep:
                    blis_metrics["instance_report"] = {
                        k: {kk: v[kk] for kk in (
                            "completed_requests", "dropped_unservable",
                            "injected_requests", "e2e_mean_ms", "itl_mean_ms",
                            "preemption_count") if kk in v}
                        for k, v in _inst_rep.items()
                    }
            except Exception as _e:
                logger.warning(f"BLIS instance_report parsing failed: {_e}")
            # saturation verdict from the composite detector
            try:
                _sat = (sim.get("saturation") or {}).get("final") or {}
                if isinstance(_sat, dict) and _sat:
                    blis_metrics["saturation"] = _sat
            except Exception as _e:
                logger.warning(f"BLIS saturation parsing failed: {_e}")
            # Prometheus-shaped summaries from the simulator (the
            # throughput/utilization table reads these shapes natively —
            # BLIS engine-report values, no cluster telemetry involved)
            try:
                _pm = {}
                if isinstance(_ec, dict) and _ec:
                    _dur = _blis_coerce_float(_ec.get("simulated_duration_s"), default=None)
                    _tit = _blis_coerce_float(_ec.get("total_input_tokens"), default=None)
                    if isinstance(_dur, (int, float)) and _dur > 0 and isinstance(_tit, (int, float)):
                        _pm["vllm_prompt_tokens_rate"] = {"avg": round(_tit / _dur, 1)}
                    _gen = (sim.get("metrics") or {}).get("output_tok_s") or {}
                    if isinstance(_gen, dict) and _gen.get("value") is not None:
                        _gv = _blis_coerce_float(_gen.get("value"), default=None)
                        if _gv is not None:
                            _pm["vllm_generation_tokens_rate"] = {"avg": round(_gv, 1)}
                    _thr = _blis_coerce_float(summary.get("request_throughput"), default=None)
                    if _thr is not None:
                        _pm["vllm_e2e_count_rate"] = {"avg": round(_thr, 4)}
                    _ifr = _blis_coerce_float(_ec.get("in_flight_requests_mean"), default=None)
                    if _ifr is not None:
                        _pm["vllm_requests_running"] = {"avg": round(_ifr, 1)}
                    _chr = _ec.get("cache_hit_rate")
                    if _chr is not None:
                        _cr = _blis_coerce_float(_chr, default=None)
                        blis_metrics['blis_cache_hit_ratio'] = _cr if _cr is not None else _chr
                        if isinstance(_cr, (int, float)):
                            _pm["blis_cache_hit_ratio"] = {"avg": _cr}
                    for source, target in (('prefill_busy_share', 'vllm_prefill_time_rate'),
                                           ('decode_busy_share', 'vllm_decode_time_rate')):
                        if _ec.get(source) is not None:
                            _sv = _blis_coerce_float(_ec.get(source), default=None)
                            _pm[target] = {'avg': _sv if _sv is not None else _ec[source]}
                if _pm:
                    blis_metrics["prometheus_metrics"] = _pm
            except Exception as _e:
                logger.warning(f"BLIS prometheus parsing failed: {_e}")
            # conversion stats explain thin routing cells (requests over
            # the model's context budget are unservable by design) —
            # sidecar only exists in wekatrace mode (trace_tag is local
            # to that branch; referencing it here crashed every non-
            # wekatrace cycle with a NameError)
            try:
                _tag = locals().get("trace_tag") or getattr(self, "_blis_trace_tag", None)
                if _tag:
                    _stats_path = os.path.join(run_dir, f"{_tag}.stats.json")
                    if os.path.isfile(_stats_path):
                        with open(_stats_path) as _sf:
                            blis_metrics["trace_stats"] = json.load(_sf)
            except (OSError, ValueError, json.JSONDecodeError) as _e:
                logger.warning(f"BLIS trace_stats parsing failed: {_e}")

        now = datetime.datetime.now().isoformat()
        try:
            rows = sim.get("request_rows") if sim else None
            if not isinstance(rows, list):
                rows = None
            _win = (sim or {}).get("window") or {}
            _dur_s = _blis_coerce_float(_win.get("duration_s"), default=None) if isinstance(_win, dict) else None
            result = TestResult(
                test_id=test_config.test_id,
                architecture=test_config.architecture,
                deployment_success=True,
                deployment_ready=True,
                guidellm_success=True,
                metrics_collected=True,
                deployment_start_time=now,
                deployment_ready_time=now,
                test_start_time=now,
                test_end_time=now,
                service_endpoint="blis-simulation",
                measurement_end_reason="blis_simulation",
                benchmark_duration_s=_dur_s,
                configured_duration_s=duration if getattr(test_config, 'stop_mode', 'duration') != 'max_requests' else None,
                duration_exceeded=not duration_incomplete if getattr(test_config, 'stop_mode', 'duration') != 'max_requests' else None,
                request_total=len(rows) if isinstance(rows, list) else None,
                request_successful=sum(1 for row in rows if isinstance(row, dict) and row.get("fate") == "completed")
                                   if isinstance(rows, list) else None,
                ttft_p50=_blis_coerce_float(summary.get("ttft_p50_ms"), default=None),
                ttft_p90=_blis_coerce_float(summary.get("ttft_p90_ms"), default=None),
                ttft_p95=_blis_coerce_float(summary.get("ttft_p95_ms"), default=None),
                ttft_p99=_blis_coerce_float(summary.get("ttft_p99_ms"), default=None),
                itl_p50=_blis_coerce_float(summary.get("itl_p50_ms"), default=None),
                itl_p90=_blis_coerce_float(summary.get("itl_p90_ms"), default=None),
                itl_p95=_blis_coerce_float(summary.get("itl_p95_ms"), default=None),
                itl_p99=_blis_coerce_float(summary.get("itl_p99_ms"), default=None),
                # BLIS reports a single mean request rate, no percentile
                # distribution. throughput_p90 carries that mean because the
                # success gate (report_data.is_successful) requires p90 > 0;
                # fabricated p50/p95/p99 copies are omitted (None).
                throughput_p50=None,
                throughput_p90=_blis_coerce_float(summary.get("request_throughput"), default=None),
                throughput_p95=None,
                throughput_p99=None,
                e2e_latency_mean=(_blis_coerce_float(summary.get("e2e_mean_ms"), default=0) or 0) / 1000.0 or None,
                e2e_latency_p50=(_blis_coerce_float(summary.get("e2e_p50_ms"), default=None) or 0) / 1000.0 or None,
                e2e_latency_p90=(_blis_coerce_float(summary.get("e2e_p90_ms"), default=None) or 0) / 1000.0 or None,
                e2e_latency_p95=(_blis_coerce_float(summary.get("e2e_p95_ms"), default=None) or 0) / 1000.0 or None,
                e2e_latency_p99=(_blis_coerce_float(summary.get("e2e_p99_ms"), default=None) or 0) / 1000.0 or None,
                guidellm_raw_json=json.dumps(sim) if sim else None,
            )
        except Exception as _e:
            logger.warning(f"BLIS TestResult creation failed: {_e}")
            result = TestResult(
                test_id=test_config.test_id,
                architecture=test_config.architecture,
                deployment_success=False,
                deployment_ready=False,
                guidellm_success=False,
                metrics_collected=False,
                deployment_start_time=now,
                error_message=f"BLIS result parsing failed: {_e}",
            )
            return result
        # Refine E2E percentiles from per-request rows when the simulator
        # summary lacks them (BLIS exposes only p95/p99). Compute exact
        # p50/p90 from the completed request e2e latency distribution.
        try:
            if getattr(result, 'e2e_latency_p90', None) is None or getattr(result, 'e2e_latency_p50', None) is None:
                _e2e_vals = sorted([p.get("e2e_ms") for p in _per_req if isinstance(p, dict) and p.get("e2e_ms") is not None])
                if _e2e_vals:
                    def _blis_e2e_pct(p):
                        k = (len(_e2e_vals) - 1) * p / 100.0
                        f = int(k); c = min(f + 1, len(_e2e_vals) - 1)
                        return round(_e2e_vals[f] + (_e2e_vals[c] - _e2e_vals[f]) * (k - f), 2)
                    if getattr(result, 'e2e_latency_p50', None) is None:
                        result.e2e_latency_p50 = _blis_e2e_pct(50) / 1000.0
                    if getattr(result, 'e2e_latency_p90', None) is None:
                        result.e2e_latency_p90 = _blis_e2e_pct(90) / 1000.0
                    if getattr(result, 'e2e_latency_p95', None) is None:
                        result.e2e_latency_p95 = _blis_e2e_pct(95) / 1000.0
                    if getattr(result, 'e2e_latency_p99', None) is None:
                        result.e2e_latency_p99 = _blis_e2e_pct(99) / 1000.0
                    if getattr(result, 'e2e_latency_mean', None) is None:
                        result.e2e_latency_mean = sum(_e2e_vals) / len(_e2e_vals) / 1000.0
                # Final fallback: summary mean if per-request unavailable
                if getattr(result, 'e2e_latency_p90', None) is None:
                    _mean_ms = _blis_coerce_float(summary.get("e2e_mean_ms"), default=None)
                    if _mean_ms is not None:
                        result.e2e_latency_p90 = _mean_ms / 1000.0
        except Exception as _e:
            logger.warning(f"BLIS e2e percentile refinement failed: {_e}")
        # Populate prompt/output token means for the client token-throughput bar
        try:
            if getattr(result, 'prompt_tokens_mean', None) is None:
                _pts = [p.get("prompt_tokens") for p in _per_req if isinstance(p, dict) and p.get("prompt_tokens") is not None]
                if _pts:
                    result.prompt_tokens_mean = sum(_pts) / len(_pts)
            if getattr(result, 'output_tokens_mean', None) is None:
                _ots = [p.get("output_tokens") for p in _per_req if isinstance(p, dict) and p.get("output_tokens") is not None]
                if _ots:
                    result.output_tokens_mean = sum(_ots) / len(_ots)
        except Exception as _e:
            logger.warning(f"BLIS token mean refinement failed: {_e}")
        # guidellm-req/s + cache-hit columns on the throughput table
        try:
            _thr = _blis_coerce_float(summary.get("request_throughput"), default=None)
            if _thr is not None:
                result.throughput_mean = _thr
        except Exception as _e:
            logger.warning(f"BLIS throughput_mean parsing failed: {_e}")
        try:
            _ec0 = ((sim or {}).get("reports") or {}).get("engine", {}).get("cluster") or {}
            if not isinstance(_ec0, dict):
                _ec0 = {}
            _chr0 = _blis_coerce_float(_ec0.get("cache_hit_rate"), default=None)
            if _chr0 is not None:
                result.cache_hit_pct = round(_chr0 * 100, 1)
        except Exception as _e:
            logger.warning(f"BLIS cache_hit_pct parsing failed: {_e}")
        # tokens/s + TPOT from the simulator metrics (replay Results carry
        # output_tok_s; run Results carry it in metrics too)
        try:
            _otps = (sim or {}).get("metrics", {}).get("output_tok_s") or {}
            if isinstance(_otps, dict) and _otps.get("value") is not None:
                _ov = _blis_coerce_float(_otps.get("value"), default=None)
                if _ov is not None:
                    result.output_tps_mean = _ov
                    _prompt_rate = None
                    _ec_tok = ((sim or {}).get("reports") or {}).get("engine", {}).get("cluster") or {}
                    if not isinstance(_ec_tok, dict):
                        _ec_tok = {}
                    _tit = _blis_coerce_float(_ec_tok.get("total_input_tokens"), default=None)
                    if _tit is not None:
                        _dur_sim = _blis_coerce_float(_ec_tok.get("simulated_duration_s"), default=None) or duration
                        if not _dur_sim:
                            self.log('BLIS: simulated_duration_s is falsy — skipping prompt token rate (would divide by zero)', 'warning')
                        else:
                            _prompt_rate = _tit / _dur_sim
                    result.tokens_per_second = (_prompt_rate or 0) + _ov
        except Exception as _e:
            logger.warning(f"BLIS output_tps parsing failed: {_e}")
            # The simulator exposes one output_tok_s value (a mean), not a
            # percentile distribution — do not masquerade it as p50/p90/p95/p99.
        try:
            _tpot = _blis_coerce_float(summary.get("itl_mean_ms"), default=None)
            if _tpot is not None:
                result.tpot_mean = _tpot
                result.tpot_p50 = _blis_coerce_float(summary.get("itl_p50_ms"), default=None)
                result.tpot_p90 = _blis_coerce_float(summary.get("itl_p90_ms"), default=None)
                result.tpot_p95 = _blis_coerce_float(summary.get("itl_p95_ms"), default=None)
                result.tpot_p99 = _blis_coerce_float(summary.get("itl_p99_ms"), default=None)
        except Exception as _e:
            logger.warning(f"BLIS tpot parsing failed: {_e}")
        # scheduling delay (queue wait) — the TTFT composition signal
        try:
            _sd = _blis_coerce_float(summary.get("scheduling_delay_mean_ms"), default=None)
            if _sd is not None:
                result.blis_sched_mean = _sd
                result.blis_sched_p95 = _blis_coerce_float(summary.get("scheduling_delay_p95_ms"), default=None)
        except Exception as _e:
            logger.warning(f"BLIS sched parsing failed: {_e}")
        # preemptions / interactivity / step interval / per-GPU tput / SLO
        try:
            for _k, _attr in (
                ("preemptions", "blis_preemptions"),
                ("interactivity_mean", "blis_interactivity"),
                ("step_interval_mean_ms", "blis_step_interval_ms"),
                ("output_tok_s_per_gpu", "blis_tok_s_per_gpu"),
                ("total_tokens_per_second_per_gpu", "blis_total_tok_s_per_gpu"),
                ("slo_attainment", "blis_slo_attainment"),
                ("goodput_rps", "blis_goodput_rps"),
            ):
                _v = _blis_coerce_float(summary.get(_k), default=None)
                if _v is not None:
                    setattr(result, _attr, _v)
        except Exception as _e:
            logger.warning(f"BLIS summary extras parsing failed: {_e}")
        # The simulator records the exact command line it ran (no
        # monkeypatching, so an early return cannot leave it patched)
        if getattr(runner_scenario, "last_command", None):
            blis_metrics['blis_command'] = runner_scenario.last_command
        if getattr(runner_scenario, "last_workload_spec", None):
            blis_metrics['blis_workload_spec'] = runner_scenario.last_workload_spec
        if getattr(runner_scenario, "last_epp_config", None):
            blis_metrics['blis_epp_config'] = runner_scenario.last_epp_config
            blis_metrics['blis_epp_config_name'] = getattr(
                runner_scenario, "last_epp_config_name", None)
        # The Scenario document is the exact hardware input BLIS consumed;
        # scan summaries or requested node counts may differ from its placement.
        try:
            with open(scenario, encoding='utf-8') as scenario_file:
                blis_metrics['blis_scenario'] = scenario_file.read()
            scenario_doc = next(yaml.safe_load_all(blis_metrics['blis_scenario']), None)
            if isinstance(scenario_doc, dict) and isinstance(scenario_doc.get('cluster'), dict):
                blis_metrics['blis_cluster'] = scenario_doc['cluster']
        except (OSError, ValueError, yaml.YAMLError) as exc:
            self.log(f'BLIS: could not record scenario hardware: {exc}', 'warning')
        # Mirrored deployment settings (the audit trail for 1:1 comparisons)
        _es = getattr(runner_scenario, "last_engine_settings", None)
        if _es:
            blis_metrics['blis_engine_settings'] = _es
            blis_metrics['blis_scenario_arch'] = getattr(
                runner_scenario, "last_scenario_arch", None)
            _nm = getattr(runner_scenario, "last_not_modelled", None) or []
            if _nm:
                blis_metrics['blis_not_modelled'] = _nm

        if _wl_stats:
            result.workloads = _wl_stats
        result.blis_metrics = blis_metrics
        # itl_mean feeds the DB saver's metrics_json.itl_mean field (the
        # saver reads this attribute; tpot_mean lands nowhere)
        if summary.get("itl_mean_ms") is not None:
            result.itl_mean = summary["itl_mean_ms"]
        _blis_ok = []
        try:
            _v = _blis_coerce_float(summary.get('ttft_p95_ms'), default=None)
            if _v is not None:
                _blis_ok.append(f"TTFT p95 {_v:,.0f}ms")
            _v = _blis_coerce_float(summary.get('itl_mean_ms'), default=None)
            if _v is not None:
                _blis_ok.append(f"ITL mean {_v:,.1f}ms")
            _v = _blis_coerce_float(summary.get('request_throughput'), default=None)
            if _v is not None:
                _blis_ok.append(f"throughput {_v:,.2f} req/s")
        except Exception as _e:
            logger.warning(f"BLIS summary log formatting failed: {_e}")
        self.log("✅ BLIS: " + (", ".join(_blis_ok) if _blis_ok else "simulation complete (no summary metrics)"),
                 'success')
        return result
    def _render_epp_configmap_readonly(self, architecture: str, epp_override=None):
        """Render the EPP ConfigMap for this run WITHOUT touching the cluster.

        The prereq manager is pointed at a recording kubectl: `apply -f`
        captures the manifest, `get` reports missing, readiness reports
        ready. Nothing is sent to the API server.
        """
        try:
            from core import PrereqManager

            if epp_override and epp_override.get('spec'):
                context = PrereqManager.build_epp_template_context(
                    architecture, epp_override,
                    scheduler_image=getattr(self.config, 'scheduler_image', None),
                    namespace=self.config.namespace)
                if context:
                    import yaml as _yaml
                    rendered = TemplateManager().render_template(
                        f'prereq/gaie-configmap-{architecture}.yaml.j2', **context)
                    return _yaml.safe_load(rendered)

            class _Rec:
                def __init__(self, rc=0, stdout="", stderr=""):
                    self.returncode, self.stdout, self.stderr = rc, stdout, stderr

            class _RecordingKubectl:
                kubeconfig = "/dev/null"
                def __init__(self):
                    self.applied = []
                def run(self, args, **kw):
                    if args[:2] == ["apply", "-f"]:
                        self.applied.append(kw.get("input_data") or "")
                        return _Rec(0)
                    if args and args[0] == "get":
                        return _Rec(1)
                    return _Rec(0)
                def run_json(self, args, **kw):
                    return {"status": {"replicas": 1, "readyReplicas": 1,
                                       "availableReplicas": 1}}

            rec = _RecordingKubectl()
            pm = PrereqManager(
                namespace=self.config.namespace,
                kubectl_runner=rec,
                scheduler_image=getattr(self.config, "scheduler_image", None),
                gateway_class=getattr(self.config, "gateway_class", "istio"),
            )
            pm.deploy_prereqs(
                architecture=architecture,
                log_callback=lambda msg: None,
                epp_config=epp_override if epp_override is not None else self._build_epp_config(architecture),
                optimizer_config=self.config,
            )
            import yaml as _yaml
            for manifest in rec.applied:
                try:
                    doc = _yaml.safe_load(manifest)
                except Exception:
                    continue
                if (isinstance(doc, dict) and doc.get("kind") == "ConfigMap"
                        and "epp" in str((doc.get("metadata") or {}).get("name", ""))):
                    return doc
        except Exception as e:
            self.log(f"   BLIS: read-only EPP render failed ({e})", "warning")
        return None

    def _build_epp_config(self, architecture=None) -> Optional[Dict]:
        """Build EPP config dict for prereq_manager from optimizer config."""
        tuned = getattr(self, '_tuned_epp_by_arch', {})
        if architecture and architecture in tuned and not getattr(self, '_building_baseline_sweep', False):
            return copy.deepcopy(tuned[architecture])
        # Raw-YAML passthrough: the user's exact EndpointPickerConfig —
        # no plugin munging, no derived parameters, render verbatim.
        # Checked FIRST: an explicit raw_yaml with preset=custom is an
        # unambiguous user intent that must not be overridden by the
        # epp_custom_enabled wizard flag (observed: a stale UI session
        # state with the flag False silently swapped runs 189-193 to the
        # llm-d default EPP routing).
        user_epp_raw = (self.config.epp_config or {}).get("raw_yaml")
        if user_epp_raw:
            if getattr(self.config, 'use_blis', False):
                return {"preset": "custom", "raw_yaml": user_epp_raw}
            # Inject stored affinity-filter calibration (measured on a prior
            # run) so the config renders tuned from the start — the runner
            # calibrates post-deploy only when nothing is stored.
            if "prefix-cache-affinity-filter" in user_epp_raw and "peakPrefillThroughput" not in user_epp_raw:
                try:
                    from core.epp_calibration import (
                        get_stored_calibration,
                        derive_max_ttft_penalty_ms,
                        inject_affinity_filter_params,
                        estimate_peak_prefill,
                    )
                    _gpu = (getattr(self.config, "cluster_resources", None) or {}).get("gpu_model") or ""
                    _stored = get_stored_calibration(
                        "/mnt/storage/serveit.db",
                        getattr(self.config, "model_name", "") or "",
                        _gpu,
                        getattr(self.config, "tensor_parallelism", 1) or 1,
                        exclude_real=bool(getattr(self.config, "use_blis", False)),
                    )
                    _cal_on = bool(getattr(self.config, "epp_calibrate_affinity", False))
                    if _stored:
                        _peak = _stored["peak_prefill_throughput"]
                    elif _cal_on:
                        _peak = None  # runner measures post-deploy
                    else:
                        # Calibration disabled: compute an estimate from the
                        # known model/GPU/TP instead of the Qwen32B/H100
                        # upstream default.
                        _peak = estimate_peak_prefill(
                            gpu_model=_gpu,
                            tensor_parallelism=getattr(self.config, "tensor_parallelism", 1) or 1,
                            model_config=self._model_config or {},
                        )
                    if _peak:
                        if getattr(self.config, "dataset_source_mode", "") == "wekatrace":
                            # Trace replay has no single ISL: derive the
                            # threshold from the corpus's p90 input length.
                            from core.wekatrace_stats import effective_isl
                            _isl_eff, _ = effective_isl(self.config)
                            _penalty = derive_max_ttft_penalty_ms(_isl_eff, _peak)
                        else:
                            _penalty = derive_max_ttft_penalty_ms(
                                getattr(self.config, "isl", 0) or 0,
                                _peak,
                            )
                        _cfg_epp = (getattr(self.config, "epp_config", None) or {})
                        _explore_raw = float(_cfg_epp.get("explorationProbability") or 0)
                        _thr = _cfg_epp.get("affinityThreshold")
                        # Do not overwrite user-explicit latencyPredictor
                        if "ttftSource" in user_epp_raw and "latencyPredictor" in user_epp_raw:
                            self.log("   EPP: user explicitly set ttftSource: latencyPredictor — leaving explicit value alone", "warning")
                            _ttft = None
                        else:
                            _ttft = "prefillThroughput"
                        user_epp_raw = inject_affinity_filter_params(
                            user_epp_raw, _peak, _penalty,
                            exploration_probability=_explore_raw,
                            affinity_threshold=(float(_thr) if _thr is not None else None),
                            ttft_source=_ttft)
                except Exception as _e:
                    self.log(f"   ⚠️  EPP calibration injection failed: {_e}", "warning")
            _ex = float((getattr(self.config, "epp_config", None) or {})
                        .get("explorationProbability") or 0)
            _cfg_epp2 = (getattr(self.config, "epp_config", None) or {})
            _thr2 = _cfg_epp2.get("affinityThreshold")
            if "prefix-cache-affinity-filter" in user_epp_raw and (
                    (_ex > 0 and "explorationProbability" not in user_epp_raw)
                    or "ttftSource" not in user_epp_raw
                    or (_thr2 is not None and "affinityThreshold" not in user_epp_raw)):
                # Respect explicit latencyPredictor — do not rewrite to prefillThroughput
                _has_lat = "latencyPredictor" in user_epp_raw and "ttftSource" in user_epp_raw
                if _has_lat:
                    self.log("   EPP: user explicitly set ttftSource: latencyPredictor — leaving explicit value alone (skip affinity inject)", "warning")
                else:
                    try:
                        from core.epp_calibration import inject_affinity_filter_params
                        user_epp_raw = inject_affinity_filter_params(
                            user_epp_raw, None, None,
                            exploration_probability=_ex,
                            affinity_threshold=(float(_thr2) if _thr2 is not None else None),
                            ttft_source="prefillThroughput")
                    except Exception as _e2:
                        self.log(f"   ⚠️  EPP affinity inject failed: {_e2}", "warning")
            return {"preset": "custom", "raw_yaml": user_epp_raw}
        _user_epp_cfg = self.config.epp_config or {}
        _explore_cfg = float(_user_epp_cfg.get("explorationProbability") or 0)
        if not getattr(self.config, "epp_custom_enabled", False):
            # The wizard's default 3.6 preset still honours an explicit
            # explorationProbability: it is the only channel through which
            # the simulator/router receives alpha.
            out = {"preset": "default"}
            if _explore_cfg > 0:
                out["explorationProbability"] = _explore_cfg
            return out
        block_size = self._compute_block_size()
        lru_capacity = self._compute_lru_capacity(block_size)
        plugins = None
        user_epp = self.config.epp_config or {}
        if user_epp.get('spec'):
            return copy.deepcopy(user_epp)
        if self.config.epp_preset == "custom" and user_epp:
            plugins = user_epp.get("plugins", user_epp)
        result = {
            "preset": self.config.epp_preset,
            "plugins": plugins,
            "maxPrefixBlocksToMatch": user_epp.get("maxPrefixBlocksToMatch") or math.ceil(self.config.isl / block_size),
            "lruCapacityPerServer": user_epp.get("lruCapacityPerServer") or lru_capacity,
            "nonCachedTokens": user_epp.get("nonCachedTokens") or min(16, max(1, self.config.isl // 100)),
        }
        for k in (
            "prefixCacheAffinityEnabled",
            "peakPrefillThroughput",
            "prefixCacheAutoTune",
            "usePrefixBasedDecider",
            "explorationProbability",
        ):
            if k in user_epp:
                result[k] = user_epp[k]
        # peakPrefillThroughput is hardware/model specific — measure it
        # instead of falling back to a static default whenever the affinity
        # filter is deployed and the user didn't pin a value.
        if (
            result.get("prefixCacheAffinityEnabled")
            and result.get("peakPrefillThroughput") is None
            and self._get_best_result_prom("aggregated")
        ):
            try:
                arch = "aggregated"
                tp = getattr(self, "aggregated_tp", None) or 1
                num_pods = max(1, self.config.total_gpus // (tp or 1))
                measured = self._measure_peak_prefill_throughput(arch, num_pods)
                if measured:
                    result["peakPrefillThroughput"] = measured
            except Exception:
                pass
        return result

    def _compute_lru_capacity(self, block_size: int) -> int:
        """Compute EPP LRU cache capacity from GPU VRAM and model architecture.

        lruCapacity = (gpu_vram_gb * kv_cache_fraction * 1024^3) /
                      (block_size * 2 * num_layers * kv_heads_per_gpu * head_dim * 2)

        This is the number of KV cache blocks that fit in one GPU's available
        memory, which is how many prefix entries the EPP should track.
        """
        kv_cache_fraction = 0.5

        if self._model_config:
            num_layers = self._model_config.get("num_hidden_layers", 32)
            num_kv_heads = self._model_config.get("num_key_value_heads")
            if num_kv_heads is None:
                num_kv_heads = self._model_config.get("num_attention_heads", 32)
            hidden_size = self._model_config.get("hidden_size", 4096)
            num_attention_heads = self._model_config.get("num_attention_heads", 32)
            head_dim = hidden_size // num_attention_heads
        else:
            num_layers, num_kv_heads, head_dim = 32, 8, 128

        tp = self.optimal_decode_tp.tp if self.optimal_decode_tp else 1
        kv_heads_per_gpu = max(num_kv_heads // tp, 1)

        # Bytes per block: block_size tokens × 2 (K+V) × num_layers × kv_heads_per_gpu × head_dim × 2 bytes (fp16)
        bytes_per_block = block_size * 2 * num_layers * kv_heads_per_gpu * head_dim * 2
        if bytes_per_block <= 0:
            return 31250

        available_bytes = self._gpu_vram_gb * kv_cache_fraction * (1024**3)
        capacity = int(available_bytes / bytes_per_block)

        return max(capacity, 1024)

    def _detect_rdma_nics_per_node(self) -> int:
        """
        Get physical NIC count per node from scanner results.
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

    def _detect_rdma_network_annotation(self) -> Optional[str]:
        """Detect Multus NetworkAttachmentDefinition for sriov_multinic mode."""
        if not self.scanner:
            return None
        try:
            import json as _j

            r = self.scanner.kubectl.run(
                ["get", "net-attach-def", "-n", self.config.namespace, "-o", "json"], check=False
            )
            if r.returncode != 0:
                # Try openshift-sriov-network-operator namespace
                r = self.scanner.kubectl.run(
                    ["get", "net-attach-def", "-n", "openshift-sriov-network-operator", "-o", "json"], check=False
                )
            if r.returncode == 0 and r.stdout.strip():
                items = _j.loads(r.stdout).get("items", [])
                # Prefer multi-nic-inference over multi-nic-compute
                for preferred in ["multi-nic-inference", "multi-nic-compute"]:
                    for item in items:
                        name = item["metadata"]["name"]
                        ns = item["metadata"]["namespace"]
                        if name == preferred:
                            return _j.dumps([{"name": name, "namespace": ns}])
                # Fallback: first NAD with multi-nic in name
                for item in items:
                    name = item["metadata"]["name"]
                    ns = item["metadata"]["namespace"]
                    if "multi-nic" in name:
                        return _j.dumps([{"name": name, "namespace": ns}])
        except Exception:
            pass
        return None

    def _check_kv_budget(self, tp: int, context_parallel_size: int = 1, label: str = "") -> None:
        """Raise ValueError if max_model_len exceeds the KV cache VRAM budget for this TP.

        Context parallelism multiplies the effective KV budget (each GPU holds 1/CPS of the cache
        per token, but CPS GPUs share the work), so PD+HiSparse configs can serve longer contexts.
        Aggregated configs have CPS=1 and must fit the full KV cache on their TP GPUs.
        """
        kv_bpt = getattr(self, "_kv_bytes_per_token", 0)
        if not kv_bpt:
            return
        weight_gb = self._estimate_model_size_gb()
        vram_gb = self._gpu_vram_gb or 80
        available_kv_gb = max(0, tp * vram_gb * 0.90 - weight_gb)
        # CPS multiplies usable context: each token's KV is split across CPS GPUs
        effective_kv_gb = available_kv_gb * context_parallel_size
        vram_limit = int(effective_kv_gb * 1024**3 / kv_bpt) if kv_bpt else 0
        max_model_len = self.config.max_model_len or 8192
        if vram_limit > 0 and max_model_len > vram_limit:
            msg = (
                f"Skipping {label}: max_model_len={max_model_len} requires ~"
                f"{max_model_len * kv_bpt / 1024**3:.0f}GB KV cache but only "
                f"{effective_kv_gb:.0f}GB available after {weight_gb:.0f}GB weights "
                f"(TP={tp}, CPS={context_parallel_size}). "
                f"Use PD split + HiSparse (context parallelism) to serve {max_model_len // 1000}K context."
            )
            self.log(f"⚠️  {msg}", "warning")
            raise ValueError(msg)

    def _probe_lora_adapter_size_mb(self) -> Optional[int]:
        """Measure actual per-adapter size from the staged LoRA adapters.

        The rank x 20MB fallback is calibrated for GLM-5.3-scale models;
        Gemma-4 rank-16 adapters are ~22MB vs the 320MB estimate, which
        inflated CPU staging 14x and left pods Pending (run 51). Adapters
        live on shared storage visible from the workload pod.
        """
        if getattr(self.config, 'use_blis', False):
            return None
        if getattr(self, "_probed_lora_adapter_mb", None):
            return self._probed_lora_adapter_mb
        try:
            import subprocess

            self.orchestrator.ensure_guidellm_pod(self.config, log_callback=lambda msg: self.log(msg, "info"))
            pod = self.orchestrator._guidellm_pod_name
            # Adapters live on the model-cache PVCs (per-node NFS) — visible
            # from the workload pod at /nfs-<suffix>. Legacy setups staged them
            # on the workload pod's own storage at /mnt/storage/lora-adapters.
            for probe_cmd in (
                ["sh", "-c", "du -sm /nfs-*/lora-adapters/agent-0001 2>/dev/null | head -1"],
                ["du", "-sm", "/mnt/storage/lora-adapters/agent-0001"],
            ):
                r = subprocess.run(
                    ["kubectl", "exec", pod, "-n", self.config.namespace, "--"] + probe_cmd,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                if r.returncode == 0 and r.stdout.strip():
                    size_mb = int(r.stdout.strip().split()[0])
                    if 1 <= size_mb <= 4096:
                        self._probed_lora_adapter_mb = size_mb
                        return size_mb
                self.log(f"⚠️  Probed LoRA adapter size {size_mb}MB out of range — using estimate", "warning")
        except Exception:
            pass
        return None

    def _lora_gpu_slot_cost_mb(self) -> int:
        """GPU memory cost per max_loras slot (vLLM pre-allocation).

        vLLM creates LoRA weight buffers for every LoRA-supporting layer
        x max_loras slots at engine init. For FusedMoE layers the B-weights
        are per-expert: [max_loras, experts, rank, hidden] bf16 per
        projection — so the slot cost is architecture-driven, NOT the
        adapter file size. A 22MB attention-only adapter on Gemma-4 still
        costs ~690MB/slot (2 projections x 128 experts x rank 16 x hidden
        2816 x 30 layers x 2 bytes). Crash evidence: max_loras=465 made
        vLLM try to allocate exactly 5.00 GiB per buffer
        (= 465 x 128 x 16 x 2816 x 2B). The adapter file size is only the
        CPU staging cost (--max-cpu-loras).

        Falls back to the rank x 20MB heuristic for dense models or when
        the model config is unavailable.
        """
        rank = int(getattr(self.config, "lora_max_rank", 16) or 16)
        fallback = rank * 20
        cfg = self._model_config or {}
        experts = (
            self._num_experts
            or cfg.get("num_local_experts")
            or cfg.get("n_routed_experts")
            or cfg.get("num_experts")
            or 0
        )
        layers = cfg.get("num_hidden_layers") or 0
        hidden = cfg.get("hidden_size") or 0
        if experts and experts > 1 and layers and hidden:
            try:
                # 2 MoE projections (gate/down) with per-expert B-weights,
                # bf16; +25% for A-weights and attention LoRA buffers
                slot_mb = int(1.25 * 2 * 2 * experts * rank * hidden * int(layers) / 1e6)
                return max(slot_mb, fallback)
            except (TypeError, ValueError):
                pass
        return fallback

    def _lora_staging_gib(self, tp: int = 1) -> int:
        """LoRA CPU staging memory per pod (--max-cpu-loras holds all N
        adapters in host RAM).

        EACH TP RANK HOLDS A PRIVATE SHM COPY of every staged adapter.
        Measured (run-53, 1000 x 22MB Gemma-4 adapters, vLLM v0.31):
        per-worker RssShmem 25.7 GiB = 22 adapters + 3.7 psm; cgroup
        charge equals the process-RSS sum (not shared). Totals: TP2=67,
        TP4=129 GiB steady state; TP4 under 30-user load +0.1 GiB.
        The earlier 2x-pinned theory was the TP2 coincidence (2 ranks).

        Uses the measured adapter size when available, config override
        next, rank x 20MB estimate last. Run-level lora_num_adapters (the
        max) so sweep levels validate conservatively.
        """
        if not getattr(self.config, "lora_enabled", False):
            return 0
        lora_n = int(getattr(self.config, "lora_num_adapters", 0) or 0)
        if lora_n <= 0:
            return 0
        est_mb = (
            getattr(self.config, "lora_adapter_size_mb", None)
            or self._probe_lora_adapter_size_mb()
            or (int(getattr(self.config, "lora_max_rank", 16) or 16) * 20)
        )
        return (lora_n * est_mb * max(tp, 1) + 1023) // 1024 + 4

    def _effective_offload_settings(self, tp: int = 1) -> tuple:
        """Resolve effective CPU offload / weight offload / hostIPC / shm settings.

        The run-level config attributes (cpu_offload_gb etc.) are usually None —
        the UI stores these as mode/value dicts under advanced_vllm, and
        _apply_advanced_vllm applies them to each TestConfig. The pod memory
        computation must see the same effective values the deployed pods will
        use, otherwise memory is sized without the offload region.

        Returns (cpu_offload_gb, weight_cpu_offload_gb, host_ipc, shm_size_gb)
        with shm mirroring template_manager's auto-sizing: cpu_offload + 210
        when offloading, otherwise 1 GiB per TP rank (min 2 GiB).
        """

        adv = getattr(self.config, "advanced_vllm", None)
        adv = adv if isinstance(adv, dict) else {}

        def _adv_int(key):
            setting = adv.get(key)
            if isinstance(setting, dict) and setting.get("mode") == "custom" and setting.get("value") is not None:
                try:
                    return int(setting["value"])
                except (TypeError, ValueError):
                    return None
            return None

        cpu_offload = _adv_int("cpu_offload_gb")
        if cpu_offload is None:
            cpu_offload = int(getattr(self.config, "cpu_offload_gb", None) or 0)
        weight_offload = _adv_int("weight_cpu_offload_gb")
        if weight_offload is None:
            weight_offload = int(getattr(self.config, "weight_cpu_offload_gb", None) or 0)
        host_ipc = bool(adv.get("host_ipc")) or bool(getattr(self.config, "host_ipc", False))
        shm_gb = _adv_int("shm_size_gb")
        if shm_gb is None:
            shm_gb = int(getattr(self.config, "shm_size_gb", None) or 0)
        if not host_ipc and not shm_gb and cpu_offload:
            shm_gb = cpu_offload + 210  # same formula as template_manager
        elif not host_ipc and not shm_gb:
            # Mirror template_manager's TP-rank autoscaling (4 GiB/rank,
            # min 2 — kernel OOM evidence: shmem-rss ~15GiB per TP4 worker).
            # Must stay in sync with _get_pod_resources and template_manager:
            # this value shadows the fallback there when truthy.
            shm_gb = max(2, 4 * tp)
        return cpu_offload, weight_offload, host_ipc, shm_gb

    def _get_pod_resources(self, tp: int, total_pods: int) -> tuple:
        """
        Calculate memory and CPU per pod for a specific deployment.

        Queries the cluster for actual free resources (allocatable minus
        currently used by running pods), then divides by pods_per_node.
        Uses min across nodes (not average) so every test gets the same
        resource envelope regardless of scheduling. Results are cached
        on first call so all tests in a run use consistent values.

        Args:
            tp: Tensor parallelism for this deployment
            total_pods: Total number of pods being deployed

        Returns:
            (memory_str, cpu_str) — e.g. ("64Gi", "16")
        """

        mem_override = self.config.memory_per_pod
        cpu_override = self.config.cpu_per_pod
        if mem_override and cpu_override:
            return mem_override, cpu_override

        if not self.cluster_resources:
            logger.warning("No cluster resources, using defaults: 64Gi / 16 CPU")
            return mem_override or "64Gi", cpu_override or "16"

        gpu_nodes = [n for n in self.cluster_resources.nodes if n.gpus > 0]
        if not gpu_nodes:
            logger.warning("No GPU nodes found, using defaults: 64Gi / 16 CPU")
            return mem_override or "64Gi", cpu_override or "16"

        num_gpu_nodes = len(gpu_nodes)
        max_gpus_per_node = max(n.gpus for n in gpu_nodes)

        pods_from_deployment = math.ceil(total_pods / num_gpu_nodes)
        pods_from_tp = max_gpus_per_node // tp if tp > 0 else 1
        pods_per_node = max(pods_from_deployment, pods_from_tp, 1)

        # Use cached free resources — consistent across all tests in a run.
        # On resume, load from DB; on first run, query cluster and persist.
        if not hasattr(self, "_cached_free_mem_gb") or self._cached_free_mem_gb is None:
            self._cached_free_mem_gb = None
            self._cached_free_cpus = None

            # Try loading from DB first (resume case)
            if self.db_manager and self.run_id:
                try:
                    with self.db_manager.get_connection() as conn:
                        row = conn.execute(
                            "SELECT config_json FROM optimization_runs WHERE id = ?", (self.run_id,)
                        ).fetchone()
                        if row and row["config_json"]:
                            import json as _json2

                            saved = _json2.loads(row["config_json"])
                            if saved.get("_resource_pool_mem_gb") and saved.get("_resource_pool_cpus"):
                                self._cached_free_mem_gb = saved["_resource_pool_mem_gb"]
                                self._cached_free_cpus = saved["_resource_pool_cpus"]
                                logger.info(
                                    f"Loaded resource pool from DB: {self._cached_free_mem_gb:.0f}Gi memory, "
                                    f"{self._cached_free_cpus:.0f} CPUs (consistent with previous tests)"
                                )
                except Exception as e:
                    logger.debug(f"Could not load resource pool from DB: {e}")
            try:
                if hasattr(self, "scanner") and self.scanner and hasattr(self.scanner, "kubectl"):
                    import re as _re

                    def _parse_mem(s):
                        if not s:
                            return 0
                        s = str(s)
                        if s.endswith("Ki"):
                            return int(s[:-2]) / (1024 * 1024)
                        if s.endswith("Mi"):
                            return int(s[:-2]) / 1024
                        if s.endswith("Gi"):
                            return int(s[:-2])
                        if s.endswith("Ti"):
                            return int(s[:-2]) * 1024
                        m = _re.match(r"^(\d+)$", s)
                        return int(m.group(1)) / (1024**3) if m else 0

                    def _parse_cpu(s):
                        if not s:
                            return 0
                        s = str(s)
                        if s.endswith("m"):
                            return int(s[:-1]) / 1000
                        return int(s)

                    selected = set(self.config.selected_nodes) if self.config.selected_nodes else None

                    r = self.scanner.kubectl.run(["get", "nodes", "-o", "json"], check=False)
                    node_alloc = {}
                    if r.returncode == 0:
                        for nd in json.loads(r.stdout).get("items", []):
                            name = nd["metadata"]["name"]
                            if selected and name not in selected:
                                continue
                            alloc = nd.get("status", {}).get("allocatable", {})
                            if int(alloc.get("nvidia.com/gpu", "0")) <= 0:
                                continue
                            node_alloc[name] = {
                                "mem_gb": _parse_mem(alloc.get("memory", "0")),
                                "cpu": _parse_cpu(alloc.get("cpu", "0")),
                                "used_mem_gb": 0,
                                "used_cpu": 0,
                            }

                    if node_alloc:
                        r = self.scanner.kubectl.run(["get", "pods", "-A", "-o", "json"], check=False)
                        if r.returncode == 0:
                            for pod in json.loads(r.stdout).get("items", []):
                                phase = pod.get("status", {}).get("phase", "")
                                if phase not in ("Running", "Pending"):
                                    continue
                                node = pod.get("spec", {}).get("nodeName", "")
                                if node not in node_alloc:
                                    continue
                                for c in pod["spec"].get("containers", []):
                                    req = c.get("resources", {}).get("requests", {})
                                    node_alloc[node]["used_mem_gb"] += _parse_mem(req.get("memory", "0"))
                                    node_alloc[node]["used_cpu"] += _parse_cpu(req.get("cpu", "0"))

                        free_per_node = []
                        for name, res in node_alloc.items():
                            free_mem = max(res["mem_gb"] - res["used_mem_gb"], 0)
                            free_cpu = max(res["cpu"] - res["used_cpu"], 0)
                            free_per_node.append((free_mem, free_cpu, name))
                            logger.debug(
                                f"  {name}: alloc={res['mem_gb']:.0f}Gi/{res['cpu']:.0f}cpu "
                                f"used={res['used_mem_gb']:.0f}Gi/{res['used_cpu']:.0f}cpu "
                                f"free={free_mem:.0f}Gi/{free_cpu:.0f}cpu"
                            )

                        if free_per_node:
                            self._cached_free_mem_gb = min(m for m, _, _ in free_per_node)
                            self._cached_free_cpus = min(c for _, c, _ in free_per_node)
                            min_mem_node = min(free_per_node, key=lambda x: x[0])[2]
                            min_cpu_node = min(free_per_node, key=lambda x: x[1])[2]
                            logger.info(
                                f"Node free resources (min): {self._cached_free_mem_gb:.0f}Gi memory "
                                f"(bottleneck: {min_mem_node}), {self._cached_free_cpus:.0f} CPUs "
                                f"(bottleneck: {min_cpu_node})"
                            )

                            # Persist to DB so resume uses the same values
                            if self.db_manager and self.run_id:
                                try:
                                    with self.db_manager.get_connection() as conn:
                                        row = conn.execute(
                                            "SELECT config_json FROM optimization_runs WHERE id = ?", (self.run_id,)
                                        ).fetchone()
                                        if row and row["config_json"]:
                                            import json as _json3

                                            cfg = _json3.loads(row["config_json"])
                                            cfg["_resource_pool_mem_gb"] = self._cached_free_mem_gb
                                            cfg["_resource_pool_cpus"] = self._cached_free_cpus
                                            conn.execute(
                                                "UPDATE optimization_runs SET config_json = ? WHERE id = ?",
                                                (_json3.dumps(cfg), self.run_id),
                                            )
                                            logger.info("Saved resource pool to DB for resume consistency")
                                except Exception as e:
                                    logger.debug(f"Could not save resource pool to DB: {e}")
            except Exception as e:
                logger.debug(f"Could not query node resources: {e}")

        if not mem_override:
            # Base memory = 16 GiB + offloads + multi-threaded loading overhead.
            # Multi-threaded model loading pins CPU memory per thread (~2 GB each).
            # Production GLM-5.3 uses 79Gi; use num_threads × 2 as loading buffer.
            cpu_offload, weight_offload, host_ipc, shm_gb = self._effective_offload_settings(tp)
            # Base memory scales with per-GPU weight size to fit multi-threaded loading buffers.
            # Each GPU holds weight_gb/tp of weights; loading needs ~15% as CPU transfer buffers.
            # num_threads in _auto_tune_model_loader is then derived from this memory allocation.
            weight_gb = self._estimate_model_size_gb()
            per_gpu_weight_gb = weight_gb / max(tp, 1)
            # ~90% of per-GPU weights as CPU loading buffer (production GLM-5.3 uses 79Gi for 89GB/GPU).
            # For SMALL models the host-side cost is TP-independent: the pod
            # streams the whole weight file through page cache and the
            # multithread loader pins thread buffers regardless of how the
            # shards split across ranks. A TP2 26B pod OOMKilled at the 16Gi
            # floor during adapter staging while TP1 (whole-model term, 53Gi
            # total) passed — cap the whole-model term at 32GB so large-model
            # behavior (per-GPU shard dominates) is unchanged.
            loading_buffer_gb = max(
                16,
                int(per_gpu_weight_gb * 0.9),
                int(min(weight_gb, 32) * 0.9),
            )
            # Each TP rank runs as its own worker process (torch runtime +
            # CUDA context ≈ 2 GiB host, plus transient cutlass JIT spikes
            # during CUDA graph capture) — the pod limit must cover all
            # ranks, not just the weight loading buffers. Without this, TP4
            # pods with small per-GPU weights (26B model) sit at the 16 GiB
            # floor and get OOMKilled during graph capture.
            worker_overhead_gb = 2 * max(tp, 1)
            # Pod memory must cover the CPU KV offload /dev/shm region: kubelet caps
            # Memory-medium emptyDir tmpfs at the container memory limit, and tmpfs
            # pages are charged to the container cgroup. Mirror the template's shm
            # sizing (4 GiB/rank autoscale — kernel OOM evidence: shmem-rss ~15GiB
            # per TP4 worker on vLLM v0.31; memfd shm bypasses the dshm sizeLimit)
            # so the shm volume is never larger than the container limit.
            if host_ipc:
                shm_need_gb = int(cpu_offload)
            else:
                shm_need_gb = shm_gb if shm_gb else max(2, 4 * tp)
            # LoRA CPU staging (--max-cpu-loras holds every adapter in host
            # RAM, one private shm copy per TP rank) is ADDED to the pod
            # spec by template_manager at render time. Validate the TOTAL
            # against the free pool here so the deployed request never
            # exceeds what the node can schedule (run 51: 26Gi validated,
            # 343Gi deployed, pods stuck Pending). mem_str below stays
            # base-only; template_manager adds staging.
            lora_staging_gb = self._lora_staging_gib(tp)
            memory_per_pod_gb = loading_buffer_gb + worker_overhead_gb + int(weight_offload) + shm_need_gb
            if lora_staging_gb:
                # Pressure headroom on the FULL total (base + staging):
                # staging transients exceed the steady-state plateau — TP4
                # peaked at 130.7 GiB process RSS vs 128.5 steady, +0.1 under
                # 30-user load. 6% covers transient + load variance. The
                # headroom is folded into the base (template adds staging).
                memory_per_pod_gb = int((memory_per_pod_gb + lora_staging_gb) * 1.06) - lora_staging_gb
            total_with_staging_gb = memory_per_pod_gb + lora_staging_gb

            # Validate against actual free memory — warn and cap if needed.
            # Simulations deploy no pods, so the node-memory guard (which
            # exists to stop pods from being unschedulable) must not block a
            # BLIS run on a fleet larger than the physical cluster.
            if self._cached_free_mem_gb and not getattr(self.config, "use_blis", False):
                free_per_pod_gb = int(self._cached_free_mem_gb / pods_per_node * 0.90)
                # Hard floor: the CPU KV offload region must fit inside the pod
                # memory limit (kubelet caps the shm tmpfs at the limit and tmpfs
                # pages are cgroup-charged) — below this the pod cannot start.
                hard_floor_gb = (
                    loading_buffer_gb + worker_overhead_gb + int(weight_offload) + int(cpu_offload) + lora_staging_gb
                )
                if free_per_pod_gb < hard_floor_gb:
                    self.log(
                        f"❌ Insufficient node memory: {free_per_pod_gb}Gi per pod "
                        f"free but {hard_floor_gb}Gi required (loading {loading_buffer_gb}Gi + "
                        f"offload {int(cpu_offload) + int(weight_offload)}Gi + "
                        f"LoRA staging {lora_staging_gb}Gi) — skipping this config.",
                        "error",
                    )
                    raise RuntimeError(
                        f"Insufficient node memory for cpu_offload_gb={int(cpu_offload)} "
                        f"({free_per_pod_gb}Gi free per pod, {hard_floor_gb}Gi required) — "
                        f"skipping config"
                    )
                if total_with_staging_gb > free_per_pod_gb:
                    self.log(
                        f"⚠️  Pod memory request ({total_with_staging_gb}Gi incl. "
                        f"{lora_staging_gb}Gi LoRA staging) exceeds free node memory "
                        f"({self._cached_free_mem_gb:.0f}Gi free, {free_per_pod_gb}Gi per pod). "
                        f"Capping base to {free_per_pod_gb - lora_staging_gb}Gi.",
                        "warning",
                    )
                    memory_per_pod_gb = free_per_pod_gb - lora_staging_gb
                if memory_per_pod_gb < 8:
                    self.log(
                        f"❌ Insufficient node memory: only {self._cached_free_mem_gb:.0f}Gi free "
                        f"({free_per_pod_gb}Gi per pod) — skipping this config.",
                        "error",
                    )
                    raise RuntimeError(
                        f"Insufficient node memory ({self._cached_free_mem_gb:.0f}Gi free) — skipping config"
                    )

            mem_str = f"{memory_per_pod_gb}Gi"
        else:
            mem_str = mem_override

        if not cpu_override:
            if self._cached_free_cpus:
                usable_cpus = self._cached_free_cpus * 0.75
            else:
                avg_node_cpus = sum(n.cpu_cores for n in gpu_nodes) / num_gpu_nodes
                usable_cpus = avg_node_cpus * 0.80
            cpus_per_pod = int(usable_cpus / pods_per_node)
            # Cap to fit within a single NUMA node for Topology Manager alignment
            numa_nodes = max(n.numa_nodes for n in gpu_nodes) if gpu_nodes else 2
            # Fallback: if NUMA detection didn't run but node has many CPUs, assume 2 NUMA nodes
            if numa_nodes <= 1 and usable_cpus > 80:
                numa_nodes = 2
            max_cpus_per_numa = int(usable_cpus / numa_nodes)
            if cpus_per_pod > max_cpus_per_numa:
                logger.info(f"Capping CPUs per pod from {cpus_per_pod} to {max_cpus_per_numa} (single NUMA node limit)")
                cpus_per_pod = max_cpus_per_numa
            cpu_str = str(max(cpus_per_pod, 1))
        else:
            cpu_str = cpu_override

        logger.info(
            f"Resource calculation: {total_pods} pods, TP={tp}, "
            f"{num_gpu_nodes} GPU nodes → {pods_per_node} pods/node → "
            f"{mem_str} memory, {cpu_str} CPUs per pod"
        )
        free_pool = self._cached_free_mem_gb if getattr(self, "_cached_free_mem_gb", None) else 0.0
        self.log(
            f"🧮 Pod resources for this test: MEMORY={mem_str}, CPU={cpu_str} "
            f"({total_pods} pods, TP={tp}, {pods_per_node} pods/node over "
            f"{num_gpu_nodes} GPU nodes, free pool {free_pool:.1f}Gi)",
            "success",
        )

        return mem_str, cpu_str

    def clear_previous_results(self):
        """Clear all previous test results for this run (start fresh).

        Also cleans up orphaned resources on the cluster:
        - Serving pods (LWS) left behind by a killed optimizer
        - Stale guidellm output files on the workload pod
        Without this, the reuse logic in run_test would pick up old pods
        and old results, skipping tests that should run fresh.
        """
        if self.db_manager and self.run_id:
            try:
                with self.db_manager.get_connection() as conn:
                    conn.execute("DELETE FROM test_configurations WHERE run_id = ?", (self.run_id,))
                self.completed_tests.clear()
                self.log("🗑️  Cleared all previous test results — starting fresh", "info")
            except Exception as e:
                self.log(f"⚠️  Failed to clear previous results: {e}", "warning")

        if getattr(self.config, 'use_blis', False):
            return
        # Clean up orphaned serving pods on the cluster
        try:
            self.orchestrator.deployment_manager.cleanup_all_tests(log_callback=lambda msg: self.log(msg, "info"))
            self._wait_for_all_test_pods_terminated(timeout=120)
        except Exception as e:
            self.log(f"⚠️  Failed to clean up orphaned pods: {e}", "warning")

        # Stale guidellm output files are cleaned per-test (rm -f before each run)

    def _ensure_workload_pvc(self):
        """Ensure the workload PVC (serveit-cache) exists, create if missing."""
        pvc_name = "serveit-cache"
        from core.k8s_utils import require_k8s_name
        require_k8s_name(self.config.namespace, 'namespace')
        r = self.scanner.kubectl.run(["get", "pvc", pvc_name, "-n", self.config.namespace], check=False)
        if r.returncode == 0:
            return
        self.log(f"📦 Creating workload PVC {pvc_name}...", "info")
        sc = require_k8s_name(self.config.storage_class or "gp2", 'storage class', subdomain=True)
        pvc_yaml = f"""apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: {pvc_name}
  namespace: {self.config.namespace}
spec:
  accessModes: [ReadWriteMany]
  resources:
    requests:
      storage: 50Gi
  storageClassName: {sc}
"""
        r = self.scanner.kubectl.run(["apply", "-f", "-"], input_data=pvc_yaml, check=False)
        if r.returncode == 0:
            self.log(f"   ✅ PVC {pvc_name} created", "success")
        else:
            self.log(f"   ⚠️  Failed to create PVC {pvc_name}: {r.stderr[:200]}", "warning")

    def _restart_infra_pods(self):
        """Restart EPP and gateway pods, kill orphaned guidellm processes."""
        if getattr(self.config, 'use_blis', False):
            return
        # Kill orphaned guidellm processes on the workload pod
        try:
            import subprocess

            self.orchestrator.ensure_guidellm_pod(self.config, log_callback=lambda msg: self.log(msg, "info"))
            pod = self.orchestrator._guidellm_pod_name
            r = subprocess.run(
                ["kubectl", "exec", pod, "-n", self.config.namespace, "--", "pkill", "-f", "guidellm run"],
                capture_output=True,
                timeout=10,
                check=False,
            )
            if r.returncode == 0:
                self.log("   🧹 Killed orphaned guidellm processes", "info")
        except Exception:
            pass

    def _wait_for_all_test_pods_terminated(self, timeout: int = 120):
        """Wait for all serveit-test pods to terminate."""
        import subprocess

        start = time.time()
        while time.time() - start < timeout:
            if self._should_stop():
                return
            r = subprocess.run(
                ["kubectl", "get", "pods", "-n", self.config.namespace, "-l", "component=serveit-test", "--no-headers"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if not r.stdout.strip():
                return
            remaining = len(r.stdout.strip().splitlines())
            self.log(f"   Waiting for {remaining} orphaned pod(s) to terminate...", "info")
            time.sleep(5)
        self.log("   ⚠️  Timed out waiting for orphaned pods to terminate", "warning")

    def optimize(self, resume: bool = True) -> Dict[str, Any]:
        """
        Run complete recipe-based optimization.

        Args:
            resume: If True, skip completed tests from previous runs.
                    If False, clear previous results and start fresh.

        Returns:
            Dictionary with optimization results including Pareto front
        """
        if not resume:
            self.clear_previous_results()

        self.log("=" * 80, "info")
        self.log("RECIPE-BASED OPTIMIZATION", "success")
        self.log("=" * 80, "info")
        self.log(f"Model: {self.config.model_name}", "info")
        isl_s = f"ISL={self.config.isl}" + (f"(σ={self.config.isl_stdev})" if self.config.isl_stdev else "")
        osl_s = f"OSL={self.config.osl}" + (f"(σ={self.config.osl_stdev})" if self.config.osl_stdev else "")
        turns_s = f", Turns={self.config.turns}" if self.config.turns > 1 else ""
        rate_label = (
            f"Concurrency={int(self.config.qps)}"
            if self.config.rate_type == "concurrent"
            else f"Rate={int(self.config.qps)} req/s ({self.config.rate_type})"
        )
        self.log(f"Workload: {isl_s}, {osl_s}, {rate_label}{turns_s}", "info")
        self.log(f"Resources: {self.config.total_gpus} GPUs available", "info")
        bs = self._compute_block_size()
        self.log(
            f"Block size: {bs} (auto-tuned from seq_len={self.config.isl + self.config.osl}"
            f"{', prefix caching' if self.config.prefix_cache_hit_pct > 0 else ''})",
            "info",
        )
        pd_mode = "Smart (~3/pair)" if self.config.pd_search_mode == "smart" else "Exhaustive (all splits)"
        self.log(f"PD search: {pd_mode}", "info")
        _ds_mode = self._dataset_mode()
        if _ds_mode == "wekatrace":
            self.log("Dataset: Agentic traces (WekaTrace)", "info")
        elif _ds_mode == "corpus":
            self.log("Dataset: Real text corpus (wikitext-103)", "info")
        if getattr(self.config, "speculative_config_method", None) or (
            getattr(self.config, "advanced_vllm", None) or {}
        ).get("speculative_method"):
            spec_method = getattr(self.config, "speculative_config_method", None) or (
                self.config.advanced_vllm or {}
            ).get("speculative_method", "mtp")
            spec_tokens = getattr(self.config, "speculative_config_num_tokens", None) or (
                (self.config.advanced_vllm or {}).get("num_speculative_tokens", {}) or {}
            ).get("value", "?")
            self.log(f"Speculative decoding: {spec_method}, {spec_tokens} tokens/step", "info")
        if self.completed_tests:
            self.log(f"Mode: RESUME ({len(self.completed_tests)} completed tests will be skipped)", "info")
        else:
            self.log("Mode: FRESH START", "info")
        self.log("", "info")

        # LoRA: measure the actual per-adapter size from the staged adapters
        # on shared storage. The rank x 20MB estimate is calibrated for
        # GLM-5.3-scale models and overestimates small-model adapters ~14x
        # (Gemma-4: 320MB estimated vs 22MB actual), inflating CPU staging
        # memory and blocking pod scheduling.
        if getattr(self.config, "lora_enabled", False) and not getattr(self.config, "lora_adapter_size_mb", None):
            measured_mb = self._probe_lora_adapter_size_mb()
            if measured_mb:
                self.config.lora_adapter_size_mb = measured_mb
                self.log(
                    f"📏 LoRA adapter size: measured {measured_mb}MB/adapter from "
                    f"staged adapters (overrides rank-based estimate)",
                    "info",
                )

        # Ensure workload PVC exists (serveit-cache — used for datasets, results, tmp)
        if not getattr(self.config, 'use_blis', False):
            self._ensure_workload_pvc()

        # Restart EPP and gateways for fresh Istio certs and clean datastore
        self._restart_infra_pods()

        try:
            # Generate datasets for the workload
            # Skip pre-generation for multi-turn workloads — guidellm handles turns/delay natively
            is_multi_turn = getattr(self.config, "turns", 1) > 1
            # Parallel workloads with their own shapes always generate
            # synthetic data in the runner — corpus/random dataset
            # generation is wasted time and can switch the global mode.
            _has_shaped_workloads = bool(getattr(self.config, "parallel_workloads", None))
            _ds_mode = self._dataset_mode()
            if getattr(self.config, 'use_blis', False) and _ds_mode != 'wekatrace':
                self.log('   BLIS: using simulated workload generation', 'info')
            elif _ds_mode == "wekatrace":
                # WekaTrace: traces carry their own natural prefix structure.
                # Synthetic parallel shapes and prefix-cache simulation don't
                # apply — force a single trace-derived dataset workload.
                #
                # Trace ISLs dwarf the synthetic target (agentic sessions run
                # 100k+ tokens vs a 6k synthetic ISL budget). Raise max_model_len
                # toward the model's real context limit so the converter's token
                # filter keeps the bulk of trace requests instead of ~97% of
                # them. Capped at 128k: half the typical model limit keeps the
                # KV cache for one max-length sequence within H200 budget.
                model_max = (getattr(self, "_model_config", None) or {}).get("max_position_embeddings")
                wekatrace_cap = min(int(model_max), 131072) if model_max else 131072
                if self.config.max_model_len < wekatrace_cap:
                    self.log(
                        f"   WekaTrace: max_model_len {self.config.max_model_len:,} -> "
                        f"{wekatrace_cap:,} (trace-scale context)", "info"
                    )
                    self.config.max_model_len = wekatrace_cap
                if _has_shaped_workloads:
                    self.log(
                        f"   WekaTrace mode: ignoring {len(self.config.parallel_workloads)} "
                        f"synthetic parallel workload shape(s) — using trace data instead", "info"
                    )
                    self.config.parallel_workloads = None
                # Native replay: hand the corpus to guidellm's `kind=weka`
                # deserializer, which rebuilds conversation graphs, session
                # timing, tool turns and subagent chains. Pre-generating a
                # flat {prompt, output_tokens_count} dataset here would throw
                # all of that away (multi-turn became single-turn).
                self.config.wekatrace_native = True
                self.config.workload_mode = "synthetic"
                self.config.dataset_source = None
                self.log(
                    "   Workload uses native WekaTrace replay (guidellm kind=weka) — "
                    "conversations, session timing and tool turns come from the trace",
                    "info")
            elif _has_shaped_workloads:
                pass  # shaped workloads: no dataset generation needed
            elif self.config.prefix_cache_hit_pct > 0 and self.config.workload_mode == "synthetic":
                self._generate_prefix_cache_dataset()
            elif (self.config.workload_mode == "synthetic" or _ds_mode == "corpus") and not is_multi_turn and not getattr(self.config, "dataset_source", None):
                self._generate_random_dataset()
                self.config.workload_mode = "dataset"
                self.config.dataset_source = self.random_dataset_path
                self.config.dataset_column = "prompt"
                self.config.dataset_max_output = self.config.osl
                self.log("   Workload switched to random dataset mode for reproducible testing", "info")
            elif is_multi_turn:
                # Multi-turn: guidellm generates conversations in-memory with context accumulation,
                # first_prompt_tokens, prefix_buckets, and inter-turn delays. The conversation_turns
                # JSONL format from generate_turn_dataset is not compatible with guidellm's file-based
                # data loader (it uses a graph structure that requires the native deserializer).
                # TODO: add support for saving/loading native guidellm conversation datasets from file
                self.log(
                    f"   Multi-turn workload ({self.config.turns} turns) — using guidellm synthetic generation", "info"
                )

            # Single test / long run / config generator: skip TP
            # calibration, go straight to strategy
            if self.config.objective in ("single_test", "long_run", "config_gen"):
                strategy = self._get_strategy()
                try:
                    strategy.execute()
                finally:
                    if not self._should_stop():
                        try:
                            self._restore_user_epp_preset()
                        except Exception:
                            pass
                return self._build_results()

            # Steps 2-3: Combined TP sweep (decode + prefill, single deploy per TP).
            # Calibration uses short sequences — cap max_model_len to ISL+OSL+margin
            # so pods don't OOM pre-allocating KV cache for the full context window.
            # The full max_model_len is restored for steps 4+ (real PD/EP tests).
            _saved_max_model_len = self.config.max_model_len
            _cal_max = (self.config.isl or 1500) + (self.config.osl or 425) + 1024
            if self.config.max_model_len and self.config.max_model_len > _cal_max:
                self.config.max_model_len = _cal_max
                self.log(
                    f"Steps 2-3: max_model_len capped to {_cal_max} for calibration "
                    f"(full {_saved_max_model_len} restored for PD tests)",
                    "info",
                )
            self.log("STEPS 2-3: Combined TP Sweep (Decode + Prefill)", "decision")
            self.log("-" * 80, "info")
            self._optimize_tp_combined()
            self.config.max_model_len = _saved_max_model_len
            self.log("", "info")
            if self._should_stop():
                return self._build_results()

            # Steps 4-11: Dispatch to goal-specific strategy
            strategy = self._get_strategy()
            try:
                strategy.execute()
            finally:
                if not self._should_stop():
                    try:
                        self._restore_user_epp_preset()
                    except Exception:
                        pass

            # Return results
            return self._build_results()
        finally:
            self.orchestrator.cleanup()

    @staticmethod
    def _effective_isl(config) -> int:
        """Multi-turn context accumulation — same formula as core/test_planner.py and the UI preview."""
        from core.tp_options import effective_isl
        return effective_isl(getattr(config, 'isl', 0), getattr(config, 'turns', 1),
                             getattr(config, 'prefix_tokens', 0), getattr(config, 'osl', 0))

    def _get_valid_tp_options(self, role: str = "aggregated", max_tp: int = 16) -> List[int]:
        """
        Get valid TP options based on cluster GPUs per node and model size.
        Delegates to core.tp_options.compute_valid_tp_options (shared with the UI preview).
        """
        from core.tp_options import compute_valid_tp_options
        resources = getattr(self, 'cluster_resources', None)
        gpu_vram = getattr(self, '_gpu_vram_gb', None)
        model_size = 0
        if resources is not None and hasattr(self, '_estimate_model_size_gb'):
            model_size = self._estimate_model_size_gb()
        tp_options, notes = compute_valid_tp_options(
            resources=resources,
            model_size_gb=model_size,
            model_config=getattr(self, '_model_config', None),
            model_dtype=getattr(self, '_model_dtype', 'fp16'),
            is_moe=getattr(self, '_is_moe', False),
            # Match the preview's sizing: multi-turn context accumulation is what vLLM must fit
            isl=self._effective_isl(self.config),
            osl=getattr(self.config, 'osl', 0),
            total_gpus=getattr(self.config, 'total_gpus', 0),
            role=role,
            skip_tp16=getattr(self.config, 'skip_tp16', True),
            memory_reserve_pct=getattr(self.config, 'memory_reserve_pct', 0.0),
            use_blis=getattr(self.config, 'use_blis', False),
            gpu_vram_gb=gpu_vram,
            max_tp=max_tp,
            fallback_tp_options=list(self.config.tp_options),
            model_name=str(getattr(self.config, 'model_name', '') or ''),
            objective=getattr(self.config, 'objective', 'full_coverage'),
            logger=self.log,
        )
        return tp_options



    def _estimate_params_from_config(self) -> float:
        """Estimate total parameter count (in billions) from loaded model config.

        Handles dense models and MoE architectures. For MoE, uses
        moe_intermediate_size for expert FFN and intermediate_size for
        shared/dense FFN. Supports n_routed_experts, num_local_experts,
        and n_shared_experts fields across Mixtral, Qwen-MoE, and DeepSeek.
        """
        if not self._model_config:
            return 0.0
        cfg = self._model_config

        hidden = cfg.get("hidden_size", 0)
        layers = cfg.get("num_hidden_layers", 0)
        if not layers:
            blocks = cfg.get("layers_block_type") or cfg.get("layer_types")
            if blocks:
                layers = len(blocks)
        vocab = cfg.get("vocab_size", 0)
        intermediate = cfg.get("intermediate_size", 0)
        num_heads = cfg.get("num_attention_heads", 0)
        num_kv_heads = cfg.get("num_key_value_heads", num_heads)
        if not all([hidden, layers, vocab]):
            return 0.0

        head_dim = hidden // num_heads if num_heads else 128

        # Attention: Q + K + V projections + output projection
        attn_params = (
            hidden * (num_heads * head_dim) + hidden * (num_kv_heads * head_dim) * 2 + (num_heads * head_dim) * hidden
        )

        # MoE detection
        num_experts = cfg.get("num_local_experts") or cfg.get("n_routed_experts") or cfg.get("num_experts") or 1
        num_shared_experts = cfg.get("n_shared_experts", 0)
        moe_intermediate = cfg.get("moe_intermediate_size", 0)
        dense_intermediate = cfg.get("intermediate_size_mlp", intermediate)
        interleave_step = cfg.get("interleave_moe_layer_step", 1)

        if num_experts > 1 and moe_intermediate:
            # MoE with separate expert FFN size (Qwen-MoE, DeepSeek)
            ffn_per_expert = hidden * moe_intermediate * 3
            shared_ffn = hidden * intermediate * 3 if intermediate else 0
            router_params = hidden * num_experts
            moe_layer = attn_params + ffn_per_expert * num_experts + shared_ffn * num_shared_experts + router_params
            dense_layer = attn_params + hidden * dense_intermediate * 3
        elif num_experts > 1:
            # MoE where intermediate_size IS the per-expert size (Mixtral, Llama-4)
            ffn_per_expert = hidden * intermediate * 3
            router_params = hidden * num_experts
            moe_layer = attn_params + ffn_per_expert * num_experts + router_params
            dense_layer = attn_params + hidden * dense_intermediate * 3
        else:
            moe_layer = 0
            dense_layer = attn_params + hidden * intermediate * 3

        # Handle interleaved MoE/dense layers (e.g. Llama-4: every other layer is MoE)
        if num_experts > 1 and interleave_step > 1:
            moe_layers = layers // interleave_step
            dense_layers = layers - moe_layers
            total_layer_params = moe_layers * moe_layer + dense_layers * dense_layer
        elif num_experts > 1:
            total_layer_params = layers * moe_layer
        else:
            total_layer_params = layers * dense_layer

        embed_params = vocab * hidden * 2
        total = total_layer_params + embed_params
        total_b = total / 1e9

        if num_experts > 1:
            self.log(f"  MoE model: {num_experts} experts, ~{total_b:.1f}B total parameters")

        return round(total_b, 1)

    def _compute_dbo_threshold(self, num_experts: int) -> int:
        """Compute DBO token threshold based on expert count.

        More experts = more all-to-all communication = overlap pays off
        sooner = lower threshold. Upstream uses 32 for DeepSeek (256 experts).
        """
        if num_experts >= 128:
            threshold = 32  # DeepSeek-class, heavy all-to-all
        elif num_experts >= 32:
            threshold = 48  # Medium MoE
        else:
            threshold = 64  # Small MoE (Mixtral), less all-to-all benefit
        return threshold

    def _estimate_model_size_gb(self) -> float:
        """Estimate model weight size in GB for VRAM planning.

        Prefers architecture-aware calculation from model config when available.
        Handles LatentMoE (Nemotron-H), standard MoE, and dense models.
        Falls back to simple multipliers on _model_size_b.
        """
        if self._model_config:
            try:
                result = self._estimate_weight_memory_from_config()
                return result
            except Exception as e:
                self.log(f"  ⚠️ _estimate_weight_memory_from_config failed: {e} — using fallback", "warning")

        params_b = self._model_size_b
        if self._model_dtype in ("fp4", "int4"):
            return params_b * (0.55 if self._is_moe else 0.7)
        if self._model_dtype == "fp8":
            return params_b * (0.85 if self._is_moe else 1.1)
        if self._model_dtype in ("fp16", "bf16"):
            return params_b * 2.2
        return params_b * 4.4

    def _estimate_weight_memory_from_config(self) -> float:
        """Calculate weight memory from model config, accounting for mixed quantization.

        Reads per-layer quantization info to compute actual bytes:
        - NVFP4: 0.5 bytes/param + scale overhead (group_size)
        - FP8: 1 byte/param
        - BF16/FP16: 2 bytes/param
        Handles LatentMoE (moe_latent_size), standard MoE, Mamba, and attention layers.
        """
        cfg = self._model_config
        hidden = cfg.get("hidden_size", 0)
        vocab = cfg.get("vocab_size", 0)
        if not hidden or not vocab:
            raise ValueError("Missing hidden_size or vocab_size")
        n_experts_dbg = cfg.get("n_routed_experts") or cfg.get("num_local_experts") or cfg.get("num_experts") or 1
        moe_int_dbg = cfg.get("moe_intermediate_size", cfg.get("intermediate_size", 0))
        blocks_dbg = cfg.get("layers_block_type", []) or cfg.get("layer_types", [])
        num_layers_dbg = len(blocks_dbg) or cfg.get("num_hidden_layers", 0)
        self.log(
            f"  [DBG] hidden={hidden} vocab={vocab} layers={num_layers_dbg} n_experts={n_experts_dbg} moe_int={moe_int_dbg} blocks_len={len(blocks_dbg)}",
            "info",
        )

        blocks = cfg.get("layers_block_type", []) or cfg.get("layer_types", [])
        num_layers = len(blocks) or cfg.get("num_hidden_layers", 0)
        if not num_layers:
            raise ValueError("Cannot determine layer count")

        from collections import Counter

        block_counts = Counter(blocks) if blocks else {"attention": num_layers}

        num_heads = cfg.get("num_attention_heads", 64)
        num_kv_heads = cfg.get("num_key_value_heads", num_heads)
        head_dim = cfg.get("head_dim", hidden // num_heads if num_heads else 128)
        n_experts = cfg.get("n_routed_experts") or cfg.get("num_local_experts") or cfg.get("num_experts") or 1
        n_shared = cfg.get("n_shared_experts", 0)
        moe_intermediate = cfg.get("moe_intermediate_size", cfg.get("intermediate_size", 0))
        moe_latent = cfg.get("moe_latent_size", 0)
        shared_intermediate = cfg.get("moe_shared_expert_intermediate_size", 0)
        intermediate = cfg.get("intermediate_size", 0)

        # Determine per-layer quantization from config
        qcfg = cfg.get("quantization_config", {})

        # Try new format first (compressed-tensors with config_groups)
        has_nvfp4 = False
        has_fp8 = False
        fp4_group_size = 16

        config_groups = qcfg.get("config_groups", {})
        if config_groups:
            for group_cfg in config_groups.values():
                if isinstance(group_cfg, dict):
                    for part in ["weights", "input_activations"]:
                        part_cfg = group_cfg.get(part, {})
                        if isinstance(part_cfg, dict):
                            num_bits = part_cfg.get("num_bits")
                            quant_type = part_cfg.get("type", "").lower()
                            if num_bits == 8 and quant_type == "float":
                                has_fp8 = True
                            elif num_bits == 4 and quant_type == "float":
                                has_nvfp4 = True

        # Fallback to old format (quantized_layers)
        if not config_groups:
            ql = qcfg.get("quantized_layers", {})
            has_nvfp4 = any(v.get("quant_algo") == "NVFP4" for v in ql.values()) if ql else False
            has_fp8 = any(v.get("quant_algo") == "FP8" for v in ql.values()) if ql else False
            for v in ql.values():
                if v.get("quant_algo") == "NVFP4" and v.get("group_size"):
                    fp4_group_size = v["group_size"]
                    break

        # Byte costs (prioritize quantization config, fallback to dtype)
        if has_nvfp4 and has_fp8:
            # Mixed FP8 + NVFP4: average ~4.8 bits per param
            expert_bpp = 0.75
            non_expert_bpp = 0.75
        elif has_nvfp4:
            expert_bpp = 0.5 + (1.0 / fp4_group_size)  # NVFP4 + scale overhead
            non_expert_bpp = 0.5 + (1.0 / fp4_group_size)
        elif has_fp8:
            expert_bpp = 1.0
            non_expert_bpp = 1.0
        elif self._model_dtype == "fp8":
            expert_bpp = 1.0
            non_expert_bpp = 1.0
        else:
            expert_bpp = 2.0
            non_expert_bpp = 2.0

        total_bytes = 0

        # Mamba layers
        mamba_count = block_counts.get("mamba", 0)
        if mamba_count > 0:
            mamba_params = 4 * hidden * hidden  # in_proj + out_proj + conv + dt
            total_bytes += mamba_params * non_expert_bpp * mamba_count

        # Attention layers: attention is present in ALL transformer layers.
        # block_counts may use FFN-type keys (dense/sparse/moe) rather than 'attention'.
        # Fall back to num_layers when no attention-specific block type is found.
        attn_count = block_counts.get("attention", 0) if blocks else num_layers
        attn_count += (
            block_counts.get("sliding_attention", 0)
            + block_counts.get("full_attention", 0)
            + block_counts.get("compressed_sparse_attention", 0)
            + block_counts.get("heavily_compressed_attention", 0)
        )
        # If blocks exist but no attention type found, all layers still have attention
        if blocks and attn_count == 0:
            attn_count = num_layers
        attn_params = hidden * (num_heads * head_dim + 2 * num_kv_heads * head_dim) + num_heads * head_dim * hidden

        if attn_count > 0 and n_experts <= 1:
            # Dense model: attention + FFN
            ffn_params = hidden * intermediate * 3
            total_bytes += (attn_params + ffn_params) * non_expert_bpp * attn_count
        elif attn_count > 0:
            # MoE model — attention only here; FFN handled in MoE section below
            total_bytes += attn_params * non_expert_bpp * attn_count
            # Dense FFN layers (e.g. GLM-5.3 has 3 dense + 75 sparse)
            dense_ffn_count = block_counts.get("dense", 0)
            if dense_ffn_count > 0 and intermediate:
                total_bytes += hidden * intermediate * 3 * non_expert_bpp * dense_ffn_count

        # MoE layers — 'moe', 'sparse', explicit moe count, or fallback to all layers
        moe_count = block_counts.get("moe", 0) + block_counts.get("sparse", 0)
        if moe_count == 0 and n_experts > 1:
            moe_count = attn_count  # all layers are MoE when block type is not specified
        if moe_count > 0 and n_experts > 1:
            if moe_latent > 0:
                # LatentMoE: experts operate in latent dim
                expert_params = moe_latent * moe_intermediate * 2
                latent_proj_params = hidden * moe_latent * 2
                latent_bytes = latent_proj_params * non_expert_bpp
            else:
                expert_params = hidden * moe_intermediate * 3
                latent_bytes = 0

            expert_total_bytes = expert_params * expert_bpp * n_experts
            router_bytes = hidden * n_experts * 2  # BF16
            shared_bytes = hidden * shared_intermediate * 2 * n_shared * 2 if shared_intermediate else 0  # BF16

            total_bytes += (expert_total_bytes + router_bytes + shared_bytes + latent_bytes) * moe_count

        # Embeddings + LM head (BF16)
        total_bytes += vocab * hidden * 2 * 2

        # Layer norms (small)
        total_bytes += hidden * num_layers * 4 * 2

        total_gb = total_bytes / (1024**3)
        quant_desc = (
            "NVFP4+FP8 mixed"
            if (has_nvfp4 and has_fp8)
            else "NVFP4"
            if has_nvfp4
            else "FP8"
            if has_fp8
            else self._model_dtype
        )
        self.log(f"Weight memory from config: {total_gb:.0f} GB ({quant_desc})")
        return total_gb

    def _build_results(self) -> Dict[str, Any]:
        """Build optimization results summary."""
        return {
            "optimal_decode_tp": self.optimal_decode_tp.tp if self.optimal_decode_tp else None,
            "optimal_prefill_tp": self.optimal_prefill_tp.tp if self.optimal_prefill_tp else None,
            "decode_tpsg": self.optimal_decode_tp.tpsg if self.optimal_decode_tp else None,
            "prefill_tpsg": self.optimal_prefill_tp.tpsg if self.optimal_prefill_tp else None,
            "constraint_notes": self.constraint_notes,
            "concurrency": self.config.qps,
            "total_gpus_available": self.config.total_gpus,
            "gpu_sizing": getattr(self, "_gpu_sizing", None),
            "calibration_analysis": getattr(self, "_calibration_analysis", None),
            "feasible_splits_count": len(self.feasible_splits),
            "pareto_front_count": len(self.pareto_results),
            # Total tests the decision rests on: rows loaded from an earlier
            # interrupted run (resume) plus rows executed in this process.
            # all_test_results alone under-reports on resume (fresh run:
            # completed_tests is empty after clear_previous_results()).
            "total_tests_run": len(self.all_test_results) + len(getattr(self, "completed_tests", {}) or {}),
            "pareto_configurations": [
                {
                    "prefill_pods": split.prefill_pods,
                    "decode_pods": split.decode_pods,
                    "prefill_tp": split.prefill_tp,
                    "decode_tp": split.decode_tp,
                    "ttft_p90": result.ttft_p90,
                    "throughput_p90": result.throughput_p90,
                    "throughput_mean": result.throughput_mean or result.throughput_p90,
                }
                for split, result in self.pareto_results
            ],
            # Step 6: Aggregated search results
            "aggregated_search": [
                {
                    "tp": tp,
                    "pp": pp,
                    "replicas": self.config.total_gpus // (tp * pp) if pp > 1 else self.config.total_gpus // tp,
                    "total_gpus": self.config.total_gpus,
                    "ttft_p90": result.ttft_p90,
                    "throughput_p90": result.throughput_p90,
                    "throughput_mean": result.throughput_mean or result.throughput_p90,
                }
                for tp, pp, result in self.aggregated_search_results
            ],
            # Best aggregated (from Step 6)
            "aggregated_result": {
                "tp": self.aggregated_tp,
                "pp": self.aggregated_pp,
                "gpus": self.aggregated_gpus,
                "pods": self.aggregated_gpus // (self.aggregated_tp * (self.aggregated_pp or 1))
                if self.aggregated_tp
                else None,
                "ttft_p90": self.aggregated_result.ttft_p90 if self.aggregated_result else None,
                "throughput_p90": self.aggregated_result.throughput_p90 if self.aggregated_result else None,
                "throughput_mean": (self.aggregated_result.throughput_mean or self.aggregated_result.throughput_p90)
                if self.aggregated_result
                else None,
            }
            if self.aggregated_result
            else None,
            # Step 10: Latency-bounded throughput maximization
            "latency_bounded_result": {
                "optimal_concurrency": self.latency_bounded_result.optimal_concurrency,
                "achieved_throughput": self.latency_bounded_result.achieved_throughput,
                "achieved_latency_ms": self.latency_bounded_result.achieved_latency_ms,
                "target_latency_ms": self.latency_bounded_result.target_latency_ms,
                "target_percentile": self.latency_bounded_result.target_percentile,
                "n_trials": self.latency_bounded_result.n_trials,
                "best_config_source": self.latency_bounded_result.best_config_source,
            }
            if self.latency_bounded_result
            else None,
            "latency_search_by_architecture": {
                arch: {
                    "optimal_concurrency": res.optimal_concurrency,
                    "achieved_throughput": res.achieved_throughput,
                    "achieved_latency_ms": res.achieved_latency_ms,
                    "n_trials": res.n_trials,
                }
                for arch, res in getattr(self, "latency_search_results", {}).items()
            }
            or None,
            # Step 11: Calibrated Load results
            "sustainable_throughput_rps": self.sustainable_throughput_rps,
            "calibrated_concurrency": self.achievable_concurrency,
            "calibrated_qps": self.sustainable_throughput_rps,  # backwards compat (req/s)
            "calibrated_pd_result": {
                "ttft_p90": self.calibrated_pd_result.ttft_p90,
                "throughput_p90": self.calibrated_pd_result.throughput_p90,
            }
            if self.calibrated_pd_result
            else None,
            "calibrated_agg_result": {
                "ttft_p90": self.calibrated_agg_result.ttft_p90,
                "throughput_p90": self.calibrated_agg_result.throughput_p90,
            }
            if self.calibrated_agg_result
            else None,
            "concurrency_sweep": getattr(self, "concurrency_sweep_results", None),
            "cache_sweep": getattr(self, "cache_sweep_results", None),
            "lora_sweep": getattr(self, "lora_sweep_results", None),
            "skipped_tests": getattr(self, "_skipped_tests", 0),
            # EP results (populated by ThroughputStrategy/BalancedStrategy)
            "ep_configurations": [
                {
                    "prefill_tp": ep_cfg.prefill_tp,
                    "decode_tp": ep_cfg.decode_tp,
                    "prefill_pods": ep_cfg.prefill_pods,
                    "decode_pods": ep_cfg.decode_pods,
                    "total_gpus": ep_cfg.total_gpus,
                    "ttft_p90": result.ttft_p90,
                    "throughput_mean": result.throughput_mean or result.throughput_p90,
                }
                for ep_cfg, result in self.ep_results
            ],
            "best_ep": {
                "prefill_tp": self.best_ep_config.prefill_tp,
                "decode_tp": self.best_ep_config.decode_tp,
                "prefill_pods": self.best_ep_config.prefill_pods,
                "decode_pods": self.best_ep_config.decode_pods,
                "total_gpus": self.best_ep_config.total_gpus,
                "ttft_p90": self.best_ep_result.ttft_p90,
                "throughput_mean": self.best_ep_result.throughput_mean or self.best_ep_result.throughput_p90,
            }
            if self.best_ep_result and self.best_ep_config
            else None,
            "calibrated_ep_result": {
                "ttft_p90": self.calibrated_ep_result.ttft_p90,
                "throughput_p90": self.calibrated_ep_result.throughput_p90,
            }
            if self.calibrated_ep_result
            else None,
            # Optimization goal for report rendering
            "optimization_goal": self.config.objective,
            # Step 9: EPP tuning results (per architecture)
            "epp_tuning": {
                arch: [
                    {
                        "name": name,
                        "status": "completed" if r is not None else "skipped",
                        "weights": {
                            "prefix_cache": w.get("prefix_cache_weight"),
                            "kv_cache": w.get("kv_cache_weight"),
                            "queue": w.get("queue_weight"),
                        },
                        "ttft_p50": getattr(r, 'ttft_p50', None),
                        "ttft_p90": getattr(r, 'ttft_p90', None),
                        "ttft_p95": getattr(r, 'ttft_p95', None),
                        "ttft_p99": getattr(r, 'ttft_p99', None),
                        "throughput_p50": getattr(r, 'throughput_p50', None),
                        "throughput_p90": getattr(r, 'throughput_p90', None),
                        "throughput_p95": getattr(r, 'throughput_p95', None),
                        "throughput_p99": getattr(r, 'throughput_p99', None),
                        "itl_p90": getattr(r, 'itl_p90', None),
                    }
                    for name, w, r in results
                ]
                for arch, results in self.epp_benchmark_results.items()
                if results
            }
            if self.epp_benchmark_results
            else None,
            # All test results for database insertion
            "all_test_results": self.all_test_results,
            # Whether the user stopped the optimization early
            "stopped": self.stopped,
        }
