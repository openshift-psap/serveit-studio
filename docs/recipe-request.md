# Recipe requests (`serveit.recipe-request` v1)

An external caller sends ServeIt Studio a **recipe request** —
a YAML or JSON document — and ServeIt applies it to a specific target cluster:

1. validate the document,
2. scan the target cluster live,
3. check feasibility (`requires`, PD/EP RDMA gate) — fail closed with blockers,
4. deploy and benchmark, or run the full optimization search,
5. persist the run and expose measurements via the existing run API/CLI.

For the scan-only capability (cluster inventory as YAML, no deployment), see
`docs/cluster-scan.md`. Executable, annotated examples live in
`docs/examples/recipe/` (`single-test-h100.yaml`, `pd-optimization.yaml`,
`dpep-optimization.yaml`, `skeleton.yaml`). The examples are part of the test
suite and are guaranteed to parse. Every engine option accepted in a
`recipe.engine:` block is listed in [engine-options.md](engine-options.md)
(generated from the same registry the API and MCP expose:
`GET /api/engine-options`, `list_engine_options`).

## Surfaces

| Surface | Call | Best for |
|---|---|---|
| CLI | `serveit apply <request.yaml> [--dry-run] [--output results.json]` | CI, local runs |
| Launcher REST | `POST /api/clusters/<id>/apply-recipe` | service-to-service integrations |
| Launcher MCP | `apply_recipe(cluster_id, recipe, dry_run=false)` | MCP clients |
| Instance REST | `POST /api/recipe/apply` | in-pod/user-password callers |
| Instance MCP | `apply_recipe(recipe, dry_run=false)` | in-pod MCP clients |

Launcher-registered clusters are resolved from the launcher registry — the
caller never handles cluster credentials. The **launcher** path is the
recommended one; the instance path executes only on the instance's own cluster.
For direct instance access use the launcher's default instance key (`jobs`
scope) — `read` and `benchmark` do not permit `POST /api/recipe/apply`, and
`operate` is broader than needed. For instance self-execution, omit both
`cluster` and `kubeconfig` (namespace only) and the instance runs on its own
cluster with its in-cluster credentials.

## The document

```yaml
contract: serveit.recipe-request
version: 1
request_id: my-request-001
target: {cluster: fire-athena, namespace: serveit-recipe}
run: {mode: single_test, max_gpus: 8, cleanup: true, dry_run: false}
requires: {min_gpus: 8, network: [rdma]}
recipe: {model: zai-org/GLM-5.3, goal: single_test, ...}
```

### Top level

| Key | Type | Notes |
|---|---|---|
| `contract` | string | must be `serveit.recipe-request` |
| `version` | int | must be `1` |
| `request_id` | string (optional) | `[A-Za-z0-9._-]{1,128}`; generated when omitted. Use it to correlate results |
| `target` | mapping | **required**, see below |
| `run` | mapping | **required**, see below |
| `requires` | mapping | optional feasibility gate |
| `recipe` | mapping | **required**, the workload payload |

Unknown keys, oversized documents (> 512 KB over the wire, > 20 000 values,
nesting > 24) and credential-looking keys anywhere (`password`, `token`,
`api_key`, `secret`, `authorization`, `kubeconfig`, `client-key-data`, …) are
rejected.

### `target`

| Key | Type | Notes |
|---|---|---|
| `cluster` | int or string | launcher cluster id or name (launcher path only). At most one of `cluster`/`kubeconfig` |
| `kubeconfig` | string | **path** to a kubeconfig file readable by the caller, or `SERVEIT_TARGET_KUBECONFIG`. Inline kubeconfig *content* is rejected |
| *(neither)* | — | local/self cluster with default (in-cluster) auth — instance route |
| `namespace` | string | DNS-label, ≤ 63 chars. Reserved namespaces (`default`, `kube-system`, `openshift-*`, `monitoring`, …) are rejected. Defaults to `serveit` |

### `run`

| Key | Type | Notes |
|---|---|---|
| `mode` | string | **required**: `single_test` (one deployment + one benchmark) or `optimization` (full search: TP calibration → split search → winners) |
| `objective` | string | optimizer objective for `mode: optimization`. One of `ttft`, `throughput`, `full_coverage` (alias `balanced`), `aggregated_only`, `pd_only`, `ep_only`, `dpep_only`, `long_run`. Defaults to the recipe's `goal` |
| `max_gpus` | int | hard ceiling for this request (1–4096) |
| `cleanup` | bool | defaults `true`. Tears the deployment down after the run |
| `dry_run` | bool | defaults `false`. `true` = validate + scan + feasibility report; **nothing is deployed** |
| `max_duration` | int (seconds) | overrides `test_duration` |

### `requires` — checked against the live scan before anything deploys

| Key | Type | Notes |
|---|---|---|
| `min_gpus` | number | against GPUs *available* (total minus in-use when readable) |
| `gpu_memory_gb` | number | per-GPU VRAM |
| `gpu_model` | string | case-insensitive substring of the scanned model (e.g. `H100`) |
| `network` | list | only `rdma` is supported |

Any unsatisfied requirement → `blocked` with structured `blockers`
(see **Blockers** below). No run row is created.

### `recipe` — the workload payload

`recipe` carries the same keys as the in-product wizard config (see
`recipes/*.yaml` and `docs/examples/recipe/`). It is normalized
(`model_name`→`model`, `objective`→`goal`, `qps`→`users` for non-constant
rates; internal `_*` keys dropped) and then applied on top of engine defaults.
`model` is required.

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
| `prefix_cache_groups` | int | 5 | |
| `structured_prefix` | bool | false | |
| `workload_mode` | string | `synthetic` | currently `synthetic` (WekaTrace exists in-product only) |
| `turn_delay` / `turn_delay_stdev` / `turn_delay_min` / `turn_delay_max` | number | — | inter-turn delay (s) |
| `num_users` clamping for constant rate: `qps` wins |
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
| `allow_intra_node_pp` | bool | false | same-node TP×PP candidates (whole pod fits one node, e.g. TP4×PP2) with or without RDMA; replaces the multi-node PP tier. PP test configs get speculative decoding stripped (vLLM cannot combine PP with speculative decoding). Ignored in BLIS mode — PP is excluded from the simulated plan |
| `allow_asymmetric_tp` | bool | false | PD asymmetric TP (MLA builds only) |
| `asymmetric_allow_decode_gt_prefill` / `asymmetric_allow_prefill_gt_decode` | bool | true |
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
| `epp_default_version` | string | `auto` | `auto`/`3.5`/`3.6` era selection |
| `epp_calibrate_affinity` | bool | false | measure + set workload-aware maxTTFTPenaltyMs |
| `epp_benchmark` | bool | false | sweep multiple EPP strategies |
| `epp_max_evals` | int | 12 | EPP search budget |

`engine:` (equivalently, individual wizard keys at the top level — see the
storage table above) also accepts these internal sizing options, discoverable in
`GET /api/engine-options` / `list_engine_options`: `headroom` (float),
`memory_reserve_pct` (float), `skip_asymmetric_mla_tp` (bool),
`per_node_storage` (bool), `node_nfs_pvcs` (list),
`warmup_enabled` (bool) and `warmup_duration_s` (float).

**Advanced vLLM (`advanced_vllm`)**

Each vLLM knob is a `{mode, value}` pair: `mode: auto` (upstream default),
`mode: custom` (value verbatim) or `mode: on|off` (booleans). Unknown knobs
are ignored. `advanced_vllm_custom_enabled: false` strips all custom tuning.
Common knobs: `max_model_len`, `block_size`, `gpu_memory_utilization`,
`all2all_backend` (`deepep_low_latency`, `deepep_high_throughput`, `nixl`),
`kv_cache_dtype`, `dtype`, `enable_prefix_caching`, `enable_chunked_prefill`,
`enable_dbo`, `enable_expert_parallel`, `speculative_*`, `max_num_seqs`,
`max_num_batched_tokens`, `cpu_offload_gb`, `headroom`, `memory-reserve-pct`.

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
| `lora_sweep_enabled` / `lora_sweep_levels` / `lora_sweep_count` / `lora_sweep_step` | | adapter-count sweep (Step 14) |

## Execution semantics

- `dry_run: true` scans the target live and returns a feasibility report.
  Nothing is deployed and no run row is created. Always start here.
- `single_test` deploys exactly one configuration and benchmarks it once.
- `optimization` runs the full recipe search. Duration is model/config
  dependent — hours for GLM-5.3-class models. Poll `run_id` via the run APIs.
- Both modes go through the same `RecipeOptimizer` → blocking, one run at a
  time per instance. The launcher returns **202** immediately and runs in the
  background; the instance returns **202** likewise.
- `cleanup: true` tears the deployment down after the run. GAIE prereqs and
  the model-cache PVC are shared and intentionally left in place.
- Before any GPU workload is created, a **model-download stage** ensures the
  recipe's model is present in the run's model cache (see below). If it
  fails, the run aborts at stage `model-download` and no vLLM pods are ever
  created.
- Results are written to the SQLite DB configured by the CLI `--db` (default
  `/mnt/storage/serveit.db`) or, for the launcher API, `$RECIPE_DB_PATH`
  (default `/mnt/storage/recipe-runs.db`).

## Model staging (real runs)

Real-GPU pods run `HF_HUB_OFFLINE=1` against the model cache — nothing pulls
weights at pod start. Since this applies to recipe runs too, every non-BLIS
run goes through a model-download stage first:

1. The cluster scan runs (as it always did) and the recipe's feasibility
   gate passes.
2. The PVCs named in the document are selected and — if missing — created:
   - `local_disk_path` set → one privileged hostPath staging job **per GPU-ready
     node** (fan-out with `nodeSelector`; the vLLM pods mount the same path on
     their own node), no PVC.
   - `per_node_storage: true` — the per-node PVC list is **derived
     automatically**, never hand-listed: a stated `storage_class` covers
     every GPU node (PVC suffix from the node name, e.g. `nfs-rwx` →
     `model-cache-66lrw`/`model-cache-k6qsd`); otherwise `nfs-<suffix>`
     classes are matched to node names, otherwise the first RWX
     distributed-filesystem class is used. Same algorithm as the UI's
     per-node detection. An explicit `node_nfs_pvcs` list wins over
     derivation. Missing PVCs are created and awaited Bound; the shared
     results PVC (`pvc_name`) is ensured too; one download job per node PVC.
     Derivation failure → loud warning + shared-PVC fallback (the UI's
     behavior).
   - Otherwise → the shared `pvc_name` (default `serveit-cache`): a Bound
     PVC is used as-is; a missing PVC is created when `storage_class` is
     declared (e.g. `nfs-rwx`); a Pending PVC fails the stage with the WHY.
   NFS download jobs render `securityContext.runAsUser/runAsGroup` pinned to
   the namespace's OpenShift uid-range start, plus a supplemental group for
   the export tree's gid by default (`DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS`,
   default `1001020000`, `''` disables) so `huggingface_hub`'s `.locks`
   mkdir succeeds against group-writable exports — no server-side chown
   required. See `docs/nfs-model-cache-ownership.md`. The job image defaults
   to this repo's workload image (`DOWNLOAD_JOB_IMAGE` overrides).
3. The same download-job machinery as the Step-3 UI flow stages the model
   (`snapshot_download`; an already-staged model no-ops). A user token on the
   recipe is staged in a job-scoped Secret; without one the cluster
   `llm-d-hf-token` fallback is used. BLIS/aisim runs skip staging entirely.
4. If staging fails, the run aborts at stage `model-download` with the WHY
   (e.g. an NFS export that rejects the job's writes) — no GPU pods are
   created and the failure is visible on the run row and in the run log.

The stage can take a while for an unstaged large model; poll the run as
usual — `notes` shows "Staging model …" until it completes.

## Responses

`POST .../apply-recipe` success (202):

```json
{"run_id": 42, "run_name": "recipe-req-abc", "request_id": "req-abc",
 "status": "running", "poll": "/api/clusters/7/apply-recipe/req-abc"}
```

`dry_run` success (200): `{"status": "ok"|"blocked", "request_id": …,
"dry_run": true, "blockers": [...], "hardware": {...}}`

Errors:

| HTTP | Meaning |
|---|---|
| 400 | document failed validation (`code` in body: `contract_mismatch`, `unknown_key`, `credential_in_request`, `reserved_namespace`, `invalid_mode`, …) |
| 403 | target permission precheck failed (launcher, non-dry-run) |
| 409 | feasibility blockers (body carries `blockers`), or a run is already in progress (instance) |
| 413 | body > 512 KB |
| 502 | scan failed, or preparation failed before deployment |

Poll with `GET /api/clusters/<id>/apply-recipe/<request_id>` →
`{"run_id": …, "status": "running"|"completed"|"failed", "error": …?}`.
Measurements: `GET /api/clusters/<id>/apply-recipe/<run_id>/measurements`
(the standard measurement bundle; `?include_simulated=true` to include BLIS rows).

## Blockers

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

## Operational notes

- The scan is always live; a stale document cannot be replayed as input.
- Full scans read nodes/pods/resourceclaims/resourceslices/storageclasses/CSVs.
  Scan credentials need read access only; the deploy needs the usual
  instance permissions (see `launcher/cluster_permissions.py`).
- Results DB on the launcher defaults to `$RECIPE_DB_PATH`
  (`/mnt/storage/recipe-runs.db`); set it before first apply.
- Never put credentials in `recipe`; put them in the launcher registry or a
  kubeconfig **path**.
