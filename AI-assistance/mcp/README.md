# ServeIt Studio MCP server

The MCP server exposes the existing ServeIt instance API to an agent:
cluster scan, configuration (any `/api/config` key — e.g. `skip_pp`, the
pipeline-parallelism opt-out), storage/test-plan preparation, run start/resume/
stop, progress logs, results, measurements, recipes and the engine-option
catalog. It follows the workflow
documented in `AI-assistance/serveit-run/SKILL.md`; asynchronous operations
return immediately, so check status and logs to establish the actual outcome.
`prepare_storage`, `generate_test_plan`, `start_optimization`, and
`resume_optimization` perform a fresh synchronous cluster scan first and refuse
to submit the operation if the scan fails or reports no GPUs. Their response
includes a `cluster_scan` summary with total, in-use and available GPUs
(`total - in use`). The count is a point-in-time snapshot, not a reservation;
workloads already owned by this instance are included in the in-use count.

## Hosted endpoint

The server starts automatically with each ServeIt instance and is reachable at
`https://<instance-route>/mcp` using MCP streamable HTTP. Authenticate each
request with `Authorization: Bearer <instance API key>`. Launcher-issued keys
default to the `configiq` scope (scan, recipe apply/resume/stop, benchmark
jobs and reads) and live for the requesting user's credential lifetime — one
day by default, configurable per request with `ttl_seconds` (minimum one day,
or `unlimited`) or per user in their settings; they do not expire within the
hour. Request `read`, `benchmark`,
or `operate` scope through `POST /api/instances/{id}/api-key` with JSON
`scope` when a narrower or broader key is needed.
The listener itself binds only to loopback; Flask forwards the
instance route to it. Set `SERVEIT_MCP_ENABLED=false` to disable the process.

For installations without an `AUTO_LOGIN_TOKEN`, configure a dedicated
`SERVEIT_MCP_TOKEN` signing key — the hosted endpoint requires it and rejects
every request without it. Caller credentials are signed with this key (see
`core/mcp_credentials.py`); the caller's own credential is forwarded to the
local instance API and re-validated there against the same key.
`SERVEIT_MCP_USERNAME` / `SERVEIT_MCP_PASSWORD` were removed; the hosted endpoint requires the signing key. The server image installs the MCP dependencies in `/opt/serveit-mcp`. Older
images without that runtime automatically create an isolated environment on the
instance PVC from the pinned MCP requirements on first startup. This requires
package-index access; startup retries if installation is unavailable. The hosted
instance endpoint is scoped to its ServeIt instance.

**End-to-end examples, including agent self-discovery (version → options → scan →
dry-run → apply): [EXAMPLES.md](EXAMPLES.md).**

`validate_benchmark_job`, `prepare_benchmark_job`, `start_benchmark_job`,
`get_benchmark_job`, `get_benchmark_job_measurements`, and `delete_benchmark_job`
support the versioned benchmark job handoff described in
[`docs/benchmark-job-contract.md`](../../docs/benchmark-job-contract.md#quick-start-mcp),
including full example payloads and tool arguments. Validate first, prepare,
start once, then poll the job and retrieve its correlated measurements. The
executor supports restricted aggregate and P/D subsets; the assessment lists
blockers for other cases. This handoff runs one exact configuration, whereas
the optimizer searches multiple candidates.

`list_engine_options` returns the same `serveit.engine-options` v1 manifest
the API, the recipe validator and the UI's Advanced settings render from
(generated from `core/engine_options.py`); the launcher MCP server exposes the
same tool.

## Hosted launcher endpoint

The launcher starts a separate MCP server at `https://<launcher-route>/mcp`.
First POST launcher credentials to `/api/session` and retain the returned
`session` cookie. Configure your MCP client with that cookie value in the
`Authorization: Bearer <session-cookie-value>` header. The launcher validates
the session for each MCP request and applies the caller's cluster ownership and
instance access permissions. See `docs/launcher-api-reference.md`.

Launcher tools include `list_clusters`, `scan_cluster`, `get_cluster_inventory`, `discover_workload_namespaces`,
`create_cluster`, `reconnect_cluster`, `list_instances`, `create_instance`,
`cleanup_instance`, `delete_instance` and `delete_cluster`. Registration and
reconnection use OpenShift credentials to obtain a token; passwords are not
stored. For least-privilege registration, pass `workload_namespace` containing
an administrator-prepared dedicated namespace; see the launcher API reference.
Instance creation is asynchronous: poll `list_instances` for status and
`creation_error` if it fails. The launcher exposes the same handoff tools with
an `instance_id` argument, including measurement retrieval without sharing the
instance API key. It can also apply recipe requests to a registered cluster
(`apply_recipe`), poll the outcome (`get_apply_recipe_status`) and fetch the
resulting measurement bundle (`get_apply_recipe_measurements`).

## Local stdio mode

Install dependencies in the Python environment used by your MCP client:

```bash
python3 -m pip install -r AI-assistance/mcp/requirements.txt
```

Example client configuration (replace paths and URL):

```json
{
  "mcpServers": {
    "serveit": {
      "command": "python3",
      "args": ["/path/to/serveit-studio/AI-assistance/mcp/server.py"],
      "env": {
        "SERVEIT_URL": "http://localhost:5000",
        "SERVEIT_TOKEN": "<instance API key>"
      }
    }
  }
}
```

Alternatively set `SERVEIT_USERNAME` and `SERVEIT_PASSWORD`; the server logs in
to the instance and holds its session in memory. TLS verification defaults on;
`SERVEIT_VERIFY_TLS=false` supports installations using a self-signed route.
Do not put credentials in tracked configuration files. A Kubernetes
port-forward can provide the localhost URL. For launcher cluster and instance
tools, additionally set `SERVEIT_LAUNCHER_URL`, `SERVEIT_LAUNCHER_USERNAME`,
and `SERVEIT_LAUNCHER_PASSWORD`; the launcher uses a separate session. Launcher
instance login tokens are not returned to the agent. Hosted instance endpoints
hide these launcher-only tools (`list_clusters`, `list_instances`,
`get_cluster_inventory`); use the launcher endpoint for them.
