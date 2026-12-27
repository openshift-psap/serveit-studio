# UI review comments — `ui-simplification`

Running log of requested UI changes from review. Apply in a batch when the review pass is done.

## 1. "Full Benchmark" card copy (Goal step)

**Current text** (`web/templates/partials/step1.html`):

> **Full Benchmark**
> Deploy and benchmark Aggregated, PD and Expert Parallel configurations, plus the PD/EP split search and EPP tuning. The Recommendation tab in the report then tells you which winner — by throughput, TTFT, ITL and cost — fits your workload.

**Requested change:** Reword the card. It should explain that this is a **full configuration sweep** and say what that actually covers — all architecture types and what happens across the sweep — instead of the vague "Full Benchmark" label and one-line description.

**Intent of the rewording:**
- Say "full configuration sweep" (or equivalent) in the headline/body so users understand the scope.
- Enumerate the coverage: every supported architecture (Aggregated, PD — prefill/decode disaggregation, EP — Expert Parallel for MoE), all valid tensor-parallel values, the PD split search, the EP search (MoE), EPP routing-weight tuning, and concurrency calibration.
- Explain the end result: the run produces a full matrix of results and the Recommendation tab names the winner per criterion (throughput, TTFT, ITL, cost) for your workload.
- Drop "Full Benchmark" as the bare name, or keep it only as a tag, not as the explanation.

**Draft replacement copy (to refine):**

> **Full configuration sweep**
> Every supported architecture gets tested, end to end: Aggregated (single engine), PD — prefill/decode disaggregation with a split search across TP combinations — and Expert Parallel for MoE models. The sweep also covers every valid tensor-parallel value, EPP routing-weight tuning, and concurrency calibration at full load. The result is a complete performance matrix for this model + workload, and the Recommendation tab in the report tells you which configuration wins on throughput, TTFT, ITL and cost — so you pick with data instead of guesses.

**Status:** FIXED in ae00271 — Full configuration sweep copy; BLIS Simulation card on Goal page (no-GPU run); fabric selector only when scan has no fabric data or manual cluster is chosen; manual cluster description inputs (nodes / GPUs per node / GPU model / host RAM / fabric) that let BLIS run without any cluster scan; run description moved to Goal; more workload presets; everything else collapsed under Advanced settings.

## 2. "Could not reach the model config" banner on Model step

**Where:** Step 3 — Model.

**What I see:** On reaching the Model step, the banner shows immediately:

> ⚠ Could not reach the model config (network error) — previously saved limits still apply if any.

**Requested change:** Not sure why this appears. It should not show spuriously on step entry — the user hasn't done anything yet. Figure out why the fetch fails on load, and either fix the underlying connectivity (e.g. instance can't reach huggingface.co / model config endpoint) or make the banner accurate about *why* it failed and *what* still applies (which model, which limits, whether anything is clamped).

**Notes / suspicion:** Likely the model-info fetch fails for every model from this instance (no outbound internet from the cluster?) or for the currently restored model specifically. Run a connectivity check against the model-info endpoint from the instance and report the actual error before changing UI copy. If the model is already downloaded on the model-cache PVC, the config.json should be read from local storage instead of the network.

**Status:** recorded, not yet investigated/fixed.

## 3. BLIS simulation toggle belongs on the Goal page

**Where now:** Step 3 — Model, "Run in BLIS Simulation" card (toggle + fabric selector + copy).

**Requested change:** Move BLIS simulation to the **Goal** page. A user should be able to choose "just run a simulation" as a goal from the start, without going through Model/Workload to discover it. The Goal page should offer it alongside the benchmark goals (Full configuration sweep / Advanced jobs), as a first-class choice: simulation of the benchmark without GPU deployments.

**Status:** FIXED in ae00271 — Full configuration sweep copy; BLIS Simulation card on Goal page (no-GPU run); fabric selector only when scan has no fabric data or manual cluster is chosen; manual cluster description inputs (nodes / GPUs per node / GPU model / host RAM / fabric) that let BLIS run without any cluster scan; run description moved to Goal; more workload presets; everything else collapsed under Advanced settings.

## 4. BLIS fabric selector only when needed

**Where now:** Step 3 — Model, "BLIS inter-node fabric" dropdown (Auto-detect + explicit fabrics).

**Requested change:** We already auto-scan the fabric/network. Only show this selector when:
- the scan does not have fabric data (user didn't pick a scanned cluster, or fabric couldn't be determined), **or**
- the user chose simulation as a goal and the fabric must be specified manually (there is no real cluster to scan).

Everywhere else it's noise.

**Status:** FIXED in ae00271 — Full configuration sweep copy; BLIS Simulation card on Goal page (no-GPU run); fabric selector only when scan has no fabric data or manual cluster is chosen; manual cluster description inputs (nodes / GPUs per node / GPU model / host RAM / fabric) that let BLIS run without any cluster scan; run description moved to Goal; more workload presets; everything else collapsed under Advanced settings.

## 5. Simulation without a workload pod

**Requested change:** If the user chooses simulation as a goal, they should be able to run the simulation **without the actual workload pod** by describing the cluster themselves: number of GPU nodes, GPU count/type per node, interconnect/fabric (e.g. RoCE 200G/400G, IB), memory, etc. — the inputs the scan would otherwise provide. This is the only way to get simulation results on clusters you don't have access to, or before provisioning.

**Status:** FIXED in ae00271 — Full configuration sweep copy; BLIS Simulation card on Goal page (no-GPU run); fabric selector only when scan has no fabric data or manual cluster is chosen; manual cluster description inputs (nodes / GPUs per node / GPU model / host RAM / fabric) that let BLIS run without any cluster scan; run description moved to Goal; more workload presets; everything else collapsed under Advanced settings.

## 6. Test Plan preview page broken

**Where:** Step 4 — Test Plan.

**What I see (page renders but is dead):**
> Test Plan Preview
> ServeIt will deploy and benchmark every supported architecture — Aggregated, PD and EP. This is the full matrix for this model on this cluster. Counts marked (estimate) adapt after TP calibration; the rest are exact.
>
> Preview unavailable (the server could not compute the plan). Start is unaffected.
>
> – tests | – est. time | – GPU·hours | – TP options

**Requested change:** Fix it. The preview should compute the full plan (tests, est. time, GPU·hours, TP options, grouped stages, collapsible sections), not render the fail-soft "Preview unavailable" state.

**Also:** Nothing on the page is clickable or collapsible in this state (expand/collapse for each stage/group does not respond) — check whether that's the same failure or a separate rendering bug.

**Status:** FIXED — root cause was `TtlCache._data = {}` (plain dict, no `move_to_end`); the preview/model-info endpoint 500s on every call. Fixed in 1d1815f (OrderedDict + LRU/TTL test); deployed.

## 7. Workload page: more presets, hide the rest under Advanced settings

**Where:** Step 5 — Workload.

**What I see:**
- A small "🎯 Workload Presets" row (Quick Chat, Code Assistant, RAG / Doc QA, Multi-turn Chat, Agentic Light/Full, Batch / Pipeline, Import from Seed)
- Everything else on the page is shown flat: Workload Type toggle, Synthetic Workload config, global variation fields, per-workload cards (W1-big-prefix / W2-mid-cached / W3-tiny), "+ Add another workload", Real Text Corpus, Prefix Cache Simulation (hit ratio, unique prefixes, structured prefix prompts, cache mode selector)

**Requested change:**
- Add a bunch more presets to "🎯 Workload Presets".
- Hide everything else (all the fine-grained workload configuration — workload type, variation, ranges, corpus, prefix-cache simulation, etc.) behind an **Advanced settings** section, collapsed by default.
- Presets stay one-click, help text stays; advanced still fully editable on expand.

**Status:** FIXED in ae00271 — Full configuration sweep copy; BLIS Simulation card on Goal page (no-GPU run); fabric selector only when scan has no fabric data or manual cluster is chosen; manual cluster description inputs (nodes / GPUs per node / GPU model / host RAM / fabric) that let BLIS run without any cluster scan; run description moved to Goal; more workload presets; everything else collapsed under Advanced settings.

## 9. Test Plan Preview: estimates must be simulation-scale for BLIS

**Where:** Step 4 — Test Plan (BLIS runs).

**What I see:**
> Estimate — PD split counts adapt after calibration resolves the optimal TP pairs.
> 33 tests | 6h 12m est. time | 71.7 GPU·hours | [1, 2, 4, 8] TP options

**Requested change:** These estimates may be correct for real benchmark runs but not for BLIS — BLIS deploys nothing and uses no GPUs; wall time is seconds per simulated config on the server pod.

**Status:** FIXED in b23e764 — BLIS mode now reports per-test ~15–40s (observed 5–25s per simulated config), est. GPU·hours = 0.0, stage details labeled "(simulated)", and model-load contributions zeroed. Real-run estimates unchanged. Committed and pushed; NOT deployed yet.

## 10. Workload selection must catch model-context overflow before launch

**Where:** Step 5 — Workload (and multi-workload editor), any model with a finite max context.

**Observed (run 494):** Launch failed at planner validation — `Workload exceeds model's maximum context length! Requested: 1 turns x ISL=46767 + 0 x OSL=1500 + prefix=0 + overhead=500 = 47267 tokens; Model max: 32768 tokens (Mixtral max_position_embeddings)`. The wizard knew the model cap (32,768) at selection time but let an effective ISL (base + stdev) that large through.

**Root gaps:**
- The model-max clamp clamped `isl` and `isl_stdev` independently (each against `mm - osl - 1`), so `isl + isl_stdev` could reach 2× the model context.
- Workload presets write ISL/OSL/stdev straight into DOM+config without re-applying the clamp at all.
- Extra (multi-workload) rows were never clamped against the model cap.

**Fix (b23e764 follow-up, this commit):**
- `applyModelMaxClamps` now also enforces the joint effective budget mirroring `core/test_planner.py`: `turns × (isl + σ_isl) + (turns−1) × (osl + σ_osl) + prefix + 500 ≤ mm`. Overflow trims stdev first, then ISL, then OSL; banner reports the clamp (or the unfit state when prefix alone exceeds the cap).
- Applying a workload preset now re-applies the model-max clamps.
- Extra (multi-workload) fields clamp against the same effective budget on edit.

**Status:** FIXED (pending deploy — nothing pushed to the instance yet). The launch-time planner error remains as the final guard.

## 11. AgentX workload was missing from the Workload Configuration presets

**Where:** Step 5 — Workload Configuration → 🎯 Workload Presets.

**What I see:** Presets for chat/code/RAG/agentic sessions/etc., but nothing for the AgentX (WekaTrace) trace replay — the only way to run it was Advanced settings → "Use Real Text Corpus" → corpus source → "Agentic Traces (AgentX / WekaTrace)", reachable but effectively hidden.

**Fix (this commit):** New one-click preset **🪃 AgentX (Trace Replay)**:
- Enables "Use Real Text Corpus", sets corpus source to `wekatrace`, flips the UI switches/note to match, and opens Advanced settings so the applied state is visible.
- The trace itself carries ISL growth, turn order, session timing and hash-block cache sharing — synthetic ISL/OSL/turns are ignored (noted in the preset description and in the `dataset_source_mode` note).
- Non-AgentX presets now clear stale corpus mode (presets are hermetic — Quick Chat after AgentX won't silently stay in trace replay).

**Status:** FIXED (pending deploy — nothing pushed to the instance yet).

## 12. Presets were toy-scale; restructure into groups, add realistic configs

**Where:** Step 5 — Workload Configuration → 🎯 Workload Presets.

**What I see:** Presets like Quick Chat 500/200 and RAG 4K/500 — too small to represent production workloads. Asked for data-grounded research (AgentX corpus stats + published traces), an updated deck, new presets, and grouping.

**Data used:**
- AgentX/WekaTrace corpus (in the workload image, 393 sessions / ~99K leaf requests): ISL p10=33K, p25=65K, p50=142K, p75=310K, p90=550K (cumulative conversation); OSL p50=444, p90=2.7K, p99=9.3K — real agentic coding is far beyond any synthetic preset; AgentX (trace replay) is the only honest representation.
- BurstGPT (Azure OpenAI, 10.31M traces): conversation = Zipf prompt lengths, median 2 requests/conversation; API = bursty, machine-paced — motivates the new "🌐 API (Automated)" preset.
- SemiAnalysis InferenceX / Nemotron agentic guidance: keep Agentic (Light/Full), raise first-turn context sizes.

**Changes (this commit):**
- Presets card broken into 4 groups: 💬 Chat & Copilots / 📚 Knowledge & Documents / 💻 Code & Agentic / 🏢 Enterprise Scale.
- 20 presets (was 16): new = 👥 Customer Support, 📝 Summarization (20K/2.5K), 📚 Long Doc QA (64K), 🌐 API (Automated, 500 users).
- Updated to production-representative sizes: Quick Chat 1.5K/300; RAG 12K/1.2K; Code Assistant 6K/1.5K; Code Completion 2.5K/150 @ 150 users; Multi-turn Chat 1.5K/600 × 8 turns; SaaS 2K/500; Batch 8K/2K; Batch Offline 4K/1K; Long Context 90K/2K; Agentic Coding 8K/1.5K + 64K first prompt; Agentic Output 425→800.

**Status:** FIXED (pending deploy).

## 13. Deep Research: multi-agent research with parallel agent lanes

**Where:** Step 5 — Workload Configuration → 🎯 Workload Presets → new group 🔬 Research & Multi-Agent.

**Requested change:** Presets for research-type workloads with multiple agents working in parallel, not just the single-shape deck.

**Design (data + schema constraints):**
- Per-workload `turns` do not exist in the schema — turns is global and shared by every lane, and every lane accumulates history. So the preset sizes the conversation for a 128K+ context model (orchestrator ~70K final turn; synthesizer ~110K) and documents that smaller models get clamped with a banner.
- The "parallel agents" are seeded into the existing parallel-workload mode: globals = lead orchestrator (2K/800 per turn, ~16K first-turn context, 20 turns, 8s tool delay, 4 concurrent), plus lanes: researcher-1, researcher-2 (2K/600, 3 concurrent each), synthesizer (3K/2.5K, 1 concurrent).
- Applying a non-multi-agent preset clears seeded lanes (hermetic, same as corpus mode).
- Lanes are clamped against the model context on seed and on edit (`clampExtraWorkload`).

**Status:** FIXED (pending deploy). Honesty note: this is a synthetic approximation of fan-out research; the honest deep-research benchmark remains AgentX (Trace Replay).

## 14. Preset deck: review + expand to 30+, grounded in public data

**Where:** Step 5 — Workload Configuration → 🎯 Workload Presets.

**Requested change:** Search online for more workload examples, review all existing presets, and bring the deck to ≥30.

**Research used:**
- AgentX/WekaTrace corpus (in-image, measured): ISL p50 ~142K cumulative; OSL p50 444 — basis for the Agentic presets and why synthetic presets cap at realistic per-turn sizes.
- BurstGPT (Azure OpenAI, 10.31M traces): conversation requests are Zipf-short (median 2 requests/conversation), API traffic is bursty machine pace — basis for chat/multiturn sizes and the "🌐 API (Automated)" preset (now with isl_min=50 to keep the Zipf tail positive).
- LMSYS-Chat-1M card: avg prompt 69.5 / avg response 214.5 / ~2 turns — arena-scale chat, much smaller than enterprise deployments with system prompts.
- SemiAnalysis InferenceX/Nemotron guidance for agentic presets (16K–160K first-turn contexts).

**Changes (this commit):**
- 34 presets in 7 groups (was 21 in 5): new group 🏗️ Domain & Industry (⚖️ Legal Contract Review 30K/1.5K, 🏥 Medical Scribe 5K/800, 💰 Financial Analysis 15K/1.2K, 🪪 Compliance & Audit 25K/2K, 🚨 Fraud Decisioning 8K/600) and 🛠️ Engineering & Data (📊 BI/SQL Assistant 3K/1.2K, 🧪 Synthetic Data Gen 1.5K/2K, 🔤 Translation 2.5K/2.5K).
- New elsewhere: 🧑‍🎓 Tutoring (10-turn), 🛠️ Code Review (10K/2.5K), 🐛 Bug Triage (15K/1.5K), 📧 Email Triage (1.5K/250), 🎯 Sales Copilot (6K/800).
- Existing presets reviewed and kept at production-representative sizes from the previous iteration; 🌐 API (Automated) got `isl_min=50` so the Zipf tail cannot go negative.

**Status:** FIXED (pending deploy).

## 15. Presets felt like one undifferentiated block of 34 buttons

**Where:** Step 5 — Workload Configuration → 🎯 Workload Presets.

**Requested change:** They shouldn't all live inside the same card.

**Fix:** Each of the 7 groups is now its own collapsible panel (native `<details class="preset-group">`, no JS): header row with group name + preset count, collapsed by default except 💬 Chat & Copilots. The single indigo presets card remains as the container — the 34 buttons are now hidden behind one-line headers.

**Status:** FIXED (pending deploy).

## 16. All preset groups should start collapsed

**Where:** Step 5 — Workload Configuration → 🎯 Workload Presets.

**Requested change:** Chat & Copilots (and every other group) should start collapsed.

**Fix:** Removed the `open` attribute from the Chat & Copilots panel; all 7 groups now start collapsed.

**Status:** FIXED (pending deploy).

## 2 (update). "Could not reach the model config" banner on Model step — investigated

**Connectivity check (from the live instance):** `huggingface.co` IS reachable (HTTP 307 → 200 on config.json, 0.0–0.2s for Mixtral-8x7B-w4a16 and Qwen3-30B-A3B-FP8, even without HF_TOKEN — public repos). The optimizer's launch path (`load_for_optimizer`) succeeds for the same models. So the banner is **not** an egress problem.

**Real causes:**
- `/api/model-info` collapsed every failure into one "network error" banner (gated repos, 404s, transient hiccups, or the pod mid-restart when the page fetched).
- No retry: one failed fetch on page load showed the warning until the next interaction.

**Fixes:**
- Client: one retry after 2.5s before declaring transient failure; banner now states exact reason from the server (e.g. `GatedRepoError`), says limits fall back to the last saved values for the model (or "not clamped for this session" when nothing is saved).
- Server: `/api/model-info` returns `reason: <ExceptionType>` with known:false.
- The fetch is the same token+SAR path as launch; banner copy no longer claims a connectivity failure that doesn't exist.

**Still open / explicitly descoped:** reading `config.json` from the model-cache PVC on the interactive path. `read_config_from_pvc` spawns a reader pod and waits up to 180s — far too heavy for a page-load check. The run-time optimizer already falls back to the PVC via `load_for_optimizer`. Noted for a future PR if the instance ever lands without HF egress.

**Status:** FIXED (pending deploy).

## 17. Review P2s (round 3) — fixed

**Standards P2s:**
- BLIS state now in the client preview cache key (`preview-plan.js _computeKey()`); toggles to BLIS re-render the preview instead of leaving stale real-run numbers.
- Preview refresh triggers that never fired `input`/`change` are covered: document-level `change` listener (500ms debounce + key-compare), plus explicit `refreshTestPlanPreview()` calls in the four inline switch handlers (skip-TP16, asymmetric-TP, LoRA, latency SLA), `setPdSearchMode`, `setTpPairTopN`, and `updateBlisBlockVisibility` (all BLIS toggles).
- Duplicate IDs across the single-/multi-turn blocks are fixed: MT prefix-cache buttons renamed to `pcm-*-mt` (styling handles both), MT structured-prefix controls renamed to `*-mt`; restore code applies to both blocks.
- Duplicate `blis-cluster-nodes` (step1 + step6): step6 fleet knob renamed to `blis-simulated-nodes`; restore writes both.

**Spec P2s:**
- BLIS copy added where it was missing: Step 4 now has a BLIS description (simulated, no deploys, 0 GPU·hours) toggled in `updateBlisBlockVisibility`; Step 8 shows a "BLIS simulation — nothing is deployed" banner before the phases.
- est_gpu_hours no longer undercounts PD splits: PD pair items are charged the pair's TP footprint (ptp+dtp per split) and EP items carry their full pod footprint (prefill_tp×pods + decode_tp×pods); soak tests price the single-test deployment spec (TP×replicas / PD pod counts), not 1 GPU; soak cycle duration uses test_duration.
- "3-way compare (Aggregated vs PD vs EP)" is appended only when the plan actually contains all three stage kinds (was: ≥3 stages counted calibration, so dense/EP-less plans got a bogus 3-way compare).

**Status:** FIXED (pending deploy).

## 18. Infrastructure page auto-scanned on every visit; hard refresh forced re-scan

**Where:** Step 2 — Infrastructure & Deployment.

**Requested change:** Never auto-trigger the cluster scan on page entry/refresh; only when the user explicitly clicks "Run cluster scan". The scan result must be cached so a hard page refresh doesn't re-run it.

**Root cause:** the wizard already persisted `config.cluster_resources` (server + localStorage), but the restore path never re-rendered the scan UI and `updateUIFromConfig` gated "resources visible?" on DOM state that restore never set — so every page load fell through to the auto-scan branch. Two other hidden auto-scan paths existed too (launcher preset vanished, saved scan missing storage classes).

**Fix:**
- The big live-scan handler is now shared: `window.renderClusterResources(data)` renders the full scan UI (network selection cards, NAD/SR-IOV/DRA sections, hardware table, storage dropdown, GPU limit, node selection, re-scan button). The `cluster_scan_result` socket event calls it; `restoreClusterResources()` (page-load path) calls the same renderer against the cached scan — no duplication, no drift.
- Step 2 entry logic no longer scans: with a cached scan present it re-enables Continue and hides the CTA; without one it shows an explicit "🔍 Run cluster scan" empty state with Continue disabled until the scan completes.
- The two hidden auto-scan emissions were removed (preset vanished → standalone selection renders + note to click Re-scan; storage-missing → note only).
- The scan result now carries `scanned_at` (server timestamp); the Re-scan Hardware button title shows "Last scanned: …".
- BLIS mode skips Step 2 entirely, unchanged.

**Status:** FIXED (pending deploy).

## 19. Infrastructure step must not be skipped just because BLIS is selected

**Where:** Step 1 (BLIS goal card) + Step 2 (Infrastructure & Deployment).

**Requested change:** Only skip the Infrastructure step when the user enables "🔬 Simulation inputs" (manual simulated cluster) — not merely by selecting the BLIS goal. The manual control should be a standard UI toggle switch, not a bare checkbox.

**Changes (this commit):**
- Step-2 go-to skip now requires `use_blis && blis_manual` (was `use_blis`); sidebar indicator and Goal Continue label follow the same condition ("Continue to Model →" only when the step is actually skipped).
- The bare `blis-manual` checkbox is now the standard hidden-checkbox + switch-toggle pattern used across the UI; `updateBlisBlockVisibility()` syncs the switch visual state on restore.
- In BLIS mode the irrelevant deployment cards are hidden (📦 Container Images, 💾 Storage Configuration — they were only ever hidden by the wholesale step skip, their "hidden in BLIS mode" comments were stale): BLIS auto mode now shows only scan/network/GPU allocation on Step 2. Images and storage stay hidden in all BLIS modes; nothing about real runs changes.
- BLIS manual mode: no scan required at all (skip preserved). BLIS auto mode: user runs the explicit cluster scan like everyone else; topology (GPUs, fabric) comes from it.

**Status:** FIXED (pending deploy).

## 20. Remove the read-only "Fabric (auto-detected from scan)" row

**Where:** Step 1 — BLIS Simulation inputs card.

**Requested change:** Remove it — it's information the user can't act on (fabric derives silently from the scan at run start); users not relying on auto-scan enter it manually anyway.

**Status:** FIXED (pending deploy) — read-only row removed; editable dropdown remains for manual entry and when the scan can't resolve a fabric (heterogeneous/unknown NICs).

## 21. BLIS → "Continue to Infrastructure →" landed on an empty page

**Where:** Step 2 — Infrastructure & Deployment.

**What I see:** Page header + description + a "Continue to Model →" button — nothing else (no scan CTA, no resources, no storage).

**Root cause:** the page-load path only called `restoreClusterResources()` when `currentStep >= 4` (stale wizard-era condition), so a user arriving at Step 2 from Step 1 with a cached scan got: images/storage cards hidden by BLIS mode, all other scan sections still `display:none` (never rendered), CTA hidden because the gate saw `config.cluster_resources` and assumed the UI was already built — entirely empty page.

**Fix:**
- Cached scan now renders on every restore regardless of step (`currentStep >= 4` gate removed).
- The Step 2 entry logic re-renders from cache via `renderClusterResources()` on every visit instead of only toggling buttons.

**Status:** FIXED (pending deploy).

## 22. Test Configuration: the advanced sections should live under "Advanced settings"

**Where:** Step 6 — Test Configuration.

**What I see:** GPU Split Combinations, P/D Pod Balance, LoRA Adapters, Response Time Guarantee, Calibrated Load Testing, Cache Hit Sweep, Pod Profiling and Advanced vLLM Settings all shown as top-level cards, making the page overwhelming for the common case.

**Requested change:** Collapse all of them under one "Advanced settings" section (same pattern as Step 5's Advanced settings).

**Fix:** The eight sections now live inside one `<details id="testconfig-advanced">` (native collapse, no JS) — "⚙️ Advanced settings — sweep breadth, LoRA, latency SLA, calibrated load, sweeps, profiling & engine overrides". Benchmark Settings stays top-level; Continue button remains outside the wrapper.

**Status:** FIXED (pending deploy).

## 23. Reused-deployment rows look like missing data in Deploy Timing / Cache Hit charts

**Where:** Report → Recommendation tab → "Prefix Cache Hit Rate per Configuration" chart; Report → Deploy Timing tab → "Deployment Timing" chart.

**What I see:** Many configurations with zero-height bars — Deploy Timing shows 12 of 24 tests at 0s (prefill trials re-use the decode deployment; EPP variants re-use the tuned winner deployment) and the cache-hit chart shows most configs at 0% (this run configured `prefix_cache_hit_pct=0`). The bars read as "these tests never ran".

**Fixes (this commit):**
- Deploy Timing chart: zero/reused rows omitted from the chart (footnote explains reused deployments); the table below keeps all rows labeled "reused".
- Prefix Cache Hit Rate chart: only configs with hits > 0 are plotted; when the whole run measured 0%, the chart is replaced by an explanatory empty state instead of rendering an empty plot. Config table keeps every row.

**Status:** FIXED (pending deploy).

## 24. "What happens when you click Start" showed every possible phase regardless of what's enabled

**Where:** Step 8 — Review & Start Optimization.

**What I see:** All 13 phases listed verbatim, including conditional ones the user never enabled (EPP tuning, latency SLA, concurrency sweep, MTP, cache hit sweep) and the Infrastructure Setup card in BLIS mode where nothing deploys.

**Fix (this commit):**
- Step cards are gated by the feature that actually triggers them: 9 → `epp_benchmark`; 10 → `latency_constraint_enabled`; 11 → `calibrated_load_enabled || inferencex_sweep_enabled`; 12 → `supports_mtp` (stamped on the config from `/api/model-info`, which now returns `num_nextn_predict_layers` + `supports_mtp` mirroring the pipeline's MTP detection); 13 → `cache_sweep_enabled`; 0 → hidden in BLIS mode (nothing is deployed).
- `updateStartStepVisibility()` in config.js applies the gates on restore and whenever model-info refreshes; `restoreConfigSummary()` calls it; model removal clears the MTP stamp.

**Status:** FIXED (pending deploy — intlab currently unreachable).

## 25. MCP-applied run stopped itself ~12 min in; console said "Optimization stopped by user" nobody clicked

**Where:** Review & Run page / full-coverage run launched via instance MCP `apply_recipe` (run #500), decode-tp1 failed "model did not finish loading in time", then retry aborted "stopped before test started".

**What happened:** `/api/recipe/apply` (the MCP path) spawned the run worker greenlet but never stored it in `state['_optimization_greenlet']` — unlike the UI start paths. `_replay_state_to_client()` (runs on every WebSocket connect) therefore fell back to "was there a console_log in the last 2 minutes?" as proof of life. The run went silent for >2 min during cold load/CUDA-graph capture, a browser reconnect concluded the run was dead, and force-stopped it (`optimization_running=False`, DB run marked `stopped`). The run's own `stop_check` then cancelled the in-flight model-load wait — surfacing as "stopped by user" with no user action. The UI also never entered the running state because the in-memory flag alone doesn't drive `/api/status` when `ui_session_state.optimization_running` is 0.

**Fixes:**
- Recipe apply stores the worker greenlet in `_optimization_greenlet` (and clears it + `ui_session_state.optimization_running=0` in `finally`), mirroring the UI path.
- The recipe worker now writes `ui_session_state.optimization_running=1, current_step=8` at start, so the wizard enters the running state (same as UI-started runs); `_replay_state_to_client`'s fast path then keeps it there.
- `_run_greenlet_alive()` log-recency window is status-aware: 10 min for `running` runs (cold loads can be silent), 2 min otherwise (a user-stopped run must not linger as running).
- Tests (`test_run_liveness.py`) still pass; full suite 671 passed.

**Status:** FIXED (needs deploy).

## 26. Manage Runs showed a stale "Priority" column

**Where:** Manage Runs table.

**What I see:** Column header "Priority" with labels from the legacy goal catalog ("Response Time", "Full Benchmark (Aggregated + PD + EP)") — the product now has test types (Full Coverage / BLIS Simulation / Generate Configs / Single Test / Soak Test), not priorities.

**Fix (this commit):**
- Header is now "Type". Rows show the current test type: `BLIS Simulation` when `use_blis` is set (new `use_blis` field from `/api/runs_for_resume`, read from the run's `config_json`), otherwise the shared `GOAL_NAMES` label (Full Coverage / Generate Configs / Single Test / Soak Test; legacy goals keep their historic labels).
- `GOAL_NAMES` updated to the new wording (full_coverage/balanced → "Full Coverage"), shared by the wizard log and Manage Runs.

**Status:** FIXED (pending verification).

## 27. Optimization Report banner said "Deployment Recommendation — Response Time Priority"

**Where:** Optimization Report, top banner (any tab, any run).

**What I see:** The generic banner claimed "Deployment Recommendation" and described a TTFT-focused run regardless of what actually ran. "Deployment Recommendation" only makes sense after the user picks that tab.

**Fix (this commit):**
- The banner is retitled **Full Data Report — \<test type\>** (BLIS Simulation / Full Coverage / …), matching the Manage Runs Type column; the body is a generic description of the report and points to the Deployment Recommendation tab for winners.
- "Deployment Recommendation" wording remains only in the Deployment Recommendation tab, where it belongs.
- `goal_info` rewritten in `core/report_analysis.py`: accurate, generic name+description per goal, new entries for `single_test`/`long_run`/`config_gen`, `balanced` aliased to `full_coverage`, and a neutral fallback for unknown goals (no more "TTFT" mislabeling).

**Status:** FIXED (pending verification).

## 28. Deploy Timing tab shown for BLIS runs

**Where:** Optimization Report — Deploy Timing tab.

**What I see:** BLIS runs never deploy anything, but the tab still appeared with all-zero/"reused" bars.

**Fix (this commit):** the tab is hidden entirely for BLIS runs — `build()` returns `''`, which omits both the subtab button and the pane (live + offline reports). BLIS detection checks `run_config.use_blis` first, then falls back to scanning `all_results[].metrics_json` for `measurement_end_reason == 'blis_simulation'` or `additional_metrics.blis`. Real runs render as before.

**Status:** FIXED (committed; deploy after the in-flight run finishes — re-rolling the pod would kill it).

## 29. Deployment-reuse probe trusted the routing-proxy sidecar, not the engine

**Where:** EPP sweep / deployment reuse health check (`_pods_running` in `core/optimizer/epp_tuning.py`, same pattern in `core/orchestrator/runner.py` Step 1a).

**What I see:** Run 502's PD EPP sweep timed out readiness (stale DRA templates → vLLM crash), then every reuse probe at `/health` port 8000 answered 200 — port 8000 is served by the `routing-proxy` sidecar, which is alive regardless of vLLM's state — so dead deployments were "reused" and every variant 503'd. Deployment-ready wait's fallback curl `/health` hit the same port.

**Fix (this commit):**
- `pod_health.pods_serving()` now reads the vLLM container's own readiness status (`.status.containerStatuses[name=vllm].ready` via one `kubectl get pods -l llm-d.ai/test-id`) — the same signal the deployment-ready wait uses; an all-false/absent row means not serving. No in-pod probing, no port guessing.
- `runner.py` Step 1a reuse path uses the same helper; the startup-wait fallback curl moved from `localhost:8000/health` to `localhost:8200/health` (vLLM's actual endpoint).
- `test_pod_health.py` rewritten for the readiness-status probe.

**Status:** FIXED (committed; deploy pending — run #503 in flight, deploy re-rolls the pod).
