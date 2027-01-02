> **Integration contracts:** This document is the authoritative reference for ServeIt’s versioned integration contracts.

# ServeIt Studio Integration Contracts

This document consolidates the public integration contracts for ServeIt Studio. Each contract is versioned explicitly; breaking changes bump the contract version.

## Overview

| Contract | Version | Purpose | When to use |
|---|---|---|---|
| `serveit.recipe-request` | **v1** | Deploy + benchmark (single test or full optimization search) | Submit a workload to a target cluster; ServeIt validates, scans live, checks feasibility, deploys, benchmarks, and persists results |
| `serveit.cluster-scan` | **v1** | Read-only inventory (YAML document) | Inspect a target cluster's GPUs, TP feasibility, RDMA/fabric, storage, and infra versions without deploying anything |
| `serveit.benchmark-job` | **draft v1** | Exact validation — single measured benchmark with preserved engine provenance | Hand off a fully-specified benchmark (digest-pinned images, router config, role values with `evaluated`/`requested`/`backend-default`/`not-modeled` sources) for durable execution |
| `serving-measurement` | **v1** | Bundle download — `GET /api/runs/<id>/measurements` | Export measurements for a completed run (measured + optional simulated rows) |
| `serveit.engine-options` | **v2** | Engine option manifest — `GET /api/engine-options[?model=]` | Discover all `engine:` keys with per-model availability + capability snapshot (MoE/EPLB/MTP/PP/MLA etc) |

Schema for the measurement bundle: `schemas/serving-measurement-v1.schema.json`.

## How to choose a surface

All recipe and scan operations are available on four surfaces. Pick the one that matches your caller:

| Surface | Call | Best for |
|---|---|---|
| CLI | `serveit apply <request.yaml> [--dry-run] [--output results.json]` | CI, local runs |
| Launcher REST | `POST /api/clusters/<id>/apply-recipe` | service-to-service integrations |
| Launcher MCP | `apply_recipe(cluster_id, recipe, dry_run=false)` | MCP clients |
| Instance REST | `POST /api/recipe/apply` | in-pod / user-password callers |
| Instance MCP | `apply_recipe(recipe, dry_run=false)` | in-pod MCP clients |

Launcher-registered clusters are resolved from the launcher registry — the caller never handles cluster credentials. The **launcher** path is the recommended one; the instance path executes only on the instance's own cluster. For direct instance access use the launcher's default instance key (`jobs` scope) — `read` and `benchmark` do not permit `POST /api/recipe/apply`, and `operate` is broader than needed. For instance self-execution, omit `target` entirely or set only `cluster`/`kubeconfig`; the workload namespace is always inherited from the deployment (`TARGET_NAMESPACE` env, set by `deployment/deploy.py --pod <pod>`).

For recipe requests, the **Cluster Scan** capability is available as a standalone read-only operation — see [Cluster Scan](#cluster-scan-serveitcluster-scan-v1).

---

## Recipe Requests (`serveit.recipe-request` v1)

An external caller sends ServeIt Studio a **recipe request** — a YAML or JSON document — and ServeIt applies it to a specific target cluster:

1. validate the document,
2. scan the target cluster live,
3. check feasibility (`requires`, PD/EP RDMA gate) — fail closed with blockers,
4. deploy and benchmark, or run the full optimization search,
5. persist the run and expose measurements via the existing run API/CLI.

For the scan-only capability (cluster inventory as YAML, no deployment), see [Cluster Scan](#cluster-scan-serveitcluster-scan-v1). Executable, annotated examples live in `docs/examples/recipe/` (`single-test-h100.yaml`, `pd-optimization.yaml`, `dpep-optimization.yaml`, `skeleton.yaml`). The examples are part of the test suite and are guaranteed to parse. Every engine option accepted in a `recipe.engine:` block is listed in [`reference.md#get-engine-options`](reference.md#get-engine-options) (generated from the same registry the API and MCP expose: `GET /api/engine-options`, `list_engine_options`).

### The document

```yaml
contract: serveit.recipe-request
version: 1
request_id: my-request-001
target: {cluster: my-registered-cluster}
run: {mode: single_test, max_gpus: 8, cleanup: true, dry_run: false}
requires: {min_gpus: 8, network: [rdma]}
recipe: {model: zai-org/GLM-5.3, goal: single_test, ...}
```

#### Top level

| Key | Type | Notes |
|---|---|---|
| `contract` | string | must be `serveit.recipe-request` |
| `version` | int | must be `1` |
| `request_id` | string (optional) | `[A-Za-z0-9._-]{1,128}`; generated when omitted. Use it to correlate results |
| `target` | mapping | **required**, see below |
| `run` | mapping | **required**, see below |
| `requires` | mapping | optional feasibility gate |
| `recipe` | mapping | **required**, the workload payload |

Unknown keys, oversized documents (> 512 KB over the wire, > 20 000 values, nesting > 24) and credential-looking keys anywhere (`password`, `token`, `api_key`, `secret`, `authorization`, `kubeconfig`, `client-key-data`, …) are rejected.

#### `target`

| Key | Type | Notes |
|---|---|---|
| `cluster` | int or string | launcher cluster id or name (launcher path only). At most one of `cluster`/`kubeconfig` |
| `kubeconfig` | string | **path** to a kubeconfig file readable by the caller, or `SERVEIT_TARGET_KUBECONFIG`. Inline kubeconfig *content* is rejected |
| *(neither)* | — | local/self cluster with default (in-cluster) auth — instance route |

The workload namespace is inherited from the deployment (`TARGET_NAMESPACE` env, set by `deployment/deploy.py --pod <pod>`); `target.namespace` is no longer part of the contract. The instance always executes in its own namespace.

#### `run`

| Key | Type | Notes |
|---|---|---|
| `mode` | string | **required**: `single_test` (one deployment + one benchmark) or `optimization` (full search: TP calibration → split search → winners) |
| `objective` | string | optimizer objective for `mode: optimization`. Canonical: `full_coverage`. Legacy aliases `ttft`, `throughput`, `balanced` (all → `full_coverage`), plus `aggregated_only`, `pd_only`, `ep_only`, `dpep_only`, `long_run`. Defaults to the recipe's `goal` |
| `max_gpus` | int | hard ceiling for this request (1–4096) |
| `cleanup` | bool | defaults `true`. Tears the deployment down after the run |
| `dry_run` | bool | defaults `false`. `true` = validate + scan + feasibility report; **nothing is deployed** |
| `max_duration` | int (seconds) | overrides `test_duration` |

#### `requires` — checked against the live scan before anything deploys

| Key | Type | Notes |
|---|---|---|
| `min_gpus` | number | against GPUs *available* (total minus in-use when readable) |
| `gpu_memory_gb` | number | per-GPU VRAM |
| `gpu_model` | string | case-insensitive substring of the scanned model (e.g. `H100`) |
| `network` | list | only `rdma` is supported |

Any unsatisfied requirement → `blocked` with structured `blockers` (see **Blockers** below). No run row is created.

#### `recipe` — the workload payload

`recipe` carries the same keys as the in-product wizard config (see `recipes/*.yaml` and `docs/examples/recipe/`). It is normalized (`model_name`→`model`, `objective`→`goal`, `qps`→`users` for non-constant rates; internal `_*` keys dropped) and then applied on top of engine defaults. `model` is required.

**Workload**

| Key | Type | Default | Notes |
|---|---|---|---|
| `isl` | int | 3000 | input sequence length (tokens) |
| `osl` | int | 100 | output sequence length |
| `isl_stdev` / `osl_stdev` | int | — | request distribution stdev |
| `isl_min` / `isl_max` / `osl_min` / `osl_max` | int | — | clamp bounds |
| `num_users` / `users` | int | 100 | concurrency (closed-loop) |
| `qps` | number | — | rate for `rate_type: constant`/`poisson` |
| `rate_type` | string | `concurrent` | `concurrent` \| `constant` \| `poisson` |
| `turns` | int | 1 | conversation turns |
| `first_prompt_tokens` (+ `_stdev`,`_min`,`_max`) | int | — | first-turn override |
| `first_output_tokens` (+ `_stdev`) | int | — | first-turn override |
| `prefix_tokens` / `prefix_count` | int | — | shared-prefix simulation |
| `prefix_cache_hit_pct` | int | 0 | 0–100 |
| `prefix_cache_mode` | string | `identical` | `identical` \| `shared_prefix` \| `multi_group` |
| `prefix_cache_groups` | int | 5 |  |
| `structured_prefix` | bool | false |  |
| `workload_mode` | string | `synthetic` | currently `synthetic` (WekaTrace exists in-product only) |
| `turn_delay` / `turn_delay_stdev` / `turn_delay_min` / `turn_delay_max` | number | — | inter-turn delay (s) |
| `num_users` clamping for constant rate: `qps` wins |  |  |  |
| `parallel_workloads` | list of maps | — | mixed-shape run; each `{name, isl, osl, isl_stdev?, osl_stdev?, isl_min?, isl_max?, osl_min?, osl_max?, concurrency, rate_type?}` |

**Run control**

| Key | Type | Default | Notes |
|---|---|---|---|
| `test_duration` / `duration` | int | 300 | steady-state benchmark seconds |
| `warmup_enabled` | bool | true | GuideLLM warmup phase before measurement. Warmup requests are excluded from the reported metric percentiles. Real GPU runs only; ignored by BLIS |
| `warmup_duration_s` | number | `min(60, test_duration - 30)` | warmup horizon in seconds. `0` disables. Clamped to `test_duration - 5`. Defaults to `0` for dataset/weka-replay workloads. Real GPU runs only; ignored by BLIS |
| `stop_mode` | string | `duration` | `duration` \| `max_requests` |
| `max_requests` | int | — | stop condition for `max_requests` mode |
| `max_model_len` | int | 8192 | engine max model len |
| `max_gpus` | int | 16 | search budget (capped by `run.max_gpus`) |
| `gpu_wait_interval_seconds` | int | 300 | capacity-wait poll |

**Mode-specific (`single_test`)**

| Key | Type | Notes |
|---|---|---|
| `single_test_architecture` | string | `aggregated` \| `pd` \| `ep` |
| `single_test_tp` | int | TP for aggregated |
| `single_test_replicas` | int | replicas for aggregated |
| `single_test_pipeline_parallelism` | int | aggregated PP |
| `single_test_prefill_tp` / `single_test_decode_tp` | int | PD asymmetric TP |
| `single_test_prefill_pods` / `single_test_decode_pods` | int | PD split |

**Optimization (`mode: optimization`) search space**

| Key | Type | Default | Notes |
|---|---|---|---|
| `tp_pair_top_n` | int | 4 | prefill/decode TP cross-product |
| `pd_search_mode` | string | `smart` | `smart` \| `exhaustive` |
| `max_pd_splits` | int | 0 | 0 = full coverage |
| `skip_tp16` | bool | true | skip TP16 (spans 2+ nodes on 8-GPU nodes) |
| `skip_aggregated` | bool | false | omit Aggregated architecture from the search/report (`GET /api/runs/{id}/charts` omits its sections) |
| `skip_pd` | bool | false | omit PD disaggregation |
| `skip_ep` | bool | false | omit Expert Parallelism (EP) |
| `skip_dpep` | bool | false | omit D-EP variant |
| `skip_pp` | bool | false | omit Pipeline Parallelism (PP) |
| `allow_intra_node_pp` | bool | false | same-node TP×PP candidates (whole pod fits one node, e.g. TP4×PP2) with or without RDMA; replaces the multi-node PP tier. PP test configs get speculative decoding stripped (vLLM cannot combine PP with speculative decoding). Ignored in BLIS mode — PP is excluded from the simulated plan |
| `allow_asymmetric_tp` | bool | false | PD asymmetric TP (MLA builds only) |
| `asymmetric_allow_decode_gt_prefill` / `asymmetric_allow_prefill_gt_decode` | bool | true |  |
| `speculative_preset` | string | — | e.g. `glm53` (MTP) |
| `long_run_cycles` | int | 10 | soak cycles (objective=`long_run`) |

**Engine images and EPP**

| Key | Type | Default | Notes |
|---|---|---|---|
| `image` | string | `vllm/vllm-openai:v0.31.0` | model server image (pin it for reproducibility) |
| `scheduler_image` | string | `ghcr.io/llm-d/llm-d-router-endpoint-picker:v1.1.0` | EPP image |
| `epp_preset` | string | `balanced` | `auto` \| `balanced` \| `cache_optimized` \| `queue_balanced` \| `latency_aware` \| `custom` |
| `epp_custom_enabled` | bool | true | false = upstream default EPP |
| `epp_config` | map/string | — | explicit plugin weights, or raw YAML for `custom` |
| `epp_default_version` | string | `3.6` | `3.5`/`3.6` era selection (legacy `auto` → `3.6`) |
| `epp_calibrate_affinity` | bool | true | measure + set workload-aware maxTTFTPenaltyMs (recommended ON) |
| `epp_benchmark` | bool | false | sweep multiple EPP strategies |
| `epp_max_evals` | int | 12 | EPP search budget |

`engine:` (equivalently, individual wizard keys at the top level — see the storage table above) also accepts these internal sizing options, discoverable in `GET /api/engine-options` / `list_engine_options`: `headroom` (float), `memory_reserve_pct` (float), `skip_asymmetric_mla_tp` (bool), `per_node_storage` (bool), `node_nfs_pvcs` (list), `warmup_enabled` (bool) and `warmup_duration_s` (float).

**Advanced vLLM (`advanced_vllm`)**

Each vLLM knob is a `{mode, value}` pair: `mode: auto` (upstream default), `mode: custom` (value verbatim) or `mode: on|off` (booleans). Unknown knobs are ignored. `advanced_vllm_custom_enabled: false` strips all custom tuning. Common knobs: `max_model_len`, `block_size`, `gpu_memory_utilization`, `all2all_backend` (`deepep_low_latency`, `deepep_high_throughput`, `nixl`), `kv_cache_dtype`, `dtype`, `enable_prefix_caching`, `enable_chunked_prefill`, `enable_dbo`, `enable_expert_parallel`, `speculative_*`, `max_num_seqs`, `max_num_batched_tokens`, `cpu_offload_gb`, `headroom`, `memory-reserve-pct`.

**Networking and storage**

| Key | Type | Notes |
|---|---|---|
| `network_type` | string | `eth0` \| `shared_device` \| `sriov_multinic` \| `nad` \| `dra` |
| `selected_shared_device` | string | shared RDMA resource (e.g. `rdma/ib`) |
| `selected_sriov_policies` | list | SR-IOV policy resourceNames |
| `selected_dra_classes` | list | DRA device classes (GPU/NIC composite) |
| `dra_gpu_resource_key` | string | extendedResourceName of the DeviceClass |
| `rdma_network_annotation` | string | Multus NAD annotation JSON |
| `nccl_ib_hca` | string | default `mlx` |
| `storage_class` | string | PVC storage class |
| `pvc_size` | string | e.g. `2048` (Gi) |
| `per_node_storage` | bool | per-node NFS model cache: one PVC per GPU node (`model-cache-<node-suffix>`), symlinked into serving pods — the model is downloaded once per node. Pair with `storage_class` to choose the NFS class; without one ServeIt auto-detects `nfs-<suffix>` classes |
| `node_nfs_pvcs` | list of maps | explicit per-node PVCs `[{suffix, pvc_name}]`; skips auto-discovery (use when `nfs-<suffix>` classes are absent but per-node PVCs already exist) |
| `local_disk_path` | string | hostPath local-disk mount |
| `pvc_name` | string | default `serveit-cache` |

**LoRA**

| Key | Type | Notes |
|---|---|---|
| `lora_enabled` | bool | mount N adapters per serving pod |
| `lora_num_adapters` | int | default 20 |
| `lora_max_loras` | int | GPU-resident cap |
| `lora_max_rank` | int | adapter rank ceiling |
| `lora_benchmark_mode` | string | `round_robin` \| `base_only` \| `off` |
| `lora_sweep_enabled` / `lora_sweep_levels` / `lora_sweep_count` / `lora_sweep_step` |  | adapter-count sweep (Step 14) |

**Simulation (BLIS)**

BLIS runs entirely in simulation — no GPU pods are created, no model staging occurs, and the measurement bundle is tagged `simulated`. Select the simulator with `simulator: true` (boolean, canonical) or `simulator: blis` (legacy string alias `aisim`/`simulation`/`sim`); `simulator: false` / `simulator: real` forces live GPUs. The same toggle exists as top-level wizard keys `use_blis`/`blis_manual` and via the `engine.simulator` block (all three are normalized to `use_blis`). See `docs/examples/recipe/skeleton.yaml:66` for the canonical boolean form.

For capacity planning without access to the target hardware, set `blis_manual: true` (requires `use_blis: true` or `simulator: blis`) and describe the cluster manually — identical to the in-product wizard's **Describe a simulated cluster manually** checkbox. When `blis_manual` is true the recipe path **skips the live cluster scan** and builds a synthetic `ClusterResources` from the fields below; `requires` and `run.max_gpus` are then checked against that synthetic inventory, not the live cluster.

| Key | Type | Default | Notes |
|---|---|---|---|
| `simulator` | boolean / string | — | `true`/`blis`/`aisim`/`sim` → BLIS; `false`/`real`/`gpu`/`live` → real GPUs. Boolean is canonical. At `recipe` top level or in `engine.simulator` |
| `use_blis` | bool | false | direct wizard toggle; `simulator` is sugar for this |
| `blis_manual` | bool | false | **Manual simulated cluster**: skip live scan; describe the cluster with the rows below. Only honoured when `use_blis` is true |
| `blis_gpu_model` | string | `h200` | GPU SKU for the simulated nodes (catalog identity, e.g. `h200`, `h100`, `b200`, `gb200-nvl72`, `l40s`, `a100-80`). VRAM is taken from the GPU catalog; unknown models warn and fall back to 80 GB |
| `blis_gpus_per_node` | int | catalog default (8 for H200-class) | GPUs per simulated node. When omitted, the catalog's `gpus_per_node` for the chosen SKU is used; for `gb200-nvl72` that is 72 — set explicitly if your rack differs |
| `blis_cluster_nodes` | int | 1 | number of simulated nodes. `1` when omitted. Cluster total = `blis_cluster_nodes` × `blis_gpus_per_node` |
| `blis_fabric` | string | — | simulated fabric, e.g. `roce-200g`, `roce-400g`, `ib-400g`, `ethernet-100gbe`. Determines `has_rdma` and BLIS link bandwidth. `800g` shorthands are clamped to `400g` (vendor per-port max) |
| `blis_host_memory_gb` | int | 0 | host RAM per simulated node (GiB). `0` = BLIS default capacity model |

Example — 32-GPU simulated run without a live cluster:

```yaml
contract: serveit.recipe-request
version: 1
request_id: blis-manual-001
# target omitted — self-execution with synthetic hardware (no live scan)
run: {mode: optimization, max_gpus: 32, dry_run: true}
recipe:
  simulator: blis
  blis_manual: true
  blis_gpu_model: h200
  blis_gpus_per_node: 8
  blis_cluster_nodes: 4        # 4 × 8 = 32 GPUs
  blis_fabric: roce-400g
  blis_host_memory_gb: 1024
  model: openai/gpt-oss-120b
  goal: full_coverage
  isl: 30000
  osl: 3000
  num_users: 32
```

`hardware.simulated: true` appears in `dry_run` reports for manual runs. `requires` is validated against the synthetic hardware (e.g. a `requires.min_gpus: 64` would be blocked on a 32-GPU manual cluster).

### Execution semantics

- `dry_run: true` validates + scans the target live and returns a feasibility report — **except** when `simulator: blis` and `blis_manual: true` are set, in which case the scan is skipped and feasibility is checked against the synthetic cluster described in `blis_*`. Nothing is deployed and no run row is created. Always start here.
- `single_test` deploys exactly one configuration and benchmarks it once.
- `optimization` runs the full recipe search. Duration is model/config dependent — hours for large-model-class models. Poll `run_id` via the run APIs.
- Both modes go through the same `RecipeOptimizer` → blocking, one run at a time per instance. The launcher returns **202** immediately and runs in the background; the instance returns **202** likewise.
- `cleanup: true` tears the deployment down after the run. GAIE prereqs and the model-cache PVC are shared and intentionally left in place.
- Before any GPU workload is created, a **model-download stage** ensures the recipe's model is present in the run's model cache (see below). If it fails, the run aborts at stage `model-download` and no vLLM pods are ever created.
- Results are written to the SQLite DB configured by the CLI `--db` (default `/mnt/storage/serveit.db`) or, for the launcher API, `$RECIPE_DB_PATH` (default `/mnt/storage/recipe-runs.db`).

#### Model staging (real runs)

Real-GPU pods run `HF_HUB_OFFLINE=1` against the model cache — nothing pulls weights at pod start. Since this applies to recipe runs too, every non-BLIS run goes through a model-download stage first:

1. The cluster scan runs (as it always did) and the recipe's feasibility gate passes.
2. The PVCs named in the document are selected and — if missing — created:
   - `local_disk_path` set → one privileged hostPath staging job **per GPU-ready node** (fan-out with `nodeSelector`; the vLLM pods mount the same path on their own node), no PVC.
   - `per_node_storage: true` — the per-node PVC list is **derived automatically**, never hand-listed: a stated `storage_class` covers every GPU node (PVC suffix from the node name, e.g. `nfs-rwx` → `model-cache-66lrw`/`model-cache-k6qsd`); otherwise `nfs-<suffix>` classes are matched to node names, otherwise the first RWX distributed-filesystem class is used. Same algorithm as the UI's per-node detection. An explicit `node_nfs_pvcs` list wins over derivation. Missing PVCs are created and awaited Bound; the shared results PVC (`pvc_name`) is ensured too; one download job per node PVC. Derivation failure → loud warning + shared-PVC fallback (the UI's behavior).
   - Otherwise → the shared `pvc_name` (default `serveit-cache`): a Bound PVC is used as-is; a missing PVC is created when `storage_class` is declared (e.g. `nfs-rwx`); a Pending PVC fails the stage with the WHY.
   NFS download jobs render `securityContext.runAsUser`/`runAsGroup` pinned to the namespace's OpenShift uid-range and include a generic `supplementalGroups` entry for the export tree's group so `huggingface_hub`'s `.locks` mkdir succeeds against group-writable exports. No internal UIDs, PVC IDs, or node-specific identifiers are required in the recipe document — the staging controller derives them from the live scan.
3. The same download-job machinery as the in-product flow stages the model (`snapshot_download`; an already-staged model no-ops). A user token on the recipe is staged in a job-scoped Secret; without one the cluster `llm-d-hf-token` fallback is used. BLIS/aisim runs skip staging entirely.
4. If staging fails, the run aborts at stage `model-download` with the WHY (e.g. an NFS export that rejects the job's writes) — no GPU pods are created and the failure is visible on the run row and in the run log.

The stage can take a while for an unstaged large model; poll the run as usual — `notes` shows "Staging model …" until it completes.

### Responses

`POST .../apply-recipe` success (202):

```json
{"run_id": 42, "run_name": "recipe-req-abc", "request_id": "req-abc",
 "status": "running", "poll": "/api/clusters/7/apply-recipe/req-abc"}
```

`dry_run` success (200): `{"status": "ok"|"blocked", "request_id": …, "dry_run": true, "blockers": [...], "hardware": {...}}`

Errors:

| HTTP | Meaning |
|---|---|
| 400 | document failed validation (`code` in body: `contract_mismatch`, `unknown_key`, `credential_in_request`, `reserved_namespace`, `invalid_mode`, …) |
| 403 | target permission precheck failed (launcher, non-dry-run) |
| 409 | feasibility blockers (body carries `blockers`), or a run is already in progress (instance) |
| 413 | body > 512 KB |
| 502 | scan failed, or preparation failed before deployment |

Poll with `GET /api/clusters/<id>/apply-recipe/<request_id>` → `{"run_id": …, "status": "running"|"completed"|"failed", "error": …?}`. Measurements: `GET /api/clusters/<id>/apply-recipe/<run_id>/measurements` (the standard measurement bundle; `?include_simulated=true` to include BLIS rows).

#### Blockers

| Code | Meaning |
|---|---|
| `no_gpus` | target reports no GPUs |
| `max_gpus_exceeds_cluster` | `run.max_gpus` > cluster total |
| `insufficient_gpus` | `requires.min_gpus` unmet (available, not total) |
| `gpu_memory_insufficient` | `requires.gpu_memory_gb` per GPU unmet |
| `gpu_model_unknown` | `requires.gpu_model` set but unscannable |
| `gpu_model_mismatch` | scanned model doesn't contain the substring |
| `rdma_required` | `requires.network: [rdma]` unmet, or `goal` is PD/EP/DPEP without RDMA |
| `reserved_namespace` | namespace is reserved |
| `credential_in_request` | document carries credential material |

### Operational notes

- The scan is always live; a stale document cannot be replayed as input.
- Full scans read nodes/pods/resourceclaims/resourceslices/storageclasses/CSVs. Scan credentials need read access only; the deploy needs the usual instance permissions.
- Results DB on the launcher defaults to `$RECIPE_DB_PATH` (`/mnt/storage/recipe-runs.db`); set it before first apply.
- Never put credentials in `recipe`; put them in the launcher registry or a kubeconfig **path**.

---

## Cluster Scan (`serveit.cluster-scan` v1)

External consumers can ask ServeIt Studio to scan a target cluster and return the **entire cluster** as a YAML document. This is read-only inventory: no prerequisites, model downloads, pods, or claims are created, and nothing is deployed. The scan always runs live against the target; it never replays cached data.

Use this when you want ServeIt's cluster understanding (GPU/TP feasibility, RDMA/fabric detection, storage coverage, infra versions) without running a benchmark.

### Document

```yaml
contract: serveit.cluster-scan
version: 1
scanned_at: 2026-12-22T10:15:30+00:00
target: {cluster: my-registered-cluster}
provider: {cloud: example-cloud, cpu_model: AMD EPYC, host_model: Example HGX}
totals:
  total_gpus: 16
  gpu_node_count: 2
  node_count: 2
  max_gpus_per_node: 8
  min_gpus_per_node: 8
  gpus_per_node: {gpu-001: 8, gpu-002: 8}
  total_gpu_memory_gb: 1280
  gpu_memory_per_gpu_mb: 81920
  total_cpu_cores: 192
  total_memory_gb: 2048
rdma:
  has_rdma: true
  rdma_capable_nodes: 2
  network_interfaces_by_type: {roce: 2}
  network_interfaces_by_vendor: {mellanox: 2}
gpu:
  model: H100-80GB-HBM3
  vendor: NVIDIA
  memory_per_gpu_mb: 81920
  type: nvidia.com/gpu
  tp_options: [1, 2, 4, 8]
  multi_node_tp_options: [16]
  max_tp: 8
fabric:
  total_network_interfaces: 2
  nic_models: [ConnectX-7]
  nic_speeds: {mlx5_0: 200.0}
storage_classes:
  - {name: fast-nvme, provisioner: kubernetes.io/no-provisioner, is_local: true, gpu_nodes_covered: 2}
infra_versions: {ocp: 4.18.1, gpu_operator: 24.6.0}   # CLI and launcher/instance paths
infra_warnings: []                                     # present only when missing CRDs found
gpus_in_use: 0                                            # 0 when none allocated; null when unreadable
gpus_available: 16
pvcs:                                                   # PVCs in the scanned namespace
  namespace: serveit
  total: 3
  by_phase: {Bound: 3}
  by_storage_class: {nfs-rwx: 2, lvms-vg-gpu-node: 1}
  total_capacity_gib: 6144
  items:
    - {name: serveit-cache, phase: Bound, capacity: 4Ti, capacity_gib: 4096,
       storage_class: lvms-vg-gpu-node, volume: pvc-..., access_modes: [ReadWriteOnce]}
nodes:
  - {name: gpu-001, gpus: 8, gpu_model: H100-80GB-HBM3, gpu_memory_mb: 655360,
     cpu_cores: 96, memory_gb: 1024, has_rdma: true,
     rdma_devices: [mlx5_0], network_interfaces: [...], labels: {...},
     status: Ready, numa_nodes: 2, gpu_memory_source: nvidia-label}
```

#### Semantics

- `totals.gpu_memory_per_gpu_mb` is the fleet average used for sizing estimates; `nodes[].gpu_memory_source` is `nvidia-label` / `coreweave-label` (verified), `estimated` (GPU node, label missing, model-map fallback), or `no-gpu` (GPU-less node) — do not treat `estimated` rows as authoritative; `no-gpu` means the field is meaningless for that node.
- `tp_options` are powers of two up to `max_gpus_per_node`; `multi_node_tp_options` span nodes only with RDMA; both are feasibility hints, not a scheduling guarantee.
- `storage_classes` includes every scanned class; `gpu_nodes_covered` and `is_local` indicate GPU-node PV availability and hostPath local disks.
- `infra_versions` is emitted by the CLI and the launcher/instance surfaces (it requires CSV reads).
- `pvcs` lists PVCs in the scanned namespace (the CLI/instance path scans `--namespace`; the launcher path scans the cluster's target namespace). `items` is capped at 200 entries; counts in `by_phase`/`by_storage_class` are exact. This answers "can I stage the model cache here" questions — it is not a cluster-wide PVC inventory.
- `gpus_in_use`/`gpus_available` are `null` when pods or ResourceClaims cannot be listed; 0 when nothing is allocated.
- `scan_warning` appears only when the scan degraded (limited permissions); treat a document carrying `scan_warning` as incomplete.
- The document contains node names, labels, NIC models and internal addresses. Treat it as internal inventory; do not publish it.

> **Warning:** This document contains node names, labels, NICs, and internal topology. Treat it as internal inventory — do not publish it or check it into public repos.

### Surfaces

#### CLI — direct cluster scan (needs a kubeconfig)

```bash
# full YAML document to stdout
python -m core.system_scanner --namespace serveit --kubeconfig ~/.kube/my-cluster.kubeconfig --format yaml
# write to file
python -m core.system_scanner --format yaml --output cluster.yaml
```

#### Launcher CLI — registered cluster (preferred; no kubeconfig handling)

```bash
python3 -m cli.inftune cluster scan my-registered-cluster --format yaml --output cluster.yaml
```

The registered cluster must be reachable with its stored scan credentials. The YAML path performs a live scan and also refreshes `scan_data`; the default `--format json` behavior is unchanged (summary table + DB cache).

#### Launcher REST — service-to-service

```
GET  /api/clusters/<id>/scan?format=yaml   # live scan, application/yaml
POST /api/clusters/<id>/scan               # same; body {"format": "yaml"} returns YAML
GET  /api/clusters/<id>/scan               # cached JSON summary (unchanged)
```

`GET …?format=yaml` never returns the cached document; it scans live and does not overwrite `scan_data`. `POST` always refreshes `scan_data`.

#### Instance REST — inside a ServeIt instance

```
POST /api/scan?format=yaml       # or body {"format": "yaml"}
```

Returns `application/yaml`. JSON behavior is unchanged. The launcher's default instance key (`jobs` scope) permits this call; a `read`-scope key does not.

#### MCP — `scan_cluster`

Launcher MCP: `scan_cluster(cluster_id, format="yaml")` returns YAML text. Instance MCP: `scan_cluster(format="yaml")` returns YAML text (validated to contain the contract marker); `format="json"` (default) keeps the existing GPU-count validation. The launcher's default key and `operate`-scope keys may call `scan_cluster`; `read` and `benchmark` keys may not.

### Errors

| Surface | Failure mode |
|---|---|
| Launcher GET | 404 unknown/unowned cluster; 502 scan failed (permissions, unreachable) |
| Launcher POST | 404 unknown cluster; 502 scan failed; cached JSON error body otherwise |
| Instance | 500 with `{"error": ...}` JSON |
| CLI | non-zero exit with a human-readable error |

### Validation checklist for consumers

1. `contract == serveit.cluster-scan` and `version == 1`.
2. `scanned_at` is fresh enough for your use (the scan is live, but a cached document is not produced by these surfaces).
3. No `scan_warning`, or treat the document as partial.
4. `nodes[].gpu_memory_source` is `nvidia-label`/`coreweave-label` before using VRAM-dependent math; `estimated` means the scanner could not verify it (model-map fallback); `no-gpu` means the node has no GPUs.
5. `totals.gpu_node_count > 0` and `totals.total_gpus > 0` before sizing anything.

---

## Benchmark Job (`serveit.benchmark-job` draft v1)

This contract lets any client submit a benchmark job to a ServeIt instance. It preserves role-specific engine values and their `evaluated`, `requested`, `backend-default`, and `not-modeled` sources. The submitted document is preserved as canonical JSON.

**Limited aggregate and split P/D execution paths are enabled.** The adapter bypasses the optimizer and saved wizard state, verifies the deployed router bytes and running vLLM package version, and returns a durable run ID. Unsupported fields and modes remain blocked with HTTP 409; assessment is not a hardware-capacity check.

### API

Use an authenticated instance session or its MCP bearer key. Launcher users can use the same API under `/api/instances/{instance_id}/benchmark-jobs`; the launcher authorizes the user and forwards to the instance without exposing the instance credential. The instance's `GET /api/version` advertises the draft contract and `execution_supported: true` for the subset below.

| Method | Standalone instance path | Effect |
|---|---|---|
| POST | `/api/benchmark-jobs/validate` | Validate and assess without storing or running |
| POST | `/api/benchmark-jobs` | Store the job; 201 if new, 200 for an identical retry, 409 if the same ID has different contents |
| GET | `/api/benchmark-jobs/{request_id}` | Retrieve the preserved document and current assessment |
| DELETE | `/api/benchmark-jobs/{request_id}` | Delete a non-running handoff |
| POST | `/api/benchmark-jobs/{request_id}/start` | Atomically reserve the instance and start; 202 with `run_id`, or 409 with blockers |
| GET | `/api/benchmark-jobs/{request_id}/measurements` | Return the correlated measurement bundle |

The launcher provides the same suffixes under `/api/instances/{instance_id}/benchmark-jobs`. Both hosted MCP servers expose `validate_benchmark_job`, `prepare_benchmark_job`, `get_benchmark_job`, `start_benchmark_job`, `get_benchmark_job_measurements`, and `delete_benchmark_job`. The maximum request is 1 MiB. Documents are stored in the instance database; do not include credentials or raw prompts. Normal backup access rules apply.

Launcher vs instance paths:

| Caller | Base path |
|---|---|
| Standalone instance (session or `Authorization: Bearer <instance credential>`) | `https://<instance-route>/api/benchmark-jobs` |
| Via launcher (session cookie, launcher authorizes and forwards) | `https://<launcher-route>/api/instances/{instance_id}/benchmark-jobs` |

#### Use a job file in the instance UI

Open the instance and select **Benchmark job** in the sidebar. Choose a JSON job file to validate it, inspect the blockers and warnings, then select **Prepare job** and **Start benchmark**. Use **Refresh status** to follow the run and **Download measurements** after it ends. Preparation and starting are separate actions. If validation reports blockers, correct the source job and load a new file; a changed document needs a new request ID.

#### Quick start: MCP

1. Connect to the instance MCP endpoint at `https://<instance-route>/mcp` with a short-lived instance credential of `benchmark` or `operate` scope. For a launcher-managed instance, the launcher can issue this credential through `POST /api/instances/{instance_id}/api-key`. Alternatively connect to `https://<launcher-route>/mcp` using the launcher session cookie as a bearer credential.
2. Supply a complete job document, including its `engine` object, workload, runtime and router bytes. The example below shows the required shape. Use a new `request_id` for each distinct document.
3. Call the tools in this order. The examples show **tool names and argument objects**, as passed by an MCP client; they are not shell commands.

| Step | Instance MCP arguments | Purpose |
|---|---|---|
| `validate_benchmark_job` | `{"document": <job object>}` | Read `ready_to_execute`, `blockers` and `warnings`; no job is stored |
| `prepare_benchmark_job` | `{"document": <job object>}` | Store the same document; inspect `assessment`. This does not start it |
| `start_benchmark_job` | `{"request_id": "benchmark-example-001"}` | Start an executable job and retain the returned `run_id` |
| `get_benchmark_job` | `{"request_id": "benchmark-example-001"}` | Poll `status` until `completed`, `failed`, `stopped` or `interrupted` |
| `get_benchmark_job_measurements` | `{"request_id": "benchmark-example-001"}` | Retrieve the correlated `bundle` after completion |
| `delete_benchmark_job` | `{"request_id": "benchmark-example-001"}` | Optionally remove a non-running handoff |

For the launcher MCP, add `"instance_id": 17` to **each** argument object, replacing 17 with an accessible instance ID from `list_instances`. For example: `{"instance_id": 17, "request_id": "benchmark-example-001"}`. The launcher MCP uses the launcher session and does not need an instance key.

`ready_to_execute: true` means the document passes the current compatibility assessment; it does not reserve GPUs or guarantee a successful run. Resolve blockers before starting and inspect the job's `error` and run logs if it fails. This is a single exact benchmark, not the multi-candidate optimizer.

### Example aggregate document

Save the JSON below as `job.json`. The image digests and router metadata are **illustrative placeholders**, not runnable image references or a validated EPP configuration. Replace them with your real digest-pinned images and actual EndpointPickerConfig content before execution. The tiny router shown here only demonstrates the document shape; it is not a working scheduling policy. The illustrative role values must also be replaced with the values and sources you intend to validate.

```json
{
  "contract": "serveit.benchmark-job",
  "version": 1,
  "request_id": "benchmark-example-001",
  "mode": "exact_validation",
  "engine": {
    "model": "Qwen/Qwen2.5-0.5B-Instruct",
    "backend": "vllm",
    "backend_version": "0.23.0",
    "mode": "agg",
    "agg": {
      "replicas": {"value": 1, "source": "evaluated"},
      "tensor_parallel_size": {"value": 1, "source": "evaluated"},
      "pipeline_parallel_size": {"value": 1, "source": "evaluated"},
      "data_parallel_size": {"value": 1, "source": "evaluated"},
      "context_parallel_size": {"value": 1, "source": "evaluated"},
      "decode_context_parallel_size": {"value": 1, "source": "evaluated"},
      "moe_tensor_parallel_size": {"value": 1, "source": "evaluated"},
      "moe_expert_parallel_size": {"value": 1, "source": "evaluated"},
      "max_model_len": {"value": 4096, "source": "evaluated"},
      "max_num_seqs": {"value": 8, "source": "evaluated"},
      "max_num_batched_tokens": {"value": 4096, "source": "evaluated"},
      "block_size": {"value": 16, "source": "evaluated"},
      "gpu_memory_utilization": {"value": 0.9, "source": "evaluated"},
      "enable_prefix_caching": {"value": true, "source": "evaluated"},
      "enable_chunked_prefill": {"value": true, "source": "evaluated"},
      "kv_cache_dtype": {"value": null, "source": "backend-default"},
      "quantization": {"value": null, "source": "backend-default"},
      "extra_args": [],
      "env": {}
    },
    "prefill": null,
    "decode": null,
    "router": {"policy": "example", "path": "router.yaml", "sha256": "0000000000000000000000000000000000000000000000000000000000000000"}
  },
  "router_config": {"content": "apiVersion: llm-d.ai/v1alpha1\nkind: EndpointPickerConfig\nplugins: []\n"},
  "workload": {
    "kind": "synthetic",
    "input_tokens": 128,
    "output_tokens": 32,
    "rate_type": "concurrent",
    "concurrency": 2,
    "max_requests": 20
  },
  "runtime": {
    "model_image": "registry.example/vllm@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "scheduler_image": "registry.example/epp@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "network_type": "eth0"
  }
}
```

> **Warning:** Image digests above use `registry.example` placeholders and a zeroed `sha256`. They do not correspond to runnable images. The zero digest deliberately does not match the illustrative router, so the document must be updated before validation.

Set `router_config.content` to the **exact UTF-8 bytes** of the actual EPP configuration and set `engine.router.sha256` to their SHA-256. For example, given the selected `router.yaml`, this updates `job.json` without changing the router's trailing newline:

```bash
python3 -c 'import hashlib,json,pathlib; p=pathlib.Path("job.json"); j=json.loads(p.read_text()); b=pathlib.Path("router.yaml").read_bytes(); j["router_config"]["content"]=b.decode("utf-8"); j["engine"]["router"]["sha256"]=hashlib.sha256(b).hexdigest(); p.write_text(json.dumps(j, indent=2)+"\n")'
```

#### Adapting the example for P/D over RDMA

Supply `prefill` and `decode` role objects with their independent values and sources. For a shape example, starting from the aggregate document above, this command creates `job-pd.json` with two one-GPU roles:

```bash
python3 -c 'import copy,json,pathlib; p=pathlib.Path("job.json"); j=json.loads(p.read_text()); j["request_id"]="benchmark-pd-example-001"; e=j["engine"]; e["mode"]="disagg"; e["prefill"]=e.pop("agg"); e["decode"]=copy.deepcopy(e["prefill"]); j["runtime"].update(network_type="dra", dra_device_class="composite-gpu-nic-pair", dra_resource_key="composite.dra.io/gpu-nic-pair", kv_connector="NixlConnector", sidecar_image="registry.example/sidecar@sha256:"+"c"*64); pathlib.Path("job-pd.json").write_text(json.dumps(j, indent=2)+"\n")'
```

Replace the example sidecar with a real digest-pinned image and use the actual P/D EndpointPickerConfig and matching digest, as shown above. Select `eth0` instead of `dra` for the Ethernet fallback and omit the two DRA fields. Verify the cluster's GPU/NIC allocations and UCX transport when claiming RDMA. See the prerequisites below for matching role settings and GPU allocation.

#### REST equivalent

Using an existing launcher session cookie file and replacing the route and instance ID, the same aggregate document can be validated and run as follows:

```bash
LAUNCHER='https://<launcher-route>'
INSTANCE_ID=17
REQUEST_ID='benchmark-example-001'
BASE="$LAUNCHER/api/instances/$INSTANCE_ID/benchmark-jobs"

curl --fail-with-body -b cookies.txt -H "Origin: $LAUNCHER" -H 'Content-Type: application/json' --data-binary @job.json "$BASE/validate"
# Check ready_to_execute, blockers and warnings before continuing.
curl --fail-with-body -b cookies.txt -H "Origin: $LAUNCHER" -H 'Content-Type: application/json' --data-binary @job.json "$BASE"
curl --fail-with-body -b cookies.txt -H "Origin: $LAUNCHER" -H 'Content-Type: application/json' -d '{}' "$BASE/$REQUEST_ID/start"
curl --fail-with-body -b cookies.txt "$BASE/$REQUEST_ID"
# Poll the preceding command until status is completed, then retrieve results.
curl --fail-with-body -b cookies.txt "$BASE/$REQUEST_ID/measurements"
```

The `REQUEST_ID` must match the document. For a standalone instance, use the same suffixes at `https://<instance-route>/api/benchmark-jobs` with an authenticated session or `Authorization: Bearer <instance credential>` header.

### Document field definitions

The top-level object contains:

- `contract`: `serveit.benchmark-job`; `version`: `1`.
- `request_id`: stable client-generated idempotency key.
- `mode`: `exact_validation`.
- `engine`: the complete engine object: `model`, `backend`, `backend_version`, `mode` (`agg` or `disagg`), role objects (`agg` or `prefill` and `decode`), and optional `router` metadata. Each role contains engine fields as `{ "value": ..., "source": ... }`; `extra_args` and `env` are preserved and assessed. Unsupported fields are rejected.
- `workload`: `kind` (`synthetic`, `dataset`, `trace`), `input_tokens`, `output_tokens`, `rate_type`, and exactly one of `duration_seconds` or `max_requests`. Concurrent load uses `concurrency`; constant and Poisson load use `requests_per_second`. Optional fields include `prefix_tokens`, `prefix_count`, `turns`, `dataset`, `trace`, `distributions`, and `additional`.
- `runtime`: optional `model_image`, `scheduler_image`, `network_type`, `kv_connector`, `sidecar_image`, and `additional`. Exact validation requires digest-pinned model and scheduler images and a verified backend version.
- `router_config`: optional `{ "content": "<EndpointPickerConfig YAML>" }`. If present, its UTF-8 SHA-256 must match `engine.router.sha256`. A digest or policy name alone does not supply the configuration.
- `prediction`, `provenance`, and `requirements`: optional objects retained for later comparison and compatibility checks. Their contents are not yet evaluated against live cluster capacity.

The assessment's `mapped` entries mean a value can be represented in the handoff; they do not assert it has been deployed. `warnings` identify unknown or unverified values; `blockers` explain why execution is unavailable. Assessment is recomputed on retrieval, so a future executor can report newly supported capabilities without changing the original job or its digest.

### Executable subset and prerequisites

- One aggregated vLLM replica, or one prefill and one decode replica; pipeline and context parallelism 1. Expert parallelism is supported when its width is TP × DP. Split data-parallel roles must use matching TP and DP. Aggregate DP > 1 remains blocked until per-rank pool routing is verified.
- For each role, explicit model length, batch/sequence limits, and block size. GPU memory fraction, prefix caching, and chunked prefill are rendered when specified; unknown values leave the setting to the pinned backend and remain unverified. Unsupported arguments, explicit quantization, and false boolean flags are rejected.
- Digest-pinned model and scheduler images, exact vLLM package version, and a complete digest-matching EndpointPickerConfig. The image version and live ConfigMap bytes are checked before measurement; the router config is not rewritten. The model weights must already be present on the model cache PVC (default `serveit-cache` or per-node derived caches).
- The P/D adapter requires `runtime.kv_connector: NixlConnector` and a digest-pinned `runtime.sidecar_image`. Prefill and decode must use the same model context and block size; per-role batch limits and GPU memory fractions are retained. Ethernet-mode P/D was verified with NIXL over UCX TCP and CUDA transports.
- For a GPU/NIC DRA allocation, set `runtime.network_type` to `dra`, `runtime.dra_device_class` to `composite-gpu-nic-pair`, and `runtime.dra_resource_key` to `composite.dra.io/gpu-nic-pair`. This requires the cluster's composite DRA admission webhook and paired devices. Verify the allocated interfaces and actual UCX transport for the environment.
- Synthetic, single-turn, concurrent workload with duration or request count; no prefix, distributions, datasets, traces, or unevaluated requirements.
- The launcher instance must have an explicitly assigned GPU node and enough preset GPUs. The caller is responsible for hardware compatibility and model revision selection; those are not yet verified. Admission, model templates, and GuideLLM behavior can still affect results, so the measurement bundle does not claim a fully verified effective configuration.

### Job statuses

| Status | Meaning |
|---|---|
| `prepared` | stored and assessable; not yet started |
| `running` | reservation held; benchmark in progress |
| `completed` | benchmark finished; measurements available |
| `failed` | execution failed; inspect `error` and run logs |
| `stopped` | stopped by caller |
| `interrupted` | interrupted by instance (preemption, restart) |

Repeated starts return the existing run rather than launching a second one. A failed or interrupted job is not automatically retried: submit a new request ID. Simulation remains a separate BLIS workflow and must not be confused with a measured GPU result.

---

## Measurement Export (`serving-measurement` v1)

The report's **Export measurements** link downloads the selected run from `GET /api/runs/<run_id>/measurements`. The endpoint requires the normal instance session. It reads the database and does not alter runs or artifacts. Its allowlisted output follows `schemas/serving-measurement-v1.schema.json`; this is a draft integration contract for external consumers.

### Endpoint

```
GET /api/runs/<run_id>/measurements
GET /api/runs/<run_id>/measurements?include_simulated=true
```

- `run_id` is the run identifier returned by recipe or benchmark-job execution (e.g., `42` from `POST .../apply-recipe` 202 response).
- Simulation rows are excluded by default; `?include_simulated=true` includes them with their explicit provenance.
- The endpoint requires the normal instance session (or launcher-forwarded session).
- Launcher path for recipe runs: `GET /api/clusters/<id>/apply-recipe/<run_id>/measurements` (same bundle; `?include_simulated=true` to include BLIS rows). Benchmark-job path: `GET /api/benchmark-jobs/{request_id}/measurements` (and `GET /api/instances/{instance_id}/benchmark-jobs/{request_id}/measurements` via launcher).

Each entry describes one current `test_configurations` row and is tagged `measured` or `simulated`. Failed tests remain visible with their status and missing metrics. The current table retains its selected attempt, not necessarily every historical attempt; this export does not imply a complete attempt history.

### Field semantics

| Field / group | Notes |
|---|---|
| Latency `*_ms` | milliseconds |
| Throughput (requests) | requests/second |
| Throughput (tokens) | tokens/second |
| Requested workload / engine settings | separate from actual measurements; they reflect what was requested |
| `effective_config` | `null` until deployed engine settings can be established reliably |
| Hardware | unknown because stored hardware scans are not linked to specific runs |
| Serving image, EPP config digest, plugins | when present, from captured deployed data; raw configuration is not exported |
| Stop conditions | distinguish configured duration from actual duration and trace exhaustion |
| `p99` vs `p999` | parser now uses actual GuideLLM `p99` percentile. Historical rows created before this correction may contain `p999` in fields labelled `p99`; a missing `p99` is reported as `null` rather than substituted with `p999` |

### Empty bundle handling

An exact benchmark job can complete with some errored or incomplete requests; inspect `measurements.requests` before interpreting its performance. A job that fails before a test result is stored can have an empty measurement bundle; its job status and error remain available through the benchmark-job API. Missing data is `null`, not an invented value.

### Sensitivity note

The bundle excludes raw prompts, logs, manifests, node names and credentials. Model names, image references, run and row IDs and measurement values are still potentially sensitive; review them before sharing. The export is not automatically ingested into public datasets or a classifier, and records should not be treated as comparable solely because they appear in the same bundle.

Schema: [`schemas/serving-measurement-v1.schema.json`](../schemas/serving-measurement-v1.schema.json)

---

## Examples index

All examples live in `docs/examples/recipe/` and are CI-validated (guaranteed to parse):

| File | Description |
|---|---|
| [`skeleton.yaml`](examples/recipe/skeleton.yaml) | Every commonly used key of a `serveit.recipe-request` document. Copy and edit. Covers `target`, `run`, `requires`, `recipe` workload, run control, `single_test_*`, optimization search space, `advanced_vllm`, EPP, networking/storage, and LoRA. Demonstrates `dry_run: true` starter pattern |
| [`single-test-h100.yaml`](examples/recipe/single-test-h100.yaml) | Single aggregated deployment, one benchmark. Validates the whole path before committing to a full optimization. Uses `single_test_architecture: aggregated`, `single_test_tp: 8`, `zai-org/GLM-5.3`, `H100`-class sizing, `warmup`/`advanced_vllm`/`epp_preset` |
| [`pd-optimization.yaml`](examples/recipe/pd-optimization.yaml) | Prefill/Decode disaggregation, full optimization search (TP calibration → split search → winners). `mode: optimization`, `objective: pd_only`, `allow_asymmetric_tp`, `pd_search_mode: smart`, `speculative_preset: glm53`, prefix-cache realism, `shared_device` RDMA, per-node storage |
| [`dpep-optimization.yaml`](examples/recipe/dpep-optimization.yaml) | DPEP (Data Parallel + Expert Parallel) optimization for MLA MoE models. `objective: dpep_only`, TP=1, DP per node, EP across nodes, `all2all_backend: deepep_low_latency`, `cpu_offload_gb`, per-node storage |

To run any example:

```bash
# Dry-run first — validate + scan + feasibility, no deployment
serveit apply docs/examples/recipe/skeleton.yaml --dry-run

# Full run via launcher
serveit apply docs/examples/recipe/single-test-h100.yaml --output results.json
```

---

## References

- **Engine options (complete list):** [`reference.md#get-engine-options`](reference.md#get-engine-options) — authoritative list of every `recipe.engine:` key accepted by `serveit.recipe-request` v1
- **Live endpoint:** `GET /api/engine-options[?model=<hf_id>]` — same registry as the doc, returned as JSON; `?model=` enriches with per-model `availability` + `capabilities` from `core/vllm_capabilities.py` (v1→v2 added these fields). `GET|POST /api/capabilities` is the same matrix with optional `model_config` passthrough.
- **MCP tool:** `list_engine_options` — same registry, callable from Launcher MCP and Instance MCP
- **Schemas:** `schemas/serving-measurement-v1.schema.json` (measurement bundle)
- **Related:** [`reference.md`](reference.md) — API, MCP, and engine-options reference; [`cluster-setup/README.md`](cluster-setup/README.md) — cluster RBAC and deployment prerequisites
