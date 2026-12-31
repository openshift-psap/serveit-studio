<p align="center">
  <img src="images/serveit-logo.png" alt="ServeIt Studio" width="200">
</p>

<p align="center">
  <strong>Automated LLM inference optimization for Kubernetes</strong><br>
  Find the best-tested vLLM configuration for your hardware, model, and workload — ranked by TTFT, throughput, and GPU cost for this exact cluster.
</p>

---

ServeIt Studio deploys real vLLM instances on your cluster, sweeps configurations across aggregated, prefill/decode disaggregated (PD), expert parallel (EP) and DPEP architectures, tunes engine parameters from first principles, and returns the optimal setup — ranked by TTFT, throughput, or both. When GPUs are not available, the **BLIS simulator** runs the same search fully offline, producing deployment-ready manifests and charts.

### Table of Contents

- [Screenshots](#screenshots)
- [How It Works](#how-it-works)
- [Workload Configuration](#workload-configuration)
- [Prerequisites](#prerequisites)
- [Deployment](#deployment)
  - [Quick Start](#quick-start)
  - [Deployment Modes](#deployment-modes)
  - [Common Commands](#common-commands)
  - [Remote Clusters](#remote-clusters)
- [AI-Assisted Deployment](#ai-assisted-deployment)
  - [Setup (Claude Code / Cursor)](#setup)
  - [What the Skill Does](#what-the-skill-does)
  - [API Reference](#api-reference)
- [Network Types & Prerequisites](#network-types--prerequisites)
- [Metrics](#metrics)
- [Project Structure](#project-structure)
- [License](#license)

## Screenshots

### Multi-Cluster Launcher

Manage multiple clusters and optimization instances from a single dashboard. Each cluster shows GPU nodes, VRAM, RDMA capability, and running instances.

![Launcher Dashboard](images/launcher-dashboard.png)

### Create a New Instance

Deploy a new optimization instance to any cluster. Select GPU count, storage class, pin to specific nodes, and optionally attach a kubeconfig for a remote cluster.

![New Instance](images/new-instance.png)

### Choose Your Optimization Goal

Select from response time, throughput, balanced, or architecture-specific strategies. The **Full Configuration Sweep** and **BLIS Simulation** routes share the same light-sky hero — the simulator runs the identical pipeline without consuming GPUs.

![Optimization Goal](images/optimization-goal.png)

### Model Gallery

Browse 700+ open-source LLM models, filter by size, architecture (Dense, MoE, Code, Speculative) and quantization, or point at a custom path. A HuggingFace token is only needed for gated models.

![Model Gallery](images/model-gallery.png)

### Review & Run

Review the full configuration summary — deployment, workload, and tuning settings — then start the automated pipeline. Live console output shows progress in real time; the Recommendation tab names a winner per criterion after the run.

![Review and Run](images/review-and-run.png)

### Optimization Report — Pareto Frontier (Throughput vs Latency)

Real-GPU run #502 — `Qwen/Qwen3-30B-A3B`, prompt 30,000 (135k chars) / output 3,000 (13.5k chars), 32 users, 21 tests, 19h 47m on 16 GPUs. Pareto frontiers show the best achievable trade-offs; points on the frontier cannot be improved on one axis without sacrificing the other. **Blue = PD/EP** (disaggregated), **Red = Aggregated** (co-located). Top-right dominates.

![Throughput vs Latency](images/report-throughput-latency.png)

### Configurations — PD & Aggregated Picks

Same run #502 — the **Configurations** tab lists the optimizer's top 5 picks per architecture (one per category: Best Balanced, Best TTFT, Best Throughput, Most Efficient, Best ITL). PD architecture: `4P×TP1+3D×TP4` wins 4 categories at 46.5 s TTFT P90; Aggregated: `8×TP2` (1.45 req/s, 699 ms TTFT P90) and `2×TP8` (600 ms, fastest TTFT). ★ = primary per-criterion recommendation.

![PD Configurations](images/report-pd-configurations.png)

### TP Calibration

Run #502 — Step 2 **Decode TP Sweep** (tokens/s/GPU bars vs ITL P90 line) and Step 3 **Prefill TP Sweep** (tokens/s/GPU vs TTFT P90). Each TP is tested with a single pod to find the minimum viable TP that fits in HBM — lower TP means fewer GPUs per pod, more replicas. Example: decode TP1 1.2k vs TP4 2.0k tok/s/GPU; prefill TP1 31k vs TP4 20.7k tok/s/GPU.

![TP Calibration](images/report-tp-calibration.png)

### Deployment Recommendation

Run #502 — the **Recommendation** tab names a winner per criterion across all architectures. Cards show throughput, GPU count (16), vLLM server tok/s, and P50/P90/P95/P99 for TTFT/E2E/ITL. Pick the deployment that matches your SLA: Best Balanced `8×TP2`, Lowest TTFT `2×TP8`, Lowest ITL `4×TP4`, Highest Throughput `8×TP2`, Most Efficient `8×TP2`.

![Deployment Recommendation](images/report-gpu-estimator.png)

> Also available: **Estimator** tab (scale tested results to a different ISL/OSL/concurrency/SLA without re-running) — see `images/report-recommendation.png` for the full card set and `docs/reference.md` for the measurement export.

## How It Works

ServeIt Studio supports these inference architectures:

| Architecture | Description | Optimizes For |
|---|---|---|
| **Aggregated** | Single vLLM pool (baseline) | Simplicity |
| **Prefill/Decode (PD)** | Separate prefill and decode pools with KV transfer via NIXL/RDMA | TTFT |
| **Expert Parallelism (EP)** | PD with expert-parallel flags for MoE models | Throughput |
| **DPEP** | Decode + Prefill + Expert Parallel (decode is TP×EP) | MoE throughput |
| **Pipeline Parallelism (PP)** | Pipeline stages for very large models (see `core/optimizer/pp_supported_models.yaml`) | Model size |

The optimizer selects which architectures to test from the **goal** (`objective` in `core/optimizer/config.py`):

| Mode | Config Value | Description |
|---|---|---|
| Response Time | `ttft` | Optimize for lowest TTFT. Tests Aggregated vs PD. |
| Throughput | `throughput` | Optimize for max req/s. Tests Aggregated vs EP. |
| Full Coverage | `full_coverage` (alias `balanced`) | Test all eligible architectures, pick winners per metric. |
| Aggregated Only | `aggregated_only` | Only aggregated configs. |
| PD Only | `pd_only` | Only prefill/decode configs. |
| EP Only | `ep_only` | Only expert-parallel configs (MoE). |
| DPEP Only | `dpep_only` | Only DPEP configs. |
| Long Run | `long_run` | Deterministic soak (90 s settle, fixed cycles) for stability. |
| Single Test | `single_test` | One exact user-specified config (arch, TP, pods). |
| Config Generator | `config_gen` | Render every deployable YAML (no tests). |
| Speculative / LoRA | auto or `engine_options` | MTP speculative decoding and LoRA adapter sweep (Step 12/14) |

### Pipeline

```
Steps 2–3  Combined TP Sweep (decode + prefill, one deploy per TP, capped max_model_len = ISL+OSL+1024)
Step  4    Cluster Capacity Analysis (GPU cost per request, sustainable throughput)
Step  5    GPU Sizing & Feasible Splits
Step  6    Aggregated Configuration Search
Step  7    PD / EP / DPEP Split Optimization (smart PD search, 1–4 tests per TP pair)
Step  8    Architecture Comparison (no new tests)
Step  9    EPP Tuning (Prometheus-derived weights, optional)
Step 10    Latency-Bounded Throughput (binary search under SLA, optional)
Step 11    Calibrated Load Validation (Little's Law, optional)
Step 12    Speculative / MTP comparison (optional)
Step 14    LoRA adapter sweep (optional)
  +       Concurrency Sweep, Cache Sweep, Long-Run soak — inside strategies as needed
```

Steps 2–3 and 6–11 deploy real workloads (or BLIS-simulated equivalents). Steps 4–5 are pure math. Strategies in `core/optimization_strategies.py` (`TTFTStrategy`, `ThroughputStrategy`, `BalancedStrategy`, `AggregatedOnlyStrategy`, etc.) orchestrate the flow. BLIS simulation adds verification gates and reuses the same charts. See `core/optimizer/pipeline.py:optimize()` and `docs/reference.md`.

### Smart Features

#### Model Intelligence
- **Config from HuggingFace** — reads `config.json` for size, dtype, MoE, hybrid attention, FP8 compatibility; handles multimodal nested configs, interleaved MoE, compressed-tensors
- **Per-role min TP** — minimum TP per role from weights + overhead + KV cache, quantization-aware
- **TP compatibility filters** — attention head divisibility, Mamba `n_groups`, FP8 block shard size, NVFP4 Marlin alignment
- **Hybrid attention detection** — Mamba/transformer, sliding window → PD KV cache policy
- **Auto-disable flags** — expert parallelism, tool-call parsers disabled when unsupported

#### Auto-Computed vLLM Parameters
- **gpu_memory_utilization** — profiled from VRAM after load or estimated; always set to prevent OOM
- **max_num_seqs** — `min(S_activation, S_kv, S_concurrency, 512)` per model/quantization
- **max_num_batched_tokens** — from measured prefill TPSG × target batch latency
- **block_size** — `next_power_of_2(sqrt(ISL+OSL))`, min 128 for PD
- **moe_dp_chunk_size**, **kv_cache_memory_bytes**, **DBO threshold** — MoE/expert-aware

#### Search & Optimization
- **Adaptive PD Search** — starts from calibration ideal split, rebalances via live `num_requests_waiting` per pod; converges in 1–4 tests
- **Smart EPP weights** — two-pass refinement from Prometheus (cache hit, queue depth, KV util) with A/B guardrail
- **Pareto front** — no other config beats it on both latency and throughput
- **Calibrated load** — per-architecture concurrency via Little's Law
- **Latency-bounded search** — binary search for max throughput under TTFT SLA
- **Asymmetric TP** — prefill and decode may use different TP (e.g., P-TP8/D-TP4); toggle in Advanced vLLM
- **Cache hit sweep** — Identical / Shared Prefix / Multi-Group at 0–100%

#### KV Cache & EPP
- **MultiConnector** — NIXL + OffloadingConnector (CPU/disk) for disaggregated KV offload (`kv_producer`/`kv_consumer`, `lazy_offload`, hostPath/NVMe tiering)
- **Disagg-aware EPP profiles** — separate prefill/decode scorer chains (`token-load-scorer`, `prefix-cache-affinity-filter` with `peakPrefillThroughput`, `active-request-scorer`, etc.); presets or custom weights

#### Infrastructure & Operations
- **Multi-cluster launcher** — one dashboard for many clusters, per-instance isolation
- **BLIS simulation** — full pipeline without GPUs; manual simulated cluster via `gpu_catalog` (H200 143771 MiB, 400 G fabric clamp) and DRA synthesis
- **Resume** — per-test resume (`completed_tests` map, `_rebuild_state_from_db`)
- **Artifact management** — guidellm JSON, Prometheus metrics, manifests per test; SQLite history (`/mnt/storage/serveit.db`, launcher `/mnt/storage/launcher.db`)
- **GPU Estimator** — scale to new ISL/OSL/concurrency/SLA without re-running
- **Report analytics** — 21 report tabs (Pareto, PD sweep, TP calibration, concurrency, EPP tuning, latency search, traffic, vLLM metrics, pod profiles, LoRA, long-run, recommendation, etc.)
- **Test Settings YAML** — submitted `serveit.recipe-request` shown in report Test Settings tab (redacted)
- **Downloadable reports** — offline HTML + `GET /api/runs/<id>/measurements` bundle (`schemas/serving-measurement-v1.schema.json`)
- **MLflow** — per-user workspaces, tags for model/llm-d version/arch/cluster
- **Wide-EP, DRA, SR-IOV, NAD** — dynamic multi-port InferencePool, DRANET and `sriov_multinic` via `multi-nic-cni`
- **Pod error detection, guidellm retry (×3 on 2–4% errors), stop-at-any-time, vanilla K8s + Prometheus auto-discovery, block-size modes, turn-dataset generator, speculative decoding**

## Workload Configuration

### Synthetic Workloads

| Parameter | Description |
|---|---|
| ISL / OSL | Average input/output tokens |
| ISL/OSL stdev/min/max | Lognormal distribution controls |
| Turns | Multi-turn conversations (1 = single-turn) |
| First Prompt Tokens (+ stdev/min/max) | Override first turn length (e.g., 160 K repo context) |
| Prefix Tokens / Prefix Count | Shared system prompt and unique prefix count (1 = max reuse) |
| `prefix_cache_hit_pct` | Target prefix cache hit rate 0–100 |
| Inter-Turn Delay (mean/stdev/min/max) | Tool-call latency simulation |
| Concurrency | Concurrent users/sessions |
| `workload_mode` | `synthetic` \| `dataset` (`dataset_source/column/max_output`) \| `corpus` (wikitext-103) \| `wekatrace` (`wekatrace_native`) |
| `parallel_workloads` | Shaped workloads: `[{isl, osl, concurrency, rate_type}]` per shape |
| `advanced_vllm` | Per-test vLLM overrides |

### Multi-Turn Conversations

GuideLLM accumulates history across turns — each turn sends all prior prompts and responses as context. Combined with `first_prompt_tokens` and `turn_delay`, this simulates agentic workloads:

```
Turn 1: [3K prefix] + [160K first_prompt] → heavy prefill
Turn 2: [3K prefix] + [160K] + [425 response] + [1500 new prompt] → cached reuse
Turn N: accumulated history grows ~1925 tokens/turn
```

Multi-turn uses `guidellm synthetic generation` directly (no `generate_turn_dataset`).

### Agentic Workload Example

Replicating the llm-d Nemotron agentic serving benchmark:

```json
{
  "isl": 1500, "osl": 425,
  "first_prompt_tokens": 160000,
  "prefix_tokens": 3000, "prefix_count": 1,
  "turns": 540,
  "turn_delay": 15, "turn_delay_stdev": 55, "turn_delay_min": 1, "turn_delay_max": 100
}
```

Shaped (parallel) alternative:

```json
{
  "parallel_workloads": [
    {"isl": 3000, "osl": 300, "concurrency": 32, "rate_type": "throughput"},
    {"isl": 500, "osl": 100, "concurrency": 8, "rate_type": "concurrency"}
  ]
}
```

## Prerequisites

- Kubernetes ≥ 1.31 with DRA feature gate (if using DRA) or OpenShift 4.x + NVIDIA GPUs
- [LeaderWorkerSet](https://github.com/kubernetes-sigs/lws) CRD
- Gateway API CRDs + a `GatewayClass` (Istio recommended; optimizer deploys Gateway/EPP/RBAC automatically, prefers `istio`, `data-science-gateway-class`, `openshift-default`; see `core/prereq_manager.py`)
- RDMA fabric (pick one): DRA DeviceClasses (`dra.llm-d.io/*`, `gpu.nvidia.com`, `composite.dra.io/gpu-nic-pair`), or Multus NADs, or Device Plugin (`rdma/ib`), or SR-IOV + `multi-nic-cni`
- `kubectl` (or `oc`) CLI
- Optional: Prometheus/Thanos (auto-discovered; see `launcher/thanos_check.py`), HuggingFace token for gated models

## Deployment

### Quick Start

```bash
# 1. Create the namespace
kubectl create namespace serveit

# 2. Deploy ServeIt Studio (launcher mode — default is local)
python3 deployment/deploy.py --mode launcher --storage-class <your-class> -n serveit

# 3. Access the UI
python3 deployment/deploy.py --port-forward -n serveit
# → http://localhost:8080
```

On OpenShift a Route is created automatically:

```bash
oc get route -n serveit
```

Each organization deploys ServeIt in its own environment with its own users and cluster credentials. Before exposing publicly, follow `docs/cluster-setup/README.md` (public deployment security + scoped OpenShift permissions). The current GPU and hardware-discovery workloads use privileged host access — the namespace alone does not isolate them from other tenants on the same node.

### Deployment Modes

| Mode | Command | Description |
|---|---|---|
| **Launcher** | `--mode launcher` | Multi-user dashboard; instances per cluster, each with its own optimization environment |
| **Standalone** | `--mode local` (default) | Single-instance deployment; direct wizard access |

Default in `deployment/deploy.py` is `--mode local`; launcher must be explicit.

### Common Commands

```bash
# Deploy with an existing PVC (skip PVC creation)
python3 deployment/deploy.py --pvc-name my-existing-pvc -n serveit

# Sync code to all running pods (after git pull)
python3 deployment/deploy.py --sync-all -n serveit

# One-shot sync of one pod to a branch (clears any GIT_COMMIT pin):
python3 deployment/deploy.py --sync -n serveit --pod <pod-name> --branch <branch-name>

# Sync + pin to a commit (sticky across restarts), or use --dev for local image:
python3 deployment/deploy.py --sync --commit <sha> -n serveit --pod <pod-name>
python3 deployment/deploy.py --dev --storage-class <sc> -n serveit

# Restart the server process
python3 deployment/deploy.py --restart-server -n serveit

# Generate YAML without deploying (for GitOps)
python3 deployment/deploy.py --just-yaml --storage-class <your-class> -n serveit

# Additional flags: --trusted-ca-configmap, --allow-local-provisioning,
# --egress-tcp-ports/cidrs, --launcher-session-url, --force-nad,
# --local-port, --stop-port-forward
```

Deploy discipline (required): pre-flight `oc get jobs` empty + `oc whoami` has `edit` in target namespace → `commit → push → python3 deployment/deploy.py --sync --pod <pod> -n <ns>` → verify pod at `HEAD` + `curl localhost:5000/healthz` → 200 (route `5000` is edge/Redirect; `localhost:5000` 403 is expected).

### Remote Clusters

The launcher can optimize on remote clusters. When creating a new instance, upload a kubeconfig for the target cluster. ServeIt Studio will:

1. Validate connectivity to the remote cluster
2. Store the kubeconfig as a Kubernetes Secret
3. Deploy workload pods (vLLM, guidellm, EPP) on the remote cluster via the launcher proxy (`launcher/instance_proxy.py`)
4. Probe Thanos/Prometheus reachability (`launcher/thanos_check.py`; HTTPS proxy and API-server IP override supported) — registration is refused until the probe passes
5. Collect results back to the launcher's database

Only workload pods run remotely; the wizard pod stays on the launcher cluster. Each instance's route is `https://<instance-name>-<cluster>-ui-<launcher-ns>.apps.<domain>` and is reached either directly (with instance login) or via the launcher proxy at `https://<launcher-route>/instances/<id>/` (injects `X-ServeIt-Proxy-Auth`).

## AI-Assisted Deployment

ServeIt Studio includes a unified skill for **Claude Code** and **Cursor** that automates deployment and optimization through a guided conversation.

### Setup

**Claude Code:**

```bash
# Copy the skill to your Claude Code skills directory
cp -r AI-assistance/serveit-run ~/.claude/skills/serveit-run

# Then invoke it in Claude Code
/serveit-run
```

MCP runtime lives in `core/mcp/` (`server.py`, `launcher_server.py`, `credentials.py`, `supervisor.py` — shimmed via `core/mcp_credentials.py` / `core/mcp_supervisor.py`). See `core/mcp/README.md`.

### What the Skill Does

The assistant guides you through:

1. **Deployment mode** — local vs launcher (multi-tenant, backup/restore, resource limits, multi-cluster)
2. **Cluster scanning** — auto-detects GPUs, RDMA, storage classes, networking, installed infrastructure
3. **Model selection** — 700+ model gallery or custom path, with validation
4. **Workload configuration** — ISL/OSL, prefix caching, concurrency, agentic turns/delays, shaped workloads, `workload_mode`
5. **Advanced tuning** — search depth, latency SLAs, EPP routing, vLLM engine settings (67 options)
6. **Infrastructure** — networking (DRA, SR-IOV via `sriov_multinic`/`multi-nic-cni`, NAD, shared device plugin), storage (hostpath-nvme, NFS, block), container images
7. **Execution** — saves config, locks UI, starts optimization via REST API, monitors progress (real GPU or BLIS)
8. **Results** — fetches best configs, presents summary, offers manifest downloads and recipe YAML

All operations use the REST API — no Socket.IO dependency for the AI-driven flow. Hosted MCP endpoints are `https://<instance-route>/mcp` and `https://<launcher-route>/mcp` (Bearer session cookie, scopes `read|benchmark|operate|jobs` via `core/mcp/credentials.py`).

### API Reference

Canonical docs (consolidated from 8 prior files):

- **[Reference — Instance & Launcher REST, MCP, engine options, CLI](docs/reference.md)** (2023 lines) — two surfaces, auth & scopes, live discovery, 67 engine options, Socket.IO events, CLI, end-to-end examples
- **[Integration Contracts](docs/contracts.md)** — `serveit.recipe-request` v1, `serveit.cluster-scan` v1, `serveit.benchmark-job` draft v1, `serving-measurement` v1; `schemas/serving-measurement-v1.schema.json`
- **[Cluster Setup — public deployment security & scoped RBAC](docs/cluster-setup/README.md)** — ingress hardening, RBAC/SCC examples (`serveit-scoped-rbac-example.yaml`), rotating kubeconfig tokens

Examples: `docs/examples/recipe/*.yaml`. The wizard's Test Settings tab shows the submitted `serveit.recipe-request` YAML (redacted).

## Network Types & Prerequisites

Five network types for GPU-to-GPU communication. The wizard auto-detects available types.

### Pod Network (TCP)
Standard pod networking. No RDMA — TCP for all GPU communication. Works everywhere, slower for multi-node.

**Prerequisites:** None. Always available.

### NAD (Multus CNI)
Network Attachment Definitions via [Multus CNI](https://github.com/k8snetworkplumbingwg/multus-cni). Supports host-device, macvlan, SR-IOV plugins.

**Prerequisites:**
- Multus CNI installed (`k8s.cni.cncf.io` available)
- `NetworkAttachmentDefinition` CRs in the workload namespace
- For SR-IOV: SR-IOV Network Operator + `SriovNetworkNodePolicy` (admin) + `SriovNetwork` per namespace

### DRA (DRANET)
[Dynamic Resource Allocation](https://kubernetes.io/docs/concepts/scheduling-eviction/dynamic-resource-allocation/) with GPU+NIC PCIe affinity. Pairs each GPU with its closest NIC.

**Prerequisites:**
- Kubernetes 1.31+ with DRA feature gate
- DRANET device classes: `dra.llm-d.io/gpu-nic-pair`, `gpu.nvidia.com`, or `composite.dra.io/gpu-nic-pair` (via `core/optimizer/pipeline.py:_detect_dra_device_classes`)

### Shared Device Plugin
RDMA via [NVIDIA Network Operator](https://docs.nvidia.com/networking/display/cokan10/network+operator) Device Plugin. Pods request RDMA resources directly.

**Prerequisites:**
- NVIDIA Network Operator with `rdmaSharedDevicePlugin` (NicClusterPolicy)
- RDMA resources in node allocatable: `rdma/ib`, `rdma/ib-1`, etc. (discovered via `core/networking/__init__.py:detect_rdma_device_resources`)
- MOFED drivers on GPU nodes

### SR-IOV via multi-nic-cni (`sriov_multinic`)
RoCE RDMA via SR-IOV Virtual Functions. Each pod gets dedicated interfaces.

**Prerequisites:**
- SR-IOV Network Operator + `SriovNetworkNodePolicy` (admin)
- One of:
  - **multi-nic-cni operator** → auto-creates `multi-nic-inference` / `multi-nic-compute` NADs (`network_type='sriov_multinic'` via `multi-nic-cni`, see `core/networking/__init__.py:compute_network_values`)
  - **Manual** → `SriovNetwork` CR per NIC in the workload namespace (wizard can create)

### Network Selection in the Wizard

- **NAD** — dropdown of available `NetworkAttachmentDefinition`s
- **SR-IOV** — policy checkboxes (each creates a separate interface)
- **Shared Device Plugin** — RDMA resource dropdown (e.g., `rdma/roce_gdr` vs `rdma/ib`)
- HTTPS proxy is supported for clusters behind corporate firewalls — configure it when adding the cluster in the launcher (see `core/proxy_identity.py`).

## Metrics

**Client-side** (via [guidellm](https://github.com/vllm-project/guidellm)):
- TTFT (p50/p90/p95/p99), ITL, throughput (req/s), TPOT, success rate

**Server-side** (via Prometheus/Thanos — auto-discovered via in-cluster DNS, `launcher/thanos_check.py`):
- vLLM TTFT/ITL/E2E percentiles, token throughput, queue depth, KV cache util, prefix cache hit rate, preemption rate
- Per-pod GPU util/memory/throughput, deploy timing, traffic, LRU, pprof/torch traces, pod error logs, WekaTrace stats

Results are stored in SQLite at `/mnt/storage/serveit.db` (instance) and `/mnt/storage/launcher.db` (launcher) — full run history, resume, compare, export via `GET /api/runs/<id>/measurements` and downloadable offline HTML (`web/offline_report.py`).

## Project Structure

```
core/                              # Optimization engine (47 top-level modules)
├── mcp/                           #   Canonical MCP servers: server.py, launcher_server.py,
│                                  #   credentials.py, supervisor.py (shimmed via mcp_credentials.py)
│                                  #   See core/mcp/README.md + EXAMPLES.md
├── optimizer/                     #   Pipeline steps
│   ├── pipeline.py                #     Main orchestrator, resume, network/RDMA detection, BLIS DRA synthesis
│   ├── config_builder.py          #     Auto-tune vLLM params (gmu, max_num_seqs, EP memory)
│   ├── config.py                  #     RecipeOptimizerConfig (objective: full_coverage|ttft|throughput|…)
│   ├── tp_calibration.py          #     Steps 2–3: TP sweep
│   ├── pd_search.py               #     Steps 4–7: smart PD split search, Pareto front
│   ├── dpep_search.py             #     DPEP optimization
│   ├── epp_search.py / epp_tuning.py #   EPP search & tuning (Step 9)
│   ├── latency_search.py          #     Step 10: latency-bounded throughput
│   ├── cache_sweep.py             #     Cache-hit sweep
│   ├── lora_sweep.py              #     Step 14: LoRA adapter sweep
│   ├── speculative.py             #     Step 12: MTP/speculative decoding
│   ├── tp_options.py / tp_calibration.py
│   ├── dataset.py                 #     Prefix-cache dataset generation
│   └── pp_supported_models.yaml   #     Pipeline-parallel model allowlist
├── orchestrator/runner.py         #   Test execution: deploy → wait → benchmark → collect → cleanup
├── templates/{aggregated,pd,benchmark,prereq}/
│                                  #   Jinja2 K8s manifests; prereq/ has 27 manifests (gateway, EPP, RBAC, SCC, RDMA discovery)
├── networking/{base,dra,nad,shared_device,sriov}/
│                                  #   Network type detection; factory in __init__.py (sriov_multinic via multi-nic-cni)
├── providers/{aws,azure,baremetal,coreweave,gcp,ibm_cloud}+factory.py
├── blis.py / blis_cluster.py / blis-overlay/
├── gpu_catalog.py / gpu_availability.py / epp_calibration.py
├── cluster_scan_service.py / cluster_scan_yaml.py / system_scanner.py
├── recipe_executor.py / recipe_manager.py / recipe_request.py / test_orchestrator.py
├── report_analysis.py / report_data.py / report_generator.py / report_renderer.py
├── benchmark_contract.py / engine_options.py (67 options) / model_config.py / model_estimate.py
├── deployment_manager.py / prereq_manager.py / template_manager.py / cleanup_manager.py
├── database_manager.py / metrics_collector.py / metrics_analyzer.py / resource_calculator.py
└── …                             #   30+ additional modules (auth, security, profiling, traces, etc.)

web/                               # Flask + SocketIO wizard + report
├── server.py / app_context.py / auth.py / database.py / routes_api.py
├── benchmark_jobs.py / exact_benchmark.py / offline_report.py / optimization.py
├── data/models.json (700+ models, 4171 lines) / static/blis-models.json
├── static/js/modules/ (19 modules: wizard, config, navigation, charts, console, …)
│   └── report/tabs/ (21 tabs: pareto, concurrency-sweep, tp-calibration, estimator, …)
│       + report/core/{context,helpers,registry}.js + charts.js
├── static/css/style.css           #   Sky UI: body #f2faff + radial/linear gradients, transparent sidebar/breadcrumb/console
├── static/img/serveit-logo*.png   #   Transparent flood-filled logos
└── templates/
    ├── index.html + login.html + setup.html
    └── partials/{step1…step8,arch-toggles,console,modals,overlays}.html

launcher/                          # Multi-cluster control plane
├── app.py / auth.py / database.py / instance_manager.py / instance_proxy.py
├── cluster_scanner.py / cluster_permissions.py / credential_rotation.py / thanos_check.py
└── templates/{dashboard,login}.html + static/

cli/inftune.py                     # CLI: cluster add/list/scan/remove; run --model --cluster; recipe apply

deployment/
├── deploy.py                      # Deploy, sync, port-forward CLI (--mode local|launcher, --sync/--sync-all, --commit, --dev, …)
└── templates/ (9 files: deployment.yaml.j2, instance-deployment.yaml.j2, pvc.yaml.j2,
                service.yaml.j2, rbac*.j2, management-egress-policy.yaml.j2, …)

docker/{Dockerfile,Dockerfile.server,Dockerfile.workload,entrypoint.sh,guidellm-main.zip,scripts/}
AI-assistance/serveit-run/{SKILL.md,EXAMPLES.md}  # Unified skill; MCP runtime in core/mcp/
docs/{reference.md (2023 lines), contracts.md (730 lines), cluster-setup/README.md + RBAC/SCC YAMLs, examples/recipe/*.yaml}
schemas/serving-measurement-v1.schema.json
scripts/{backfill_*.py, verify_mlflow_export.py, run_catalog.json}
.github/workflows/ci.yml           # ruff check + pytest (setup-python 3.11, setup-node 20)
ruff.toml                          # py311, line-length 120
images/{launcher-dashboard,new-instance,optimization-goal,model-gallery,review-and-run,
        report-throughput-latency,report-pd-configurations,report-tp-calibration,report-gpu-estimator}.png
```

## License

[Apache 2.0](LICENSE)
