# ServeIt Studio MCP server

This stdio MCP server exposes the existing ServeIt instance API to an agent:
cluster scan, configuration, storage/test-plan preparation, run start/resume/
stop, progress logs, results, measurements and recipes. It follows the workflow
documented in `AI-assistance/serveit-run/SKILL.md`; asynchronous operations
return immediately, so check status and logs to establish the actual outcome.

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
