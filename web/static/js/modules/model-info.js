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
        var turns = clampInt(num('turns-input-mt') || config.turns || 1, 1, 540);
        var prefix = parseInt(config.prefix_tokens || 0) || 0;
        var overhead = 500;
        // Per-turn ceiling keeps total sequence under model max:
        //   turns × ISL + (turns−1) × OSL + prefix + 500 ≤ mm
        var turnCeiling = Math.floor((mm - overhead - prefix - (turns - 1) * (config.osl || 100)) / turns);
        if (!isFinite(turnCeiling) || turnCeiling < 1) turnCeiling = 1;
        var mtActive = turns > 1 && document.getElementById('turns-enabled-mt') &&
            (document.getElementById('turns-enabled-mt').checked || config.turns > 1);
        var rawIsl = _domInt('isl-input-mt') != null ? _domInt('isl-input-mt') : (config.isl || 3000);
        var rawOsl = _domInt('osl-input-mt') != null ? _domInt('osl-input-mt') : (config.osl || 100);
        var singleClamped = false;
        var rawIsl0 = num('isl-input') || config.isl || 3000;
        var rawOsl0 = num('osl-input') || config.osl || 100;
        var osl = clampInt(rawOsl0, 1, mm - 1);
        var isl = clampInt(rawIsl0, 1, mm - osl - 1);
        osl = clampInt(osl, 1, mm - isl - 1);
        var clamped = (isl !== rawIsl0) || (osl !== rawOsl0);
        if (mtActive) {
            var oslMt = clampInt(rawOsl, 1, mm - 1);
            var islMt = clampInt(rawIsl, 1, turnCeiling);
            setMax(['isl-input-mt'], turnCeiling);
            setMax(['osl-input-mt'], mm - 1);
            if (config.isl !== islMt) config.isl = islMt;
            if (config.osl !== oslMt) config.osl = oslMt;
            clamped = clamped || (islMt !== rawIsl) || (oslMt !== rawOsl);
        } else {
            setMax(['isl-input-mt'], mm);
            setMax(['osl-input-mt'], mm);
        }

        setMax(['isl-input', 'isl-input-mt', 'isl-stdev-input', 'isl-stdev-input-mt', 'isl-max-input'], mm - osl - 1);
        setMax(['osl-input', 'osl-input-mt', 'osl-stdev-input', 'osl-stdev-input-mt', 'osl-max-input'], mm - isl - 1);

        var islEl = document.getElementById('isl-input');
        var oslEl = document.getElementById('osl-input');
        if (islEl) { islEl.value = isl; }
        if (oslEl) { oslEl.value = osl; }
        if (config.isl !== isl) config.isl = isl;
        if (config.osl !== osl) config.osl = osl;

        clampInput('isl-stdev-input', 'isl_stdev', 0, mm - osl - 1);
        clampInput('isl-stdev-input-mt', 'isl_stdev', 0, mm - osl - 1);
        clampInput('osl-stdev-input', 'osl_stdev', 0, mm - isl - 1);
        clampInput('osl-stdev-input-mt', 'osl_stdev', 0, mm - isl - 1);
        clampInput('isl-max-input', 'isl_max', 1, mm - osl - 1);
        clampInput('osl-max-input', 'osl_max', 1, mm - isl - 1);
        clampInput('isl-min-input', 'isl_min', 1, mm - osl - 1);
        clampInput('osl-min-input', 'osl_min', 1, mm - isl - 1);

        // Advanced vLLM max-model-len custom value must fit the model too
        var mlInput = document.getElementById('adv-max-model-len-val');
        if (mlInput && mlInput.value) {
            mlInput.value = clampInt(mlInput.value, 1, mm);
            if (config.max_model_len) config.max_model_len = clampInt(config.max_model_len, 1, mm);
        }
        var bannerText;
        if (clamped) {
            if (mtActive) {
                bannerText = '⚠ Multi-turn context exceeds model max — clamped to ' + ((islMt + oslMt * (turns - 1)).toLocaleString()) +
                    ' tokens (' + turns + ' turns x ISL ' + (islMt).toLocaleString() + ' + prefix).';
            } else {
                bannerText = '⚠ Clamped to model max — ' + (isl + osl).toLocaleString() + ' tokens total (ISL ' + isl.toLocaleString() + ' + OSL ' + osl.toLocaleString() + ').';
            }
        }
        setBanner(bannerText || null);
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
