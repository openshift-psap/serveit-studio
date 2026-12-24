# Engine options for `serveit.recipe-request` (`engine:` block)

ServeIt accepts an `engine:` object inside `recipe:` with exactly these keys.
The list is generated from `core/engine_options.py` — the single source of
truth shared with the UI (Advanced vLLM settings), the API
(`GET /api/engine-options`), the MCP tools (`list_engine_options`), and the
recipe validator. Adding a new option there registers it everywhere.

Counts: 67 options across 10 categories.

Semantics:

- Scalar values are applied as explicit overrides (`mode: custom` semantics).
- A `{"mode": ..., "value": ...}` object is passed through unchanged
  (e.g. `{"mode": "auto"}`, `{"mode": "off"}`).
- Toggles accept booleans (`true` → `on`).
- `engine.raw_flags` (string or list of strings) appends flags verbatim to the
  container command — ServeIt does not validate these.
- `engine.simulator`: `aisim`|`blis`|`real` selects simulated vs real execution.
- Unknown keys are reported in `warnings` and ignored; known keys with the
  wrong type are rejected with HTTP 400.

Hyphenated spellings are accepted and normalized (e.g. `max-model-len` ==
`max_model_len`).

| Key | Kind | Type | Category | Default mode | Description |
|---|---|---|---|---|---|
| `decode_attention_config` | value | json | Attention Config | auto | JSON attention backend config for decode pods. |
| `prefill_attention_config` | value | json | Attention Config | auto | JSON attention backend config for prefill pods (e.g. HiSparse sparse MLA). |
| `context_parallel_entries` | list | cp-entries | Context Parallelism | custom | Editable CP flags: [{"flag": "--prefill-context-parallel-size", "value": 8\|null}] where null = auto (TP × within pod). |
| `context_parallel_size` | value | int | Context Parallelism | auto | Split long sequences across GPUs (general CP size). |
| `decode_context_parallel_size` | value | int | Context Parallelism | auto | Decode Context Parallel size. Recommended for 1M-context serving. |
| `prefill_context_parallel_size` | value | int | Context Parallelism | auto | Prefill Context Parallel size. Recommended for 1M-context serving. |
| `block_size` | value | int | Core Engine | auto | Tokens per KV-cache block. Larger blocks cut management overhead and improve NIXL KV-transfer efficiency in P/D. Auto = next power of 2 of sqrt(ISL+OSL); minimum 128 for P/D. |
| `dtype` | value | str | Core Engine | default | Precision for model weights. Default = vLLM detects from model config. |
| `gpu_memory_utilization` | value | float | Core Engine | auto | Fraction of GPU memory the engine may use (0.0-0.99). Higher = more KV cache, less spike headroom. Auto = calculated from model size and GPU VRAM. |
| `kv_cache_dtype` | value | str | Core Engine | default | Precision for KV cache. FP8 halves cache memory, fitting more concurrent users. Default = vLLM default (model dtype). |
| `max_model_len` | value | int | Core Engine | auto | Max total text length (input + output) per request. Larger values reserve more KV cache memory. Auto = ServeIt-calculated from ISL + OSL. |
| `max_num_batched_tokens` | value | int | Core Engine | auto | Max tokens per forward pass. Larger batches improve throughput at the cost of memory. Auto = calculated to match your workload. |
| `max_num_seqs` | value | int | Core Engine | auto | Max requests processed simultaneously. Too high OOMs; too low wastes capacity. Auto = calculated from your concurrency and GPU count. |
| `model_loader_extra_config` | value | json | Core Engine | auto | JSON loader config, e.g. {"enable_multithread_load": true, "num_threads": 96} for fast loads of large models. Default = vLLM default. |
| `pipeline_parallel_size` | value | int | Core Engine | default | Split the model across GPU groups in sequence. Only when the model is too large for TP alone. Default = 1 (disabled). |
| `cpu_offload_gb` | value | int | Memory & Offloading | off | CPU memory (GB) for KV cache offloading via OffloadingConnector. Extends prefix cache beyond GPU HBM. PD mode only. |
| `disk_offload_kv` | value | json | Memory & Offloading | off | Offload KV cache to local NVMe. {"enabled": bool, "read_threads": int, "write_threads": int}. Shared per node; needs local-disk storage. |
| `shm_size_gb` | value | int | Memory & Offloading | auto | /dev/shm size in GiB. Must cover cpu_offload_gb + overhead when CPU offloading. Auto = 1 GiB per TP rank (min 2); cpu_offload_gb + 210 when offload on. |
| `weight_cpu_offload_gb` | value | int | Memory & Offloading | off | Offload model weights from GPU to CPU RAM (--cpu-offload-gb). Frees HBM for KV cache at lower inference speed. |
| `all2all_backend` | value | str | MoE & Expert Parallelism | auto | Communication backend for MoE expert-parallel all-to-all. High throughput for prefill, low latency for decode. Only applies to MoE/EP. |
| `dbo_decode_token_threshold` | value | int | MoE & Expert Parallelism | auto | Minimum tokens to trigger Dual Batch Overlap on decode. Lower = more aggressive overlap. Applies when DBO is enabled. |
| `dbo_prefill_token_threshold` | value | int | MoE & Expert Parallelism | auto | Minimum tokens to trigger Dual Batch Overlap on prefill. Lower = more aggressive overlap. Applies when DBO is enabled. |
| `decode_all2all_backend` | value | str | MoE & Expert Parallelism | auto | Per-role override: all2all backend for decode pods only. |
| `moe_backend` | value | str | MoE & Expert Parallelism | auto | Computation backend for MoE expert layers. deep_gemm = optimized kernels for block-sparse experts. Only applies to MoE models. |
| `prefill_all2all_backend` | value | str | MoE & Expert Parallelism | auto | Per-role override: all2all backend for prefill pods only. |
| `decode_compilation_config` | value | json | Per-Role Overrides | off | Per-role (decode): compilation config, e.g. {"cudagraph_mode": "FULL_AND_PIECEWISE"}. |
| `decode_gpu_memory_utilization` | value | float | Per-Role Overrides | auto | Per-role: GPU memory utilization on decode pods (e.g. 0.95). |
| `decode_max_num_batched_tokens` | value | int | Per-Role Overrides | auto | Per-role: max tokens per forward pass on decode pods (e.g. 128). |
| `decode_max_num_seqs` | value | int | Per-Role Overrides | auto | Per-role: max concurrent requests on decode pods. |
| `prefill_gpu_memory_utilization` | value | float | Per-Role Overrides | auto | Per-role: GPU memory utilization on prefill pods (e.g. 0.90). |
| `prefill_kernel_config` | value | json | Per-Role Overrides | off | Per-role (prefill): kernel config, e.g. {"enable_flashinfer_autotune": false}. |
| `prefill_kv_cache_memory_bytes` | value | int | Per-Role Overrides | off | Per-role: fixed KV cache size on prefill pods (bytes, e.g. 15032385536). Not auto-tuned — set explicitly or leave off. |
| `prefill_max_num_batched_tokens` | value | int | Per-Role Overrides | auto | Per-role: max tokens per forward pass on prefill pods (e.g. 4096). |
| `prefill_max_num_seqs` | value | int | Per-Role Overrides | auto | Per-role: max concurrent requests on prefill pods. |
| `headroom` | internal | float | ServeIt Sizing | auto | Safety margin for sustainable throughput (divisor on cluster max throughput). Auto = 1.3. |
| `memory_reserve_pct` | internal | float | ServeIt Sizing | auto | Extra GPU memory reserve as safety margin when calculating minimum TP. Auto = 0%. |
| `node_nfs_pvcs` | internal | nfs-pvcs | ServeIt Sizing | auto | Explicit per-node NFS PVCs (list of {suffix, pvc_name}). Skips auto-discovery; use when nfs-<suffix> storage classes are absent but per-node PVCs already exist. |
| `per_node_storage` | internal | bool | ServeIt Sizing | auto | Per-node NFS model cache: create one PVC per GPU node (model-cache-<node-suffix>) and symlink it into pods instead of a single shared PVC. The model is downloaded once per node. Pass an nfs storage_class to choose the class; without one ServeIt auto-detects nfs-<suffix> classes. |
| `skip_asymmetric_mla_tp` | internal | bool | ServeIt Sizing | auto | Skip asymmetric P/D TP pairs for MLA models (upstream vLLM crashes on first KV transfer). Set true to skip such pairs. |
| `warmup_duration_s` | internal | float | ServeIt Sizing | auto | Warmup horizon in seconds. Clamped to [0, test_duration - 5]. Default when unset: min(60, test_duration - 30) for synthetic workloads, 0 for dataset/weka-replay. Explicit 0 disables. Real GPU benchmarks only; ignored by BLIS. |
| `warmup_enabled` | internal | bool | ServeIt Sizing | auto | GuideLLM warmup phase (default on). Warmup requests run before the measurement window and are excluded from the reported metric percentiles. Set false to disable warmup entirely. Real GPU benchmarks only; ignored by BLIS. |
| `chat_template_content_format` | value | str | Serving & App Integration | default | How chat message content is formatted before templating. Some models (GLM) require 'string'. |
| `http_timeout_keep_alive` | value | int | Serving & App Integration | default | HTTP keep-alive timeout (seconds). Raise for long agentic requests that idle between tool calls. |
| `override_generation_config` | value | json | Serving & App Integration | off | JSON overriding model generation params (temperature, top_p, ...). Disabled by default. |
| `prefix_cache_retention` | value | int | Serving & App Integration | default | Prefix cache retention interval (VLLM_PREFIX_CACHE_RETENTION_INTERVAL). Set 0 for Mamba-hybrid models. |
| `reasoning_parser` | value | str | Serving & App Integration | off | Parser for chain-of-thought extraction. Required for reasoning models (DeepSeek-R1, Qwen3). |
| `ssm_conv_state_layout` | value | str | Serving & App Integration | default | SSM convolution state layout (VLLM_SSM_CONV_STATE_LAYOUT). Required for Mamba-hybrid models. |
| `tool_call_parser` | value | str | Serving & App Integration | off | How the engine parses tool calls in the output. Only needed for tool calling. |
| `num_speculative_tokens` | value | int | Speculative Decoding | auto | Number of speculative tokens per step for the main model. |
| `prefill_speculative_num_tokens` | value | int | Speculative Decoding | auto | Per-role override: speculative tokens for prefill pods. |
| `speculative_extra_config` | list | kv-entries | Speculative Decoding | custom | Extra speculative-config key/value pairs: [{"key": "...", "value": ...}]. |
| `speculative_method` | value | str | Speculative Decoding | auto | Speculative decoding method (set by preset dropdown or custom). |
| `speculative_model` | value | str | Speculative Decoding | auto | Draft model for speculative decoding (HF path), or MTP when the target has built-in MTP. |
| `decode_enable_scale_out` | toggle | bool | Toggle Flags | auto | Scale-out flags on decode pods (usually off). |
| `disable_custom_all_reduce` | toggle | bool | Toggle Flags | auto | Turn off optimized GPU-to-GPU communication. Only if you see NCCL errors. Auto = vLLM default (off). |
| `disable_log_requests` | toggle | bool | Toggle Flags | auto | Stop logging individual request/response details. Auto = on (less log volume). |
| `enable_auto_tool_choice` | toggle | bool | Toggle Flags | auto | Engine decides when to invoke tools/functions. Only for tool-calling apps. |
| `enable_bidirectional_kv` | toggle | bool | Toggle Flags | auto | Bidirectional KV transfer in NixlConnector. Required for Mamba-hybrid and multi-turn P/D. |
| `enable_dbo` | toggle | bool | Toggle Flags | auto | Dual Batch Overlap — overlap MoE all-to-all with compute. Only for EP models. |
| `enable_eplb` | toggle | bool | Toggle Flags | auto | Expert-Parallel Load Balancing — replicate hot experts (~2GB each). Only for EP models. |
| `enable_expert_parallel` | toggle | bool | Toggle Flags | auto | Split MoE experts across GPUs instead of replicating. Needs MoE + TP>1. |
| `enable_prefix_caching` | toggle | bool | Toggle Flags | auto | Reuse computation for repeated prompt openings. |
| `enable_scale_out` | toggle | bool | Toggle Flags | auto | Scale-out flags on both roles (use prefill/decode variants to scope). |
| `nccl_debug_logs` | toggle | bool | Toggle Flags | auto | Verbose NCCL communication logs. Very noisy. |
| `prefill_enable_scale_out` | toggle | bool | Toggle Flags | auto | Scale-out flags on prefill pods: --enable-scale-out, --safetensors-load-strategy lazy, --long-prefill-token-threshold. Production pattern: prefill only. |
| `trust_remote_code` | toggle | bool | Toggle Flags | auto | Allow the model to run custom Python code from HF. Security implications. |
| `vllm_debug_logs` | toggle | bool | Toggle Flags | auto | Verbose vLLM engine logs (ERROR level only otherwise). Very noisy. |
