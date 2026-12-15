# Benchmark job handoff (draft v1)

This contract prepares a full ConfigIQ benchmark handoff for a ServeIt
instance. It accepts the ConfigIQ `include=engine` section without flattening
its role-specific values or their `evaluated`, `requested`, `backend-default`,
and `not-modeled` sources. The source document is preserved as canonical JSON.

**Execution is not yet enabled.** Current single-test execution may recompute
engine settings, inherit saved UI state, change P/D topology when RDMA is
unavailable, and alter an EPP affinity configuration. The assessment reports
these blockers, and `POST .../start` returns HTTP 409 without creating a run.
This avoids treating a different deployment as validation of a prediction.

## API

Use an authenticated instance session or its MCP bearer key. Launcher users
can use the same API under `/api/instances/{instance_id}/benchmark-jobs`;
the launcher authorizes the user and forwards to the instance without exposing
the instance credential. The instance's `GET /api/version` advertises the
draft contract and `execution_supported: false`.

| Method | Standalone instance path | Effect |
|---|---|---|
| POST | `/api/benchmark-jobs/validate` | Validate and assess without storing or running |
| POST | `/api/benchmark-jobs` | Store the job; 201 if new, 200 for an identical retry, 409 if the same ID has different contents |
| GET | `/api/benchmark-jobs/{request_id}` | Retrieve the preserved document and current assessment |
| DELETE | `/api/benchmark-jobs/{request_id}` | Delete the prepared handoff |
| POST | `/api/benchmark-jobs/{request_id}/start` | Returns 409 until exact execution is implemented |

The launcher provides the same suffixes under
`/api/instances/{instance_id}/benchmark-jobs`. Both hosted MCP servers expose
`validate_benchmark_job`, `prepare_benchmark_job`, `get_benchmark_job`, and
`delete_benchmark_job`.
The maximum request is 1 MiB. Documents are stored in the instance database;
do not include credentials or raw prompts. Normal backup access rules apply.

## Document

The top-level object contains:

- `contract`: `serveit.benchmark-job`; `version`: `1`.
- `request_id`: stable client-generated idempotency key.
- `mode`: `exact_validation`.
- `engine`: ConfigIQ's complete `engine` object: `model`, `backend`,
  `backend_version`, `mode` (`agg` or `disagg`), role objects (`agg` or
  `prefill` and `decode`), and optional `router` metadata. Each role contains
  ConfigIQ's engine fields as `{ "value": ..., "source": ... }`; `extra_args`
  and `env` are preserved and assessed. Unsupported fields are rejected.
- `workload`: `kind` (`synthetic`, `dataset`, `trace`), `input_tokens`,
  `output_tokens`, `rate_type`, and exactly one of `duration_seconds` or
  `max_requests`. Concurrent load uses `concurrency`; constant and Poisson load
  use `requests_per_second`. Optional fields include `prefix_tokens`,
  `prefix_count`, `turns`, `dataset`, `trace`, `distributions`, and `additional`.
- `runtime`: optional `model_image`, `scheduler_image`, `network_type`,
  `kv_connector`, and `additional`. Exact validation requires digest-pinned
  model and scheduler images and a verified backend version.
- `router_config`: optional `{ "content": "<EndpointPickerConfig YAML>" }`.
  If present, its UTF-8 SHA-256 must match `engine.router.sha256`. A digest or
  policy name alone does not supply the configuration.
- `prediction`, `provenance`, and `requirements`: optional objects retained
  for later comparison and compatibility checks. Their contents are not yet
  evaluated against live cluster capacity.

The assessment's `mapped` entries mean a value can be represented in the
handoff; they do not assert it has been deployed. `warnings` identify unknown
or unverified values; `blockers` explain why exact execution is unavailable.
Assessment is recomputed on retrieval, so a future executor can report newly
supported capabilities without changing the original job or its digest.

## Remaining execution work

Implement an isolated job runner that atomically reserves an instance and
returns durable job/run IDs, without overwriting active jobs. Map every accepted
field through the actual vLLM and P/D deployment path, preserve router bytes
and picker semantics, verify image/runtime versions and hardware requirements,
and compare the rendered/deployed configuration with evaluated inputs. Exercise
real aggregate and P/D workloads and expose status and measurement correlation
before setting `execution_supported` to true.
