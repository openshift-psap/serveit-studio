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
    var _dlElapsedTimer = null;
    var _dlStartedAt = 0;

    // Client trusts the SERVER-issued dest (stored at download time) — the
    // client cannot know the live Bound PVC set, so it must not recompute it.
    // The server re-checks the destination at storage setup and re-stages on
    // mismatch, which is the authoritative guard against cross-model leakage.
    window._modelDestKeyOk = function () {
        return config.model_cache_verified === true
            && config.model_cache_verified_for === config.model
            && !!config.model_cache_verified_dest;
    };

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
            : (window._modelDownloadState === 'downloading' ? 'Downloading model…'
                : ((((typeof config !== 'undefined' && config && config.model) || '').trim())
                    ? 'Download the model to continue'
                    : 'Select a model to continue'));
    }

    // Block the selection UI while a download is in flight — no more
    // stacking popups on every card click.
    //
    // The custom-model mode owns its own lock on the gallery (opacity 0.35 +
    // pointerEvents:none on gallery/divider). A blanket unlock that only
    // restored opacity to '1' left the gallery looking enabled but dead —
    // the download lock and the custom-mode lock stepped on each other and
    // the only way out was toggling the custom-model knob. Unlock must
    // therefore re-derive BOTH locks: dim + dead-gallery when custom mode is
    // on, fully restored otherwise.
    function _setModelStepLocked(locked) {
        // Visual dimming, not pointer-events blocking — clicking a card while
        // downloading must surface the "download in progress" warning instead
        // of being swallowed silently.
        var customOn = false;
        try {
            var cm = document.getElementById('custom-model-enabled');
            customOn = !!cm && cm.checked;
        } catch (e) { /* checkbox absent on this page variant */ }
        ['model-or-divider', 'model-gallery-section', 'custom-model-toggle', 'custom-model-body'].forEach(function (id) {
            var el = document.getElementById(id);
            if (!el) return;
            if (locked) {
                el.style.opacity = '0.45';
                return;
            }
            // Unlock: restore opacity AND interactivity — but keep the
            // custom-mode lock (dimmed + gallery non-clickable) when the
            // knob is on, so we don't resurrect the gallery in custom mode.
            if (customOn && id !== 'custom-model-toggle' && id !== 'custom-model-body') {
                el.style.opacity = '0.35';
                el.style.pointerEvents = id === 'model-gallery-section' ? 'none' : 'auto';
            } else {
                el.style.opacity = '1';
                el.style.pointerEvents = 'auto';
            }
        });
        ['model-search', 'custom-model'].forEach(function (id) {
            var el = document.getElementById(id);
            if (el) el.disabled = !!locked;
        });
    }

    function _setState(state) {
        window._modelDownloadState = state;
        config.model_cache_ready = (state === 'ready');
        _setNextEnabled(state === 'ready' || state === 'idle');
    }

    // ── Full-page download progress overlay ─────────────────────────────
    // Blocking overlay on the model step, live from the moment the user
    // confirms "Start Download" until the result broadcast arrives. It parses
    // the job's "Downloaded: N/M files" console lines for a determinate
    // files-based bar. It is not user-dismissable while downloading: overlays have no
    // backdrop/Escape dismissal and no close control is rendered, so the
    // model page stays blocked until the download reaches a terminal state.
    function _fmtDlElapsed(totalSeconds) {
        var m = Math.floor(totalSeconds / 60);
        var s = totalSeconds % 60;
        return m + ':' + (s < 10 ? '0' : '') + s;
    }

    function _dlEl(id) { return document.getElementById(id); }

    function _startDlElapsed() {
        _dlStartedAt = Date.now();
        clearInterval(_dlElapsedTimer);
        _dlElapsedTimer = setInterval(function () {
            var e = _dlEl('model-download-progress-elapsed');
            if (e) e.textContent = 'Elapsed ' + _fmtDlElapsed(Math.floor((Date.now() - _dlStartedAt) / 1000));
        }, 1000);
        var e = _dlEl('model-download-progress-elapsed');
        if (e) e.textContent = 'Elapsed 0:00';
    }

    function _stopDlElapsed() {
        clearInterval(_dlElapsedTimer);
        _dlElapsedTimer = null;
    }

    function _resetDlOverlayChrome(icon, title, subtitle, headerBg) {
        var h = _dlEl('model-download-progress-header');
        if (h) h.style.background = headerBg;
        var i = _dlEl('model-download-progress-icon');
        if (i) i.textContent = icon;
        var t = _dlEl('model-download-progress-title');
        if (t) t.textContent = title;
        var s = _dlEl('model-download-progress-subtitle');
        if (s) s.textContent = subtitle;
        var err = _dlEl('model-download-progress-error');
        if (err) err.style.display = 'none';
        var foot = _dlEl('model-download-progress-footer');
        if (foot) foot.style.display = 'none';
        var note = _dlEl('model-download-progress-note');
        if (note) note.style.display = 'block';
    }

    function _showProgressOverlay(model) {
        var ov = _dlEl('model-download-progress-modal');
        if (!ov) return;
        _resetDlOverlayChrome('⬇️', 'Downloading model…', 'Do not close this window — progress appears below',
                              'linear-gradient(135deg, #0ea5e9 0%, #0369a1 100%)');
        var spin = _dlEl('model-download-progress-spinner');
        if (spin) spin.style.display = 'block';
        var m = _dlEl('model-download-progress-model');
        if (m) m.textContent = model;
        var d = _dlEl('model-download-progress-dest');
        if (d) d.innerHTML = _storageLabel();
        var st = _dlEl('model-download-progress-status');
        if (st) st.textContent = 'Waiting for the download job to start…';
        var bar = _dlEl('model-download-progress-bar');
        if (bar) bar.style.width = '0%';
        var detail = _dlEl('model-download-progress-detail');
        if (detail) detail.textContent = '0 / — files';
        _startDlElapsed();
        ov.classList.add('active');
    }

    function _hideProgressOverlay() {
        var ov = _dlEl('model-download-progress-modal');
        if (ov) ov.classList.remove('active');
        _stopDlElapsed();
    }

    function _completeProgressOverlay() {
        var ov = _dlEl('model-download-progress-modal');
        if (!ov) return;
        _resetDlOverlayChrome('✅', 'Download complete', 'Model staged — opening your test plan…',
                              'linear-gradient(135deg, #059669 0%, #047857 100%)');
        var spin = _dlEl('model-download-progress-spinner');
        if (spin) spin.style.display = 'none';
        var note = _dlEl('model-download-progress-note');
        if (note) note.style.display = 'none';
        var st = _dlEl('model-download-progress-status');
        if (st) st.textContent = '✅ Verified and staged';
        var bar = _dlEl('model-download-progress-bar');
        if (bar) bar.style.width = '100%';
        var detail = _dlEl('model-download-progress-detail');
        if (detail) detail.textContent = 'All files staged';
        _stopDlElapsed();
        setTimeout(function () {
            var modal = _dlEl('model-download-progress-modal');
            if (modal) modal.classList.remove('active');
        }, 1600);
    }

    function _failProgressOverlay(message) {
        var ov = _dlEl('model-download-progress-modal');
        if (!ov) return;
        _resetDlOverlayChrome('❌', 'Download failed', 'The model was not staged',
                              'linear-gradient(135deg, #ef4444 0%, #b91c1c 100%)');
        var spin = _dlEl('model-download-progress-spinner');
        if (spin) spin.style.display = 'none';
        var note = _dlEl('model-download-progress-note');
        if (note) note.style.display = 'none';
        var err = _dlEl('model-download-progress-error');
        if (err) {
            err.textContent = message || 'unknown error';
            err.style.display = 'block';
        }
        var foot = _dlEl('model-download-progress-footer');
        if (foot) foot.style.display = 'flex';
        _stopDlElapsed();
    }

    function _readyHtml(model) {
        return '✅ <strong>' + escapeHtml(model) + '</strong> is staged and ready.';
    }

    // On completion, advance to the next step automatically (if still on the
    // model step) — the user asked for this so the flow keeps moving.
    function _autoAdvance() {
        var step = (typeof currentStep !== 'undefined') ? currentStep : null;
        if (step === 3) {
            setTimeout(function () {
                // Re-check — the user may have navigated away during the delay.
                var nowStep = (typeof currentStep !== 'undefined') ? currentStep : null;
                if (nowStep !== 3) return;
                var btn = document.getElementById('next-step3');
                if (btn && !btn.disabled) btn.click();
            }, 800);
        }
    }

    function _storageLabel() {
        var c = config || {};
        if (c.use_existing_pvc && (c.existing_pvc_name || c.pvc_name)) return 'the existing PVC <strong>' + escapeHtml(c.existing_pvc_name || c.pvc_name) + '</strong> you selected';
        if (c.local_disk_path) return '<strong>' + escapeHtml(c.local_disk_path) + '/model-cache</strong> on each GPU node (at storage setup)';
        if (c.per_node_storage) {
            var configured = (c.node_nfs_pvcs || []).filter(function (e) { return e && e.pvc_name; });
            if (configured.length) {
                var names = configured.map(function (e) { return e.pvc_name; });
                return 'each node\'s model-cache PVC (<strong>' + escapeHtml(names.join(', ')) + '</strong>)';
            }
            // Server stages into the shared RWX cache when no per-node NFS PVCs
            // are configured — the label must promise the same destination.
            return 'the shared <strong>' + escapeHtml(c.pvc_name || 'serveit-cache') + '</strong> PVC (no per-node NFS configured — shared fallback)';
        }
        return 'the shared <strong>' + escapeHtml(c.pvc_name || 'serveit-cache') + '</strong> PVC';
    }

    function _deferredHtml(model) {
        if ((config || {}).local_disk_path) {
            return 'ℹ️ <strong>' + escapeHtml(model) + '</strong> will be downloaded at storage setup to ' + _storageLabel() + '. You can continue.';
        }
        return 'ℹ️ <strong>' + escapeHtml(model) + '</strong> will be staged at storage setup on ' + _storageLabel() + '. You can continue.';
    }

    // ── Confirmation popup ────────────────────────────────────────────────
    // Opens the "Download model?" dialog for the currently selected model.
    // Only ever triggered by an explicit user action (model selection or the
    // Download-now button) — never on page load or programmatic re-syncs.
    function _openDownloadPopup(modelName) {
        var model = (modelName || (config.model || '')).trim();
        if (!model) return;
        var dest = document.getElementById('model-download-dest');
        if (dest) dest.innerHTML = _storageLabel();
        var nameEl = document.getElementById('model-download-model');
        if (nameEl) nameEl.textContent = model;
        var modal = document.getElementById('model-download-modal');
        if (modal) modal.classList.add('active');
        if (typeof window.renderDetected === 'function') window.renderDetected();
    }
    window.showModelDownloadModal = function () {
        if (typeof window._modelDownloadActive === 'function' && window._modelDownloadActive()) {
            if (typeof logToConsole === 'function') {
                logToConsole('⏳ A model download is already in progress — wait for it to complete', 'warning');
            }
            return;
        }
        _openDownloadPopup(null);
    };

    // ── Selection entry point ─────────────────────────────────────────────
    // opts.popup: open the confirmation dialog. Reserved for explicit user
    // selection — every other caller (page load, storage change, seed import
    // re-sync) passes no options and only re-renders the inline status.
    window.onModelSelectionChanged = function (opts) {
        if (typeof window._modelDownloadActive === 'function' && window._modelDownloadActive()) {
            if (typeof logToConsole === 'function') {
                logToConsole('⏳ A model download is already in progress — wait for it to complete', 'warning');
            }
            return;
        }
        var model = (config.model || '').trim();
        // Verification is model-scoped: any selection change invalidates it.
        if (config.model_cache_verified_for !== model || !config.model_cache_verified_dest) {
            window._clearStagedModel();
        }
        var isBlis = !!config.use_blis;
        if (isBlis || !model) {
            _setState('idle');
            _renderStatus('', 'ok');
            return;
        }
        // Local-disk staging happens at storage setup; don't stage here.
        if ((config || {}).local_disk_path) {
            window._clearStagedModel();
            config.model_cache_ready = true;
            saveConfig();
            _setState('ready');
            _renderStatus(_deferredHtml(model), 'info');
            return;
        }
        if (window._modelDestKeyOk()) {
            _setState('ready');
            _renderStatus(_readyHtml(model), 'ok');
            return;
        }
        if (window._modelDownloadState === 'error' && window._lastDownloadErrorModel === model) {
            // Keep the WHY on screen — "not downloaded yet" would hide the actual reason.
            // Offer a Retry button (same popup as pending) — no reload needed.
            _setNextEnabled(false);
            _renderStatus('❌ Model download failed: ' + escapeHtml(window._lastDownloadError || 'unknown error') + '. ' +
                '<button type="button" class="action-button" style="margin-left:8px;padding:6px 14px;font-size:0.85em;" ' +
                'onclick="window.showModelDownloadModal()">⬇ Retry Download</button>' +
                ' or pick another model.', 'error');
            if (opts && opts.popup) _openDownloadPopup(model);
            return;
        }
        // Pending: the model must be downloaded before Next is allowed.
        // No inline panel (removed by request) — the popup opens on every
        // explicit selection, including re-clicking the selected card; the
        // locked Next button ("Download the model to continue") is the
        // persistent state cue.
        _setState('pending');
        _renderStatus('', 'info');
        if (opts && opts.popup) _openDownloadPopup(model);
    };

    // ── Stale-lock release ───────────────────────────────────────────────
    // Landing on Step 3 must never strand the user on a lock acquired from a
    // page/server/tab that no longer holds it. After a server restart, the
    // in-memory in-flight flag, a 'blocked'/'downloading' state and the
    // resume record can all outlive the download that created them. The
    // server is the only authority on whether a download is really in
    // flight — ask it; if idle, release every client-side trace (un-dim the
    // cards, re-enable the inputs, drop the watchdog + resume record). If
    // the server says a download IS running, the lock stays. The Next gate
    // re-derives honestly — an unverified model still blocks Next until a
    // download completes or the cache verifies, which is by design.
    window.releaseModelLockIfIdle = function () {
        var release = function () {
            _hideProgressOverlay();
            clearTimeout(window._modelDownloadWatchdog);
            try { localStorage.removeItem('serveit-model-download'); } catch (e) { /* storage may be unavailable */ }
            _downloading = false;
            window._downloadingModel = null;
            window._modelDownloadState = 'idle';
            _setModelStepLocked(false);
            var model = (config.model || '').trim();
            if (model && !config.use_blis && typeof window.onModelSelectionChanged === 'function') {
                // Defer one tick so the caller (goToStep) has finished its
                // own DOM updates; otherwise the gate re-derives against a
                // half-rotated step and emits the spurious "already in
                // progress" warning.
                setTimeout(function () { window.onModelSelectionChanged(); }, 0);
            } else {
                _setNextEnabled(true);
            }
        };
        try {
            return fetch('/api/status')
                .then(function (r) { return r.ok ? r.json() : null; })
                .then(function (st) {
                    if (st && st.model_download_in_flight === true) return; // real download — keep the lock
                    release();
                })
                .catch(function () { release(); }); // server arbitrates regardless — unlock rather than strand
        } catch (e) {
            release();
            return Promise.resolve();
        }
    };

    // One watchdog for both 'downloading' (owning tab) and 'blocked' (other
    // tab is downloading) — fires only if the state is still the expected one.
    function _armDownloadWatchdog(expectedState, onFire) {
        clearTimeout(window._modelDownloadWatchdog);
        window._modelDownloadWatchdog = setTimeout(function () {
            if (window._modelDownloadState !== expectedState) return;
            onFire();
        }, 60 * 60 * 1000);
    }

    // Shared timeout handler for the selection-time download flow — used by
    // both startModelDownload and the hard-refresh restore. Wording is
    // deliberate (60 minutes, may still be running server-side).
    function _makeDownloadTimeoutReset() {
        return function () {
            var timedOutModel = window._downloadingModel || (config.model || '').trim();
            _downloading = false;
            _setModelStepLocked(false);
            _resetForFailure(timedOutModel, {
                error: 'Download timed out after 60 minutes (or the server restarted mid-download) — job model-download-* for ' + timedOutModel + ' may still be running; check the job with `oc get jobs`/`kubectl get jobs` and the server logs.',
            });
            logToConsole('⏰ Download watchdog fired — the job may still be running server-side (' + timedOutModel + ')', 'warning');
        };
    }

    window.startModelDownload = function () {
        var model = (config.model || '').trim();
        if (!model) return;
        if (_downloading) {
            if (typeof logToConsole === 'function') {
                logToConsole('⏳ A model download is already in progress — wait for it to complete', 'warning');
            }
            return;
        }
        if (typeof socket === 'undefined' || !socket.connected) {
            _renderStatus('⚠️ Not connected to the server — refresh and try again.', 'error');
            return;
        }
        _downloading = true;
        window._downloadingModel = model;
        window._lastDownloadError = null;
        window._lastDownloadErrorModel = null;
        _setState('downloading');
        _setModelStepLocked(true);
        try { localStorage.setItem('serveit-model-download', JSON.stringify({ model: model, ts: Date.now() })); } catch (e) {}
        _armDownloadWatchdog('downloading', _makeDownloadTimeoutReset());
        _renderStatus('⬇️ Downloading <strong>' + escapeHtml(model) + '</strong> — progress appears in the console.', 'working');
        _showProgressOverlay(model);
        // Send the Step-2 decision too — the DB write is async, and the
        // selection-time staging must honor the user's latest storage choice,
        // not whatever the DB still holds.
        socket.emit('download_model_now', {
            model: model,
            hf_token: config.hf_token,
            use_existing_pvc: !!config.use_existing_pvc,
            existing_pvc_name: config.existing_pvc_name || null,
            per_node_storage: !!config.per_node_storage,
            node_nfs_pvcs: config.node_nfs_pvcs || [],
            local_disk_path: config.local_disk_path || null,
            pvc_name: config.pvc_name || null,
            pvc_size: config.pvc_size || null,
            storage_class: config.storage_class || null,
        });
    };

    // ── Popup actions ─────────────────────────────────────────────────────
    window.confirmModelDownload = function () {
        document.getElementById('model-download-modal').classList.remove('active');
        window.startModelDownload();
    };

    // Cancel just closes the popup and keeps the selection — the model stays
    // selected but Next stays blocked until a download actually completes.
    window.cancelModelDownload = function () {
        document.getElementById('model-download-modal').classList.remove('active');
        if (window._modelDownloadState === 'downloading') return;
        _setModelStepLocked(false);
    };

    // ── Server result ─────────────────────────────────────────────────────
    // Drop the persisted resume record only when the result names the exact
    // tracked model. In-flight rejections and empty-model failures can't
    // identify it — and neither can an unidentifiable (model-less) record —
    // so they never wipe another tab's resume state.
    function _dropResumeRecordIfModel(resultModel) {
        var rec = null;
        try { rec = JSON.parse(localStorage.getItem('serveit-model-download') || 'null'); } catch (e) {}
        var target = (resultModel || '').trim();
        if (rec && rec.model && target && rec.model === target) {
            try { localStorage.removeItem('serveit-model-download'); } catch (e) {}
        }
    }

    function _resetForFailure(model, data) {
        if (data && data.mode === 'in_flight') {
            // Not a terminal failure — an in-flight rejection never resets the
            // download state, unlocks the wizard, or clears the resume record.
            return;
        }
        _failProgressOverlay((data && (data.error || data.reason)) || 'unknown error');
        _setState('error');
        _dropResumeRecordIfModel(model);
        window._clearStagedModel();
        window._lastDownloadErrorModel = model;
        window._lastDownloadError = (data && (data.error || data.reason)) || 'unknown error';
        // WHY: Job(s)/PVC(s)/Storage mode render once, in the console, via
        // _logFailureDetails — never duplicated into the status banner.
        if (typeof _logFailureDetails === 'function') _logFailureDetails(data);
        _renderStatus('❌ Model download failed: ' + escapeHtml(window._lastDownloadError) + '. Check the console, then retry — or pick another model.', 'error');
    }

    if (typeof socket !== 'undefined') {

        socket.on('connect', function () {
            // §8: if we were mid-download when the socket dropped, the result
            // broadcast is gone — re-derive from the persisted verified flags
            // so the gate recovers instead of pinning at "Downloading…" for an hour.
            // Any armed watchdog and the resume record are stale too.
            var stuck = window._modelDownloadState === 'downloading' || window._modelDownloadState === 'blocked';
            if (stuck) {
                _hideProgressOverlay();
                clearTimeout(window._modelDownloadWatchdog);
                _downloading = false;
                window._downloadingModel = null;
                window._modelDownloadState = 'idle';
                try { localStorage.removeItem('serveit-model-download'); } catch (e) {}
                _setModelStepLocked(false);
                if (config.model) window.onModelSelectionChanged();
            }
        });

        socket.on('disconnect', function () {
            // Don't flip to failed — the download job keeps running server-side
            // and socket.io auto-reconnects. Keep state 'downloading' so the
            // broadcast result is processed normally when we reattach; the
            // 60-minute watchdog remains the backstop.
            if (window._modelDownloadState === 'downloading') {
                if (typeof logToConsole === 'function') {
                    logToConsole('⚠️ Connection lost — the download continues server-side; reconnecting…', 'warning');
                }
            }
        });

        socket.on('model_download_result', function (data) {
            clearTimeout(window._modelDownloadWatchdog);
            // An in-flight rejection (this tab holds the click but another
            // tab owns the download) never clears the shared resume record —
            // the owning tab's hard-refresh re-lock depends on it.
            var _isInFlight = !!(data && data.mode === 'in_flight');
            // Only clear the persisted download record when the result is for
            // the model the record tracks — an unrelated tab's result (or its
            // in-flight rejection) must not wipe another tab's resume state.
            // Empty-model failures never clear a record they can't identify.
            if (!_isInFlight) _dropResumeRecordIfModel((data && data.model) || '');
            _downloading = false;
            // Terminal result — drop the per-download model marker. The
            // blocked/pending branches below still track the model they
            // blocked on via config.model (this tab's live selection).
            var model = window._downloadingModel || (config.model || '').trim();
            window._downloadingModel = null;
            _setModelStepLocked(false);
            if (data && data.mode === 'in_flight') {
                _hideProgressOverlay();
                // Requester-only event (server emits sender-scoped): this tab
                // owns the rejected click — the downloading tab doesn't see it.
                // The shared resume record stays intact (handled above). Go to
                // 'blocked': unlock the selection UI (cards warn on click) but
                // keep Next disabled until THIS tab picks a model and gets a
                // staged cache.
                if (typeof logToConsole === 'function') {
                    logToConsole('⏳ A model download is already running elsewhere — Next blocked here', 'warning');
                }
                window._modelDownloadState = 'blocked';
                window._clearStagedModel();
                _setNextEnabled(false);
                _setModelStepLocked(false);
                saveConfig();
                _armDownloadWatchdog('blocked', function () {
                    var blockedModel = window._downloadingModel || (config.model || '').trim();
                    _resetForFailure(blockedModel, {
                        error: 'The download did not complete within 60 minutes (or the server restarted mid-download) — job model-download-* for ' + blockedModel + ' may still be running; check the job with `oc get jobs`/`kubectl get jobs` and the server logs.',
                    });
                    window.onModelSelectionChanged && window.onModelSelectionChanged();
                });
                _renderStatus('⏳ A download is already in progress elsewhere — pick the model again after it finishes.', 'info');
                return;
            }
            var stagedModel = (data && data.model) || '';
            var mismatch = stagedModel && model && stagedModel !== model;
            if (mismatch) {
                _hideProgressOverlay();
                // This tab may be blocked/pending/downloading a DIFFERENT model.
                // The download it tracks will either never broadcast again
                // (own job silently finished during a restart) or belongs to a
                // different tab. Release every tracked state and re-derive —
                // verified flags show ready, otherwise pending with a Download
                // button. Never silently wedge in "Downloading model…".
                var wasBlocked = window._modelDownloadState === 'blocked';
                var wasPending = window._modelDownloadState === 'pending';
                var wasDownloading = window._modelDownloadState === 'downloading';
                if (wasBlocked || wasPending || wasDownloading) {
                    if (typeof logToConsole === 'function') {
                        logToConsole('ℹ️ The other download finished — re-checking this tab', 'info');
                    }
                    _setModelStepLocked(false);
                    window._modelDownloadState = 'idle';
                    if (config.model) window.onModelSelectionChanged();
                    return;
                }
                if (typeof logToConsole === 'function') {
                    logToConsole('ℹ️ Download result for a different model (' + stagedModel + ') — ignoring here', 'info');
                }
                return;  // success/failure for a model this tab doesn't care about
            }
            var isDownloading = window._modelDownloadState === 'downloading';
            var isBlocked = window._modelDownloadState === 'blocked';
            var isPending = window._modelDownloadState === 'pending';
            if (!isDownloading && !isBlocked && !isPending) {
                if (typeof logToConsole === 'function') {
                    logToConsole('ℹ️ Download result arrived but this tab is not tracking a download — ignoring', 'info');
                }
                return;  // unrelated/stale result — ignore
            }
            if (data && data.success && (isBlocked || isPending)) {
                // Another tab finished the download for the model we're on —
                // un-block this tab; the dest-key was verified server-side.
                window._modelDownloadState = 'ready';
            }
            if (data && !data.success && (isBlocked || isPending)) {
                // The owning tab failed — tell this tab too, unlock otherwise
                // it sits on "download in progress" forever.
                _resetForFailure(model, data);
                return;
            }
            if (data && data.warning && typeof logToConsole === 'function') {
                logToConsole('⚠️ ' + data.warning, 'warning');
            }
            if (data && data.success) {
                if (data.staged === false) {
                    // Deferred staging (local-disk at storage setup) — nothing
                    // to wait for here, so advance like any other completion.
                    _hideProgressOverlay();
                    window._clearStagedModel();
                    config.model_cache_ready = true;
                    saveConfig();
                    _setState('ready');
                    _renderStatus(_deferredHtml(model), 'info');
                    if (typeof refreshModelInfo === 'function') refreshModelInfo();
                    if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
                    _autoAdvance();
                    return;
                }
                if (isDownloading) _completeProgressOverlay();
                if (data.dest) {
                    // Full verified cache — storage setup skips re-stage.
                    config.model_cache_ready = true;
                    config.model_cache_verified = true;
                    config.model_cache_verified_for = model;
                    config.model_cache_verified_dest = data.dest;
                } else {
                    // Download succeeded but the server couldn't pin down the
                    // destination identity — the cache exists, so let the user
                    // continue; storage setup re-checks and re-stages if needed.
                    window._clearStagedModel();
                    config.model_cache_ready = true;
                    saveConfig();
                    if (typeof logToConsole === 'function') {
                        logToConsole('ℹ️ Download finished, but the cache destination could not be pinned down — storage setup will verify before the run starts', 'warning');
                    }
                }
                saveConfig();
                _setState('ready');
                _renderStatus(_readyHtml(model), 'ok');
                if (typeof refreshModelInfo === 'function') refreshModelInfo();
                if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
                if (typeof logToConsole === 'function') logToConsole('✅ Model download complete', 'success');
                // Every tab still on Step 3 advances — the owning tab and any
                // tab that was blocked/pending. The wizard is still on the
                // model step; spec says auto-advance applies there.
                if (isDownloading || isBlocked || isPending) _autoAdvance();
                return;
            }
            // mode/pvcs/jobs are rendered once by _resetForFailure's prefix —
            // don't bake them into the error text as well.
            _resetForFailure(model, data || { error: 'Download failed' });
        });
        // Server-side 'error' events (e.g. handoff running, no model): log a
        // warning only. model_download_result is the single authority for
        // success/failure — an unrelated error must never flip the download.
        socket.on('error', function (data) {
            // Surface any server error in the console but never flip an
            // in-flight download to failed — model_download_result is the
            // single authority for that (unrelated errors would poison it).
            if (typeof logToConsole === 'function') {
                var msg = (data && (data.message || data.error)) || 'Server error';
                logToConsole('⚠️ ' + msg + ' (see server logs)', 'warning');
            }
        });

        // Drive the blocking progress overlay from the job's console lines.
        // The download job prints "📥 Downloaded: N/M files" once per blob
        // completion (a trailing legacy "(P%)" is tolerated); the info-type
        // timestamp prefix is tolerated by the regex.
        socket.on('console_log', function (data) {
            if (window._modelDownloadState !== 'downloading') return;
            var msg = (data && data.message) || '';
            var dl = /Downloaded:\s*(\d+)\s*\/\s*(\d+)\s*files/.exec(msg);
            var bar = _dlEl('model-download-progress-bar');
            var statusEl = _dlEl('model-download-progress-status');
            var detail = _dlEl('model-download-progress-detail');
            if (dl) {
                var count = parseInt(dl[1], 10);
                var total = parseInt(dl[2], 10);
                var pct = total > 0 ? Math.round(100 * count / total) : 0;
                if (bar) bar.style.width = pct + '%';
                if (detail) detail.textContent = count + ' / ' + total + ' files';
                if (statusEl) statusEl.textContent = 'Downloading model files…';
                return;
            }
            var totalSize = /Total size:\s*~?([\d.]+)\s*GB/.exec(msg);
            if (totalSize && statusEl && bar && parseFloat(bar.style.width) === 0) {
                statusEl.textContent = '~' + totalSize[1] + ' GB of weights to fetch';
            }
        });
    }

    // ── Restore path: disable Next synchronously if a model is selected but
    // not verified for this exact model ───────────────────────────────────
    if (config.model && !config.use_blis && !(window._modelDestKeyOk())) {
        _setNextEnabled(false);
    }
    document.addEventListener('DOMContentLoaded', function () {
        setTimeout(function () {
            if (config.model && !config.use_blis) {
                // Hard refresh mid-download: the in-memory state is gone, but
                // the persisted record re-locks the UI and re-arms the
                // watchdog; the broadcast result unlocks as usual. The record
                // expires after 60 minutes (same bound as the watchdog).
                var restored = false;
                try {
                    var raw = localStorage.getItem('serveit-model-download');
                    var rec = raw ? JSON.parse(raw) : null;
                    // If the server already confirmed the staged cache before the
                    // refresh, restore to ready — no need to wait an hour even
                    // though this tab never saw the result.
                    var verifiedFor = config.model_cache_verified_for;
                    if (config.model_cache_verified === true && verifiedFor === (config.model || '').trim()
                        && (!rec || !rec.model || rec.model === verifiedFor)) {
                        localStorage.removeItem('serveit-model-download');
                        _setState('ready');
                        _renderStatus(_readyHtml(verifiedFor), 'ok');
                        restored = true;
                    } else if (rec && rec.model === (config.model || '').trim() && (Date.now() - rec.ts) < 60 * 60 * 1000) {
                        // Before re-locking, ask the server whether a download is
                        // actually in flight — a terminal failure consumed by no
                        // live tab would otherwise re-lock the step for up to an
                        // hour after every refresh.
                        restored = true;
                        var _lock = function () {
                            window._downloadingModel = rec.model;
                            _downloading = true;
                            _setState('downloading');
                            _setModelStepLocked(true);
                            _armDownloadWatchdog('downloading', _makeDownloadTimeoutReset());
                            _renderStatus('⬇️ Downloading <strong>' + escapeHtml(rec.model) + '</strong> — progress appears in the console (resumed after refresh).', 'working');
                            _showProgressOverlay(rec.model);
                        };
                        var _unlock = function () {
                            try { localStorage.removeItem('serveit-model-download'); } catch (e) {}
                            window._modelDownloadState = 'idle';
                            if (typeof window.onModelSelectionChanged === 'function') window.onModelSelectionChanged();
                        };
                        try {
                            // /api/status is the poll the page always makes —
                            // reused so the hard-refresh unlock works even for
                            // routes a launcher proxy might not pass through.
                            fetch('/api/status')
                                .then(function (r) { return r.ok ? r.json() : null; })
                                .then(function (st) {
                                    if (st && st.model_download_in_flight === true) _lock(); else _unlock();
                                })
                                .catch(_unlock); // server arbitrates downloads regardless — unlock rather than strand
                        } catch (e) {
                            _unlock();
                        }
                    } else if (rec) {
                        localStorage.removeItem('serveit-model-download');
                    }
                } catch (e) {}
                if (!restored) {
                    window._modelDownloadState = 'idle';
                    window.onModelSelectionChanged();
                }
            } else {
                _setReadyStateIdle();
            }
        }, 300);
    });

    function _setReadyStateIdle() {
        config.model_cache_ready = true;
        if (typeof saveConfig === 'function') saveConfig();
        _setNextEnabled(true);
        _renderStatus('', 'ok');
    }
})();
