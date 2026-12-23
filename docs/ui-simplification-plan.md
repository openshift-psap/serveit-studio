# ServeIt Studio — Simplified Wizard & Test Plan Preview

Implementation plan for the UI overhaul discussed across the ConfigIQ workstream.
Tracking branch: `ui-simplification` (branched from `configiq-consolidation`, commit
`5d20c98`; base for the MR back into `configiq-consolidation`).

## Motivation

The current wizard (7 steps, 12 goal cards) overloads every page and hides the two
things users most need to know *before* they start:

1. **What will actually run** — the test matrix (architectures × TP sizes × PD
   splits) is computed lazily inside the optimizer and never shown before the run.
2. **Whether the workload fits the model** — `max_position_embeddings` is read
   server-side but never surfaced, so users happily configure 30k+30k ISL/OSL on a
   model whose hard context is lower, and the engine crashes at benchmark time.

The Goal page in particular asks the user to pre-judge the outcome
("Maximize throughput" vs "Minimize response time" vs "Most thorough") even though
ServeIt already benchmarks the full matrix and the **Recommendation tab** computes
the global winner for every criterion across all architectures.

## Design principles

- **One obvious path.** Implicit `full_coverage` goal. The Recommendation tab is the
  answer to "which is best for X", not the Goal page.
- **Show the plan before the run.** A live, grouped preview of everything the run
  will execute, recomputed from the actual config.
- **The model teaches the wizard.** Once `config.json` is read at model selection,
  everything downstream (ISL/OSL bounds, `max_model_len`) derives from it.
- **No silent divergence.** UI clamps mirror the server-side planner clamps; the UI
  tells the user when a value was clamped.
- **Never block.** Preview failure or an unexpected config shows "unavailable" —
  Start stays enabled. Backend stays the hard-clamp authority.
- **No framework change.** Flask + Jinja partials + vanilla JS + existing CSS theme.

## Target wizard (8 steps)

| # | Step | Change |
|---|------|--------|
| 1 | Goal | simplified to one pre-selected card + collapsed **Advanced** tab |
| 2 | Infrastructure & Deployment | unchanged content, moved up (scan now runs on step 2) |
| 3 | Model | new "Detected: …" block with max context |
| 4 | **Test Plan** | new page (grouped, expandable preview) |
| 5 | Workload | inputs unchanged; clamped by model max context |
| 6 | Test Configuration | unchanged |
| 7 | EPP & Advanced vLLM | unchanged content, renumbered |
| 8 | Review & Run | goal shows "Full Benchmark"; pointer to the Recommendation tab |

## Detailed changes

### 1. Goal step (slim)

Delete:

- The 9 goal cards (`throughput`, `ttft`, `full_coverage`, `aggregated_only`,
  `pd_only`, `ep_only`, `dpep_only`) and the 3 inline jobs cards
  (`config_gen` / `single_test` / `long_run`).
- The corresponding wizard-side handling in `step1.html`, `config.js`
  (`GOAL_SUMMARY`, `goal-card` handlers, the `isSingle`/`isLongRun`/`isCfgGen`
  card-hiding branches) and the `data-goal` CSS/`arch-card` styling hooks that are
  unused afterwards.

Add:

- **One pre-selected Full Benchmark card** — copy:
  *"We deploy and benchmark every supported architecture — Aggregated, PD and EP.
  The Recommendation tab in your report shows which wins for throughput, latency
  and cost."*
- Collapsed **Advanced** accordion containing exactly three job cards, restyled as
  a single compact accordion section:
  - **Generate configs** (`config_gen`) — scans the cluster and renders every
    deployable configuration; nothing is deployed or benchmarked.
  - **Single test** (`single_test`) — one exact architecture, TP and pod count.
  - **Soak test** (`long_run`) — one deployment, N cycles, never restarted.
- Selecting a job sets `config.goal` as before; flow morphs (steps hidden per job
  type, as today).

`config.goal` keeps the value `full_coverage` for the default path (already what
the resume logic and report key on). Backend strategy dispatch is untouched.

### 2. Test Plan preview (new page + backend enumerator)

#### Backend: `core/test_plan_preview.py` (new module)

Isolated from the live execution path; reuses sizing code read-only.

| Preview function | Source of truth |
|---|---|
| `tp_calibration_stage()` | constants `DECODER_…` in `tp_calibration.py` (decode 180s / prefill 90s) |
| `valid_tp_options()` | `pipeline._get_valid_tp_options()` (VRAM min-TP, RDMA/multi-node gates, cluster `get_tp_options()`) |
| `tp_pairs()` | `pd_search._select_tp_pairs()` (top-N by TPSG) |
| `feasible_splits()` | `pd_search._calculate_feasible_splits()` / `_smart_pd_search` splits |
| `agg_configs()` | `pd_search._search_aggregated_configs()` incl. MPS/PP via `pp_supported_models.yaml` |
| `ep_grid()` | MoE check + `dpep_search` / EP enumeration in `optimization_strategies.py` |
| extras stage | `epp_benchmark`, `lora_sweep_enabled`, `latency_*`, `concurrency_sweep_*`, `cache_sweep_*` from cfg × `test_duration` |

Returns:

```jsonc
{
  "stages": [
    {"name": "TP calibration (decode)", "kind": "calibration",
     "exactness": "exact", "items": [...], "est_duration_s": 720},
    {"name": "Aggregated search", "kind": "aggregated", "exactness": "exact", ...},
    {"name": "PD search", "kind": "pd", "exactness": "estimate", ...},
    {"name": "EP search", "kind": "ep", "exactness": "estimate", ...},
    {"name": "EPP sweep", "kind": "epp", "exactness": "estimate", ...}   // iff epp_benchmark
  ],
  "totals": {"tests": 23, "est_duration_s": 18420, "est_gpu_hours": 9.2}
}
```

Constraints:

- **Read-only.** Never mutates cluster state; no deployments, no PVCs, no DB writes.
- **Fail-soft.** Any exception → `{"stages": null, "error": "preview unavailable"}`;
  the UI shows "unavailable" and Start remains enabled.
- **Cacheable.** Server keeps a short-lived cache keyed by hash of the preview-
  relevant config subset; repeated calls are cheap.
- Socket event: `preview_test_plan` (args: current wizard config) returning the
  payload. REST fallback not required for v1.

Unit tests (`tests/test_test_plan_preview.py`): synthetic cluster fixtures cover
TP-option filtering (VRAM/RDMA/multi-node), aggregated counts, PD pair/split
counts, MoE vs non-MoE EP enumeration, no-RDMA → aggregated-only, config-driven
extras toggles.

#### Frontend: Test Plan page

- Grouped, collapsible stages:
  `TP calibration → Aggregated search → PD search → EP search → EPP/optional sweeps → 3-way compare`
- Per-test row: `agg-tp2 · aggregated · 2×H200`, `pd-tp4/8 p/d · split ×N · replicas=2`,
  `ep-tp1×16`, with per-stage subtotal.
- Totals panel: test count, estimated benchmark time, estimated GPU-time
  (sum × per-GPU share).
- Banner: **"Estimates — PD split counts adapt after calibration"**.
- Recompute triggers (debounced ~500 ms): model selection, ISL/OSL/prefix/turns
  edits, `test_duration` change, node re-scan, advanced-vLLM changes that affect
  sizing (MoE, EP). Server-side cache absorbs repeated calls.
- Jobs morph:
  - `single_test` → 1 item (the exact TP/arch from the single_test fields)
  - `long_run` → 1 deployment × `long_run_cycles`
  - `config_gen` → manifests-only stage list (no benchmark rows) — preview shows
    exactly what would render, no deploy/benchmark stages

### 3. Model step: detection + clamping

- New socket response/event `model_info` (or piggy-back on existing model-select
  ack) returning `{architecture, max_position_embeddings, max_position_embeddings_known}`.
  The optimizer already loads this via `core/model_config.py:load_for_optimizer` at
  optimizer init; expose the same helper at model-selection time.
- Model page gains a **Detected** block:
  `Model: Qwen/Qwen3-30B-A3B · arch: Qwen3MoeForCausalLM · Max context: 131,072 tokens`
- `max_model_len` default = `min(model_max, stored_default)`; displayed (editable
  in Advanced vLLM).
- Workload page: ISL/OSL/stdev/`isl_max`/`osl_max` get dynamic `max=` derived from
  `model_max`; banner **"Clamped to 131,071 tokens — model max"** when any input
  exceeds it. Values are hard-clamped in `saveConfig()` and restored clamped on
  `updateUIFromConfig`.
- Server-side planner clamp (`test_planner.py`) stays as the hard authority; UI
  and server now agree.
- Hard ceiling honored on multi-turn paths (`max_model_len - osl - 1`, as in
  `test_planner.py`).

### 4. Wizard numbering & plumbing

Files touched:

- `web/templates/index.html` — includes reordered (`step1…step8`), sidebar
  indicators 1–8, labels/sublabels updated (`Goal / Infrastructure & Deployment /
  Model / Test Plan / Workload / Test Configuration / EPP & Advanced / Review`).
- `web/templates/partials/*` — `step3.html` moved? No: renumbering handled by
  include order + `id="stepN-section"` renames; `step5.html` (dead duplicate) deleted.
- `web/static/js/modules/navigation.js` — `goToStep()`, sublabel restore,
  `updateUIFromConfig` step visibility per goal, breadcrumb text.
- `web/static/js/modules/wizard.js` — step list, `isStepVisible` for jobs
  (`config_gen`, `long_run`, `single_test`).
- `web/static/js/modules/resume.js` — backwards compat: in-flight runs
  (`goal=full_coverage`) map old→new step indices; legacy `step6-running` screens
  still render; resume of legacy step ordering lands on new numbering.
- `web/static/js/modules/config.js` — summary restore (step 8), clamp helpers,
  `updateGoalSummary` replacement (static copy), removal of dead goal branches.
- `web/static/js/modules/charts.js` — `gColors`/`gIcons` keep keys (backend stores
  `full_coverage`); labels unchanged.
- `web/templates/partials/step7.html` — summary shows "Goal: Full Benchmark
  (Aggregated + PD + EP)"; static "what happens" copy updated to full-coverage
  language; Advanced jobs cards removed (they live on the Goal page).
- `web/templates/partials/step2.html` — gains the Detected block; ISL inputs read
  the same config keys as today.

Example test flow any new user can follow:

```
Goal → Full Benchmark (pre-selected)
→ Infrastructure & Deployment (scan auto-runs, pick llm-d version + storage)
→ Model (choose model, download; "Detected: max context 131,072 tokens")
→ Test Plan (preview: 3 stages, 19 tests, ~4.6 h est.)
→ Workload (isl/osl pre-clamped)
→ Test Configuration (duration, soak, sweeps)
→ EPP & Advanced vLLM
→ Review & Run
```

### 5. Recommendation tab copy

No logic changes. `web/static/report/tabs/recommendation.js` copy:

- Header summary: *"ServeIt tested every supported architecture — this tab shows
  the winner per criterion."*
- `selTypes[].desc` stay as-is (already global-best across architectures).
- Optionally add a small "score weighting" note in the footer: balanced = best
  TTFT/throughput ratio; efficient = best throughput per GPU.

### 6. Housekeeping

Delete `partials/step5.html` (dead duplicate). Remove `arch-card`/`goal-card`/
`job-card` CSS only if unused; otherwise keep. `docs/serveit-run SKILL.md`
(AI-assistance) updated to the new wizard steps.

## Backward compatibility

- `config.goal = 'full_coverage'` is already what the report keys on; in-flight
  resume flows keep working.
- `resume.js` maps legacy step indices → new indices for in-flight runs.
- Old localStorage config blobs restore clamped ISL/OSL (server-side planner stays
  the hard authority; UI agrees with it now).
- Backend API (`/api/*`, recipe executor) untouched; `recipe_request.py` still
  defaults `goal` to `full_coverage` implicitly via strategies — no change needed.

## Testing & verification

- `pytest tests` green; `ruff check` on changed Python.
- `tests/test_test_plan_preview.py` (new) covers enumerator correctness on
  synthetic cluster fixtures: TP filter, aggregated count, PD pair/split counts,
  MoE vs non-MoE, no-RDMA → aggregated-only, config-driven extra stages.
- JS: existing `test_js_lint.py` passes; manual smoke in the live instance:
  fresh wizard walkthrough with GLM-class MoE and Qwen3-32B-class dense models,
  verify preview numbers and clamps.
- `resume.js` mapping: manually resume one legacy parked run (run #484) after the
  change lands to confirm no progress-UI regression.
- Report rendering unchanged; verify recommendation tab still loads with fixture.

## Risks & mitigations

- **PD count is genuinely adaptive.** Estimate label is mandatory; do not imply
  exactness. v2 may flip rows exact as calibration lands (not in scope).
- **Preview ≠ deployment for chosen config.** It answers "what would run", not
  "what is safe to run". Feasibility stays with the planner + engine-options gate.
- **Recompute storms.** Debounce + server-side cache keyed by config hash;
  preview error must not block Start.
- **Step renumbering breaks stale browser sessions.** Mitigate via `resume.js`
  index map and clamped restore; stale UI sublabel heals on next load.
- **Model without `max_position_embeddings` or with `rope_scaling` variants.**
  Treat unknowns as "no clamp", never hard-fail the wizard; show
  "max context: unknown — clamp disabled".
- **In-flight runs (e.g. #484).** Untouched; keep `goal=full_coverage`; resume
  path unaffected by UI numbering changes.

## Sequencing & effort

| Slice | Contents | Effort |
|---|---|---|
| 1 | `test_plan_preview.py` + socket event + cache + unit tests | ~6–8 h |
| 2 | Model-info endpoint + ISL/OSL/Detected UI + clamps | ~4 h |
| 3 | Test Plan page + recompute + wizard renumbering + indicators + dead-code removal | ~5 h |
| 4 | Goal page cards removal + Advanced accordion + Review summary + recommendation copy | ~3 h |
| 5 | resume.js compat + docs + full suite/ruff/JS-lint gate + instance smoke | ~2 h |

Definition of done: all unit tests green, `ruff` clean, JS lint clean, fresh
wizard walkthrough in the live instance with at least one MoE and one dense model,
run #484 resumable with no progress regression, MR into `configiq-consolidation`
with all slices as separate commits.

## Decisions log

| Decision | Choice | Rationale |
|---|---|---|
| Goal set | Full Benchmark (default, implicit) + Advanced accordion (`config_gen`, `single_test`, `long_run`) | report already answers "which is best" |
| Objective | `full_coverage` everywhere | report/resume keys on it; zero backend churn |
| Preview exactness | Stage estimates labeled; PD adaptive | PD split counts adapt post-calibration |
| Preview failure mode | "Unavailable", never blocks Start | user never stuck |
| Clamping | UI clamps + server planner remains authority; user sees "Clamped …" banner | kills max-context crashes |
| Framework | no change (Jinja + vanilla JS + existing CSS) | precedent & velocity |
| Repo/branch | `ui-simplification` off `configiq-consolidation@5d20c98`; one long-lived branch, MR back | single reviewable stream |
| PatternFly | not in scope for this pass | user deferred it explicitly |
