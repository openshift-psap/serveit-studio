# API & MCP reference — complete option index

Everything an external caller — an agent, a script, an integration service —
can do against ServeIt Studio, with the auth each surface requires.
The authoritative sources
are the code paths listed first; this page indexes them.

## Two surfaces

| Surface | Base | Auth | Authorizes via |
|---|---|---|---|
| **Instance** REST | `https://<instance-route>/api/` | `Authorization: Bearer <instance key>` | `web/auth.py:require_auth` + `core/mcp_credentials.py:api_allowed` |
| **Instance** MCP | `https://<instance-route>/mcp` | same Bearer key | hosted MCP; `core/mcp_credentials.py:mcp_tool_allowed` |
| **Launcher** REST | `https://<launcher-route>/api/` | session cookie from `POST /api/session` | per-route ownership checks (`launcher/app.py`) |
| **Launcher** MCP | `https://<launcher-route>/mcp` | `Authorization: Bearer <session-cookie>` | launcher session + ownership |

Issuing/rotating instance keys: launcher → Instances → your instance →
**API Key** (mints the `configiq` default; pass `{"scope": "read"}` for a
read-only inventory key). Rotating the instance's MCP signing key revokes all
issued keys.

## Instance key scopes (read → benchmark → configiq → operate)

The default scope is a superset of `benchmark`, which is a superset of
`read`. `operate` is the full surface — nothing outside the lists below without it.

| Scope | REST allows | MCP tools allows |
|---|---|---|
| `read` | GET `/api/version`, `/api/status`, `/api/config`, `/api/runs`, `/api/logs`, `/api/recipes`, `/api/engine-options`, `/api/runs/{id}/measurements`, `/api/runs/{id}/charts`, `/api/benchmark-jobs/{id}/measurements` | `status`, `version`, `get_config`, `list_runs`, `get_logs`, `get_measurements`, `get_report`, `list_recipes`, `get_benchmark_job`, `get_benchmark_job_measurements`, `list_engine_options` |
| `benchmark` | everything in `read` + POST/DELETE `/api/benchmark-jobs`, `/api/benchmark-jobs/validate`, `/api/benchmark-jobs/{id}[/start]` | everything in `read` + `validate_benchmark_job`, `prepare_benchmark_job`, `start_benchmark_job`, `delete_benchmark_job` |
| `configiq` (default) | everything in `benchmark` + `POST /api/scan`, `POST /api/recipe/apply` (with `?dry_run=1` for report-only), `POST /api/resume_optimization`, `POST /api/stop_optimization` | everything in `benchmark` + `scan_cluster`, `apply_recipe`, `resume_optimization`, `stop_optimization` |
| `operate` | all `/api/*` | all tools (`configure`, `generate_test_plan`, `prepare_storage`, `start_optimization`, `list_clusters`, `list_instances`, `get_cluster_inventory`, …) |

## Live discovery (always up to date)

- `GET /api/engine-options` — machine-readable manifest of every `engine:`
  option accepted in a recipe request (categories, kinds, types, defaults,
  MoE gating). Generated from `core/engine_options.py` — the same registry
  the validator and the MCP `list_engine_options` tool use, so it cannot
  drift. Schema `serveit.engine-options v1`.
- MCP `tools/list` — any MCP client can introspect the tool catalog and each
  tool's JSON schema at runtime.
- `GET /api/version` — build/contracts discovery: git commit, served
  contract versions (`benchmark_job`, `serving_measurement`).

## Instance REST — grouped by scope

**`read` and above:**
- `GET /api/status` — wizard state, whether a run is active
- `GET /api/version` — build identity & served contracts
- `GET /api/config` — saved wizard configuration (secrets redacted)
- `GET /api/runs`, `GET /api/runs/{id}` — run list / detail
- `GET /api/runs/{id}/measurements` — measurement bundle (export contract v1)
- `GET /api/runs/{id}/charts` — chart payload for the report overlay
- `GET /api/logs` — console log tail
- `GET /api/recipes` — tested recipes list
- `GET /api/engine-options` — engine option manifest
- `GET /api/benchmark-jobs/{id}/measurements` — job measurement bundle

**`benchmark` and above:**
- `POST /api/benchmark-jobs/validate`, `POST /api/benchmark-jobs` — validate/create an exact benchmark job
- `GET /api/benchmark-jobs/{id}` — job state
- `POST /api/benchmark-jobs/{id}/start` — start it (asynchronous)
- `DELETE /api/benchmark-jobs/{id}` — cancel/remove it

**`configiq` and above:**
- `POST /api/scan?format=yaml` — trigger a live cluster scan, full
  `serveit.cluster-scan` v1 YAML in the reply (`format=json` default,
  cross-check via `docs/cluster-scan.md`)
- `POST /api/recipe/apply` — submit a `serveit.recipe-request` (YAML or JSON
  body; `?dry_run=1` for scan+feasibility only). `202` + `run_id` for real
  runs; poll `GET /api/runs/{id}` and `/api/runs/{id}/measurements`

**Where the deep docs live:**
- `docs/recipe-request.md` — the complete `serveit.recipe-request` contract
  (all keys, examples, blockers, binds)
- `docs/engine-options.md` — every `engine:` option, generated from the same
  registry as `/api/engine-options`
- `docs/cluster-scan.md` — the scan-only surface and the YAML schema
- `docs/benchmark-job-contract.md` — the exact benchmark-job contract
- `docs/measurement-export.md` — the measurement bundle schema

## Instance MCP — every tool and its scope

`read`: `status`, `version`, `get_config`, `list_runs`, `get_logs`,
`get_measurements`, `get_report`, `list_recipes`, `get_benchmark_job`,
`get_benchmark_job_measurements`, `list_engine_options`

`benchmark` adds: `validate_benchmark_job`, `prepare_benchmark_job`,
`start_benchmark_job`, `delete_benchmark_job`

`configiq` adds: `scan_cluster` (JSON or `format='yaml'`),
`apply_recipe` (inline `serveit.recipe-request` YAML/JSON document,
`dry_run=true` for report-only), `resume_optimization`, `stop_optimization`

`operate` only: everything else — `configure`, `generate_test_plan`,
`prepare_storage`, `start_optimization`, `list_clusters`, `list_instances`,
`get_cluster_inventory`, …

Example:

```bash
curl -s -X POST "$BASE/mcp" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"name":"scan_cluster","arguments":{"format":"yaml"}}}'
```

## Launcher REST (session cookie required)

- `GET /api/clusters`, `POST /api/clusters`, `DELETE /api/clusters/{id}` — registry of target clusters
- `POST /api/clusters/{id}/scan` — fresh scan; `?format=yaml` (or body `{"format":"yaml"}`) returns the YAML document (still refreshes `scan_data`)
- `GET /api/clusters/{id}/scan` — cached scan (`not_scanned` until first POST)
- `GET /api/clusters/{id}/scan?format=yaml` — live scan as YAML (`application/yaml`)
- `POST /api/clusters/{id}/apply-recipe` — execute a `serveit.recipe-request` against the registered cluster (validates → permission precheck (403 on failure) → feasibility → 202 with `run_id`)
- `GET /api/clusters/{id}/apply-recipe/{request_id}` — job status (`running`/`completed`/`failed`)
- `GET /api/clusters/{id}/apply-recipe/{run_id}/measurements` — result bundle
- `POST /api/clusters/{id}/reconnect`, `GET /api/clusters/{id}/permissions`, `POST /api/clusters/discover-namespaces` — connection management
- `POST /api/instances/{id}/api-key` — issue/rotate an instance key (`scope` field selects `read`/`benchmark`/`configiq`/`operate`)

## Launcher MCP — every tool (all require the launcher session)

Discovery & inventory: `list_clusters`, `get_cluster_inventory`,
`scan_cluster`, `list_engine_options`, `list_instances`,
`discover_workload_namespaces`

Cluster lifecycle: `create_cluster`, `reconnect_cluster`, `delete_cluster`

Instance lifecycle: `create_instance`, `cleanup_instance`, `delete_instance`

Recipe handoff: `apply_recipe(cluster_id, recipe, dry_run=false)`,
`get_apply_recipe_status(cluster_id, request_id)`,
`get_apply_recipe_measurements(cluster_id, run_id, include_simulated=false)`

Benchmark jobs: `validate_benchmark_job`, `prepare_benchmark_job`,
`start_benchmark_job`, `delete_benchmark_job`,
`get_benchmark_job`, `get_benchmark_job_measurements`

## What a caller needs

1. `docs/recipe-request.md` — the request shape (start there).
2. `docs/engine-options.md` — everything `recipe.engine:` accepts.
3. `docs/cluster-scan.md` + this page — cluster inventory and the two
   integration paths.
4. `docs/examples/recipe/` — four CI-validated example requests.
5. A default-scope instance key (mint in the UI).

If you are building an agent rather than a caller, prefer MCP over raw HTTP —
`tools/list` and per-tool schemas give the agent the same information this page
does, live.
