// model-cache.js — model download gate for Step 3.
//
// Flow (real runs only; BLIS bypasses entirely):
//   model selected -> popup: "Download <model> now?"
//     -> confirm -> socket 'download_model_now' (jobs skip files already
//        present; progress reported in the console)
//     -> on 'model_download_result' success: mark ready (persists as
//        model_cache_verified), unblock Next, refresh info/preview
//   "Continue to Test Plan" stays blocked until the download completes.
//   The run-time storage step skips its own verify/download when
//   model_cache_verified is set (the download already happened).
(function () {
    'use strict';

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
        btn.textContent = on ? 'Continue to Test Plan →'
            : (window._modelDownloadState === 'downloading' ? 'Downloading model…' : 'Download the model to continue');
    }

    function _setState(state) {
        window._modelDownloadState = state;
        config.model_cache_ready = (state === 'ready');
        _setNextEnabled(state === 'ready' || state === 'idle');
    }

    function _readyHtml(model) {
        return '✅ <strong>' + escapeHtml(model) + '</strong> is on the node caches.';
    }

    function _pendingHtml(model) {
        return '📦 <strong>' + escapeHtml(model) + '</strong> is not downloaded to the model cache yet. ' +
            '<button type="button" class="action-button" style="margin-left:8px;padding:6px 14px;font-size:0.85em;" ' +
            'onclick="startModelDownload()">⬇ Download now</button>';
    }

    function _storageLabel() {
        var c = config || {};
        if (c.use_existing_pvc && (c.existing_pvc_name || c.pvc_name)) return 'the existing PVC <strong>' + escapeHtml(c.existing_pvc_name || c.pvc_name) + '</strong> you selected';
        if (c.per_node_storage) return 'each node\'s model-cache PVC (<strong>model-cache-&lt;node&gt;</strong>)';
        if (c.local_disk_path) return '<strong>' + escapeHtml(c.local_disk_path) + '/model-cache</strong> on each GPU node (at storage setup)';
        return 'the shared <strong>' + escapeHtml(c.pvc_name || 'serveit-cache') + '</strong> PVC';
    }

    function _deferredHtml(model) {
        if ((config || {}).local_disk_path) {
            return 'ℹ️ <strong>' + escapeHtml(model) + '</strong> will be downloaded at storage setup to ' + _storageLabel() + '. You can continue.';
        }
        return 'ℹ️ <strong>' + escapeHtml(model) + '</strong> will be staged at storage setup on ' + _storageLabel() + '. You can continue.';
    }

    // ── Selection entry point ─────────────────────────────────────────────
    window.onModelSelectionChanged = function () {
        var model = (config.model || '').trim();
        var isBlis = !!config.use_blis;
        if (isBlis || !model) {
            _setState('idle');
            _renderStatus('', 'ok');
            return;
        }
        // Local-disk staging happens at storage setup; don't stage here.
        if ((config || {}).local_disk_path) {
            config.model_cache_ready = true;
            config.model_cache_verified = false;
            saveConfig();
            _setState('ready');
            _renderStatus(_deferredHtml(model), 'info');
            return;
        }
        if (config.model_cache_verified === true && config.model_cache_ready === true) {
            _setState('ready');
            _renderStatus(_readyHtml(model), 'ok');
            return;
        }
        _setState('pending');
        _renderStatus(_pendingHtml(model), 'info');
        // Open the confirmation popup right away
        var dest = document.getElementById('model-download-dest');
        if (dest) dest.innerHTML = _storageLabel();
        document.getElementById('model-download-model').textContent = model;
        document.getElementById('model-download-modal').classList.add('active');
    };

    window.startModelDownload = function () {
        var model = (config.model || '').trim();
        if (!model || _downloading) return;
        if (typeof socket === 'undefined' || !socket.connected) {
            _renderStatus('⚠️ Not connected to the server — refresh and try again.', 'error');
            return;
        }
        _downloading = true;
        _setState('downloading');
        _renderStatus('⬇️ Downloading <strong>' + escapeHtml(model) + '</strong> to all node caches… progress appears in the console.', 'working');
        socket.emit('download_model_now', { model: model, hf_token: config.hf_token });
    };

    // ── Popup actions ─────────────────────────────────────────────────────
    window.confirmModelDownload = function () {
        document.getElementById('model-download-modal').classList.remove('active');
        window.startModelDownload();
    };

    window.cancelModelDownload = function () {
        document.getElementById('model-download-modal').classList.remove('active');
        config.model = null;
        document.querySelectorAll('.model-card').forEach(function (c) { c.classList.remove('selected'); });
        var cm = document.getElementById('custom-model');
        if (cm) cm.value = '';
        saveConfig();
        _setState('idle');
        _renderStatus('Selection cleared. Pick a model to continue.', 'info');
        if (typeof refreshModelInfo === 'function') refreshModelInfo();
        if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
    };

    // ── Server result ─────────────────────────────────────────────────────
    if (typeof socket !== 'undefined') {
        socket.on('model_download_result', function (data) {
            _downloading = false;
            var model = (config.model || '').trim();
            if (data && data.success) {
                if (data.staged === false) {
                    // Staged at storage setup instead — unblock Next but
                    // don't mark verified (the storage step still needs to run).
                    config.model_cache_ready = true;
                    config.model_cache_verified = false;
                    saveConfig();
                    _setState('ready');
                    _renderStatus(_deferredHtml(model), 'info');
                    if (typeof refreshModelInfo === 'function') refreshModelInfo();
                    if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
                    return;
                }
                config.model_cache_ready = true;
                config.model_cache_verified = true;
                saveConfig();
                _setState('ready');
                _renderStatus(_readyHtml(model), 'ok');
                if (typeof refreshModelInfo === 'function') refreshModelInfo();
                if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
                if (typeof logToConsole === 'function') logToConsole('✅ Model download complete', 'success');
                return;
            }
            _setState('error');
            _renderStatus('❌ Model download failed' + (data && data.error ? ': ' + escapeHtml(data.error) : '') + '. Check the console, then retry — or pick another model.', 'error');
        });
    }

    // ── Restore path: disable Next synchronously if a model is selected but
    // not verified for this session ───────────────────────────────────────
    if (typeof window !== 'undefined') {
        if (config.model && !config.use_blis && config.model_cache_verified !== true) {
            _setNextEnabled(false);
        }
        document.addEventListener('DOMContentLoaded', function () {
            setTimeout(function () {
                if (config.model && !config.use_blis) window.onModelSelectionChanged();
                else _setReadyStateIdle();
            }, 300);
        });
    }

    function _setReadyStateIdle() {
        config.model_cache_ready = true;
        _setNextEnabled(true);
        _renderStatus('', 'ok');
    }
})();
