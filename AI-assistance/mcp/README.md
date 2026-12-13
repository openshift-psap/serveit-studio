# ServeIt Studio MCP server

The MCP server exposes the existing ServeIt instance API to an agent:
cluster scan, configuration, storage/test-plan preparation, run start/resume/
stop, progress logs, results, measurements and recipes. It follows the workflow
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
request with `Authorization: Bearer <instance API key>`, the same key shown in
the launcher. The listener itself binds only to loopback; Flask forwards the
instance route to it. Set `SERVEIT_MCP_ENABLED=false` to disable the process.

For standalone installations without an `AUTO_LOGIN_TOKEN`, configure a
dedicated `SERVEIT_MCP_TOKEN` and `SERVEIT_MCP_USERNAME` /
`SERVEIT_MCP_PASSWORD` for an existing instance account. The dedicated token is
used by MCP clients; the account credentials are used only for the local API.
The server image installs the MCP dependencies in `/opt/serveit-mcp`. Launcher
tools require a separately configured stdio session; the hosted endpoint is
scoped to its ServeIt instance.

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
instance login tokens are not returned to the agent.
