// Test Plan — live grouped stage list of what this configuration will execute.
// Recompute is debounced; the plan fails soft (never blocks Next).
(function () {
    'use strict';

    var _debounce = null;
    var _lastKey = null;

    var ARCH_KEY = { aggregated: 'skip_aggregated', pd: 'skip_pd', ep: 'skip_ep', dpep: 'skip_dpep', pp: 'skip_pp' };

    // Blank out an architecture the selected model cannot run. Disables the
    // card (no clicks, no knob), shows a short inline reason, and flips
    // aria-disabled. Pass reason=null to restore the card to available.
    // Called by model-info.js once the capability verdict is known.
    // Contract: reason is polymorphic by design — null/false ⇒ available,
    // true ⇒ unavailable with the built-in per-arch text, string ⇒ unavailable
    // with that exact text (e.g. BLIS-mode PP, where the model supports PP but
    // the simulator does not). Callers: model-info.js (capability verdicts),
    // config.js (BLIS gate restore).
    window._setArchUnavailable = function (arch, reason) {
        // reason=true/false toggles with the built-in text; a string reason
        // overrides the built-in text (e.g. BLIS-mode PP: model supports PP,
        // the simulator does not)
        var reasonText = {
            ep: 'Not available — this model has no experts to shard',
            dpep: 'Not available — DeepSeek-class MoE only',
            pp: 'Not available — this architecture does not support Pipeline Parallelism',
        };
        var custom = (typeof reason === 'string') ? reason : null;
        document.querySelectorAll('.arch-pick[data-arch="' + arch + '"]').forEach(function (el) {
            var off = !!reason;
            el.disabled = off;
            el.classList.toggle('arch-pick-unavailable', off);
            el.setAttribute('aria-disabled', off ? 'true' : 'false');
            if (off) el.setAttribute('aria-checked', 'false');
            var tag = el.querySelector('.arch-pick-na');
            if (tag) {
                if (off) {
                    tag.textContent = custom || reasonText[arch] || String(reason);
                    tag.hidden = false;
                } else {
                    tag.hidden = true;
                }
            }
        });
    };


    window._testPlanComputing = true;

    window.toggleArch = function (arch, on) {
        // Unavailable architectures (capability detection) are not clickable —
        // the button is disabled, and this guard also catches programmatic calls.
        var btn = document.querySelector('.arch-pick[data-arch="' + arch + '"]');
        if (btn && btn.disabled) return;
        config[ARCH_KEY[arch]] = !on;
        if (arch === 'dpep' || arch === 'ep' || arch === 'pp') {
            // The user took over — sticky manual state that survives model
            // switches; clear any auto marker so the capability pass never
            // reverses a deliberate untick (marker means "we unticked it").
            // Applies to PP too (capability-gated via pp_supported).
            config[arch + '_user_disabled'] = !!config[ARCH_KEY[arch]];
            config[arch + '_auto_disabled_for'] = null;
        }
        saveConfig();
        window.refreshTestPlanPreview();
        window.syncArchToggles();
    };

    window.syncArchToggles = function () {
        Object.keys(ARCH_KEY).forEach(function (arch) {
            document.querySelectorAll('.arch-pick[data-arch="' + arch + '"]').forEach(function (el) {
                var on = config[ARCH_KEY[arch]] !== true;
                el.classList.toggle('active', on);
                el.setAttribute('aria-checked', on ? 'true' : 'false');
            });
        });
        if (typeof window.syncIntraNodePpToggle === 'function') window.syncIntraNodePpToggle();
        if (typeof window.syncAsymmetricTpToggle === 'function') window.syncAsymmetricTpToggle();
        if (typeof window.syncSkipTp16Toggle === 'function') window.syncSkipTp16Toggle();
    };

    window.toggleSkipTp16 = function () {
        config.skip_tp16 = !config.skip_tp16;
        // Keep the hidden compat checkbox in sync for any legacy code paths.
        var cb = document.getElementById('skip-tp16');
        if (cb) cb.checked = !!config.skip_tp16;
        if (typeof saveConfig === 'function') saveConfig();
        window.syncSkipTp16Toggle();
        window.refreshTestPlanPreview();
    };

    window.syncSkipTp16Toggle = function () {
        var card = document.getElementById('skip-tp16-card');
        var cb = document.getElementById('skip-tp16');
        var on = config.skip_tp16 !== false;  // default true (skip)
        if (card) { card.classList.toggle('active', on); card.setAttribute('aria-checked', on ? 'true' : 'false'); }
        if (cb) cb.checked = on;
    };

    window.toggleAsymmetricTp = function () {
        config.allow_asymmetric_tp = !config.allow_asymmetric_tp;
        if (!config.allow_asymmetric_tp) {
            config.asymmetric_allow_decode_gt_prefill = true;
            config.asymmetric_allow_prefill_gt_decode = true;
        }
        if (typeof saveConfig === 'function') saveConfig();
        window.syncAsymmetricTpToggle();
        window.refreshTestPlanPreview();
    };

    window.syncAsymmetricTpToggle = function () {
        var card = document.getElementById('asymmetric-tp-card');
        var cb = document.getElementById('allow-asymmetric-tp');
        var opts = document.getElementById('asymmetric-tp-options');
        var dgp = document.getElementById('asymmetric-decode-gt-prefill');
        var pgd = document.getElementById('asymmetric-prefill-gt-decode');
        var on = config.allow_asymmetric_tp === true;
        if (card) { card.classList.toggle('active', on); card.setAttribute('aria-checked', on ? 'true' : 'false'); }
        if (cb) cb.checked = on;
        if (opts) opts.style.display = on ? 'flex' : 'none';
        if (dgp) dgp.checked = config.asymmetric_allow_decode_gt_prefill !== false;
        if (pgd) pgd.checked = config.asymmetric_allow_prefill_gt_decode !== false;
    };

    // Same-node PP opt-in (default off) — visible/enabled only while the PP
    // card itself is enabled and available. Toggling invalidates the preview
    // key so the plan recomputes with/without the intra-node PP candidates.
    window.toggleIntraNodePp = function () {
        var row = document.getElementById('intra-node-pp-row');
        if (row && row.dataset.disabled === 'true') return;  // PP unticked/unavailable
        config.allow_intra_node_pp = !config.allow_intra_node_pp;
        if (typeof saveConfig === 'function') saveConfig();
        window.syncIntraNodePpToggle();
        window.refreshTestPlanPreview();
    };

    window.syncIntraNodePpToggle = function () {
        var cb = document.getElementById('intra-node-pp');
        var sw = document.getElementById('intra-node-pp-switch');
        var row = document.getElementById('intra-node-pp-row');
        if (!cb || !sw || !row) return;
        var ppBtn = document.querySelector('.arch-pick[data-arch="pp"]');
        var ppEnabled = config.skip_pp !== true && !(ppBtn && ppBtn.disabled);
        // Only visible once Pipeline Parallelism is enabled (available + not skipped)
        row.style.display = ppEnabled ? 'flex' : 'none';
        var on = !!config.allow_intra_node_pp;
        cb.checked = on;
        sw.style.background = on ? '#2563eb' : '#ccc';
        var knob = sw.querySelector('span');
        if (knob) knob.style.transform = on ? 'translateX(18px)' : 'translateX(0)';
        row.dataset.disabled = ppEnabled ? 'false' : 'true';
    };

    function _setNextEnabled(on) {
        var btn = document.getElementById('next-step4');
        window._testPlanComputing = !on;
        if (!btn) return;
        btn.disabled = !on;
        btn.style.opacity = on ? '1' : '0.5';
        btn.style.cursor = on ? 'pointer' : 'not-allowed';
        btn.textContent = on ? 'Continue to Workload →' : 'Computing test plan…';
    }
    _setNextEnabled(false);

    function _fmtDuration(s) {
        if (s == null) return '—';
        s = Math.round(s);
        var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
        if (h > 0) return h + 'h ' + (m > 0 ? m + 'm' : '');
        return m + 'm';
    }

    function _render(data) {
        var stagesEl = document.getElementById('preview-plan-stages');
        var emptyEl = document.getElementById('preview-plan-empty');
        var bannerEl = document.getElementById('preview-plan-banner');
        var omittedEl = document.getElementById('preview-plan-omitted');
        var errorEl = document.getElementById('preview-plan-error');
        var totals = data.totals || {};
        var stages = data.stages || [];

        bannerEl.style.display = (totals.uses_estimates ? 'block' : 'none');
        if (omittedEl) {
            var omitted = data.omitted || [];
            if (omitted.length) {
                omittedEl.innerHTML = '<strong>Why some architectures are not in the plan:</strong><br>' + omitted.map(function (m) { return '• ' + escapeHtml(m); }).join('<br>');
                omittedEl.style.display = 'block';
            } else {
                omittedEl.style.display = 'none';
            }
        }
        _setNextEnabled(true);
        errorEl.style.display = 'none';
        emptyEl.style.display = 'none';

        var totalTests = totals.tests || 0;
        var estDuration = totals.est_duration_s || 0;
        document.getElementById('preview-total-tests').textContent = totalTests;
        document.getElementById('preview-total-duration').textContent = _fmtDuration(estDuration);
        // GPU·hours = sum of (item GPUs × est_duration) / 3600 — approximate from stage items
        var gpuHours = (totals.est_gpu_hours != null)
            ? totals.est_gpu_hours
            : (function () {
                var gpuSec = 0;
                stages.forEach(function (st) {
                    (st.items || []).forEach(function (it) {
                        var g = it.gpus || (it.tp ? it.tp : 1);
                        gpuSec += g * (st.est_duration_s / Math.max(st.count || 1, 1));
                    });
                });
                return gpuSec / 3600;
            })();
        document.getElementById('preview-total-gpu-hours').textContent = gpuHours.toFixed(1);
        document.getElementById('preview-tp-options').textContent =
            (data.tp_options && data.tp_options.length) ? ('[' + data.tp_options.join(', ') + ']') : '—';

        var html = '';
        stages.forEach(function (st, idx) {
            var estClass = st.exactness === 'estimate' ? 'estimate' : 'exact';
            var estBadge = st.exactness === 'estimate'
                ? '<span style="background:#fef3c7;color:#92400e;border-radius:10px;padding:2px 8px;font-size:0.7em;font-weight:700;margin-left:8px;">estimate</span>'
                : '';
            html += '<div class="preview-stage" style="border:2px solid #e2e8f0;border-radius:12px;margin-bottom:12px;overflow:hidden;">';
            html += '<div class="preview-stage-header" style="display:flex;align-items:center;justify-content:space-between;padding:12px 16px;background:#f8fafc;cursor:pointer;" onclick="document.getElementById(\'preview-stage-body-' + idx + '\').style.display=document.getElementById(\'preview-stage-body-' + idx + '\').style.display===\'none\'?\'block\':\'none\'">';
            html += '<div><span style="font-weight:700;color:#1e293b;">' + escapeHtml(st.name || 'Stage') + '</span>' + estBadge + '</div>';
            html += '<div style="display:flex;gap:14px;align-items:center;">';
            html += '<span style="font-size:0.85em;color:#475569;"><strong>' + (st.count || 0) + '</strong> tests</span>';
            html += '<span style="font-size:0.85em;color:#475569;"><strong>' + _fmtDuration(st.est_duration_s) + '</strong></span>';
            html += '<span style="font-size:1.1em;color:#64748b;">▾</span></div></div>';
            html += '<div id="preview-stage-body-' + idx + '" style="padding:10px 16px;display:none;">';
            if (st.detail) {
                html += '<div style="font-size:0.78em;color:#64748b;margin-bottom:8px;">' + escapeHtml(st.detail) + '</div>';
            }
            (st.items || []).forEach(function (it) {
                html += '<div style="font-family:var(--font-mono,monospace);font-size:0.82em;color:#334155;padding:3px 0;border-bottom:1px dashed #e2e8f0;">' +
                    escapeHtml(it.label || '') + '</div>';
            });
            html += '</div></div>';
        });
        stagesEl.innerHTML = html;
        stagesEl.style.display = 'block';
    }

    function _renderError(message) {
        var emptyEl = document.getElementById('preview-plan-empty');
        var stagesEl = document.getElementById('preview-plan-stages');
        var bannerEl = document.getElementById('preview-plan-banner');
        var omittedEl = document.getElementById('preview-plan-omitted');
        var errorEl = document.getElementById('preview-plan-error');
        if (omittedEl) omittedEl.style.display = 'none';
        emptyEl.style.display = 'none';
        stagesEl.style.display = 'none';
        bannerEl.style.display = 'none';
        _setNextEnabled(true);
        // Don't leave the previous run's numbers on screen looking authoritative
        ['preview-total-tests', 'preview-total-duration', 'preview-total-gpu-hours', 'preview-tp-options'].forEach(function (id) {
            var el = document.getElementById(id);
            if (el) el.textContent = '–';
        });
        errorEl.textContent = message || 'Test plan unavailable — estimates could not be computed. Start remains available.';
        errorEl.style.display = 'block';
    }

    function _domInt(id) {
        var el = document.getElementById(id);
        if (!el) return null;
        var v = parseInt(el.value);
        return isNaN(v) ? null : v;
    }

    function _computeKey() {
        try {
            // Read DOM where possible so the key changes on every edit,
            // even before wizard.js flushes to config
            return JSON.stringify({
                m: config.model,
                i: _domInt('isl-input') != null ? _domInt('isl-input') : config.isl,
                o: _domInt('osl-input') != null ? _domInt('osl-input') : config.osl,
                i2: _domInt('isl-input-mt'), o2: _domInt('osl-input-mt'),
                isd: _domInt('isl-stdev-input') != null ? _domInt('isl-stdev-input') : config.isl_stdev,
                osd: _domInt('osl-stdev-input') != null ? _domInt('osl-stdev-input') : config.osl_stdev,
                imin: _domInt('isl-min-input'), imax: _domInt('isl-max-input'),
                omin: _domInt('osl-min-input'), omax: _domInt('osl-max-input'),
                t: _domInt('turns-input-mt') != null ? _domInt('turns-input-mt') : config.turns,
                u: _domInt('users-input') != null ? _domInt('users-input') : config.users,
                d: _domInt('duration-input') != null ? _domInt('duration-input') : config.duration,
                tp_top_n: config.tp_pair_top_n,
                fused: config.goal, mode: config.workload_mode,
                pd: config.pd_search_mode, asym: !!config.allow_asymmetric_tp,
                epp: [config.epp_benchmark, config.epp_max_evals, config.epp_calibrate_affinity, config.epp_preset],
                pf: config.prefix_tokens, pc: config.prefix_count,
                pth: config.prefix_cache_hit_pct, pmc: config.prefix_cache_mode, pgc: config.prefix_cache_groups,
                lat: [config.latency_constraint_enabled, config.latency_constraint_ms, config.latency_constraint_percentile],
                loraOn: !!config.lora_enabled,
                loraMode: config.lora_benchmark_mode,
                skip16: config.skip_tp16 !== false,
                skipArch: [!!config.skip_aggregated, !!config.skip_pd, !!config.skip_ep, !!config.skip_dpep, !!config.skip_pp],
                intraNodePp: !!config.allow_intra_node_pp,
                // Jobs-morph + advanced-vLLM sizing knobs
                sta: config.single_test_architecture, stp: config.single_test_tp,
                sr: config.single_test_replicas, spp: config.single_test_pipeline_parallelism,
                spt: config.single_test_prefill_tp, std: config.single_test_decode_tp,
                sprp: config.single_test_prefill_pods, sddp: config.single_test_decode_pods,
                lrc: config.long_run_cycles,
                lora: [config.lora_sweep_enabled, config.lora_sweep_count, config.lora_sweep_levels],
                cs: [config.inferencex_sweep_enabled, config.concurrency_sweep_count, config.concurrency_sweep_levels],
                hs: [config.cache_sweep_enabled, config.cache_sweep_count, config.cache_sweep_levels, config.cache_sweep_use_calibrated],
                adv: config.advanced_vllm || {},
                // BLIS simulation state — toggling must invalidate the preview
                blis: [!!config.use_blis, !!config.blis_manual, config.blis_cluster_nodes,
                       config.blis_gpus_per_node, config.blis_gpu_model,
                       config.blis_host_memory_gb, config.blis_fabric],
            });
        } catch (e) { return String(Date.now()); }
    }

    var _previewRetry = null;
    var _previewResponseTimer = null;

    function _clearResponseTimer() {
        if (_previewResponseTimer) { clearTimeout(_previewResponseTimer); _previewResponseTimer = null; }
    }

    function _armResponseTimer() {
        // A socket that looks connected but never emits preview_test_plan_result
        // (half-open after a deploy/restart) must not strand the wizard either:
        // give up after 20s — Next stays enabled and the totals stay blanked.
        _clearResponseTimer();
        _previewResponseTimer = setTimeout(function () {
            _previewResponseTimer = null;
            _lastKey = null;
            _renderError('Test plan did not respond — the server may have restarted. Start remains available; toggle an option or hard-refresh (Cmd+Shift+R) to retry.');
        }, 20000);
    }

    function _emitIfConnected() {
        if (typeof socket === 'undefined' || !socket || !socket.connected) return false;
        if (_previewRetry) { clearInterval(_previewRetry); _previewRetry = null; }
        var emptyEl = document.getElementById('preview-plan-empty');
        var stagesEl = document.getElementById('preview-plan-stages');
        if (emptyEl) emptyEl.style.display = 'block';
        if (stagesEl) stagesEl.style.display = 'none';
        socket.emit('preview_test_plan', JSON.parse(JSON.stringify(config)));
        _armResponseTimer();
        return true;
    }

    window.rebuildTestPlan = function () {
        // Explicit user request — bypass the _lastKey dedupe even if nothing
        // appears to have changed (e.g. server-side cache stale after a toggle
        // that the key doesn't cover, or a previous error left the preview blank).
        var btn = document.getElementById('rebuild-test-plan-btn');
        if (btn) { btn.disabled = true; btn.style.opacity = '0.6'; btn.textContent = 'Rebuilding…'; setTimeout(function(){ if(btn){btn.disabled=false;btn.style.opacity='1';btn.textContent='🔄 Rebuild Test Plan';}}, 1800); }
        _lastKey = null;
        if (_debounce) { clearTimeout(_debounce); _debounce = null; }
        if (_previewResponseTimer) { clearTimeout(_previewResponseTimer); _previewResponseTimer = null; }
        document.getElementById('preview-plan-error').style.display = 'none';
        window.refreshTestPlanPreview();
    };
    window.refreshTestPlanPreview = function () {
        if (_debounce) clearTimeout(_debounce);
        _debounce = setTimeout(function () {
            var key = _computeKey();
            if (key === _lastKey) { return; }
            _setNextEnabled(false);
            if (_emitIfConnected()) {
                _lastKey = key;
                return;
            }
            // No live socket right now — nudge a reconnect and retry for ~9s
            // instead of instantly bannering. The 'connect' handler below also
            // forces a recompute the moment we're back.
            _lastKey = null;
            if (typeof socket !== 'undefined' && socket && typeof socket.connect === 'function') {
                try { socket.connect(); } catch (e) { /* reconnect happens anyway on the client */ }
            }
            if (_previewRetry) clearInterval(_previewRetry);
            var waited = 0;
            _previewRetry = setInterval(function () {
                waited += 1;
                if (_emitIfConnected()) { _lastKey = key; return; }
                if (waited >= 6) {
                    clearInterval(_previewRetry); _previewRetry = null;
                    _renderError('Test plan lost its server connection — reconnecting… If this does not recover, hard-refresh (Cmd+Shift+R). Start remains available.');
                }
            }, 1500);
        }, 500);
    };

    if (typeof socket !== 'undefined') {
        socket.on('preview_test_plan_result', function (data) {
            _clearResponseTimer();
            if (!data || data.error || !Array.isArray(data.stages)) {
                _renderError(data && data.error ? data.error : undefined);
                return;
            }
            _render(data);
        });
        socket.on('connect', function () {
            // Connection came back (deploy restart, idle timeout, network blip)
            // — discard any stale key and redo the pending compute.
            _lastKey = null;
            window.refreshTestPlanPreview();
        });
    }

    // Catch-all: many sizing switches flip programmatically via inline
    // onclick handlers (never firing input/change on themselves). A
    // document-level change listener + 500ms debounce + key-compare
    // dedupe keeps the preview fresh without touching every handler.
    document.addEventListener('change', window.refreshTestPlanPreview);

    // Recompute triggers: model/workload/test-config edits
    [
        'isl-input', 'osl-input', 'isl-input-mt', 'osl-input-mt',
        'isl-stdev-input', 'osl-stdev-input', 'isl-stdev-input-mt', 'osl-stdev-input-mt',
        'isl-min-input', 'isl-max-input', 'osl-min-input', 'osl-max-input',
        'turns-input', 'turns-input-mt',
        'users-input', 'duration-input',
        'prefix-cache-slider', 'prefix-cache-slider-mt',
        'prefix-tokens-input', 'prefix-count-input',
        'skip-tp16', 'pd-search-smart', 'pd-search-exhaustive',
        'single-test-tp', 'single-test-replicas', 'single-test-prefill-tp', 'single-test-decode-tp',
        'single-test-prefill-pods', 'single-test-decode-pods',
        'long-run-cycles',
        'lora-sweep-count', 'lora-sweep-levels', 'concurrency-sweep-count', 'cache-sweep-count',
        'lora-enabled', 'latency-constraint-enabled',
    ].forEach(function (id) {
        var el = document.getElementById(id);
        if (el) {
            el.addEventListener('input', window.refreshTestPlanPreview);
            el.addEventListener('change', window.refreshTestPlanPreview);
        }
    });
    if (typeof socket !== 'undefined') {
        // Node re-scan invalidates the cluster-sized enumeration
        socket.on('cluster_scan_result', function () {
            // Re-scan: force recompute — server may still hold a stale 120s entry
            _lastKey = null;
            window.refreshTestPlanPreview();
        });
    }
})();
