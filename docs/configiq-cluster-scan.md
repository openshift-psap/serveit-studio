# ConfigIQ cluster scan (`serveit.cluster-scan` v1)

ConfigIQ and other external consumers can ask ServeIt Studio to scan a target
cluster and return the **entire cluster** as a YAML document. This is
read-only inventory: no prerequisites, model downloads, pods, or claims are
created, and nothing is deployed. The scan always runs live against the
target; it never replays cached data.

Use this when you want ServeIt's cluster understanding (GPU/TP feasibility,
RDMA/fabric detection, storage coverage, infra versions) without running a
benchmark. For running workloads, see `docs/configiq-recipe.md`.

## Document

```yaml
contract: serveit.cluster-scan
version: 1
scanned_at: 2026-12-22T10:15:30+00:00
target: {cluster: fire-athena, namespace: serveit}
provider: {cloud: coreweave, cpu_model: AMD EPYC, host_model: CoreWeave HGX}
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
  - {name: fast-nvme, provisioner: kubernetes.io/no-provisioner, is_local: true, ...}
infra_versions: {ocp: 4.18.1, gpu_operator: 24.6.0, ...}   # CLI and launcher/instance paths
infra_warnings: [...]                                     # present only when missing CRDs found
gpus_in_use: 0                                            # 0 when none allocated; null when unreadable
gpus_available: 16
pvcs:                                                   # PVCs in the scanned namespace
  namespace: serveit-admin-...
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

Semantics:

- `totals.gpu_memory_per_gpu_mb` is the fleet average used for sizing estimates;
  `nodes[].gpu_memory_source` is `nvidia-label` / `coreweave-label` (verified),
  `estimated` (GPU node, label missing, model-map fallback), or `no-gpu`
  (GPU-less node) — do not treat `estimated` rows as authoritative; `no-gpu`
  means the field is meaningless for that node.
- `tp_options` are powers of two up to `max_gpus_per_node`; `multi_node_tp_options`
  span nodes only with RDMA; both are feasibility hints, not a scheduling guarantee.
- `storage_classes` includes every scanned class; `gpu_nodes_covered` and
  `is_local` indicate GPU-node PV availability and hostPath local disks.
- `infra_versions` is emitted by the CLI and the launcher/instance surfaces
  (it requires CSV reads).
- `pvcs` lists PVCs in the scanned namespace (the CLI/instance path scans
  `--namespace`; the launcher path scans the cluster's target namespace).
  `items` is capped at 200 entries; counts in `by_phase`/`by_storage_class`
  are exact. This answers "can I stage the model cache here" questions —
  it is not a cluster-wide PVC inventory.
- `gpus_in_use`/`gpus_available` are `null` when pods or ResourceClaims
  cannot be listed; 0 when nothing is allocated.
- `scan_warning` appears only when the scan degraded (limited permissions);
  treat a document carrying `scan_warning` as incomplete.
- The document contains node names, labels, NIC models and internal addresses.
  Treat it as internal inventory; do not publish it.

## Surfaces

### CLI — direct cluster scan (needs a kubeconfig)

```bash
# full YAML document to stdout
python -m core.system_scanner --namespace serveit --kubeconfig ~/.kube/fire-athena --format yaml
# write to file
python -m core.system_scanner --format yaml --output cluster.yaml
```

### Launcher CLI — registered cluster (preferred; no kubeconfig handling)

```bash
serveit cluster scan fire-athena --format yaml --output cluster.yaml
```

The registered cluster must be reachable with its stored scan credentials.
The YAML path performs a live scan and also refreshes `scan_data`; the default
`--format json` behavior is unchanged (summary table + DB cache).

### Launcher REST — for service-to-service (ConfigIQ)

```
GET  /api/clusters/<id>/scan?format=yaml   # live scan, application/yaml
POST /api/clusters/<id>/scan               # same; body {"format": "yaml"} returns YAML
GET  /api/clusters/<id>/scan               # cached JSON summary (unchanged)
```

`GET …?format=yaml` never returns the cached document; it scans live and does
not overwrite `scan_data`. `POST` always refreshes `scan_data`.

### Instance REST — inside a ServeIt instance

```
POST /api/scan?format=yaml       # or body {"format": "yaml"}
```

Returns `application/yaml`. JSON behavior is unchanged. The launcher's default
instance key (`configiq` scope) permits this call; a `read`-scope key does
not.

### MCP — `scan_cluster`

Launcher MCP: `scan_cluster(cluster_id, format="yaml")` returns YAML text.
Instance MCP: `scan_cluster(format="yaml")` returns YAML text (validated to
contain the contract marker); `format="json"` (default) keeps the existing
GPU-count validation. the launcher's default `configiq` key and
`operate`-scope keys may call `scan_cluster`; `read` and `benchmark` keys may
not.

## Errors

| Surface | Failure mode |
|---|---|
| Launcher GET | 404 unknown/ unowned cluster; 502 scan failed (permissions, unreachable) |
| Launcher POST | 404 unknown cluster; 502 scan failed; cached JSON error body otherwise |
| Instance | 500 with `{"error": ...}` JSON |
| CLI | non-zero exit with a human-readable error |

## Validation checklist for consumers

1. `contract == serveit.cluster-scan` and `version == 1`.
2. `scanned_at` is fresh enough for your use (the scan is live, but a cached
   document is not produced by these surfaces).
3. No `scan_warning`, or treat the document as partial.
4. `nodes[].gpu_memory_source` is `nvidia-label`/`coreweave-label` before using
   VRAM-dependent math; `estimated` means the scanner could not verify it
   (model-map fallback); `no-gpu` means the node has no GPUs.
5. `totals.gpu_node_count > 0` and `totals.total_gpus > 0` before sizing anything.
