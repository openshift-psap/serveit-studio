# ServeIt Studio Reference — API, MCP & Engine Options

> **Sources:** This document consolidates the API, MCP, and engine-options surfaces. The engine-options table is generated from `core/engine_options.py` (see [Engine Options](#engine-options)).

ServeIt Studio exposes two control planes — **Instance** (optimization workload, per-cluster) and **Launcher** (cluster registry and instance lifecycle) — each with a REST API and a streamable HTTP MCP endpoint. This document is the indexed reference for both surfaces, their authentication and scopes, live discovery, the 67 engine options, Socket.IO events, CLI, and complete examples.

**Base URLs**

| Plane | REST Base | MCP Endpoint |
|-------|-----------|--------------|
| Instance | `https://<instance-route>/api/` (OpenShift Route) or `http://localhost:5000/api/` (local) | `https://<instance-route>/mcp` |
| Launcher | `https://<launcher-route>/api/` | `https://<launcher-route>/mcp` |

Generic examples use `https://<instance-route>` as a placeholder; concrete runnable examples use `https://serveit-instance.apps.example.com`. For local development use `http://localhost:5000`.

**Auth summary**

- **Instance REST & MCP:** `Authorization: Bearer <instance-key>` — instance keys are minted via the launcher (see [Authentication & Scopes](#authentication--scopes)). Code paths: `web/auth.py:require_auth`, `core/mcp/credentials.py:api_allowed` (REST) and `core/mcp/credentials.py:mcp_tool_allowed` (MCP).
- **Launcher REST:** session cookie from `POST /api/session` (JSON body with `username`/`password`). Subsequent calls send the `session` cookie. Code path: `launcher/app.py` per-route ownership checks.
- **Launcher MCP:** `Authorization: Bearer <session-cookie-value>` (the launcher session cookie value as a Bearer token), same ownership checks.

Benchmark job handoff contracts: [Integration Contracts — Benchmark Job](contracts.md#benchmark-job-serveitbenchmark-job-draft-v1). Intake states exact execution support for aggregate and P/D subsets.

---

## Table of Contents

1. [Two Surfaces](#two-surfaces)
2. [Authentication & Scopes](#authentication--scopes)
3. [Live Discovery](#live-discovery)
4. [Engine Options](#engine-options)
5. [Instance REST](#instance-rest)
   - [Status & Config](#status--config)
   - [Optimization Runs](#optimization-runs)
   - [Reports & Charts](#reports--charts)
   - [Models & Templates](#models--templates)
   - [Logs](#logs)
   - [Data Management](#data-management)
   - [Manifests](#manifests)
   - [MLflow Integration](#mlflow-integration)
   - [Dataset Reproduction](#dataset-reproduction)
   - [Analysis](#analysis)
   - [Config Lock & Recipe Bridge](#config-lock--recipe-bridge)
   - [Benchmark Jobs](#benchmark-jobs)
6. [Launcher REST](#launcher-rest)
   - [Clusters](#clusters)
   - [Instances](#instances)
   - [Cluster Scan (YAML)](#cluster-scan-yaml)
   - [Recipe Request (Launcher)](#recipe-request-launcher)
   - [Permissions & Least-Privilege](#permissions--least-privilege)
   - [Backups & Administration](#backups--administration)
7. [Instance MCP](#instance-mcp)
8. [Launcher MCP](#launcher-mcp)
9. [Socket.IO Events](#socketio-events)
10. [CLI Reference](#cli-reference)
11. [Complete Examples](#complete-examples)

---

## Two Surfaces

| Surface | Base | Auth | Authorizes via |
|---------|------|------|----------------|
| **Instance REST** | `https://<instance-route>/api/` | `Authorization: Bearer <instance key>` | `web/auth.py:require_auth` + `core/mcp/credentials.py:api_allowed` |
| **Instance MCP** | `https://<instance-route>/mcp` | same Bearer key | hosted MCP; `core/mcp/credentials.py:mcp_tool_allowed` |
| **Launcher REST** | `https://<launcher-route>/api/` | session cookie from `POST /api/session` | per-route ownership checks (`launcher/app.py`) |
| **Launcher MCP** | `https://<launcher-route>/mcp` | `Authorization: Bearer <session-cookie>` | launcher session + ownership |

Issuing/rotating instance keys: Launcher → **Instances** → your instance → **API Key** (mints the `jobs` default; pass `{"scope": "read"}` for a read-only inventory key). Rotating the instance's MCP signing key revokes all issued keys. Code path: `core/mcp/credentials.py`.

---

## Authentication & Scopes

### Launcher session flow

```bash
# 1) Authenticate to the launcher — sets a `session` cookie
curl -c cookies.txt -H 'Content-Type: application/json' \
  -d '{"username":"<launcher-user>","password":"<launcher-password>"}' \
  https://<launcher-route>/api/session
# Success: {"ok":true,"username":"..."} — 401 on bad credentials, 403 if password reset required, 429 if rate-limited

# 2) Use the cookie for Launcher REST
curl -b cookies.txt https://<launcher-route>/api/clusters | jq

# 3) Use the cookie value as Bearer for Launcher MCP
SESSION=$(grep -oP 'session\s+\K\S+' cookies.txt)
curl -s -X POST https://<launcher-route>/mcp \
  -H "Authorization: Bearer $SESSION" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Launcher session lifetime follows the user's `credential_lifetime` setting (see [Instances](#instances) — `GET`/`POST /api/user/settings` with `{"credential_lifetime":"unlimited"}` or `{"credential_lifetime":86400}` minimum). Saving the setting updates the current launcher session.

### Instance keys (Bearer)

Instance keys are scoped. Issue via the launcher:

```bash
# Default scope is `jobs` — one-day TTL by default
curl -b cookies.txt -X POST https://<launcher-route>/api/instances/<id>/api-key \
  -H 'Content-Type: application/json' -d '{}' | jq .key

# Read-only inventory key
curl -b cookies.txt -X POST https://<launcher-route>/api/instances/<id>/api-key \
  -H 'Content-Type: application/json' -d '{"scope":"read"}' | jq

# Benchmark key with custom TTL (seconds, >= 86400) or unlimited
curl -b cookies.txt -X POST https://<launcher-route>/api/instances/<id>/api-key \
  -H 'Content-Type: application/json' -d '{"scope":"benchmark","ttl_seconds":604800}' | jq
curl -b cookies.txt -X POST https://<launcher-route>/api/instances/<id>/api-key \
  -H 'Content-Type: application/json' -d '{"scope":"operate","ttl_seconds":"unlimited"}' | jq
```

Keys are signed with the instance credential; rotating that signing key revokes all issued keys. Existing static instance MCP keys remain disabled by default. Use the key as:

```bash
curl -s https://<instance-route>/api/status -H "Authorization: Bearer $KEY" | jq
```

For legacy instance UI session-based login (launcher-adjacent local mode): `POST /login` with `username` + `password` (form), sharing the Flask session cookie across REST and Socket.IO. See [Backup endpoints](#data-management) auth gate notes for dual-mode behavior.

### Instance key scopes (read → benchmark → jobs → operate)

Scopes are cumulative: `read` ⊂ `benchmark` ⊂ `jobs` ⊂ `operate`. `operate` is the full surface.

| Scope | REST allows | MCP tools allows |
|-------|-------------|-----------------|
| `read` | `GET /api/version`, `GET /api/status`, `GET /api/config`, `GET /api/runs`, `GET /api/runs/{id}`, `GET /api/logs`, `GET /api/recipes`, `GET /api/engine-options`, `GET /api/runs/{id}/measurements`, `GET /api/runs/{id}/charts`, `GET /api/benchmark-jobs/{id}/measurements` | `status`, `version`, `get_config`, `list_runs`, `get_logs`, `get_measurements`, `get_report`, `list_recipes`, `get_benchmark_job`, `get_benchmark_job_measurements`, `list_engine_options` |
| `benchmark` | everything in `read` + `POST /api/benchmark-jobs`, `POST /api/benchmark-jobs/validate`, `GET /api/benchmark-jobs/{id}`, `POST /api/benchmark-jobs/{id}/start`, `DELETE /api/benchmark-jobs/{id}` | everything in `read` + `validate_benchmark_job`, `prepare_benchmark_job`, `start_benchmark_job`, `delete_benchmark_job` |
| `jobs` (default) | everything in `benchmark` + `POST /api/scan` (incl. `?format=yaml`), `POST /api/recipe/apply` (with `?dry_run=1` report-only), `POST /api/resume_optimization`, `POST /api/stop_optimization` | everything in `benchmark` + `scan_cluster` (`format='yaml'` or `format='json'`), `apply_recipe` (inline `serveit.recipe-request` YAML/JSON, `dry_run=true` report-only), `resume_optimization`, `stop_optimization` |
| `operate` | all `/api/*` (including config mutations, storage setup, cleanup, backup/restore, admin) | all tools (`configure`, `generate_test_plan`, `prepare_storage`, `start_optimization`, `list_clusters`, `list_instances`, `get_cluster_inventory`, …) |

**Policy notes**

- The launcher-issued instance MCP credential and the instance REST Bearer share the same scope enforcement (`core/mcp/credentials.py:api_allowed` for REST, `core/mcp/credentials.py:mcp_tool_allowed` for MCP). `GET` inventory endpoints plus `POST /api/scan`, `POST /api/recipe/apply`, `POST /api/resume_optimization`, `POST /api/stop_optimization`, and benchmark-jobs endpoints follow the table above for both `/api/*` and `/mcp`.
- `jobs` is the launcher default instance key: scan a cluster, execute recipe requests, and drive benchmark jobs — without delete rights outside benchmark jobs, and without config/cleanup/backup/admin access. Pass `{"scope":"read"}` for a narrower inventory-only key.
- Backup endpoints have an additional auth gate (see [Data Management](#data-management)).

---

## Live Discovery

These endpoints are always up to date and should be preferred over hard-coded docs for automation:

- **`GET /api/engine-options[?model=<hf_id>]`** — machine-readable manifest of every `engine:` option accepted in a recipe request (categories, kinds, types, defaults, per-model availability). Generated from `core/engine_options.py` wire to `core/vllm_capabilities.py` — same registry the validator/MCP use, cannot drift. Schema `serveit.engine-options v2` (v2 added `availability{available,reason}` + `capabilities{}` per model). `GET|POST /api/capabilities` exposes the same matrix. Exposed as MCP tool `list_engine_options` as well.

  ```bash
  curl -s https://<instance-route>/api/engine-options -H "Authorization: Bearer $KEY" | jq '.count, .options[0]'
  # Also via launcher instance proxy or cluster scan? No — instance-only. Launcher exposes its own engine-options via its MCP.
  ```

- **MCP `tools/list`** — any MCP client can introspect the tool catalog and each tool's JSON schema at runtime (both Instance and Launcher MCP).

  ```bash
  curl -s -X POST https://<instance-route>/mcp \
    -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | jq '.result.tools[].name'
  ```

- **`GET /api/version`** — build/contracts discovery: `git_commit`, served contract versions (`benchmark_job`, `serving_measurement`), image tags.

  ```bash
  curl -s https://<instance-route>/api/version -H "Authorization: Bearer $KEY" | jq
  # {"git_commit":"abc123","contracts":{"benchmark_job":"v1","serving_measurement":"v1"}}
  ```

---

## Engine Options

> **Generated source:** This table is generated from `core/engine_options.py` — the single source of truth shared with the UI (Advanced vLLM settings), the API (`GET /api/engine-options`), the MCP tools (`list_engine_options`), and the recipe validator. Adding a new option there registers it everywhere. Counts: **67 options across 10 categories.**
>
> **How to set values:**
> - Scalar values are applied as explicit overrides (`mode: custom` semantics).
> - A `{"mode": ..., "value": ...}` object is passed through unchanged (e.g. `{"mode":"auto"}`, `{"mode":"off"}`).
> - Toggles accept booleans (`true` → `on`).
> - `engine.raw_flags` (string or list of strings) appends flags verbatim to the container command — ServeIt does not validate these.
> - `engine.simulator`: boolean `true`→BLIS simulation / `false`→real GPUs, or legacy string `aisim`|`blis`|`simulation`|`real`|`gpu`|`live`. Canonical in recipes is boolean (`simulator: true/false`, e.g. `docs/examples/recipe/skeleton.yaml:66`).
> - Unknown keys are reported in `warnings` and ignored; known keys with the wrong type are rejected with HTTP 400.
>
> **Normalization:** hyphenated spellings are accepted and normalized (e.g. `max-model-len` == `max_model_len`). The API and MCP manifest always return `snake_case` keys.
>
> **Live endpoint:** `GET /api/engine-options[?model=]` and `GET|POST /api/capabilities` and MCP `list_engine_options` expose the same data machine-readably (schema `serveit.engine-options v2` — v2 adds per-model `availability` + `capabilities`).

### Attention Config

| Key | Kind | Type | Category | Default mode | Description |
|-----|------|------|----------|--------------|-------------|
| `decode_attention_config` | value | json | Attention Config | auto | JSON attention backend config for decode pods. |
| `prefill_attention_config` | value | json | Attention Config | auto | JSON attention backend config for prefill pods (e.g. HiSparse sparse MLA). |

### Context Parallelism

| Key | Kind | Type | Category | Default mode | Description |
|-----|------|------|----------|--------------|-------------|
| `context_parallel_entries` | list | cp-entries | Context Parallelism | custom | Editable CP flags: [{"flag": "--prefill-context-parallel-size", "value": 8\|null}] where null = auto (TP × within pod). |
| `context_parallel_size` | value | int | Context Parallelism | auto | Split long sequences across GPUs (general CP size). |
| `decode_context_parallel_size` | value | int | Context Parallelism | auto | Decode Context Parallel size. Recommended for 1M-context serving. |
| `prefill_context_parallel_size` | value | int | Context Parallelism | auto | Prefill Context Parallel size. Recommended for 1M-context serving. |

### Core Engine

| Key | Kind | Type | Category | Default mode | Description |
|-----|------|------|----------|--------------|-------------|
| `block_size` | value | int | Core Engine | auto | Tokens per KV-cache block. Larger blocks cut management overhead and improve NIXL KV-transfer efficiency in P/D. Auto = next power of 2 of sqrt(ISL+OSL); minimum 128 for P/D. |
| `dtype` | value | str | Core Engine | default | Precision for model weights. Default = vLLM detects from model config. |
| `gpu_memory_utilization` | value | float | Core Engine | auto | Fraction of GPU memory the engine may use (0.0-0.99). Higher = more KV cache, less spike headroom. Auto = calculated from model size and GPU VRAM. |
| `kv_cache_dtype` | value | str | Core Engine | default | Precision for KV cache. FP8 halves cache memory, fitting more concurrent users. Default = vLLM default (model dtype). |
| `max_model_len` | value | int | Core Engine | auto | Max total text length (input + output) per request. Larger values reserve more KV cache memory. Auto = ServeIt-calculated from ISL + OSL. |
| `max_num_batched_tokens` | value | int | Core Engine | auto | Max tokens per forward pass. Larger batches improve throughput at the cost of memory. Auto = calculated to match your workload. |
| `max_num_seqs` | value | int | Core Engine | auto | Max requests processed simultaneously. Too high OOMs; too low wastes capacity. Auto = calculated from your concurrency and GPU count. |
| `model_loader_extra_config` | value | json | Core Engine | auto | JSON loader config, e.g. {"enable_multithread_load": true, "num_threads": 96} for fast loads of large models. Default = vLLM default. |
| `pipeline_parallel_size` | value | int | Core Engine | default | Split the model across GPU groups in sequence. Only when the model is too large for TP alone. Default = 1 (disabled). |

### Memory & Offloading

| Key | Kind | Type | Category | Default mode | Description |
|-----|------|------|----------|--------------|-------------|
| `cpu_offload_gb` | value | int | Memory & Offloading | off | CPU memory (GB) for KV cache offloading via OffloadingConnector. Extends prefix cache beyond GPU HBM. PD mode only. |
| `disk_offload_kv` | value | json | Memory & Offloading | off | Offload KV cache to local NVMe. {"enabled": bool, "read_threads": int, "write_threads": int}. Shared per node; needs local-disk storage. |
| `shm_size_gb` | value | int | Memory & Offloading | auto | /dev/shm size in GiB. Must cover cpu_offload_gb + overhead when CPU offloading. Auto = 1 GiB per TP rank (min 2); cpu_offload_gb + 210 when offload on. |
| `weight_cpu_offload_gb` | value | int | Memory & Offloading | off | Offload model weights from GPU to CPU RAM (--cpu-offload-gb). Frees HBM for KV cache at lower inference speed. |

### MoE & Expert Parallelism

| Key | Kind | Type | Category | Default mode | Description |
|-----|------|------|----------|--------------|-------------|
| `all2all_backend` | value | str | MoE & Expert Parallelism | auto | Communication backend for MoE expert-parallel all-to-all. High throughput for prefill, low latency for decode. Only applies to MoE/EP. |
| `dbo_decode_token_threshold` | value | int | MoE & Expert Parallelism | auto | Minimum tokens to trigger Dual Batch Overlap on decode. Lower = more aggressive overlap. Applies when DBO is enabled. |
| `dbo_prefill_token_threshold` | value | int | MoE & Expert Parallelism | auto | Minimum tokens to trigger Dual Batch Overlap on prefill. Lower = more aggressive overlap. Applies when DBO is enabled. |
| `decode_all2all_backend` | value | str | MoE & Expert Parallelism | auto | Per-role override: all2all backend for decode pods only. |
| `moe_backend` | value | str | MoE & Expert Parallelism | auto | Computation backend for MoE expert layers. deep_gemm = optimized kernels for block-sparse experts. Only applies to MoE models. |
| `prefill_all2all_backend` | value | str | MoE & Expert Parallelism | auto | Per-role override: all2all backend for prefill pods only. |

### Per-Role Overrides

| Key | Kind | Type | Category | Default mode | Description |
|-----|------|------|----------|--------------|-------------|
| `decode_compilation_config` | value | json | Per-Role Overrides | off | Per-role (decode): compilation config, e.g. {"cudagraph_mode": "FULL_AND_PIECEWISE"}. |
| `decode_gpu_memory_utilization` | value | float | Per-Role Overrides | auto | Per-role: GPU memory utilization on decode pods (e.g. 0.95). |
| `decode_max_num_batched_tokens` | value | int | Per-Role Overrides | auto | Per-role: max tokens per forward pass on decode pods (e.g. 128). |
| `decode_max_num_seqs` | value | int | Per-Role Overrides | auto | Per-role: max concurrent requests on decode pods. |
| `prefill_gpu_memory_utilization` | value | float | Per-Role Overrides | auto | Per-role: GPU memory utilization on prefill pods (e.g. 0.90). |
| `prefill_kernel_config` | value | json | Per-Role Overrides | off | Per-role (prefill): kernel config, e.g. {"enable_flashinfer_autotune": false}. |
| `prefill_kv_cache_memory_bytes` | value | int | Per-Role Overrides | off | Per-role: fixed KV cache size on prefill pods (bytes, e.g. 15032385536). Not auto-tuned — set explicitly or leave off. |
| `prefill_max_num_batched_tokens` | value | int | Per-Role Overrides | auto | Per-role: max tokens per forward pass on prefill pods (e.g. 4096). |
| `prefill_max_num_seqs` | value | int | Per-Role Overrides | auto | Per-role: max concurrent requests on prefill pods. |

### ServeIt Sizing

| Key | Kind | Type | Category | Default mode | Description |
|-----|------|------|----------|--------------|-------------|
| `headroom` | internal | float | ServeIt Sizing | auto | Safety margin for sustainable throughput (divisor on cluster max throughput). Auto = 1.3. |
| `memory_reserve_pct` | internal | float | ServeIt Sizing | auto | Extra GPU memory reserve as safety margin when calculating minimum TP. Auto = 0%. |
| `node_nfs_pvcs` | internal | nfs-pvcs | ServeIt Sizing | auto | Explicit per-node NFS PVCs (list of {suffix, pvc_name}). Skips auto-discovery; use when nfs-<suffix> storage classes are absent but per-node PVCs already exist. |
| `per_node_storage` | internal | bool | ServeIt Sizing | auto | Per-node NFS model cache: create one PVC per GPU node (model-cache-<node-suffix>) and symlink it into pods instead of a single shared PVC. The model is downloaded once per node. Pass an nfs storage_class to choose the class; without one ServeIt auto-detects nfs-<suffix> classes. |
| `skip_asymmetric_mla_tp` | internal | bool | ServeIt Sizing | auto | Skip asymmetric P/D TP pairs for MLA models (upstream vLLM crashes on first KV transfer). Set true to skip such pairs. |
| `warmup_duration_s` | internal | float | ServeIt Sizing | auto | Warmup horizon in seconds. Clamped to [0, test_duration - 5]. Default when unset: min(60, test_duration - 30) for synthetic workloads, 0 for dataset/weka-replay. Explicit 0 disables. Real GPU benchmarks only; ignored by BLIS. |
| `warmup_enabled` | internal | bool | ServeIt Sizing | auto | GuideLLM warmup phase (default on). Warmup requests run before the measurement window and are excluded from the reported metric percentiles. Set false to disable warmup entirely. Real GPU benchmarks only; ignored by BLIS. |

### Serving & App Integration

| Key | Kind | Type | Category | Default mode | Description |
|-----|------|------|----------|--------------|-------------|
| `chat_template_content_format` | value | str | Serving & App Integration | default | How chat message content is formatted before templating. Some models (GLM) require 'string'. |
| `http_timeout_keep_alive` | value | int | Serving & App Integration | default | HTTP keep-alive timeout (seconds). Raise for long agentic requests that idle between tool calls. |
| `override_generation_config` | value | json | Serving & App Integration | off | JSON overriding model generation params (temperature, top_p, ...). Disabled by default. |
| `prefix_cache_retention` | value | int | Serving & App Integration | default | Prefix cache retention interval (VLLM_PREFIX_CACHE_RETENTION_INTERVAL). Set 0 for Mamba-hybrid models. |
| `reasoning_parser` | value | str | Serving & App Integration | off | Parser for chain-of-thought extraction. Required for reasoning models (DeepSeek-R1, Qwen3). |
| `ssm_conv_state_layout` | value | str | Serving & App Integration | default | SSM convolution state layout (VLLM_SSM_CONV_STATE_LAYOUT). Required for Mamba-hybrid models. |
| `tool_call_parser` | value | str | Serving & App Integration | off | How the engine parses tool calls in the output. Only needed for tool calling. |

### Speculative Decoding

| Key | Kind | Type | Category | Default mode | Description |
|-----|------|------|----------|--------------|-------------|
| `num_speculative_tokens` | value | int | Speculative Decoding | auto | Number of speculative tokens per step for the main model. |
| `prefill_speculative_num_tokens` | value | int | Speculative Decoding | auto | Per-role override: speculative tokens for prefill pods. |
| `speculative_extra_config` | list | kv-entries | Speculative Decoding | custom | Extra speculative-config key/value pairs: [{"key": "...", "value": ...}]. |
| `speculative_method` | value | str | Speculative Decoding | auto | Speculative decoding method (set by preset dropdown or custom). |
| `speculative_model` | value | str | Speculative Decoding | auto | Draft model for speculative decoding (HF path), or MTP when the target has built-in MTP. |

### Toggle Flags

| Key | Kind | Type | Category | Default mode | Description |
|-----|------|------|----------|--------------|-------------|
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

Additional accepted keys not in the above 67 but handled specially:

| Key | Description |
|-----|-------------|
| `raw_flags` | String or list of strings — appended verbatim to the container command. ServeIt does not validate these. |
| `simulator` | `true`\|`false` (boolean) or `aisim`\|`blis`\|`simulation`\|`real`\|`gpu`\|`live` — selects simulated (`true`/`blis`) vs real execution (`false`/`real`). Boolean is canonical. |

---

## Instance REST

All Instance REST paths are under `/api/`. Auth: `Authorization: Bearer <instance-key>` (scope-gated per [Authentication & Scopes](#authentication--scopes)) or, for local-session mode, the Flask session cookie from `POST /login`. Code paths: `web/auth.py:require_auth`, `core/mcp/credentials.py:api_allowed`.

Where contract docs live: [`contracts.md`](contracts.md) — recipe requests, cluster scan, benchmark jobs, and measurement export. Engine options are inlined in [Engine Options](#engine-options) below.

### Status & Config

#### `GET /api/version`

Build identity & served contracts. Scope: `read`.

```bash
curl -s https://<instance-route>/api/version -H "Authorization: Bearer $KEY" | jq
# {"git_commit":"abc123","contracts":{"benchmark_job":"v1","serving_measurement":"v1"}}
```

#### `GET /api/status`

Current optimization state. Persists to DB via `POST /api/set_state`. Scope: `read`.

```bash
curl -s https://<instance-route>/api/status -H "Authorization: Bearer $KEY" | jq
```

```json
{
  "running": false,
  "config_locked": false,
  "config": { "model": "google/gemma-4-26B-A4B", "isl": 2000 }
}
```

**Related:** `POST /api/set_state` — set UI wizard step and running flag (`{"current_step": int 1-8, "running": bool}`, both optional — only provided fields update). Response `{"success": true}`. Scope: `operate`. Example:

```bash
curl -s -X POST https://<instance-route>/api/set_state \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"current_step": 8, "running": true}'
curl -s -X POST https://<instance-route>/api/set_state \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"running": false}'
```

#### `GET /api/config`

Full saved configuration including cluster resources (secrets redacted). Scope: `read`.

```bash
curl -s https://<instance-route>/api/config -H "Authorization: Bearer $KEY" | jq '.storage_class, .model'
```

#### `POST /api/config`

Update configuration. Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/config \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model": "google/gemma-4-26B-A4B", "isl": 2000, "osl": 100}'
# {"success": true, "config": {...}}
```

#### `POST /api/clear_console`

Clear the UI console display (logs preserved in DB). Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/clear_console -H "Authorization: Bearer $KEY"
```

#### `GET /api/pvcs`

List PVCs in the target namespace. Scope: `operate` (or `jobs` via shared gate in older builds; prefer `operate`).

```bash
curl -s https://<instance-route>/api/pvcs -H "Authorization: Bearer $KEY" | jq '.pvcs[] | {name, size, storage_class, status}'
```

#### `GET /api/engine-options`

Machine-readable manifest of all 67 `engine:` options. Scope: `read`. See [Engine Options](#engine-options) and [Live Discovery](#live-discovery). Schema `serveit.engine-options v2` (v2 adds per-model `availability` + `capabilities` via `core/vllm_capabilities.py` v0.31.0; `?model=` enriches manifest). Generated from `core/engine_options.py`.

```bash
curl -s https://<instance-route>/api/engine-options -H "Authorization: Bearer $KEY" | jq '.count'
# 67
```

#### `GET /api/recipes`

Tested recipe list (CI-validated examples). Scope: `read`.

```bash
curl -s https://<instance-route>/api/recipes -H "Authorization: Bearer $KEY" | jq
```

### Status & Config — Scan, Storage, Optimization lifecycle (REST triggers)

These REST triggers exist for automation; the Socket.IO surface provides richer streaming for interactive use.

#### `POST /api/scan`

Trigger a cluster scan and return GPU/storage/network/infrastructure details. Supports `?format=yaml` for the full `serveit.cluster-scan` v1 YAML document (`format=json` default). Cross-check schema via [`contracts.md#cluster-scan` — Cluster Scan](contracts.md#cluster-scan-serveitcluster-scan-v1). Scope: `jobs`.

```bash
curl -s -X POST https://<instance-route>/api/scan -H "Authorization: Bearer $KEY" | jq '{total_gpus, gpu_model, gpu_node_count, network_type, storage_classes}'
# YAML variant
curl -s -X POST "https://<instance-route>/api/scan?format=yaml" -H "Authorization: Bearer $KEY" -H "Accept: application/yaml"
```

#### `POST /api/setup_storage`

Setup storage and start model download. Returns immediately — work runs async. Poll `GET /api/logs` and `GET /api/status`. Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/setup_storage \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model": "google/gemma-4-26B-A4B", "storage_class": "hostpath-nvme", "pvc_size": 256, "per_node_storage": true, "local_disk_path": "/var/hpvolumes/local-nvme"}'
```

#### `POST /api/generate_test_plan`

Generate a test plan based on model and cluster resources. Poll `GET /api/logs`. Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/generate_test_plan \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model": "google/gemma-4-26B-A4B", "optimization_goal": "ttft", "max_gpus": 16, "isl": 2000, "osl": 100, "num_users": 100}'
```

#### `POST /api/start_optimization`

Start a new optimization run. Returns immediately — poll `GET /api/status`. Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/start_optimization \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model": "google/gemma-4-26B-A4B", "isl": 2000, "osl": 100, "num_users": 100, "optimization_metric": "ttft", "max_gpus": 16}'
```

**Long-run (soak) runs** — set `optimization_metric: "long_run"` and add:

| Field | Type | Description |
|-------|------|-------------|
| `long_run_cycles` | int | Number of benchmark cycles (one deployment, pods reused) |
| `single_test_architecture` | string | `aggregated` / `pd` / `ep` — the deployed shape |
| `single_test_tp`, `single_test_replicas`, ... | int | Shape parameters |
| `parallel_workloads` | array | Optional: N workload shapes run simultaneously per cycle. Each entry: `name`, `prefix_tokens`, `isl`, `isl_min`, `isl_max`, `osl`, `concurrency` |

Long-run behavior: deterministic deploy key shared by all cycles, per-cycle test_ids (`<deploy_key>-cNNN`), 90s settle between cycles, per-cycle resource snapshots for leak trending, and two-pass profiling for tests ≥240s with `enable_pprof` (a short profiling load whose data is discarded, then the clean measurement load).

**Flag pinning** — fields omitted from the payload fall back to the last-saved UI wizard state, which can change between runs. Always pin `advanced_vllm_custom_enabled` and `epp_custom_enabled` explicitly, and include the full `epp_config` (with `raw_yaml` for custom profiles) when EPP routing matters.

#### `POST /api/resume_optimization`

Resume a stopped optimization run. Poll `GET /api/status`. Scope: `jobs`.

```bash
curl -s -X POST https://<instance-route>/api/resume_optimization \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"run_id": 42, "hf_token": "hf_xxx"}'
```

Resume semantics: completed tests (per `run_id`, `status = completed`) are skipped and the run continues from the first incomplete test; the full configuration is restored from the run's stored `config_json` (cycle counts, parallel workloads, EPP profile, deploy shape); running inference pods are reused when healthy (probed via vLLM `/health`) — no model reload. For long-run soaks this means resuming continues the cycle sequence where it stopped.

#### `POST /api/stop_optimization`

Stop a running optimization. Idempotent. Scope: `jobs`.

```bash
curl -s -X POST https://<instance-route>/api/stop_optimization -H "Authorization: Bearer $KEY"
# {"success": true, "message": "Optimization stopped"}
```

#### `POST /api/cleanup`

Clean up deployed test pods and LWS resources. Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/cleanup -H "Authorization: Bearer $KEY"
```

### Optimization Runs

#### `GET /api/runs`

List all optimization runs. Scope: `read`.

```bash
curl -s https://<instance-route>/api/runs -H "Authorization: Bearer $KEY" | jq '.[0]'
```

```json
{
  "id": 42,
  "run_name": "Run #42",
  "model": "google/gemma-4-26B-A4B",
  "isl": 2000,
  "osl": 100,
  "num_users": 100,
  "max_gpus": 16,
  "goal": "ttft",
  "status": "completed",
  "created_at": "2026-08-09T12:00:00",
  "completed_at": "2026-08-09T14:30:00",
  "notes": "Production baseline"
}
```

#### `GET /api/runs/{id}`

Run detail (single run). Scope: `read`. The list endpoint returns the same shape filtered to one.

```bash
curl -s https://<instance-route>/api/runs/42 -H "Authorization: Bearer $KEY" | jq
```

#### `GET /api/runs_for_resume`

Runs with step-level progress for resume UI. Scope: `read`.

```bash
curl -s https://<instance-route>/api/runs_for_resume -H "Authorization: Bearer $KEY" | jq '.[0] | {id, model, status, completed_steps, last_step}'
```

```json
{
  "id": 42,
  "model": "google/gemma-4-26B-A4B",
  "status": "stopped",
  "completed_steps": [2, 3, 6, 7],
  "last_step": 7
}
```

#### `GET /api/resumable_run`

Check if there's a run that can be resumed. Scope: `read`.

```bash
curl -s https://<instance-route>/api/resumable_run -H "Authorization: Bearer $KEY" | jq
```

```json
{
  "resumable": true,
  "run": { "id": 42, "run_name": "Run #42", "model": "google/gemma-4-26B-A4B", "status": "stopped" },
  "completed_tests": 12
}
```

#### `DELETE /api/delete_run/<run_id>`

Delete a run and all its test results. Fails if the run is currently running (409). Scope: `operate`.

```bash
curl -s -X DELETE https://<instance-route>/api/delete_run/42 -H "Authorization: Bearer $KEY"
# {"success": true, "deleted_tests": 15}
```

#### `POST /api/restart_run/<run_id>`

Reset a run — clears all test results so it can be re-run from scratch. Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/restart_run/42 -H "Authorization: Bearer $KEY"
# {"success": true, "deleted_tests": 15}
```

#### `PUT /api/runs/<run_id>/notes`

Update run description/notes. Scope: `operate`.

```bash
curl -s -X PUT https://<instance-route>/api/runs/42/notes \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"notes": "Production baseline with 80% cache hit"}'
```

### Reports & Charts

#### `GET /api/runs/<run_id>/charts`

Full report data including charts, summary statistics, and deployment recommendations. Scope: `read`.

```bash
curl -s https://<instance-route>/api/runs/42/charts -H "Authorization: Bearer $KEY" | jq '.summary'
```

```json
{
  "total_tests": 15,
  "successful_tests": 12,
  "best_configs": {
    "lowest_latency": { "config_name": "step6-agg-tp8-2x", "ttft_p90": 287, "throughput_mean": 30.12 },
    "highest_throughput": { "config_name": "step7-pd-3p1d-tp4", "ttft_p90": 675, "throughput_mean": 28.79 }
  }
}
```

#### `GET /api/runs/<run_id>/report`

Download a self-contained HTML report. Available at any time — includes all results collected so far. Scope: `read`.

```bash
curl -s https://<instance-route>/api/runs/42/report -H "Authorization: Bearer $KEY" -o report.html
```

Response: HTML file download (`Content-Disposition: attachment`).

#### `GET /api/runs/<run_id>/configurations`

All test configurations for a run. Scope: `read`.

```bash
curl -s https://<instance-route>/api/runs/42/configurations -H "Authorization: Bearer $KEY" | jq '.[0] | {config_name, architecture, status, ttft_p90, throughput_mean}'
```

#### `GET /api/runs/<run_id>/pod_errors`

Pod error logs for a run. Scope: `read`.

```bash
curl -s https://<instance-route>/api/runs/42/pod_errors -H "Authorization: Bearer $KEY" | jq
```

#### `GET /api/runs/<run_id>/measurements`

Measurement bundle (export contract v1). Scope: `read`. See [`contracts.md#measurement-export` — Measurement Export](contracts.md#measurement-export-serveitmeasurement-v1).

```bash
curl -s https://<instance-route>/api/runs/42/measurements -H "Authorization: Bearer $KEY" | jq '.measurements[0]'
```

#### `GET /api/runs/<run_id>/generated_configs`

Index of configurations rendered by a `config_gen` run. Each entry carries the deployable parameters (architecture, TP, pods, GPUs, `max_model_len`, and the auto-tuned vLLM values when custom settings were enabled). Scope: `read`.

```bash
curl -s https://<instance-route>/api/runs/42/generated_configs -H "Authorization: Bearer $KEY" | jq '.configs[0]'
```

#### `GET /api/runs/<run_id>/configs`

Download every generated configuration as one zip (one folder per config). Scope: `read`.

```bash
curl -s https://<instance-route>/api/runs/42/configs -H "Authorization: Bearer $KEY" -o configs.zip
```

#### `GET /api/runs/<run_id>/configs/<config_name>`

Download a single generated configuration as a zip. Contains `inference-deployment.yaml` and `config-summary.json`, plus `epp-prereq-manifests.yaml` and `rdma-discovery-script.yaml` when the prerequisite render succeeded. Scope: `read`.

```bash
curl -s https://<instance-route>/api/runs/42/configs/pd-2p8d-ptp4-dtp1 -H "Authorization: Bearer $KEY" -o pd-2p8d-ptp4-dtp1.zip
```

### Models & Templates

#### `GET /api/models`

Available Red Hat AI models catalog. Scope: `read`.

```bash
curl -s https://<instance-route>/api/models -H "Authorization: Bearer $KEY" | jq '.[0]'
```

#### `GET /api/deployment_templates`

List deployment templates. Optional query filters. Scope: `read`.

```bash
# All templates
curl -s https://<instance-route>/api/deployment_templates -H "Authorization: Bearer $KEY" | jq '.count'

# Filter by model and architecture
curl -s "https://<instance-route>/api/deployment_templates?model_name=google/gemma-4-26B-A4B&architecture=aggregated" \
  -H "Authorization: Bearer $KEY"
```

#### `GET /api/deployment_templates/<model_name>/<architecture>`

Get a specific deployment template. Scope: `read`.

```bash
curl -s "https://<instance-route>/api/deployment_templates/google%2Fgemma-4-26B-A4B/aggregated?role=prefill" \
  -H "Authorization: Bearer $KEY"
```

#### `PUT /api/deployment_templates`

Create or update a deployment template. Scope: `operate`.

```bash
curl -s -X PUT https://<instance-route>/api/deployment_templates \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{
    "model_name": "google/gemma-4-26B-A4B",
    "architecture": "aggregated",
    "tensor_parallelism": 8,
    "replicas": 2,
    "gpu_memory_utilization": 0.92,
    "image": "ghcr.io/llm-d/llm-d-cuda:v0.8.0"
  }'
```

### Logs

#### `GET /api/logs`

Console logs with filtering. Scope: `read`.

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `run_id` | int | — | Filter by run ID |
| `job_name` | str | — | Filter by job name |
| `since` | ISO timestamp | — | Only logs after this time |
| `limit` | int | 100 | Max entries (up to 1000) |

```bash
# Last 50 logs for run #42
curl -s "https://<instance-route>/api/logs?run_id=42&limit=50" -H "Authorization: Bearer $KEY" | jq '.logs[-1]'

# Logs since a timestamp
curl -s "https://<instance-route>/api/logs?since=2026-08-09T12:00:00&limit=1000" -H "Authorization: Bearer $KEY"
```

### Data Management

> Backup endpoints (`/api/backup/*`, `/api/restore/*`, `/api/upload_database`, `/api/download_database`, `/api/download_raw_data`, and the `compress_database` / `compress_raw_data` Socket.IO events) require either a logged-in instance session (`user` in the session) or an `Authorization: Bearer` token matching `SERVEIT_BACKUP_TOKEN` (falling back to `AUTO_LOGIN_TOKEN`). Unauthenticated calls receive `401 authentication_required`.
>
> Database exports are **scrubbed snapshots** — a consistent `sqlite3 .backup` with credential columns nulled — never the raw live file. The live DB is never served directly.

#### `GET /api/backup/database`

Download the SQLite database (scrubbed snapshot, gzip compressed). Auth gate as above.

```bash
curl -s https://<instance-route>/api/backup/database -H "Authorization: Bearer $BACKUP_TOKEN" -o serveit.db.gz
```

#### `GET /api/backup/artifacts`

Download test artifacts archive (tar.gz). Auth gate as above.

```bash
curl -s https://<instance-route>/api/backup/artifacts -H "Authorization: Bearer $BACKUP_TOKEN" -o artifacts.tar.gz
```

#### `POST /api/restore/artifacts`

Restore artifacts from a tar.gz archive. Auth gate as above.

```bash
curl -s -X POST https://<instance-route>/api/restore/artifacts \
  -H "Authorization: Bearer $BACKUP_TOKEN" -F "artifacts=@artifacts.tar.gz"
# {"success": true, "files_restored": 42}
```

#### `POST /api/upload-dataset`

Upload a custom dataset file (.csv, .json, .jsonl, .txt). Scope: `operate`. 256 MB cap.

```bash
curl -s -X POST https://<instance-route>/api/upload-dataset \
  -H "Authorization: Bearer $KEY" -F "file=@my-prompts.jsonl"
# {"success": true, "path": "...", "filename": "my-prompts.jsonl"} — errors return 4xx/5xx with {"success": false, "error": "..."}
```

#### `POST /api/upload_database`

Import runs from another ServeIt Studio database. Auth gate as above.

```bash
curl -s -X POST https://<instance-route>/api/upload_database \
  -H "Authorization: Bearer $BACKUP_TOKEN" -F "database=@other-instance.db"
# {"success": true, "imported_runs": 5, "imported_tests": 42, "skipped_runs": 2}
```

Upload limit: 256 MB (compressed size). Decompressed payloads capped at 1 GiB (gzip-bomb guard) and columns with non-identifier names rejected.

#### `GET /api/download_database`

Download the compressed database produced by `compress_database` Socket.IO event (alternative to the backup endpoint). Same auth gate; content is the same scrubbed snapshot, produced on demand.

```bash
curl -s https://<instance-route>/api/download_database -H "Authorization: Bearer $BACKUP_TOKEN" -o serveit.db.gz
```

#### `GET /api/download_raw_data`

Download raw test data archive produced by `compress_raw_data`. Same auth gate.

```bash
curl -s https://<instance-route>/api/download_raw_data -H "Authorization: Bearer $BACKUP_TOKEN" -o raw-data.tar.gz
```

### Manifests

#### `GET /api/run/<run_id>/config/<config_name>/manifests`

List available manifest types for a test configuration. Scope: `read`.

```bash
curl -s https://<instance-route>/api/run/42/config/step6-agg-tp8-2x/manifests -H "Authorization: Bearer $KEY"
# {"available": ["lws", "epp-configmap", "service", "httproute"]}
```

#### `GET /api/run/<run_id>/config/<config_name>/manifest/<manifest_type>`

Download a specific manifest as YAML. Scope: `read`.

```bash
curl -s https://<instance-route>/api/run/42/config/step6-agg-tp8-2x/manifest/lws \
  -H "Authorization: Bearer $KEY" -o lws.yaml
```

### MLflow Integration

#### `GET /api/mlflow/config`

Get MLflow tracking configuration. Scope: `operate`.

```bash
curl -s https://<instance-route>/api/mlflow/config -H "Authorization: Bearer $KEY" | jq '.config'
```

#### `POST /api/mlflow/config`

Configure MLflow tracking. Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/mlflow/config \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{
    "tracking_uri": "https://mlflow.example.com",
    "username": "admin",
    "password": "secret",
    "experiment_name": "llm-optimization"
  }'
```

#### `GET /api/mlflow/runs`

List runs available for MLflow export. Scope: `operate`.

```bash
curl -s https://<instance-route>/api/mlflow/runs -H "Authorization: Bearer $KEY" | jq
```

#### `GET /api/mlflow/tests/<run_id>`

Get test results for a run in MLflow-exportable format. Scope: `operate`.

```bash
curl -s https://<instance-route>/api/mlflow/tests/42 -H "Authorization: Bearer $KEY" | jq
```

#### `POST /api/mlflow/export`

Export run data to MLflow. Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/mlflow/export \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"run_id": 42}'
```

### Dataset Reproduction

#### `GET /api/dataset/seed/<seed>`

Look up a dataset seed and return the full generation config and reproduction command. Seeds are stored automatically whenever the optimization pipeline generates a dataset. Scope: `read`.

```bash
curl -s https://<instance-route>/api/dataset/seed/2000460915 -H "Authorization: Bearer $KEY" | jq '.'
```

```json
{
  "success": true,
  "seed": 2000460915,
  "config": {
    "type": "single_turn",
    "model": "RedHatAI/gemma-4-26B-A4B-it-FP8-Dynamic",
    "isl": 15000, "osl": 1000,
    "isl_stdev": 5000, "osl_stdev": 500,
    "mode": "cache", "hit_pct": 40,
    "rows": 100000, "use_corpus": false
  },
  "command": "generate_dataset --model \"RedHatAI/gemma-4-26B-A4B-it-FP8-Dynamic\" --isl 15000 --osl 1000 --isl-stdev 5000 --osl-stdev 500 --seed 2000460915 --rows 100000 --mode cache --hit-pct 40 --output <output_path>"
}
```

Reproduction options:

- From seed: use the `command` field from this endpoint
- From existing file: `generate_dataset --reproduce <existing.jsonl> --output <new.jsonl>` (reads embedded metadata from the first line)

### Analysis

#### `GET /api/optuna_trials/<run_id>`

Get Optuna hyperparameter search trials. Scope: `read`.

```bash
curl -s "https://<instance-route>/api/optuna_trials/42?step=step9_latency_bounded" -H "Authorization: Bearer $KEY" | jq '.trials | length'
```

#### `GET /api/latency_search/<run_id>`

Get latency search data grouped by architecture. Scope: `read`.

```bash
curl -s "https://<instance-route>/api/latency_search/42?architecture=aggregated" -H "Authorization: Bearer $KEY" | jq
```

### Config Lock & Recipe Bridge

#### `POST /api/config/lock`

Lock the configuration to prevent UI from overwriting REST-set values. Auto-unlocks on optimization stop/complete/failure. Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/config/lock -H "Authorization: Bearer $KEY"
# {"success": true, "locked": true}
```

#### `POST /api/config/unlock`

Unlock the configuration so the UI can save normally again. Scope: `operate`.

```bash
curl -s -X POST https://<instance-route>/api/config/unlock -H "Authorization: Bearer $KEY"
# {"success": true, "locked": false}
```

#### `POST /api/recipe/apply`

Applies a `serveit.recipe-request` v1 document (YAML or JSON body) on this instance's cluster. `?dry_run=1` returns a feasibility report without deploying. Real runs return `202` with a `run_id` — monitor with the usual `/api/runs` endpoints. Only this instance's own cluster is supported; for other clusters use the Launcher API. See [Integration Contracts — Recipe Requests](contracts.md#recipe-requests-serveitrecipe-request-v1) and [examples](examples/recipe/). Scope: `jobs`.

```bash
curl -s -X POST "https://<instance-route>/api/recipe/apply?dry_run=1" \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/yaml' \
  --data-binary @examples/recipe/recipe-aggregated.yaml | jq

curl -s -X POST https://<instance-route>/api/recipe/apply \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/yaml' \
  --data-binary @examples/recipe/recipe-aggregated.yaml | jq '.run_id'
# Then poll: GET /api/runs/{run_id} and GET /api/runs/{run_id}/measurements
```

Recipe schema details: [`contracts.md#recipe-requests`](contracts.md#recipe-requests-serveitrecipe-request-v1) (all keys, examples, blockers, binds). Engine block: [Engine Options](#engine-options) / `GET /api/engine-options`. The instance REST recipe path is single-cluster only; launcher variant fans out to any registered cluster.

### Benchmark Jobs

Versioned benchmark-job handoff — see [Integration Contracts — Benchmark Job](contracts.md#benchmark-job-serveitbenchmark-job-draft-v1) for the exact contract. Instance REST surface (scope-gated):

- `POST /api/benchmark-jobs/validate` — validate an exact benchmark job payload (scope: `benchmark`)
- `POST /api/benchmark-jobs` — create an exact benchmark job (scope: `benchmark`)
- `GET /api/benchmark-jobs/{id}` — job state (scope: `benchmark`)
- `POST /api/benchmark-jobs/{id}/start` — start it, asynchronous (scope: `benchmark`)
- `DELETE /api/benchmark-jobs/{id}` — cancel/remove it (scope: `benchmark`)
- `GET /api/benchmark-jobs/{id}/measurements` — job measurement bundle (scope: `read`)

For authorized forwarding via the launcher to an instance on a different cluster, see the benchmark job contract; execution is supported for explicitly assessed aggregate and P/D subsets.

---

## Launcher REST

All Launcher REST paths are under `/api/`. Auth: session cookie from `POST /api/session`. Per-route ownership checks (`launcher/app.py`). Administrator-only routes noted per section.

Base for examples: `https://<launcher-route>`.

### Authenticate

Use HTTPS and send a JSON body. A successful login sets a `session` cookie; use that cookie on subsequent REST calls. Passwords are never returned by the API.

```bash
curl -c cookies.txt -H 'Content-Type: application/json' \
  -d '{"username":"<launcher-user>","password":"<launcher-password>"}' \
  https://<launcher-route>/api/session
```

Success: `{"ok":true,"username":"..."}`. Invalid credentials return 401; an account requiring a password reset returns 403; rate limiting returns 429.

Every example below assumes `-b cookies.txt` (or equivalent header).

### Clusters

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/clusters` | List clusters visible to the current user |
| POST | `/api/clusters` | Register a local or remote cluster |
| PUT | `/api/clusters/{id}` | Update an owned cluster's name, icon or description |
| DELETE | `/api/clusters/{id}` | Delete an owned cluster and its instances |
| GET | `/api/clusters/{id}/scan` | Read the owner's cached inventory |
| POST | `/api/clusters/{id}/scan` | Refresh the owner's inventory |
| POST | `/api/clusters/{id}/reconnect` | Refresh an owned remote cluster's OpenShift token |
| POST | `/api/clusters/discover-namespaces` | Discover namespaces passing scoped access checks |

**Register a remote OpenShift cluster with credentials:**

```json
{
  "name": "my-registered-cluster",
  "remote": true,
  "login": {
    "server": "https://api.cluster.example:6443",
    "username": "<cluster-user>",
    "password": "<cluster-password>",
    "ca_certificate": "<PEM certificate or null>",
    "insecure_tls": false
  },
  "workload_namespace": "serveit",
  "proxy": null,
  "storage_class": null
}
```

The password is exchanged for an OpenShift OAuth token and is not stored. The token is stored as a Kubernetes Secret in the launcher namespace. For a self-signed API, provide `ca_certificate`. Cluster TLS verification is required unless an administrator explicitly enables the legacy `SERVEIT_ALLOW_INSECURE_CLUSTER_TLS=true` compatibility setting. Token expiry requires reconnection.

Alternatively provide `{"name":"...","remote":true,"kubeconfig":"<YAML>"}`. Executable credential plugins and local credential-file references are rejected. Existing local registrations can still be viewed, but new instances require remote credentials and an administrator-prepared namespace.

**Reconnect** — `POST /api/clusters/{id}/reconnect` (API URL taken from the existing registration):

```json
{"username":"<cluster-user>","password":"<cluster-password>","ca_certificate":null,"insecure_tls":false,"workload_namespace":"serveit"}
```

`workload_namespace` is required when the registration does not already have a dedicated namespace. Reconnecting a registration restores its credential; an existing disconnected instance must be explicitly updated to use it.

Scan responses contain a `summary` with `total_gpus`, `gpus_in_use` and `gpus_available`; the latter is a point-in-time count, not a reservation.

### Instances

For authorized benchmark handoff forwarding to an instance, see [Integration Contracts — Benchmark Job](contracts.md#benchmark-job-serveitbenchmark-job-draft-v1). Execution is supported for explicitly assessed aggregate and P/D subsets.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/instances` | List accessible instances; optional `cluster_id` query |
| POST | `/api/instances` | Create an instance on a cluster owned by the user |
| DELETE | `/api/instances/{id}` | Delete an owned instance; optional `backup=0` |
| POST | `/api/instances/{id}/cleanup` | Clean workloads from an owned instance |
| POST | `/api/instances/{id}/api-key` | Issue an owner-only scoped MCP credential |
| POST | `/api/instances/{id}/backup` | Back up an instance (administrator) |

MCP credentials default to `jobs` scope and use the issuing user's configured lifetime (one day by default). Each user can update it in Settings or via `GET`/`POST /api/user/settings` with `{"credential_lifetime":"unlimited"}` or an integer number of seconds of at least 86400. The setting also applies to new launcher and instance sessions; saving it updates the current launcher session. Issue a different scope or lifetime with, for example, `{"scope":"benchmark","ttl_seconds":604800}`; `"ttl_seconds":"unlimited"` creates a key with no expiry. Scopes are `read`, `benchmark`, `operate`, and `jobs`. Existing static instance MCP keys remain disabled by default. Keys are signed with the instance credential: rotating that signing key revokes all issued keys.

Scope summary (launcher-minted instance keys — same enforcement as [Instance scopes](#instance-key-scopes-read--benchmark--jobs--operate)):

| Scope | REST permissions | MCP tools |
|-------|------------------|-----------|
| `read` | `GET /api/version`, `/api/status`, `/api/config`, `/api/runs`, `/api/logs`, `/api/recipes`, `/api/runs/{id}/measurements\|charts`, `/api/benchmark-jobs/{id}/measurements` | `version`, `status`, `get_config`, `list_runs`, `get_logs`, `get_measurements`, `get_report`, `list_recipes`, `get_benchmark_job`, `get_benchmark_job_measurements` |
| `benchmark` | everything in `read` plus `POST/DELETE /api/benchmark-jobs[/{id}[/start]]` and `/api/benchmark-jobs/validate` | everything in `read` plus `validate_benchmark_job`, `prepare_benchmark_job`, `start_benchmark_job`, `delete_benchmark_job` |
| `jobs` (default) | everything in `benchmark` plus `POST /api/scan`, `POST /api/recipe/apply`, `POST /api/resume_optimization`, `POST /api/stop_optimization` | everything in `benchmark` plus `scan_cluster`, `apply_recipe`, `resume_optimization`, `stop_optimization` |
| `operate` | all `/api/*` | all tools |

The `jobs` scope is the launcher's default instance key: it serves integration callers — scan a cluster, execute recipe requests, and drive benchmark jobs — without delete rights outside benchmark jobs, and without config, cleanup, backup, or admin access. Pass `{"scope": "read"}` when you want a narrower inventory-only key for other consumers.

Example creation payload:

```json
{"cluster_id":17,"name":"validation","preset_gpus":8,"preset_nodes":["worker-name"],"storage_size":50}
```

Creation returns `{"ok":true,"status":"creating",...}` before completion; poll `/api/instances` for the final status. The launcher inherits its configured `GIT_BRANCH` for new instances.

### Cluster Scan (YAML)

`GET /api/clusters/{id}/scan?format=yaml` performs a live scan and returns the full `serveit.cluster-scan` v1 document as `application/yaml` (same exposure as `?format=json`, which stays the default and returns the cached summary). `POST` with `{"format":"yaml"}` returns YAML while still refreshing `scan_data`.

```bash
# Cached scan (JSON by default, not_scanned until first POST)
curl -s -b cookies.txt https://<launcher-route>/api/clusters/17/scan | jq '.summary'

# Live scan as YAML
curl -s -b cookies.txt "https://<launcher-route>/api/clusters/17/scan?format=yaml" -H "Accept: application/yaml"

# Refresh and get YAML back
curl -s -b cookies.txt -X POST https://<launcher-route>/api/clusters/17/scan \
  -H 'Content-Type: application/json' -d '{"format":"yaml"}' -H "Accept: application/yaml"

# POST refresh (JSON default)
curl -s -b cookies.txt -X POST https://<launcher-route>/api/clusters/17/scan | jq '.summary'
```

See [Integration Contracts — Cluster Scan](contracts.md#cluster-scan-serveitcluster-scan-v1).

### Recipe Request (Launcher)

`POST /api/clusters/{id}/apply-recipe` applies a `serveit.recipe-request` v1 document (YAML or JSON body) to the target cluster.

- `?dry_run=1` returns the feasibility report without deploying.
- Real runs return `202` with a `run_id`; poll `GET /api/clusters/{id}/apply-recipe/{request_id}` and download results with `GET /api/clusters/{id}/apply-recipe/{run_id}/measurements`.
- Remote targets pass a scoped permission precheck (403 on failure).
- Results land in `$RECIPE_DB_PATH` (default `/mnt/storage/recipe-runs.db`).
- See [Integration Contracts — Recipe Requests](contracts.md#recipe-requests-serveitrecipe-request-v1) and `docs/examples/recipe/`.

```bash
# Dry-run (feasibility report)
curl -s -b cookies.txt -X POST "https://<launcher-route>/api/clusters/17/apply-recipe?dry_run=1" \
  -H 'Content-Type: application/yaml' --data-binary @examples/recipe/recipe-aggregated.yaml | jq

# Real run — returns 202 with run_id
curl -s -b cookies.txt -X POST https://<launcher-route>/api/clusters/17/apply-recipe \
  -H 'Content-Type: application/yaml' --data-binary @recipe.yaml | jq '.run_id'
# Poll status
curl -s -b cookies.txt https://<launcher-route>/api/clusters/17/apply-recipe/<request_id> | jq
# Download measurements
curl -s -b cookies.txt https://<launcher-route>/api/clusters/17/apply-recipe/<run_id>/measurements -o measurements.json
```

Example CLI shorthand: `serveit apply request.yaml --dry-run`.

### Permissions & Least-Privilege

For least-privilege access, provide a dedicated, administrator-prepared `workload_namespace`. One instance is supported per namespace. An administrator can generate the user-specific RBAC manifest with:

```bash
python3 deployment/scoped-rbac.py --user <openshift-user> --namespace serveit | kubectl apply -f -
```

This grants read-only cluster inventory and workload management in that namespace. Pod creation and exec remain powerful within the namespace; use a dedicated namespace without unrelated secrets or workloads. Cluster administrators must prepare any SCC, EPP authentication and monitoring prerequisites needed by the chosen workload; scoped mode does not create cluster-wide security resources. Deleting a scoped instance does not delete its administrator-owned namespace.

Namespace selection rules:

- Existing registrations without `workload_namespace` require an explicit `workload_namespace` when creating an instance.
- New remote registrations without `workload_namespace` discover eligible namespaces via `POST /api/clusters/discover-namespaces` and select one only when exactly one qualifies.
- Passing RBAC checks does not guarantee that the relevant operators are installed or that admission policies will allow the resources.

Before registration or reconnect, the launcher runs Kubernetes `SelfSubjectAccessReview` checks for cluster inventory and workload permissions scoped to the dedicated namespace. Missing or unverified checks return HTTP 403 with `permission_check.missing` entries (`group`, `resource`, `verb`, `status`); no cluster credential Secret is created or replaced. Grant the needed access with your cluster administrator. See [Cluster Setup](cluster-setup/README.md) for the exact permissions and example manifests.

Additional scoped-mode notes:

- If the MLflow service account differs from the MLflow workspace name, set `SERVEIT_MLFLOW_WORKSPACE` on the instance. Workspace and experiment access must be granted by the MLflow administrator, and the server CA must be trusted.
- For the existing ServeIt GPU workload templates on OpenShift, the administrator may add `--enable-inference-prereqs`. This grants the namespace's `llm-d-modelserver` service account a privileged SCC (including host PID and host volumes) and grants EPP service accounts delegated authentication. These are powerful workload permissions confined to the named service accounts and must be explicitly approved by the cluster administrator. DRA namespace labels, SR-IOV networks, pull secrets, and monitoring access depend on cluster setup and may also require administrator preparation.

### Backups & Administration

`GET /api/backups`, `GET /api/backups/download?path=...`, `POST /api/backups/delete`, and `POST /api/backups/restore` require an administrator. Backups contain operational state and can include credentials; restrict access to the backup volume and exported files. The launcher also exposes administrator-only `/api/users` and `/api/settings` operations.

---

## Instance MCP

Instance MCP is served at `https://<instance-route>/mcp` (streamable HTTP). Auth: `Authorization: Bearer <instance-key>` — scope-gated via `core/mcp/credentials.py:mcp_tool_allowed`. Introspect live via `tools/list`.

### Every tool and its scope

| Scope | Tools |
|-------|-------|
| `read` | `status`, `version`, `get_config`, `list_runs`, `get_logs`, `get_measurements`, `get_report`, `list_recipes`, `get_benchmark_job`, `get_benchmark_job_measurements`, `list_engine_options` |
| `benchmark` | everything in `read` + `validate_benchmark_job`, `prepare_benchmark_job`, `start_benchmark_job`, `delete_benchmark_job` |
| `jobs` (default) | everything in `benchmark` + `scan_cluster` (JSON or `format='yaml'`), `apply_recipe` (inline `serveit.recipe-request` YAML/JSON document, `dry_run=true` for report-only), `resume_optimization`, `stop_optimization` |
| `operate` | all tools — `configure`, `generate_test_plan`, `prepare_storage`, `start_optimization`, `list_clusters`, `list_instances`, `get_cluster_inventory`, … |

Tool details (Instance MCP — same semantics as REST counterparts):

- `status` / `version` / `get_config` / `list_runs` / `get_logs` / `get_measurements` / `get_report` / `list_recipes` — inventory reads.
- `get_benchmark_job` / `get_benchmark_job_measurements` — exact benchmark job read.
- `validate_benchmark_job` / `prepare_benchmark_job` / `start_benchmark_job` / `delete_benchmark_job` — benchmark job lifecycle.
- `scan_cluster` — trigger a live cluster scan. Accepts `format: "json"` (default) or `format: "yaml"` (full `serveit.cluster-scan` v1 YAML in the reply).
- `apply_recipe` — submit an inline `serveit.recipe-request` document; `dry_run: true` returns feasibility without deploying.
- `resume_optimization` / `stop_optimization` — resume/stop a run.
- `operate`-only extras: `configure` (mutate saved config), `generate_test_plan`, `prepare_storage`, `start_optimization`, `list_clusters`, `list_instances`, `get_cluster_inventory`, etc.

**Example — scan_cluster as YAML via MCP:**

```bash
curl -s -X POST "https://<instance-route>/mcp" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"name":"scan_cluster","arguments":{"format":"yaml"}}}'
```

**Example — apply_recipe dry-run:**

```bash
curl -s -X POST "https://<instance-route>/mcp" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{
    "jsonrpc":"2.0","id":1,"method":"tools/call",
    "params":{"name":"apply_recipe","arguments":{"recipe":"apiVersion: serveit.recipe-request/v1\nkind: RecipeRequest\n...","dry_run":true}}
  }'
```

---

## Launcher MCP

Launcher MCP is served at `https://<launcher-route>/mcp` (streamable HTTP). Auth: `Authorization: Bearer <session-cookie-value>` (value from `POST /api/session`). Same user ownership checks as Launcher REST (`launcher/app.py`).

### Discovery & inventory

`list_clusters`, `get_cluster_inventory`, `scan_cluster`, `list_engine_options`, `list_instances`, `discover_workload_namespaces`

### Cluster lifecycle

`create_cluster`, `reconnect_cluster`, `delete_cluster`

### Instance lifecycle

`create_instance`, `cleanup_instance`, `delete_instance`

### Recipe handoff

`apply_recipe(cluster_id, recipe, dry_run=false)`, `get_apply_recipe_status(cluster_id, request_id)`, `get_apply_recipe_measurements(cluster_id, run_id, include_simulated=false)`

### Benchmark jobs

`validate_benchmark_job`, `prepare_benchmark_job`, `start_benchmark_job`, `delete_benchmark_job`, `get_benchmark_job`, `get_benchmark_job_measurements`

### Full tool list (all require the launcher session)

| Category | Tools |
|----------|-------|
| Discovery & inventory | `list_clusters`, `get_cluster_inventory`, `scan_cluster`, `list_engine_options`, `list_instances`, `discover_workload_namespaces` |
| Cluster lifecycle | `create_cluster`, `reconnect_cluster`, `delete_cluster` |
| Instance lifecycle | `create_instance`, `cleanup_instance`, `delete_instance` |
| Recipe handoff | `apply_recipe`, `get_apply_recipe_status`, `get_apply_recipe_measurements` |
| Benchmark jobs | `validate_benchmark_job`, `prepare_benchmark_job`, `start_benchmark_job`, `delete_benchmark_job`, `get_benchmark_job`, `get_benchmark_job_measurements` |

See [core/mcp/README.md](../core/mcp/README.md) for AI assistance setup.

**Example — list clusters then scan as YAML:**

```bash
SESSION=$(grep -oP 'session\s+\K\S+' cookies.txt)

curl -s -X POST https://<launcher-route>/mcp \
  -H "Authorization: Bearer $SESSION" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_clusters","arguments":{}}}'

curl -s -X POST https://<launcher-route>/mcp \
  -H "Authorization: Bearer $SESSION" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"scan_cluster","arguments":{"cluster_id":17,"format":"yaml"}}}'
```

---

## Socket.IO Events

Connect to the Socket.IO server at the base URL (same host as Instance REST). All events use JSON payloads. Auth shares the Flask session cookie with REST in local-session mode; in Bearer mode use the same session semantics as the UI.

### Session Management

#### `connect` (automatic)

The server enforces single active UI session.

Emits back:

- `session_granted {}` — you are the active session
- `session_locked {username, connected_at}` — another session is active

After `session_granted`, the server replays:

- `status_update {running, config}` — current state
- `console_log {type, message, replayed}` — recent log entries (up to 100)

#### `take_over`

Force take the active session from another tab/user.

```python
sio.emit('take_over')
# Receives: session_granted
# Old session receives: session_kicked {taken_by}
```

#### `heartbeat`

Send periodically to prevent session timeout. No response.

```python
sio.emit('heartbeat')
```

### Configuration

#### `save_config`

Persist UI configuration to database.

```python
sio.emit('save_config', {
    'config': {
        'model': 'google/gemma-4-26B-A4B',
        'isl': 2000,
        'osl': 100,
        'users': 100,
        'goal': 'ttft',
        'max_gpus': 16,
        'storage_class': 'hostpath-nvme',
        'per_node_storage': True,
        'local_disk_path': '/var/hpvolumes/local-nvme',
        # ... all wizard config fields
    },
    'current_step': 3
})
# Receives: save_config_result {success: true}
```

#### `load_config`

Load saved configuration from database.

```python
sio.emit('load_config')
# Receives: load_config_result {
#   success: true,
#   config: {...},
#   current_step: 3,
#   optimization_running: false,
#   namespace: 'serveit'
# }
```

### Cluster Scanning

#### `scan_cluster`

Scan the Kubernetes cluster for GPUs, storage, network, and infrastructure. See also `POST /api/scan` (REST) and `scan_cluster` (MCP) — same underlying scan.

```python
sio.emit('scan_cluster', {})
```

**Response event: `cluster_scan_result`**

```json
{
  "total_gpus": 16,
  "gpus_in_use": 0,
  "gpus_available": 16,
  "gpus_per_node": [{"node": "gpu-node-1", "gpus": 8}, {"node": "gpu-node-2", "gpus": 8}],
  "max_gpus_per_node": 8,
  "gpu_node_count": 2,
  "gpu_model": "H200",
  "gpu_memory_per_gpu_mb": 143360,
  "has_rdma": true,
  "tp_options": [1, 2, 4, 8],
  "storage_classes": [
    {
      "name": "hostpath-nvme",
      "provisioner": "kubevirt.io.hostpath-provisioner",
      "is_local": true,
      "gpu_nodes_covered": 2,
      "access_mode": "ReadWriteOnce",
      "local_path": "/var/hpvolumes/local-nvme"
    },
    {
      "name": "nfs",
      "provisioner": "example.com/nfs",
      "is_local": false,
      "access_mode": "ReadWriteMany",
      "local_path": ""
    }
  ],
  "nodes_detail": [
    {
      "name": "gpu-node-1",
      "gpus": 8,
      "gpu_model": "H200",
      "gpu_memory_mb": 143360,
      "cpu_cores": 96,
      "memory_gb": 1024,
      "has_rdma": true,
      "nics": [{"name": "mlx5_0", "type": "infiniband", "speed_gbps": 400}]
    }
  ],
  "provider": "ibm-cloud",
  "network_type": "sriov",
  "gateway_class": "istio",
  "lws_supports_vct": true
}
```

### Storage & Model Download

#### `setup_storage`

Create PVCs and start model download. Three modes:

**Mode 1: Existing PVC** (skip download, start optimization immediately):

```python
sio.emit('setup_storage', {
    'existing_pvc': 'my-model-cache',
    'model': 'google/gemma-4-26B-A4B',
    'hf_token': 'hf_xxx',
    'isl': 2000, 'osl': 100, 'num_users': 100,
    'optimization_goal': 'ttft', 'max_gpus': 16,
    'duration': 300, 'stop_mode': 'duration',
})
```

**Mode 2: Local disk (hostPath)** — per-node NVMe download:

```python
sio.emit('setup_storage', {
    'model': 'google/gemma-4-26B-A4B',
    'storage_class': 'hostpath-nvme',
    'pvc_size': 256,
    'hf_token': 'hf_xxx',
    'per_node_storage': True,
    'local_disk_path': '/var/hpvolumes/local-nvme'
})
```

**Mode 3: Shared PVC** — single PVC with model download:

```python
sio.emit('setup_storage', {
    'model': 'google/gemma-4-26B-A4B',
    'storage_class': 'nfs',
    'pvc_size': 256,
    'hf_token': 'hf_xxx'
})
```

**Response event: `storage_setup_result`**

```json
{
  "success": true,
  "pvc_name": "2x local-disk",
  "pvc_size": "local",
  "storage_class": "hostpath-nvme",
  "model": "google/gemma-4-26B-A4B",
  "existing": false,
  "per_node": true,
  "local_disk_path": "/var/hpvolumes/local-nvme",
  "job_name": "serveit-download-22mkm-20260809-134952"
}
```

Progress: `console_log {type, message}` streamed. Completion: `storage_download_complete` — success `{success: true, job_name}`; failure `{success: false, job_name, mode, pvcs, jobs, model, ...}` (see `streamer_failure_payload` in `web/optimization.py`; failure payloads carry cluster-side context). Code path: `web/optimization.py`.

#### `list_pvcs`

List PVCs in the target namespace.

```python
sio.emit('list_pvcs', {})
# Receives: pvc_list_result {success, pvcs: [{name, size, storage_class, status}]}
```

#### `recreate_storage`

Recreate storage and re-download model for an existing run.

```python
sio.emit('recreate_storage', {
    'run_id': 42,
    'hf_token': 'hf_xxx',
    'storage_class': 'nfs'
})
# Receives: recreate_storage_done {run_id} or {run_id, error}
```

### Optimization Lifecycle

#### `generate_test_plan`

Generate a test plan based on model requirements and cluster resources.

```python
sio.emit('generate_test_plan', {
    'model': 'google/gemma-4-26B-A4B',
    'optimization_goal': 'ttft',
    'max_gpus': 16,
    'isl': 2000,
    'osl': 100,
    'num_users': 100,
    'hf_token': 'hf_xxx'
})
```

**Response event: `test_plan_result`**

```json
{
  "model_name": "google/gemma-4-26B-A4B",
  "total_gpus_available": 16,
  "max_gpus_to_use": 16,
  "optimization_goal": "ttft",
  "can_proceed": true,
  "model_requirements": {
    "estimated_vram_gb": 26.5,
    "min_gpus": 1,
    "min_tp": 1,
    "recommended_tp_options": [1, 2, 4, 8],
    "gpu_memory_utilization": 0.92
  },
  "tests": [
    {
      "test_name": "step2-calibrate-agg-tp1",
      "architecture": "aggregated",
      "gpus_required": 1,
      "tp": 1,
      "description": "Calibration: TP1 aggregated"
    },
    {
      "test_name": "step6-agg-tp8-2x",
      "architecture": "aggregated",
      "gpus_required": 16,
      "tp": 8,
      "description": "Aggregated TP8 x 2 replicas"
    }
  ]
}
```

#### `start_optimization`

Start a new optimization run. Requires a valid test plan.

```python
sio.emit('start_optimization', {
    'model': 'google/gemma-4-26B-A4B',
    'isl': 2000,
    'osl': 100,
    'num_users': 100,
    'optimization_metric': 'ttft',
    'test_duration': 300,
    'stop_mode': 'duration',
    'hf_token': 'hf_xxx',
    'max_gpus': 16,
    'use_achievable_qps': False,
    'selected_nodes': [],
    'tp_pair_top_n': 4,
    'pd_search_mode': 'smart',
    'workload_mode': 'synthetic',
    'rate_type': 'concurrent',
    'prefix_cache_hit_pct': 0,
    'epp_custom_enabled': True,
    'epp_preset': 'balanced',
    'epp_benchmark': False,
    'advanced_vllm_custom_enabled': True,
    'advanced_vllm': None,
    'image': 'ghcr.io/llm-d/llm-d-cuda:v0.8.0',
    'scheduler_image': 'ghcr.io/llm-d/llm-d-router-endpoint-picker:v1.1.0',
})
```

`test_duration` is the only duration key the handler reads; when omitted the last-saved `duration` is used. (`max_test_duration` alias removed.)

Response events:

- `status_update {running: true, message}` — broadcast
- `console_log {type, message}` — continuous progress
- `status_update {running: false}` — on completion/failure

#### `resume_optimization`

Resume a stopped/failed run.

```python
sio.emit('resume_optimization', {
    'run_id': 42,
    'hf_token': 'hf_xxx'
})
# Receives: status_update {running: true, message: 'Optimization resumed'}
```

#### `stop_optimization`

Stop the running optimization. Cleans up deployed pods.

```python
sio.emit('stop_optimization')
# Receives: status_update {running: false, message: 'Optimization stopped'}
```

#### `cleanup_deployment`

Delete test pods and LWS resources from the last run.

```python
sio.emit('cleanup_deployment', {})
# Receives: cleanup_result {success: true, message: '...'}
```

### Utilities

#### `fetch_image_tags`

Fetch container image tags from a registry.

```python
sio.emit('fetch_image_tags', {
    'repo': 'ghcr.io/llm-d/llm-d-cuda',
    'target': 'image'
})
# Receives: image_tags_result {tags: ['v0.8.0', 'v0.7.1', ...], repo: '...'}
```

#### `reset_database`

Delete all runs, tests, logs, and templates. **Destructive.**

```python
sio.emit('reset_database', {})
# Receives: reset_complete {success: true}
```

#### `compress_database`

Compress database for download. Same auth gate as `/api/backup/*` (`authentication_required` otherwise); archive contains a scrubbed snapshot, never the raw live file.

```python
sio.emit('compress_database')
# Receives: compression_progress {percent, status, original_size} (multiple)
# Receives: compression_complete {original_size, compressed_size, ratio}
# Then download via: GET /api/download_database
```

#### `compress_raw_data`

Compress test artifacts for download. Same auth gate as `/api/backup/*`.

```python
sio.emit('compress_raw_data')
# Receives: raw_compression_complete {original_size, compressed_size, ratio}
# Then download via: GET /api/download_raw_data
```

---

## CLI Reference

The CLI runs inside the optimizer pod at `/mnt/storage/app/cli/inftune.py`.

```bash
# From inside the pod
cd /mnt/storage/app
python3 -m cli.inftune <command>
```

### Cluster Commands

```bash
# Register the current kubectl context
python3 -m cli.inftune cluster add --name my-registered-cluster

# Register a remote cluster
python3 -m cli.inftune cluster add --name my-registered-cluster \
    --kubeconfig ~/.kube/prod.yaml \
    --namespace serveit \
    --storage-class hostpath-nvme

# List clusters
python3 -m cli.inftune cluster list

# Scan cluster resources
python3 -m cli.inftune cluster scan my-registered-cluster

# Remove a cluster
python3 -m cli.inftune cluster remove my-registered-cluster
```

### Run Command

```bash
# Minimal run
python3 -m cli.inftune run --model google/gemma-4-26B-A4B --cluster my-registered-cluster

# Full production run
python3 -m cli.inftune run \
    --model google/gemma-4-26B-A4B \
    --cluster my-registered-cluster \
    --isl 2000 --isl-stdev 1000 \
    --osl 100 --osl-stdev 50 \
    --users 100 \
    --gpus 16 \
    --objective ttft \
    --tp-pair-depth 4 \
    --pd-search smart \
    --epp-preset cache_optimized \
    --epp-benchmark \
    --prefix-cache-pct 50 \
    --prefix-cache-mode multi_group \
    --prefix-cache-groups 10 \
    --auto-tune \
    --duration 300 \
    --image ghcr.io/llm-d/llm-d-cuda:v0.8.0 \
    --hf-token $HF_TOKEN \
    --html-report report.html \
    --description "Production baseline"

# Resume a run
python3 -m cli.inftune run --resume 42 --cluster my-registered-cluster

# Quick single test
python3 -m cli.inftune run \
    --model google/gemma-4-26B-A4B \
    --cluster my-registered-cluster \
    --objective single_test \
    --single-test-arch aggregated \
    --single-test-tp 8 \
    --single-test-replicas 2 \
    --duration 120
```

#### All Run Flags

| Flag | Default | Description |
|------|---------|-------------|
| **Required** | | |
| `--model` | — | HuggingFace model path |
| `--cluster` | — | Registered cluster name |
| **Workload** | | |
| `--isl` | 3000 | Input sequence length |
| `--isl-stdev` | — | ISL standard deviation |
| `--osl` | 256 | Output sequence length |
| `--osl-stdev` | — | OSL standard deviation |
| `--users` | 100 | Concurrent users |
| `--rate-type` | concurrent | concurrent, constant, poisson |
| `--turns` | 1 | Conversation turns |
| `--workload-mode` | synthetic | synthetic or dataset |
| `--dataset` | — | Dataset path or HuggingFace ID |
| `--dataset-column` | — | Column for prompts |
| `--dataset-max-output` | 256 | Max output tokens |
| **Prefix Cache** | | |
| `--prefix-cache-pct` | 0 | Cache hit ratio 0-100% |
| `--prefix-cache-mode` | identical | identical, shared_prefix, multi_group |
| `--prefix-cache-groups` | 5 | Groups for multi_group mode |
| `--prefix-cache-seed` | — | Random seed |
| **Hardware** | | |
| `--gpus` | 16 | Total GPUs |
| `--tp-options` | 1,2,4,8 | TP values to explore |
| `--image` | ghcr.io/llm-d/llm-d-cuda:v0.10.0 | vLLM image |
| `--namespace` | from cluster | K8s namespace |
| `--pvc` | serveit-cache | PVC name |
| `--nccl-ib-hca` | mlx | NCCL IB HCA prefix |
| `--hf-token` | $HF_TOKEN | HuggingFace token |
| `--nodes` | — | Node names (comma-separated) |
| `--scheduler-image` | — | EPP scheduler image |
| `--thanos-url` | auto | Prometheus/Thanos URL |
| `--extra-env-vars` | — | Extra env vars (KEY=VAL,...) |
| **Search** | | |
| `--objective` | ttft | ttft, throughput, balanced, aggregated_only, pd_only, ep_only, single_test |
| `--tp-pair-depth` | 4 | 1=fast, 4=full |
| `--pd-search` | smart | smart or exhaustive |
| `--headroom` | 1.3 | Load headroom multiplier |
| `--allow-asymmetric-tp` | off | Allow prefill TP > decode TP |
| `--max-pd-splits` | 0 | Limit PD splits (0=unlimited) |
| `--use-achievable-qps` | off | Auto-scale concurrency |
| `--duration` | 300 | Test duration (seconds) |
| `--stop-mode` | duration | duration or max_requests |
| `--max-requests` | — | Max requests per test |
| **Latency SLA** | | |
| `--latency-sla` | — | Target latency (ms) |
| `--latency-percentile` | p99 | p50, p90, p95, p99 |
| **EPP** | | |
| `--epp-preset` | balanced | balanced, cache_optimized, queue_balanced, latency_aware, custom |
| `--epp-custom` | off | Enable EPP customization |
| `--epp-benchmark` | off | Benchmark EPP strategies |
| `--epp-weights` | — | Cache:KV:Queue (e.g., 5:1:1) |
| `--epp-max-prefix-blocks` | auto | maxPrefixBlocksToMatch |
| `--epp-lru-capacity` | auto | lruCapacityPerServer |
| `--epp-non-cached-tokens` | auto | nonCachedTokens |
| **Single Test** | | |
| `--single-test-arch` | — | aggregated, pd, ep |
| `--single-test-tp` | — | TP size |
| `--single-test-replicas` | — | Pod count |
| `--single-test-prefill-tp` | — | Prefill TP (PD) |
| `--single-test-decode-tp` | — | Decode TP (PD) |
| `--single-test-prefill-pods` | — | Prefill pods (PD) |
| `--single-test-decode-pods` | — | Decode pods (PD) |
| **Advanced vLLM** | | |
| `--auto-tune` | off | Enable auto-tuning |
| `--memory-reserve-pct` | 0 | Extra GPU memory reserve % |
| `--max-model-len` | auto | Max model length |
| `--gpu-mem-util` | auto | GPU memory utilization |
| `--block-size` | auto | KV cache block size |
| `--dtype` | auto | Model dtype |
| `--kv-cache-dtype` | auto | KV cache dtype |
| `--pipeline-parallel` | auto | Pipeline parallel size |
| `--max-num-seqs` | auto | Max concurrent sequences |
| `--max-num-batched-tokens` | auto | Max tokens per batch |
| `--tool-call-parser` | auto | Tool call parser |
| **Toggles** | | |
| `--enable-prefix-caching` / `--no-prefix-caching` | auto | Prefix caching |
| `--disable-custom-all-reduce` | auto | Custom all-reduce |
| `--trust-remote-code` / `--no-trust-remote-code` | auto | Trust remote code |
| `--disable-log-requests` | auto | Request logging |
| `--enable-auto-tool-choice` | auto | Auto tool choice |
| `--vllm-debug-logs` | off | vLLM debug logs |
| `--nccl-debug-logs` | off | NCCL debug logs |
| **Output** | | |
| `--html-report` | — | Save HTML report to file |
| `--description` | — | Run description |
| `--db` | /mnt/storage/serveit.db | Database path |
| `--quiet` | off | Suppress output |

---

## Complete Examples

### Python: Full Optimization Flow

Complete automation using `python-socketio`:

```python
import socketio
import time
import requests

BASE_URL = 'https://serveit-instance.apps.example.com'

# Login (instance session mode) — for Bearer mode, send Authorization: Bearer <key> instead
session = requests.Session()
session.post(f'{BASE_URL}/login', data={'username': 'admin', 'password': 'admin'})
cookies = session.cookies.get_dict()

# Connect Socket.IO
sio = socketio.Client()
results = {}

@sio.on('session_granted')
def on_granted():
    print('Session granted')

@sio.on('cluster_scan_result')
def on_scan(data):
    print(f"Cluster: {data['gpu_node_count']} GPU nodes, {data['total_gpus']} GPUs ({data['gpu_model']})")
    results['scan'] = data

@sio.on('storage_setup_result')
def on_storage(data):
    print(f"Storage: {data['pvc_name']} ({data['storage_class']})")
    results['storage'] = data

@sio.on('test_plan_result')
def on_plan(data):
    print(f"Test plan: {len(data['tests'])} tests, can_proceed={data['can_proceed']}")
    results['plan'] = data

@sio.on('status_update')
def on_status(data):
    print(f"Status: running={data['running']}")
    results['running'] = data['running']

@sio.on('console_log')
def on_log(data):
    if not data.get('replayed'):
        print(f"  [{data['type']}] {data['message']}")

sio.connect(BASE_URL, headers={'Cookie': f'session={cookies["session"]}'})

# Step 1: Scan cluster
sio.emit('scan_cluster', {})
time.sleep(10)

# Step 2: Setup storage + download model
sio.emit('setup_storage', {
    'model': 'google/gemma-4-26B-A4B',
    'storage_class': 'hostpath-nvme',
    'pvc_size': 256,
    'hf_token': 'hf_xxx',
    'per_node_storage': True,
    'local_disk_path': '/var/hpvolumes/local-nvme'
})

# Wait for download to complete
while not results.get('storage'):
    time.sleep(5)

# Step 3: Generate test plan
sio.emit('generate_test_plan', {
    'model': 'google/gemma-4-26B-A4B',
    'optimization_goal': 'ttft',
    'max_gpus': 16,
    'isl': 2000,
    'osl': 100,
    'num_users': 100,
    'hf_token': 'hf_xxx'
})
time.sleep(5)

# Step 4: Start optimization
sio.emit('start_optimization', {
    'model': 'google/gemma-4-26B-A4B',
    'isl': 2000, 'osl': 100, 'num_users': 100,
    'optimization_metric': 'ttft',
    'test_duration': 300,
    'stop_mode': 'duration',
    'max_gpus': 16,
    'hf_token': 'hf_xxx',
    'epp_custom_enabled': True,
    'epp_preset': 'balanced',
    'advanced_vllm_custom_enabled': True,
    'image': 'ghcr.io/llm-d/llm-d-cuda:v0.8.0',
    'scheduler_image': 'ghcr.io/llm-d/llm-d-router-endpoint-picker:v1.1.0',
})

# Wait for completion
while results.get('running', True):
    time.sleep(30)

# Step 5: Get results via REST
resp = session.get(f'{BASE_URL}/api/runs')
runs = resp.json()
latest = runs[0]
print(f"\nRun #{latest['id']}: {latest['status']}")

charts = session.get(f'{BASE_URL}/api/runs/{latest["id"]}/charts').json()
summary = charts.get('summary', {})
best = summary.get('best_configs', {})
if best.get('lowest_latency'):
    ll = best['lowest_latency']
    print(f"Best TTFT: {ll['ttft_p90']}ms ({ll['config_name']})")
if best.get('highest_throughput'):
    ht = best['highest_throughput']
    print(f"Best Throughput: {ht['throughput_mean']} req/s ({ht['config_name']})")

sio.disconnect()
```

### curl: REST-Only Workflow

Check status, list runs, and download reports without Socket.IO:

```bash
BASE=https://serveit-instance.apps.example.com

# Login (get session cookie) — for Bearer mode use -H "Authorization: Bearer $KEY"
curl -sk -c cookies.txt $BASE/login \
  -d "username=admin&password=admin" -L -o /dev/null

# Check status
curl -sk -b cookies.txt $BASE/api/status | jq '.running'

# List runs
curl -sk -b cookies.txt $BASE/api/runs | jq '.[] | {id, model, status}'

# Get report for run #42
curl -sk -b cookies.txt $BASE/api/runs/42/charts | jq '.summary.best_configs'

# Download manifests
curl -sk -b cookies.txt $BASE/api/run/42/config/step6-agg-tp8-2x/manifests | jq
curl -sk -b cookies.txt $BASE/api/run/42/config/step6-agg-tp8-2x/manifest/lws -o lws.yaml

# Download database backup (requires backup token or session — see Data Management)
curl -sk -b cookies.txt $BASE/api/backup/database -o backup.db.gz

# Stop optimization
curl -sk -b cookies.txt -X POST $BASE/api/stop_optimization | jq

# Bearer variant (preferred for automation)
curl -s https://serveit-instance.apps.example.com/api/status -H "Authorization: Bearer $KEY" | jq
curl -s https://serveit-instance.apps.example.com/api/runs -H "Authorization: Bearer $KEY" | jq
```

### CLI: Headless Run

Run optimization from inside the pod without the web UI:

```bash
# Exec into the instance pod
kubectl exec -it -n serveit deploy/serveit-optimizer -- bash
cd /mnt/storage/app

# Register cluster
python3 -m cli.inftune cluster add --name my-registered-cluster

# Scan resources
python3 -m cli.inftune cluster scan my-registered-cluster

# Run optimization
python3 -m cli.inftune run \
    --model google/gemma-4-26B-A4B \
    --cluster my-registered-cluster \
    --isl 2000 --osl 100 \
    --users 100 \
    --gpus 16 \
    --objective ttft \
    --auto-tune \
    --epp-preset cache_optimized \
    --epp-benchmark \
    --duration 300 \
    --html-report /mnt/storage/report.html

# Resume if interrupted
python3 -m cli.inftune run --resume 42 --cluster my-registered-cluster
```

---

## What a caller needs

1. [`contracts.md#recipe-requests`](contracts.md#recipe-requests-serveitrecipe-request-v1) — the request shape (start there).
2. This page's [Engine Options](#engine-options) / `GET /api/engine-options` — everything `recipe.engine:` accepts.
3. [`contracts.md#cluster-scan`](contracts.md#cluster-scan-serveitcluster-scan-v1) + this page — cluster inventory and the two integration paths.
4. `docs/examples/recipe/` — four CI-validated example requests.
5. A default-scope (`jobs`) instance key (mint in the Launcher UI) — see [Authentication & Scopes](#authentication--scopes).

If you are building an agent rather than a caller, prefer MCP over raw HTTP — `tools/list` and per-tool schemas give the agent the same information this page does, live.

---

*Engine-options table generated from `core/engine_options.py` — the single source of truth shared with the UI, API, and MCP.*
