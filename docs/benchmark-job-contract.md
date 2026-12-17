# Benchmark job handoff (draft v1)

This contract lets any client submit a benchmark job to a ServeIt instance.
It preserves role-specific engine values and their `evaluated`, `requested`,
`backend-default`, and `not-modeled` sources. The submitted document is
preserved as canonical JSON.

**Limited aggregate and split P/D execution paths are enabled.** The adapter bypasses the optimizer
and saved wizard state, verifies the deployed router bytes and running vLLM
package version, and returns a durable run ID. Unsupported fields and modes
remain blocked with HTTP 409; assessment is not a hardware-capacity check.

## API

Use an authenticated instance session or its MCP bearer key. Launcher users
can use the same API under `/api/instances/{instance_id}/benchmark-jobs`;
the launcher authorizes the user and forwards to the instance without exposing
the instance credential. The instance's `GET /api/version` advertises the
draft contract and `execution_supported: true` for the subset below.

| Method | Standalone instance path | Effect |
|---|---|---|
| POST | `/api/benchmark-jobs/validate` | Validate and assess without storing or running |
| POST | `/api/benchmark-jobs` | Store the job; 201 if new, 200 for an identical retry, 409 if the same ID has different contents |
| GET | `/api/benchmark-jobs/{request_id}` | Retrieve the preserved document and current assessment |
| DELETE | `/api/benchmark-jobs/{request_id}` | Delete a non-running handoff |
| POST | `/api/benchmark-jobs/{request_id}/start` | Atomically reserve the instance and start; 202 with `run_id`, or 409 with blockers |
| GET | `/api/benchmark-jobs/{request_id}/measurements` | Return the correlated measurement bundle |

The launcher provides the same suffixes under
`/api/instances/{instance_id}/benchmark-jobs`. Both hosted MCP servers expose
`validate_benchmark_job`, `prepare_benchmark_job`, `get_benchmark_job`, and
`start_benchmark_job`, `get_benchmark_job_measurements`, and `delete_benchmark_job`.
The maximum request is 1 MiB. Documents are stored in the instance database;
do not include credentials or raw prompts. Normal backup access rules apply.

## Use a job file in the instance UI

Open the instance and select **Benchmark job** in the sidebar. Choose a JSON
job file to validate it, inspect the blockers and warnings, then select
**Prepare job** and **Start benchmark**. Use **Refresh status** to follow the
run and **Download measurements** after completion. Preparation and starting
are separate actions. If validation reports blockers, correct the source job
and load a new file; a changed document needs a new request ID.

## Quick start: MCP

1. Connect to the instance MCP endpoint at `https://<instance-route>/mcp` with a
   short-lived instance credential of `benchmark` or `operate` scope. For a
   launcher-managed instance, the launcher can issue this credential through
   `POST /api/instances/{instance_id}/api-key`. Alternatively connect to
   `https://<launcher-route>/mcp` using the launcher session cookie as a bearer
   credential. See the [MCP setup guide](../AI-assistance/mcp/README.md) for
   authentication and local stdio setup.
2. Supply a complete job document, including its `engine` object, workload,
   runtime and router bytes. The example below shows the required shape. Use a
   new `request_id` for each distinct document.
3. Call the tools in this order. The examples show **tool names and argument
   objects**, as passed by an MCP client; they are not shell commands.

   | Step | Instance MCP arguments | Purpose |
   |---|---|---|
   | `validate_benchmark_job` | `{"document": <job object>}` | Read `ready_to_execute`, `blockers` and `warnings`; no job is stored. |
   | `prepare_benchmark_job` | `{"document": <job object>}` | Store the same document; inspect `assessment`. This does not start it. |
   | `start_benchmark_job` | `{"request_id": "benchmark-example-001"}` | Start an executable job and retain the returned `run_id`. |
   | `get_benchmark_job` | `{"request_id": "benchmark-example-001"}` | Poll `status` until `completed`, `failed`, `stopped` or `interrupted`. |
   | `get_benchmark_job_measurements` | `{"request_id": "benchmark-example-001"}` | Retrieve the correlated `bundle` after completion. |
   | `delete_benchmark_job` | `{"request_id": "benchmark-example-001"}` | Optionally remove a non-running handoff. |

   For the launcher MCP, add `"instance_id": 17` to **each** argument object,
   replacing 17 with an accessible instance ID from `list_instances`. For
   example: `{"instance_id": 17, "request_id": "benchmark-example-001"}`.
   The Launcher MCP uses the launcher session and does not need an instance key.

`ready_to_execute: true` means the document passes the current compatibility
assessment; it does not reserve GPUs or guarantee a successful run. Resolve
blockers before starting and inspect the job's `error` and run logs if it fails.
This is a single exact benchmark, not the multi-candidate optimizer.

### Example aggregate document

Save the JSON below as `job.json`. The image digests and router metadata are
**illustrative placeholders**, not runnable image references or a validated EPP
configuration. Replace them with your real digest-pinned images and actual
EndpointPickerConfig content before execution. The tiny router shown here only
demonstrates the document shape; it is not a working scheduling policy. The
illustrative role values must also be replaced with the values and sources
you intend to validate.

```json
{
  "contract": "serveit.benchmark-job",
  "version": 1,
  "request_id": "benchmark-example-001",
  "mode": "exact_validation",
  "engine": {
    "model": "Qwen/Qwen2.5-0.5B-Instruct",
    "backend": "vllm",
    "backend_version": "0.23.0",
    "mode": "agg",
    "agg": {
      "replicas": {"value": 1, "source": "evaluated"},
      "tensor_parallel_size": {"value": 1, "source": "evaluated"},
      "pipeline_parallel_size": {"value": 1, "source": "evaluated"},
      "data_parallel_size": {"value": 1, "source": "evaluated"},
      "context_parallel_size": {"value": 1, "source": "evaluated"},
      "decode_context_parallel_size": {"value": 1, "source": "evaluated"},
      "moe_tensor_parallel_size": {"value": 1, "source": "evaluated"},
      "moe_expert_parallel_size": {"value": 1, "source": "evaluated"},
      "max_model_len": {"value": 4096, "source": "evaluated"},
      "max_num_seqs": {"value": 8, "source": "evaluated"},
      "max_num_batched_tokens": {"value": 4096, "source": "evaluated"},
      "block_size": {"value": 16, "source": "evaluated"},
      "gpu_memory_utilization": {"value": 0.9, "source": "evaluated"},
      "enable_prefix_caching": {"value": true, "source": "evaluated"},
      "enable_chunked_prefill": {"value": true, "source": "evaluated"},
      "kv_cache_dtype": {"value": null, "source": "backend-default"},
      "quantization": {"value": null, "source": "backend-default"},
      "extra_args": [],
      "env": {}
    },
    "prefill": null,
    "decode": null,
    "router": {"policy": "example", "path": "router.yaml", "sha256": "0000000000000000000000000000000000000000000000000000000000000000"}
  },
  "router_config": {"content": "apiVersion: llm-d.ai/v1alpha1\nkind: EndpointPickerConfig\nplugins: []\n"},
  "workload": {
    "kind": "synthetic",
    "input_tokens": 128,
    "output_tokens": 32,
    "rate_type": "concurrent",
    "concurrency": 2,
    "max_requests": 20
  },
  "runtime": {
    "model_image": "registry.example/vllm@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "scheduler_image": "registry.example/epp@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "network_type": "eth0"
  }
}
```

The zero digest deliberately does not match the illustrative router, so the
document must be updated before validation. Set `router_config.content` to the
**exact UTF-8 bytes** of the actual EPP configuration and set
`engine.router.sha256` to their SHA-256. For example,
given the selected `router.yaml`, this updates `job.json` without changing the
router's trailing newline:

```bash
python3 -c 'import hashlib,json,pathlib; p=pathlib.Path("job.json"); j=json.loads(p.read_text()); b=pathlib.Path("router.yaml").read_bytes(); j["router_config"]["content"]=b.decode("utf-8"); j["engine"]["router"]["sha256"]=hashlib.sha256(b).hexdigest(); p.write_text(json.dumps(j, indent=2)+"\n")'
```

### Adapting the example for P/D over RDMA

Supply `prefill` and `decode` role objects with their independent values and
sources. For a shape example, starting from the aggregate document above, this
command creates `job-pd.json` with two one-GPU roles:

```bash
python3 -c 'import copy,json,pathlib; p=pathlib.Path("job.json"); j=json.loads(p.read_text()); j["request_id"]="benchmark-pd-example-001"; e=j["engine"]; e["mode"]="disagg"; e["prefill"]=e.pop("agg"); e["decode"]=copy.deepcopy(e["prefill"]); j["runtime"].update(network_type="dra", dra_device_class="composite-gpu-nic-pair", dra_resource_key="composite.dra.io/gpu-nic-pair", kv_connector="NixlConnector", sidecar_image="registry.example/sidecar@sha256:"+"c"*64); pathlib.Path("job-pd.json").write_text(json.dumps(j, indent=2)+"\n")'
```

Replace the example sidecar with a real digest-pinned image and use the actual
P/D EndpointPickerConfig and matching digest, as shown above. Select `eth0`
instead of `dra` for the Ethernet fallback and omit the two DRA fields. Verify
the cluster's GPU/NIC allocations and UCX transport when claiming RDMA. See
the prerequisites below for matching role settings and GPU allocation.

### REST equivalent

Using an existing launcher session cookie file and replacing the route and
instance ID, the same aggregate document can be validated and run as follows:

```bash
LAUNCHER='https://<launcher-route>'
INSTANCE_ID=17
REQUEST_ID='benchmark-example-001'
BASE="$LAUNCHER/api/instances/$INSTANCE_ID/benchmark-jobs"

curl --fail-with-body -b cookies.txt -H "Origin: $LAUNCHER" -H 'Content-Type: application/json' --data-binary @job.json "$BASE/validate"
# Check ready_to_execute, blockers and warnings before continuing.
curl --fail-with-body -b cookies.txt -H "Origin: $LAUNCHER" -H 'Content-Type: application/json' --data-binary @job.json "$BASE"
curl --fail-with-body -b cookies.txt -H "Origin: $LAUNCHER" -H 'Content-Type: application/json' -d '{}' "$BASE/$REQUEST_ID/start"
curl --fail-with-body -b cookies.txt "$BASE/$REQUEST_ID"
# Poll the preceding command until status is completed, then retrieve results.
curl --fail-with-body -b cookies.txt "$BASE/$REQUEST_ID/measurements"
```

The `REQUEST_ID` must match the document. For a standalone instance, use the
same suffixes at `https://<instance-route>/api/benchmark-jobs` with an
authenticated session or `Authorization: Bearer <instance credential>` header.
See [launcher authentication](launcher-api-reference.md#authenticate) to obtain
the cookie file.

## Document

The top-level object contains:

- `contract`: `serveit.benchmark-job`; `version`: `1`.
- `request_id`: stable client-generated idempotency key.
- `mode`: `exact_validation`.
- `engine`: the complete engine object: `model`, `backend`,
  `backend_version`, `mode` (`agg` or `disagg`), role objects (`agg` or
  `prefill` and `decode`), and optional `router` metadata. Each role contains
  engine fields as `{ "value": ..., "source": ... }`; `extra_args`
  and `env` are preserved and assessed. Unsupported fields are rejected.
- `workload`: `kind` (`synthetic`, `dataset`, `trace`), `input_tokens`,
  `output_tokens`, `rate_type`, and exactly one of `duration_seconds` or
  `max_requests`. Concurrent load uses `concurrency`; constant and Poisson load
  use `requests_per_second`. Optional fields include `prefix_tokens`,
  `prefix_count`, `turns`, `dataset`, `trace`, `distributions`, and `additional`.
- `runtime`: optional `model_image`, `scheduler_image`, `network_type`,
  `kv_connector`, `sidecar_image`, and `additional`. Exact validation requires digest-pinned
  model and scheduler images and a verified backend version.
- `router_config`: optional `{ "content": "<EndpointPickerConfig YAML>" }`.
  If present, its UTF-8 SHA-256 must match `engine.router.sha256`. A digest or
  policy name alone does not supply the configuration.
- `prediction`, `provenance`, and `requirements`: optional objects retained
  for later comparison and compatibility checks. Their contents are not yet
  evaluated against live cluster capacity.

The assessment's `mapped` entries mean a value can be represented in the
handoff; they do not assert it has been deployed. `warnings` identify unknown
or unverified values; `blockers` explain why execution is unavailable.
Assessment is recomputed on retrieval, so a future executor can report newly
supported capabilities without changing the original job or its digest.

## Executable subset and prerequisites

- One aggregated vLLM replica, or one prefill and one decode replica; pipeline
  and context parallelism 1. Expert parallelism is supported when its width is
  TP × DP. Split data-parallel roles must use matching TP and DP. Aggregate
  DP > 1 remains blocked until per-rank pool routing is verified.
- For each role, explicit model length, batch/sequence limits, and block size.
  GPU memory fraction, prefix caching, and chunked prefill are rendered when
  specified; unknown values leave the setting to the pinned backend and remain
  unverified.
  Unsupported arguments, explicit quantization, and false boolean flags are rejected.
- Digest-pinned model and scheduler images, exact vLLM package version, and a
  complete digest-matching EndpointPickerConfig. The image version and live
  ConfigMap bytes are checked before measurement; the router config is not
  rewritten. The model weights must already be present on `serveit-cache`.
- The P/D adapter requires `runtime.kv_connector: NixlConnector` and a digest-pinned
  `runtime.sidecar_image`. Prefill and decode must use the same model context
  and block size; per-role batch limits and GPU memory fractions are retained.
  Ethernet-mode P/D was verified with NIXL over UCX TCP and CUDA transports on
  two Janus H200 GPUs using vLLM 0.23.0.
- For a GPU/NIC DRA allocation, set `runtime.network_type` to `dra`,
  `runtime.dra_device_class` to `composite-gpu-nic-pair`, and
  `runtime.dra_resource_key` to `composite.dra.io/gpu-nic-pair`. This requires
  the cluster's composite DRA admission webhook and paired devices. Verify the
  allocated interfaces and actual UCX transport for the environment.
- Synthetic, single-turn, concurrent workload with duration or request count;
  no prefix, distributions, datasets, traces, or unevaluated requirements.
- The launcher instance must have an explicitly assigned GPU node and enough
  preset GPUs. The caller is responsible for hardware compatibility and model
  revision selection; those are not yet verified. Admission, model templates,
  and GuideLLM behavior can still affect results, so the measurement bundle
  does not claim a fully verified effective configuration.

Jobs report `prepared`, `running`, `completed`, `failed`, `stopped`, or
`interrupted`. Repeated starts return the existing run rather than launching a
second one. A failed or interrupted job is not automatically retried: submit a
new request ID. Simulation remains a separate BLIS workflow and must not be
confused with a measured GPU result.
