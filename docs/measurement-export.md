# Serving measurement export (draft v1)

The report's **Export measurements** link downloads the selected run from
`GET /api/runs/<run_id>/measurements`. The endpoint requires the normal instance
session. It reads the database and does not alter runs or artifacts. Its
allowlisted output follows `schemas/serving-measurement-v1.schema.json`; this is
a draft integration contract pending review with ConfigIQ's owners.

Each entry describes one current `test_configurations` row and is tagged
`measured` or `simulated`. Simulation rows are excluded by default;
`?include_simulated=true` includes them with their explicit provenance. Failed
tests remain visible with their status and missing metrics. The current table
retains its selected attempt, not necessarily every historical attempt; this
export does not imply a complete attempt history.

Latency values ending in `_ms` are milliseconds; request throughput is
requests/second and token throughput is tokens/second. Requested workload and
engine settings are separate from actual measurements. `effective_config` is
null until deployed engine settings can be established reliably; hardware is
also unknown because stored hardware scans are not linked to specific runs.
The serving image, EPP config digest and plugins, when present, come from captured deployed
data; the raw configuration is not exported. Stop conditions distinguish the
configured duration from actual duration and trace exhaustion.

The bundle excludes raw prompts, logs, manifests, node names and credentials.
Model names, image references, run and row IDs and measurement values are still
potentially sensitive; review them before sharing. Missing data is null, not an
invented value. The export is not automatically ingested into public datasets
or a classifier, and records should not be treated as comparable solely because
they appear in the same bundle.
