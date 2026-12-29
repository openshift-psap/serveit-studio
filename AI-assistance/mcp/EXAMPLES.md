# ServeIt Studio — API & MCP Examples

Copy-pasteable commands for both raw HTTP and MCP (`tools/call`), verified
against a live instance. Everything here also works for an AI agent — every
command is stateless and returns JSON or YAML the agent can parse directly.

Set once:

```bash
URL=https://<instance-route>
KEY=<instance API key — launcher → Instances → your instance → Copy API Key>
```

The default instance key carries the `configiq` scope (scan + recipe/apply +
benchmark jobs + reads). A `read`-scope key returns
`{"error":"invalid_or_insufficient_credential"}` on `POST /api/scan` and
`apply_recipe` by design.

---

## 1. Who am I? What am I running?

```bash
curl -s "$URL/api/version" -H "Authorization: Bearer $KEY"
# → {"contracts": {...}, "git_commit": "...", "name": "serveit-studio", ...}
```

---

## 2. Full cluster inventory as YAML (scan)

REST:

```bash
curl -s -X POST "$URL/api/scan?format=yaml" -H "Authorization: Bearer $KEY"
```

MCP (what an agent should call — returns the YAML as the tool result):

```bash
curl -s -X POST "$URL/mcp" \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"name":"scan_cluster","arguments":{"format":"yaml"}}}' \
  | python3 -c "import json,sys; print(json.load(sys.stdin)['result']['content'][0]['text'])"
```

---

## 3. Discover every engine option (the complete option catalog)

REST:

```bash
curl -s "$URL/api/engine-options" -H "Authorization: Bearer $KEY"
# → serveit.engine-options v1: 67 options, 10 categories (Core Engine, MoE &
#   Expert Parallelism, Per-Role Overrides, Memory & Offloading, …)
```

MCP:

```bash
curl -s -X POST "$URL/mcp" \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"name":"list_engine_options","arguments":{}}}' \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['result']['content'][0]['text'])"
```

The list an agent should use is the one the validator enforces — adding an
option to `core/engine_options.py` publishes it here automatically. Docs:
`docs/recipe-request.md` (request contract), `docs/engine-options.md` (every
option with description and default mode).

---

## 4. Submit a recipe request — dry run first, always

Save this as `recipe.yaml`:

```yaml
contract: serveit.recipe-request
version: 1
request_id: example-smoke-001
target:
  namespace: serveit-recipe            # dedicated workload namespace
run:
  mode: single_test                   # or: optimization (full search)
  objective: ttft
  max_gpus: 8
  cleanup: true
  dry_run: true                       # feasibility only — nothing deploys
requires:
  min_gpus: 2
  gpu_memory_gb: 40                   # per-GPU; verified against the scan
  gpu_model: H200
recipe:
  model: zai-org/GLM-5.3
  goal: single_test
  single_test_architecture: aggregated
  single_test_tp: 8
  single_test_replicas: 1
  isl: 2048
  osl: 256
  num_users: 32
  test_duration: 60
  image: vllm/vllm-openai:v0.31.0
```

REST (verified output shown):

```bash
curl -s -X POST "$URL/api/recipe/apply?dry_run=1" \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/x-yaml' \
  --data-binary @recipe.yaml
# → {"blockers": [], "dry_run": true, "hardware": {...}, "status": "ok",
#    "warnings": [], "request_id": "example-smoke-001"}
```

MCP (identical result, no HTTP needed):

```bash
curl -s -X POST "$URL/mcp" \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d "$(python3 -c "
import json
print(json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/call',
  'params': {'name': 'apply_recipe',
             'arguments': {'recipe': open('recipe.yaml').read(), 'dry_run': True}}}))")" \
  | python3 -c "import json,sys; print(json.load(sys.stdin)['result']['content'][0]['text'])"
```

---

## 5. A real run (deploys + benchmarks on your GPUs)

Same document, `dry_run: false` (or drop `?dry_run=1`):

```bash
curl -s -X POST "$URL/api/recipe/apply" \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/x-yaml' \
  --data-binary @recipe.yaml
# → 202 {"run_id": 479, "request_id": "example-smoke-001", "status": "running"}

curl -s "$URL/api/runs/<run_id>/config" -H "Authorization: Bearer $KEY"    # run config (UI snapshot + recipe fields)
curl -s "$URL/api/runs/<run_id>/charts" -H "Authorization: Bearer $KEY"    # results, charts and recommendation
curl -s "$URL/api/runs/<run_id>/measurements" -H "Authorization: Bearer $KEY"   # measurement bundle (schema v1)
```

For a BLIS-simulated run (no GPUs consumed) use the examples in this
repository: `docs/examples/recipe/` (single-test, PD optimization, DPEP,
skeleton) and add `simulator: aisim` (or `engine: {simulator: aisim}`)
instead of provisioning GPUs.

---

## 6. CLI

The CLI ships in the repo as `cli/inftune.py` (inside the pod:
`/mnt/storage/app/cli/inftune.py`); there is no `serveit` entry point on
`PATH` by default:

```bash
python3 cli/inftune.py apply recipe.yaml --dry-run
python3 cli/inftune.py apply recipe.yaml --output results.json
```

---

## 7. Agent self-discovery checklist

1. `GET /api/version` — is the instance reachable, which build?
2. `tools/list` (MCP) or `GET /api/engine-options` — what can this instance do?
3. `scan_cluster` — what hardware is actually here (and in use)?
4. `apply_recipe … dry_run=true` — will this request pass feasibility?
5. Only after all four: submit for real.

---

## Notes & links

- MCP hosted endpoint: `POST $URL/mcp` (streamable HTTP, `Authorization: Bearer`)
- Launcher MCP: `https://<launcher-route>/mcp` — session-cookie auth; tools
  include `list_clusters`, `scan_cluster(cluster_id, format='yaml')`,
  `apply_recipe(cluster_id, recipe, dry_run=true)`,
  `get_apply_recipe_status(cluster_id, request_id)`,
  `get_apply_recipe_measurements(cluster_id, run_id)`
- Full option + route index: `docs/api-and-mcp-reference.md`
- Request contract: `docs/recipe-request.md`; engine catalog:
  `docs/engine-options.md`; scan-only: `docs/cluster-scan.md`
