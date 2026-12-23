// Model info — fetch /api/model-info for the selected model, show the
// detected architecture and max context, and clamp the workload inputs so
// ISL + OSL can never exceed the model's max_position_embeddings.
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

    function modelMax() {
        if (info && info.known && info.max_position_embeddings) {
            return info.max_position_embeddings;
        }
        return null;
    }

    // Apply the model max to ISL/OSL inputs (clamps both config and DOM).
    window.applyModelMaxClamps = function () {
        var mm = modelMax();
        if (!mm) return;
        var osl = clampInt(num('osl-input') || config.osl || 100, 1, mm - 1);
        var isl = clampInt(num('isl-input') || config.isl || 3000, 1, mm - osl - 1);
        osl = clampInt(osl, 1, mm - isl - 1);
        var islEl = document.getElementById('isl-input');
        var oslEl = document.getElementById('osl-input');
        if (islEl) { islEl.max = mm - osl - 1; islEl.value = isl; }
        if (oslEl) { oslEl.max = mm - isl - 1; oslEl.value = osl; }
        if (config.isl !== isl) config.isl = isl;
        if (config.osl !== osl) config.osl = osl;
        renderDetected();
    };

    function renderDetected() {
        var el = document.getElementById('model-detected');
        if (!el) return;
        if (!info) { el.innerHTML = ''; el.style.display = 'none'; return; }
        if (!info.known) {
            el.innerHTML = '<span style="color:#b45309;">⚠ Could not read model config.json — workload limits not clamped.</span>';
            el.style.display = 'block';
            return;
        }
        var arch = info.architecture ? escapeHTML(info.architecture) : 'unknown architecture';
        var maxTok = info.max_position_embeddings ? Number(info.max_position_embeddings).toLocaleString() + ' tokens' : 'unknown';
        el.innerHTML = '<span style="color:#0f766e;font-weight:700;">Detected:</span> ' +
            escapeHTML(info.model || '') + ' · <span style="color:#0f766e;font-weight:700;">' + arch + '</span>' +
            ' · max context: <span style="font-weight:800;color:#0f766e;">' + maxTok + '</span>';
        el.style.display = 'block';
    }

    // Fetch /api/model-info for the selected model and refresh the UI.
    window.refreshModelInfo = function () {
        var model = config.model;
        if (!model) {
            info = null;
            renderDetected();
            return;
        }
        var seq = ++fetchSeq;
        fetch('/api/model-info?model=' + encodeURIComponent(model))
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (seq !== fetchSeq) return;   // stale response
                info = d || { known: false };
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
