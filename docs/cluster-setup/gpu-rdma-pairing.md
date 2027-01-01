# GPU + RDMA NIC Pairing with PCIe Affinity (DRA)

> **ServeIt contract:** `runtime.network_type=dra`, `runtime.dra_device_class=composite-gpu-nic-pair`, `runtime.dra_resource_key=composite.dra.io/gpu-nic-pair`. This guide is the authoritative, **Composite-driver-only** reference for ServeIt Studio on vLLM + NIXL PD/EP. There is no webhook path — DRA pairing is done exclusively by the Composite DRA driver.

---

## 1. Why PCIe affinity matters

When GPUs communicate across nodes (NCCL AllReduce, NIXL KV transfer), data flows `GPU → PCIe → NIC → fabric`. If the GPU and NIC sit on different PCIe root complexes the transfer crosses the CPU socket, adding latency and throttling GPUDirect RDMA.

* **Without affinity:** the runtime picks NICs arbitrarily — `GPU 0` may get a NIC that is electrically closest to `GPU 7`.
* **With affinity:** each GPU is guaranteed the physically closest NIC (shortest PCIe path), exposed as a single schedulable unit `composite.dra.io/gpu-nic-pair`.

The Composite DRA driver pairs devices **by `resource.kubernetes.io/pcieRoot`** and publishes `8` composite pairs per H200 node. The kube-scheduler can therefore place an 8-GPU pod on any node where 8 free pairs exist — no webhook mutation at admit time.

---

## 2. Architecture (Composite driver only)

```
NVIDIA DRA GPU driver  ──→  gpu.nvidia.com  ──┐
                                              ├─→  Composite DRA driver (DaemonSet)
dranet (dra.net)       ──→  dranet            ──┘         │ pairs by pcieRoot
                                                          ↓
                                               composite.dra.io  →  ResourceSlices
                                               composite-gpu-nic-pair  (gpu-0..7 + paired NIC)
                                               composite-gpu          (standalone GPU fallback)
```

Components:

* **DaemonSet `composite-dra-driver`** — runs on every node, watches `gpu.nvidia.com` + `dra.net` ResourceSlices, publishes composite ResourceSlices. Recomputes every 30 s, with a 5-minute hysteresis on NICs that flap `down → up` before re-pairing.
* **Webhook `composite-dra-driver-webhook`** — converts a pod's `composite.dra.io/gpu-nic-pair: "N"` request into a DRA `ResourceClaim` (no scheduling logic; pairing is already done by the DaemonSet).
* **Cert-manager** — issues webhook TLS certs.

No other pairing mechanism is supported. Do **not** run `dra-rail-admission-webhook` or `dra.llm-d.io/gpu-nic-pair` alongside this driver — they conflict.

---

## 3. Prerequisites

* Kubernetes 1.31+ with DRA feature gates enabled.
* NVIDIA DRA GPU driver (`gpu.nvidia.com` DeviceClass).
* `dranet` (`dra.net`) — publishes NICs with attributes:
  `dra.net/rdma` (bool), `dra.net/state` (string: `up`/`down`), `dra.net/ipv4` (string), `dra.net/ifName`, `dra.net/pciAddress`, `dra.net/isSriovVf`, `resource.kubernetes.io/pcieRoot`, `resource.kubernetes.io/pciBusID`.
* Nodes with RDMA-capable Mellanox NICs (RoCE/Ethernet on H200, InfiniBand where applicable).
* NVIDIA GPU Operator (GPU driver, container toolkit) and NVIDIA Network Operator (MOFED/DOCA for Mellanox NICs).
* `cert-manager` on the cluster.

Verify drivers are installed:

```bash
kubectl get deviceclass gpu.nvidia.com
kubectl get deviceclass dranet
kubectl get deviceclass composite-gpu-nic-pair
```

Verify devices are advertised:

```bash
kubectl get resourceslice -o json | python3 -c "
import json, sys
data = json.load(sys.stdin)
for item in data.get('items', []):
    driver = item.get('spec', {}).get('driver', '')
    node = item.get('spec', {}).get('nodeName', '')
    for d in (item.get('spec', {}).get('devices') or []):
        rdma = d.get('attributes', {}).get('dra.net/rdma', {}).get('bool', False)
        pcie = d.get('attributes', {}).get('resource.kubernetes.io/pcieRoot', {}).get('string', '')
        if rdma or driver == 'gpu.nvidia.com':
            print(f'{node:45s} {driver:20s} {d[\"name\"]:20s} pcie={pcie:15s} rdma={rdma}')
"
```

GPUs and NICs sharing the same `pcieRoot` are on the same PCIe root complex and will be paired.

---

## 4. Step-by-step install (Composite DRA driver)

### 4.1 Create namespace and issuer

```bash
kubectl create namespace composite-dra-system

kubectl apply -f - <<'EOF'
apiVersion: cert-manager.io/v1
kind: Issuer
metadata:
  name: composite-dra-selfsigned
  namespace: composite-dra-system
spec:
  selfSigned: {}
EOF
```

### 4.2 Create the `dranet` DeviceClass if absent

```bash
kubectl apply -f - <<'EOF'
apiVersion: resource.k8s.io/v1
kind: DeviceClass
metadata:
  name: dranet
spec:
  selectors:
  - cel:
      expression: "device.driver == 'dra.net'"
EOF
```

### 4.3 Helm install

Stable image (Janus validated at `helm revision 9`; Fire uses the same):

```bash
# Recommended: ttl.sh image built from bbenshab/composite-dra-driver#b1665f1 (amd64)
helm upgrade --install composite-dra-driver oci://ttl.sh/bbenshab-composite-dra-driver \
  --namespace composite-dra-system \
  --create-namespace \
  --set driver.image=ttl.sh/bbenshab-composite-dra-driver:b1665f1-amd64 \
  --set webhook.image=ttl.sh/bbenshab-composite-dra-driver:b1665f1-amd64 \
  --set driver.logLevel=4
```

Upstream GHCR (requires `composite-dra-system` namespace pre-labeled for webhook CA injection):

```bash
helm upgrade --install composite-dra-driver oci://ghcr.io/openshift-psap/composite-dra-driver \
  --namespace composite-dra-system \
  --set driver.image=ghcr.io/openshift-psap/composite-dra-driver:latest
```

**Required chart values in `values.yaml` (validating Janus `revision 9`)**:

```yaml
driver:
  pairer:
    cel: "device.attributes[\"dra.net/rdma\"].bool == true && has(device.attributes[\"dra.net/ipv4\"]) && device.attributes[\"dra.net/ipv4\"].string != \"\" && !device.attributes[\"dra.net/isSriovVf\"].bool"
    # Janus: additional `has(state) ? state==\"up\" : true` was used before the ipv4-fix.
    # The ipv4 predicate is the load-bearing one — without it the DeviceClass
    # produces 0 composite pairs and pods hang with
    #   FailedPrepareDynamicResources: dra.net/ipv4=<missing>
    hysteresis: 5m   # re-pair 5 min after a NIC flaps down→up (pairer.go)
```

Patch a running DaemonSet to add the missing predicate:

```bash
kubectl -n composite-dra-system get ds composite-dra-driver -o yaml | \
  sed 's/state==up && has(ipv4)/state==up \\&\\& has(ipv4) \&\& has(device.attributes[\"dra.net\\/ipv4\"])/' | \
  kubectl apply -f -
# or helm upgrade with the corrected CEL above
```

### 4.4 Verify

```bash
kubectl get pods -n composite-dra-system
kubectl get deviceclass | grep composite
kubectl get resourceslice -o json | python3 -c "
import json, sys, collections
data = json.load(sys.stdin)
per_node = collections.defaultdict(lambda: {'gpu-nic-pair': 0, 'gpu': 0})
for item in data['items']:
    if item['spec'].get('driver') != 'composite.dra.io': continue
    node = item['spec'].get('nodeName','')
    for d in item['spec'].get('devices',[]):
        comp = d.get('attributes',{}).get('composite/compositionName',{}).get('string','')
        if comp: per_node[node][comp]+=1
for node, c in sorted(per_node.items()):
    if c['gpu-nic-pair'] or c['gpu']:
        print(f'{node}: {c[\"gpu-nic-pair\"]} GPU+NIC pairs, {c[\"gpu\"]} standalone GPUs')
"
```

Expected on H200: `8 GPU+NIC pairs` per GPU worker. If a node shows `3` instead of `8`, inspect `dra.net/state` / `dra.net/ipv4` on its `dra.net` ResourceSlice — a single NIC with `state=down` or `ipv4=<missing>` suppresses one pair (degraded-pool case, see §7).

---

## 5. Pod spec (what ServeIt renders)

ServeIt always uses DRA when `selected_dra_classes` is set (`contracts.md: runtime.dra_device_class`):

```yaml
spec:
  containers:
  - name: vllm
    resources:
      requests: { composite.dra.io/gpu-nic-pair: "8" }
      limits:   { composite.dra.io/gpu-nic-pair: "8" }
    env:
    - name: RDMA_NETWORK_MODE
      value: "dra-net"              # tells discover_ib_hca.sh to expect net0..net7 DRA-NET interfaces
    - name: NCCL_IB_HCA
      value: "mlx"                  # prefix filter (see §6.2); not the final value — overwritten by discovery
    - name: UCX_RNDV_THRESH
      value: "0"
    - name: NCCL_SOCKET_IFNAME
      value: "eth0"                 # management / bootstrap interface; overridden by discovery's SOCKET_IFNAME
    - name: GLOO_SOCKET_IFNAME
      value: "eth0"
```

For multi-node (LWS `size>1`) ServeIt adds workarounds validated on H200 + driver 595.71.05 / NCCL 2.28.3:

```yaml
    - name: NCCL_ALGO
      value: "Ring"                 # avoids cross-node NVLS heads
    - name: NCCL_PROTO
      value: "Simple"
    - name: NCCL_IB_GDR
      value: "0"                    # GDR off on this fabric to avoid RDMA setup failures
```

`hostPID: true` + `privileged: true` and volumes `/dev/infiniband`, `/dev/shm`, `model-cache` are set by the template.

---

## 6. RDMA discovery inside the pod (`discover_ib_hca.sh`)

ServeIt mounts `core/templates/prereq/rdma-discovery-configmap.yaml.j2` as `/scripts/discover_ib_hca.sh` (mode 0755). The container entrypoint sources it before launching vLLM:

```bash
if [ -f /scripts/discover_ib_hca.sh ]; then
  source /scripts/discover_ib_hca.sh
  echo "--- Loaded RDMA environment ---"
fi
```

### 6.1 Step 1 — Detect `RDMA_NETWORK_MODE`

Template-injected `RDMA_NETWORK_MODE` wins over auto-detection:

| Env `RDMA_NETWORK_MODE` | `SOCKET_IFNAME` | How it is chosen |
|---|---|---|
| `dra-net` | `net0` | DRA-NET: 8× `net0..net7` secondary interfaces (one per NIC) |
| `shared_device` | `eth0` | NVIDIA shared-device plugin (no secondary nets) |
| `sriov_multinic` | `eth0` | Multi-NIC CNI (`net1-0 … net1-15`) |
| *(unset)* | auto | counts `netN` / `net1-X` in `/sys/class/net` |

### 6.2 Step 2 — Discover active HCAs from `/sys/class/infiniband`

For each `mlx5_*` or `ibp*` device:

1. **Port active?** — `…/ports/1/state` must contain `ACTIVE`, else `Skipping mlx5_N (port not active)`.
2. **Netdev association (DRA-NET only):** HCA must have a netdev (`…/device/net/<netX>` or `rdma link show`). Otherwise `✗ Skipping mlx5_N (no netdev association - GIDs will be empty)` — the HCA is on another node or has `ipv4=<missing>`.
3. **Valid GID (RoCE):** when `link_layer == Ethernet`, at least one `…/ports/1/gids/*` entry must contain `ffff:` with `RoCE v2` type. HCAs without valid GIDs are skipped.
4. **Topology filter (`shared_device` only):** if `CUDA_VISIBLE_DEVICES` is set, the script parses `nvidia-smi topo -m` (`PIX > PXB > PHB > NODE > SYS`) to keep only the NIC closest to the pod's GPU(s).
5. Result is sorted: `sorted_hcas = all_hcas | sort -V`.

Example healthy Janus run:

```
--- Network mode from pod env: dra-net (interface: net0) ---
--- Discovering active InfiniBand HCAs (using sysfs)... ---
✓ HCA=mlx5_4 has netdev association: enp193s0
Discovered: HCA=mlx5_4, Interface=enp193s0, IP=10.3.0.4, Status=ACTIVE
✓ HCA=mlx5_5 has netdev association: enp183s0
Discovered: HCA=mlx5_5, Interface=enp183s0, IP=10.2.0.5, Status=ACTIVE
--- Discovery complete: 2 active HCAs found. ---
--- Link layer: Ethernet ---
--- RoCE detected: UCX_NET_DEVICES set to verbs devices ---
--- Discovery script finished. Config saved to /tmp/vllm_env.sh ---
--- NCCL_IB_HCA: mlx5_4:1,mlx5_5:1 ---
--- UCX_NET_DEVICES: mlx5_4:1,mlx5_5:1 ---
```

### 6.3 vLLM environment-variable logic (authoritative)

The script exports variables **and** writes them to `/tmp/vllm_env.sh` (`export KEY='value'` per line). Template-provided values are respected unless the script overrides them.

| Variable | Value | How it is determined | Used by |
|---|---|---|---|
| `NCCL_IB_HCA` | `mlx5_4:1,mlx5_5:1` (or `ibp34s0:1,…`) | verbs devices `HCA:1` for each active HCA discovered in §6.2. Default template value `mlx` is a prefix; the script replaces it with concrete `mlx5_X:1` / `ibpN:1` lists. On Mellanox RoCE the prefix `mlx` matches `mlx5_*` verbs devices; on InfiniBand it is `ibp*`. | NCCL data path (which IB devices NCCL may use) |
| `UCX_NET_DEVICES` | `mlx5_4:1,mlx5_5:1` or `enp193s0,enp183s0` | See below. When RoCE on DRA-NET, verbs names; on RoCE without DRA it may use netdev names with IPs. If no valid NICs remain, the variable is **not set** and the pod hard-fails (`FATAL: RDMA env vars not set`) to avoid a silent TCP fallback. | NIXL KV transfer (prefill→decode); UCX transport selection |
| `UCX_RNDV_THRESH` | `0` (from template, not touched by script) | Forces rendezvous for all sizes — required so NIXL uses RDMA even for small KV chunks. | UCX |
| `NCCL_SOCKET_IFNAME` | `eth0` or `net0` | `SOCKET_IFNAME` from step 1. Already-set template value is respected (`if [[ -z "${NCCL_SOCKET_IFNAME:-}" ]]`). | NCCL bootstrap |
| `GLOO_SOCKET_IFNAME` | same as above | same rule as `NCCL_SOCKET_IFNAME`. | Gloo |
| `NCCL_IB_HCA` prefix (`mlx` vs `ibp*`) | `mlx` / `ibp` | Template default `nccl_ib_hca: mlx` (`core/config_generator.py:117`). On RoCE clusters with Mellanox HCAs the verbs name is `mlx5_*`; the script expands `mlx` to `mlx5_X:1`. On clusters where the verb name is `ibp*` (e.g., `ibp33s0f0np0`), the prefix is `ibp`. Use `discover_ib_hca.sh` output — never hard-code `mlx` when the fabric exposes `ibp*`. | — |
| `NCCL_ALGO` / `NCCL_PROTO` / `NCCL_IB_GDR` | `Ring` / `Simple` / `0` | Added only when `lws_size>1` (multi-node). Ring+Simple avoids cross-node NVLS heads; GDR off avoids RDMA failures on this H200 fabric. Leave `NCCL_ALGO` unset for single-node. | NCCL |
| `VLLM_NIXL_SIDE_CHANNEL_HOST` | pod IP (from `status.podIP`) | Template sets it via `fieldRef: status.podIP`; script fills it only if unset. | NIXL side-channel |
| `NCCL_DEBUG` | `ERROR` (template) | Raise to `INFO` for transport debugging. | diagnostics |
| `NVSHMEM_HCA_LIST` / `NVSHMEM_BOOTSTRAP_UID_SOCK_IFNAME` | mirrors `NCCL_IB_HCA` / `SOCKET_IFNAME` | Set by script for NVSHMEM builds (EP). | NVSHMEM |

**UCX device-type rules in `discover_ib_hca.sh`:**

* `shared_device` → verbs devices (`mlx5_X:1`) with topology filtering (`nvidia-smi topo -m`).
* `sriov_multinic` → verbs devices (no sysfs netdev mapping; IPs come from GID table).
* `dra-net` or `nad` with `link_layer == Ethernet` (RoCE) → verbs devices if netdev+IPs present; otherwise skip `UCX_NET_DEVICES` and fail closed.
* `link_layer == InfiniBand` → verbs devices (`ibpX:1`, `mlx5_X:1`).

### 6.4 Failure mode

If after discovery `UCX_NET_DEVICES` or `NCCL_IB_HCA` is empty, ServeIt pods terminate with:

```
FATAL: RDMA env vars not set (UCX_NET_DEVICES=, NCCL_IB_HCA=mlx). Sleeping to prevent node crash.
```

and `sleep infinity` (the pod stays `Running` but never starts vLLM). This is intentional — a silent `eth0` fallback would corrupt benchmark results. Fix the driver CEL / NIC `ipv4` state and delete the pod.

---

## 7. Verification

### 7.1 Driver-level

```bash
# All GPU nodes should expose 8 composite pairs
kubectl get resourceslice -o json | python3 -c "
import json, collections
j=json.load(open('/dev/stdin').read())  # placeholder
" 2>&1 | head  # use the snippet in §4.4
```

### 7.2 Pod-level

```bash
kubectl exec -it <pod> -- bash
  nvidia-smi -L                       # N GPUs
  ip -br addr | grep net              # N netN interfaces (DRA-NET)
  rdma link show                      # HCAs with netdev
  env | grep -E 'NCCL_IB_HCA|UCX_NET_DEVICES|NCCL_SOCKET_IFNAME'
  cat /tmp/vllm_env.sh
  nvidia-smi topo -m                  # GPU↔NIC PCIe affinity (PIX preferred)
```

### 7.3 ServeIt benchmark-level

A PD run (`step7-2p2d-ptp4-dtp4`, 4 pods `2 decode + 2 prefill`, `TP=4` each, NIXL) should reach `Application startup complete` on every pod and return `200` on `GET /v1/models` (port `8000` for prefill, `8200` for decode). GuideLLM `request_errored/request_total < 0.015` is required for a non-`FATAL` NIXL path.

---

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `0 composite pairs` / `FailedPrepareDynamicResources: dra.net/ipv4=<missing>` | DeviceClass CEL missing `has(ipv4)` | Add the `has(ipv4)` predicate (§4.3) and `helm upgrade` |
| `Step7 decode 1 Pending — PodScheduled=False` | Degraded pool: one NIC `down`/`ipv4=<missing>` → 7 pairs on an 8-GPU node | Fix the NIC's L3 / driver `state` (`ip -ts monitor link`, CRI-O/kubelet/dra.net logs, `nmcli con up` or reboot with approval) |
| `FATAL: RDMA env vars not set` + `sleep infinity` | Pod landed on node with no valid GIDs / no netdev association (e.g., `nvidia` 3-GPU fallback without DRA) | Do not use `nvidia.com/gpu` for PD/EP — use `composite.dra.io/gpu-nic-pair` exclusively; fix driver CEL |
| `UCX_NET_DEVICES=` empty but `NCCL_IB_HCA=mlx` | `discover_ib_hca.sh` found no active HCAs with netdev | Inspect `dmesg` for Mellanox link down, `rdma link show`, `ibstat` |
| `NCCL WARN NET/IB ...` / NIXL retries | `NCCL_ALGO` / `NCCL_IB_GDR` mismatch or RoCE congestion | Ensure single-node has no `NCCL_ALGO`, multi-node has `Ring/Simple/0` (§5) |
| `NRI plugin timeout (CRI-O)` | CRI-O disconnects DRA-NET NRI with many NICs | `nri_plugin_request_timeout = "60s"` in `/etc/crio/crio.conf.d/10-nri-timeout.conf` + `systemctl restart crio` on each GPU worker |
| `TopologyAffinityError` | `topologyManagerPolicy: single-numa-node` rejects `TP=8` spanning 2 NUMA zones | Patch kubelet config to `best-effort` (requires worker reboot) |

Collect for a driver escalation (do **not** reboot without approval — CS4611690):

```bash
ip -all netns exec ip -br addr
ip -ts monitor link
kubectl -n composite-dra-system logs daemonset/composite-dra-driver --since=2h > composite.log
kubectl -n dra-net logs daemonset/dra-net-controller --since=2h > dranet.log
journalctl -u crio -u kubelet --since "2h ago" > system.log
toolbox tcpdump -i any -c 1000 &
```

---

## 9. References

* Composite DRA driver: `openshift-psap/composite-dra-driver` (upstream) and fork `bbenshab/composite-dra-driver#b1665f1` (`ttl.sh/bbenshab-composite-dra-driver:b1665f1-amd64`).
* ServeIt contracts: `docs/contracts.md` (`runtime.network_type`, `dra_device_class`, `dra_resource_key`).
* Template wiring: `core/templates/{aggregated,pd}/*.j2` + `core/templates/prereq/rdma-discovery-configmap.yaml.j2` (`discover_ib_hca.sh`).
* Verified revision: Janus `psap-de-h200-cluster` DaemonSet `composite-dra-driver` `helm revision 9`, 8/8 `Running`, CEL with `has(ipv4)`.
