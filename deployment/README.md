# ServeIt Studio Deployment

## Hosted Launcher and target clusters

The Launcher supports guided registration of remote clusters and deployment of
instances into dedicated target-cluster namespaces. The proposed namespace is
derived from the Launcher username and instance name and can be edited. Scoped
credentials must use their administrator-prepared namespace. A registration with
cluster-wide provisioning permissions can create a dedicated namespace instead.

New remote instances use a ClusterIP Service and are accessed at
`/instances/<id>/` through the Launcher's authenticated Kubernetes Service
Proxy. Existing Launcher-hosted instances retain their original routes. Remote
credentials need `get` and `create` on `services/proxy` in the workload
namespace; see `docs/security/serveit-scoped-rbac-example.yaml`. Namespace
permissions allow powerful workload creation and do not constitute a host
security boundary for privileged GPU workloads.

Pin the Launcher `GIT_COMMIT` and `INFTUNE_IMAGE` to the intended release. For
staged upgrades, `SERVEIT_INSTANCE_GIT_COMMIT` and `SERVEIT_INSTANCE_IMAGE` can
override the code revision and image used for newly created target instances.
Both the Launcher and instance must support the same proxy protocol.
The signed proxy assertion binds the HTTP method, path, query, bearer credential
body and content type. Target-only instances require a valid assertion for HTTP and Socket.IO
requests; `/healthz` remains available for probes and the local MCP bridge can
use its scoped bearer over loopback. Existing target instances
created before `SERVEIT_TARGET_ONLY` was added need that environment variable set
to `true` on their instance Deployment and must be restarted after both sides
have been upgraded. Upgrade Launcher and target instances as a coordinated
rollout: older instances cannot verify the strengthened request binding.

Deployment script for ServeIt Studio Optimizer.

## Quick Start

```bash
# Deploy with existing PVC (recommended)
./deployment/deploy.sh --pvc-name my-existing-pvc

# Deploy with new storage
./deployment/deploy.sh --storage-class nfs-csi --storage-size 200Gi
```

## Dev Mode

```bash
# Deploy in dev mode (syncs code from local repo to pod)
./deployment/deploy.sh --dev --pvc-name my-pvc

# Re-sync code after local changes
./deployment/deploy.sh --sync

# Restart the server process (picks up code changes)
./deployment/deploy.sh --restart-server

# Port-forward to localhost:8080
./deployment/deploy.sh --port-forward

# Stop port-forward
./deployment/deploy.sh --stop-port-forward
```

## Command Line Options

| Option | Short | Description | Default |
|---|---|---|---|
| `--namespace NAME` | `-n` | Kubernetes namespace | `llm-d` |
| `--image IMAGE` | `-i` | Container image | `quay.io/bbenshab/vllm:serveit` |
| `--pvc-name NAME` | `-p` | Use existing PVC (skips creation) | — |
| `--storage-class CLASS` | `-s` | Storage class for new PVC | — |
| `--storage-size SIZE` | | Size of new PVC | `100Gi` |
| `--force-nad` | | Force NAD (Multus) networking | Auto-detect |
| `--dev` | | Deploy in dev mode (code sync + auto-restart) | Off |
| `--sync` | | Re-sync local code to running dev pod | — |
| `--restart-server` | | Restart server in the pod | — |
| `--port-forward` | | Start port-forward (localhost:8080) | — |
| `--stop-port-forward` | | Stop background port-forward | — |
| `--local-port PORT` | | Local port for port-forward | `8080` |
| `--just-yaml` | | Only output YAML, do not deploy | — |
| `--help` | `-h` | Show help message | — |

## What Gets Created

1. **ClusterRoleBinding** — Prometheus metrics access
2. **Role + RoleBinding** — Pod/PVC/Job/LWS/Service management
3. **ClusterRole + ClusterRoleBinding** — Node/StorageClass read access
4. **Deployment** — ServeIt Studio optimizer pod
5. **Service** — ClusterIP service on port 5000
6. **Route** (OpenShift only) — External access with TLS

## Persistent Storage

The PVC is mounted at `/mnt/storage` and contains:

| Path | Content |
|---|---|
| `/mnt/storage/serveit.db` | SQLite database (runs, tests, console logs, hardware scans) |
| `/mnt/storage/app/` | Synced application code (dev mode) |
| `/mnt/storage/.cache/huggingface/` | HuggingFace model/tokenizer cache |
| `/mnt/storage/prefix-cache-datasets/` | Generated prefix cache simulation datasets |
| `/mnt/storage/.flask_secret_key` | Flask session signing key |

Data persists across pod restarts and redeployments.

## Code Sync (Dev Mode)

In dev mode, `--sync` uses md5 checksums to efficiently sync only changed files:

1. Computes md5 of all local files (excluding `.git`, `__pycache__`, `.DS_Store`)
2. Computes md5 of all remote files on the pod via single `kubectl exec`
3. Copies only changed files (up to 4 in parallel via `xargs -P4`)
4. Deletes remote files that no longer exist locally

## Accessing the UI

### Kubernetes
```bash
./deployment/deploy.sh --port-forward
# Opens http://localhost:8080
```

### OpenShift
```bash
oc get route serveit-optimizer-ui -n llm-d -o jsonpath='{.spec.host}'
```
