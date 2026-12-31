// config.js — Configuration save/load, wizard UI state restoration

// True while a model download is in-flight or another tab's download may be
// active — the model-selection UI stays locked for exactly these states.
// Every guard in the wizard keys off this one predicate.
window._modelDownloadActive = function() {
    return window._modelDownloadState === 'downloading' || window._modelDownloadState === 'blocked';
};

// The verified-cache reset is needed at every staged-model invalidation site —
// one helper, no drifting copies of the four field resets.
window._clearStagedModel = function() {
    config.model_cache_verified = false;
    config.model_cache_verified_for = null;
    config.model_cache_verified_dest = null;
    config.model_cache_ready = false;
    saveConfig();
};

function saveConfig() {
    // Hard-clamp numeric workload fields against the detected model max (if any)
    if (typeof applyModelMaxClamps === 'function') applyModelMaxClamps();

    // Multi-workload mode: workload-1's card mirrors the global shape fields
    if (config.parallel_workloads && config.parallel_workloads.length) {
        config.parallel_workloads[0] = workload1FromGlobals();
    }
    socket.emit('save_config', {
        config: config,
        current_step: currentStep
    });

    // Also keep in localStorage as fallback (quota may throw in private browsing)
    try {
        var localConfig = Object.assign({}, config);
        delete localConfig.hf_token;
        delete localConfig.kubeconfig;
        delete localConfig.extra_env_vars;
        localStorage.setItem('serveit-config', JSON.stringify(localConfig));
        localStorage.setItem('serveit-step', currentStep.toString());
    } catch (e) {
        if (e && e.name === 'QuotaExceededError') {
            try { localStorage.removeItem('serveit-console'); localStorage.setItem('serveit-config', JSON.stringify(localConfig)); localStorage.setItem('serveit-step', currentStep.toString()); } catch (_e2) {}
        }
    }
}

// The affinity-calibration toggle means different things in a simulation:
// BLIS cannot run the ~90 s live prefill measurement, it can only consume a
// stored calibration (or the analytical estimate).
window.updateCalibrateCopy = function() {
    var el = document.getElementById('epp-calibrate-desc');
    if (!el) return;
    if (config && config.use_blis) {
        el.innerHTML = 'Use the stored affinity calibration for this model / GPU / TP ' +
            '(measured on a real deployment, or derived from a previous simulation) on the ' +
            'prefix-cache-affinity-filter. A simulation cannot run the ~90&nbsp;s live ' +
            'measurement; with this off, the filter uses the analytical estimate.';
    } else {
        el.innerHTML = 'Measure peak prefill throughput (~90s, once per model/GPU/TP) and set ' +
            'workload-aware stickiness parameters on the prefix-cache-affinity-filter. Without this, ' +
            'the filter uses defaults calibrated for Qwen-32B on 2&times;H100.';
    }
};

// Gallery selection + Custom Model knob restore.
//
// The gallery renders asynchronously (fetch /api/models → renderModels), so
// deciding "model not in catalog ⇒ custom" at config-restore time — when zero
// cards exist yet — flipped the knob ON spuriously, dimmed the gallery and
// read as a locked page. The knob therefore defaults OFF and is decided only
// from the loaded catalog: when allModels is populated, decide now; otherwise
// defer until renderModels() re-invokes this via window.__restoreModelSelection.
// renderModels() itself marks the matching card 'selected'.
function restoreModelSelection() {
    if (!config.model) return;
    var catalog = (typeof allModels !== 'undefined' && allModels.length) ? allModels : null;
    var toggle = document.getElementById('custom-model-enabled');
    var inCatalog = catalog ? catalog.some(function (m) { return m.id === config.model; }) : false;

    if (catalog && inCatalog) {
        // Default OFF — nothing custom about a catalogued model. Never leave a
        // stale knob ON (it dead-ends the gallery).
        if (toggle && toggle.checked) {
            toggle.checked = false;
            var body = document.getElementById('custom-model-body');
            if (body) body.style.display = 'none';
            var sw = document.getElementById('custom-model-switch');
            if (sw) { sw.style.background = '#ccc'; sw.querySelector('span').style.transform = 'translateX(0)'; }
        }
        var gs = document.getElementById('model-gallery-section');
        var od = document.getElementById('model-or-divider');
        if (gs) { gs.style.opacity = '1'; gs.style.pointerEvents = 'auto'; }
        if (od) { od.style.opacity = '1'; }
        return;
    }
    if (catalog && !inCatalog && config.use_blis) {
        // BLIS mode: model not in simulator catalog — knob must stay OFF
        // (custom is hidden), but the model is invalid. Keep gallery enabled;
        // wizard.js will clear config.model and block Step 3.
        if (toggle && toggle.checked) {
            toggle.checked = false;
            var body2 = document.getElementById('custom-model-body');
            if (body2) body2.style.display = 'none';
            var sw2 = document.getElementById('custom-model-switch');
            if (sw2) { sw2.style.background = '#ccc'; sw2.querySelector('span').style.transform = 'translateX(0)'; }
        }
        var gs3 = document.getElementById('model-gallery-section');
        var od3 = document.getElementById('model-or-divider');
        if (gs3) { gs3.style.opacity = '1'; gs3.style.pointerEvents = 'auto'; }
        if (od3) { od3.style.opacity = '1'; }
        return;
    }
    if (catalog && !inCatalog && !config.use_blis) {
        // Genuinely custom model — knob ON so the gated input is visible.
        var custom = document.getElementById('custom-model');
        if (!custom) return;
        custom.value = config.model;
        toggle.checked = true;
        document.getElementById('custom-model-body').style.display = 'block';
        var cmSw = document.getElementById('custom-model-switch');
        if (cmSw) { cmSw.style.background = '#0ea5e9'; cmSw.querySelector('span').style.transform = 'translateX(18px)'; }
        var gs2 = document.getElementById('model-gallery-section');
        var od2 = document.getElementById('model-or-divider');
        if (gs2) { gs2.style.opacity = '0.35'; gs2.style.pointerEvents = 'none'; }
        if (od2) { od2.style.opacity = '0.35'; }
        return;
    }
    // Catalog not loaded yet — defer; renderModels() (success path) re-invokes.
    window.__restoreModelSelection = restoreModelSelection;
}

// Update UI from current config state
function updateUIFromConfig() {
    // Legacy Goals (aggregated_only / pd_only / ep_only etc.) were a pre-toggle
    // concept where the Goal itself filtered architectures. The toggles in
    // Test Plan ("What gets tested") are now the source of truth — a knob means
    // "also test this architecture", not "only test this one". Auto-migrate any
    // saved legacy Goal to full_coverage so an enabled PD toggle actually shows
    // up in the plan; the skip_* flags already capture the old intent.
    var legacyGoals = { aggregated_only: 1, pd_only: 1, ep_only: 1, dpep_only: 1, ttft: 1, balanced: 1, throughput: 1 };
    // objective / optimization_goal are aliases that the server prefers over goal.
    // A stale alias (e.g. objective=aggregated_only from a Single Test while
    // goal=full_coverage) makes the plan silently drop PD/EP. Keep them aligned.
    var _legacyGoal = (config.objective && legacyGoals[config.objective]) ? config.objective : (config.goal && legacyGoals[config.goal] ? config.goal : null);
    if (_legacyGoal) {
        console.log('Migrating legacy goal/objective ' + _legacyGoal + ' → full_coverage (toggles now control architectures)');
        if (_legacyGoal === 'aggregated_only') { if (config.skip_pd == null) config.skip_pd = true; if (config.skip_ep == null) config.skip_ep = true; if (config.skip_dpep == null) config.skip_dpep = true; }
        else if (_legacyGoal === 'pd_only') { if (config.skip_aggregated == null) config.skip_aggregated = true; if (config.skip_ep == null) config.skip_ep = true; if (config.skip_dpep == null) config.skip_dpep = true; }
        else if (_legacyGoal === 'ep_only') { if (config.skip_aggregated == null) config.skip_aggregated = true; if (config.skip_pd == null) config.skip_pd = true; }
        else if (_legacyGoal === 'dpep_only') { if (config.skip_aggregated == null) config.skip_aggregated = true; if (config.skip_pd == null) config.skip_pd = true; if (config.skip_ep == null) config.skip_ep = true; }
        config.goal = 'full_coverage';
        config.objective = 'full_coverage';
        config.optimization_goal = 'full_coverage';
        config.optimization_metric = 'full_coverage';
        saveConfig();
    }
    // Single Test / Soak / Generate Configs are jobs, not sweep Goals. If the
    // wizard is back on Full Coverage but the alias still says single_test (left
    // behind after running a job), the server's `objective || goal` preference
    // makes the plan collapse to one stage. Heal that here too.
    if (config.goal === 'full_coverage' && config.objective && {single_test:1, long_run:1, config_gen:1}[config.objective]) {
        console.log('Healing stale objective ' + config.objective + ' → full_coverage (goal is Full Coverage)');
        config.objective = 'full_coverage';
        config.optimization_goal = 'full_coverage';
        config.optimization_metric = 'full_coverage';
        saveConfig();
    }
    // Restore UI selections
    if (config.goal) {
        document.querySelectorAll('[data-goal]').forEach(card => {
            if (card.dataset.goal === config.goal) {
                card.classList.add('selected');
            }
        });
        if (typeof updateGoalSummary === 'function') updateGoalSummary(config.goal);
        updateSingleTestVisibility();
    }
    if (typeof syncBlisCards === 'function') syncBlisCards();
    // If the saved config's BLIS mode differs from what the gallery currently shows,
    // reload the gallery (initial render raced the server config; _lastGalleryBlisMode
    // is null until the first fetch completes so we must handle that case).
    // Avoid duplicate GPU fetch when initial render already covers GPU mode.
    if (typeof loadModelGallery === 'function') {
        if (window._lastGalleryBlisMode === null) {
            if (!!config.use_blis) loadModelGallery();
        } else if (window._lastGalleryBlisMode !== !!config.use_blis) {
            loadModelGallery();
        }
    }
    ['blis-cluster-nodes', 'blis-simulated-nodes'].forEach(function (id) {
        var el = document.getElementById(id);
        if (el && config.blis_cluster_nodes) el.value = config.blis_cluster_nodes;
    });
    if (document.getElementById('blis-gpus-per-node') && config.blis_gpus_per_node) document.getElementById('blis-gpus-per-node').value = config.blis_gpus_per_node;
    if (document.getElementById('blis-gpu-model') && config.blis_gpu_model) document.getElementById('blis-gpu-model').value = config.blis_gpu_model;
    if (document.getElementById('blis-host-memory-gb') && config.blis_host_memory_gb) document.getElementById('blis-host-memory-gb').value = config.blis_host_memory_gb;
    if (document.getElementById('blis-fabric')) document.getElementById('blis-fabric').value = config.blis_fabric || '';

    // Restore single test deployment fields — must happen BEFORE selectSingleTestArch
    // which calls syncSingleTestToConfig and would overwrite config with HTML defaults
    if (config.single_test_architecture) {
        var el;
        el = document.getElementById('single-test-prefill-tp');
        if (el && config.single_test_prefill_tp) el.value = config.single_test_prefill_tp;
        el = document.getElementById('single-test-decode-tp');
        if (el && config.single_test_decode_tp) el.value = config.single_test_decode_tp;
        el = document.getElementById('single-test-prefill-pods');
        if (el && config.single_test_prefill_pods) el.value = config.single_test_prefill_pods;
        el = document.getElementById('single-test-decode-pods');
        if (el && config.single_test_decode_pods) el.value = config.single_test_decode_pods;
        el = document.getElementById('single-test-tp');
        if (el && config.single_test_tp) el.value = config.single_test_tp;
        el = document.getElementById('single-test-replicas');
        if (el && config.single_test_replicas) el.value = config.single_test_replicas;
        el = document.getElementById('single-test-pp');
        if (el && config.single_test_pipeline_parallelism) el.value = config.single_test_pipeline_parallelism;
        selectSingleTestArch(config.single_test_architecture);
    }

    // Gallery selection + Custom Model knob restore.
    restoreModelSelection();

    if (typeof refreshModelInfo === 'function') refreshModelInfo({restore: true});

    if (config.hf_token && document.getElementById('hf-token')) {
        document.getElementById('hf-token').value = config.hf_token;
    }

    if (document.getElementById('isl-input')) {
        document.getElementById('isl-input').value = config.isl;
    }
    if (document.getElementById('osl-input')) {
        document.getElementById('osl-input').value = config.osl;
    }
    // Multi-turn mode has separate ISL/OSL inputs
    if (document.getElementById('isl-input-mt')) {
        document.getElementById('isl-input-mt').value = config.isl;
    }
    if (document.getElementById('osl-input-mt')) {
        document.getElementById('osl-input-mt').value = config.osl;
    }
    if (document.getElementById('users-input')) {
        document.getElementById('users-input').value = config.users;
    }
    if (document.getElementById('duration-input')) {
        document.getElementById('duration-input').value = config.duration;
    }
    // Variation fields are always visible (single-turn); always populate
    if (document.getElementById('isl-stdev-input')) {
        document.getElementById('isl-stdev-input').value = config.isl_stdev || '';
        document.getElementById('osl-stdev-input').value = config.osl_stdev || '';
        document.getElementById('isl-min-input').value = config.isl_min || '';
        document.getElementById('isl-max-input').value = config.isl_max || '';
        document.getElementById('osl-min-input').value = config.osl_min || '';
        document.getElementById('osl-max-input').value = config.osl_max || '';
    }
    // Multi-turn range inputs mirror the same config keys (separate elements)
    if (document.getElementById('isl-min-input-mt')) {
        document.getElementById('isl-min-input-mt').value = config.isl_min || '';
        document.getElementById('isl-max-input-mt').value = config.isl_max || '';
        document.getElementById('osl-min-input-mt').value = config.osl_min || '';
        document.getElementById('osl-max-input-mt').value = config.osl_max || '';
    }

    // Multi-turn variation toggle (that block still collapses)
    if (config.isl_stdev || config.osl_stdev) {
        var lvMtCb2 = document.getElementById('length-variation-mt-enabled');
        var lvMtBody2 = document.getElementById('length-variation-mt-body');
        var lvMtSw2 = document.getElementById('length-variation-mt-switch');
        if (lvMtCb2) { lvMtCb2.checked = true; }
        if (lvMtBody2) lvMtBody2.style.display = 'block';
        if (lvMtSw2) { lvMtSw2.style.background = '#15803d'; var s2 = lvMtSw2.querySelector('span'); if (s2) s2.style.transform = 'translateX(18px)'; }
        if (config.isl_stdev && document.getElementById('isl-stdev-input-mt')) document.getElementById('isl-stdev-input-mt').value = config.isl_stdev;
        if (config.osl_stdev && document.getElementById('osl-stdev-input-mt')) document.getElementById('osl-stdev-input-mt').value = config.osl_stdev;
    }
    if (config.length_unit) setLengthUnit(config.length_unit, true);

    // Restore workload type selection. Turns > 1 wins over the stored
    // selector: a run configured with multi-turn values ran real
    // conversations regardless of which selector button was active when
    // it started (the selector postdates the turns/delay fields), and
    // runs saved before workload_type existed don't carry it at all.
    if ((config.turns && config.turns > 1) || config.workload_type === 'multiturn') {
        setWorkloadType('multiturn', true);
    } else if (config.workload_type) {
        setWorkloadType(config.workload_type, true);
    }

    // Restore multi-turn sub-sections when the workload is multiturn
    // (the old multi-turn-enabled checkbox was replaced by the workload
    // type selector — setWorkloadType above handles the toggle)
    if (config.workload_type === 'multiturn' || (config.turns && config.turns > 1)) {
        // Ensure the multiturn settings panel is visible
        var mtSettings = document.getElementById('multiturn-settings');
        if (mtSettings) mtSettings.style.display = 'block';
        var turnsInputEl = document.getElementById('turns-input-mt');
        if (turnsInputEl && config.turns) turnsInputEl.value = config.turns;

        // Inter-Turn Delay sub-section
        if (config.turn_delay) {
            var tdCb = document.getElementById('turn-delay-enabled-mt');
            var tdBody = document.getElementById('turn-delay-mt-body');
            var tdSw = document.getElementById('turn-delay-mt-switch');
            if (tdCb) { tdCb.checked = true; }
            if (tdBody) tdBody.style.display = 'block';
            if (tdSw) { tdSw.style.background = '#15803d'; var tdSpan = tdSw.querySelector('span'); if (tdSpan) tdSpan.style.transform = 'translateX(18px)'; }
            var tdInput = document.getElementById('turn-delay-input-mt');
            if (tdInput) tdInput.value = config.turn_delay;
            var tdSdInput = document.getElementById('turn-delay-stdev-input-mt');
            if (tdSdInput && config.turn_delay_stdev) tdSdInput.value = config.turn_delay_stdev;
            var tdMinInput = document.getElementById('turn-delay-min-input-mt');
            if (tdMinInput && config.turn_delay_min) tdMinInput.value = config.turn_delay_min;
            var tdMaxInput = document.getElementById('turn-delay-max-input-mt');
            if (tdMaxInput && config.turn_delay_max) tdMaxInput.value = config.turn_delay_max;
        }

        // First Turn Prompt Override sub-section
        if (config.first_prompt_tokens) {
            var fpCb = document.getElementById('first-prompt-enabled-mt');
            var fpBody = document.getElementById('first-prompt-mt-body');
            var fpSw = document.getElementById('first-prompt-mt-switch');
            if (fpCb) { fpCb.checked = true; }
            if (fpBody) fpBody.style.display = 'block';
            if (fpSw) { fpSw.style.background = '#15803d'; var fpSpan = fpSw.querySelector('span'); if (fpSpan) fpSpan.style.transform = 'translateX(18px)'; }
            var fpInput = document.getElementById('first-prompt-tokens-input-mt');
            if (fpInput) fpInput.value = config.first_prompt_tokens;
            var fpSdInput = document.getElementById('first-prompt-tokens-stdev-input-mt');
            if (fpSdInput && config.first_prompt_tokens_stdev) fpSdInput.value = config.first_prompt_tokens_stdev;
            var fpMinInput = document.getElementById('first-prompt-tokens-min-input-mt');
            if (fpMinInput && config.first_prompt_tokens_min) fpMinInput.value = config.first_prompt_tokens_min;
            var fpMaxInput = document.getElementById('first-prompt-tokens-max-input-mt');
            if (fpMaxInput && config.first_prompt_tokens_max) fpMaxInput.value = config.first_prompt_tokens_max;
        }

            if (config.prefix_cache_hit_pct > 0) {
                var pcMtCb = document.getElementById('prefix-cache-enabled-mt');
                var pcMtBody = document.getElementById('prefix-cache-body-mt');
                var pcMtInner = document.getElementById('prefix-cache-inner-mt');
                var pcMtSw = document.getElementById('prefix-cache-switch-mt');
                if (pcMtCb) { pcMtCb.checked = true; }
                if (pcMtBody) pcMtBody.style.display = 'block';
                if (pcMtInner) pcMtInner.style.opacity = '1';
                if (pcMtSw) { pcMtSw.style.background = '#15803d'; var pcMtSpan = pcMtSw.querySelector('span'); if (pcMtSpan) pcMtSpan.style.transform = 'translateX(18px)'; }
                var pcMtSlider = document.getElementById('prefix-cache-slider-mt');
                var pcMtVal = document.getElementById('prefix-cache-value-mt');
                if (pcMtSlider) pcMtSlider.value = config.prefix_cache_hit_pct;
                if (pcMtVal) pcMtVal.textContent = config.prefix_cache_hit_pct + '%';
                var pcGroupsSlider = document.getElementById('prefix-cache-groups-slider-mt');
                var pcGroupsVal = document.getElementById('prefix-cache-groups-value-mt');
                if (pcGroupsSlider && config.prefix_cache_groups) pcGroupsSlider.value = config.prefix_cache_groups;
                if (pcGroupsVal && config.prefix_cache_groups) pcGroupsVal.textContent = config.prefix_cache_groups;
            }
    }
    if (config.max_requests && document.getElementById('max-requests-input')) {
        document.getElementById('max-requests-input').value = config.max_requests;
    }
    if (config.stop_mode && config.stop_mode !== 'duration') {
        setStopMode(config.stop_mode);
    }
    if (config.rate_type && config.rate_type !== 'concurrent') {
        setRateType(config.rate_type);
    }

    if (document.getElementById('use-achievable-qps')) {
        document.getElementById('use-achievable-qps').checked = config.use_achievable_qps || false;
    }

    if (document.getElementById('latency-constraint-enabled')) {
        var on = config.latency_constraint_enabled || false;
        document.getElementById('latency-constraint-enabled').checked = on;
        if (on) {
            document.getElementById('latency-sla-body').style.display = 'block';
            var li = document.getElementById('latency-sla-inner');
            if (li) li.style.opacity = '1';
            var sw = document.getElementById('latency-sla-switch');
            if (sw) { sw.style.background = '#d97706'; sw.querySelector('span').style.transform = 'translateX(18px)'; }
        }
    }
    if (config.latency_constraint_ms && document.getElementById('latency-target-input')) {
        document.getElementById('latency-target-input').value = config.latency_constraint_ms;
    }
    if (config.latency_constraint_percentile) {
        setLatencyPercentile(config.latency_constraint_percentile);
    }
    if (config.tp_pair_top_n) {
        setTpPairTopN(config.tp_pair_top_n);
    }
    if (document.getElementById('allow-asymmetric-tp')) {
        var atpOn = config.allow_asymmetric_tp === true;
        document.getElementById('allow-asymmetric-tp').checked = atpOn;
        // Legacy switch element is now hidden; restore is handled centrally by
        // syncAsymmetricTpToggle (teal arch-pick palette, same as DP+EP).
        if (typeof syncAsymmetricTpToggle === 'function') syncAsymmetricTpToggle();
        else {
            var atpOpts2 = document.getElementById('asymmetric-tp-options');
            if (atpOpts2) atpOpts2.style.display = atpOn ? 'flex' : 'none';
            var dgp2 = document.getElementById('asymmetric-decode-gt-prefill');
            if (dgp2) dgp2.checked = config.asymmetric_allow_decode_gt_prefill !== false;
            var pgd2 = document.getElementById('asymmetric-prefill-gt-decode');
            if (pgd2) pgd2.checked = config.asymmetric_allow_prefill_gt_decode !== false;
            var atpCard = document.getElementById('asymmetric-tp-card');
            if (atpCard) { atpCard.classList.toggle('active', atpOn); atpCard.setAttribute('aria-checked', atpOn ? 'true' : 'false'); }
        }
    }

    // Restore per-architecture toggles (default: all enabled)
    if (typeof syncArchToggles === 'function') { syncArchToggles(); }

    // Restore Skip TP16 — now an arch-pick card in Test Plan (teal palette).
    if (document.getElementById('skip-tp16')) {
        if (typeof syncSkipTp16Toggle === 'function') syncSkipTp16Toggle();
        else {
            var s16On2 = config.skip_tp16 !== false;
            document.getElementById('skip-tp16').checked = s16On2;
            var s16Card = document.getElementById('skip-tp16-card');
            if (s16Card) { s16Card.classList.toggle('active', s16On2); s16Card.setAttribute('aria-checked', s16On2 ? 'true' : 'false'); }
        }
    }

    // Restore LoRA toggle + adapter count
    if (document.getElementById('lora-enabled')) {
        var loraOn = config.lora_enabled === true;
        document.getElementById('lora-enabled').checked = loraOn;
        var loraSw = document.getElementById('lora-enabled-switch');
        if (loraSw) {
            loraSw.style.background = loraOn ? '#4f46e5' : '#ccc';
            loraSw.querySelector('span').style.transform = loraOn ? 'translateX(18px)' : 'translateX(0)';
        }
        var loraSweep = document.getElementById('lora-sweep-enabled');
        if (loraSweep) {
            var sweepOn = config.lora_sweep_enabled === true;
            loraSweep.checked = sweepOn;
            var sweepBody = document.getElementById('lora-sweep-body');
            if (sweepBody) sweepBody.style.display = sweepOn ? 'block' : 'none';
            var sweepSw = document.getElementById('lora-sweep-switch');
            if (sweepSw) {
                sweepSw.style.background = sweepOn ? '#4f46e5' : '#ccc';
                sweepSw.querySelector('span').style.transform = sweepOn ? 'translateX(18px)' : 'translateX(0)';
            }
            var sweepCount = document.getElementById('lora-sweep-count');
            if (sweepCount) sweepCount.value = config.lora_sweep_count || 5;
            var sweepStep = document.getElementById('lora-sweep-step');
            if (sweepStep) sweepStep.value = config.lora_sweep_step || '';
            var sweepLevels = document.getElementById('lora-sweep-levels');
            if (sweepLevels) sweepLevels.value = (Array.isArray(config.lora_sweep_levels) ? config.lora_sweep_levels : []).join(', ');
            if (typeof _applySweepExclusivity === 'function') _applySweepExclusivity();
        }
        // Main LoRA knob: restore visual + body visibility
        var loraBody = document.getElementById('lora-body');
        if (loraBody) loraBody.style.display = loraOn ? 'block' : 'none';
        var loraBmMode = document.getElementById('lora-benchmark-mode');
        if (loraBmMode) loraBmMode.value = config.lora_benchmark_mode || 'round_robin';
        var loraMlMode = document.getElementById('lora-max-loras-mode');
        if (loraMlMode) {
            var pinned = config.lora_max_loras ? parseInt(config.lora_max_loras) : null;
            loraMlMode.value = pinned ? 'custom' : 'auto';
            var loraMlVal = document.getElementById('lora-max-loras-val');
            if (loraMlVal) { loraMlVal.disabled = !pinned; loraMlVal.value = pinned || ''; }
        }
        var loraMrMode = document.getElementById('lora-max-rank-mode');
        if (loraMrMode) {
            var rank = config.lora_max_rank ? parseInt(config.lora_max_rank) : null;
            loraMrMode.value = rank ? 'custom' : 'auto';
            var loraMrVal = document.getElementById('lora-max-rank-val');
            if (loraMrVal) { loraMrVal.disabled = !rank; loraMrVal.value = rank || ''; }
        }
        var loraN = document.getElementById('lora-num-adapters');
        if (loraN) {
            loraN.value = config.lora_num_adapters || 20;
            if (typeof updateLoraEstimate === 'function') updateLoraEstimate();
        }
    }

    // Restore calibrated load toggles
    if (document.getElementById('calibrated-load-enabled')) {
        var clOn = config.calibrated_load_enabled === true;
        document.getElementById('calibrated-load-enabled').checked = clOn;
        var clSw = document.getElementById('calibrated-load-switch');
        if (clSw) {
            clSw.style.background = clOn ? '#059669' : '#ccc';
            clSw.querySelector('span').style.transform = clOn ? 'translateX(18px)' : 'translateX(0)';
        }
        var ixRow = document.getElementById('inferencex-sweep-row');
        if (ixRow) { ixRow.style.opacity = clOn ? '1' : '0.4'; ixRow.style.pointerEvents = clOn ? 'auto' : 'none'; }
    }
    if (document.getElementById('inferencex-sweep-enabled')) {
        var ixOn = config.inferencex_sweep_enabled === true;
        document.getElementById('inferencex-sweep-enabled').checked = ixOn;
        var ixSw = document.getElementById('inferencex-sweep-switch');
        if (ixSw) {
            ixSw.style.background = ixOn ? '#059669' : '#ccc';
            ixSw.querySelector('span').style.transform = ixOn ? 'translateX(18px)' : 'translateX(0)';
        }
        var cslRow = document.getElementById('concurrency-sweep-levels-row');
        if (cslRow) cslRow.style.display = ixOn ? 'block' : 'none';
        if (config.concurrency_sweep_count && document.getElementById('concurrency-sweep-count')) {
            document.getElementById('concurrency-sweep-count').value = config.concurrency_sweep_count;
        }
        if (config.concurrency_sweep_step_pct && document.getElementById('concurrency-sweep-step-pct')) {
            document.getElementById('concurrency-sweep-step-pct').value = config.concurrency_sweep_step_pct;
        }
        if (Array.isArray(config.concurrency_sweep_levels) && document.getElementById('concurrency-sweep-levels')) {
            document.getElementById('concurrency-sweep-levels').value = config.concurrency_sweep_levels.join(', ');
        }
        var sweepMode = config.concurrency_sweep_mode || (config.concurrency_sweep_all_configs ? 'all' : 'architecture_aware');
        var sweepRadios = document.querySelectorAll('input[name="sweep-mode"]');
        sweepRadios.forEach(function(r) { r.checked = r.value === sweepMode; });
    }

    // Restore cache sweep toggles
    if (document.getElementById('cache-sweep-enabled')) {
        var csOn = config.cache_sweep_enabled === true;
        document.getElementById('cache-sweep-enabled').checked = csOn;
        var csSw = document.getElementById('cache-sweep-switch');
        if (csSw) {
            csSw.style.background = csOn ? '#7c3aed' : '#ccc';
            csSw.querySelector('span').style.transform = csOn ? 'translateX(18px)' : 'translateX(0)';
        }
    }
    if (document.getElementById('cache-sweep-calibrated')) {
        var ccOn = config.cache_sweep_use_calibrated === true;
        document.getElementById('cache-sweep-calibrated').checked = ccOn;
        var ccSw = document.getElementById('cache-sweep-cal-switch');
        if (ccSw) {
            ccSw.style.background = ccOn ? '#7c3aed' : '#ccc';
            ccSw.querySelector('span').style.transform = ccOn ? 'translateX(18px)' : 'translateX(0)';
        }
    }
    if (config.cache_sweep_mode) {
        var radios = document.querySelectorAll('input[name="cache-sweep-mode"]');
        radios.forEach(function(r) { r.checked = r.value === config.cache_sweep_mode; });
        if (config.cache_sweep_mode === 'multi_group') {
            var gr = document.getElementById('cache-sweep-groups-row');
            if (gr) gr.style.display = 'flex';
        }
    }
    var cacheSelMode = config.cache_sweep_selection_mode || (config.cache_sweep_all_configs ? 'all' : 'architecture_aware');
    var cacheSelRadios = document.querySelectorAll('input[name="cache-sweep-mode-sel"]');
    cacheSelRadios.forEach(function(r) { r.checked = r.value === cacheSelMode; });
    if (config.structured_prefix) {
        var csSpEl = document.getElementById('cache-sweep-structured-prefix');
        if (csSpEl) {
            csSpEl.checked = true;
            var csSpSw = document.getElementById('cache-sweep-structured-switch');
            if (csSpSw) { csSpSw.style.background = '#7c3aed'; csSpSw.querySelector('span').style.transform = 'translateX(18px)'; }
        }
    }
    if (config.cache_sweep_count && document.getElementById('cache-sweep-count')) {
        document.getElementById('cache-sweep-count').value = config.cache_sweep_count;
    }
    if (config.cache_sweep_step_pct && document.getElementById('cache-sweep-step-pct')) {
        document.getElementById('cache-sweep-step-pct').value = config.cache_sweep_step_pct;
    }
    if (Array.isArray(config.cache_sweep_levels) && document.getElementById('cache-sweep-levels')) {
        document.getElementById('cache-sweep-levels').value = config.cache_sweep_levels.join(', ');
    }
    if (config.cache_sweep_groups && document.getElementById('cache-sweep-groups')) {
        document.getElementById('cache-sweep-groups').value = config.cache_sweep_groups;
    }

    if (config.pvc_size && document.getElementById('pvc-size-input')) {
        document.getElementById('pvc-size-input').value = config.pvc_size;
    }

    // Dataset mode is internal-only (the prefix-cache simulation switches
    // the backend config to a generated dataset); the wizard always shows
    // the synthetic panel and the backend re-derives datasets as needed.
    if (config.workload_mode === 'dataset') {
        config.workload_mode = 'synthetic';
        config.dataset_source = null;
    }

    // Restore prefix cache toggle + slider
    if (document.getElementById('prefix-cache-slider')) {
        var pv = config.prefix_cache_hit_pct || 0;
        document.getElementById('prefix-cache-slider').value = pv;
        document.getElementById('prefix-cache-value').textContent = pv + '%';
        if (pv > 0 && document.getElementById('prefix-cache-enabled')) {
            document.getElementById('prefix-cache-enabled').checked = true;
            var pcBody = document.getElementById('prefix-cache-body');
            if (pcBody) pcBody.style.display = 'block';
            var pcInner = document.getElementById('prefix-cache-inner');
            if (pcInner) pcInner.style.opacity = '1';
            var pcSw = document.getElementById('prefix-cache-switch');
            if (pcSw) { pcSw.style.background = '#15803d'; pcSw.querySelector('span').style.transform = 'translateX(18px)'; }
        }
    }
    if (config.structured_prefix) {
        ['structured-prefix-enabled', 'structured-prefix-enabled-mt'].forEach(function (id) {
            var spEl = document.getElementById(id);
            if (spEl) spEl.checked = true;
        });
        ['structured-prefix-switch', 'structured-prefix-switch-mt'].forEach(function (id) {
            var spSw = document.getElementById(id);
            if (spSw) { spSw.style.background = '#15803d'; spSw.querySelector('span').style.transform = 'translateX(18px)'; }
        });
    }
    if (config.use_corpus) {
        var ucEl = document.getElementById('use-corpus-enabled');
        if (ucEl) {
            ucEl.checked = true;
            var ucSw = document.getElementById('use-corpus-switch');
            if (ucSw) { ucSw.style.background = '#15803d'; ucSw.querySelector('span').style.transform = 'translateX(18px)'; }
            // Hide the structured-prefix wrapper (corpus replaces synthetic prefixes)
            var spw = document.querySelectorAll('#structured-prefix-wrapper, #structured-prefix-wrapper-mt');
            spw.forEach(function (el) { el.style.display = 'none'; });
        }
    }
    if (config.speculative_preset && config.speculative_preset !== 'off') {
        var spSel = document.getElementById('adv-speculative-preset');
        if (spSel) {
            spSel.value = config.speculative_preset;
            // Only re-apply preset defaults when the saved advanced_vllm does not
            // already carry explicit speculative settings (legacy configs).
            // Otherwise restoreAdvVllm() populates the exact saved values so a
            // user-edited token count (e.g. 3) isn't clobbered by the preset default (1).
            var savedHasSpec = config.advanced_vllm && config.advanced_vllm.speculative_method;
            if (!savedHasSpec && typeof applySpeculativePreset === 'function') applySpeculativePreset(config.speculative_preset);
        }
    }
    if (config.prefix_cache_groups && document.getElementById('prefix-cache-groups-slider')) {
        document.getElementById('prefix-cache-groups-slider').value = config.prefix_cache_groups;
        document.getElementById('prefix-cache-groups-value').textContent = config.prefix_cache_groups;
    }
    if (config.prefix_cache_mode) {
        setPrefixCacheMode(config.prefix_cache_mode);
    } else {
        updatePrefixCacheModeDesc();
    }

    // Restore PD search mode
    if (config.pd_search_mode && document.getElementById('pd-search-smart')) {
        setPdSearchMode(config.pd_search_mode);
    }

    // Restore EPP custom mode toggle
    if (document.getElementById('epp-custom-enabled')) {
        var eppCustom = !!config.epp_custom_enabled;
        document.getElementById('epp-custom-enabled').checked = eppCustom;
        var eppToggle = document.getElementById('epp-custom-toggle');
        if (eppToggle) { if (eppCustom) eppToggle.classList.add('active'); else eppToggle.classList.remove('active'); }
        var eppSection = document.getElementById('epp-custom-section');
        if (eppSection) eppSection.style.display = eppCustom ? 'block' : 'none';
        var defSection = document.getElementById('epp-default-version-section');
        if (defSection) defSection.style.display = eppCustom ? 'none' : 'block';
        if (typeof restoreEppDefaultVersion === 'function') restoreEppDefaultVersion();
    }

    // Restore EPP settings (update UI without re-saving)
    // Restore corpus source selector
    var corpusSection = document.getElementById('corpus-source-section');
    if (corpusSection) {
        corpusSection.style.display = config.use_corpus ? 'block' : 'none';
    }
    var corpusSelect = document.getElementById('corpus-source-select');
    if (corpusSelect) {
        corpusSelect.value = config.dataset_source_mode || 'corpus';
        var _wtNote = document.getElementById('wekatrace-native-note');
        if (_wtNote) _wtNote.style.display = (corpusSelect.value === 'wekatrace') ? 'block' : 'none';
    }
    if (typeof updateAgentxPanelMode === 'function') updateAgentxPanelMode();

    if (config.epp_preset && document.querySelector('[data-epp]')) {
        document.querySelectorAll('[data-epp]').forEach(function(el) {
            if (el.dataset.epp === config.epp_preset) {
                if (config.epp_preset === 'auto') {
                    el.style.borderColor = '#7c3aed';
                    el.style.background = 'linear-gradient(135deg,#faf5ff,#f3e8ff)';
                } else {
                    el.style.borderColor = 'var(--rh-red-primary)';
                    el.style.background = 'linear-gradient(135deg,#fef2f2,#fee2e2)';
                }
            } else {
                el.style.borderColor = '#cbd5e1';
                el.style.background = '#fafafa';
            }
        });
        var editor = document.getElementById('epp-custom-editor');
        if (editor) editor.style.display = config.epp_preset === 'custom' ? 'block' : 'none';
        if (typeof updateAutoEppPreview === 'function') updateAutoEppPreview();

        // Restore custom editor fields from saved epp_config (affinity filter
        // parameters + plugin checkboxes) so a reload doesn't reset them.
        var _ec = config.epp_config || {};
        var _plugs = _ec.plugins || _ec;
        var _restore = {
            'epp-plugin-prefix-cache-affinity': !!_ec.prefixCacheAffinityEnabled,
            'epp-param-peak-prefill-throughput': _ec.peakPrefillThroughput || 9866,
            'epp-param-max-ttft-penalty': _ec.maxTTFTPenaltyMs != null ? _ec.maxTTFTPenaltyMs : 18000,
            'epp-param-exploration-probability': _ec.explorationProbability != null ? _ec.explorationProbability : 0,
            'epp-param-affinity-threshold': _ec.affinityThreshold != null ? _ec.affinityThreshold : 0.8,
        };
        ['prefix_cache', 'kv_cache', 'queue', 'active_request', 'no_hit_lru', 'session_aware'].forEach(function(k) {
            var _key = { prefix_cache: 'prefix-cache', kv_cache: 'kv-cache', queue: 'queue',
                         active_request: 'active-request', no_hit_lru: 'no-hit-lru', session_aware: 'session-aware' }[k];
            _restore['epp-plugin-' + _key] = !!(_plugs[k] && _plugs[k].enabled);
            _restore['epp-weight-' + _key] = (_plugs[k] && _plugs[k].weight) || 2;
        });
        Object.keys(_restore).forEach(function(id) {
            var el = document.getElementById(id);
            if (!el) return;
            if (el.type === 'checkbox') el.checked = !!_restore[id];
            else el.value = _restore[id];
        });
    }
    if (document.getElementById('epp-benchmark-enabled')) {
        var eppCb = document.getElementById('epp-benchmark-enabled');
        eppCb.checked = !!config.epp_benchmark;
        var eppToggle = document.getElementById('epp-benchmark-toggle');
        if (eppToggle) { if (config.epp_benchmark) eppToggle.classList.add('active'); else eppToggle.classList.remove('active'); }
        var calCb = document.getElementById('epp-calibrate-enabled');
        if (calCb) calCb.checked = config.epp_calibrate_affinity !== false;
        var blisCb = document.getElementById('blis-enabled');
        var blisToggle = document.getElementById('blis-toggle');
        if (blisCb) blisCb.checked = !!config.use_blis;
        var blisFabric = document.getElementById('blis-fabric');
        if (blisFabric) blisFabric.value = config.blis_fabric || '';
        if (blisToggle) { if (config.use_blis) blisToggle.classList.add('active'); else blisToggle.classList.remove('active'); }
        var calToggle = document.getElementById('epp-calibrate-toggle');
        if (calToggle) { if (config.epp_calibrate_affinity !== false) calToggle.classList.add('active'); else calToggle.classList.remove('active'); }
        if (typeof updateCalibrateCopy === 'function') updateCalibrateCopy();
        var eppInner = document.getElementById('epp-benchmark-inner');
        if (eppInner) { eppInner.style.display = config.epp_benchmark ? 'block' : 'none'; eppInner.style.opacity = config.epp_benchmark ? '1' : '0.5'; }
        var eppBudget = document.getElementById('epp-max-evals');
        if (eppBudget) eppBudget.value = config.epp_max_evals || 12;
        var eppBudgetVal = document.getElementById('epp-max-evals-value');
        if (eppBudgetVal) eppBudgetVal.textContent = config.epp_max_evals || 12;
        if (typeof restoreWorkloadsUI === 'function') restoreWorkloadsUI();
        var eppTuned = document.getElementById('epp-apply-tuned');
        var eppTunedToggle = document.getElementById('epp-apply-tuned-toggle');
        var _tunedOn = (config.epp_apply_tuned !== undefined && config.epp_apply_tuned !== null)
                ? !!config.epp_apply_tuned
                : (config.concurrency_sweep_use_epp_tuned !== false);
        if (eppTuned) eppTuned.checked = _tunedOn;
        if (eppTunedToggle) { if (_tunedOn) eppTunedToggle.classList.add('active'); else eppTunedToggle.classList.remove('active'); }
    }
    if (config.epp_config && document.getElementById('epp-plugin-prefix-cache')) {
        var ec = config.epp_config;
        var plugins = ['prefix-cache', 'kv-cache', 'queue', 'slo', 'precise-prefix-cache', 'active-request', 'no-hit-lru', 'session-aware'];
        var keys = ['prefix_cache', 'kv_cache', 'queue', 'slo', 'precise_prefix_cache', 'active_request', 'no_hit_lru', 'session_aware'];
        for (var pi = 0; pi < plugins.length; pi++) {
            var plugEl = document.getElementById('epp-plugin-' + plugins[pi]);
            var wEl = document.getElementById('epp-weight-' + plugins[pi]);
            if (plugEl && ec[keys[pi]]) {
                plugEl.checked = !!ec[keys[pi]].enabled;
                if (wEl) wEl.value = ec[keys[pi]].weight || 0;
            }
        }
        // Restore LRU capacity checkbox + value
        var lruCb = document.getElementById('epp-param-lru-capacity-enabled');
        var lruInput = document.getElementById('epp-param-lru-capacity');
        if (lruCb && lruInput) {
            var hasLru = ec.lruCapacityPerServer !== undefined && ec.lruCapacityPerServer !== null;
            lruCb.checked = hasLru;
            lruInput.value = hasLru ? ec.lruCapacityPerServer : 4000000;
            lruInput.disabled = !hasLru;
            lruInput.style.opacity = hasLru ? '1' : '0.5';
        }
    }

    // Restore image selection (single input with full path)
    if (config.image && document.getElementById('image-repo-input')) {
        document.getElementById('image-repo-input').value = config.image;
    }

    // Restore advanced vLLM custom toggle
    if (document.getElementById('adv-vllm-custom-enabled')) {
        var advCustom = config.advanced_vllm_custom_enabled !== false;
        document.getElementById('adv-vllm-custom-enabled').checked = advCustom;
        var advBody = document.getElementById('advanced-vllm-body');
        if (advBody) advBody.style.display = advCustom ? 'block' : 'none';
        var advSection = document.getElementById('adv-vllm-custom-section');
        if (advSection) advSection.style.display = advCustom ? 'block' : 'none';
        var sw = document.getElementById('adv-vllm-switch');
        if (sw) { sw.style.background = advCustom ? '#64748b' : '#ccc'; sw.querySelector('span').style.transform = advCustom ? 'translateX(18px)' : 'translateX(0)'; }
    }

    // Restore extra env vars
    if (config.extra_env_vars && document.getElementById('adv-extra-env-text')) {
        document.getElementById('adv-extra-env-text').value = (Array.isArray(config.extra_env_vars) ? config.extra_env_vars : []).filter(function(e) { return e && typeof e === 'object'; }).map(function(e) { return (e.name || '') + '=' + (e.value == null ? '' : e.value); }).join('\n');
    }

    // Restore scheduler image — UI defaults win: when the config has no
    // explicit value, adopt the input field's default so what the user
    // SEES is what gets deployed (previously a null config fell back to
    // a digest-pinned backend default, deploying a different EPP than
    // the UI displayed)
    if (document.getElementById('scheduler-image-input')) {
        if (config.scheduler_image) {
            document.getElementById('scheduler-image-input').value = config.scheduler_image;
        } else {
            config.scheduler_image = document.getElementById('scheduler-image-input').value;
        }
    }

    // Restore sidecar image — same UI-wins adoption
    if (document.getElementById('sidecar-image-input')) {
        if (config.sidecar_image) {
            document.getElementById('sidecar-image-input').value = config.sidecar_image;
        } else {
            config.sidecar_image = document.getElementById('sidecar-image-input').value;
        }
    }

    // Run description is no longer collected in Step 1 — descriptions live per-run
    // in Manage Runs (resume overlay, /api/runs/<id>/notes). Drop any stale value
    // restored from localStorage so it doesn't leak into new runs silently.
    config.run_description = '';

    // Restore advanced vLLM settings
    restoreAdvVllm();

    // Restore "Use Existing PVC" checkbox and name
    if (config.use_existing_pvc && document.getElementById('use-existing-pvc')) {
        document.getElementById('use-existing-pvc').checked = true;
        document.getElementById('existing-pvc-group').style.display = 'block';
        document.getElementById('storage-class-group').style.display = 'none';
        document.getElementById('pvc-size-group').style.display = 'none';
        document.getElementById('storage-note').style.display = 'none';
        document.getElementById('existing-pvc-note').style.display = 'block';
        var pvcToggle = document.getElementById('existing-pvc-toggle');
        if (pvcToggle) pvcToggle.classList.add('active');

        // Fetch PVCs to populate dropdown
        if (typeof fetchAvailablePVCs === 'function') {
            fetchAvailablePVCs();
        }
    }

    // Restore cluster resources if available — render the cached scan on
    // every restore, not just on later steps (the Infrastructure page
    // needs it on first arrival)
    if (config.cluster_resources) {
        restoreClusterResources();
    }

    // Restore Configuration Summary (Step 4+)
    if (config.goal && config.model && currentStep >= 4) {
        restoreConfigSummary();
    }

    // Restore Test Plan if it exists
    if (config.test_plan) {
        restoreTestPlan();
    }

    if (typeof updateBlisBlockVisibility === 'function') updateBlisBlockVisibility();

    // Clamp AFTER the DOM holds the restored values — clamping earlier would
    // read stale inputs and overwrite the restored config.
    if (typeof applyModelMaxClamps === 'function') applyModelMaxClamps();
    // Preview reads the DOM — refresh it against the clamped values
    if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
}

// Load config from server (with localStorage fallback)
function setLengthUnit(unit, skipSave) {
    config.length_unit = unit;
    var toggle = document.getElementById('length-unit-toggle');
    if (toggle) {
        toggle.querySelectorAll('button').forEach(function(btn) {
            if (btn.dataset.unit === unit) {
                btn.style.background = '#059669';
                btn.style.color = 'white';
            } else {
                btn.style.background = 'white';
                btn.style.color = '#6b7280';
            }
        });
    }
    var hint = document.getElementById('length-unit-hint');
    var isChars = unit === 'characters';
    if (hint) hint.textContent = isChars ? '1 token ≈ 4 characters' : 'Tokens are the internal units LLMs process';

    var islLabel = document.getElementById('isl-label');
    var oslLabel = document.getElementById('osl-label');
    var islHelp = document.getElementById('isl-help');
    var oslHelp = document.getElementById('osl-help');
    var islVarHelp = document.getElementById('isl-var-help');
    var oslVarHelp = document.getElementById('osl-var-help');

    if (isChars) {
        if (islLabel) islLabel.textContent = 'Average Input Length (characters)';
        if (oslLabel) oslLabel.textContent = 'Average Output Length (characters)';
        if (islHelp) islHelp.textContent = 'How many characters of text your users typically send. For example, a 500-word prompt is about 2500 characters.';
        if (oslHelp) oslHelp.textContent = 'How many characters of text you want the AI to write. For example, a 200-word response is about 1000 characters.';
        if (islVarHelp) islVarHelp.textContent = 'Adds random variation in characters. For example, ISL=10000 with variation=5000 means prompts range from 10000 to 15000 characters.';
        if (oslVarHelp) oslVarHelp.textContent = 'Adds random variation in characters. For example, OSL=500 with variation=200 means replies range from 500 to 700 characters.';
    } else {
        if (islLabel) islLabel.textContent = 'Average Input Length (ISL)';
        if (oslLabel) oslLabel.textContent = 'Average Output Length (OSL)';
        if (islHelp) islHelp.textContent = 'How long is the text your users typically send? A word is roughly 1.3 tokens. For example, a 500-word prompt is about 650 tokens.';
        if (oslHelp) oslHelp.textContent = 'How long is the reply you want the AI to write? A 200-word response is roughly 260 tokens.';
        if (islVarHelp) islVarHelp.textContent = 'Adds random variation around your Average Input Length above. For example, ISL=3000 with variation=1000 means prompts range from 3000 to 4000 tokens. Leave empty for fixed-length prompts.';
        if (oslVarHelp) oslVarHelp.textContent = 'Adds random variation around your Average Output Length above. For example, OSL=100 with variation=50 means replies range from 100 to 150 tokens. Leave empty for fixed-length replies.';
    }
    if (!skipSave) saveConfig();
}

function loadConfig() {
    // Server config is authoritative — only use localStorage if server fails
    socket.emit('load_config');

    // Set a timeout: if server doesn't respond in 3s, fall back to localStorage
    window._serverConfigReceived = false;
    setTimeout(function() {
        if (window._serverConfigReceived) return;
        const saved = localStorage.getItem('serveit-config');
        const savedStep = localStorage.getItem('serveit-step');
        if (saved) {
            try { var loadedConfig = JSON.parse(saved); } catch (e) { try { localStorage.removeItem('serveit-config'); localStorage.removeItem('serveit-step'); } catch (_e) {} return; }
            config = { ...config, ...loadedConfig };
            // Mirror the server-side legacy 7→8 remap: marker absent means legacy
            if (loadedConfig.wizard_step_schema !== 8) {
                const legacy = window.LEGACY_STEP_MAP || {};
                const parsed = parseInt(savedStep || '1');
                currentStep = legacy[parsed] || Math.max(1, Math.min(8, parsed));
            } else if (savedStep) {
                currentStep = parseInt(savedStep);
            }
            updateUIFromConfig();
            goToStep(currentStep, true);
        }
    }, 3000);
}

// Restore Cluster Resources display
// Launcher node pin: filter scan aggregates down to the pinned nodes so
// the hardware table describes what tests can actually use. Without this
// a pinned instance shows the whole cluster — misleading totals (GPUs,
// VRAM, CPUs, NICs) for resources the instance cannot schedule on.
// Mutates + returns data (cached scans stay consistent everywhere).
window.filterResourcesToPinnedNodes = function (data) {
    if (!data) return data;
    var pinned = (data.preset_nodes && data.preset_nodes.length) ? data.preset_nodes : null;
    if (!pinned || !data.nodes_detail || !data.nodes_detail.length) return data;
    var subset = data.nodes_detail.filter(function (n) { return pinned.indexOf(n.name) !== -1; });
    if (!subset.length || subset.length === data.nodes_detail.length) return data;
    var gpus = subset.reduce(function (a, n) { return a + (n.gpus || 0); }, 0);
    var effGpus = data.preset_max_gpus ? Math.min(gpus, data.preset_max_gpus) : gpus;
    var nicCount = subset.reduce(function (a, n) {
        return a + (n.nics || []).reduce(function (x, nic) { return x + (nic.count || 1); }, 0);
    }, 0);
    var maxPerNode = Math.max.apply(null, subset.map(function (n) { return n.gpus || 0; }));
    Object.assign(data, {
        total_gpus: effGpus,
        gpu_node_count: subset.length,
        total_gpu_memory_gb: Math.round(gpus * (data.gpu_memory_per_gpu_mb || 0) / 1024),
        total_cpu_cores: subset.reduce(function (a, n) { return a + (n.cpu_cores || 0); }, 0),
        total_memory_gb: Math.round(subset.reduce(function (a, n) { return a + (n.memory_gb || 0); }, 0)),
        has_rdma: subset.some(function (n) { return n.has_rdma; }),
        rdma_capable_nodes: subset.filter(function (n) { return n.has_rdma; }).length,
        total_network_interfaces: nicCount,
        max_gpus_per_node: maxPerNode,
        tp_options: [1, 2, 4, 8, 16].filter(function (t) { return t <= maxPerNode; }),
        nodes_detail: subset,
        network_interfaces: subset.reduce(function (a, n) { return a.concat(n.nics || []); }, [])
    });
    return data;
};

function restoreClusterResources() {
    const data = config.cluster_resources;
    if (!data) return;

    // Launcher allocation can change between refreshes (GPU re-allocation,
    // node pinning) — refresh it in the background; the cached display
    // renders from what we have. Never auto-re-scans.
    if (data.preset_max_gpus || (data.preset_nodes && data.preset_nodes.length)) {
        fetch('/api/presets').then(function(r) { return r.json(); }).then(function(live) {
            var liveGpus = live.preset_max_gpus || null;
            var liveNodes = (live.preset_nodes && live.preset_nodes.length) ? live.preset_nodes : null;
            var cachedGpus = data.preset_max_gpus || null;
            var cachedNodes = (data.preset_nodes && data.preset_nodes.length) ? data.preset_nodes : null;
            if (liveGpus === cachedGpus && JSON.stringify(liveNodes) === JSON.stringify(cachedNodes)) return;
            if (!liveGpus && !liveNodes) {
                // Presets removed — clear them so the standalone GPU/node
                // selection renders instead; no auto re-scan
                data.preset_max_gpus = null;
                data.preset_nodes = null;
                saveConfig();
                if (typeof renderClusterResources === 'function') renderClusterResources(data);
                logToConsole('🎛️ Launcher presets removed — showing standalone selection; click Re-scan Hardware to refresh.', 'info');
                return;
            }
            data.preset_max_gpus = liveGpus;
            data.preset_nodes = liveNodes;
            if (liveGpus) config.max_gpus = liveGpus;
            if (liveNodes) config.selected_nodes = liveNodes;
            saveConfig();
            if (typeof renderClusterResources === 'function') renderClusterResources(data);
            logToConsole('🎛️ Launcher allocation updated: ' + (liveGpus || 'all') + ' GPUs' +
                (liveNodes ? ', ' + liveNodes.length + ' node(s)' : ''), 'info');
        }).catch(function() {});
    }

    // Render the cached scan (shared with the live-scan path)
    if (typeof renderClusterResources === 'function') renderClusterResources(data);
}

// Node selection toggle
document.getElementById('enable-node-select').addEventListener('change', function() {
    var cbs = document.querySelectorAll('.node-select-cb');
    cbs.forEach(function(cb) { cb.disabled = !this.checked; }.bind(this));
    document.getElementById('node-select-list').style.opacity = this.checked ? '1' : '0.5';
    if (!this.checked) {
        document.getElementById('node-select-warning').style.display = 'none';
        cbs.forEach(function(cb) { cb.checked = false; cb.closest('label').style.borderColor = '#e2e8f0'; });
        config.selected_nodes = null;
        saveConfig();
    } else {
        validateNodeSelection();
    }
});

// Re-validate node selection when GPU limit changes
document.getElementById('max-gpu-select').addEventListener('change', function() {
    config.max_gpus = parseInt(this.value) || null;
    validateNodeSelection();
});

function validateNodeSelection() {
    const enabled = document.getElementById('enable-node-select').checked;
    const warningEl = document.getElementById('node-select-warning');
    // Skip validation when presets are active (launcher already validated)
    if (config.cluster_resources && (config.cluster_resources.preset_max_gpus || config.cluster_resources.preset_nodes)) {
        warningEl.style.display = 'none';
        return;
    }
    if (!enabled) {
        warningEl.style.display = 'none';
        config.selected_nodes = null;
        return;
    }

    const checked = [...document.querySelectorAll('.node-select-cb:checked')];
    config.selected_nodes = checked.map(cb => cb.value);

    if (checked.length === 0) {
        warningEl.style.display = 'none';
        return;
    }

    const selectedGpus = checked.reduce((sum, cb) => sum + parseInt(cb.dataset.gpus), 0);
    const maxGpus = config.max_gpus || config.cluster_resources?.total_gpus || 0;

    if (selectedGpus < maxGpus) {
        warningEl.innerHTML = '⚠️ Selected nodes have <strong>' + selectedGpus + ' GPUs</strong> total, but GPU limit is <strong>' + maxGpus + '</strong>. Reduce the GPU limit to ≤' + selectedGpus + ' or select more nodes.';
        warningEl.style.display = 'block';
        logToConsole('⚠️ Node selection: ' + checked.length + ' node(s) with ' + selectedGpus + ' GPUs selected, but GPU limit is ' + maxGpus, 'warning');
    } else {
        warningEl.style.display = 'none';
    }
    saveConfig();
}

// Show only the "What happens when you click Start" cards whose feature is
// actually enabled for this run. Sweep-only cards stay gated by the goal check
// below; these conditions layer the per-feature gates on top of it.
function updateStartStepVisibility(cfgOverride) {
    var c = cfgOverride || config;
    var gate = function (cls, on) {
        document.querySelectorAll('.' + cls).forEach(function (el) { el.style.display = on ? '' : 'none'; });
    };
    gate('step0-card', !c.use_blis);                    // nothing is deployed in BLIS mode
    gate('cond-step9', !!c.epp_benchmark);              // EPP tuning only runs when enabled
    gate('cond-step10', !!c.latency_constraint_enabled); // latency-bounded throughput search
    gate('cond-step11', !!(c.calibrated_load_enabled || c.inferencex_sweep_enabled));
    gate('cond-step12', !!c.supports_mtp);              // model must support MTP
    gate('cond-step13', !!c.cache_sweep_enabled);       // cache-hit sweep
    gate('cond-agg', c.skip_aggregated !== true);       // per-architecture opt-out
    gate('cond-pd', c.skip_pd !== true);                // per-architecture opt-out
    gate('cond-ep', c.skip_ep !== true);                // EP opt-out (future step cards)
    gate('cond-dpep', c.skip_dpep !== true);
    gate('cond-pp', c.skip_pp !== true);
    gate('cond-pd-agg', c.skip_pd !== true && c.skip_aggregated !== true); // PD-vs-AGG needs both
}
window.updateStartStepVisibility = updateStartStepVisibility;

// Restore Configuration Summary in Review & Run (step 8)
// If an optimization is running, prefer the active recipe run's config
// (direct API recipe starts bypass wizard draft storage, so ui_session_state is stale)
var _activeRunCache = null;
var _activeRunCacheTs = 0;
function _isActiveBadgeVisible() {
    var b = document.getElementById('config-summary-active-badge');
    return b && b.style.display !== 'none';
}
function _showActiveBadge(runInfo, cfg) {
    var b = document.getElementById('config-summary-active-badge');
    if (!b) return;
    var mdl = (cfg && cfg.model) || (runInfo && runInfo.model) || '?';
    var id = runInfo && runInfo.id ? ' #' + runInfo.id : '';
    var goalLbl = (cfg && cfg.goal) || (runInfo && runInfo.goal) || '';
    var isl = (cfg && cfg.isl) || (runInfo && runInfo.isl) || '?';
    var osl = (cfg && cfg.osl) || (runInfo && runInfo.osl) || '?';
    var users = (cfg && (cfg.users || cfg.num_users)) || (runInfo && (runInfo.num_users || runInfo.users)) || '?';
    var extra = [];
    if (cfg) {
        if (cfg.skip_aggregated) extra.push('skip Agg');
        if (cfg.skip_pd) extra.push('skip PD');
        if (cfg.skip_ep) extra.push('skip EP');
        if (cfg.skip_dpep) extra.push('skip D-EP');
        if (cfg.skip_pp) extra.push('skip PP');
        if (cfg.skip_tp16) extra.push('skip TP16');
        if (cfg.epp_benchmark) extra.push('EPP tuning');
        if (cfg.allow_asymmetric_tp) extra.push('asym TP');
    }
    var extraStr = extra.length ? ' · ' + extra.join(', ') : '';
    b.innerHTML = '<span style="font-weight:700;">Recipe request' + id + '</span> — showing the active run\u2019s configuration (wizard draft is stale). <span style="color:#92400e;">' + (typeof escapeHtml==='function'?escapeHtml(mdl):mdl) + ' · ' + (typeof escapeHtml==='function'?escapeHtml(String(goalLbl)):String(goalLbl)) + ' · ISL ' + isl + ' OSL ' + osl + ' c=' + users + extraStr + '</span>';
    b.style.display = '';
}
function _hideActiveBadge() {
    var b = document.getElementById('config-summary-active-badge');
    if (b) b.style.display = 'none';
}
function _applyConfigSummaryFields(cfg) {
    var isActive = cfg && cfg._isActiveRun === true;
    const goalNames = window.GOAL_NAMES || {};

    const storageClassSelect = document.getElementById('storage-class-select');

    // Update configuration summary spans — mirror the Type badge: BLIS · <Goal>
    var _baseGoal = goalNames[cfg.goal] || cfg.goal || '?';
    document.getElementById('config-summary-goal').textContent = cfg.use_blis ? 'BLIS \u00b7 ' + _baseGoal : _baseGoal;

    // Goal-aware "What Happens When You Click Start": single_test and
    // long_run don't run the sweep pipeline — hide the 12 sweep step
    // cards and show the goal-specific flow card instead.
    const isSingle = cfg.goal === 'single_test';
    const isLongRun = cfg.goal === 'long_run';
    const isCfgGen = cfg.goal === 'config_gen';
    document.querySelectorAll('.step-card.sweep-only').forEach(el => {
        el.style.display = (isSingle || isLongRun || isCfgGen) ? 'none' : '';
    });
    document.querySelectorAll('.step-card.goal-single-test').forEach(el => {
        el.style.display = isSingle ? '' : 'none';
    });
    document.querySelectorAll('.step-card.goal-long-run').forEach(el => {
        el.style.display = isLongRun ? '' : 'none';
    });
    document.querySelectorAll('.step-card.goal-config-gen').forEach(el => {
        el.style.display = isCfgGen ? '' : 'none';
    });
    if (isSingle) {
        const shape = document.getElementById('st-single-shape');
        if (shape) {
            const arch = cfg.single_test_architecture || 'aggregated';
            const tp = cfg.single_test_tp || 1;
            const reps = (cfg.single_test_replicas || 1);
            shape.textContent = `${arch} · TP${tp} × ${reps}`;
        }
    }
    if (isLongRun) {
        const cyc = document.getElementById('st-long-cycles');
        if (cyc) cyc.textContent = cfg.long_run_cycles || 10;
    }
    updateStartStepVisibility(cfg);
    document.getElementById('config-summary-model').textContent = cfg.model;
    document.getElementById('config-summary-isl').textContent = cfg.isl;
    document.getElementById('config-summary-osl').textContent = cfg.osl;
    // Parallel workload shapes: the ISL/OSL above are workload 1's shape —
    // surface how many shapes run simultaneously so the summary isn't
    // mistaken for the whole workload.
    var wlShapes = document.getElementById('config-summary-wl-shapes');
    var wlSingle = document.getElementById('config-summary-wl-single');
    var nShapes = (cfg.parallel_workloads || []).length;
    if (wlShapes) {
        if (nShapes > 1) {
            wlShapes.textContent = nShapes + ' parallel workload shapes';
            wlShapes.style.display = 'inline';
            if (wlSingle) wlSingle.style.display = 'none';
        } else {
            wlShapes.style.display = 'none';
            if (wlSingle) wlSingle.style.display = 'inline';
        }
    }
    document.getElementById('config-summary-users').textContent = cfg.users;
    document.getElementById('config-summary-duration').textContent = cfg.stop_mode === 'max_requests' ? `${cfg.max_requests} requests` : `${cfg.duration}s duration`;
    document.getElementById('config-summary-qps-mode').textContent = cfg.use_achievable_qps ? 'Sustainable Concurrency (auto-scaled)' : 'User-defined Concurrent Users';
    document.getElementById('config-summary-gpus').textContent = cfg.max_gpus || (cfg.cluster_resources && cfg.cluster_resources.total_gpus) || (config.cluster_resources && config.cluster_resources.total_gpus) || 'Not set';
    document.getElementById('config-summary-achievable-qps').textContent = cfg.use_achievable_qps ? 'Enabled' : 'Disabled';
    document.getElementById('config-summary-pvc').textContent = cfg.existing_pvc_name || 'Auto-generated';
    document.getElementById('config-summary-namespace').textContent = cfg.namespace || 'Not set';
    const lcEl = document.getElementById('config-summary-latency-constraint');
    if (lcEl) {
        lcEl.textContent = cfg.latency_constraint_enabled
            ? `${cfg.latency_constraint_ms}ms @ ${cfg.latency_constraint_percentile.toUpperCase()}`
            : 'Disabled';
    }
    const imgEl = document.getElementById('config-summary-image');
    if (imgEl) imgEl.textContent = cfg.image || document.getElementById('image-repo-input')?.value || '-';
    const schImgEl = document.getElementById('config-summary-scheduler-image');
    if (schImgEl) schImgEl.textContent = cfg.scheduler_image || document.getElementById('scheduler-image-input')?.value || '-';
    const atEl = document.getElementById('config-summary-autotune');
    if (atEl) atEl.textContent = cfg.advanced_vllm_custom_enabled ? 'Enabled' : 'Upstream Default';
    const eppEl = document.getElementById('config-summary-epp');
    if (eppEl) {
        const presetNames = { auto: 'Auto (Workload-Aware)', balanced: 'Balanced (3:2:2)', cache_optimized: 'Cache Optimized (5:1:2)', queue_balanced: 'Queue Balanced (2:2:3)', custom: 'Custom' };
        var _ev = cfg.epp_default_version;
        if (!_ev || _ev === 'auto') _ev = '3.6';
        eppEl.textContent = cfg.epp_custom_enabled ? (presetNames[cfg.epp_preset] || cfg.epp_preset) : ('Upstream Default (RHAIIS ' + _ev + ')');
    }
    const eppSmartEl = document.getElementById('config-summary-epp-smart');
    if (eppSmartEl) eppSmartEl.textContent = cfg.epp_benchmark ? 'Enabled' : 'Upstream Default';
    const tdEl = document.getElementById('config-summary-tp-depth');
    if (tdEl) {
        const labels = {1: '1 (Fast)', 2: '2 (Default)', 3: '3 (Deep)', 4: '4 (Full)'};
        tdEl.textContent = labels[cfg.tp_pair_top_n] || cfg.tp_pair_top_n;
    }
    const atpEl = document.getElementById('config-summary-asymmetric-tp');
    if (atpEl) atpEl.textContent = cfg.allow_asymmetric_tp ? 'Enabled' : 'Disabled';
    const s16El = document.getElementById('config-summary-skip-tp16');
    if (s16El) s16El.textContent = cfg.skip_tp16 !== false ? 'Yes (skip multi-node TP16)' : 'No (include TP16)';
    const loraEl = document.getElementById('config-summary-lora');
    if (loraEl) loraEl.textContent = cfg.lora_enabled ? (cfg.lora_num_adapters || 20) + ' adapters (agent-01…agent-' + String(cfg.lora_num_adapters || 20).padStart(2, '0') + ')' : 'Disabled';
    const clEl = document.getElementById('config-summary-calibrated-load');
    if (clEl) clEl.textContent = cfg.calibrated_load_enabled ? (cfg.inferencex_sweep_enabled ? 'Enabled + Concurrency Sweep' : 'Enabled') : 'Disabled';
    const ixEl = document.getElementById('config-summary-inferencex-sweep');
    if (ixEl) ixEl.textContent = cfg.inferencex_sweep_enabled ? 'Enabled' : 'Disabled';
    const csEl = document.getElementById('config-summary-cache-sweep');
    if (csEl) {
        var csParts = [];
        if (cfg.cache_sweep_enabled) csParts.push('User Concurrency');
        if (cfg.cache_sweep_use_calibrated) csParts.push('Calibrated');
        csEl.textContent = csParts.length ? csParts.join(' + ') + ' (' + (cfg.cache_sweep_mode || 'identical') + ')' : 'Disabled';
    }

    // Update recipe section spans — same BLIS · Goal as the summary above
    var _baseRecipeGoal = goalNames[cfg.goal] || cfg.goal || '?';
    document.getElementById('recipe-objective').textContent = cfg.use_blis ? 'BLIS \u00b7 ' + _baseRecipeGoal : _baseRecipeGoal;
    document.getElementById('recipe-isl').textContent = cfg.isl;
    document.getElementById('recipe-isl-stdev').textContent = cfg.isl_stdev ? ` (σ=${cfg.isl_stdev})` : '';
    document.getElementById('recipe-osl').textContent = cfg.osl;
    document.getElementById('recipe-osl-stdev').textContent = cfg.osl_stdev ? ` (σ=${cfg.osl_stdev})` : '';
    const turnsEl = document.getElementById('recipe-turns');
    if (turnsEl) turnsEl.textContent = cfg.turns > 1 ? ` × ${cfg.turns} turns` : '';
    // Users: with parallel workload shapes, the wizard's users field holds
    // workload 1's concurrency — show the total across shapes instead.
    var _wlList = cfg.parallel_workloads || [];
    var _totalUsers = _wlList.length > 1
        ? _wlList.reduce(function(a, w) { return a + (w.concurrency || 0); }, 0)
        : cfg.users;
    document.getElementById('recipe-users').textContent = _totalUsers;
    // Parallel workload shapes: list every shape that will run
    // simultaneously — the global ISL/OSL line only shows workload 1.
    var wlDetail = document.getElementById('recipe-wl-detail');
    var wlList = _wlList;
    if (wlDetail && wlList.length > 1) {
        var lines = wlList.map(function(w) {
            var isl = w.isl != null ? w.isl : (w.isl_min && w.isl_max ? w.isl_min + '–' + w.isl_max : '?');
            var _nm = (typeof escapeHtml === 'function') ? escapeHtml(w.name || 'workload') : (w.name || 'workload');
            return _nm + ': ISL ' + isl + ', OSL ' + (w.osl != null ? w.osl : '?') + ', concurrency ' + (w.concurrency || '?');
        });
        wlDetail.innerHTML = '<strong>' + wlList.length + ' parallel workload shapes</strong> (running simultaneously):<br>' +
            lines.map(function(l) { return '&nbsp;&nbsp;• ' + l; }).join('<br>');
        wlDetail.style.display = 'block';
    } else if (wlDetail) {
        wlDetail.style.display = 'none';
    }
    document.getElementById('recipe-duration').textContent = cfg.stop_mode === 'max_requests' ? `${cfg.max_requests} requests` : `${cfg.duration}s duration`;
    document.getElementById('recipe-gpus').textContent = cfg.max_gpus || (cfg.cluster_resources && cfg.cluster_resources.total_gpus) || (config.cluster_resources && config.cluster_resources.total_gpus) || 'Not set';
    document.getElementById('recipe-model').textContent = cfg.model;
}


function restoreConfigSummary() {
    // If an optimization is running and we haven't just fetched, try active run
    var _now = Date.now();
    var _useCache = _activeRunCache && (_now - _activeRunCacheTs < 5000);
    var _isRunning = false;
    try { _isRunning = typeof isOptimizationRunning === 'function' && isOptimizationRunning(); } catch(e) {}
    if (_isRunning) {
        if (_useCache && _activeRunCache.cfg) {
            _applyConfigSummaryFields(_activeRunCache.cfg);
            _showActiveBadge(_activeRunCache.run, _activeRunCache.cfg);
            return;
        }
        // Fetch active run — prefer /api/runs then /api/runs/<id>/config for full UI config
        fetch('/api/runs').then(function(r){ return r.ok ? r.json() : []; }).then(function(runs){
            var active = null;
            if (Array.isArray(runs)) {
                for (var i=0;i<runs.length;i++) { if (runs[i].status === 'running') { active = runs[i]; break; } }
            }
            if (!active || !active.id) {
                _hideActiveBadge();
                _applyConfigSummaryFields(config);
                return;
            }
            fetch('/api/runs/' + active.id + '/config').then(function(rr){ return rr.ok ? rr.json() : null; }).then(function(cfg){
                if (cfg && cfg.model) {
                    cfg._isActiveRun = true;
                    // Map API config keys to wizard config keys expected by summary
                    if (cfg.model && !cfg.model.includes('/') && active.model) cfg.model = active.model;
                    if (active.goal && !cfg.goal) cfg.goal = active.goal;
                    if (active.isl && !cfg.isl) cfg.isl = active.isl;
                    if (active.osl && !cfg.osl) cfg.osl = active.osl;
                    if (active.num_users && !cfg.users) cfg.users = active.num_users;
                    if (active.max_gpus && !cfg.max_gpus) cfg.max_gpus = active.max_gpus;
                    if (active.test_duration && !cfg.duration) cfg.duration = active.test_duration;
                    if (active.turns && !cfg.turns) cfg.turns = active.turns;
                    _activeRunCache = { run: active, cfg: cfg };
                    _activeRunCacheTs = Date.now();
                    _applyConfigSummaryFields(cfg);
                    _showActiveBadge(active, cfg);
                } else {
                    // Fallback to /api/runs row fields
                    var fallback = {
                        _isActiveRun: true,
                        model: active.model, goal: active.goal, isl: active.isl, osl: active.osl,
                        users: active.num_users, max_gpus: active.max_gpus, duration: active.test_duration,
                        turns: active.turns, isl_stdev: active.isl_stdev, osl_stdev: active.osl_stdev,
                        use_blis: active.use_blis, skip_aggregated: active.skip_aggregated, skip_pd: active.skip_pd,
                        skip_ep: active.skip_ep, skip_dpep: active.skip_dpep, skip_pp: active.skip_pp, skip_tp16: active.skip_tp16,
                        epp_benchmark: active.epp_benchmark, allow_asymmetric_tp: active.allow_asymmetric_tp, epp_preset: active.epp_preset, epp_custom_enabled: active.epp_custom_enabled, epp_default_version: active.epp_default_version,
                        advanced_vllm_custom_enabled: active.advanced_vllm_custom_enabled, prefix_cache_hit_pct: active.prefix_cache_hit_pct, workload_mode: active.workload_mode
                    };
                    _activeRunCache = { run: active, cfg: fallback };
                    _activeRunCacheTs = Date.now();
                    _applyConfigSummaryFields(fallback);
                    _showActiveBadge(active, fallback);
                }
            }).catch(function(){
                _hideActiveBadge();
                _applyConfigSummaryFields(config);
            });
        }).catch(function(){
            _hideActiveBadge();
            _applyConfigSummaryFields(config);
        });
        // Render wizard draft immediately while fetch is in flight to avoid blank flash,
        // the fetch will re-render with active data when it arrives.
        _applyConfigSummaryFields(config);
        return;
    }
    _hideActiveBadge();
    _applyConfigSummaryFields(config);
}

// Restore Test Plan UI
function restoreTestPlan() {
    const data = config.test_plan;
    if (!data || !data.can_proceed) return;

}

// Load config and restore console on page load
restoreConsole();

// Long Run: populate settings inputs from saved config
function longRunInitInputs() {
    var c = document.getElementById('long-run-cycles');
    if (c && config.long_run_cycles) c.value = config.long_run_cycles;
    var lr = document.getElementById('long-run-settings');
    if (lr) lr.style.display = config.goal === 'long_run' ? 'block' : 'none';
}
document.addEventListener('DOMContentLoaded', longRunInitInputs);

// One-line confirmation under the goal cards: what will actually run
var GOAL_SUMMARY = {
    full_coverage: 'You will compare Aggregated, PD and EP — the full benchmark; the Recommendation tab shows the winner per criterion.',
    config_gen: 'You will scan the cluster and render every deployable configuration — nothing is deployed or benchmarked.',
    single_test: 'You will deploy and benchmark one exact configuration.',
    long_run: 'You will run one deployment for N cycles to catch leaks and drift.'
};

function updateGoalSummary(goal) {
    var el = document.getElementById('goal-summary');
    if (!el) return;
    var text;
    if (config && config.use_blis) {
        var BLIS_SUMMARY = {
            full_coverage: 'Simulation (BLIS): the full configuration sweep is modelled without deploying anything — results are estimates.',
            single_test: 'Simulation (BLIS): one exact configuration is modelled — no deployment, no GPUs.',
            long_run: 'Simulation (BLIS): soak test is modelled as N cycles — no deployment, no GPUs.',
            config_gen: 'Simulation (BLIS): configurations are rendered from the simulated cluster — nothing is deployed.'
        };
        text = BLIS_SUMMARY[goal] || ('Simulation (BLIS): ' + (GOAL_SUMMARY[goal] || 'modelled without deploying — results are estimates.'));
    } else {
        text = GOAL_SUMMARY[goal] || '';
    }
    el.textContent = text;
    el.classList.toggle('has-text', !!text);
}

// Goal selection
document.querySelectorAll('[data-goal]').forEach(card => {
    card.addEventListener('click', function() {
        document.querySelectorAll('[data-goal]').forEach(c => c.classList.remove('selected'));
        this.classList.add('selected');
        // Selecting a job card clears the simulation toggle
        config.use_blis = false;
        config.blis_manual = false;
        config.goal = this.dataset.goal;
        syncBlisCards();
        updateGoalSummary(config.goal);
        updateSingleTestVisibility();
        updateBlisBlockVisibility();
        saveConfig();
        syncGoalAria();
        if (typeof loadModelGallery === 'function') loadModelGallery();
        if (typeof updateCalibrateCopy === 'function') updateCalibrateCopy();
    });
});

// BLIS simulation card selection (Goal page)
function detectBlisFabric(data) {
    if (!data || !data.nodes_detail || !data.nodes_detail.length) return null;
    var key = null;
    for (var i = 0; i < data.nodes_detail.length; i++) {
        var n = data.nodes_detail[i];
        if (!(n.gpus > 0)) continue;
        var nics = (n.nics || []).filter(function(x){
            var t = (x.type || '').toLowerCase();
            return t === 'roce' || t === 'infiniband' || t === 'rdma' || t === 'ethernet';
        });
        if (!nics.length) return null;
        var best = nics.reduce(function(a, b) { return (b.speed_gbps || 0) > (a.speed_gbps || 0) ? b : a; });
        var t = (best.type || '').toLowerCase();
        var spd = Math.round(best.speed_gbps || 0);
        var k = null;
        if (t === 'ethernet') k = 'ethernet-100gbe';
        else if (t === 'infiniband' || t === 'rdma') k = (spd >= 800 ? 'ib-800g' : 'ib-400g');
        else if (t === 'roce') k = (spd >= 800 ? 'roce-800g' : (spd >= 400 ? 'roce-400g' : 'roce-200g'));
        if (!k) return null;
        if (!key) key = k; else if (key !== k) return null;  // heterogeneous — user must pick
    }
    return key;
}
window.detectBlisFabric = detectBlisFabric;

// Keep aria-pressed in sync with the .selected class on the goal buttons
// (route cards + job cards). Cheap and idempotent — called after any toggle.
function syncGoalAria() {
    document.querySelectorAll('.goal-pressable').forEach(function (el) {
        el.setAttribute('aria-pressed', el.classList.contains('selected') ? 'true' : 'false');
    });
}
window.syncGoalAria = syncGoalAria;

function syncBlisCards() {
    var bc = document.getElementById('goal-blis-card');
    var fc = document.getElementById('goal-full-coverage-card');
    // BLIS card mirrors use_blis; the full-coverage card is the "selected"
    // route only for the sweep goal — a job card (config_gen/single_test/
    // long_run) must not leave the sweep card lit up beside it.
    var isSweep = config.goal === 'full_coverage';
    if (bc) bc.classList.toggle('selected', !!config.use_blis);
    if (fc) fc.classList.toggle('selected', !config.use_blis && isSweep);
    syncGoalAria();
}
window.syncBlisCards = syncBlisCards;

function updateBlisBlockVisibility() {
    var opts = document.getElementById('blis-options');
    if (opts) opts.style.display = config.use_blis ? 'block' : 'none';

    // BLIS: the Infrastructure step is skipped only when the user describes
    // the simulated cluster manually (no scan needed at all)
    var skipInfra = config.use_blis && config.blis_manual;
    var step2Ind = document.getElementById('step2-indicator');
    if (step2Ind) step2Ind.style.display = skipInfra ? 'none' : '';
    // Goal Continue targets Model only when Infrastructure is skipped
    var goalContinue = document.getElementById('next-step1');
    if (goalContinue) goalContinue.textContent = skipInfra ? 'Continue to Model →' : 'Continue to Infrastructure →';
    var manual = document.getElementById('blis-manual');
    var manualFields = document.getElementById('blis-manual-fields');
    if (manual) manual.checked = !!config.blis_manual;
    if (manualFields) manualFields.style.display = config.blis_manual ? 'block' : 'none';
    var manualSw = document.getElementById('blis-manual-switch');
    if (manualSw) {
        manualSw.style.background = config.blis_manual ? '#0ea5e9' : '#ccc';
        var knob = manualSw.querySelector('span');
        if (knob) knob.style.transform = config.blis_manual ? 'translateX(18px)' : 'translateX(0)';
    }

    // BLIS needs no images and no storage — the run deploys nothing at all
    var imagesCard = document.getElementById('images-card');
    var storageCard = document.getElementById('storage-card');
    if (imagesCard) imagesCard.style.display = config.use_blis ? 'none' : 'block';
    if (storageCard) storageCard.style.display = config.use_blis ? 'none' : 'block';

    var pd = document.getElementById('preview-desc-benchmark');
    var pdl = document.getElementById('preview-desc-blis');
    if (pd) pd.style.display = config.use_blis ? 'none' : '';
    if (pdl) pdl.style.display = config.use_blis ? '' : 'none';
    // Pipeline Parallelism can never be simulated — in BLIS mode the PP card
    // is unavailable (inline reason, hidden Same-node PP row); restoring on
    // BLIS-off uses the last capability verdict (unknown => leave usable).
    if (typeof window._setArchUnavailable === 'function') {
        if (config.use_blis) {
            window._setArchUnavailable('pp', 'Not simulatable in BLIS — PP is excluded from the simulated plan');
        } else {
            var ppCap = (window._archCapability && typeof window._archCapability.pp === 'boolean') ? window._archCapability.pp : null;
            window._setArchUnavailable('pp', ppCap === false ? true : null);
        }
        if (typeof window.syncArchToggles === 'function') window.syncArchToggles();
    }
    var blisBanner = document.getElementById('blis-review-banner');
    if (blisBanner) blisBanner.style.display = config.use_blis ? 'block' : 'none';

    var detected = detectBlisFabric(config.cluster_resources);
    var row = document.getElementById('blis-fabric-row');
    // Read-only display only made sense while auto-scan silently derived
    // the fabric — removed: detection happens at run start regardless;
    // show the editable dropdown only for manual entry or when detection
    // cannot resolve a fabric from the scan (heterogeneous/unknown NICs).
    if (row) row.style.display = (config.blis_manual || !detected) ? 'flex' : 'none';

    // Adopt the visible GPU-model selection when the config never captured one
    // (dropdown is preselected — onchange never fired, so config had null)
    var gpuModelSel = document.getElementById('blis-gpu-model');
    var gpuModel = config.blis_gpu_model || (gpuModelSel && gpuModelSel.value ? gpuModelSel.value : null);
    if (gpuModel && !config.blis_gpu_model) config.blis_gpu_model = gpuModel;
    if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
}
window.updateBlisBlockVisibility = updateBlisBlockVisibility;

(function() {
    var blisCard = document.getElementById('goal-blis-card');
    var fullCard = document.getElementById('goal-full-coverage-card');
    if (blisCard) {
        blisCard.addEventListener('click', function() {
            config.use_blis = true;
            config.goal = 'full_coverage';
            config.objective = 'full_coverage';
            config.optimization_goal = 'full_coverage';
            config.optimization_metric = 'full_coverage';
            syncBlisCards();
            document.querySelectorAll('[data-goal]').forEach(function(c) { c.classList.remove('selected'); });
            updateGoalSummary(config.goal);
            updateSingleTestVisibility();
            updateBlisBlockVisibility();
            saveConfig();
            if (typeof loadModelGallery === 'function') loadModelGallery();
            if (typeof updateCalibrateCopy === 'function') updateCalibrateCopy();
        });
    }
    if (fullCard) {
        fullCard.addEventListener('click', function() {
            config.use_blis = false;
            config.blis_manual = false;
            config.goal = 'full_coverage';
            config.objective = 'full_coverage';
            config.optimization_goal = 'full_coverage';
            config.optimization_metric = 'full_coverage';
            syncBlisCards();
            document.querySelectorAll('[data-goal]').forEach(function(c) { c.classList.remove('selected'); });
            fullCard.classList.add('selected');
            updateGoalSummary(config.goal);
            updateSingleTestVisibility();
            updateBlisBlockVisibility();
            saveConfig();
            if (typeof loadModelGallery === 'function') loadModelGallery();
            if (typeof updateCalibrateCopy === 'function') updateCalibrateCopy();
        });
    }
})();

// Apply GPU/node presets from cluster scan data (works with live scan or cached config.cluster_resources)
function applyGpuPresets(data) {
    if (!data) return;
    var hasPresets = data.preset_max_gpus || (data.preset_nodes && data.preset_nodes.length > 0);
    if (!hasPresets) return;

    var maxGpuSelect = document.getElementById('max-gpu-select');
    if (maxGpuSelect) {
        maxGpuSelect.innerHTML = '<option value="' + (data.preset_max_gpus || data.total_gpus) + '" selected>' + (data.preset_max_gpus || data.total_gpus) + ' GPUs</option>';
        maxGpuSelect.style.display = 'none';
        config.max_gpus = data.preset_max_gpus || data.total_gpus;
    }
    document.getElementById('node-select-group').style.display = 'none';

    var presetHtml = '<div style="background:#F0F9FA;border:1.5px solid #2A7B88;border-radius:10px;padding:16px 20px;margin-top:12px">';
    presetHtml += '<div style="font-weight:700;color:#2A7B88;font-size:0.95em;margin-bottom:8px;">⚡ Configured by Launcher</div>';
    if (data.preset_max_gpus) {
        presetHtml += '<div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;"><span style="font-size:1.2em">🎛️</span><span><strong>' + data.preset_max_gpus + ' GPUs</strong> allocated</span></div>';
    }
    if (data.preset_nodes && data.preset_nodes.length > 0) {
        presetHtml += '<div style="display:flex;align-items:flex-start;gap:8px;"><span style="font-size:1.2em">📍</span><div><strong>Pinned to ' + data.preset_nodes.length + ' node' + (data.preset_nodes.length > 1 ? 's' : '') + ':</strong>';
        data.preset_nodes.forEach(function(n) {
            presetHtml += '<div style="font-size:0.88em;color:#4A4A4A;margin-top:2px;">' + n + '</div>';
        });
        presetHtml += '</div></div>';
        document.getElementById('enable-node-select').checked = true;
        config.selected_nodes = data.preset_nodes;
    }
    presetHtml += '</div>';

    var gpuGroup = document.getElementById('max-gpu-group');
    if (gpuGroup) {
        gpuGroup.style.display = 'block';
        var existingPreset = document.getElementById('launcher-preset-card');
        if (existingPreset) existingPreset.remove();
        var presetDiv = document.createElement('div');
        presetDiv.id = 'launcher-preset-card';
        presetDiv.innerHTML = presetHtml;
        gpuGroup.appendChild(presetDiv);
        var gpuLabels = gpuGroup.querySelectorAll('h3, p, .info-label');
        gpuLabels.forEach(function(el) { el.style.display = 'none'; });
    }
}

// Single Test: show/hide deployment config and update GPU summary
var _singleTestVisLock = false;
function updateSingleTestVisibility() {
    if (_singleTestVisLock) return;
    _singleTestVisLock = true;
    // long_run reuses the single-test deployment spec section
    var isSingle = config.goal === 'single_test' || config.goal === 'long_run' || config.goal === 'config_gen';
    // config_gen: hide testing-only wizard sections (sweeps, profiling,
    // EPP calibrate/benchmark) — the generator renders configs, it runs
    // no tests
    var isCfgGen = config.goal === 'config_gen';
    document.querySelectorAll('.testing-only').forEach(function(el) {
        el.style.display = isCfgGen ? 'none' : '';
    });
    var el = document.getElementById('single-test-config');
    if (el) {
        el.style.display = isSingle ? 'block' : 'none';
    }
    var lr = document.getElementById('long-run-settings');
    if (lr) {
        lr.style.display = config.goal === 'long_run' ? 'block' : 'none';
    }
    ['sweep-tp-section', 'sweep-pd-section', 'sweep-latency-section'].forEach(function(id) {
        var s = document.getElementById(id);
        if (s) s.style.display = isSingle ? 'none' : '';
    });
    // GG2/GG3: config_gen renders YAMLs only — hide deployment-ignored sweep sections
    ['sweep-cache-section', 'pprof-section'].forEach(function(id) {
        var s = document.getElementById(id);
        if (s) s.style.display = isCfgGen ? 'none' : '';
    });
    var mcRow = document.getElementById('multi-config-sweep-row');
    if (mcRow) {
        mcRow.style.opacity = isSingle ? '0.4' : '1';
        mcRow.style.pointerEvents = isSingle ? 'none' : 'auto';
        if (isSingle) {
            config.concurrency_sweep_mode = 'architecture_aware';
            config.concurrency_sweep_all_configs = false;
            var radios = document.querySelectorAll('input[name="sweep-mode"]');
            radios.forEach(function(r) { r.checked = r.value === 'architecture_aware'; });
        }
    }
    _singleTestVisLock = false;
}

var _pendingSingleTestId = null;

function showSingleTestModal(recId) {
    if (isOptimizationRunning()) {
        document.getElementById('running-modal').classList.add('active');
        return;
    }
    var rc = (window._recConfigs || {})[recId];
    if (!rc) return;

    var arch = rc.architecture || 'aggregated';
    var tp = rc.tp || 1;
    var prefillTp = rc.prefill_tp || tp;
    var decodeTp = rc.decode_tp || tp;
    var prefillPods = rc.prefill_pods || 0;
    var decodePods = rc.decode_pods || 0;
    var replicas = rc.replicas || (rc.gpus ? Math.floor(rc.gpus / tp) : 1);
    var totalGpus = (arch === 'pd' || arch === 'ep') ? (prefillTp * prefillPods) + (decodeTp * decodePods) : tp * replicas;

    var maxGpus = config.max_gpus || (config.cluster_resources ? config.cluster_resources.total_gpus : null);
    var presetMax = config.cluster_resources ? config.cluster_resources.preset_max_gpus : null;
    var gpuLimit = presetMax || maxGpus;

    var warningEl = document.getElementById('single-test-modal-gpu-warning');
    if (gpuLimit && totalGpus > gpuLimit) {
        document.getElementById('single-test-modal-gpu-msg').textContent =
            'This configuration requires ' + totalGpus + ' GPUs but your instance is limited to ' + gpuLimit + ' GPUs.' +
            (presetMax ? ' (Set by launcher admin)' : '') +
            ' You can adjust the configuration in the wizard.';
        warningEl.style.display = 'block';
    } else {
        warningEl.style.display = 'none';
    }

    var ts = rc.test_settings || {};
    var configHtml = '<strong>Architecture:</strong> ' + arch.toUpperCase() + '<br>';
    if (arch === 'pd' || arch === 'ep') {
        configHtml += '<strong>Prefill:</strong> ' + prefillPods + ' pods × TP' + prefillTp + '<br>';
        configHtml += '<strong>Decode:</strong> ' + decodePods + ' pods × TP' + decodeTp + '<br>';
    } else {
        configHtml += '<strong>TP:</strong> ' + tp + ' &nbsp; <strong>Replicas:</strong> ' + replicas + '<br>';
    }
    configHtml += '<strong>Total GPUs:</strong> ' + totalGpus;
    if (ts.isl) configHtml += '<br><strong>Workload:</strong> ISL=' + ts.isl + ' OSL=' + (ts.osl || '?') + ' × ' + (ts.num_users || '?') + ' users';
    if (ts.prefix_cache_hit_pct) configHtml += '<br><strong>Prefix Cache:</strong> ' + ts.prefix_cache_hit_pct + '%';
    if (rc.epp_config) {
        var plugins = (rc.epp_config.plugins || {});
        var parts = [];
        if (plugins.prefix_cache) parts.push('cache:' + (plugins.prefix_cache.weight || '?'));
        if (plugins.kv_cache) parts.push('kv:' + (plugins.kv_cache.weight || '?'));
        if (plugins.queue) parts.push('queue:' + (plugins.queue.weight || '?'));
        if (parts.length) configHtml += '<br><strong>EPP Weights:</strong> ' + parts.join(', ');
    }
    document.getElementById('single-test-modal-config').innerHTML = configHtml;

    _pendingSingleTestId = recId;
    document.getElementById('single-test-modal').classList.add('active');
}


function confirmSingleTest() {
    document.getElementById('single-test-modal').classList.remove('active');
    if (!_pendingSingleTestId) return;
    var rc = (window._recConfigs || {})[_pendingSingleTestId];
    _pendingSingleTestId = null;
    if (!rc) return;

    var arch = rc.architecture || 'aggregated';
    var ts = rc.test_settings || {};

    config.goal = 'single_test';
    config.single_test_architecture = arch;
    // GG5: BLIS leak guard — report Test button must not carry BLIS into single_test with PP>1 (BLIS cannot simulate PP>1)
    if (config.use_blis) {
        var _ppGuard = rc.pp || 1;
        if (_ppGuard > 1) {
            config.use_blis = false;
            if (typeof updateBlisBlockVisibility === 'function') updateBlisBlockVisibility();
            if (typeof logToConsole === 'function') logToConsole('⚠️ BLIS disabled for single_test: PP=' + _ppGuard + ' not simulatable', 'warning');
        }
    }

    // Restore workload settings from the original test
    if (ts.isl != null) config.isl = ts.isl;
    if (ts.osl != null) config.osl = ts.osl;
    if (ts.isl_stdev != null) config.isl_stdev = ts.isl_stdev;
    if (ts.osl_stdev != null) config.osl_stdev = ts.osl_stdev;
    if (ts.isl_min != null) config.isl_min = ts.isl_min;
    if (ts.isl_max != null) config.isl_max = ts.isl_max;
    if (ts.osl_min != null) config.osl_min = ts.osl_min;
    if (ts.osl_max != null) config.osl_max = ts.osl_max;
    if (ts.num_users != null) config.users = ts.num_users;
    if (ts.turns != null) config.turns = ts.turns;
    if (ts.rate_type) config.rate_type = ts.rate_type;
    if (ts.test_duration != null) config.duration = ts.test_duration;
    if (ts.stop_mode) config.stop_mode = ts.stop_mode;
    if (ts.max_requests != null) config.max_requests = ts.max_requests;
    var isInternalDataset = ts.dataset_source && ts.dataset_source.indexOf('prefix-cache-datasets') !== -1;
    if (isInternalDataset) {
        config.workload_mode = 'synthetic';
        config.dataset_source = null;
        config.dataset_column = null;
    } else {
        if (ts.workload_mode) config.workload_mode = ts.workload_mode;
        if (ts.dataset_source) config.dataset_source = ts.dataset_source;
        if (ts.dataset_column) config.dataset_column = ts.dataset_column;
        if (ts.dataset_max_output != null) config.dataset_max_output = ts.dataset_max_output;
    }
    if (ts.prefix_cache_hit_pct != null) config.prefix_cache_hit_pct = ts.prefix_cache_hit_pct;
    if (ts.prefix_cache_mode) config.prefix_cache_mode = ts.prefix_cache_mode;
    if (ts.prefix_cache_groups) config.prefix_cache_groups = ts.prefix_cache_groups;
    if (ts.advanced_vllm) config.advanced_vllm = ts.advanced_vllm;
    if (rc.epp_config) config.epp_config = rc.epp_config;
    if (ts.tp_pair_top_n != null) config.tp_pair_top_n = ts.tp_pair_top_n;
    if (ts.pd_search_mode) config.pd_search_mode = ts.pd_search_mode;
    if (ts.use_achievable_qps != null) config.use_achievable_qps = ts.use_achievable_qps;
    if (ts.latency_constraint_enabled != null) config.latency_constraint_enabled = ts.latency_constraint_enabled;
    if (ts.latency_constraint_ms != null) config.latency_constraint_ms = ts.latency_constraint_ms;
    if (ts.latency_constraint_percentile) config.latency_constraint_percentile = ts.latency_constraint_percentile;
    if (ts.epp_preset) config.epp_preset = ts.epp_preset;
    if (ts.epp_benchmark != null) config.epp_benchmark = ts.epp_benchmark;
    if (ts.epp_max_evals != null) config.epp_max_evals = ts.epp_max_evals;

    // Set deployment config
    document.querySelectorAll('[data-goal]').forEach(function(c) { c.classList.remove('selected'); });
    var stCard = document.querySelector('[data-goal="single_test"]');
    if (stCard) stCard.classList.add('selected');

    var tp = rc.tp || 1;
    if (arch === 'pd' || arch === 'ep') {
        var ptpEl = document.getElementById('single-test-prefill-tp');
        var dtpEl = document.getElementById('single-test-decode-tp');
        var ppEl = document.getElementById('single-test-prefill-pods');
        var dpEl = document.getElementById('single-test-decode-pods');
        if (ptpEl) ptpEl.value = rc.prefill_tp || tp;
        if (dtpEl) dtpEl.value = rc.decode_tp || tp;
        if (ppEl) ppEl.value = rc.prefill_pods || 1;
        if (dpEl) dpEl.value = rc.decode_pods || 1;
    } else {
        var tpEl = document.getElementById('single-test-tp');
        var repEl = document.getElementById('single-test-replicas');
        if (tpEl) tpEl.value = tp;
        if (repEl) repEl.value = Math.floor((rc.gpus || tp) / (tp * (rc.pp && rc.pp > 1 ? rc.pp : 1)));
        config.single_test_pipeline_parallelism = rc.pp && rc.pp > 1 ? rc.pp : null;
        var stppEl = document.getElementById('single-test-pp');
        if (stppEl) stppEl.value = rc.pp && rc.pp > 1 ? rc.pp : 1;
    }

    selectSingleTestArch(arch);
    updateSingleTestVisibility();

    saveConfig();

    // Close the report overlay then navigate to workload step
    var chartsOverlay = document.getElementById('charts-overlay');
    if (chartsOverlay) chartsOverlay.classList.remove('active');

    setTimeout(function() {
        goToStep(5);
        updateUIFromConfig();
    }, 150);
}

function applyReportConfig(recId) {
    if (isOptimizationRunning()) {
        document.getElementById('running-modal').classList.add('active');
        return;
    }
    var rc = (window._recConfigs || {})[recId];
    if (!rc) { console.warn('applyReportConfig: no config for', recId, 'available:', Object.keys(window._recConfigs || {})); return; }
    console.log('applyReportConfig:', recId, rc);

    var arch = rc.architecture || 'aggregated';
    var ts = rc.test_settings || {};
    var tp = rc.tp || 1;

    // Pre-fill deployment config as starting point (keeps current goal)
    config.single_test_architecture = arch;
    if (arch === 'pd' || arch === 'ep') {
        config.single_test_prefill_tp = rc.prefill_tp || tp;
        config.single_test_decode_tp = rc.decode_tp || tp;
        config.single_test_prefill_pods = rc.prefill_pods || 1;
        config.single_test_decode_pods = rc.decode_pods || 1;
    } else {
        config.single_test_tp = tp;
        config.single_test_pipeline_parallelism = (rc.pp && rc.pp > 1) ? rc.pp : null;
        config.single_test_replicas = rc.replicas || (rc.gpus ? Math.floor(rc.gpus / (tp * (rc.pp && rc.pp > 1 ? rc.pp : 1))) : 1);
    }

    // Restore model and image (prefer per-test image over run-level)
    if (rc.model) {
        if (window._modelDownloadActive()) {
            // Never swap the model out from under an in-flight download.
            if (typeof logToConsole === 'function') {
                logToConsole('⏳ A model download is in progress — not switching the model until it finishes', 'warning');
            }
        } else {
            config.model = rc.model;
            if (typeof window.onModelSelectionChanged === 'function') window.onModelSelectionChanged();
        }
    }
    config.image = ts.image || rc.image || null;

    // Restore ALL settings — reset to test values or defaults
    // Step 3: Workload
    config.isl = ts.isl || 2048;
    config.osl = ts.osl || 512;
    config.isl_stdev = ts.isl_stdev || null;
    config.osl_stdev = ts.osl_stdev || null;
    config.isl_min = ts.isl_min || null;
    config.isl_max = ts.isl_max || null;
    config.osl_min = ts.osl_min || null;
    config.osl_max = ts.osl_max || null;
    config.users = ts.num_users || 100;
    config.rate_type = ts.rate_type || 'concurrent';
    config.turns = ts.turns || 1;
    config.prefix_cache_hit_pct = ts.prefix_cache_hit_pct || 0;
    config.prefix_cache_mode = ts.prefix_cache_mode || 'identical';
    config.prefix_cache_groups = ts.prefix_cache_groups || 5;
    config.workload_mode = ts.workload_mode || 'synthetic';
    config.dataset_source = ts.dataset_source || null;
    config.dataset_column = ts.dataset_column || null;
    config.dataset_max_output = ts.dataset_max_output || 256;

    // Step 4: Test config
    config.run_description = '';
    config.duration = ts.test_duration || 300;
    config.stop_mode = ts.stop_mode || 'duration';
    config.max_requests = ts.max_requests || null;
    config.latency_constraint_enabled = !!ts.latency_constraint_enabled;
    config.latency_constraint_ms = ts.latency_constraint_ms || 500;
    config.latency_constraint_percentile = ts.latency_constraint_percentile || 'p90';
    config.tp_pair_top_n = ts.tp_pair_top_n || 4;
    config.pd_search_mode = ts.pd_search_mode || 'smart';
    config.use_achievable_qps = !!ts.use_achievable_qps;
    config.allow_asymmetric_tp = !!ts.allow_asymmetric_tp;
    // Architecture opt-outs (skip_*) are run-level: they live in the saved
    // recipe config, stashed inside each rec entry (rc.run_config) by the
    // report tabs — NOT in the nested test_settings (ts). Read the per-entry
    // run config first, then rc itself, then ts for payloads that nest them.
    var runCfg = (rc && rc.run_config) || {};
    var pickRunFlag = function (k) {
        return runCfg[k] != null ? runCfg[k] : (rc[k] != null ? rc[k] : ts[k]);
    };
    // Only override the user's current choice when the applied run actually
    // recorded one — legacy payloads without skip keys leave it untouched.
    var restoredSkip = {};
    var asBool = function (v) { return v === true || v === 'true' || v === 1; };
    ['skip_aggregated', 'skip_pd', 'skip_ep', 'skip_dpep', 'skip_pp', 'skip_tp16'].forEach(function (k) {
        var v = pickRunFlag(k);
        if (v != null) { config[k] = asBool(v); restoredSkip[k] = true; }
    });
    // Treat the report-applied opt-outs as a deliberate choice, like a manual
    // toggle: sticky against the capability pass (which would otherwise
    // reverse a stale auto marker on the next refreshModelInfo) and clear the
    // marker so it can never hijack an applied setting. Only for arches the
    // payload actually spoke to, so hand-set sticky state is never nuked.
    [['ep', 'skip_ep'], ['dpep', 'skip_dpep'], ['pp', 'skip_pp']].forEach(function (pair) {
        if (!restoredSkip[pair[1]]) return;
        config[pair[0] + '_user_disabled'] = !!config[pair[1]];
        config[pair[0] + '_auto_disabled_for'] = null;
    });
    config.lora_enabled = !!ts.lora_enabled;
    config.lora_num_adapters = ts.lora_num_adapters || 20;
    config.cache_sweep_enabled = !!ts.cache_sweep_enabled;
    config.cache_sweep_use_calibrated = !!ts.cache_sweep_use_calibrated;
    config.cache_sweep_mode = ts.cache_sweep_mode || 'identical';
    config.cache_sweep_levels = ts.cache_sweep_levels || [0, 10, 30, 50, 70, 100];
    config.cache_sweep_groups = ts.cache_sweep_groups || 5;
    config.advanced_vllm = ts.advanced_vllm || null;
    config.advanced_vllm_custom_enabled = ts.advanced_vllm_custom_enabled != null ? !!ts.advanced_vllm_custom_enabled : (ts.advanced_vllm ? true : false);

    // Step 5: EPP
    config.epp_config = rc.epp_config || null;
    config.epp_preset = ts.epp_preset || 'balanced';
    config.epp_custom_enabled = ts.epp_custom_enabled != null ? !!ts.epp_custom_enabled : (rc.epp_config && rc.epp_config.preset !== 'default' ? true : false);
    config.epp_benchmark = ts.epp_benchmark != null ? !!ts.epp_benchmark : false;
    if (ts.epp_max_evals != null) config.epp_max_evals = ts.epp_max_evals;

    // Step 6: Infrastructure
    config.scheduler_image = null;
    config.selected_nodes = [];

    saveConfig();

    var chartsOverlay = document.getElementById('charts-overlay');
    if (chartsOverlay) chartsOverlay.classList.remove('active');

    // Save the values before selectSingleTestArch clobbers them via syncSingleTestToConfig
    var _prefillTp = config.single_test_prefill_tp;
    var _decodeTp = config.single_test_decode_tp;
    var _prefillPods = config.single_test_prefill_pods;
    var _decodePods = config.single_test_decode_pods;
    var _aggTp = config.single_test_tp;
    var _aggReplicas = config.single_test_replicas;

    setTimeout(function() {
        goToStep(1);
        updateUIFromConfig();
        selectSingleTestArch(arch);
        // Populate the deployment fields with saved values
        if (arch === 'pd' || arch === 'ep') {
            var el;
            el = document.getElementById('single-test-prefill-tp');
            if (el) el.value = _prefillTp || 1;
            el = document.getElementById('single-test-decode-tp');
            if (el) el.value = _decodeTp || 1;
            el = document.getElementById('single-test-prefill-pods');
            if (el) el.value = _prefillPods || 1;
            el = document.getElementById('single-test-decode-pods');
            if (el) el.value = _decodePods || 1;
            config.single_test_prefill_tp = _prefillTp;
            config.single_test_decode_tp = _decodeTp;
            config.single_test_prefill_pods = _prefillPods;
            config.single_test_decode_pods = _decodePods;
        } else {
            var el;
            el = document.getElementById('single-test-tp');
            if (el) el.value = _aggTp || 1;
            el = document.getElementById('single-test-replicas');
            if (el) el.value = _aggReplicas || 1;
            config.single_test_tp = _aggTp;
            config.single_test_replicas = _aggReplicas;
        }
        updateSingleTestGpuSummary();
        saveConfig();
    }, 150);
}

function selectSingleTestArch(arch) {
    arch = arch || 'aggregated';
    document.querySelectorAll('#single-test-arch-cards > div').forEach(function(c) {
        c.classList.remove('selected');
        c.style.borderColor = '#e2e8f0';
        c.style.background = '';
    });
    var card = document.querySelector('#single-test-arch-cards [data-arch="' + arch + '"]');
    if (card) {
        card.classList.add('selected');
        card.style.borderColor = '#8b5cf6';
        card.style.background = '#f5f3ff';
    }
    config.single_test_architecture = arch;
    var aggFields = document.getElementById('single-test-agg-fields');
    var pdFields = document.getElementById('single-test-pd-fields');
    if (aggFields) aggFields.style.display = arch === 'aggregated' ? 'block' : 'none';
    if (pdFields) pdFields.style.display = (arch === 'pd' || arch === 'ep') ? 'block' : 'none';
    syncSingleTestToConfig();
    updateSingleTestGpuSummary();
    saveConfig();
}

function syncSingleTestToConfig() {
    var arch = config.single_test_architecture || 'aggregated';
    if (arch === 'pd' || arch === 'ep') {
        var el;
        el = document.getElementById('single-test-prefill-tp');
        if (el) config.single_test_prefill_tp = parseInt(el.value) || 1;
        el = document.getElementById('single-test-decode-tp');
        if (el) config.single_test_decode_tp = parseInt(el.value) || 1;
        el = document.getElementById('single-test-prefill-pods');
        if (el) config.single_test_prefill_pods = parseInt(el.value) || 1;
        el = document.getElementById('single-test-decode-pods');
        if (el) config.single_test_decode_pods = parseInt(el.value) || 1;
        config.single_test_tp = null;
        config.single_test_replicas = null;
    } else {
        var el;
        el = document.getElementById('single-test-tp');
        if (el) config.single_test_tp = parseInt(el.value) || 1;
        el = document.getElementById('single-test-replicas');
        if (el) config.single_test_replicas = parseInt(el.value) || 1;
        el = document.getElementById('single-test-pp');
        if (el) config.single_test_pipeline_parallelism = Math.max(1, parseInt(el.value) || 1);
        config.single_test_prefill_tp = null;
        config.single_test_decode_tp = null;
        config.single_test_prefill_pods = null;
        config.single_test_decode_pods = null;
    }
}

function updateSingleTestGpuSummary() {
    syncSingleTestToConfig();
    var arch = config.single_test_architecture || 'aggregated';
    if (arch === 'pd' || arch === 'ep') {
        var ptpEl = document.getElementById('single-test-prefill-tp');
        var ppEl = document.getElementById('single-test-prefill-pods');
        var dtpEl = document.getElementById('single-test-decode-tp');
        var dpEl = document.getElementById('single-test-decode-pods');
        if (!ptpEl || !ppEl || !dtpEl || !dpEl) return;
        var ptp = parseInt(ptpEl.value) || 4;
        var pp = parseInt(ppEl.value) || 1;
        var dtp = parseInt(dtpEl.value) || 8;
        var dp = parseInt(dpEl.value) || 1;
        var total = (ptp * pp) + (dtp * dp);
        var el = document.getElementById('single-test-pd-gpu-summary');
        if (el) el.textContent = 'Total GPUs: ' + total + ' (' + pp + ' prefill × TP' + ptp + ' + ' + dp + ' decode × TP' + dtp + ')';
    } else {
        var tpEl = document.getElementById('single-test-tp');
        var repEl = document.getElementById('single-test-replicas');
        var ppEl = document.getElementById('single-test-pp');
        if (!tpEl || !repEl) return;
        var tp = parseInt(tpEl.value) || 4;
        var pp = ppEl ? Math.max(1, parseInt(ppEl.value) || 1) : 1;
        var reps = parseInt(repEl.value) || 1;
        var total = tp * pp * reps;
        var el = document.getElementById('single-test-gpu-summary');
        if (el) el.textContent = 'Total GPUs: ' + total + ' (' + reps + ' pods × TP' + tp + ' × PP' + pp + ')';
    }
}

['single-test-tp', 'single-test-replicas', 'single-test-pp'].forEach(function(id) {
    var el = document.getElementById(id);
    if (el) el.addEventListener('change', updateSingleTestGpuSummary);
});
['single-test-prefill-tp', 'single-test-prefill-pods', 'single-test-decode-tp', 'single-test-decode-pods'].forEach(function(id) {
    var el = document.getElementById(id);
    if (el) el.addEventListener('change', updateSingleTestGpuSummary);
});

// Image tag fetching — unified handler for engine, vllm, scheduler, sidecar
function fetchImageTags(target) {
    var repoMap = {
        'engine': 'ghcr.io/llm-d/llm-d-cuda',
        'vllm': 'docker.io/vllm/vllm-openai',
        'scheduler': 'ghcr.io/llm-d/llm-d-router-endpoint-picker',
        'sidecar': 'ghcr.io/llm-d/llm-d-router-disagg-sidecar',
    };
    var statusMap = {
        'engine': 'image-tag-status', 'vllm': 'image-tag-status',
        'scheduler': 'scheduler-tag-status', 'sidecar': 'sidecar-tag-status',
    };
    var statusEl = document.getElementById(statusMap[target] || 'image-tag-status');
    if (statusEl) { statusEl.textContent = 'Fetching tags...'; statusEl.style.color = '#0369a1'; }
    socket.emit('fetch_image_tags', { repo: repoMap[target] || repoMap.engine, target: target });
}

socket.on('image_tags_result', function(data) {
    var target = data.target || 'engine';
    var selectMap = {
        'engine': 'image-tag-select', 'vllm': 'image-tag-select',
        'scheduler': 'scheduler-tag-select', 'sidecar': 'sidecar-tag-select',
    };
    var statusMap = {
        'engine': 'image-tag-status', 'vllm': 'image-tag-status',
        'scheduler': 'scheduler-tag-status', 'sidecar': 'sidecar-tag-status',
    };
    var inputMap = {
        'engine': 'image-repo-input', 'vllm': 'image-repo-input',
        'scheduler': 'scheduler-image-input', 'sidecar': 'sidecar-image-input',
    };
    var configMap = {
        'engine': 'image', 'vllm': 'image',
        'scheduler': 'scheduler_image', 'sidecar': 'sidecar_image',
    };

    var selectEl = document.getElementById(selectMap[target]);
    var statusEl = document.getElementById(statusMap[target]);
    var inputEl = document.getElementById(inputMap[target]);

    if (data.error) {
        if (statusEl) { statusEl.textContent = 'Failed: ' + data.error; statusEl.style.color = '#dc2626'; }
        return;
    }

    var tags = data.tags || [];
    var repo = data.repo || '';
    if (statusEl) { statusEl.textContent = tags.length + ' tags found'; statusEl.style.color = '#22c55e'; }

    if (selectEl) {
        selectEl.innerHTML = '<option value="">Select a tag...</option>';
        selectEl.dataset.repo = repo;
        tags.forEach(function(tag) {
            var opt = document.createElement('option');
            opt.value = tag;
            opt.textContent = tag;
            selectEl.appendChild(opt);
        });
        // Reveal the combo; its search placeholder advertises the live count
        if (window.SelectSearch) window.SelectSearch.refresh(selectEl, 'tags');
        selectEl.onchange = function() {
            var v = this.value;
            if (v && inputEl) {
                inputEl.value = repo + ':' + v;
                config[configMap[target]] = repo + ':' + v;
                saveConfig();
            }
        };
    }
});

// Workload presets
var WORKLOAD_PRESETS = {
    // -- Chat & copilots: interactive, latency-sensitive, high volume ------
    chat: {
        // Quick Chat as it actually behaves: short FAQ-style exchanges in
        // a session, full conversation history rides along each turn.
        // ISL is the per-turn user message — ~300 mean (BurstGPT P50 ≈
        // 218, Azure conversation median ≈ 1020 full context), heavy tail
        // (stdev ≥ mean, bounds to 2500 per the real-trace P95 band);
        // the 500-token system prompt stays constant.
        isl: 300, osl: 250, isl_stdev: 250, osl_stdev: 200,
        isl_min: 30, isl_max: 2500, osl_min: 20, osl_max: 1200,
        users: 50, turns: 5,
        turn_delay: null, turn_delay_stdev: null,
        turn_delay_min: null, turn_delay_max: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 500, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    support: {
        // Support tickets: customer describes the problem over several
        // exchanges, pasting logs/errors — messages grow into the low
        // thousands of tokens. History + 1.2K company prompt rides along
        // each turn; context peaks ~5.5K at turn 6.
        isl: 300, osl: 400, isl_stdev: 250, osl_stdev: 200,
        isl_min: 15, isl_max: 2000, osl_min: 50, osl_max: 1200,
        users: 60, turns: 6,
        turn_delay: null, turn_delay_stdev: null,
        turn_delay_min: null, turn_delay_max: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 1200, prefix_count: 1,
        prefix_cache_hit_pct: 30, prefix_cache_mode: 'identical',
    },
    voice: {
        isl: 300, osl: 120, isl_stdev: 150, osl_stdev: 60,
        users: 100, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        isl_min: 30, isl_max: 2000, osl_min: 20, osl_max: 500,
        prefix_tokens: 0, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    code_complete: {
        isl: 2500, osl: 150, isl_stdev: 1500, osl_stdev: 80,
        users: 150, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 1500, prefix_count: 1,
        prefix_cache_hit_pct: 60, prefix_cache_mode: 'shared_prefix',
    },
    moderation: {
        isl: 2000, osl: 10, isl_stdev: 1000, osl_stdev: 5,
        users: 300, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 1500, prefix_count: 1,
        prefix_cache_hit_pct: 40, prefix_cache_mode: 'identical',
    },
    tutoring: {
        isl: 2000, osl: 700, isl_stdev: 800, osl_stdev: 300,
        users: 30, turns: 10,
        turn_delay: null, turn_delay_stdev: null,
        turn_delay_min: null, turn_delay_max: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 2000, prefix_count: 1,
        prefix_cache_hit_pct: 30, prefix_cache_mode: 'identical',
    },

    // -- Knowledge & documents: RAG, long docs, summarization ---------------
    rag: {
        isl: 12000, osl: 1200, isl_stdev: 6000, osl_stdev: 500,
        users: 60, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 4000, prefix_count: 5,
        prefix_cache_hit_pct: 60, prefix_cache_mode: 'multi_group', prefix_cache_groups: 5,
    },
    rag_hot: {
        isl: 8000, osl: 800, isl_stdev: 4000, osl_stdev: 250,
        users: 80, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 4000, prefix_count: 1,
        prefix_cache_hit_pct: 80, prefix_cache_mode: 'shared_prefix',
    },
    summarize: {
        isl: 20000, osl: 2500, isl_stdev: 8000, osl_stdev: 1000,
        users: 20, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 0, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    longdoc: {
        isl: 40000, osl: 1000, isl_stdev: 15000, osl_stdev: 400,
        users: 10, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 0, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    long_context: {
        isl: 90000, osl: 2000, isl_stdev: 20000, osl_stdev: 800,
        users: 10, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 0, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },

    // -- Code & agentic: repo-aware assistants and tool-calling agents ------
    code: {
        isl: 6000, osl: 1500, isl_stdev: 3000, osl_stdev: 600,
        users: 30, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 3000, prefix_count: 1,
        prefix_cache_hit_pct: 50, prefix_cache_mode: 'shared_prefix',
    },
    agentic_light: {
        isl: 2000, osl: 800, isl_stdev: 1200, osl_stdev: 400,
        isl_min: 100, isl_max: 10000, osl_min: 50, osl_max: 10000,
        users: 20, turns: 30,
        turn_delay: 15, turn_delay_stdev: 55, turn_delay_min: 1, turn_delay_max: 100,
        first_prompt_tokens: 16000, first_prompt_tokens_stdev: 8000,
        first_prompt_tokens_min: 2000, first_prompt_tokens_max: 64000,
        prefix_tokens: 3000, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    agentic_full: {
        isl: 2000, osl: 800, isl_stdev: 1200, osl_stdev: 400,
        isl_min: 100, isl_max: 10000, osl_min: 50, osl_max: 10000,
        users: 15, turns: 300,
        turn_delay: 15, turn_delay_stdev: 55, turn_delay_min: 1, turn_delay_max: 100,
        first_prompt_tokens: 160000, first_prompt_tokens_stdev: 233600,
        first_prompt_tokens_min: 10000, first_prompt_tokens_max: 990000,
        prefix_tokens: 3000, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    agentic_coding: {
        isl: 8000, osl: 1500, isl_stdev: 4000, osl_stdev: 600,
        users: 15, turns: 100,
        turn_delay: 10, turn_delay_stdev: 20, turn_delay_min: 1, turn_delay_max: 60,
        first_prompt_tokens: 64000, first_prompt_tokens_stdev: 80000,
        first_prompt_tokens_min: 8000, first_prompt_tokens_max: 350000,
        prefix_tokens: 3000, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    deep_research: {
        // Deep Research: multi-agent research fan-out. The global lane is the
        // lead orchestrator; parallel_workloads seeds the researcher and
        // synthesizer lanes against the same deployment (each with its own
        // shape and concurrency). Applying a non-multi-agent preset clears
        // the seeded lanes.
        // Global lane = lead orchestrator. Turns are global and shared by
        // every lane (per-workload turns are not in the schema), so lane
        // sizes must satisfy the 20-turn accumulation:
        // prefix + first + (turns-1) x (isl + osl) <= model context.
        // Targets 128K+ models (raw context of the final synthesizer turn
        // ~110K). On smaller models the joint clamp reduces values and the
        // banner says so — that is the honest answer for a 100K-class workload.
        isl: 2000, osl: 800, isl_stdev: 800, osl_stdev: 300,
        isl_min: 500, isl_max: 6000, osl_min: 200, osl_max: 4000,
        users: 4, turns: 20,
        turn_delay: 8, turn_delay_stdev: 6, turn_delay_min: 2, turn_delay_max: 60,
        first_prompt_tokens: 16000, first_prompt_tokens_stdev: 6000,
        first_prompt_tokens_min: 4000, first_prompt_tokens_max: 60000,
        prefix_tokens: 2500, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
        orchestrator_concurrency: 4,
        parallel_workloads: [
            { name: 'researcher-1', isl: 2000, osl: 600, isl_stdev: 800, osl_stdev: 250, concurrency: 3 },
            { name: 'researcher-2', isl: 2000, osl: 600, isl_stdev: 800, osl_stdev: 250, concurrency: 3 },
            { name: 'synthesizer', isl: 3000, osl: 2500, isl_stdev: 1000, osl_stdev: 900, concurrency: 1 },
        ],
    },
    code_review: {
        isl: 10000, osl: 2500, isl_stdev: 5000, osl_stdev: 800,
        users: 25, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 6000, prefix_count: 1,
        prefix_cache_hit_pct: 70, prefix_cache_mode: 'shared_prefix',
    },
    bug_triage: {
        isl: 15000, osl: 1500, isl_stdev: 8000, osl_stdev: 600,
        users: 20, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 8000, prefix_count: 1,
        prefix_cache_hit_pct: 50, prefix_cache_mode: 'shared_prefix',
    },
    agentx: {
        // AgentX / WekaTrace trace replay: the corpus carries conversation
        // shape, turn order, session timing and hash-block cache sharing.
        // Synthetic ISL/OSL/turns/variation are ignored — keep harmless
        // mid-size defaults. The run planner uses the trace window.
        isl: 3000, osl: 100,
        isl_stdev: null, osl_stdev: null,
        users: 30, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        first_prompt_tokens_min: null, first_prompt_tokens_max: null,
        prefix_tokens: 0, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
        use_corpus: true,
        dataset_source_mode: 'wekatrace',
    },

    // -- Domain & industry: regulated, high-stakes document work ------------
    legal: {
        isl: 30000, osl: 1500, isl_stdev: 12000, osl_stdev: 700,
        users: 8, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 0, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    medical_scribe: {
        isl: 5000, osl: 800, isl_stdev: 2000, osl_stdev: 300,
        users: 20, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 2500, prefix_count: 1,
        prefix_cache_hit_pct: 50, prefix_cache_mode: 'identical',
    },
    financial: {
        isl: 15000, osl: 1200, isl_stdev: 7000, osl_stdev: 500,
        users: 20, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 6000, prefix_count: 1,
        prefix_cache_hit_pct: 60, prefix_cache_mode: 'shared_prefix',
    },
    compliance: {
        isl: 25000, osl: 2000, isl_stdev: 10000, osl_stdev: 800,
        users: 10, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 10000, prefix_count: 1,
        prefix_cache_hit_pct: 40, prefix_cache_mode: 'shared_prefix',
    },
    fraud_decision: {
        isl: 8000, osl: 600, isl_stdev: 3000, osl_stdev: 250,
        users: 30, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 4000, prefix_count: 1,
        prefix_cache_hit_pct: 30, prefix_cache_mode: 'identical',
    },

    // -- Engineering & data: BI, SQL, synthetic data, translation -----------
    bi_sql: {
        isl: 3000, osl: 1200, isl_stdev: 1500, osl_stdev: 600,
        users: 40, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 1800, prefix_count: 1,
        prefix_cache_hit_pct: 60, prefix_cache_mode: 'shared_prefix',
    },
    synthetic_data: {
        isl: 1500, osl: 2000, isl_stdev: 800, osl_stdev: 900,
        users: 300, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 800, prefix_count: 1,
        prefix_cache_hit_pct: 50, prefix_cache_mode: 'identical',
    },
    translation: {
        isl: 2500, osl: 2500, isl_stdev: 1500, osl_stdev: 1500,
        users: 200, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 150, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },

    // -- Enterprise scale: many tenants, automated APIs, offline batch ------
    saas: {
        isl: 2000, osl: 500, isl_stdev: 800, osl_stdev: 250,
        users: 100, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 1500, prefix_count: 50,
        prefix_cache_hit_pct: 40, prefix_cache_mode: 'multi_group', prefix_cache_groups: 20,
    },
    email_triage: {
        isl: 1500, osl: 250, isl_stdev: 700, osl_stdev: 150,
        users: 100, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 1000, prefix_count: 1,
        prefix_cache_hit_pct: 40, prefix_cache_mode: 'identical',
    },
    sales_copilot: {
        isl: 6000, osl: 800, isl_stdev: 2500, osl_stdev: 300,
        users: 40, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 3500, prefix_count: 1,
        prefix_cache_hit_pct: 60, prefix_cache_mode: 'shared_prefix',
    },
    api: {
        // BurstGPT-style automated API traffic: bursty, machine-initiated,
        // short prompts, no human session timing.
        isl: 1500, osl: 400, isl_stdev: 2500, osl_stdev: 250,
        isl_min: 50, isl_max: 10000,
        users: 500, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 0, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    batch: {
        isl: 8000, osl: 2000, isl_stdev: 4000, osl_stdev: 1000,
        users: 150, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 0, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    batch_offline: {
        isl: 4000, osl: 1000, isl_stdev: 2000, osl_stdev: 500,
        users: 500, turns: null, turn_delay: null, turn_delay_stdev: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 0, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
    multiturn_chat: {
        isl: 1500, osl: 600, isl_stdev: 700, osl_stdev: 300,
        users: 50, turns: 8,
        turn_delay: null, turn_delay_stdev: null,
        turn_delay_min: null, turn_delay_max: null,
        first_prompt_tokens: null, first_prompt_tokens_stdev: null,
        prefix_tokens: 2000, prefix_count: 1,
        prefix_cache_hit_pct: 0, prefix_cache_mode: 'identical',
    },
};

function applyWorkloadPreset(name) {
    var p = WORKLOAD_PRESETS[name];
    if (!p) return;

    var fields = {
        'isl-input': 'isl', 'osl-input': 'osl',
        'isl-input-mt': 'isl', 'osl-input-mt': 'osl',
        'isl-stdev-input': 'isl_stdev', 'osl-stdev-input': 'osl_stdev',
        'isl-stdev-input-mt': 'isl_stdev', 'osl-stdev-input-mt': 'osl_stdev',
        'isl-min-input': 'isl_min', 'isl-max-input': 'isl_max',
        'osl-min-input': 'osl_min', 'osl-max-input': 'osl_max',
        'users-input': 'users',
        'turns-input': 'turns', 'turns-input-mt': 'turns',
        'turn-delay-input': 'turn_delay', 'turn-delay-input-mt': 'turn_delay',
        'turn-delay-stdev-input': 'turn_delay_stdev', 'turn-delay-stdev-input-mt': 'turn_delay_stdev',
        'turn-delay-min-input': 'turn_delay_min', 'turn-delay-min-input-mt': 'turn_delay_min',
        'turn-delay-max-input': 'turn_delay_max', 'turn-delay-max-input-mt': 'turn_delay_max',
        'first-prompt-tokens-input': 'first_prompt_tokens', 'first-prompt-tokens-input-mt': 'first_prompt_tokens',
        'first-prompt-tokens-stdev-input': 'first_prompt_tokens_stdev', 'first-prompt-tokens-stdev-input-mt': 'first_prompt_tokens_stdev',
        'first-prompt-tokens-min-input': 'first_prompt_tokens_min', 'first-prompt-tokens-min-input-mt': 'first_prompt_tokens_min',
        'first-prompt-tokens-max-input': 'first_prompt_tokens_max', 'first-prompt-tokens-max-input-mt': 'first_prompt_tokens_max',
        'prefix-tokens-input': 'prefix_tokens', 'prefix-count-input': 'prefix_count',
    };

    for (var elId in fields) {
        var key = fields[elId];
        var el = document.getElementById(elId);
        if (el) {
            var val = p[key] != null ? p[key] : '';
            el.value = val;
            config[key] = p[key] != null ? p[key] : null;
        }
    }

    // Set workload type and turns
    var isMultiTurn = !!(p.turns && p.turns > 1);
    if (typeof setWorkloadType === 'function') {
        setWorkloadType(isMultiTurn ? 'multiturn' : 'continuous', true);
    }
    var turnsToggle = document.getElementById('multi-turn-toggle');
    if (isMultiTurn) {
        config.turns = p.turns;
        if (turnsToggle && !turnsToggle.classList.contains('active')) turnsToggle.click();
    } else {
        config.turns = 1;
        if (turnsToggle && turnsToggle.classList.contains('active')) turnsToggle.click();
    }

    // Set prefix cache
    config.prefix_cache_hit_pct = p.prefix_cache_hit_pct || 0;
    var cacheSlider = document.getElementById('prefix-cache-slider');
    var cacheValue = document.getElementById('prefix-cache-value');
    if (cacheSlider) cacheSlider.value = config.prefix_cache_hit_pct;
    if (cacheValue) cacheValue.textContent = config.prefix_cache_hit_pct + '%';

    if (p.prefix_cache_mode) {
        config.prefix_cache_mode = p.prefix_cache_mode;
        var modeRadios = document.querySelectorAll('input[name="prefix-cache-mode"]');
        modeRadios.forEach(function(r) { r.checked = r.value === p.prefix_cache_mode; });
    }
    if (p.prefix_cache_groups) {
        config.prefix_cache_groups = p.prefix_cache_groups;
        var groupsSlider = document.getElementById('prefix-cache-groups-slider');
        var groupsValue = document.getElementById('prefix-cache-groups-value');
        if (groupsSlider) groupsSlider.value = p.prefix_cache_groups;
        if (groupsValue) groupsValue.textContent = p.prefix_cache_groups;
    }

    // Multi-agent lanes (Deep Research): seed orchestrator (globals) + parallel
    // researcher/synthesizer lanes; any other preset clears seeded lanes.
    if (p.parallel_workloads && Array.isArray(p.parallel_workloads)) {
        config.workload1 = {
            name: 'orchestrator',
            concurrency: p.orchestrator_concurrency != null ? p.orchestrator_concurrency : (p.users || 1),
            rate_type: null,
            prefix_tokens: p.prefix_tokens || null,
            prefix_count: p.prefix_count || null,
        };
        var lanes = [workload1FromGlobals()];
        p.parallel_workloads.forEach(function (lane, idx) {
            lanes.push({
                name: lane.name || ('agent-' + (idx + 1)),
                isl: lane.isl, osl: lane.osl,
                isl_stdev: lane.isl_stdev != null ? lane.isl_stdev : null,
                osl_stdev: lane.osl_stdev != null ? lane.osl_stdev : null,
                isl_min: lane.isl_min != null ? lane.isl_min : null,
                isl_max: lane.isl_max != null ? lane.isl_max : null,
                osl_min: lane.osl_min != null ? lane.osl_min : null,
                osl_max: lane.osl_max != null ? lane.osl_max : null,
                concurrency: lane.concurrency || 1,
                rate_type: lane.rate_type || null,
                prefix_tokens: lane.prefix_tokens != null ? lane.prefix_tokens : null,
                prefix_count: lane.prefix_count != null ? lane.prefix_count : null,
            });
        });
        config.parallel_workloads = lanes;
        // Globals go through applyModelMaxClamps later; lanes need their own clamp
        config.parallel_workloads.forEach(function (lane) { clampExtraWorkload(lane); });
        if (typeof updateWorkloadModeUI === 'function') updateWorkloadModeUI();
        if (typeof renderWorkload1Extras === 'function') renderWorkload1Extras();
        if (typeof renderExtraWorkloads === 'function') renderExtraWorkloads();
    } else if (config.parallel_workloads) {
        config.parallel_workloads = null;
        if (typeof updateWorkloadModeUI === 'function') updateWorkloadModeUI();
        if (typeof renderExtraWorkloads === 'function') renderExtraWorkloads();
    }

    // Corpus (AgentX / WekaTrace) state — enable when the preset asks for it,
    // otherwise clear any stale corpus mode so presets stay hermetic.
    var pCorpus = !!p.use_corpus;
    if (pCorpus) {
        config.dataset_source_mode = p.dataset_source_mode || 'wekatrace';
    }
    if (!!config.use_corpus !== pCorpus) {
        config.use_corpus = pCorpus;
        var ucCb = document.getElementById('use-corpus-enabled');
        var ucSw = document.getElementById('use-corpus-switch');
        if (ucCb) ucCb.checked = pCorpus;
        if (ucSw) {
            ucSw.style.background = pCorpus ? '#15803d' : '#ccc';
            var ucKnob = ucSw.querySelector('span');
            if (ucKnob) ucKnob.style.transform = pCorpus ? 'translateX(18px)' : 'translateX(0)';
        }
        var spw = document.querySelectorAll('#structured-prefix-wrapper, #structured-prefix-wrapper-mt');
        spw.forEach(function (el) { el.style.display = pCorpus ? 'none' : 'flex'; });
        var corpusSection = document.getElementById('corpus-source-section');
        if (corpusSection) corpusSection.style.display = pCorpus ? 'block' : 'none';
        if (pCorpus) {
            var corpusSelect = document.getElementById('corpus-source-select');
            if (corpusSelect) corpusSelect.value = config.dataset_source_mode;
        }
        var wtNote = document.getElementById('wekatrace-native-note');
        if (wtNote) wtNote.style.display = (pCorpus && config.dataset_source_mode === 'wekatrace') ? 'block' : 'none';
        // The corpus controls live inside Advanced — reveal them so the
        // applied trace-replay state is visible instead of hidden.
        if (pCorpus) {
            var workloadAdvanced = document.getElementById('workload-advanced');
            if (workloadAdvanced) workloadAdvanced.open = true;
        }
    }
    if (typeof updateAgentxPanelMode === 'function') updateAgentxPanelMode();

    // Open/close collapsible sections — handle both continuous and MT variants
    function setToggle(switchId, bodyId, open) {
        var sw = document.getElementById(switchId);
        var body = document.getElementById(bodyId);
        if (!sw || !body) return;
        var innerId = bodyId.replace('-body', '-inner');
        var inner = document.getElementById(innerId);
        var cbId = switchId.replace(/-mt-switch$/, '-mt-enabled').replace(/-switch$/, '-enabled');
        var cb = document.getElementById(cbId);
        var isOpen = body.style.display !== 'none';
        if (open && !isOpen) {
            body.style.display = 'block';
            if (inner) inner.style.opacity = '1';
            sw.style.background = '#15803d';
            var knob = sw.querySelector('span');
            if (knob) knob.style.transform = 'translateX(18px)';
            if (cb) cb.checked = true;
        } else if (!open && isOpen) {
            body.style.display = 'none';
            if (inner) inner.style.opacity = '0.4';
            sw.style.background = '#ccc';
            var knob2 = sw.querySelector('span');
            if (knob2) knob2.style.transform = 'translateX(0)';
            if (cb2) cb2.checked = false;
        }
    }
    var hasVariation = !!(p.isl_stdev || p.osl_stdev);
    var hasDelay = !!(p.turn_delay);
    var hasFirstPrompt = !!(p.first_prompt_tokens);
    var hasPrefixCache = !!(p.prefix_cache_hit_pct > 0);
    var isMT = isMultiTurn;
    // Continuous sections
    setToggle('length-variation-switch', 'length-variation-body', hasVariation && !isMT);
    setToggle('prefix-cache-switch', 'prefix-cache-body', hasPrefixCache && !isMT);
    // Multi-turn sections
    setToggle('length-variation-mt-switch', 'length-variation-mt-body', hasVariation && isMT);
    setToggle('turn-delay-mt-switch', 'turn-delay-mt-body', hasDelay && isMT);
    setToggle('first-prompt-mt-switch', 'first-prompt-mt-body', hasFirstPrompt && isMT);
    setToggle('prefix-cache-switch', 'prefix-cache-body', hasPrefixCache && !isMT);

    // Highlight selected preset button
    var presetBtns = document.querySelectorAll('[onclick^="applyWorkloadPreset"]');
    presetBtns.forEach(function(btn) {
        btn.style.outline = 'none';
        btn.style.boxShadow = 'none';
        btn.style.transform = 'scale(1)';
    });
    var clickedBtn = document.querySelector('[onclick="applyWorkloadPreset(\'' + name + '\')"]');
    if (clickedBtn) {
        clickedBtn.style.outline = '2px solid #6366f1';
        clickedBtn.style.boxShadow = '0 0 0 4px rgba(99,102,241,0.2)';
        clickedBtn.style.transform = 'scale(1.05)';
    }

    // Show description
    var descriptions = {
        // Chat & copilots
        chat: '💬 <strong>Quick Chat</strong> — FAQ bot, short multi-turn exchanges. 5 replies/session: ~300-token questions (real-trace median band), ~250-token answers, 500-token system prompt (context peaks ~4K), 50 concurrent sessions.',
        support: '👥 <strong>Customer Support</strong> — Troubleshooting with history and a 1.2K company prompt. 6 replies/session: ~300-token messages (pasted logs), ~400-token replies (context peaks ~5.5K), 60 concurrent sessions.',
        voice: '🎙️ <strong>Voice Assistant</strong> — Mic assistant with sub-second SLO. 300 in / 120 out, 100 concurrent users.',
        code_complete: '⌨️ <strong>Code Completion</strong> — Fill-in-the-middle at high rate. 2.5K repo-context tokens in, ~150 out, 150 users, 60% shared-prefix cache hit.',
        moderation: '🛡️ <strong>Safety / Moderation</strong> — Content filtering. 2K in, ~10 out, 300 concurrent requests. SLO: throughput.',
        tutoring: '🧑‍🎓 <strong>Tutoring</strong> — 10-turn Socratic tutoring with history. 2K in / 700 out per turn, 2K lesson-plan prefix, 30 students.',
        multiturn_chat: '🔄 <strong>Multi-turn Chat</strong> — 8-turn conversations with history (BurstGPT-style). 1.5K in / 600 out per turn, 2K shared system prompt, 50 users.',

        // Knowledge & documents
        rag: '📄 <strong>RAG / Doc QA</strong> — Retrieved docs + question (8K-16K context). 12K in / 1.2K out, 60% cache across 5 groups, 60 users.',
        rag_hot: '🔥 <strong>RAG (Hot Cache)</strong> — Same KB prefix served repeatedly. 8K in / 800 out, 80% prefix cache reuse, 80 users.',
        summarize: '📝 <strong>Summarization</strong> — Condense long reports/threads. 20K in / 2.5K out, 20 users.',
        longdoc: '📚 <strong>Long Doc QA (64K)</strong> — Monthly reports / manuals. 40K in / 1K out, 10 users.',
        long_context: '📜 <strong>Long Context (100K)</strong> — Repo dumps / book-scale docs. 90K in / 2K out, 10 users.',

        // Code & agentic
        code_review: '🛠️ <strong>Code Review</strong> — Full-file + diff review with comments. 10K in / 2.5K out, 70% prefix cache (same files re-reviewed), 25 reviewers.',
        bug_triage: '🐛 <strong>Bug Triage</strong> — Logs + stack trace + code root-cause. 15K in / 1.5K out, 50% cache, 20 engineers.',
        code: '💻 <strong>Code Assistant</strong> — IDE copilot with repo context. 6K in / 1.5K out, 30 users, 50% shared-prefix cache.',
        agentic_light: '🤖 <strong>Agentic (Light)</strong> — Tool-calling agent, 30 turns. 2K/2000-token turns, ~16K first-turn context, 15s avg tool latency, 20 sessions.',
        agentic_full: '🧠 <strong>Agentic (Full)</strong> — Long coding sessions (Nemotron). 300 turns, 160K first-turn context (repo/tools), 15s tool latency, 15 sessions.',
        agentic_coding: '👩‍💻 <strong>Agentic Coding</strong> — Repo-context coding loops, ~100 turns, ~64K first-turn context, 15 sessions.',
        deep_research: '🔬 <strong>Deep Research</strong> — Multi-agent fan-out against one deployment: a lead orchestrator (2K/800 per turn, ~16K first-turn context, 20 turns, 8s tool latency, 4 concurrent), 2 parallel researcher lanes (2K/600 each, 3 concurrent), and a synthesizer lane (3K/2.5K, 1 concurrent). All lanes accumulate turn history — needs a 128K+ context model; smaller contexts get clamped with a banner.',
        agentx: '🪃 <strong>AgentX — Trace Replay</strong> — 393 real Claude Code sessions (SemiAnalysis Weka trace): multi-turn ISL growth (p50 ~142K cumulative), native session timing, hash-block cache sharing. Synthetic settings are ignored — the trace drives the run.',

        // Enterprise scale
        legal: '⚖️ <strong>Legal Contract Review</strong> — 30K-token contracts, clause extraction and risk flags. 30K in / 1.5K out, 8 reviewers.',
        medical_scribe: '🏥 <strong>Medical Scribe</strong> — Encounter notes from transcripts. 5K in / 800 out (SOAP note), 50% template cache, 20 clinicians.',
        financial: '💰 <strong>Financial Analysis</strong> — Filings/earnings + KPI extraction. 15K in / 1.2K out, 60% cache, 20 analysts.',
        compliance: '🪪 <strong>Compliance & Audit</strong> — Policy docs vs evidence review. 25K in / 2K out, 40% cache, 10 auditors.',
        fraud_decision: '🚨 <strong>Fraud Decisioning</strong> — Alert + case context → reasoned decision. 8K in / 600 out, 30 agents.',
        bi_sql: '📊 <strong>BI / SQL Assistant</strong> — Schema + question → SQL + explanation. 3K in / 1.2K out, 60% shared-prefix cache, 40 analysts.',
        synthetic_data: '🧪 <strong>Synthetic Data Gen</strong> — Instruction/schema → generated records (2× output amplification). 1.5K in / 2K out, 300 requests.',
        translation: '🔤 <strong>Translation</strong> — Near-equal input/output, document-level. 2.5K in / 2.5K out, 200 concurrent requests.',
        email_triage: '📧 <strong>Email Triage</strong> — Inbox thread + actions (reply/route/flag). 1.5K in / 250 out, 40% cache, 100 users.',
        sales_copilot: '🎯 <strong>Sales Copilot</strong> — CRM history + call notes → outreach/talk tracks. 6K in / 800 out, 60% cache, 40 reps.',
        saas: '🏢 <strong>Multi-tenant SaaS</strong> — Shared system prompts across tenants. 2K in / 500 out, 100 users, 40% cache reuse across 20 groups.',
        api: '🌐 <strong>API (Automated)</strong> — BurstGPT-style machine traffic: bursty, no human pacing. 1.5K in / 400 out, 500 users.',
        batch: '📦 <strong>Batch / Pipeline</strong> — Offline processing, big docs, CI/CD. 8K in / 2K out, 150 concurrent requests.',
        batch_offline: '🏭 <strong>Batch Offline ×500</strong> — Offline batch inference, maximum throughput. 4K in / 1K out, 500 users. No latency SLO.',
    };
    var descEl = document.getElementById('preset-description');
    if (descEl && descriptions[name]) {
        descEl.innerHTML = descriptions[name];
        descEl.style.display = 'block';
    }

    // Presets write ISL/OSL/stdev straight into the DOM+config, bypassing the
    // model-max clamps — re-apply them so a preset can't start an unlaunchable
    // config (e.g. long_context on a 32k model).
    if (typeof applyModelMaxClamps === 'function') applyModelMaxClamps(true);
    saveConfig();
    logToConsole('Applied workload preset: ' + name, 'success');
}

// AgentX (WekaTrace) replay replaces the synthetic workload card entirely:
// the trace carries conversation shape, turn order, session timing and
// hash-block cache sharing, so every synthetic control would be dead weight —
// and misleading. Applies to both BLIS and real-GPU paths (shared wizard).
function updateAgentxPanelMode() {
    var trace = !!(config.use_corpus && (config.dataset_source_mode || 'corpus') === 'wekatrace');
    var syn = document.getElementById('synthetic-workload-panel');
    var ax = document.getElementById('agentx-trace-panel');
    // Workload Type (continuous vs multi-turn) is synthetic-shape UI — the
    // trace carries session shape, so hide it too. config.workload_type is
    // left untouched (model-info probes and the backend read it).
    var wt = document.getElementById('workload-type-card');
    var seed = document.getElementById('seed-import-card');
    if (syn) syn.style.display = trace ? 'none' : 'block';
    if (ax) ax.style.display = trace ? 'block' : 'none';
    if (wt) wt.style.display = trace ? 'none' : 'block';
    if (seed) seed.style.display = trace ? 'none' : 'block';
    var summary = document.querySelector('#workload-advanced > summary');
    if (summary) {
        summary.innerHTML = trace
            ? '🪃 Advanced settings — <strong>AgentX trace replay is active</strong> (synthetic workload settings are ignored)'
            : '⚙️ Advanced settings — fine-tune ISL/OSL, workload type, variation, corpus &amp; prefix cache';
    }
}

// "← Switch back to Synthetic Workload" on the AgentX panel: unchecks
// Use Real Text Corpus exactly as the toggle would. dataset_source_mode
// is left on 'wekatrace' so re-enabling corpus returns to AgentX.
function switchFromAgentxToSynthetic() {
    config.use_corpus = false;
    ['use-corpus-enabled', 'use-corpus-enabled-mt'].forEach(function (id) {
        var cb = document.getElementById(id); if (cb) cb.checked = false;
    });
    ['use-corpus-switch', 'use-corpus-switch-mt'].forEach(function (id) {
        var sw = document.getElementById(id);
        if (sw) { sw.style.background = '#ccc'; var k = sw.querySelector('span'); if (k) k.style.transform = 'translateX(0)'; }
    });
    ['structured-prefix-wrapper', 'structured-prefix-wrapper-mt'].forEach(function (id) {
        var el = document.getElementById(id); if (el) el.style.display = 'flex';
    });
    var cs = document.getElementById('corpus-source-section'); if (cs) cs.style.display = 'none';
    var wtNote = document.getElementById('wekatrace-native-note'); if (wtNote) wtNote.style.display = 'none';
    updateAgentxPanelMode();
    saveConfig();
}

// Load models from API
var allModels = [];

// ── Workloads editor ────────────────────────────────────────────────────────
// Workload 1 IS the main shape fields above (ISL/OSL/variation). "+" adds
// more workloads; config.parallel_workloads always holds the FULL list
// (workload 1 first, mirrored from the globals) so the backend contract
// is unchanged. null = single-workload mode.

function workload1FromGlobals() {
    var islEl = document.getElementById('isl-input');
    var oslEl = document.getElementById('osl-input');
    // Fall back to the stored workload-1 entry — an unseeded workload1
    // must never degrade [0] (the poisoning loop: mirror wrote nulls
    // into [0], the session fed them back on every subsequent save).
    var w0 = (config.parallel_workloads || [])[0] || {};
    var w1 = config.workload1 || {};
    return {
        name: w1.name || w0.name || 'workload-1',
        isl: (islEl ? parseInt(islEl.value) : null) || config.isl || 3000,
        osl: (oslEl ? parseInt(oslEl.value) : null) || config.osl || 100,
        isl_stdev: config.isl_stdev || null, osl_stdev: config.osl_stdev || null,
        isl_min: config.isl_min || null, isl_max: config.isl_max || null,
        osl_min: config.osl_min || null, osl_max: config.osl_max || null,
        concurrency: w1.concurrency || w0.concurrency || config.users || 10,
        rate_type: w1.rate_type || w0.rate_type || null,
        prefix_tokens: w1.prefix_tokens != null ? w1.prefix_tokens : (w0.prefix_tokens != null ? w0.prefix_tokens : null),
        prefix_count: w1.prefix_count != null ? w1.prefix_count : (w0.prefix_count != null ? w0.prefix_count : null)
    };
}

function setWorkload1Extra(field, value) {
    if (!config.workload1) config.workload1 = { name: 'workload-1', concurrency: null, rate_type: null, prefix_tokens: null, prefix_count: null };
    if (field === 'name' || field === 'rate_type') {
        config.workload1[field] = value || null;
    } else {
        config.workload1[field] = value === '' || isNaN(value) ? null : parseInt(value);
    }
    saveConfig();
}

function addExtraWorkload() {
    if (!config.parallel_workloads || !config.parallel_workloads.length) {
        if (!config.workload1) {
            config.workload1 = { name: 'workload-1', concurrency: config.users || 10, rate_type: null, prefix_tokens: null, prefix_count: null };
        }
        config.parallel_workloads = [workload1FromGlobals()];
    }
    config.parallel_workloads.push({
        name: 'workload-' + (config.parallel_workloads.length + 1),
        isl: 3000, osl: 100,
        isl_stdev: null, osl_stdev: null,
        isl_min: null, isl_max: null, osl_min: null, osl_max: null,
        prefix_tokens: null, prefix_count: null,
        concurrency: 10, rate_type: null
    });
    updateWorkloadModeUI();
    renderWorkload1Extras();
    renderExtraWorkloads();
    saveConfig();
}

function removeExtraWorkload(i) {
    if (!config.parallel_workloads) return;
    config.parallel_workloads.splice(i + 1, 1);
    if (config.parallel_workloads.length <= 1) {
        config.parallel_workloads = null;
    }
    updateWorkloadModeUI();
    renderExtraWorkloads();
    saveConfig();
}

// Model-max stamp lookup (same trust rule as model-info.js modelMax()).
function _extraWorkloadModelMax() {
    if (config.model_max_tokens &&
        (!config.model_max_tokens_model || config.model_max_tokens_model === config.model)) {
        return config.model_max_tokens;
    }
    return null;
}

// Clamp one extra (multi-workload) row to the model context, mirroring the
// joint effective-length budget in core/test_planner.py:
// turns × (isl + isl_stdev) + (turns−1) × (osl + osl_stdev) + prefix + 500 ≤ mm.
// Trims stdev → isl → osl greedily; no-ops when the model cap is unknown.
function clampExtraWorkload(w) {
    var mm = _extraWorkloadModelMax();
    if (!mm || !w) return;
    var multiturn = config.workload_type === 'multiturn';
    var turns = multiturn ? Math.max(1, parseInt(config.turns) || 1) : 1;
    var isl = parseInt(w.isl); if (isNaN(isl) || isl < 1) isl = 1;
    var osl = parseInt(w.osl); if (isNaN(osl) || osl < 1) osl = 1;
    var islS = parseInt(w.isl_stdev) || 0;
    var oslS = parseInt(w.osl_stdev) || 0;
    var prefix = parseInt(w.prefix_tokens) || 0;
    var overhead = 500;
    var total = function () { return turns * (isl + islS) + (turns - 1) * (osl + oslS) + prefix + overhead; };
    var over = total() - mm;
    if (over <= 0) return;
    if (islS > 0) { islS = Math.max(0, islS - Math.ceil(over / turns)); over = total() - mm; }
    if (over > 0 && turns > 1 && oslS > 0) { oslS = Math.max(0, oslS - Math.ceil(over / (turns - 1))); over = total() - mm; }
    if (over > 0 && isl > 1) { isl = Math.max(1, isl - Math.ceil(over / turns)); over = total() - mm; }
    if (over > 0) {
        var red = turns > 1 ? Math.ceil(over / (turns - 1)) : over;
        osl = Math.max(1, osl - red); over = total() - mm;
    }
    w.isl = isl; w.osl = osl; w.isl_stdev = islS; w.osl_stdev = oslS;
}

function setExtraWorkloadField(i, field, value) {
    if (!config.parallel_workloads || !config.parallel_workloads[i + 1]) return;
    if (field === 'name' || field === 'rate_type') {
        config.parallel_workloads[i + 1][field] = value || null;
    } else {
        config.parallel_workloads[i + 1][field] = value === '' || isNaN(value) ? null : parseInt(value);
    }
    clampExtraWorkload(config.parallel_workloads[i + 1]);
    saveConfig();
    renderExtraWorkloads();
}

function placeWorkload1Extras() {
    var extras = document.getElementById('workload1-extras');
    if (!extras) return;
    var isMt = config.workload_type === 'multiturn';
    var block = document.getElementById(isMt ? 'multiturn-settings' : 'continuous-settings');
    if (!block) return;
    var grid = block.querySelector('.input-grid');
    if (grid && grid.parentNode) {
        grid.parentNode.insertBefore(extras, grid.nextSibling);
    }
    var pf = document.getElementById('workload1-prefix-fields');
    if (pf) pf.style.display = isMt ? 'none' : 'contents';
}

function updateWorkloadModeUI() {
    var multi = !!(config.parallel_workloads && config.parallel_workloads.length);
    var extras = document.getElementById('extra-workloads-body');
    var note = document.getElementById('multi-workload-note');
    if (extras) extras.style.display = multi ? 'block' : 'none';
    if (note) note.style.display = multi ? 'block' : 'none';
    // workload-1's load & prefix row is always visible — the values persist
    // and take effect when additional workloads are added
    placeWorkload1Extras();
}

function renderWorkload1Extras() {
    var w = config.workload1 || {};
    var set = function (id, v) { var el = document.getElementById(id); if (el) el.value = v == null ? '' : v; };
    set('workload1-name-input', w.name || 'workload-1');
    set('workload1-concurrency-input', w.concurrency);
    set('workload1-prefix-input', w.prefix_tokens);
    set('workload1-prefix-count-input', w.prefix_count);
    var sel = document.getElementById('workload1-rate-select');
    if (sel) sel.value = w.rate_type || '';
}

function renderExtraWorkloads() {
    var body = document.getElementById('extra-workloads-body');
    if (!body) return;
    var rows = (config.parallel_workloads || []).slice(1); // workload 1 is the globals
    var html = '';
    rows.forEach(function (w, i) {
        var grp = function (field, label, value, ph, help) {
            return '<div class="input-group compact">' +
                '<label>' + label + '</label>' +
                '<input type="number" value="' + (value == null ? '' : value) + '" placeholder="' + ph + '" ' +
                'onchange="setExtraWorkloadField(' + i + ', \'' + field + '\', this.value)">' +
                (help ? '<div class="help-text">' + help + '</div>' : '') +
                '</div>';
        };
        var range = function (minF, maxF, label, minV, maxV, help) {
            return '<div class="input-group compact">' +
                '<label>' + label + '</label>' +
                '<div style="display:flex;gap:8px;align-items:center;">' +
                    '<div style="flex:1;"><div style="font-size:0.75em;color:#64748b;margin-bottom:2px;">Minimum</div>' +
                    '<input type="number" value="' + (minV == null ? '' : minV) + '" placeholder="—" style="width:100%;" onchange="setExtraWorkloadField(' + i + ', \'' + minF + '\', this.value)"></div>' +
                    '<div style="flex:1;"><div style="font-size:0.75em;color:#64748b;margin-bottom:2px;">Maximum</div>' +
                    '<input type="number" value="' + (maxV == null ? '' : maxV) + '" placeholder="—" style="width:100%;" onchange="setExtraWorkloadField(' + i + ', \'' + maxF + '\', this.value)"></div>' +
                '</div>' +
                (help ? '<div class="help-text">' + help + '</div>' : '') +
                '</div>';
        };
        var rateType = w.rate_type || '';
        html += '<div style="border:2px solid var(--rh-black);border-radius:8px;padding:16px;margin-bottom:16px;">' +
            '<div style="display:flex;align-items:center;gap:12px;margin-bottom:12px;">' +
                '<span style="font-weight:800;color:var(--rh-black);font-size:1em;">Workload ' + (i + 2) + '</span>' +
                '<input type="text" value="' + (typeof escapeHtml === 'function' ? escapeHtml(w.name || '') : String(w.name || '').replace(/[&<>"]/g, '&quot;')) + '" placeholder="workload name" ' +
                    'style="flex:1;max-width:260px;padding:8px 12px;background:#FAFAFA;border:2px solid var(--rh-gray-300);border-radius:4px;font-family:var(--font-mono);font-weight:800;color:var(--rh-red-primary);" ' +
                    'onchange="setExtraWorkloadField(' + i + ', \'' + 'name' + '\', this.value)">' +
                '<button type="button" onclick="removeExtraWorkload(' + i + ')" ' +
                    'style="background:#F5F5F5;border:2px solid var(--rh-gray-300);border-radius:4px;color:var(--rh-black);cursor:pointer;padding:8px 14px;font-weight:800;transition:border-color 0.3s ease;" ' +
                    'onmouseover="this.style.borderColor=\'var(--rh-red-primary)\'" onmouseout="this.style.borderColor=\'var(--rh-gray-300)\'">✕ Remove</button>' +
            '</div>' +
            '<div class="input-grid">' +
                grp('isl', 'Input Length (ISL)', w.isl, 'e.g. 3000', 'Average prompt tokens for this shape.') +
                grp('osl', 'Output Length (OSL)', w.osl, 'e.g. 100', 'Average reply tokens for this shape.') +
                grp('isl_stdev', 'Input Variation (σ)', w.isl_stdev, 'e.g. 1000', 'Standard deviation around the average input length.') +
                grp('osl_stdev', 'Output Variation (σ)', w.osl_stdev, 'e.g. 64', 'Standard deviation around the average output length.') +
                range('isl_min', 'isl_max', 'Input Length Range', w.isl_min, w.isl_max, 'Hard limits on input tokens. Leave empty for no limits.') +
                range('osl_min', 'osl_max', 'Output Length Range', w.osl_min, w.osl_max, 'Hard limits on output tokens. Leave empty for no limits.') +
                grp('concurrency', 'Concurrency', w.concurrency, 'e.g. 10', 'Simultaneous requests for this workload.') +
                '<div class="input-group compact"><label>Rate Type</label>' +
                    '<select onchange="setExtraWorkloadField(' + i + ', \'rate_type\', this.value)" style="width:100%;">' +
                        '<option value=""' + (rateType === '' ? ' selected' : '') + '>inherit global</option>' +
                        '<option value="concurrent"' + (rateType === 'concurrent' ? ' selected' : '') + '>Concurrent</option>' +
                        '<option value="constant"' + (rateType === 'constant' ? ' selected' : '') + '>Constant</option>' +
                        '<option value="poisson"' + (rateType === 'poisson' ? ' selected' : '') + '>Poisson</option>' +
                    '</select>' +
                    '<div class="help-text">How this workload issues requests.</div></div>' +
                (config.workload_type === 'multiturn' ? '' :
                    grp('prefix_tokens', 'Shared Prefix (tokens)', w.prefix_tokens, 'e.g. 256', 'Prefix reused across this workload' + String.fromCharCode(39) + 's requests.') +
                    grp('prefix_count', 'Prefixes', w.prefix_count, 'e.g. 1', 'Number of distinct prefix variants.')) +
            '</div>' +
        '</div>';
    });
    body.innerHTML = html;
}

function restoreWorkloadsUI() {
    var multi = !!(config.parallel_workloads && config.parallel_workloads.length);
    if (multi) {
        var w0 = config.parallel_workloads[0] || {};
        if (!config.workload1) {
            config.workload1 = {};
        }
        // Backfill null/missing values from the workload's stored data —
        // a stale session state can hold a workload1 with nulls (saved
        // before this apply), and w0 is what actually ran. Existing
        // (user-edited) values are preserved.
        if (!config.workload1.name || config.workload1.name === 'workload-1') {
            config.workload1.name = w0.name || 'workload-1';
        }
        config.workload1.concurrency = config.workload1.concurrency || w0.concurrency || config.users || 10;
        config.workload1.rate_type = config.workload1.rate_type || w0.rate_type || null;
        config.workload1.prefix_tokens = config.workload1.prefix_tokens != null ? config.workload1.prefix_tokens : (w0.prefix_tokens != null ? w0.prefix_tokens : null);
        config.workload1.prefix_count = config.workload1.prefix_count != null ? config.workload1.prefix_count : (w0.prefix_count != null ? w0.prefix_count : null);
    }
    updateWorkloadModeUI();
    renderWorkload1Extras();
    renderExtraWorkloads();
}
