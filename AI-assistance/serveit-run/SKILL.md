---
name: serveit-run
description: Deploy ServeIt Studio and run a full LLM inference optimization on a Kubernetes cluster
allowed-tools: Bash(curl *), Bash(kubectl *), Bash(oc *), Bash(python3 deployment/deploy.py *)
---

# ServeIt Studio — Run Optimization

## Quick Navigation
- [Step 1: Ask the user](#step-1-ask-the-user)
- [Step 2: Deploy & Setup](#step-2-deploy--setup-skip-if-instance-already-exists)
- [Step 3: Model & Workload](#step-3-model--workload-selection)
  - [3a. HuggingFace token](#3a-huggingface-token)
  - [3b. Model selection](#3b-which-model)
  - [3c. Workload type](#3c-workload-type--configuration)
  - [3d. Optimization mode](#3d-what-matters-most)
  - [3e. Prefix cache](#3e-do-you-expect-prefix-cache-hits)
  - [3f. Advanced settings](#3f-any-advanced-settings)
- [Steps 4–11: Run & Results](#step-4-authentication)

## Introduction

When this skill is invoked, start by explaining to the user what ServeIt Studio does:

> **ServeIt Studio** is an automated LLM inference optimization platform. It finds the best deployment configuration for serving any model on your specific hardware — extracting the maximum performance out of your cluster.
>
> It tests different architectures (Aggregated, Prefill-Decode Disaggregation, Expert Parallelism, and Pipeline Parallelism) — plus Data-Parallel + Expert-Parallel for DeepSeek-class MoE models — tensor parallelism settings, pod counts, EPP routing strategies, and vLLM engine parameters — then provides you with:
> - **The best configuration** for your workload (lowest latency, highest throughput, most efficient)
> - **Interactive charts** — Pareto frontier, TTFT vs throughput scatter, efficiency comparisons
> - **Downloadable deployment manifests** — ready-to-apply YAML for your best config
> - **A full HTML report** you can share with your team
>
> The optimization runs on your Kubernetes cluster using your actual GPUs, so results reflect real-world performance — not estimates.

**The launcher is a multi-tenant control plane** — it can manage multiple instances across multiple clusters from a single dashboard. Each instance:
- Connects to a different cluster (or the same cluster with different resource allocations)
- Can be limited to specific GPUs, nodes, or namespaces
- Runs independently — multiple optimizations can run in parallel on different clusters
- Can be backed up and restored — download the database and artifacts, then restore on another instance or after a redeployment
- Supports **HTTPS proxy** for clusters behind a corporate proxy
- Supports **API server IP override** for clusters whose API server isn't resolvable via DNS (e.g., private clusters with IP-only access)

## General rules for interacting with the user

- **Always number options** when presenting choices (1, 2, 3, etc.) so the user can reply with just a number.
- **Always include an "Other" option** as the last choice so the user can provide custom input.
- **One question at a time** — don't dump multiple questions. Wait for the answer before moving on.
- **Explain in plain language** — avoid jargon. When using technical terms, explain what they mean.
- **Show examples** — concrete numbers, real-world scenarios, character counts alongside tokens.

---

## Step 1: Ask the user

Ask these questions **one at a time** — wait for the answer before asking the next one. Never combine multiple questions in a single message.

**First, ask:** "Do you already have a running ServeIt Studio instance, or do we need to deploy one?"

1. **I have a running instance** — ask for the URL, then skip to Step 3 (model selection)
2. **Deploy a new one** — continue to the next question

**If deploying, ask:** "Quick setup or step-by-step?"

1. **Quick setup** — auto-detect everything, deploy and configure. User only picks the model.
2. **Step-by-step** — ask for each choice (namespace, storage class, GPU limits, instance name, etc.)

**Then ask:** "Which deployment mode?"

   - **Local mode (single instance)** — deploys ServeIt Studio directly as a standalone instance. Simplest setup — one command, no launcher overhead. Best for: single user, single cluster, quick testing.
     ```bash
     python3 deployment/deploy.py --mode local -n serveit --storage-class <SC>
     ```

   - **Launcher mode (multi-tenant control plane)** — deploys a launcher that manages multiple instances across clusters. Each instance can be:
     - Allocated specific GPUs or nodes (resource allocation system)
     - Connected to a different cluster via kubeconfig
     - Backed up and restored — download the database and test artifacts from any instance and restore them on a different instance or cluster. This means you can run tests on cluster A, then restore the results on cluster B to compare, or migrate between environments.
     - Managed from a single dashboard
     Best for: teams sharing GPU resources, multi-cluster setups, production environments where you need backup/restore.

   If the user is unsure, ask: **"Are you the only one using this cluster, or do multiple people/teams need separate optimization environments?"**
   - Single user → suggest **local mode**
   - Multiple users or clusters → suggest **launcher mode**

---

## Step 2: Deploy & Setup (skip if instance already exists)

The launcher exposes a REST API and a hosted MCP server for agent workflows.
Read `docs/launcher-api-reference.md` and `AI-assistance/mcp/README.md` for the
current authentication, cluster registration/reconnect and instance tools.
Remote OpenShift clusters can be registered with an API URL and username/password;
the password is exchanged for a token and is not stored. Refresh expired tokens
with the reconnect operation. Registration and reconnect check permissions;
if denied, show the specific missing resource/verb pairs and ask the cluster
administrator to grant them before retrying. Never place passwords or tokens in logs or artifacts.

### Clone the repo

If you don't already have the repo cloned locally, clone it first:

```bash
git clone https://github.com/openshift-psap/serveit-studio.git
cd serveit-studio
```

All `deployment/deploy.py` commands below assume you are in the repo root.

### Local mode (single instance)

Requires: `kubectl`/`oc` configured with cluster access.

1. **Choose a storage class for the instance PVC.** This PVC stores the wizard UI's SQLite database, collected metrics, optimization logs, and test results. It does NOT store model weights — that is configured separately later in the optimization settings (Step 3f, Storage section), where the user also picks the model cache SC and optionally enables disk KV cache offloading. Make this distinction clear to the user when asking.

**Investigate ALL storage classes** before presenting them. Do NOT just list SC names — actually check what each one is backed by so you can give the user accurate descriptions.

```bash
# Get full SC details (provisioner, parameters, backing)
kubectl get sc -o json | python3 -c "
import json, sys
data = json.load(sys.stdin)
for sc in data['items']:
    name = sc['metadata']['name']
    prov = sc.get('provisioner', '')
    params = sc.get('parameters', {})
    pool = params.get('storagePool', '')
    device_class = params.get('topolvm.io/device-class', '')
    print(f'{name}: provisioner={prov}' + (f' pool={pool}' if pool else '') + (f' device-class={device_class}' if device_class else ''))
"

# Check PVs to understand what backs each SC (especially local disk SCs)
kubectl get pv --no-headers
```

Analyze the results to understand:
- **Which SCs share the same physical backing** — if one SC's `storagePool` parameter references another SC's name (e.g., `hostpath-nvme` has `storagePool: local-nvme`), they use the same physical disks. In that case, **present them as a single option** and explain the relationship (e.g., "hostpath-nvme (dynamically provisions from local NVMe disks)"). Do NOT show both as separate options — that confuses the user.
- Which SCs are dynamically provisioned vs static, and what size PVs they create
- **Whether each SC's provisioner is actually running and functional** — check that the provisioner pods exist and are healthy. For example, an NFS SC is useless if the NFS server pod isn't running. A CSI driver SC won't work if the CSI pods are missing.
- **Local disk support uses HostPath Provisioner (HPP) only** — ServeIt Studio's local disk feature (`local_disk_path`) requires an HPP-backed SC (provisioner `kubevirt.io.hostpath-provisioner`). Static local PV SCs (`kubernetes.io/no-provisioner`) are consumed by HPP as its backing pool — they should NOT be presented as a separate option. When you see a static local SC whose PVs are bound by HPP, merge it with the HPP SC into one option.

```bash
# Verify provisioners are running (check for provisioner pods across all namespaces)
kubectl get pods -A --no-headers | grep -i 'provisioner\|csi\|nfs\|topolvm'
```

Mark any SC whose provisioner is not running as "⚠️ provisioner not running" when presenting to the user. Still show it in the list — do NOT hide it — but warn clearly so the user can make an informed choice.

If the user picks an SC that has a broken provisioner and the PVC gets stuck Pending, explain what happened, clean up, and re-present ALL remaining SCs (not just a subset — always show the full list).

```bash
# Deploy directly
python3 deployment/deploy.py --mode local -n serveit --storage-class <SC>

# Get URL
URL=https://$(kubectl get route -n serveit -o jsonpath='{.items[0].spec.host}')
echo "Instance URL: $URL"
```

2. **Create admin account** (default: `admin / serveit`):

```bash
curl -sk -c /tmp/serveit-cookies.txt "$URL/setup" \
  -d "username=admin&password=serveit&confirm_password=serveit" -L -o /dev/null
```

Tell the user their credentials so they can login to the UI later.

3. **Scan the cluster** — this is mandatory for BOTH local and launcher modes. The scan detects GPUs, networking, storage, and installed infrastructure. Show the results to the user:

```bash
# Login first
curl -sk -c /tmp/serveit-cookies.txt "$URL/login" \
  -d "username=admin&password=serveit" -L -o /dev/null

# Scan
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/scan" | python3 -c "
import json, sys
# IMPORTANT: The /api/scan response returns fields at the TOP LEVEL — not nested
# under 'resources' or 'cluster_resources'. Do NOT wrap with data.get('resources', ...).
data = json.load(sys.stdin)
print(f'GPU Model:      {data.get(\"gpu_model\", \"unknown\")}')
print(f'Total GPUs:     {data.get(\"total_gpus\", 0)}')
print(f'GPU Nodes:      {data.get(\"gpu_node_count\", 0)}')
print(f'GPU VRAM:       {round(data.get(\"gpu_memory_per_gpu_mb\", 0) / 1024, 1)} GB per GPU')
print(f'Max GPUs/node:  {data.get(\"max_gpus_per_node\", 0)}')
print(f'TP options:     {data.get(\"tp_options\", [])}')
print(f'RDMA:           {\"yes\" if data.get(\"has_rdma\") else \"no\"}')
print()
print('GPU Nodes:')
for n in data.get('nodes_detail', []):
    if n.get('gpus', 0) > 0:
        nics = ', '.join(f'{nic[\"count\"]}x {nic[\"type\"]}' for nic in n.get('nics', []))
        print(f'  {n[\"name\"]}: {n[\"gpus\"]}x {n.get(\"gpu_model\",\"?\")} ({nics})')
print()
print('Available Networks:')
for net in data.get('available_networks', []):
    status = '✅' if net.get('available') else '❌'
    print(f'  {status} {net[\"name\"]} ({net[\"id\"]})')
"
```

Present the scan results to the user clearly — GPUs, nodes, RDMA capability, available networks, and any warnings.

4. **Ask the user to choose the network type** — present ONLY the networks that the scan found as available. Explain what each one does and which is best for their setup:

```
Which network type for pod communication?
1. DRA — GPU+NIC PCIe affinity via device classes (best RDMA performance)
2. NAD — Multus secondary networks
3. TCP — standard pod networking (no RDMA)
... (only show what's available)
```

If DRA is available with a `gpu_nic_pair` device class, recommend it. If only TCP is available, note that multi-node inference performance will be limited.

5. **Ask the user to choose model cache storage** — this is separate from the instance PVC. The model cache stores the actual model weights (can be 10-140GB+). Present all SCs again (same investigation as step 1) and explain the trade-offs for model storage specifically:
   - Local NVMe (hostpath-nvme): fastest model loading (~2-3 GB/s), per-node copy
   - NFS/shared: one copy shared across nodes, slower loading (20-40 min for large models)
   - Block storage: RWO only, won't work for multi-node

6. Continue to Step 3 (model selection).

### Launcher mode (multi-tenant)

Requires: `kubectl`/`oc` configured with cluster access.

1. **Investigate ALL storage classes** before presenting them — same as local mode: get full SC details (`kubectl get sc -o json`), check PVs (`kubectl get pv`), understand which SCs share the same physical backing, then present ALL as numbered options with accurate descriptions. Do NOT guess from provisioner names alone.
   - For the **launcher PVC** (small DB): any fast RWO SC works (LVMS, block storage, local disk).
   - For the **instance PVC**: stores the wizard UI's SQLite database, collected metrics, optimization logs, and test results. All data persists across pod restarts. Any fast RWO SC works. **Must pass `storage_class` explicitly** when creating the instance, otherwise it falls back to the cluster default SC which may not schedule correctly. When presenting this choice to the user, explain what the PVC is for: "This volume stores the wizard UI's database, collected metrics, optimization logs, and test results."
   - For the **model cache** (set later in config): pick `hostpath-nvme` or any local disk SC IF it covers ALL GPU nodes. For multi-node inference, every GPU node must have local storage available. If local disk doesn't cover all GPU nodes, fall back to an RWX SC (NFS/CephFS). Warn the user about slower model loading with shared storage.

Before deploying, verify the chosen storage class actually has capacity and nodes that can use it:

```bash
# Check if the SC has available PVs or can provision on available nodes
kubectl get pv --no-headers | grep <SC_NAME>
kubectl get nodes --no-headers | grep Ready
```

For LVMS/topolvm SCs, verify the volume group exists on at least one Ready node. For hostpath, verify HPP backing PVCs exist on Ready nodes. If the SC has no capacity (e.g., its backing node is down), pick a different one.

2. **Deploy launcher** in the default `serveit` namespace:

```bash
# List SCs
kubectl get sc --no-headers

# Deploy
python3 deployment/deploy.py --mode launcher -n serveit --storage-class <LAUNCHER_SC>

# Wait for pod
kubectl get pods -n serveit -w
```

3. **Get launcher URL** and tell the user:

```bash
LAUNCHER_URL=https://$(kubectl get route -n serveit -l app=serveit-launcher -o jsonpath='{.items[0].spec.host}')
echo "Launcher URL: $LAUNCHER_URL"
```

4. **Create admin account** (default: `admin / serveit`):

```bash
curl -sk -c /tmp/launcher-cookies.txt "$LAUNCHER_URL/setup" \
  -d "username=admin&password=serveit&confirm_password=serveit" -L -o /dev/null
```

Tell the user their credentials so they can login to the UI later.

5. **Register cluster** (as local — same cluster):

```bash
curl -sk -c /tmp/launcher-cookies.txt "$LAUNCHER_URL/login" \
  -d "username=admin&password=serveit" -L -o /dev/null

curl -sk -b /tmp/launcher-cookies.txt -X POST "$LAUNCHER_URL/api/clusters" \
  -H 'Content-Type: application/json' \
  -d '{"name": "local"}'
```

If the target cluster is DIFFERENT from the launcher cluster, ask the user for the kubeconfig path:

```bash
curl -sk -b /tmp/launcher-cookies.txt -X POST "$LAUNCHER_URL/api/clusters" \
  -H 'Content-Type: application/json' \
  -d "{\"name\": \"gpu-cluster\", \"kubeconfig_data\": $(python3 -c "import json; print(json.dumps(open('/path/to/kubeconfig').read()))")}"
```

6. **Scan cluster** — tell the user: **"Scanning your cluster to detect GPUs, networking, storage, and installed infrastructure. This may take a moment..."**

Then show findings:

```bash
CLUSTER_ID=$(curl -sk -b /tmp/launcher-cookies.txt "$LAUNCHER_URL/api/clusters" | python3 -c "import json,sys; print(json.load(sys.stdin)[0]['id'])")

curl -sk -b /tmp/launcher-cookies.txt -X POST "$LAUNCHER_URL/api/clusters/$CLUSTER_ID/scan" | python3 -c "
import json, sys
data = json.load(sys.stdin)
s = data.get('summary', {})
nodes = data.get('nodes', [])
print(f'GPU Model:    {s.get(\"gpu_model\", \"unknown\")}')
print(f'Total GPUs:   {s.get(\"total_gpus\", 0)} ({s.get(\"gpus_available\", \"?\")} available)')
print(f'GPU Nodes:    {s.get(\"gpu_node_count\", 0)} / {s.get(\"node_count\", 0)} total')
print(f'GPU VRAM:     {round(s.get(\"gpu_memory_per_gpu_mb\", 0) / 1024, 1)} GB per GPU')
print(f'RDMA:         {\"yes\" if s.get(\"has_rdma\") else \"no\"}')
print(f'Total CPU:    {s.get(\"total_cpu_cores\", 0)} cores')
print(f'Total Memory: {s.get(\"total_memory_gb\", 0)} GB')
for n in nodes:
    if n.get('gpus', 0) > 0:
        print(f'  {n[\"name\"]}: {n[\"gpus\"]}x {n.get(\"gpu_model\",\"?\")}')
"
```

**Check for missing infrastructure** — the scan may report warnings about missing components. These are CRITICAL and must be shown to the user:

```bash
curl -sk -b /tmp/launcher-cookies.txt -X POST "$LAUNCHER_URL/api/clusters/$CLUSTER_ID/scan" | python3 -c "
import json, sys
data = json.load(sys.stdin)
warnings = data.get('infra_warnings', [])
versions = data.get('infra_versions', {})
if warnings:
    print('MISSING INFRASTRUCTURE:')
    for w in warnings:
        print(f'  ❌ {w}')
if versions:
    print('Installed versions:')
    for k, v in versions.items():
        print(f'  {k}: {v}')
if not warnings:
    print('All required infrastructure is installed.')
"
```

If there are any `infra_warnings`, **STOP and tell the user**. Common blockers:
- **LeaderWorkerSet (LWS) not installed** — required for deploying vLLM pods. Install via: `kubectl apply --server-side -f https://github.com/kubernetes-sigs/lws/releases/latest/download/manifests.yaml`
- **Istio not found** — required for inference gateway routing. Install via OpenShift Service Mesh operator or upstream Istio.

Do NOT proceed to instance creation until all warnings are resolved.

Also validate local disk coverage via kubectl (the launcher scan may not include SC details):

```bash
# Check if hostpath-nvme covers all GPU nodes
kubectl get sc -o json | python3 -c "
import json, sys
data = json.load(sys.stdin)
for sc in data['items']:
    prov = sc.get('provisioner', '')
    if 'hostpath-provisioner' in prov:
        pool = sc.get('parameters', {}).get('storagePool', '')
        print(f'Local disk SC: {sc[\"metadata\"][\"name\"]} (pool: {pool})')
"

# Check HPP backing PVCs cover all GPU nodes
kubectl get pvc -n hostpath-provisioner --no-headers 2>/dev/null
kubectl get nodes -l nvidia.com/gpu.present=true -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'
```

If HPP PVCs exist for every GPU node → use `hostpath-nvme`. Otherwise fall back to NFS/RWX or warn the user.

7. **Create instance** — use the same fast RWO SC as the launcher. Always pass `storage_class` explicitly:

```bash
curl -sk -b /tmp/launcher-cookies.txt -X POST "$LAUNCHER_URL/api/instances" \
  -H 'Content-Type: application/json' \
  -d "{\"name\": \"test\", \"cluster_id\": $CLUSTER_ID, \"storage_class\": \"<INSTANCE_SC>\"}"

# Wait for instance pod
while true; do
  STATUS=$(kubectl get pods -n serveit -l component=serveit-instance --no-headers 2>/dev/null | awk '{print $3}')
  [ "$STATUS" = "Running" ] && break
  sleep 5
done

# Get instance URL (exclude the launcher route)
URL=https://$(kubectl get route -n serveit -o jsonpath='{.items[?(@.metadata.name!="serveit-launcher-ui")].spec.host}')
echo "Instance URL: $URL"
```

After the instance is running, gather all the deployment details and present a summary. Use the scan data and the choices you made:

```bash
# Gather info for summary
LAUNCHER_URL="<launcher URL>"
INSTANCE_URL="<instance URL>"
LAUNCHER_SC="<SC used for launcher>"
INSTANCE_SC="<SC used for instance>"
MODEL_CACHE_SC="<SC chosen for model cache>"
LOCAL_DISK_PATH="<path or empty>"
CREDENTIALS="<username> / <password>"

# Get GPU info from scan
curl -sk -b /tmp/launcher-cookies.txt -X POST "$LAUNCHER_URL/api/clusters/$CLUSTER_ID/scan" | python3 -c "
import json, sys
s = json.load(sys.stdin).get('summary', {})
print(f'GPUS={s.get(\"total_gpus\",0)}')
print(f'GPU_NODES={s.get(\"gpu_node_count\",0)}')
print(f'GPU_MODEL={s.get(\"gpu_model\",\"unknown\")}')
"
```

Then present to the user:

```
Setup Complete:

  Launcher URL:     <LAUNCHER_URL>
  Instance URL:     <INSTANCE_URL>
  Credentials:      <username> / <password>
  Namespace:        serveit
  Launcher SC:      <LAUNCHER_SC> (RWO)
  Instance SC:      <INSTANCE_SC> (RWO)
  Model cache SC:   <MODEL_CACHE_SC> (<local NVMe X/Y nodes | shared NFS | etc.>)
  GPU access:       <N> GPUs across <M> nodes (<GPU_MODEL>)
  Local disk path:  <path or "N/A — using shared storage">

You can access the full web UI at the Instance URL.
```

This lets the user verify the choices before proceeding to model selection. Wait for the user to confirm or ask for changes before continuing.

### Step-by-step mode

Same steps as quick setup, but ask the user at each decision point:
- Which namespace?
- Which storage class for the launcher?
- What admin username/password? Or set up through the UI?
- Which storage class for model cache?
- Limit GPUs or specific nodes?
- What to name the instance?

---

## Step 3: Model & Workload Selection

Guide the user through these questions one at a time. Be friendly and explain each concept — many users won't know what ISL/OSL means. Don't dump all questions at once.

### 3a. HuggingFace token

Before selecting a model, ask: **"Some models on HuggingFace require an access token (gated models like Llama, Gemma, etc.). Do you have a HuggingFace token, or is `$HF_TOKEN` already set in your environment?"**

1. **Yes, here's my token** — the user provides a token string
2. **It's set in my environment** — check `$HF_TOKEN`
3. **No, I'll only use open models** — skip token, only ungated models will work
4. **I don't know** — explain that they can get a token at https://huggingface.co/settings/tokens and that RedHatAI models are generally open (no token needed)

### 3b. Which model?

Ask: **"Do you already have a specific model in mind, or would you like help choosing one?"**

#### If the user has a model in mind

Great — just confirm the HuggingFace model path (e.g., `google/gemma-4-26B-A4B`). If the model is gated (requires HuggingFace login), ask for an HF token or check if `$HF_TOKEN` is set.

#### If the user needs help choosing

Walk them through it by asking about their use case:

**"What will you use this model for?"**
- **General chat / assistant** → Recommend Llama, Gemma, Qwen, or Granite instruct models
- **Code generation / coding assistant** → Recommend Code Specialists (Codestral, DeepSeek-Coder, StarCoder) or Devstral
- **Document processing / summarization** → Recommend larger context models (Llama 70B, Qwen 32B, Granite)
- **Agentic / tool calling** → Recommend models with tool-call support (Llama 3.1+, Qwen 2.5+, Mistral, Granite)
- **Reasoning / math** → Recommend DeepSeek R1, Qwen3 (thinking mode), Phi
- **Multilingual** → Recommend Aya Expanse, Qwen, Mistral
- **Embedding / RAG** → Recommend Embedding models (BGE, nomic-embed)

Then ask about size preference based on the available GPUs:

**"How large a model do you want to run?"**
- **Small (1-4B)** — Runs on 1 GPU. Fast, good for simple tasks. Examples: Gemma 4B, Granite 2B, Phi-3 Mini
- **Medium (7-14B)** — Runs on 1-2 GPUs. Good balance of quality and speed. Examples: Llama 8B, Gemma 12B, Mistral Nemo 12B
- **Large (27-70B)** — Needs 2-8 GPUs. High quality, slower. Examples: Llama 70B, Qwen 32B, Gemma 27B
- **Extra Large (70B+)** — Needs 8+ GPUs. Best quality. Examples: Llama 405B, Nemotron 120B, GPT-OSS 120B
- **MoE (Mixture of Experts)** — Large model with faster inference (only activates some parameters per token). Examples: Gemma 4 26B-A4B, Qwen3 MoE, DeepSeek V3/V4

Query the Model Gallery for suggestions:

```bash
curl -sk -b /tmp/serveit-cookies.txt "$URL/api/models" | python3 -c "
import json, sys
models = json.load(sys.stdin)
category = '<CATEGORY>'  # e.g., 'Code', 'Llama', 'Medium (8B)', etc.
matches = [m for m in models if category.lower() in m.get('category','').lower() or category.lower() in m.get('name','').lower()]
for m in matches[:10]:
    print(f'  {m[\"id\"]}')
    print(f'    {m[\"description\"]} [{m[\"category\"]}]')
"
```

**Recommend FP8 quantized models** (names containing `FP8`) when available — they use half the GPU memory of FP16/BF16 while maintaining quality, which means more room for KV cache and higher throughput.

After the user picks a model, **validate it exists on HuggingFace** before proceeding:

```bash
curl -sk -o /dev/null -w "%{http_code}" "https://huggingface.co/api/models/<MODEL_ID>"
```

- **200** — model exists, proceed
- **401** — model is gated, needs HF token. Retry with token: `curl -sk -H "Authorization: Bearer <TOKEN>" ...`
- **404** — model doesn't exist. Check for typos, suggest the closest match from the gallery.

Then confirm: "Great, I'll optimize **<model>** on your **<N>x <GPU_MODEL>** cluster."

### 3c. Workload Type & Configuration

First, ask the user what type of workload pattern they're optimizing for. This determines which UI fields appear and what gets tested:

**"Are you optimizing for stateless requests (each request is independent), or conversation-based workloads (back-and-forth exchanges with full history)?"**

1. **Continuous Workload** — stateless requests. Each request is independent. Examples: API service, batch processing, individual Q&A, code completion. User configures: ISL, OSL, and optionally length variation and prefix caching.

2. **Multi-Turn Conversation** — back-and-forth exchanges. Each turn sends the entire conversation history as context. Examples: chat app, iterative debugging, multi-step reasoning. User configures: ISL/OSL per turn, number of turns, inter-turn delays (tool latency), first-turn override (large context injection), and optional prefix caching.

Based on their answer, guide them through the relevant fields:

#### For Continuous Workload:

Ask these in plain language:

**"How long are the prompts your users will send?"**
- This is the Input Sequence Length (ISL) — the length of text a user types, pastes, or sends to the model (including system prompts, code snippets, context). Measured in tokens
- A token ≈ 4 characters of English text (~¾ of a word). Code ≈ 3 characters/token.
- Examples: short question ~100–300t, code file ~1–2K t, large codebase/RAG ~4–8K t
- Default: 3,000 tokens (input), 100 tokens (output)

**"How long should the model's responses be?"**
- This is the Output Sequence Length (OSL) — the length of text the model generates back to the user
- Examples: short answer ~50–100t, function ~200–500t, full module ~500–2K t
- Default: 100 tokens

After the user picks ISL/OSL, ask about variation:

**"Do you want variable-length inputs and outputs? In real life, not every user sends the same amount of text and the model doesn't always respond with the same length. Adding variation makes the benchmark more realistic — some requests will be short, some long, centered around your chosen ISL/OSL."**

1. **Moderate variation** — stdev = 50% of ISL/OSL (e.g., ISL=3000±1500, prompts range ~1500-4500)
2. **High variation** — stdev = 100% of ISL/OSL (e.g., ISL=3000±3000, prompts range ~0-6000)
3. **Light variation** — stdev = 25% of ISL/OSL (e.g., ISL=3000±750, prompts range ~2250-3750)
4. **Custom** — enter specific stdev values
5. **No variation** — fixed length (stdev=0)

#### For Multi-Turn Conversation:

**"How many back-and-forth exchanges per conversation?"**
- This is the number of turns. Each turn sends the entire conversation history as context.
- Examples:
  - **2-3 turns**: Quick Q&A or one follow-up question
  - **5-10 turns**: Typical chat session or iterative debugging
  - **20+ turns**: Long conversations with context buildup
- Default: 10 turns

**"How long should the first turn prompt be?"** (Optional override)
- By default, the first turn uses the same ISL as subsequent turns. But agentic workloads often start with large context (repository code, tool definitions, system instructions) and then send shorter follow-ups.
- If they want to override: specify the first-turn token count (e.g., 50,000 for a full repo) and subsequent turns will use the standard ISL.
- If they skip this: all turns use the same ISL.
- Default: no override (all turns use standard ISL)

**"How long are inputs and outputs per turn (after the first turn)?"**
- Same as Continuous Workload: ISL and OSL for turns 2 onwards
- Default: ISL=2,000, OSL=500

**"How long is the delay between turns?"** (Simulates tool call latency)
- In real agentic workloads, there's a pause between receiving a response and sending the next turn. The application may be executing tools (web search, code execution), fetching data, or processing results.
- Ask for: average delay, standard deviation, min, max (in seconds)
- Examples:
  - Light tool latency (quick DB lookups): 1-2 seconds average
  - Medium latency (API calls, file system): 5-15 seconds average
  - Heavy latency (complex tool chains, code execution): 30+ seconds average
- If they skip this: back-to-back turns with no delay
- Default: 15s average, 5s stdev, 1s min, 30s max

#### Shared configuration (Continuous & Multi-Turn):

**"Do you want to use a real text corpus or synthetically generated prompts?"**
- **Synthetic (default)**: The system generates random prompt text at the specified ISL/OSL lengths.
- **Real corpus**: Use actual English prose. Required if you want meaningful speculative decoding results.

**"Do you want to simulate prefix caching behavior?"** (Available for both synthetic and real corpus)
- Prefix caching simulates scenarios where some or all requests share common prefixes that stay in KV cache.
- Ask: **"How much cache reuse do you expect?"** (0-100%)
  - 0%: All requests are unique (no cache reuse)
  - 30%: A common system prompt or few-shot examples are reused
  - 60%: High overlap in context (e.g., multi-tenant, many similar queries)
  - 100%: Many requests are identical (FAQ, repeated API calls)
- Then ask: **"How should this be distributed across requests?"**
  - **Identical Prompts**: X% of requests are fully identical, rest are unique (simulates popular queries, FAQ-style)
  - **Shared Prefix**: Every request starts with X% shared tokens, followed by unique suffix (simulates system prompts, few-shot examples)
  - **Multi-Group**: Split requests into N distinct prompt groups, each with X% internal reuse (simulates multi-tenant deployments)
- If corpus is enabled and you choose a caching mode, the system can optionally use **Structured Prefix Prompts** to generate realistic prefix/suffix splits instead of random tokens.

**"How many users do you expect at the same time?"**
- This is the number of concurrent requests hitting the model simultaneously (for continuous) or concurrent conversation sessions (for multi-turn)
- Examples:
  1. **Internal dev team**: ~5-20 concurrent users
  2. **Company-wide assistant**: ~50-100 concurrent users
  3. **Platform API / high-traffic service**: ~200+ concurrent users
  4. **Custom** — enter a specific number
- Default: 100 concurrent

### 3d. What matters most?

Ask: **"What optimization mode do you want to run?"**

**Full optimization modes** — these sweep TP values, pod counts, and architectures to find the best config:

1. **Response time** (`ttft`) — optimize for the shortest time to first token. Best for: chat, IDE, real-time apps where users wait for a response.
2. **Throughput** (`throughput`) — optimize for maximum requests per second. Best for: batch processing, CI pipelines, high-volume APIs.
3. **Full coverage** (`balanced`, aliased to `full_coverage`) — test for both latency and throughput across all architectures (Aggregated, Prefill-Decode Disaggregation, Expert Parallelism — plus Pipeline Parallelism variants on multi-node clusters without RDMA). Most tests, most complete picture. Best when you're not sure what matters most.

**Architecture-specific modes** — restrict the search to one architecture only:

4. **Aggregated only** (`aggregated_only`) — only test standard aggregated configs (all pods do both prefill and decode). Skips Prefill-Decode Disaggregation and Expert Parallelism.
5. **Prefill-Decode Disaggregation only** (`pd_only`) — only test Prefill-Decode Disaggregation configs. Skips Aggregated and Expert Parallelism.
6. **Expert Parallelism only** (`ep_only`) — only test Expert Parallelism configs. Only for MoE models (Qwen3 MoE, DeepSeek V3/V4, Gemma 4, etc.). For DeepSeek-class MoE there is also a dedicated objective, `dpep_only`, for Data-Parallel + Expert-Parallel configurations.

**Single test mode** — run one exact configuration you specify, no sweeps:

7. **Single test** (`single_test`) — you specify the exact architecture, TP, and pod counts. Useful for re-testing a known config, validating a specific setup, or benchmarking a config from a previous run.

If the user picks **Single test (7)**, ask these follow-up questions one at a time:

**"Which architecture?"**
   1. Aggregated — all pods do everything (Pipeline Parallelism is set via `single_test_pipeline_parallelism`, not as a separate choice)
   2. Prefill-Decode Disaggregation (separate prefill and decode pods)
   3. Expert Parallelism (MoE models only)

**For Aggregated or Expert Parallelism:**
   - "How many GPUs per pod (TP)?" — e.g., 1, 2, 4, 8
   - "How many replicas?" — e.g., 1, 2, 4

**For Prefill-Decode Disaggregation:**
   - "Prefill TP?" — GPUs per prefill pod (e.g., 4)
   - "Decode TP?" — GPUs per decode pod (e.g., 8)
   - "Prefill pods?" — number of prefill pods (e.g., 1, 2, 3)
   - "Decode pods?" — number of decode pods (e.g., 1)

   Example: PTP4 DTP8 with 3 prefill pods and 1 decode pod = `single_test_prefill_tp: 4, single_test_decode_tp: 8, single_test_prefill_pods: 3, single_test_decode_pods: 1`

Set in config:
- `goal: "single_test"`
- `single_test_architecture: "aggregated" | "pd" | "ep"`
- `single_test_tp: N` (for Aggregated/Expert Parallelism)
- `single_test_replicas: N` (for Aggregated/Expert Parallelism)
- `single_test_prefill_tp: N` (for Prefill-Decode Disaggregation)
- `single_test_decode_tp: N` (for Prefill-Decode Disaggregation)
- `single_test_prefill_pods: N` (for Prefill-Decode Disaggregation)
- `single_test_decode_pods: N` (for Prefill-Decode Disaggregation)

8. **Other** — describe your priority.

**Architecture unticks ("What gets tested")** — in the wizard's Test Plan step there is a "What gets tested" panel with one card per architecture: **Aggregated**, **Prefill-Decode Disaggregation**, **Expert Parallelism**, **Pipeline Parallelism**, and — as a separate axis that composes with either path (Aggregated / Expert Parallelism, or Prefill-Decode Disaggregation — or both) — **Data-Parallel + Expert-Parallel** (DeepSeek-class MoE only). Unticking a card skips that architecture entirely (config flags `skip_aggregated`, `skip_pd`, `skip_ep`, `skip_pp`, `skip_dpep`) and also applies to BLIS simulations. Pipeline Parallelism only ever runs on multi-node clusters **without RDMA** (each pipeline stage sits on its own node with node-local TP); the test plan and the run both skip it there otherwise, and skip it when the selected model is not on the Pipeline Parallelism support matrix. If a model cannot run an architecture (e.g. Expert Parallelism for a model with no experts, Data-Parallel + Expert-Parallel for a non-DeepSeek-class MoE, Pipeline Parallelism for an unsupported architecture), the card is disabled with an inline reason; a manual untick is sticky and survives model switches, while an automatic untick made by capability detection is reversible — it re-enables when you select a model that supports the architecture. These flags can also be pinned directly in the `/api/config` payload.

### 3e. Do you expect prefix cache hits?

Explain: **"Prefix caching speeds up requests that share the same beginning — like a system prompt. If many of your users' requests start with the same text, prefix caching can significantly reduce latency."**

Ask: **"Do your requests share a common prefix (system prompt, instructions, context)?"**

- **No / Not sure** → Set prefix cache to 0% (default). The optimization will still enable vLLM's prefix caching, but the benchmark won't simulate cache hits.
- **Yes, most requests share a system prompt** → Explain the options with recommended percentages:

  - **Identical mode** — All requests use the exact same prompt. The percentage is how many requests are duplicates.
    - FAQ bot / fixed prompts: **80-90%** (most questions repeat)
    - Customer support with templates: **50-70%** (many similar queries)
    - General chat: **20-40%** (some repeat questions)

  - **Shared prefix mode** — All requests share the first N% of tokens (like a system prompt), but the rest is unique. The percentage is the fraction of the prompt that's shared across all requests.
    - Coding assistant with shared repo/project context: **50-70%** (project context is ~half the total input)
    - RAG with shared context document: **60-80%** (large shared context, small unique query)
    - Chat with short system prompt: **20-30%** (small system prompt, large user message)
    - Agentic with tool definitions: **60-80%** (tool schemas + instructions dominate the prompt)

  - **Multi-group mode** — Requests come in groups (different tenants, projects, or conversation threads). Within each group, requests share a prefix. Set the number of groups and the cache hit percentage.
    - Multi-tenant platform (5-10 customers): **5-10 groups, 60-80%**
    - Multi-repo coding assistant: **5-10 groups, 50-70%** (each repo has its own context)
    - Agentic with multiple tools/workflows: **3-5 groups, 70-80%** (each workflow shares a tool set)
    - Large enterprise with many teams: **10-20 groups, 40-60%**

For **agentic models** (tool-calling, function-calling, multi-step reasoning): there's typically a very high shared prefix because the system prompt includes tool definitions, instructions, and conversation history. Recommend **shared prefix mode at 60-80%** or **multi-group mode with 5-10 groups at 60-80%** if multiple agents/tools are involved.

### 3f. Any advanced settings?

Ask: **"Do you want to customize any advanced settings, or use defaults?"**

Show the defaults first, then present the FULL options menu exactly as written below. Do NOT abbreviate, summarize, or compress this list — always show every single option with its number. This is the main settings menu that the user will reference throughout configuration.

```
Defaults:
- Test duration: 300s (5 min per test)
- Search depth: top 2 configs per architecture
- P/D search: smart (auto-calculated ratios)
- Latency SLA: none
- Calibrated load + concurrency sweep: yes (top 4 configs at 8 load levels)
- Cache sweep: no
- vLLM auto-tune: on
- EPP preset: cache_optimized (when prefix cache enabled), balanced (otherwise)
- Container images: latest GA

1. Use all defaults — start the optimization
2. Test duration — change how long each test runs
3. Search depth — how many GPU configurations to test
4. Latency SLA — set a maximum acceptable response time
5. Production load analysis — calibrated load + concurrency sweep settings
6. Cache hit sweep — test different cache hit ratios
7. vLLM auto-tune — engine settings
8. EPP routing — request routing strategy
9. Container images — vLLM and EPP versions
10. Network — pod communication, RDMA options
11. Storage — where model weights are stored
12. Other
```

If the user picks a number, jump to that specific section. After handling that section, show the FULL menu again so they can pick another option or choose 1 to start. If they pick 1, use defaults:

If the user says defaults, use:
- Test duration: 300s
- Search depth: top 2 configs per architecture
- P/D search: smart
- Latency SLA: none
- Calibrated load: yes
- Concurrency sweep: yes — after finding the optimal configs, the tool calculates the ideal load for your setup, then tests the top 4 recommendations (Best Balanced, Lowest TTFT, Highest Throughput, Most Efficient) across 8 stress scenarios from light to heavy traffic to show exactly where each config starts to struggle
- EPP tuned sweep: yes
- Cache sweep: no
- EPP preset: `cache_optimized` if prefix cache > 0%, otherwise `balanced`
- Auto-tune vLLM: on (automatically adjusts GPU memory utilization, batch sizes, block sizes)

If the user wants to customize, walk through these sections. For each, explain the default and ask if they want to change it. **Most users should keep defaults** — only change if they have a specific reason.

#### Search strategy

**Test duration** — How long each individual test runs. Default: 300s (5 min). Shorter = faster overall but less stable results. Longer = more accurate.

**How thoroughly do you want to search?**

Explain: The optimizer splits your GPUs in different ways — different numbers of GPUs per pod (called Tensor Parallelism or TP), and different ratios of "thinking" pods (prefill) vs "writing" pods (decode). More combinations = more tests = longer run, but better chance of finding the optimal config.

Ask: **"Do you want to test every possible GPU configuration, or just the ones most likely to be the best?"**

- **"Just the best ones"** → Set `tp_pair_top_n: 2`. The optimizer first measures all GPU-per-pod sizes (TP) to find which work best on your hardware, then picks the top 2 for deeper testing. Each "config" can be a different architecture — Aggregated (all pods do everything), Prefill-Decode Disaggregation (separate prefill and decode pods), or Expert Parallelism (expert parallel for MoE models). So the top 2 might be "Aggregated with 8 GPUs/pod" and "Prefill-Decode Disaggregation with 4 GPUs/pod" for example.
- **"Test more combinations"** → Set `tp_pair_top_n: 3`. Picks the top 3 GPU sizes and crosses them = up to 9 configs across architectures. More thorough, takes longer.
- **"Test everything"** → Set `tp_pair_top_n: 4`. Tests all GPU sizes across all architectures (up to 16 configs). Most thorough but takes significantly longer.
- **"I'm in a hurry"** → Set `tp_pair_top_n: 1`. Only tests the single best GPU size per architecture. Fastest, but might miss a better config.

Default `pd_search_mode: smart` — the optimizer automatically calculates the best prefill/decode pod ratio for each configuration. No need to ask the user about this unless they specifically request exhaustive search.

If the user chose "Test more combinations" or "Test everything", also ask: **"Do you want to test configurations where prefill and decode use different GPU counts per pod? For example, prefill with 8 GPUs per pod and decode with 4 GPUs per pod. This can sometimes find better performance by giving more GPU power to the bottleneck stage."**

- **Yes** → Set `allow_asymmetric_tp: true`. Adds more combinations to test.
- **No** → Keep `allow_asymmetric_tp: false` (default). Prefill and decode use the same GPU count per pod.

NOTE TO SELF (do not tell the user): Asymmetric TP relies on NIXL heterogeneous KV transfer which is still in development and often fails due to NIXL bugs. If the user enables it and tests fail, suggest disabling it and re-running. Do not proactively warn about instability — just handle failures gracefully if they occur.

#### Response time guarantee (optional)

Ask: **"Do you have a latency SLA — a maximum acceptable time before the user sees the first word?"**

If yes:
- **Max response time in ms** — e.g., 500ms, 1000ms, 2000ms
- **Apply to which percentile:**
  - P50 = typical request
  - P90 = 90% of requests (recommended)
  - P95 = 95% of requests
  - P99 = almost every request (strictest)

If no, skip this — no latency constraint.

#### Calibrated load testing (optional)

Explain: **"The optimization stress-tests each configuration at full load to find its limits. But here's the thing — a config that performs poorly under maximum stress might actually be the best choice for your real-world usage. For example, a configuration might struggle at 100 concurrent users but be the fastest option at 50-70 users, which is where your actual traffic sits."**

**"To find the real sweet spot, we can do two things:"**

1. **Calibrated load validation** — Analyzes the stress-test data to calculate a sustainable concurrency level (the point where the system handles load without excessive queuing), then re-tests the best configs at that realistic load. This shows you what performance actually looks like in production — not just under artificial maximum stress.

2. **Concurrency sweep** — After finding the sweet spot, runs the best configs at several concurrency levels around it (some below, some above) to map the full performance curve. This generates charts showing exactly where latency starts to degrade as load increases — the "knee point." Extremely useful for capacity planning: you can see "at 60 users latency is 200ms, at 80 it's 400ms, at 100 it's 1200ms" and decide where your comfort zone is.

Ask: **"Do you want to run both of these? It adds extra tests but gives you the full picture of how each config performs across different load levels — not just at maximum stress."**

- **Yes, full production analysis** → Set `calibrated_load_enabled: true` and `inferencex_sweep_enabled: true`. Calibrated validation finds the sweet spot, then concurrency sweep maps the curve around it.
- **Just calibrated validation** → Set `calibrated_load_enabled: true`. Shows realistic performance at the sweet spot but no sweep charts across multiple levels.
- **Skip** → Use the stress-test results as-is. Faster, but you only see max-load performance.

Note: Calibrated load validation must be enabled for concurrency sweep to work — the sweep centers its levels around the calibrated concurrency. You cannot enable concurrency sweep without calibrated load.

If the user enables concurrency sweep, explain:

**"Now that we know which configurations work best, we'll test each one by simulating different numbers of users working in parallel — for example 20 users, 40 users, 60 users, 80 users, and so on. Think of it like test-driving a car at different speeds — a car might feel great at 60 mph but struggle at 90. Same with inference: a config that's amazing at 50 users might fall apart at 80, while another config that looked worse in the stress test actually performs better at medium load.**

**We'll take the top recommendation configs — the ones our recommendation engine picked as Best Balanced, Lowest TTFT, Highest Throughput, and Most Efficient (plus the best config per architecture under the default architecture-aware sweep) — and run each through 8-10 stress scenarios, from light traffic all the way up to heavy load. That gives us a complete performance map: you'll see exactly where each config starts to struggle and where it shines."**

Then set:
- `concurrency_sweep_count: 8` (8 stress scenarios from light to heavy load)
- `concurrency_sweep_step_pct: 20`
- `concurrency_sweep_mode: "all_recommendations"` — which configs the sweep covers:
  - `architecture_aware` (default) — best config per architecture, plus the overall recommendations
  - `all_recommendations` — just the 4 recommendation configs (Best Balanced, Lowest TTFT, Highest Throughput, Most Efficient)
  - `all` — every tested config (many more tests, substantially longer run)
  (Legacy: `concurrency_sweep_all_configs: true` maps to `all`; `concurrency_sweep_max_configs` is ignored.)
- `concurrency_sweep_use_epp_tuned: true`

If the user wants to customize:
- They can change the number of user loads (fewer = faster, more = smoother curve)
- They can specify exact user counts instead (e.g., "10, 30, 50, 80, 100, 150") via `concurrency_sweep_levels: [10, 30, 50, 80, 100, 150]`
- They can widen the sweep — `architecture_aware` (default) covers the best per architecture plus the recommendations; `all_recommendations` sweeps only the 4 recommendations; `all` sweeps every tested config.

#### Cache hit sweep (optional)

Only relevant if the user enabled prefix cache simulation. Ask: **"Do you want to test how different cache hit ratios affect performance?"**

- **Cache hit sweep** — Tests best configs at multiple cache hit levels (e.g., 0%, 20%, 40%, 60%, 80%). Shows how much prefix caching helps.
- **Cache hit sweep at calibrated concurrency** — Same but at realistic production load.

Default: off.

#### EPP (Endpoint Picker) — request routing

Explain: **"When you have multiple pods serving your model, the EPP (Endpoint Picker) decides which pod handles each request. This matters a lot — especially with prefix caching, because sending a request to a pod that already has the prompt prefix cached means it doesn't need to reprocess it, saving time and GPU compute."**

If the user selected prefix cache > 0%, suggest: **"Since you're using shared prefix caching, I'd suggest `cache_optimized` — it routes requests to pods that already have the prefix cached, which maximizes the benefit of caching."**

Presets:
- **`cache_optimized`** — prioritizes routing requests to pods that already have the prompt prefix cached. Best when prefix cache is enabled.
- **`balanced`** — equal weight across cache, memory, queue depth, and active requests. Good default for most workloads.
- **`queue_balanced`** — prioritizes routing to the least busy pod. Best for diverse prompts with low cache hits.
- **`latency_aware`** — uses latency prediction to route to pods that can meet the SLO target. Requires a latency SLA to be set.
- **`custom`** — build your own scoring weights from individual plugins (see below).

If the user wants custom, or wants to understand what the presets actually do under the hood, show the scoring plugins:

**EPP Scoring Plugins:**
| Plugin | Description | Default Weight |
|--------|-------------|---------------|
| `prefix-cache-scorer` | Routes to pods that already have parts of the prompt cached in GPU memory. | 3 |
| `kv-cache-utilization-scorer` | Favors pods with more free GPU memory for KV cache (can handle longer sequences). | 2 |
| `queue-scorer` | Favors pods with shorter request queues. Prevents overloading a single pod. | 2 |
| `latency-scorer` | Uses predicted latency to route to pods that can meet the SLO target. Requires latency SLA to be enabled. | 3 |
| `precise-prefix-cache-scorer` | Tracks KV cache state in real time for exact prefix match scoring. More accurate than approximate prefix-cache-scorer but higher overhead. | 3 |
| `active-request-scorer` | Scores by number of in-flight requests. Load-aware alternative to queue-scorer. | 2 |
| `no-hit-lru-scorer` | For cold requests with no cache hits, ranks pods by least-recently-used to spread load across underutilized pods. | 1 |
| `session-affinity-scorer` | Routes requests from the same session/user to the same pod for better cache reuse across a conversation. | 2 |

Each plugin can be enabled/disabled and given a weight (higher = more influence on routing decisions). For example, a user might say "I want cache-optimized but also add session affinity for my chat app" — in that case set `prefix-cache-scorer: 3, session-affinity-scorer: 2, kv-cache-utilization-scorer: 1`.

#### vLLM engine settings

Explain: **"The vLLM engine has many settings that affect how your GPU memory is used, how many requests can run in parallel, how tokens are batched, and much more. ServeIt Studio can automatically tune all of these based on your model, GPU, and workload — or you can use the upstream vLLM defaults as a baseline."**

Before asking, check if the model is very large and might benefit from offloading. A model needs offloading when it can barely fit in GPU memory:
- On H100 (80GB): models requiring TP8 or higher (roughly 400B+ parameters)
- On H200 (140GB): models requiring TP8 or higher (roughly 550B+ parameters)
- On A100 (80GB): models requiring TP4 or higher (roughly 200B+ parameters)

If the model is in this range, mention: **"This is a very large model. If it's tight on GPU memory, we can offload some model weights or KV cache to CPU RAM to free up space for more concurrent users. Auto-tune will handle this if needed, but let me know if you want to configure it explicitly."**

Ask: **"Do you want ServeIt Studio to auto-tune the engine settings, or start with upstream defaults?"**

- **Auto-tune (default: on)** → Set `advanced_vllm_custom_enabled: true`. ServeIt Studio calculates optimal values for memory utilization, batch sizes, block sizes, sequence limits, and more based on your specific model + GPU + workload combination.
- **Upstream defaults** → Set `advanced_vllm_custom_enabled: false`. Uses vLLM's built-in defaults. Good for comparing "what does tuning actually improve?"

If the user picks auto-tune, ask: **"Do you want to see all available engine settings, or let ServeIt Studio handle everything?"**

If the user wants to see all options, print these tables:

**Core memory & batching:**
| Setting | Description | Auto value |
|---------|-------------|------------|
| `max-model-len` | Max total text length (input + output) per request. Larger = more GPU memory reserved, fewer concurrent users. | Calculated from ISL + OSL |
| `gpu-memory-utilization` | Fraction of GPU memory the engine can use (0.5-0.99). Higher = more room for concurrent requests, less safety margin. | Calculated from model size + GPU VRAM |
| `max-num-seqs` | Max requests processed simultaneously. Too high = OOM, too low = wasted GPU. | Calculated from concurrent users + GPU count |
| `max-num-batched-tokens` | Max tokens in a single batch. Larger batches = better throughput, more memory. | Calculated from workload |
| `block-size` | Tokens per KV cache block. Larger blocks reduce overhead. Must be power of 2. Min 128 for P/D mode. | Calculated from sequence length |

**Precision:**
| Setting | Description | Auto value |
|---------|-------------|------------|
| `dtype` | Model weight precision (auto, float16, bfloat16). Lower = less memory, slightly lower quality. | Detected from model config |
| `kv-cache-dtype` | KV cache precision. FP8 halves cache memory, fitting more concurrent users. | Same as model dtype |

**Parallelism:**
| Setting | Description | Auto value |
|---------|-------------|------------|
| `pipeline-parallel-size` | Split model across GPU groups in sequence. Only for models too large for TP alone. | 1 |

**Tool calling & reasoning:**
| Setting | Description | Auto value |
|---------|-------------|------------|
| `tool-call-parser` | How the engine parses function/tool calls (hermes, mistral, etc.). Only if your app uses tool calling. | Disabled |
| `reasoning-parser` | Chain-of-thought extraction. For reasoning models (DeepSeek-R1, Qwen3). | Disabled |
| `chat-template-content-format` | How chat content is formatted. Some models (GLM) need 'string'. | Auto |

**Performance tuning:**
| Setting | Description | Auto value |
|---------|-------------|------------|
| `headroom` | Safety margin for throughput calculation. Higher = more conservative. | 1.3 (30%) |
| `memory-reserve-pct` | Extra GPU memory reserve for OOM safety. | 0% |
| `http-timeout-keep-alive` | Keep-alive timeout. Increase for agentic requests that idle between tool calls. | 5s |

**Offloading (for very large models):**
| Setting | Description | Auto value |
|---------|-------------|------------|
| `cpu-offload-gb` | Offload KV cache to CPU RAM. Extends prefix cache for long sessions. Prefill-Decode Disaggregation mode only. | Disabled |
| `weight-cpu-offload-gb` | Offload model weights to CPU. Frees GPU for KV cache, slower inference. | Disabled |
| `model-loader-extra-config` | Multi-threaded model loading for 550B+ models. | Disabled |

**MoE-specific (auto-detected for MoE models):**
| Setting | Description | Auto value |
|---------|-------------|------------|
| `dbo-prefill-token-threshold` | Min tokens to trigger Dual Batch Overlap on prefill. | 32 |
| `dbo-decode-token-threshold` | Min tokens to trigger Dual Batch Overlap on decode. | 32 |
| `moe-backend` | MoE expert computation backend (deep_gemm for DeepSeek-style). | deep_gemm when MoE detected |
| `all2all-backend` | MoE all-to-all communication backend. High-throughput for prefill, low-latency for decode. | Auto per role |

**Nemotron / Mamba-hybrid specific:**
| Setting | Description | Auto value |
|---------|-------------|------------|
| `prefix-cache-retention` | Prefix cache retention interval. Set to 0 for Mamba-hybrid models to improve multi-turn cache hit rates. | vLLM default (set 0 for Nemotron) |
| `ssm-conv-state-layout` | SSM convolution state layout. Required for Mamba-hybrid models like Nemotron. | vLLM default (set DS for Nemotron) |

**Toggle flags:**
| Flag | Description | Auto |
|------|-------------|------|
| `enable-prefix-caching` | Reuse computation for shared prompt prefixes. | On |
| `enable-expert-parallel` | Split MoE experts across GPUs. | On when MoE detected |
| `enable-dbo` | Overlap MoE communication with compute. | On when MoE detected |
| `enable-eplb` | Balance expert load across GPUs. | On when MoE detected |
| `trust-remote-code` | Allow custom Python from HuggingFace. Required by some models. | On |
| `disable-log-requests` | Reduce log noise during benchmarks. | On |
| `enable-auto-tool-choice` | Auto tool/function calling. | Off |
| `enable-bidirectional-kv` | Bidirectional KV transfer. For Nemotron and agentic serving. | Off |
| `disable-custom-all-reduce` | Disable optimized GPU-to-GPU comms. Only if NCCL errors. | Off |
| `vllm-debug-logs` | Verbose vLLM engine logs. Very noisy, only for troubleshooting. | Off |
| `nccl-debug-logs` | Verbose NCCL communication logs. Very noisy, only for multi-GPU networking issues. | Off |

**Validate overrides before applying:**
- `gpu-memory-utilization` must be 0.5–0.99
- `max-model-len` must be ≥ ISL + OSL
- `max-num-seqs` should not exceed concurrent users by more than 2×
- `pipeline-parallel-size` must evenly divide GPU count
- `block-size` must be a power of 2 (8–512)
- `dtype` must match what the model supports

Most users should let auto-tune handle everything. The tables above cover all available settings — only surface them if the user asks.

#### Infrastructure & Deployment

This section configures how pods are deployed and communicate. Most of this is auto-detected from the cluster scan — only ask the user if something needs changing.

**Container images:**

The cluster scan detects installed infrastructure versions. Show what was detected and ask:

**"Which container images would you like to use?"**
- **Latest GA release** — show the user the latest stable versions available and mention them by version number:
  - Inference engine: `ghcr.io/llm-d/llm-d-cuda:<latest_tag>`
  - EPP scheduler: `ghcr.io/llm-d/llm-d-router-endpoint-picker:<latest_tag>`
- **Custom images** — the user provides their own image URLs (e.g., for testing a pre-release, internal build, or a different registry).

To find the latest available tags, check the container registry. Show the user the top 3-5 stable tags (exclude `latest`, `dev`, `nightly` — prefer versioned tags like `v0.8.0`, `v0.9.0`).

**Network type:**

The cluster scan detects which networking options are actually available on this cluster. Only show what was found — do not list options that don't exist on the cluster.

Ask: **"How would you like the pods to communicate? Based on the cluster scan, these options are available:"**

Then list only the detected options. The scan result contains `network_type` (the auto-detected best option) and `available_networks` / `dranet_available` fields. Common detected options:
- **DRA** — GPU+NIC affinity via device classes. Fastest, modern approach.
- **SR-IOV** — dedicated virtual NIC per pod for RDMA.
- **Host Network** — pods share the host's network stack.
- **NAD** — Multus secondary networks.
- **TCP** — standard Kubernetes networking. Always available as a fallback.

Tell the user which one was auto-detected as the best fit and why. For multi-node inference, RDMA-capable networking (DRA, SR-IOV) makes a significant performance difference.

**When using DRA:** The scan returns `device_classes` for each DRA option. Look for a device class with `kind: gpu_nic_pair` — this ensures each pod gets a GPU and NIC that are on the same PCIe bus, giving the best RDMA performance. If a `gpu_nic_pair` class exists (e.g., `composite-gpu-nic-pair`), use it. If only `gpu` classes exist (no NIC pairing), the pod will get a GPU but the NIC assignment won't be topology-aware — still works but may have lower RDMA throughput. Set the chosen device class in `selected_dra_classes` config field.

**Storage class for model cache:**

The scan returns all available storage classes. Show them to the user and explain the trade-offs:

Ask: **"Where should the model weights be stored? This matters a lot for large models — a 70B model is ~140GB, and downloading it over the network to each pod can take 30+ minutes on NFS but only 2-3 minutes on local NVMe."**

Explain the options based on what the scan found:

- **Local NVMe / hostPath** (e.g., `hostpath-nvme`) — the model is stored directly on each GPU node's local NVMe disk. Fastest option (~2-3 GB/s read speed). Each node has its own copy. **Best for large models (30B+) and multi-node setups.** Requires the HostPath Provisioner (HPP) or similar operator to be installed, and local disks must be available on ALL GPU nodes the user plans to use. If local disk doesn't cover all GPU nodes, warn the user.
- **NFS / shared filesystem** (e.g., `nfs`, CephFS, EFS) — the model is stored once on a shared volume. All pods read from the same copy. Two options:
  1. **Single shared PVC** — simplest, but creates contention when multiple pods load the model simultaneously. Fine for small models or few pods.
  2. **Per-node PVCs** — one RWX PVC per GPU node. Reduces contention, model is downloaded once per node. More setup but better for large models.
  For large models on NFS, initial model loading can take 20-40 minutes per pod as each pod reads the full model over the network.
- **Block storage** (e.g., `ibmc-vpc-block`, `gp3`, LVMS) — cloud or local block devices. Usually RWO (one pod at a time). **Can only support single-node deployments** — each PVC can only be mounted on one node, so multi-node inference won't work with RWO alone.

**If no local disk is available and the model is large (30B+)**, suggest: "For the best performance with large models, I'd recommend setting up local NVMe storage using the HostPath Provisioner (HPP). This gives each node direct access to its NVMe drives — a 70B model loads in ~2 minutes vs 30+ minutes on NFS. See `docs/local-nvme-hostpath-setup.md` for setup instructions."

If the scan found a local disk SC with `is_local: true` and `gpu_nodes_covered >= gpu_node_count`, suggest it:

**"I found local NVMe storage (`hostpath-nvme`) available on all your GPU nodes. This gives the fastest model loading — the model is read directly from each node's NVMe drive instead of over the network. I'd suggest using this."**

If local disk is available but doesn't cover all GPU nodes, warn:

**"Local NVMe storage is only available on X of Y GPU nodes. For multi-node inference, every GPU node needs local storage. You can either limit your tests to the X nodes with local disk, or use shared storage (NFS) for all nodes."**

If no local disk is available and the model is large (30B+), suggest:

**"This is a large model (~XGB). With network-based storage (NFS), each pod will need to download the full model over the network, which can take 20-40 minutes. If you're able to set up local disk storage using the HostPath Provisioner (HPP) or a similar solution, it would significantly speed up model loading. See `docs/local-nvme-hostpath-setup.md` for setup instructions."**

Set the chosen SC in the config:
- If local disk: set `storage_class`, `per_node_storage: true`, `local_disk_path` from the SC's `local_path` field
- If shared/NFS: set `storage_class`, `per_node_storage: false`

**GPU allocation:**

Already determined during setup. Confirm:
- Total GPUs available and how many will be used
- Which nodes are selected (all or specific)

**Gateway class:**

Auto-detected (usually Istio). Only mention if the user needs to know or if there's an issue.

**Namespace:**

The instance namespace is set during instance creation. No need to ask again.

### Summary before starting

Before proceeding, show a complete summary of ALL choices and ask the user to confirm. Include every setting — do not skip any. This is the user's last chance to change something before a potentially multi-hour optimization run.

```
Ready to optimize:

  Model:            <model>
  Prompt length:    <ISL> tokens (~<ISL*4> characters)
  Response length:  <OSL> tokens (~<OSL*4> characters)
  Concurrent users: <users>
  Priority:         <response time / throughput / full coverage>
  Prefix cache:     <off / X% identical / X% shared prefix / multi-group with N groups>
  Search depth:     <top 1/2/3/all combinations>
  P/D search:       <smart / exhaustive>
  Asymmetric TP:    <yes / no>
  Latency SLA:      <none / Xms at PYY>
  Calibrated load:  <yes / no>
  Concurrency sweep: <yes — architecture_aware/all_recommendations/all, K user loads / no>
  EPP tuned sweep:  <yes / no>
  Cache sweep:      <yes / no>
  vLLM auto-tune:   <on / off + any overrides listed>
  EPP preset:       <preset name — Plugin(W) + Plugin(W) + ...>

  Infrastructure:
    Engine image:    <vLLM image:tag>
    Scheduler image: <EPP image:tag>
    Network:         <type> — <device class or details>
    Storage:         <SC name> (<local NVMe X/Y nodes / shared NFS / block>)
    Local disk:      <path or N/A — using shared storage>
    GPUs:            <N>x <GPU_MODEL> across <M> nodes
    Nodes:           <all / pinned to specific nodes>
    Gateway:         <Istio / other>

Shall I start the optimization?
```

Wait for the user to confirm before proceeding. If they want to change anything, go back to that specific section.

---

## Step 4: Authentication

```bash
URL="<instance URL from Step 2>"
curl -sk -c /tmp/serveit-cookies.txt "$URL/login" \
  -d "username=admin&password=serveit" -L -o /dev/null
```

---

## Step 5: Save Configuration

**First, lock the config** to prevent the browser UI from overwriting our settings. The UI auto-saves on every page load and navigation — without locking, it will clobber the config we set via REST.

```bash
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/config/lock"
```

Then save ALL the settings the user confirmed. Include every field — missing fields will use server defaults which may not match what was agreed.

```bash
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/config" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "<MODEL>",
    "isl": <ISL>,
    "osl": <OSL>,
    "isl_stdev": <ISL_STDEV or null>,
    "osl_stdev": <OSL_STDEV or null>,
    "users": <USERS>,
    "goal": "<OBJECTIVE>",
    "max_gpus": <GPUS>,
    "duration": <DURATION>,
    "stop_mode": "duration",
    "storage_class": "<MODEL_CACHE_SC>",
    "per_node_storage": <true/false>,
    "local_disk_path": "<path or null>",
    "warmup_enabled": <true/false>,
    "warmup_duration_s": <SECONDS or null>,
    "use_achievable_qps": false,
    "advanced_vllm_custom_enabled": <true/false>,
    "epp_custom_enabled": true,
    "epp_preset": "<EPP_PRESET>",
    "epp_benchmark": false,
    "image": "<ENGINE_IMAGE>",
    "scheduler_image": "<SCHEDULER_IMAGE>",
    "network_type": "<dra/nad/eth0/etc>",
    "selected_dra_classes": [{"name": "<DEVICE_CLASS>"}],
    "prefix_cache_hit_pct": <0-100>,
    "prefix_cache_mode": "<identical/shared_prefix/multi_group>",
    "prefix_cache_groups": <N>,
    "tp_pair_top_n": <1-4>,
    "pd_search_mode": "<smart/exhaustive>",
    "allow_asymmetric_tp": <true/false>,
    "latency_constraint_enabled": <true/false>,
    "latency_constraint_ms": <MS or 500>,
    "latency_constraint_percentile": "<p50/p90/p95/p99>",
    "calibrated_load_enabled": <true/false>,
    "inferencex_sweep_enabled": <true/false>,
    "concurrency_sweep_count": <N or null>,
    "concurrency_sweep_step_pct": <20>,
    "concurrency_sweep_mode": "<architecture_aware|all_recommendations|all>",
    "concurrency_sweep_use_epp_tuned": <true/false>,
    "cache_sweep_enabled": <true/false>,
    "workload_mode": "synthetic",
    "rate_type": "concurrent"
  }'
```

**Goal-specific fields** — add these to the config JSON above depending on the `goal` value:

For `goal: "aggregated_only"`, `"pd_only"`, or `"ep_only"` — no extra fields needed, just set the goal.

For `goal: "single_test"` — add the single test fields:

```json
// Single test: Aggregated TP4 with 2 replicas (8 GPUs)
{"goal": "single_test", "single_test_architecture": "aggregated", "single_test_tp": 4, "single_test_replicas": 2}

// Single test: Prefill-Decode Disaggregation with 3 prefill pods × TP4 + 1 decode pod × TP8 (20 GPUs)
{"goal": "single_test", "single_test_architecture": "pd", "single_test_prefill_tp": 4, "single_test_decode_tp": 8, "single_test_prefill_pods": 3, "single_test_decode_pods": 1}

// Single test: Expert Parallelism TP2 with 4 replicas (8 GPUs, MoE only)
{"goal": "single_test", "single_test_architecture": "ep", "single_test_tp": 2, "single_test_replicas": 4}
```

For `goal: "long_run"` — soak testing (memory-leak / degradation detection). ONE deployment, N benchmark cycles of the SAME workload. Add:

```json
{"goal": "long_run", "long_run_cycles": 50, "single_test_architecture": "aggregated", "single_test_tp": 1, "single_test_replicas": 8}
```

Optional `parallel_workloads` — N workload shapes running simultaneously (one merged result per cycle). Each shape overrides the global ISL/OSL/concurrency for its own traffic:

```json
"parallel_workloads": [
  {"name": "W1-big-prefix", "prefix_tokens": 4800, "isl": 6000, "isl_min": 4800, "isl_max": 7200, "osl": 500, "concurrency": 3},
  {"name": "W2-mid", "prefix_tokens": 300, "isl": 4500, "isl_min": 3000, "isl_max": 6000, "osl": 200, "concurrency": 4},
  {"name": "W3-burst", "prefix_tokens": 150, "isl": 4500, "isl_min": 3000, "isl_max": 6000, "osl": 100, "concurrency": 5}
]
```

Long-run mechanics to know when reading consoles and reports:
- All cycles share ONE deterministic deploy key (`longrun-<arch>-tp<N>-...`); each cycle gets its own test_id (`...-cNNN`). Pods deploy at cycle 1 and are reused by every later cycle — the reuse check probes each pod's vLLM `/health` (NOT a log-tail grep; the old check deleted healthy pods after ~18 cycles when the startup line scrolled away).
- Between cycles: fixed 90s settle, per-cycle resource snapshots (RSS/smaps) for leak trending.
- **Two-pass profiling** (tests ≥240s with pprof enabled): pass A runs a short 90s load WITH the torch profiler (its data discarded — the trace export freezes the fleet ~3 min); a gate waits for every pod's export (force-stopping stragglers the EPP starved of steps); profiles are collected; then pass B runs the full clean measurement. Pass B console lines are the real results. Expect ~13-17 min/cycle.
- Resume (`POST /api/resume_optimization {"run_id": N}`) skips completed cycles, restores the full config from the run record, and reuses the running pods.

**CRITICAL — session-state leak**: fields OMITTED from the start payload fall back to the last-saved UI wizard state (`ui_session_state`), which can silently change between runs. Observed casualties: `advanced_vllm_custom_enabled: true` leaked a broken speculative config (crashloop), `epp_custom_enabled: false` silently swapped runs to llm-d default EPP routing. **Always pin these explicitly in programmatic payloads**: `advanced_vllm_custom_enabled`, `epp_custom_enabled`, `epp_preset`, and include `epp_config.raw_yaml` when using a custom EPP profile (raw_yaml now wins over the flag, but pin anyway).

**Quick reference — complete config examples by goal:**

```json
// Full coverage (default) — full sweep across all architectures ("balanced" is accepted as a legacy alias)
{"goal": "full_coverage", "model": "RedHatAI/Qwen2.5-Coder-32B-Instruct-FP8-dynamic", "isl": 2000, "osl": 2000, "users": 50, "max_gpus": 8, "tp_pair_top_n": 2, "calibrated_load_enabled": true, "inferencex_sweep_enabled": true}

// TTFT — optimize for latency only
{"goal": "ttft", "model": "meta-llama/Llama-3.1-8B-Instruct", "isl": 4000, "osl": 500, "users": 20, "max_gpus": 8}

// Throughput — optimize for req/s
{"goal": "throughput", "model": "RedHatAI/Meta-Llama-3.1-70B-Instruct-FP8-dynamic", "isl": 2000, "osl": 2000, "users": 100, "max_gpus": 16}

// Aggregated only — skip Prefill-Decode Disaggregation and Expert Parallelism
{"goal": "aggregated_only", "model": "Qwen/Qwen3-32B", "isl": 2000, "osl": 2000, "users": 50, "max_gpus": 8}

// Prefill-Decode Disaggregation only — skip Aggregated and Expert Parallelism
{"goal": "pd_only", "model": "RedHatAI/Meta-Llama-3.1-70B-Instruct-FP8-dynamic", "isl": 2000, "osl": 2000, "users": 100, "max_gpus": 16}

// Expert Parallelism only — MoE models only
{"goal": "ep_only", "model": "RedHatAI/Qwen3-Coder-480B-A35B-Instruct-FP8", "isl": 2000, "osl": 2000, "users": 50, "max_gpus": 16}

// Single test — Prefill-Decode Disaggregation with PTP4/DTP8, 2 prefill pods + 1 decode pod
{"goal": "single_test", "single_test_architecture": "pd", "single_test_prefill_tp": 4, "single_test_decode_tp": 8, "single_test_prefill_pods": 2, "single_test_decode_pods": 1, "model": "RedHatAI/Meta-Llama-3.1-70B-Instruct-FP8-dynamic", "isl": 2000, "osl": 2000, "users": 50, "max_gpus": 16}

// Single test — Aggregated 8xTP1 with custom EPP and pre-built dataset
// Use case: A/B testing EPP routing strategies on a specific config with a specific dataset
{"goal": "single_test", "single_test_architecture": "aggregated", "single_test_tp": 1, "single_test_replicas": 8,
 "model": "RedHatAI/gemma-4-26B-A4B-it-FP8-Dynamic",
 "isl": 15000, "osl": 1000, "users": 50, "max_gpus": 8,
 "test_duration": 480,
 "workload_mode": "dataset",
 "dataset_source": "/mnt/storage/prefix-cache-datasets/prefix-cache-identical-3780180771.jsonl",
 "dataset_column": "prompt",
 "dataset_max_output": 1000,
 "prefix_cache_hit_pct": 100,
 "epp_preset": "balanced",
 "epp_custom_enabled": true,
 "epp_config": {
   "preset": "balanced",
   "plugins": {
     "prefix_cache": {"enabled": true, "weight": 3},
     "kv_cache": {"enabled": true, "weight": 2},
     "queue": {"enabled": true, "weight": 2},
     "active_request": {"enabled": true, "weight": 2},
     "token_load": {"enabled": false, "weight": 0},
     "slo": {"enabled": false, "weight": 0},
     "prefixCacheAffinityEnabled": true
   }
 }}

// GLM-5.3 — 1M context Prefill-Decode Disaggregation split with HiSparse (PCP prefill + sparse MLA decode)
// Agentic multi-user workload: 300 turns, 160K first-turn context, 15s tool delay
// Real text corpus, 60% prefix cache (10 groups), ISL=7000±3000, OSL=500±500
// Requires: quay.io/llm-d/llm-d-cuda-ubuntu@sha256:38fbb9970ecaaef364a62c2119b96c6b9b135f186f9e64ee9aa9e19bc22de7f5
// Context parallelism: prefill CPS=auto (= prefill TP) for PCP
// HiSparse: sparse_mla_force_mqa=true on prefill pods to handle 1M KV cache
// MTP speculative: decode=3 tokens, prefill=1 token (requires mask_token_id=154822 for GLM)
{"goal": "pd_only",
 "model": "zai-org/GLM-5.3",
 "isl": 7000, "osl": 500, "isl_stdev": 3000, "osl_stdev": 500,
 "first_prompt_tokens": 160000, "first_prompt_tokens_stdev": 233600,
 "first_prompt_tokens_min": 10000, "first_prompt_tokens_max": 990000,
 "users": 30, "turns": 300,
 "turn_delay": 15, "turn_delay_stdev": 55, "turn_delay_min": 1, "turn_delay_max": 100,
 "prefix_cache_hit_pct": 60, "prefix_cache_mode": "multi_group", "prefix_cache_groups": 10,
 "use_corpus": true, "workload_mode": "dataset",
 "max_gpus": 32,
 "image": "quay.io/llm-d/llm-d-cuda-ubuntu@sha256:38fbb9970ecaaef364a62c2119b96c6b9b135f186f9e64ee9aa9e19bc22de7f5",
 "advanced_vllm": {
   "max_model_len": {"mode": "custom", "value": 1000000},
   "block_size": {"mode": "custom", "value": 128},
   "kv_cache_dtype": {"mode": "custom", "value": "fp8"},
   "enable_expert_parallel": {"mode": "on"},
   "enable_prefix_caching": {"mode": "on"},
   "speculative_method": "mtp",
   "num_speculative_tokens": {"mode": "custom", "value": 3},
   "prefill_speculative_num_tokens": {"mode": "custom", "value": 1},
   "prefill_attention_config": {"mode": "custom", "value": "{\"sparse_mla_force_mqa\":true}"},
   "context_parallel_entries": [
     {"flag": "--prefill-context-parallel-size", "value": null}
   ]
 }}

// Long run (soak) — 50 cycles of a 3-shape parallel workload on 8xTP1,
// custom EPP profile via raw_yaml, torch+EPP profiling on.
// Note the explicitly pinned flags (session-state leak protection).
{"goal": "long_run",
 "model": "RedHatAI/gemma-4-31B-it-FP8-dynamic",
 "isl": 6000, "osl": 500, "users": 100,
 "max_gpus": 8, "duration": 300, "stop_mode": "duration",
 "long_run_cycles": 50,
 "single_test_architecture": "aggregated", "single_test_tp": 1, "single_test_replicas": 8,
 "advanced_vllm_custom_enabled": false,
 "epp_custom_enabled": true,
 "epp_config": {
   "preset": "custom",
   "raw_yaml": "plugins:\n  - type: approx-prefix-cache-producer\n  - type: inflight-load-producer\n  - type: prefix-cache-affinity-filter\n  - type: token-load-scorer\nschedulingProfiles:\n  - name: default\n    plugins:\n      - pluginRef: prefix-cache-affinity-filter\n      - pluginRef: token-load-scorer"
 },
 "prefix_cache_hit_pct": 50, "prefix_cache_mode": "multi_group", "prefix_cache_groups": 20,
 "use_corpus": true, "workload_mode": "synthetic",
 "enable_pprof": true, "enable_epp_profile": true,
 "parallel_workloads": [
   {"name": "W1-big-prefix", "prefix_tokens": 4800, "isl": 6000, "isl_min": 4800, "isl_max": 7200, "osl": 500, "concurrency": 3},
   {"name": "W2-mid", "prefix_tokens": 300, "isl": 4500, "isl_min": 3000, "isl_max": 6000, "osl": 200, "concurrency": 4},
   {"name": "W3-burst", "prefix_tokens": 150, "isl": 4500, "isl_min": 3000, "isl_max": 6000, "osl": 100, "concurrency": 5}
 ]}

// run.py equivalent — why is run.py needed?
// The control plane is plain REST; Socket.IO is only used for live console streaming.
// run.py handles:
//   1. Session cookie auth  2. Scan/download wait  3. Config save
//   4. Optimization start  5. Progress polling
// For one-shot runs where storage is already set up, you can use just curl:
//
//   URL="https://serveit-admin-kermit-kermit-ui-inftune.apps.ocp4.intlab.redhat.com"
//   # 1. Login
//   curl -sc /tmp/sck -X POST "$URL/login" -d "username=admin&password=serveit123" -L -o /dev/null
//   # 2. Save config (replace values as needed)
//   curl -sb /tmp/sck -X POST "$URL/api/config" -H 'Content-Type: application/json' -d '{...}'
//   # 3. Start optimization
//   curl -sb /tmp/sck -X POST "$URL/api/start_optimization"
//
// run.py automates all of this end-to-end including waiting for results.
// (Socket.IO is only used for live console streaming; the control plane is plain REST.)

// run.py full command for this workload — note run.py supports a minimal flag
// set (no --turns / --first-prompt-tokens / agentic-workload flags), so for
// agentic workloads prefer the REST config payload shown above.
// (run.py lives at .claude/skills/serveit-run/run.py in this checkout — it is
// not tracked in the public repo, so a fresh clone needs the skill installer.)
// python3 .claude/skills/serveit-run/run.py \
//   --url <instance-url> --model zai-org/GLM-5.3 --objective pd_only --gpus 32 \
//   --isl 7000 --isl-stdev 3000 --osl 500 --osl-stdev 500 --users 30 \
//   --prefix-cache-pct 60 --prefix-cache-mode multi_group --prefix-cache-groups 10 \
//   --storage-class serveit-local

// Agentic workload — Nemotron-3-Ultra-550B (replicates llm-d guide)
// Multi-turn with 160K dynamic system prompt, tool call delays, CPU KV offload
{"goal": "single_test", "single_test_architecture": "pd",
 "single_test_prefill_tp": 8, "single_test_decode_tp": 8,
 "single_test_prefill_pods": 3, "single_test_decode_pods": 1,
 "model": "RedHatAI/NVIDIA-Nemotron-3-Ultra-550B-A55B-FP8-block",
 "isl": 1500, "osl": 425, "isl_stdev": 1200, "osl_stdev": 825,
 "isl_min": 100, "isl_max": 10000, "osl_min": 50, "osl_max": 10000,
 "first_prompt_tokens": 160000, "first_prompt_tokens_stdev": 233600,
 "first_prompt_tokens_min": 10000, "first_prompt_tokens_max": 990000,
 "prefix_tokens": 3000, "prefix_count": 1,
 "users": 30, "turns": 540,
 "stop_mode": "requests", "max_requests": 100,
 "turn_delay": 15, "turn_delay_stdev": 55, "turn_delay_min": 1, "turn_delay_max": 100,
 "max_gpus": 32, "image": "vllm/vllm-openai:v0.26.0",
 "advanced_vllm": {
   "max_model_len": {"mode": "custom", "value": 262144},
   "block_size": {"mode": "default"},
   "kv_cache_dtype": {"mode": "custom", "value": "fp8"},
   "cpu_offload_gb": {"mode": "custom", "value": 200},
   "enable_expert_parallel": {"mode": "on"},
   "enable_bidirectional_kv": {"mode": "on"},
   "prefix_cache_retention": {"mode": "custom", "value": 0},
   "ssm_conv_state_layout": {"mode": "custom", "value": "DS"}
 }}
```

### Verify configuration was saved

After saving, read back the config and verify the critical fields match what was agreed:

```bash
curl -sk -b /tmp/serveit-cookies.txt "$URL/api/config" | python3 -c "
import json, sys
cfg = json.load(sys.stdin)
checks = {
    'model': '<MODEL>',
    'isl': <ISL>,
    'osl': <OSL>,
    'users': <USERS>,
    'goal': '<OBJECTIVE>',
    'max_gpus': <GPUS>,
    'storage_class': '<SC>',
    'per_node_storage': <true/false>,
    'local_disk_path': '<PATH or None>',
    'warmup_enabled': <true/false>,
    'warmup_duration_s': <SECONDS or None>,
    'network_type': '<NETWORK>',
    'epp_preset': '<EPP_PRESET>',
    'prefix_cache_hit_pct': <PCT>,
    'tp_pair_top_n': <DEPTH>,
    'calibrated_load_enabled': <true/false>,
    'inferencex_sweep_enabled': <true/false>,
}
ok = True
for k, expected in checks.items():
    actual = cfg.get(k)
    match = str(actual) == str(expected)
    status = '✅' if match else '❌'
    if not match:
        ok = False
        print(f'{status} {k}: expected {expected}, got {actual}')
if ok:
    print('✅ All settings verified — ready to start')
else:
    print('❌ Some settings did not save correctly — fix before starting')
"
```

If any field doesn't match, re-save before proceeding. Do NOT start the optimization with incorrect settings.

After verification passes, show the confirmation summary (same format as the summary block in the skill — model, workload, settings, infrastructure) and include the wizard URL. Then remind the user:

**"Everything is set. You can access the wizard UI at:**
- **Wizard URL**: <INSTANCE_URL>

(In launcher mode, also show: **Launcher URL**: <LAUNCHER_URL>)

**You can track the optimization progress in two ways:**
1. **Open the wizard UI** in your browser — it shows live console output, progress bars, and will display interactive charts and results as tests complete.
2. **Stream the console here** — I can poll the logs and show you progress updates right in this terminal.

**Important: if the optimization stops or fails at any point, it can always be resumed from where it left off. There is never a need to restart from scratch — all completed tests are saved and the optimizer picks up from the last successful step.**

**You can download an HTML report at any time** — as soon as the very first test completes (even just TP1 in the calibration sweep), the report is available with whatever results have been collected so far. As more tests complete, the report grows with more data, charts, and recommendations. In the wizard UI, open the **Analytics** view for the run and click **Download HTML Report** — the file is self-contained and can be opened offline or shared with your team. Over REST, `GET /api/runs/<id>/report` serves the same self-contained HTML.

**Would you like me to start the optimization and stream the console output here?"**

---

## Step 6: Setup Storage (Model Cache)

**This step stages the model weights before the optimization can run.** The test plan — the list of TP/pod/architecture combinations to try — is derived from the current saved config. The wizard's Test Plan step (or `POST /api/generate_test_plan`) computes it and caches it in `ui_session_state.config_json.test_plan`, so it survives pod restarts and the UI can display it. `POST /api/start_optimization` always discards the cached plan and regenerates it from the current config (look for `🔄 Test plan regenerated from current config` or `🔄 No test plan found — auto-generating...` in the console) — a stale plan can never silently run the wrong workload. If the saved config lacks the model, storage class, or network type, or the planner rejects it (e.g. GPUs below the model's minimum), start fails fast with `Cannot start: missing configuration — <model name / storage class / network type>. …` or `Cannot start: <planner reason>` — you do not need to call anything else first.

The REST wrapper `POST /api/setup_storage` spawns the work asynchronously (returns `{"success": true, "message": "Storage setup started..."}`; `409` if a benchmark handoff is active) and does two things in sequence:
1. Creates the model cache PVC (if it doesn't already exist)
2. Downloads the model weights into it (if not already cached)

It also sets the run state to in-flight immediately, and when the download job succeeds it **auto-starts the optimization** from the saved config (unless the model name can't be determined or another run is already active — a warning is logged instead). Passing `"use_blis": true` skips storage and download entirely and starts the BLIS simulation immediately. If the model is already staged, already-present files are skipped, so the download job completes quickly and auto-start proceeds.

```bash
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/setup_storage" \
  -H 'Content-Type: application/json' \
  -d "{
    \"hf_token\": \"$HF_TOKEN\",
    \"model\": \"<MODEL>\",
    \"storage_class\": \"<MODEL_CACHE_SC>\",
    \"local_disk_path\": \"<PATH or null>\"
  }"
```

Note: `/api/status` reports `running: true` as soon as storage setup starts — it does **not** mean the run has launched. Watch the console (`GET /api/logs`) for `✅ Model download completed successfully!` / `🚀 Starting optimization...`, or poll `GET /api/model-download/status` until `{"in_flight": false}`. (The old heuristic of waiting for a download-phase log line to disappear no longer exists — download lines are tagged `job_name` and are invisible to the run-activity liveness check.)

If the optimization does NOT auto-start (e.g. another run is active, or the model name is unresolvable), proceed to Step 7 to start it manually.

While the model downloads, the job streams lines like:
- `📊 Fetching model metadata...` → `📦 Model contains N files`
- `💾 Total size: ~X.XX GB (...)` — printed **only when HuggingFace provides size metadata**; otherwise `💾 Total size: Unknown (HuggingFace did not provide size metadata)`.
- `📥 Downloaded: N/M files` — file-count progress only; there is **no percentage** in the console output.

Model download / staging jobs tag every console line with `job_name`. Only run-phase logs (no `job_name`) count as run activity for the server's "is a run alive?" liveness check — a mid-download page refresh will not resurrect a stopped run as "running". To check whether a download is in flight: `GET /api/model-download/status` → `{"in_flight": true|false}`.

---

## Step 7: Start Optimization

Set the UI to step 8 (Review & Run) and start the optimization. `/api/set_state` sets the wizard step (1–8) and running flag, persists to the database, and emits a `status_update` event. (`/api/config` is for merging configuration keys — it persists `ui_session_state` too — but it does not set the wizard step.) `/api/start_optimization` returns `409` if a run is already active.

```bash
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/set_state" \
  -H 'Content-Type: application/json' \
  -d '{"current_step": 8, "running": true}'

curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/start_optimization" \
  -H 'Content-Type: application/json' \
  -d "{\"hf_token\": \"$HF_TOKEN\"}"
```

---

## Step 8: Check Status & Poll

```bash
# Check if running
curl -sk -b /tmp/serveit-cookies.txt "$URL/api/status" | python3 -c "
import json, sys; print(f'Running: {json.load(sys.stdin)[\"running\"]}')"

# List runs
curl -sk -b /tmp/serveit-cookies.txt "$URL/api/runs" | python3 -c "
import json, sys
for r in json.load(sys.stdin)[:5]:
    print(f'Run #{r[\"id\"]}: {r[\"model\"]} — {r[\"status\"]}')"

# Poll until complete (run in background with timeout)
while true; do
  STATUS=$(curl -sk -b /tmp/serveit-cookies.txt "$URL/api/status" | python3 -c "import json,sys; print(json.load(sys.stdin)['running'])")
  echo "$(date +%H:%M:%S) Running: $STATUS"
  [ "$STATUS" = "False" ] && break
  sleep 60
done
```

---

## Step 9: Get Results

Unlock the config so the UI can save normally again:

```bash
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/config/unlock"
```

Then fetch results:

```bash
RUN_ID=$(curl -sk -b /tmp/serveit-cookies.txt "$URL/api/runs" | python3 -c "import json,sys; print(json.load(sys.stdin)[0]['id'])")

curl -sk -b /tmp/serveit-cookies.txt "$URL/api/runs/$RUN_ID/charts" | python3 -c "
import json, sys
data = json.load(sys.stdin)
summary = data.get('summary', {})
best = summary.get('best_configs', {})
print(f'Tests: {summary.get(\"successful_tests\", 0)}/{summary.get(\"total_tests\", 0)} successful')
if best.get('lowest_latency'):
    ll = best['lowest_latency']
    print(f'Best TTFT:       {ll.get(\"ttft_p90\")}ms — {ll.get(\"name\")} ({ll.get(\"throughput_mean\")} req/s)')
if best.get('highest_throughput'):
    ht = best['highest_throughput']
    print(f'Best Throughput: {ht.get(\"throughput_mean\")} req/s — {ht.get(\"name\")} ({ht.get(\"ttft_p90\")}ms TTFT)')
if best.get('most_efficient'):
    me = best['most_efficient']
    print(f'Most Efficient:  {me.get(\"efficiency\")} req/s/GPU — {me.get(\"name\")}')
"
```

---

## Step 10: Download Report & Manifests

Download the HTML report (available at any time, even mid-run):

```bash
curl -sk -b /tmp/serveit-cookies.txt "$URL/api/runs/$RUN_ID/report" -o report.html
```

Download deployment manifests for a specific config:

```bash
curl -sk -b /tmp/serveit-cookies.txt "$URL/api/run/$RUN_ID/config/<CONFIG_NAME>/manifests"
curl -sk -b /tmp/serveit-cookies.txt "$URL/api/run/$RUN_ID/config/<CONFIG_NAME>/manifest/lws" -o lws.yaml
```

---

**Important: syncing code (`deploy.py --sync-all`) restarts the server, which clears the in-memory config lock and running state. The optimization continues running in the background, but the UI will show it as stopped. After any sync while optimization is running, re-apply the lock and state:**

```bash
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/config/lock"
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/set_state" \
  -H 'Content-Type: application/json' -d '{"current_step":8,"running":true}'
```

---

## Step 11: Stop / Resume / Sync

```bash
# Stop optimization
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/stop_optimization"
# Also update UI state
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/set_state" \
  -H 'Content-Type: application/json' -d '{"running": false}'

# Resume a stopped run (provide run_id)
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/resume_optimization" \
  -H 'Content-Type: application/json' \
  -d '{"run_id": <RUN_ID>, "hf_token": ""}'
# Set UI back to running
curl -sk -b /tmp/serveit-cookies.txt -X POST "$URL/api/set_state" \
  -H 'Content-Type: application/json' -d '{"current_step": 8, "running": true}'

# Sync code updates
git add -A && git commit -m "updates" && git push
python3 deployment/deploy.py --sync-all -n serveit --mode launcher

# Sync to a SPECIFIC launcher-created instance (per-instance labels don't match
# the generic selectors — use --pod). Restarting the server kills any run in
# flight: stop it first, sync, then resume or start fresh.
python3 deployment/deploy.py --sync --pod <instance-pod-name> -n <instance-namespace>
# e.g. python3 deployment/deploy.py --sync --pod serveit-admin-66lrw-psap-fire-athena-58b96bf86b-zsm25 -n inftune
```

---

## Troubleshooting

Common issues and how to handle them:

**TopologyAffinityError** — Pod can't be scheduled because GPUs span multiple NUMA nodes. Fix: patch the kubelet config to `best-effort` topology manager: `kubectl patch kubeletconfig <name> --type merge -p '{"spec":{"kubeletConfig":{"topologyManagerPolicy":"best-effort"}}}'`. GPU nodes will reboot to apply.

**Permission denied on hostPath** — vLLM pod can't write to `/model-cache`. Fix: ensure the pod's `securityContext` has `privileged: true` and the `llm-d-modelserver` SA has an SCC that allows hostPath with `RunAsAny`.

**Model download fails (404)** — Model ID doesn't exist on HuggingFace. Validate with `curl -sk -o /dev/null -w "%{http_code}" "https://huggingface.co/api/models/<MODEL_ID>"`. Check for typos, try the `-dynamic` suffix variant.

**Config overwritten by UI** — The browser UI auto-saves config on every page load. Use `POST /api/config/lock` before saving config via REST to prevent this. Auto-unlocks on stop/complete/failure.

**"Cannot start: missing configuration — …" / "Cannot start: test plan generation failed"** — `start_optimization` auto-generates the test plan from the saved config at every start; it hard-fails only if the saved config lacks the model, storage class, or network type, or the planner rejected the config (e.g. GPUs below the model's minimum). Fix the underlying config (Step 5) or cluster access, then retry `POST /api/start_optimization` (or explicitly regenerate with `POST /api/generate_test_plan`). Note `/api/setup_storage` only stages storage/weights — it does not generate the plan.

**Server restart clears state** — Syncing code (`deploy.py --sync-all`) restarts the server. The in-memory config lock and running state are cleared (the running flag is reset on load), and the cached test plan restored from the DB is discarded and rebuilt on the next start. Re-apply the lock with `POST /api/config/lock` and the wizard state with `POST /api/set_state`. A run that was in flight continues in the background; a fresh `POST /api/start_optimization` needs the config complete (model, storage class, network type) and will auto-regenerate the plan from the saved config.

**Pod stuck in ContainerCreating** — Usually pulling the vLLM image (~1.7GB). First pull takes 3-5 minutes. Check with `kubectl describe pod <name>`.

**FailedUpdate on Machine** — The VM was created but is stuck booting. Monitor events with `kubectl get events -A | grep "Update machine"`. If `FailedUpdate` persists for more than 15-20 minutes with no `Normal Update`, delete the machine and let the MachineSet recreate it.

**NFS volume mount errors with local disk** — Template is generating NFS volume mounts despite `local_disk_path` being set. Ensure `per_node_storage: true` AND `local_disk_path` are both set in the config. The prereq manager skips NFS PVC creation when `local_disk_path` is set.

**vLLM pods crashloop at startup with a tensor size mismatch (e.g. "tensor a (2816) must match tensor b (5376)")** — Speculative decoding is configured with a draft model whose hidden size differs from the target model's (MTP expects the target's own MTP head, not a different model). Check the pod's serve args for `--speculative-config`. Usually caused by `advanced_vllm` form settings leaking from the UI session state into an API-started run — pin `advanced_vllm_custom_enabled: false` (or fix the spec config) in the payload.

**Healthy pods redeployed mid-soak (~every 18 cycles, 400s model reload)** — The old pod-reuse check grepped vLLM's one-time "Application startup complete" line in the log tail; busy pods scroll it away. Fixed (reuse now probes `/health` per pod), but if you see "🧹 Cleaning up leftover deployment (not all pods serving)" on a healthy fleet, suspect the check.

**Long-run p99 spikes to 120-200s while p50/p90 stay normal** — Historical: the torch profiler's mid-test trace export froze the fleet ~3 min; affected requests were held by the guidellm client (`request_scheduled_latency` ≈ TTFT ≈ 200s, then completed in ~2s). The two-pass design prevents this. When diagnosing stuck requests, check `request_scheduled_latency` in the raw guidellm output: ≈ TTFT means client-held (a stall artifact), small means real server latency.

**Phantom errors (6-11 per cycle, gateway 400s)** — guidellm warmup probes (bodiless POSTs). Filtered from `request_errored` via `warmup_probe_errors` computed in the merge step. If error counts look inflated, check the raw file's `requests.errored` for `request_args` without bodies.

**EPP routing doesn't match the configured profile (ConfigMap shows queue-scorer/kv-cache/prefix scorers)** — The run fell back to llm-d defaults. `_build_epp_config` now honors an explicit `epp_config.raw_yaml` over the `epp_custom_enabled` flag, but API-started runs still inherit omitted flags from the wizard state — pin `epp_custom_enabled: true` and include the full `epp_config` in the payload. Verify with: `kubectl get configmap gaie-<arch>-epp -n <ns> -o jsonpath='{.data}'`.

**"Pods not ready after 5 min" between guidellm retries** — Historical false alarm: the retry wait checked pods by the per-cycle test-id label while reused pods carry the deploy-key label. Harmless but wasted 5 min per retry.

**Deployed EPP config changed → "EPP config changed — restarting"** — Expected one-time EPP pod restart when the configmap content changes (e.g., defaults → user profile). Subsequent cycles show "EPP config unchanged — skipping restart".

---

## Summary format

Present results as:

```
Optimization Complete — Run #N

Model: <model>
Workload: ISL=<isl> OSL=<osl> x <users> users
GPUs: <gpus> x <gpu_model>

Best TTFT: <ttft_p90>ms — <config> (<throughput> req/s)
Best Throughput: <throughput> req/s — <config> (<ttft>ms TTFT)
Most Efficient: <efficiency> req/s/GPU — <config>

Tests: <successful>/<total> successful
```

Recommend the user open the web UI for the full interactive report.
