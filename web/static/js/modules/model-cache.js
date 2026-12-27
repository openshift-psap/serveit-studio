// model-cache.js — model availability check + download popup for Step 3.
//
// Flow (real runs only; BLIS bypasses entirely):
//   model selected -> /api/model-cache-status (checks per-node model-cache PVCs)
//     -> cached: mark ready, update status box
//     -> missing: show popup; user confirms -> socket 'download_model_now'
//       -> on 'model_download_result' success: mark ready, refresh info/preview
// While not ready, "Continue to Test Plan" is blocked.
(function () {
    'use strict';

    var _checking = false;
    var _downloading = false;

    function _statusBox() { return document.getElementById('model-cache-status'); }

    function _renderStatus(html, kind) {
        var el = _statusBox();
        if (!el) return;
        if (!html) { el.style.display = 'none'; return; }
        el.innerHTML = html;
        el.style.display = 'block';
        var styles = {
            info:    { border: '#f59e0b', bg: '#fffbeb', fg: '#92400e' },
            ok:      { border: '#22c55e', bg: '#f0fdf4', fg: '#15803d' },
            error:   { border: '#ef4444', bg: '#fef2f2', fg: '#991b1b' },
            working: { border: '#3b82f6', bg: '#eff6ff', fg: '#1e40af' },
        };
        var s = styles[kind || 'info'];
        el.style.borderColor = s.border;
        el.style.background = s.bg;
        el.style.color = s.fg;
    }

    function _nextBtn() { return document.getElementById('next-step3'); }

    function _setNextEnabled(on) {
        var btn = _nextBtn();
        if (!btn) return;
        btn.disabled = !on;
        btn.style.opacity = on ? '1' : '0.5';
        btn.style.cursor = on ? 'pointer' : 'not-allowed';
        btn.textContent = on ? 'Continue to Test Plan →' : (window._modelDownloadState === 'downloading' ? 'Downloading model…' : 'Checking model cache…');
    }

    function _setReady(ready) {
        config.model_cache_ready = !!ready;
        _setNextEnabled(!!ready);
    }

    function _setState(state) { window._modelDownloadState = state; _setNextEnabled(state === 'ready'); }

    // ── Cache check on selection ──────────────────────────────────────────
    window.checkModelCache = function (model) {
        model = (model || '').trim();
        var isBlis = !!config.use_blis;
        if (isBlis || !model) {
            _renderStatus('', 'ok');
            _setState('ready');
            _setReady(true);
            return;
        }
        if (_checking) return;
        _checking = true;
        _setState('checking');
        _renderStatus('🔍 Checking whether <strong>' + escapeHtml(model) + '</strong> is already on the node caches…', 'working');

        fetch('/api/model-cache-status', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ model: model, use_blis: isBlis })
        })
            .then(function (r) { return r.json(); })
            .then(function (resp) {
                _checking = false;
                if (!resp || !resp.ok) {
                    _setState('error');
                    _renderStatus('⚠️ Could not check the node caches (' + escapeHtml((resp && resp.error) || 'unknown error') + '). You can still continue — the run will re-verify before deploying.', 'error');
                    _setReady(true); // fail-open: the server verifies again at run time
                    return;
                }
                if (resp.cached) {
                    _setState('ready');
                    _renderStatus('✅ <strong>' + escapeHtml(model) + '</strong> is cached on the node caches — nothing to download.', 'ok');
                    _setReady(true);
                    if (typeof refreshModelInfo === 'function') refreshModelInfo();
                    if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
                    return;
                }
                // Missing — prompt the user
                _setState('missing');
                _renderStatus('📦 <strong>' + escapeHtml(model) + '</strong> is <strong>not</strong> on the node caches (missing: ' + escapeHtml((resp.missing || []).join(', ')) + '). Confirm the download to continue.', 'info');
                document.getElementById('model-download-model').textContent = model;
                document.getElementById('model-download-modal').classList.add('active');
            })
            .catch(function (err) {
                _checking = false;
                console.error('model-cache-status failed:', err);
                _setState('error');
                _renderStatus('⚠️ Could not reach the cache check — you can still continue; the run will verify at deploy time.', 'error');
                _setReady(true);
            });
    };

    // ── Download popup actions ────────────────────────────────────────────
    window.confirmModelDownload = function () {
        var model = (config.model || '').trim();
        if (!model) { document.getElementById('model-download-modal').classList.remove('active'); return; }
        if (typeof socket === 'undefined' || !socket.connected) {
            _renderStatus('⚠️ Not connected to the server — refresh and try again.', 'error');
            return;
        }
        document.getElementById('model-download-modal').classList.remove('active');
        _downloading = true;
        _setState('downloading');
        _renderStatus('⬇️ Downloading <strong>' + escapeHtml(model) + '</strong> to the node caches… progress appears in the console. This can take a while — do not leave this page.', 'working');
        socket.emit('download_model_now', { model: model, hf_token: config.hf_token });
    };

    window.cancelModelDownload = function () {
        document.getElementById('model-download-modal').classList.remove('active');
        // Deselect the model so the wizard can't run without weights
        config.model = null;
        document.querySelectorAll('.model-card').forEach(function (c) { c.classList.remove('selected'); });
        var cm = document.getElementById('custom-model');
        if (cm) cm.value = '';
        saveConfig();
        _setState('missing');
        _renderStatus('Selection cleared. Pick a different model, or re-select this one to start the download.', 'info');
        if (typeof refreshModelInfo === 'function') refreshModelInfo();
        if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
    };

    // ── Server result ─────────────────────────────────────────────────────
    if (typeof socket !== 'undefined') {
        socket.on('model_download_result', function (data) {
            _downloading = false;
            var model = (config.model || '').trim();
            if (data && data.success) {
                _setState('ready');
                _renderStatus('✅ <strong>' + escapeHtml(model) + '</strong> downloaded to the node caches.', 'ok');
                _setReady(true);
                if (typeof refreshModelInfo === 'function') refreshModelInfo();
                if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
                if (typeof logToConsole === 'function') logToConsole('✅ Model download complete', 'success');
                return;
            }
            _setState('error');
            _renderStatus('❌ Model download failed' + (data && data.error ? ': ' + escapeHtml(data.error) : '') + '. Check the console, then retry — or pick another model.', 'error');
            _setReady(false);
        });
    }

    // ── Wire up on model changes ──────────────────────────────────────────
    // Gallery clicks and custom-path edits call this directly (see wizard.js).
    window.onModelSelectionChanged = function () {
        window.checkModelCache((config.model || '').trim());
    };

    // Restore path: if the wizard already has a model on load, verify it.
    // Disable Next synchronously so a page reload can't slip an unverified
    // model through before the check fires.
    if (typeof window !== 'undefined') {
        if (config.model && !config.use_blis && config.model_cache_ready !== true) {
            _setNextEnabled(false);
        }
        document.addEventListener('DOMContentLoaded', function () {
            setTimeout(function () {
                if (config.model && !config.use_blis) window.checkModelCache(config.model);
                else _setReady(true);
            }, 400);
        });
    }
})();
