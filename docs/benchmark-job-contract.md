# Benchmark job handoff (draft v1)

This contract prepares a full ConfigIQ benchmark handoff for a ServeIt
instance. It accepts the ConfigIQ `include=engine` section without flattening
its role-specific values or their `evaluated`, `requested`, `backend-default`,
and `not-modeled` sources. The source document is preserved as canonical JSON.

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
- For each role, explicit model length, batch/sequence limits, block size, GPU memory fraction,
  and enabled prefix caching and chunked prefill. Unsupported arguments,
  explicit quantization, and false boolean flags are rejected.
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
