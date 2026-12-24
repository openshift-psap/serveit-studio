# ServeIt Studio launcher API reference

The launcher manages cluster registrations and ServeIt instances. Its API is
separate from the instance API documented in [api-reference.md](api-reference.md).
All `/api/*` operations require a launcher session, except `POST /api/session`.

## Authenticate

Use HTTPS and send a JSON body. A successful login sets a `session` cookie; use
that cookie on subsequent REST calls. Passwords are never returned by the API.

```bash
curl -c cookies.txt -H 'Content-Type: application/json' \
  -d '{"username":"<launcher-user>","password":"<launcher-password>"}' \
  https://<launcher-route>/api/session
```

Success: `{"ok":true,"username":"..."}`. Invalid credentials return 401;
an account requiring a password reset returns 403; rate limiting returns 429.

## Clusters

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/clusters` | List clusters visible to the current user |
| POST | `/api/clusters` | Register a local or remote cluster |
| PUT | `/api/clusters/{id}` | Update an owned cluster's name, icon or description |
| DELETE | `/api/clusters/{id}` | Delete an owned cluster and its instances |
| GET | `/api/clusters/{id}/scan` | Read the owner's cached inventory |
| POST | `/api/clusters/{id}/scan` | Refresh the owner's inventory |
| POST | `/api/clusters/{id}/reconnect` | Refresh an owned remote cluster's OpenShift token |
| POST | `/api/clusters/discover-namespaces` | Discover namespaces passing scoped access checks |

Register a remote OpenShift cluster with credentials:

```json
{
  "name": "GPU cluster",
  "remote": true,
  "login": {
    "server": "https://api.cluster.example:6443",
    "username": "<cluster-user>",
    "password": "<cluster-password>",
    "ca_certificate": "<PEM certificate or null>",
    "insecure_tls": false
  },
  "workload_namespace": "serveit-my-team",
  "proxy": null,
  "storage_class": null
}
```

The password is exchanged for an OpenShift OAuth token and is not stored. The
token is stored as a Kubernetes Secret in the launcher namespace. For a
self-signed API, provide `ca_certificate`. Cluster TLS verification is required
unless an administrator explicitly enables the legacy
`SERVEIT_ALLOW_INSECURE_CLUSTER_TLS=true` compatibility setting. Token expiry
requires reconnection.

For least-privilege access, provide a dedicated, administrator-prepared
`workload_namespace`. One instance is supported per namespace. An administrator
can generate the user-specific RBAC manifest with:

```bash
python3 deployment/scoped-rbac.py --user <openshift-user> --namespace <dedicated-namespace> | kubectl apply -f -
```

This grants read-only cluster inventory and workload management in that namespace.
Pod creation and exec remain powerful within the namespace; use a dedicated
namespace without unrelated secrets or workloads. Cluster administrators must
prepare any SCC, EPP authentication and monitoring prerequisites needed by the
chosen workload; scoped mode does not create cluster-wide security resources.
Deleting a scoped instance does not delete its administrator-owned namespace.

If the MLflow service account differs from the MLflow workspace name, set
`SERVEIT_MLFLOW_WORKSPACE` on the instance. Workspace and experiment access must
be granted by the MLflow administrator, and the server CA must be trusted.


For the existing ServeIt GPU workload templates on OpenShift, the administrator
may add `--enable-inference-prereqs`. This grants the namespace's
`llm-d-modelserver` service account a privileged SCC (including host PID and
host volumes) and grants EPP service accounts delegated authentication. These
are powerful workload permissions confined to the named service accounts and
must be explicitly approved by the cluster administrator. DRA namespace labels,
SR-IOV networks, pull secrets, and monitoring access depend on cluster setup and
may also require administrator preparation.

Before registration or reconnect, the launcher runs Kubernetes
`SelfSubjectAccessReview` checks for cluster inventory and workload permissions
scoped to the dedicated namespace. Missing or unverified checks
return HTTP 403 with `permission_check.missing` entries (`group`, `resource`,
`verb`, `status`); no cluster credential Secret is created or replaced. The
existing registrations without `workload_namespace` require an explicit
`workload_namespace` when creating an instance. New remote
registrations without `workload_namespace` discover eligible namespaces and
select one only when exactly one qualifies. Passing RBAC checks does not guarantee
that the relevant operators are installed or that admission policies will allow
the resources. Grant the needed access with your cluster administrator.
See the [exact permissions and example manifests](security/least-privilege.md).

Alternatively provide `{"name":"...","remote":true,"kubeconfig":"<YAML>"}`.
Executable credential plugins and local credential-file references are rejected.
Existing local registrations can still be viewed, but new instances require
remote credentials and an administrator-prepared namespace.

To reconnect, POST the following to `/api/clusters/{id}/reconnect`; the API URL
is taken from the existing registration:

```json
{"username":"<cluster-user>","password":"<cluster-password>","ca_certificate":null,"insecure_tls":false,"workload_namespace":"serveit-my-team"}
```

`workload_namespace` is required when the registration does not already have a
dedicated namespace. Reconnecting a registration restores its credential;
an existing disconnected instance must be explicitly updated to use it.

Scan responses contain a `summary` with `total_gpus`, `gpus_in_use` and
`gpus_available`; the latter is a point-in-time count, not a reservation.

## Instances

For authorized benchmark handoff forwarding to an instance, see the
[benchmark job contract](benchmark-job-contract.md). Execution is supported
for explicitly assessed aggregate and P/D subsets.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/instances` | List accessible instances; optional `cluster_id` query |
| POST | `/api/instances` | Create an instance on a cluster owned by the user |
| DELETE | `/api/instances/{id}` | Delete an owned instance; optional `backup=0` |
| POST | `/api/instances/{id}/cleanup` | Clean workloads from an owned instance |
| POST | `/api/instances/{id}/api-key` | Issue an owner-only scoped MCP credential |
| POST | `/api/instances/{id}/backup` | Back up an instance (administrator) |

MCP credentials default to `configiq` scope and use the issuing user's configured
lifetime (one day by default). Each user can update it in Settings or via
`GET`/`POST /api/user/settings` with `{"credential_lifetime":"unlimited"}` or
an integer number of seconds of at least 86400. The setting also applies to new
launcher and instance sessions; saving it updates the current launcher session.
Issue a different scope or lifetime with, for example,
`{"scope":"benchmark","ttl_seconds":604800}`; `"ttl_seconds":"unlimited"`
creates a key with no expiry. Scopes are `read`, `benchmark`, `operate`, and
`configiq`. Existing static instance MCP keys remain disabled by default. Keys
are signed with the instance credential: rotating that signing key revokes all
issued keys.

Scope summary:

| Scope | REST permissions | MCP tools |
|---|---|---|
| `read` | GET `/api/version`, `/api/status`, `/api/config`, `/api/runs`, `/api/logs`, `/api/recipes`, `/api/runs/{id}/measurements|charts`, `/api/benchmark-jobs/{id}/measurements` | `version`, `status`, `get_config`, `list_runs`, `get_logs`, `get_measurements`, `get_report`, `list_recipes`, `get_benchmark_job`, `get_benchmark_job_measurements` |
| `benchmark` | everything in `read` plus POST/DELETE `/api/benchmark-jobs[/{id}[/start]]` and `/api/benchmark-jobs/validate` | everything in `read` plus `validate_benchmark_job`, `prepare_benchmark_job`, `start_benchmark_job`, `delete_benchmark_job` |
| `configiq` (default) | everything in `benchmark` plus `POST /api/scan`, `POST /api/recipe/apply`, `POST /api/resume_optimization`, `POST /api/stop_optimization` | everything in `benchmark` plus `scan_cluster`, `apply_recipe`, `resume_optimization`, `stop_optimization` |
| `operate` | all `/api/*` | all tools |

The `configiq` scope is the launcher's default instance key: it serves
integration callers — scan a cluster, execute recipe requests, and drive
benchmark jobs — without delete rights outside benchmark jobs, and without
config, cleanup, backup, or admin access. Pass `{"scope": "read"}` when you
want a narrower inventory-only key for other consumers.

Example creation payload: `{"cluster_id":17,"name":"validation","preset_gpus":8,"preset_nodes":["worker-name"],"storage_size":50}`.
Creation returns `{"ok":true,"status":"creating",...}` before completion;
poll `/api/instances` for the final status. The launcher inherits its configured
`GIT_BRANCH` for new instances.

## Backups and administration

`GET /api/backups`, `GET /api/backups/download?path=...`,
`POST /api/backups/delete`, and `POST /api/backups/restore` require an
administrator. Backups contain operational state and can include credentials;
restrict access to the backup volume and exported files. The launcher also exposes
administrator-only `/api/users` and `/api/settings` operations.

## Launcher MCP

The launcher serves streamable HTTP MCP at `https://<launcher-route>/mcp`.
Authenticate using `POST /api/session`, then pass the returned `session` cookie
value as `Authorization: Bearer <session-cookie-value>` to every MCP request.
The endpoint applies the same user ownership checks as the REST API. Available
tools include cluster listing, registration, reconnect and scanning, plus instance
listing, creation and cleanup. See [AI assistance instructions](../AI-assistance/mcp/README.md).


## Cluster scan (YAML)

`GET /api/clusters/{id}/scan?format=yaml` performs a live scan and returns the
full `serveit.cluster-scan` v1 document as `application/yaml` (same exposure as
`?format=json`, which stays the default and returns the cached summary). `POST`
accepts `{"format": "yaml"}` to get YAML back while still refreshing
`scan_data`. See [docs/cluster-scan.md](cluster-scan.md).

## Recipe request

`POST /api/clusters/{id}/apply-recipe` applies a `serveit.recipe-request` v1
document (YAML or JSON body) to the target cluster. `?dry_run=1` returns the
feasibility report without deploying. Real runs return `202` with a `run_id`;
poll `GET /api/clusters/{id}/apply-recipe/{request_id}` and download results
with `GET /api/clusters/{id}/apply-recipe/{run_id}/measurements`. Remote
targets pass a scoped permission precheck (403 on failure). Results land in
`$RECIPE_DB_PATH` (default `/mnt/storage/recipe-runs.db`). See
[docs/recipe-request.md](recipe-request.md).

Example: `serveit apply request.yaml --dry-run` or see
`docs/examples/recipe/`.
