// Model info — fetch /api/model-info for the selected model, show the
// detected architecture and max context, and clamp every workload input so
// ISL + OSL (and their ranges) can never exceed the model's context.
(function () {
    'use strict';

    var info = null;   // last /api/model-info response for config.model
    var fetchSeq = 0;

    function clampInt(v, lo, hi) {
        v = parseInt(v);
        if (isNaN(v)) return lo;
        return Math.max(lo, Math.min(hi, v));
    }

    function _domInt(id) {
        var el = document.getElementById(id);
        if (!el) return null;
        var v = parseInt(el.value);
        return isNaN(v) ? null : v;
    }

    function modelMax() {
        if (info && info.known && info.max_position_embeddings) {
            return info.max_position_embeddings;
        }
        // Persisted by refreshModelInfo() for synchronous clamps on restore —
        // only trusted when stamped for this exact model (legacy saves lack
        // the stamp; they are trusted as a best effort).
        if (config && config.model_max_tokens) {
            if (!config.model_max_tokens_model || config.model_max_tokens_model === config.model) {
                return config.model_max_tokens;
            }
        }
        return null;
    }

    // Set max attributes on a list of element ids (no-ops for missing ids).
    function setMax(ids, cap) {
        ids.forEach(function (id) {
            var el = document.getElementById(id);
            if (el) el.max = cap;
        });
    }

    // Clamp one numeric config/input pair (or just the input if config key differs).
    function clampInput(id, configKey, lo, hi) {
        var el = document.getElementById(id);
        if (!el) return;
        var raw = _domInt(id);
        if (raw == null) { if (config[configKey] != null) config[configKey] = clampInt(config[configKey], lo, hi); el.value = config[configKey] != null ? config[configKey] : ''; return; }
        var clamped = clampInt(raw, lo, hi);
        el.value = clamped;
        if (config[configKey] !== clamped) config[configKey] = clamped;
    }

    function setBanner(text) {
        var banner = document.getElementById('model-max-banner');
        if (!banner) return;
        if (!text) { banner.style.display = 'none'; return; }
        banner.textContent = text;
        banner.style.display = 'block';
    }

    // Apply the model max to every workload input on the page.
    window.applyModelMaxClamps = function (fromUser) {
        var mm = modelMax();
        if (!mm) { if (fromUser) setBanner(null); return false; }
        var mtActiveProbe = config.workload_type === 'multiturn' || (config.turns != null && config.turns > 1);
        var turns = mtActiveProbe ? clampInt(_domInt('turns-input-mt') || config.turns || 1, 1, 540) : 1;
        var prefix = parseInt(config.prefix_tokens || 0) || 0;
        var overhead = 500;
        // Multi-turn when the workload is multiturn (selector or saved turns) —
        // NOT when the collapsible turns panel merely shows expanded (that
        // checkbox defaults unchecked and is never restored from config).
        var mtActive = mtActiveProbe;

        var clamped = false;
        var bannerText = null;

        if (mtActive) {
            // Per-turn ceiling: turns × ISL + (turns−1) × OSL + prefix + overhead ≤ mm
            // → ISL ≤ (mm − overhead − prefix − (turns−1) × OSL) / turns
            var rawIslMt = _domInt('isl-input-mt') != null ? _domInt('isl-input-mt') : (config.isl || 3000);
            var rawOslMt = _domInt('osl-input-mt') != null ? _domInt('osl-input-mt') : (config.osl || 100);
            var perTurnIsls = Math.max(1, Math.floor((mm - overhead - prefix - (turns - 1) * rawOslMt) / turns));
            var islMt = clampInt(rawIslMt, 1, perTurnIsls);
            var oslMt = clampInt(rawOslMt, 1, Math.floor((mm - overhead - prefix - turns * islMt) / (turns - 1)));
            setMax(['isl-input-mt', 'isl-stdev-input-mt', 'isl-max-input', 'isl-min-input', 'isl-max-input-mt', 'isl-min-input-mt'], perTurnIsls);
            setMax(['osl-input-mt', 'osl-stdev-input-mt', 'osl-max-input', 'osl-min-input', 'osl-max-input-mt', 'osl-min-input-mt'], Math.max(1, mm - islMt - 1));
            var mtIslEl = document.getElementById('isl-input-mt');
            var mtOslEl = document.getElementById('osl-input-mt');
            if (mtIslEl) mtIslEl.value = islMt;
            if (mtOslEl) mtOslEl.value = oslMt;
            if (config.isl !== islMt) config.isl = islMt;
            if (config.osl !== oslMt) config.osl = oslMt;
            clamped = (islMt !== rawIslMt) || (oslMt !== rawOslMt);
            if (clamped) {
                var total = (islMt * turns + oslMt * (turns - 1) + prefix + overhead).toLocaleString();
                bannerText = '⚠ Multi-turn context exceeds model max — clamped to ' + total +
                    ' tokens (' + turns + ' turns × ISL ' + islMt.toLocaleString() + ').';
            }
            // Clamp the stdev/min/max inputs against per-turn ceiling
            clampInput('isl-stdev-input-mt', 'isl_stdev', 0, perTurnIsls);
            clampInput('osl-stdev-input-mt', 'osl_stdev', 0, Math.max(1, mm - islMt - 1));
            clampInput('isl-max-input', 'isl_max', 1, perTurnIsls);
            clampInput('osl-max-input', 'osl_max', 1, Math.max(1, mm - islMt - 1));
            clampInput('isl-min-input', 'isl_min', 1, perTurnIsls);
            clampInput('osl-min-input', 'osl_min', 1, Math.max(1, mm - islMt - 1));
            clampInput('isl-max-input-mt', 'isl_max', 1, perTurnIsls);
            clampInput('osl-max-input-mt', 'osl_max', 1, Math.max(1, mm - islMt - 1));
            clampInput('isl-min-input-mt', 'isl_min', 1, perTurnIsls);
            clampInput('osl-min-input-mt', 'osl_min', 1, Math.max(1, mm - islMt - 1));
        } else {
            // Single-turn: ISL + OSL ≤ mm − 1
            var rawIsl0 = _domInt('isl-input') != null ? _domInt('isl-input') : (config.isl || 3000);
            var rawOsl0 = _domInt('osl-input') != null ? _domInt('osl-input') : (config.osl || 100);
            var osl0 = clampInt(rawOsl0, 1, mm - 1);
            var isl0 = clampInt(rawIsl0, 1, mm - osl0 - 1);
            osl0 = clampInt(osl0, 1, mm - isl0 - 1);
            setMax(['isl-input', 'isl-stdev-input', 'isl-stdev-input-mt', 'isl-max-input', 'isl-min-input', 'isl-max-input-mt', 'isl-min-input-mt'], mm - osl0 - 1);
            setMax(['osl-input', 'osl-stdev-input', 'osl-stdev-input-mt', 'osl-max-input', 'osl-min-input', 'osl-max-input-mt', 'osl-min-input-mt'], mm - isl0 - 1);
            var islEl = document.getElementById('isl-input');
            var oslEl = document.getElementById('osl-input');
            if (islEl) islEl.value = isl0;
            if (oslEl) oslEl.value = osl0;
            if (config.isl !== isl0) config.isl = isl0;
            if (config.osl !== osl0) config.osl = osl0;
            clamped = (isl0 !== rawIsl0) || (osl0 !== rawOsl0);
            if (clamped) {
                bannerText = '⚠ Clamped to model max — ' + (isl0 + osl0).toLocaleString() +
                    ' tokens total (ISL ' + isl0.toLocaleString() + ' + OSL ' + osl0.toLocaleString() + ').';
            }
            clampInput('isl-stdev-input', 'isl_stdev', 0, mm - osl0 - 1);
            clampInput('isl-stdev-input-mt', 'isl_stdev', 0, mm - osl0 - 1);
            clampInput('osl-stdev-input', 'osl_stdev', 0, mm - isl0 - 1);
            clampInput('osl-stdev-input-mt', 'osl_stdev', 0, mm - isl0 - 1);
            clampInput('isl-max-input', 'isl_max', 1, mm - osl0 - 1);
            clampInput('osl-max-input', 'osl_max', 1, mm - isl0 - 1);
            clampInput('isl-min-input', 'isl_min', 1, mm - osl0 - 1);
            clampInput('osl-min-input', 'osl_min', 1, mm - isl0 - 1);
            clampInput('isl-max-input-mt', 'isl_max', 1, mm - osl0 - 1);
            clampInput('osl-max-input-mt', 'osl_max', 1, mm - isl0 - 1);
            clampInput('isl-min-input-mt', 'isl_min', 1, mm - osl0 - 1);
            clampInput('osl-min-input-mt', 'osl_min', 1, mm - isl0 - 1);
        }

        // Joint effective-length budget — mirror of the blocking check in
        // core/test_planner.py: turns × (isl + isl_stdev) + (turns−1) × (osl +
        // osl_stdev) + prefix + overhead ≤ model max. The branches above clamp
        // mean and stdev independently, which lets isl + isl_stdev exceed the
        // model context (run 494 failed at launch with ISL=46767 on a 32k model).
        // Tighten the pair here and surface it at selection time.
        var jIds = mtActive
            ? { isl: 'isl-input-mt', osl: 'osl-input-mt', islS: 'isl-stdev-input-mt', oslS: 'osl-stdev-input-mt' }
            : { isl: 'isl-input', osl: 'osl-input', islS: 'isl-stdev-input', oslS: 'osl-stdev-input' };
        var jIslS = _domInt(jIds.islS), jOslS = _domInt(jIds.oslS);
        var jIsl = _domInt(jIds.isl), jOsl = _domInt(jIds.osl);
        if (jIsl == null) jIsl = parseInt(config.isl) || 3000;
        if (jOsl == null) jOsl = parseInt(config.osl) || 100;
        if (jIslS == null) jIslS = parseInt(config.isl_stdev) || 0;
        if (jOslS == null) jOslS = parseInt(config.osl_stdev) || 0;
        var jSet = function (el, v) { if (el) el.value = v; };
        var jIslEl = document.getElementById(jIds.isl);
        var jOslEl = document.getElementById(jIds.osl);
        var jIslSEl = document.getElementById(jIds.islS);
        var jOslSEl = document.getElementById(jIds.oslS);
        var jTotal = function () {
            return turns * (jIsl + jIslS) + (turns - 1) * (jOsl + jOslS) + prefix + overhead;
        };
        var jOverflow = jTotal() - mm;
        if (jOverflow > 0) {
            if (jIslS > 0) {
                jIslS = Math.max(0, jIslS - Math.ceil(jOverflow / turns));
                jOverflow = jTotal() - mm;
            }
            if (jOverflow > 0 && turns > 1 && jOslS > 0) {
                jOslS = Math.max(0, jOslS - Math.ceil(jOverflow / (turns - 1)));
                jOverflow = jTotal() - mm;
            }
            if (jOverflow > 0 && jIsl > 1) {
                jIsl = Math.max(1, jIsl - Math.ceil(jOverflow / turns));
                jOverflow = jTotal() - mm;
            }
            if (jOverflow > 0) {
                var jRed = turns > 1 ? Math.ceil(jOverflow / (turns - 1)) : jOverflow;
                jOsl = Math.max(1, jOsl - jRed);
                jOverflow = jTotal() - mm;
            }
            var jStillOver = jOverflow > 0;
            jSet(jIslEl, jIsl); jSet(jOslEl, jOsl); jSet(jIslSEl, jIslS); jSet(jOslSEl, jOslS);
            if (config.isl !== jIsl) config.isl = jIsl;
            if (config.osl !== jOsl) config.osl = jOsl;
            if (config.isl_stdev !== jIslS) config.isl_stdev = jIslS;
            if (config.osl_stdev !== jOslS) config.osl_stdev = jOslS;
            var jFit = jTotal().toLocaleString();
            bannerText = jStillOver
                ? '⚠ Workload cannot fit this model (' + mm.toLocaleString() + ' tokens max) — even with zero variation and ISL=1 it needs more; reduce ISL/OSL, turns, or prefix.'
                : '⚠ Workload exceeds model max (' + mm.toLocaleString() + ' tokens) — clamped to ' + jFit +
                    ' tokens (ISL ' + jIsl.toLocaleString() + ' + σ ' + jIslS.toLocaleString() + ').';
        }

        // Advanced vLLM max-model-len custom value must fit the model too
        var mlInput = document.getElementById('adv-max-model-len-val');
        if (mlInput && mlInput.value) {
            mlInput.value = clampInt(mlInput.value, 1, mm);
            if (config.max_model_len) config.max_model_len = clampInt(config.max_model_len, 1, mm);
        }
        // Clear only on explicit user edits — a restore-time clamp banner
        // must survive the post-fetch re-clamp (no silent divergence).
        if (bannerText) { setBanner(bannerText); } else if (fromUser) { setBanner(null); }
        renderDetected();
        return true;
    };

    function renderDetected() {
        var el = document.getElementById('model-download-detected');
        if (!el) return;
        if (!info) { el.innerHTML = ''; el.style.display = 'none'; return; }
        if (!info.known || !info.max_position_embeddings) {
            // No pre-download complaint: at selection time the model is not
            // on disk yet, so a Hub/network/token miss says nothing about
            // the model. Stay silent — clamps fall back to saved caps.
            el.innerHTML = '';
            el.style.display = 'none';
            return;
        }
        var arch = info.architecture ? escapeHtml(info.architecture) : 'unknown architecture';
        var maxTok = Number(info.max_position_embeddings).toLocaleString() + ' tokens';
        el.innerHTML = '<span style="color:#0f766e;font-weight:700;">Detected:</span> ' +
            escapeHtml(info.model || '') + ' · <span style="color:#0f766e;font-weight:700;">' + arch + '</span>' +
            ' · max context: <span style="font-weight:800;color:#0f766e;">' + maxTok + '</span>';
        el.style.display = 'block';
    }
    window.renderDetected = renderDetected;

    // Live re-clamp on every edit — the banner appears immediately, not only on save
    ['isl-input', 'osl-input', 'isl-input-mt', 'osl-input-mt',
     'isl-stdev-input', 'osl-stdev-input', 'isl-stdev-input-mt', 'osl-stdev-input-mt',
     'isl-min-input', 'isl-max-input', 'osl-min-input', 'osl-max-input',
     'isl-min-input-mt', 'isl-max-input-mt', 'osl-min-input-mt', 'osl-max-input-mt'].forEach(function (id) {
        var el = document.getElementById(id);
        if (el) el.addEventListener('input', function () { applyModelMaxClamps(true); });
    });

    window.refreshModelInfo = function (opts) {
        var model = config.model;   // stale cap handled by modelMax() via the model stamp
        if (!model) {
            fetchSeq++;   // invalidate any in-flight fetch for the removed model
            info = null;  // before saveConfig so the save-time clamp can't read the removed model's cap
            // Model explicitly removed — drop any persisted cap (stamped or legacy unstamped)
            if (config.model_max_tokens || config.model_max_tokens_model) {
                config.model_max_tokens = null;
                delete config.model_max_tokens_model;
                if (typeof saveConfig === 'function') saveConfig();
            }
            if (config.supports_mtp) {
                config.supports_mtp = false;
                if (typeof saveConfig === 'function') saveConfig();
                if (typeof updateStartStepVisibility === 'function') updateStartStepVisibility();
            }
            if (typeof window._setArchUnavailable === 'function') {
                window._setArchUnavailable('ep', null);
                window._setArchUnavailable('dpep', null);
                window._setArchUnavailable('pp', null);
            }
            if (typeof window.applyModelMaxClamps === 'function') window.applyModelMaxClamps(true);
            renderDetected();
            if (typeof window.fetchCapabilities === 'function') window.fetchCapabilities('');
            return;
        }
        var seq = ++fetchSeq;
        var headers = {};
        if (config.hf_token) headers['X-HuggingFace-Token'] = config.hf_token;
        var retried = false;
        var doFetch = function () {
            fetch('/api/model-info?model=' + encodeURIComponent(model), { headers: headers })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (seq !== fetchSeq) return;   // stale response
                info = d || { known: false };
                if (info.known === false && info.reason_class === 'not_accessible') {
                    if (opts && opts.restore) {
                        // Restored session carrying a dead saved model — clear it
                        // with one line (mirrors the BLIS non-catalog auto-clear)
                        // instead of the Settings-token nag on every page load.
                        var dead = info.model || model;
                        config.model = null;
                        config.model_max_tokens = null;
                        if (typeof window._clearStagedModel === 'function') window._clearStagedModel();
                        else if (typeof saveConfig === 'function') saveConfig();
                        // Undo the custom-model override the restore path applied
                        // synchronously (saved non-catalog model => switch flipped,
                        // gallery dimmed to 0.35 with pointer-events:none). Without
                        // this the picker stays unclickable for the whole session.
                        var cmEnabled = document.getElementById('custom-model-enabled');
                        if (cmEnabled) cmEnabled.checked = false;
                        var cmBody = document.getElementById('custom-model-body');
                        if (cmBody) cmBody.style.display = 'none';
                        var cmInput = document.getElementById('custom-model');
                        if (cmInput) cmInput.value = '';
                        var cmSw = document.getElementById('custom-model-switch');
                        if (cmSw) {
                            cmSw.style.background = '#ccc';
                            var cmSp = cmSw.querySelector('span');
                            if (cmSp) cmSp.style.transform = 'translateX(0)';
                        }
                        var gs = document.getElementById('model-gallery-section');
                        if (gs) { gs.style.opacity = '1'; gs.style.pointerEvents = 'auto'; }
                        var od = document.getElementById('model-or-divider');
                        if (od) { od.style.opacity = '1'; }
                        if (typeof logToConsole === 'function') {
                            logToConsole('⚠️ Saved model ' + dead + ' is no longer accessible on Hugging Face — cleared from your restored session. Pick a model from the gallery or enter one in Custom Model.', 'warning');
                        }
                        return window.refreshModelInfo();
                    }
                    // Gated or removed repo: even the cluster fallback token
                    // cannot read config.json. The user must supply a working HF key.
                    if (typeof logToConsole === 'function') {
                        logToConsole('⚠️ ' + (info.model || model) + ' is not accessible on Hugging Face — it may be gated or removed. Add or update a working Hugging Face token in Settings (the token needs access to this repo), then re-select the model.', 'warning');
                    }
                }
                if (info.known && config.supports_mtp !== !!info.supports_mtp) {
                    config.supports_mtp = !!info.supports_mtp;
                    if (typeof saveConfig === 'function') saveConfig();
                    if (typeof updateStartStepVisibility === 'function') updateStartStepVisibility();
                }
                // EP and D-EP are MoE-only; PP needs an architecture on the
                // vLLM PP support matrix (core/tp_options.pp_supported_architectures).
                // Leverage the same config.json capability detection the run-time
                // pipeline applies — once the model is known (selection or the
                // post-download refresh), untick the knob, once per model, when the
                // model can't run the path, and blank the card out entirely
                // (disabled, grayed, reason shown). Applies to BLIS simulations too.
                var modelId = (config.model || '').trim();
                if (info.known && modelId) {
                    var archLabel = { ep: 'EP', dpep: 'D-EP', pp: 'Pipeline Parallelism' };
                    var archReason = {
                        ep: ' is not a MoE model; there are no experts to shard.',
                        dpep: ' is not a DeepSeek-class MoE; the DeepEP all-to-all path would not run.',
                        pp: " is not on the vLLM Pipeline Parallelism support matrix.",
                    };
                    window._archCapability = {};
                    [['ep', info.ep_supported !== false], ['dpep', info.deepep_supported !== false], ['pp', info.pp_supported !== false]].forEach(function (pair) {
                        var arch = pair[0], ok = pair[1];
                        window._archCapability[arch] = ok;
                        var skipKey = 'skip_' + arch;
                        // Marker = "WE auto-unticked it (and for which model)" — set
                        // only when the auto-branch unticks. toggleArch clears it and
                        // sticks the user's state in _user_disabled instead, so a
                        // manual choice and an auto-untick are never conflated.
                        var markerKey = arch + '_auto_disabled_for', userKey = arch + '_user_disabled';
                        if (!ok) {
                            // Auto-untick once. If the user already disabled it,
                            // their state stands — never stamp our marker on a
                            // deliberate untick and then "restore" over it later.
                            if (config[skipKey] !== true) {
                                config[skipKey] = true;
                                config[markerKey] = modelId;
                                if (typeof saveConfig === 'function') saveConfig();
                                if (typeof window.syncArchToggles === 'function') window.syncArchToggles();
                                if (typeof updateStartStepVisibility === 'function') updateStartStepVisibility();
                                if (typeof logToConsole === 'function') {
                                    logToConsole('ℹ️ ' + archLabel[arch] + ' disabled — detected architecture (' +
                                        (info.architecture || 'unknown') + ')' +
                                        (archReason[arch] || ' cannot run this path.'),
                                        'info');
                                }
                            }
                            if (typeof window._setArchUnavailable === 'function') window._setArchUnavailable(arch, true);
                        } else {
                            // Supports it again — reverse an auto-untick WE made
                            // (for any model, including this one). A marker is set
                            // only by the auto branch; toggleArch clears it and its
                            // sticky user flag blocks this too — so a deliberate
                            // choice is always kept.
                            if (config[skipKey] === true && config[markerKey] && !config[userKey]) {
                                config[skipKey] = false;
                                config[markerKey] = null;
                                if (typeof saveConfig === 'function') saveConfig();
                                if (typeof window.syncArchToggles === 'function') window.syncArchToggles();
                                if (typeof updateStartStepVisibility === 'function') updateStartStepVisibility();
                                if (typeof logToConsole === 'function') {
                                    logToConsole('ℹ️ ' + archLabel[arch] + ' re-enabled — ' + (info.architecture || 'this model') +
                                        ' supports it; it was auto-disabled for a model that did not.', 'info');
                                }
                            }
                            if (typeof window._setArchUnavailable === 'function') window._setArchUnavailable(arch, null);
                        }
                    });
                } else {
                    // Capability unknown (fetch failed) — forget any stale
                    // verdict from a previous model; leave all cards usable.
                    window._archCapability = {};
                    if (typeof window._setArchUnavailable === 'function') {
                        window._setArchUnavailable('ep', null);
                        window._setArchUnavailable('dpep', null);
                        window._setArchUnavailable('pp', null);
                    }
                }
                // Re-apply the BLIS gate LAST: it owns the PP disable in BLIS
                // mode and restores the capability verdict otherwise — a model
                // scan must never silently re-enable PP under BLIS.
                if (typeof window.updateBlisBlockVisibility === 'function') window.updateBlisBlockVisibility();
                var mm = (info && info.known) ? (info.max_position_embeddings || null) : null;
                if (mm) {
                    if (config.model_max_tokens !== mm || config.model_max_tokens_model !== model) {
                        config.model_max_tokens = mm;
                        config.model_max_tokens_model = model;
                        if (typeof saveConfig === 'function') saveConfig();
                    }
                } else if (config.model_max_tokens || config.model_max_tokens_model) {
                    // Never carry a stale cap into a model with no readable
                    // max_position_embeddings (unknown or unparsable config.json)
                    config.model_max_tokens = null;
                    delete config.model_max_tokens_model;
                    if (typeof saveConfig === 'function') saveConfig();
                    // Limits are unclamped — the restore banner no longer applies
                    if (typeof window.applyModelMaxClamps === 'function') window.applyModelMaxClamps(true);
                }
                applyModelMaxClamps();
                renderDetected();
                // The async clamp may tighten DOM+config after the restore-time
                // preview was emitted — recompute it or the preview lies.
                if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
                if (typeof window.fetchCapabilities === 'function') window.fetchCapabilities(model);
            })
            .catch(function () {
                if (seq !== fetchSeq) return;
                if (!retried) { retried = true; setTimeout(doFetch, 2500); return; }
                info = { known: false, transient: true };
                window._archCapability = {};
                renderDetected();
                if (typeof window.updateBlisBlockVisibility === 'function') window.updateBlisBlockVisibility();
                if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
                if (typeof window.fetchCapabilities === 'function') window.fetchCapabilities(model);
            });
        };
        doFetch();
    };
})();
