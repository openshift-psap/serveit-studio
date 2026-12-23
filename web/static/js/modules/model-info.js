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

    function num(id) {
        var el = document.getElementById(id);
        if (!el) return null;
        var v = parseInt(el.value);
        return isNaN(v) ? null : v;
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
        // Persisted by refreshModelInfo() for synchronous clamps on restore
        if (config && config.model_max_tokens) {
            return config.model_max_tokens;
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
        var raw = num(id);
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
    window.applyModelMaxClamps = function () {
        var mm = modelMax();
        if (!mm) { setBanner(null); return false; }
        var turns = clampInt(_domInt('turns-input-mt') || config.turns || 1, 1, 540);
        var prefix = parseInt(config.prefix_tokens || 0) || 0;
        var overhead = 500;
        var turnsBox = document.getElementById('turns-enabled-mt');
        var mtActive = turns > 1 && (turnsBox ? turnsBox.checked : true);

        // Read raw values
        var rawIslMt = _domInt('isl-input-mt') != null ? _domInt('isl-input-mt') : (config.isl || 3000);
        var rawOslMt = _domInt('osl-input-mt') != null ? _domInt('osl-input-mt') : (config.osl || 100);
        var rawIsl0 = num('isl-input') || config.isl || 3000;
        var rawOsl0 = num('osl-input') || config.osl || 100;

        // Per-turn ceiling: turns × ISL + (turns−1) × OSL + prefix + overhead ≤ mm
        // → ISL ≤ (mm − overhead − prefix − (turns−1) × OSL) / turns
        var perTurnIsls = mtActive
            ? Math.max(1, Math.floor((mm - overhead - prefix - (turns - 1) * rawOslMt) / turns))
            : mm - 1;
        // Single-turn: ISL + OSL ≤ mm − 1 so max ISL = mm − OSL − 1
        var islMt = mtActive ? clampInt(rawIslMt, 1, perTurnIsls) : clampInt(rawIslMt, 1, mm - 1);
        var oslMt = clampInt(rawOslMt, 1, mm - islMt - 1);

        var isl0 = clampInt(rawIsl0, 1, mm - oslMt - 1);
        var osl0 = clampInt(rawOsl0, 1, mm - isl0 - 1);

        setMax(['isl-input-mt', 'isl-stdev-input-mt', 'isl-max-input'], perTurnIsls);
        setMax(['osl-input-mt', 'osl-stdev-input-mt', 'osl-max-input'], mm - islMt - 1);

        var mtIslEl = document.getElementById('isl-input-mt');
        var mtOslEl = document.getElementById('osl-input-mt');
        var islEl = document.getElementById('isl-input');
        var oslEl = document.getElementById('osl-input');
        if (mtIslEl) mtIslEl.value = islMt;
        if (mtOslEl) mtOslEl.value = oslMt;
        if (islEl) islEl.value = isl0;
        if (oslEl) oslEl.value = osl0;

        var clamped = (isl0 !== rawIsl0) || (osl0 !== rawOsl0) || (islMt !== rawIslMt) || (oslMt !== rawOslMt);
        if (config.isl !== islMt) config.isl = islMt;
        if (config.osl !== oslMt) config.osl = oslMt;

        setMax(['isl-input', 'isl-stdev-input'], mm - Math.max(osl0, oslMt) - 1);
        setMax(['osl-input', 'osl-stdev-input'], mm - Math.max(isl0, islMt) - 1);

        clampInput('isl-stdev-input', 'isl_stdev', 0, mm - osl0 - 1);
        clampInput('isl-stdev-input-mt', 'isl_stdev', 0, perTurnIsls);
        clampInput('osl-stdev-input', 'osl_stdev', 0, mm - isl0 - 1);
        clampInput('osl-stdev-input-mt', 'osl_stdev', 0, mm - islMt - 1);
        clampInput('isl-max-input', 'isl_max', 1, perTurnIsls);
        clampInput('osl-max-input', 'osl_max', 1, mm - islMt - 1);
        clampInput('isl-min-input', 'isl_min', 1, perTurnIsls);
        clampInput('osl-min-input', 'osl_min', 1, mm - islMt - 1);

        // Advanced vLLM max-model-len custom value must fit the model too
        var mlInput = document.getElementById('adv-max-model-len-val');
        if (mlInput && mlInput.value) {
            mlInput.value = clampInt(mlInput.value, 1, mm);
            if (config.max_model_len) config.max_model_len = clampInt(config.max_model_len, 1, mm);
        }
        var bannerText = null;
        if (clamped) {
            if (mtActive) {
                var totalTokens = (islMt * turns + oslMt * (turns - 1) + prefix + overhead).toLocaleString();
                bannerText = '⚠ Multi-turn context exceeds model max — clamped to ' + totalTokens +
                             ' tokens (' + turns + ' turns × ISL ' + islMt.toLocaleString() + ').';
            } else {
                bannerText = '⚠ Clamped to model max — ' + (islMt + oslMt).toLocaleString() + ' tokens total (ISL ' + islMt.toLocaleString() + ' + OSL ' + oslMt.toLocaleString() + ').';
            }
        }
        setBanner(bannerText);
        renderDetected();
        return true;
    };

    function renderDetected() {
        var el = document.getElementById('model-detected');
        if (!el) return;
        if (!info) { el.innerHTML = ''; el.style.display = 'none'; return; }
        if (!info.known || !info.max_position_embeddings) {
            setBanner(null);
            el.innerHTML = '<span style="color:#b45309;">⚠ Could not read model config.json — workload limits not clamped.</span>';
            el.style.display = 'block';
            return;
        }
        var arch = info.architecture ? escapeHtml(info.architecture) : 'unknown architecture';
        var maxTok = Number(info.max_position_embeddings).toLocaleString() + ' tokens';
        el.innerHTML = '<span style="color:#0f766e;font-weight:700;">Detected:</span> ' +
            escapeHtml(info.model || '') + ' · <span style="color:#0f766e;font-weight:700;">' + arch + '</span>' +
            ' · max context: <span style="font-weight:800;color:#0f766e;">' + maxTok + '</span>';
        el.style.display = 'block';
    }

    // Live re-clamp on every edit — the banner appears immediately, not only on save
    ['isl-input', 'osl-input', 'isl-input-mt', 'osl-input-mt',
     'isl-stdev-input', 'osl-stdev-input', 'isl-stdev-input-mt', 'osl-stdev-input-mt',
     'isl-min-input', 'isl-max-input', 'osl-min-input', 'osl-max-input'].forEach(function (id) {
        var el = document.getElementById(id);
        if (el) el.addEventListener('input', function () { applyModelMaxClamps(); });
    });

    window.refreshModelInfo = function () {
        var model = config.model;
        config.model_max_tokens = null;   // never carry a stale cap into a new model
        if (!model) {
            info = null;
            renderDetected();
            return;
        }
        var seq = ++fetchSeq;
        var headers = {};
        if (config.hf_token) headers['X-HuggingFace-Token'] = config.hf_token;
        fetch('/api/model-info?model=' + encodeURIComponent(model), { headers: headers })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (seq !== fetchSeq) return;   // stale response
                info = d || { known: false };
                if (info && info.known && info.max_position_embeddings) {
                    if (config.model_max_tokens !== info.max_position_embeddings) {
                        config.model_max_tokens = info.max_position_embeddings;
                        if (typeof saveConfig === 'function') saveConfig();
                    }
                }
                applyModelMaxClamps();
                renderDetected();
            })
            .catch(function () {
                if (seq !== fetchSeq) return;
                info = { known: false };
                renderDetected();
            });
    };
})();
