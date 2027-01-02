var _escS = (typeof escapeHtml === 'function' ? escapeHtml : function(v){return String(v==null?'':v).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');});
// settings.js — Advanced vLLM settings, TP pairs, PD search, EPP config, prefix cache

// Max requests input
var maxReqInput = document.getElementById('max-requests-input');
if (maxReqInput) {
    maxReqInput.addEventListener('change', (e) => {
        config.max_requests = parseInt(e.target.value);
        saveConfig();
    });
}

// Stop mode toggle (duration vs max_requests)
function setStopMode(mode) {
    config.stop_mode = mode;
    const durBtn = document.getElementById('stop-mode-duration');
    const reqBtn = document.getElementById('stop-mode-requests');
    const durWrap = document.getElementById('duration-wrapper');
    const reqWrap = document.getElementById('max-requests-wrapper');
    if (mode === 'duration') {
        durBtn.style.background = 'var(--rh-red-primary)';
        durBtn.style.color = 'white';
        durBtn.style.borderColor = 'var(--rh-red-primary)';
        reqBtn.style.background = 'white';
        reqBtn.style.color = '#475569';
        reqBtn.style.borderColor = '#cbd5e1';
        durWrap.style.display = 'block';
        reqWrap.style.display = 'none';
    } else {
        reqBtn.style.background = 'var(--rh-red-primary)';
        reqBtn.style.color = 'white';
        reqBtn.style.borderColor = 'var(--rh-red-primary)';
        durBtn.style.background = 'white';
        durBtn.style.color = '#475569';
        durBtn.style.borderColor = '#cbd5e1';
        durWrap.style.display = 'none';
        reqWrap.style.display = 'block';
    }
    saveConfig();
}

function setRateType(type) {
    config.rate_type = type;
    ['concurrent', 'constant', 'poisson'].forEach(t => {
        const btn = document.getElementById('rate-type-' + t);
        if (!btn) return;
        if (t === type) {
            btn.style.background = 'var(--rh-red-primary)';
            btn.style.color = 'white';
            btn.style.borderColor = 'var(--rh-red-primary)';
        } else {
            btn.style.background = 'white';
            btn.style.color = '#475569';
            btn.style.borderColor = '#cbd5e1';
        }
    });
    const label = document.getElementById('users-label');
    const help = document.getElementById('users-help');
    if (type === 'concurrent') {
        if (label) label.textContent = 'Concurrent Users';
        if (help) help.textContent = 'How many users are sending requests at the same time. Think of it like how many people are in line at once.';
    } else if (type === 'poisson') {
        if (label) label.textContent = 'Requests per Second (avg)';
        if (help) help.textContent = 'Average requests per second with random variation, simulating realistic bursty traffic patterns.';
    } else {
        if (label) label.textContent = 'Requests per Second';
        if (help) help.textContent = 'Sends exactly this many requests per second, regardless of how fast the server responds.';
    }
    saveConfig();
}

// Auto-Scale Concurrency checkbox
document.getElementById('use-achievable-qps').addEventListener('change', (e) => {
    config.use_achievable_qps = e.target.checked;
    saveConfig();
});

// Latency constraint
function setLatencyPercentile(pctl) {
    config.latency_constraint_percentile = pctl;
    ['p50', 'p90', 'p95', 'p99'].forEach(p => {
        const btn = document.getElementById('pctl-' + p);
        if (p === pctl) {
            btn.style.background = 'var(--rh-red-primary)';
            btn.style.color = 'white';
            btn.style.borderColor = 'var(--rh-red-primary)';
        } else {
            btn.style.background = '#FAFAFA';
            btn.style.color = '#475569';
            btn.style.borderColor = '#cbd5e1';
        }
    });
    saveConfig();
}

// Advanced vLLM settings
var advValueFields = ['max-model-len','gpu-memory-utilization','max-num-seqs','max-num-batched-tokens','dtype','kv-cache-dtype','pipeline-parallel-size','block-size','tool-call-parser','reasoning-parser','chat-template-content-format','dbo-prefill-token-threshold','dbo-decode-token-threshold','moe-backend','all2all-backend','headroom','memory-reserve-pct','model-loader-extra-config','cpu-offload-gb','weight-cpu-offload-gb','disk-offload-kv','http-timeout-keep-alive','prefix-cache-retention','ssm-conv-state-layout','num-speculative-tokens','speculative-model','override-generation-config','prefill-max-num-seqs','decode-max-num-seqs','prefill-max-num-batched-tokens','decode-max-num-batched-tokens','prefill-all2all-backend','decode-all2all-backend','prefill-gpu-memory-utilization','decode-gpu-memory-utilization','prefill-kv-cache-memory-bytes','decode-compilation-config','prefill-kernel-config'];
var advToggleFields = ['enable-prefix-caching','disable-custom-all-reduce','enable-auto-tool-choice','enable-expert-parallel','enable-dbo','enable-eplb','trust-remote-code','disable-log-requests','vllm-debug-logs','nccl-debug-logs','enable-bidirectional-kv','skip-asymmetric-mla-tp','enable-scale-out','prefill-enable-scale-out','decode-enable-scale-out'];

function updateAdvVllm() {
    var adv = {};
    advValueFields.forEach(function(f) {
        var modeEl = document.getElementById('adv-' + f + '-mode');
        var valEl = document.getElementById('adv-' + f + '-val');
        if (!modeEl) return;
        var mode = modeEl.value;
        var key = f.replace(/-/g, '_');

        // Special handling for disk-offload-kv (on/off + thread counts, no path — uses local_disk_path)
        if (f === 'disk-offload-kv') {
            var readEl = document.getElementById('adv-disk-offload-kv-read-threads');
            var writeEl = document.getElementById('adv-disk-offload-kv-write-threads');
            var isCustom = (mode === 'custom');
            readEl.disabled = !isCustom;
            writeEl.disabled = !isCustom;
            if (!isCustom) { readEl.value = ''; writeEl.value = ''; }
            if (isCustom) {
                adv[key] = { mode: mode, value: { enabled: true, read_threads: readEl.value ? parseInt(readEl.value) : 32, write_threads: writeEl.value ? parseInt(writeEl.value) : 16 } };
            } else {
                adv[key] = { mode: mode, value: null };
            }
            return;
        }

        // Value input enabled only in Custom mode (Auto = computed, Default/Off = not set)
        valEl.disabled = (mode !== 'custom');
        if (mode !== 'custom') valEl.value = '';
        var txtEl = document.getElementById('adv-' + f + '-txt');
        var effectiveValue = null;
        if (mode === 'custom') {
            if (txtEl && txtEl.style.display !== 'none') {
                txtEl.disabled = false;
                effectiveValue = txtEl.value || null;
            } else {
                effectiveValue = (valEl.value && valEl.value !== '__custom__') ? valEl.value : null;
            }
        } else if (txtEl) {
            txtEl.disabled = true;
        }
        adv[key] = { mode: mode, value: effectiveValue };
    });
    advToggleFields.forEach(function(f) {
        var modeEl = document.getElementById('adv-' + f + '-mode');
        if (!modeEl) return;
        var key = f.replace(/-/g, '_');
        adv[key] = { mode: modeEl.value };
    });
    // Speculative decoding fields — driven by the preset dropdown and -val inputs
    // (no -mode element exists, so they're not captured by the advValueFields loop).
    var specFields = document.getElementById('speculative-fields');
    if (specFields) {
        if (specFields.style.display !== 'none') {
            var specMethodVal = document.getElementById('adv-speculative-method-val');
            var specModelVal = document.getElementById('adv-speculative-model-val');
            var specTokensVal = document.getElementById('adv-num-speculative-tokens-val');
            var prefillSpecTokensVal = document.getElementById('adv-prefill-speculative-tokens-val');
            adv.speculative_method = specMethodVal ? specMethodVal.value : null;
            var specTokens = specTokensVal ? parseInt(specTokensVal.value, 10) : 0;
            adv.num_speculative_tokens = (specTokens > 0) ? { mode: 'custom', value: specTokens } : { mode: 'off', value: null };
            var prefillSpecTokens = prefillSpecTokensVal ? parseInt(prefillSpecTokensVal.value, 10) : 0;
            adv.prefill_speculative_num_tokens = (prefillSpecTokens > 0) ? { mode: 'custom', value: prefillSpecTokens } : { mode: 'off', value: null };
            adv.speculative_model = (specModelVal && specModelVal.value) ? { mode: 'custom', value: specModelVal.value } : { mode: 'auto' };
        } else {
            adv.speculative_method = null;
            adv.num_speculative_tokens = { mode: 'off', value: null };
            adv.speculative_model = { mode: 'auto', value: null };
        }
    }
    // Context parallelism entries — editable flag name + auto/custom value
    var ctxEntries = [];
    ['prefill', 'decode'].forEach(function(role) {
        var flag  = document.getElementById('ctx-' + role + '-flag');
        var mode  = document.getElementById('ctx-' + role + '-mode');
        var value = document.getElementById('ctx-' + role + '-value');
        if (!flag || !flag.value.trim() || (mode && mode.value === 'disabled')) return;
        var isCustom = mode && mode.value === 'custom';
        var numVal = isCustom && value ? parseInt(value.value) : null;
        ctxEntries.push({ flag: flag.value.trim(), value: (isCustom && numVal > 0) ? numVal : null });
    });
    adv.context_parallel_entries = ctxEntries;
    // Extra speculative config fields — checkbox-gated, dropdown key + free-text fallback
    var specExtraEnabled = document.getElementById('spec-extra-enabled');
    var specExtraEntries = [];
    if (specExtraEnabled && specExtraEnabled.checked) {
        [0, 1].forEach(function(i) {
            var sel = document.getElementById('spec-extra-key-' + i);
            var txt = document.getElementById('spec-extra-key-' + i + '-txt');
            var valEl = document.getElementById('spec-extra-val-' + i);
            if (!sel || !valEl) return;
            var key = (sel.value === '__custom__') ? (txt ? txt.value.trim() : '') : sel.value.trim();
            if (!key || valEl.value.trim() === '') return;
            var raw = valEl.value.trim();
            var parsed;
            var asInt = parseInt(raw, 10);
            if (!isNaN(asInt) && String(asInt) === raw) {
                parsed = asInt;
            } else {
                try { parsed = JSON.parse(raw); } catch(e) { parsed = raw; }
            }
            specExtraEntries.push({ key: key, value: parsed });
        });
    }
    adv.speculative_extra_config = specExtraEntries;
    // CPU KV Offload / dev/shm preset
    var kvOffloadPreset = document.getElementById('adv-kv-offload-preset');
    var shmSizeMode = document.getElementById('adv-shm-size-mode');
    var shmSizeVal = document.getElementById('adv-shm-size-val');
    if (kvOffloadPreset) {
        var kvPreset = kvOffloadPreset.value;
        adv.host_ipc = (kvPreset === 'hostipc');
        if (kvPreset === 'shm' && shmSizeMode && shmSizeMode.value === 'custom' && shmSizeVal && shmSizeVal.value) {
            adv.shm_size_gb = { mode: 'custom', value: parseInt(shmSizeVal.value, 10) };
        } else {
            adv.shm_size_gb = { mode: 'auto' };
        }
    }
    // Attention config (prefill / decode) — driven by select dropdowns
    ['prefill', 'decode'].forEach(function(role) {
        var sel = document.getElementById('adv-' + role + '-attention-config-val');
        var val = sel ? sel.value.trim() : '';
        adv[role + '_attention_config'] = val ? { mode: 'custom', value: val } : { mode: 'auto' };
    });
    // Include raw text mode info
    adv._mode = config.advanced_vllm_mode || 'form';
    adv._raw_text = config.advanced_vllm_raw || '';
    config.advanced_vllm = adv;
    saveConfig();
    if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
}

function restoreAdvVllm() {
    var adv = config.advanced_vllm;
    if (!adv) return;
    advValueFields.forEach(function(f) {
        var key = f.replace(/-/g, '_');
        var setting = adv[key];
        if (!setting) return;
        var modeEl = document.getElementById('adv-' + f + '-mode');
        var valEl = document.getElementById('adv-' + f + '-val');
        if (modeEl) {
            modeEl.value = setting.mode || 'auto';
            // Legacy sessions saved mode 'auto' on fields that no longer offer
            // it (now Default/Disabled) — fall back to the field's default
            if (modeEl.selectedIndex === -1) modeEl.selectedIndex = 0;
        }

        // Special handling for disk-offload-kv (on/off + thread counts)
        if (f === 'disk-offload-kv') {
            var readEl = document.getElementById('adv-disk-offload-kv-read-threads');
            var writeEl = document.getElementById('adv-disk-offload-kv-write-threads');
            var isCustom = (setting.mode === 'custom');
            if (readEl) readEl.disabled = !isCustom;
            if (writeEl) writeEl.disabled = !isCustom;
            if (isCustom && setting.value && typeof setting.value === 'object') {
                if (readEl) readEl.value = setting.value.read_threads || '';
                if (writeEl) writeEl.value = setting.value.write_threads || '';
            }
            return;
        }

        if (valEl) {
            valEl.disabled = (setting.mode !== 'custom');
            var txtEl = document.getElementById('adv-' + f + '-txt');
            if (setting.mode === 'custom' && setting.value != null) {
                var knownOption = null;
                try {
                    if (valEl.tagName === 'SELECT') {
                        knownOption = Array.from(valEl.options).find(function(o) { return o.value === setting.value; });
                    }
                } catch(e) {}
                if (valEl.tagName !== 'SELECT') {
                    valEl.value = setting.value;
                } else if (knownOption && setting.value !== '__custom__') {
                    valEl.value = setting.value;
                    valEl.style.display = '';
                    if (txtEl) { txtEl.style.display = 'none'; txtEl.disabled = true; }
                } else if (txtEl) {
                    valEl.style.display = 'none';
                    txtEl.value = setting.value;
                    txtEl.style.display = 'inline-block';
                    txtEl.disabled = false;
                }
            }
        }
    });
    advToggleFields.forEach(function(f) {
        var key = f.replace(/-/g, '_');
        var setting = adv[key];
        if (!setting) return;
        var modeEl = document.getElementById('adv-' + f + '-mode');
        if (modeEl) modeEl.value = setting.mode || 'auto';
    });
    // Restore speculative decoding fields (method/model/tokens — no mode element)
    if (adv.speculative_method && adv.speculative_method !== 'off') {
        var specFields = document.getElementById('speculative-fields');
        var specMethod = document.getElementById('adv-speculative-method-val');
        var specModel = document.getElementById('adv-speculative-model-val');
        var specTokens = document.getElementById('adv-num-speculative-tokens-val');
        if (specFields) specFields.style.display = 'block';
        if (specMethod) specMethod.value = adv.speculative_method;
        if (specModel && adv.speculative_model && adv.speculative_model.mode === 'custom' && adv.speculative_model.value) {
            specModel.value = adv.speculative_model.value;
        }
        if (specTokens) {
            var tokVal = (adv.num_speculative_tokens && adv.num_speculative_tokens.mode === 'custom' && adv.num_speculative_tokens.value != null)
                ? adv.num_speculative_tokens.value : 3;
            specTokens.value = tokVal;
        }
        var prefillSpecTokens = document.getElementById('adv-prefill-speculative-tokens-val');
        if (prefillSpecTokens && adv.prefill_speculative_num_tokens && adv.prefill_speculative_num_tokens.mode === 'custom' && adv.prefill_speculative_num_tokens.value != null) {
            prefillSpecTokens.value = adv.prefill_speculative_num_tokens.value;
        }
    }
    // Restore context parallelism entries — populate inputs FIRST, then show section
    var ctxPreset = config.ctx_parallel_preset || 'off';
    var ctxPresetEl = document.getElementById('adv-ctx-parallel-preset');
    if (ctxPresetEl) ctxPresetEl.value = ctxPreset;
    if (ctxPreset !== 'off') {
        // Populate input fields before calling applyCtxParallelPreset so updateAdvVllm
        // reads the correct values when it runs inside applyCtxParallelPreset.
        if (adv && Array.isArray(adv.context_parallel_entries)) {
            adv.context_parallel_entries.forEach(function(entry, i) {
                var role = i === 0 ? 'prefill' : 'decode';
                var flagEl  = document.getElementById('ctx-' + role + '-flag');
                var modeEl  = document.getElementById('ctx-' + role + '-mode');
                var valueEl = document.getElementById('ctx-' + role + '-value');
                if (flagEl) flagEl.value = entry.flag;
                if (entry.value && modeEl && valueEl) {
                    modeEl.value = 'custom';
                    valueEl.style.display = 'inline-block';
                    valueEl.value = entry.value;
                }
            });
        }
        if (typeof applyCtxParallelPreset === 'function') applyCtxParallelPreset(ctxPreset);
    }
    // Restore extra speculative config fields
    if (adv) {
        var extraSpec = adv.speculative_extra_config || [];
        var hasExtra = extraSpec.length > 0;
        var toggleEl = document.getElementById('spec-extra-enabled');
        if (toggleEl) { toggleEl.checked = hasExtra; if (typeof toggleSpecExtra === 'function') toggleSpecExtra(hasExtra); }
        [0, 1].forEach(function(i) {
            var sel = document.getElementById('spec-extra-key-' + i);
            var txt = document.getElementById('spec-extra-key-' + i + '-txt');
            var valEl = document.getElementById('spec-extra-val-' + i);
            var entry = extraSpec[i];
            var key = (entry && entry.key) ? entry.key : '';
            if (sel) {
                var known = Array.from(sel.options).some(function(o) { return o.value === key && o.value !== '' && o.value !== '__custom__'; });
                if (key && known) { sel.value = key; if (txt) txt.style.display = 'none'; }
                else if (key) { sel.value = '__custom__'; if (txt) { txt.style.display = 'block'; txt.value = key; } }
                else { sel.value = ''; if (txt) { txt.style.display = 'none'; txt.value = ''; } }
            }
            if (valEl) valEl.value = (entry && entry.value !== undefined) ? String(entry.value) : '';
        });
    }
    // Restore CPU KV Offload preset
    var kvOffloadPresetEl = document.getElementById('adv-kv-offload-preset');
    if (kvOffloadPresetEl && adv) {
        var kvPreset = 'off';
        if (adv.host_ipc) kvPreset = 'hostipc';
        else if (adv.shm_size_gb && adv.shm_size_gb.mode === 'custom') kvPreset = 'shm';
        kvOffloadPresetEl.value = kvPreset;
        if (typeof applyKvOffloadPreset === 'function') applyKvOffloadPreset(kvPreset);
        if (kvPreset === 'shm' && adv.shm_size_gb && adv.shm_size_gb.mode === 'custom') {
            var shmModeEl = document.getElementById('adv-shm-size-mode');
            var shmValEl = document.getElementById('adv-shm-size-val');
            if (shmModeEl) shmModeEl.value = 'custom';
            if (shmValEl) { shmValEl.style.display = 'inline-block'; shmValEl.value = adv.shm_size_gb.value || ''; }
        }
    }
    // Restore attention-config preset + select values — same pattern: values first, then preset
    var attnPreset = config.attention_preset || 'off';
    var attnPresetEl = document.getElementById('adv-attention-preset');
    if (attnPresetEl) attnPresetEl.value = attnPreset;
    if (attnPreset !== 'off') {
        if (adv) {
            ['prefill', 'decode'].forEach(function(role) {
                var cfg = adv[role + '_attention_config'];
                if (cfg && cfg.mode === 'custom' && cfg.value) {
                    var sel = document.getElementById('adv-' + role + '-attention-config-val');
                    if (sel) sel.value = cfg.value;
                }
            });
        }
        if (typeof applyAttentionPreset === 'function') applyAttentionPreset(attnPreset);
    }
    // Restore raw text mode
    var advMode = config.advanced_vllm_mode || (adv && adv._mode) || 'form';
    var advRaw = config.advanced_vllm_raw || (adv && adv._raw_text) || '';
    if (advMode === 'raw') {
        setAdvVllmMode('raw');
        var textarea = document.getElementById('adv-vllm-raw-text');
        if (textarea && advRaw) textarea.value = advRaw;
    }
    // Per-model capability fetch — grey out unsupported Advanced vLLM toggles
    if (config.model && typeof window.fetchCapabilities === 'function') {
        window.fetchCapabilities(config.model);
    }
}

// ── Capability gating — per-model availability from core/vllm_capabilities.py ──
// Fetched via GET /api/capabilities?model= or POST /api/capabilities; the UI
// greys out unsupported toggles and shows the vLLM reason as a tooltip.
// Optimizer re-validates defensively (direct API bypasses UI).

window._capabilityAvailability = null;  // last /api/capabilities availability map
window._capabilityModel = null;

window._applyAdvCapabilities = function(availability, model) {
    if (!availability) return;
    window._capabilityAvailability = availability;
    window._capabilityModel = model || null;
    var gatedCount = 0;
    function gateField(f, keyOverride) {
        var key = keyOverride || f.replace(/-/g, '_');
        var av = availability[key];
        if (!av) return;
        var modeEl = document.getElementById('adv-' + f + '-mode');
        var valEl = document.getElementById('adv-' + f + '-val');
        var row = modeEl ? modeEl.closest('tr') : null;
        if (!row && valEl) row = valEl.closest('tr');
        // Toggle fields have only modeEl
        if (!modeEl && !valEl) return;
        if (!av.available) {
            gatedCount++;
            if (modeEl) {
                // Preserve user's previous custom value in.dataset so we can restore if model changes back
                if (modeEl.value === 'custom' || modeEl.value === 'on') {
                    // Downgrade to safe default: off for toggles, auto/default for values
                    var isToggle = advToggleFields.indexOf(f) !== -1;
                    modeEl.value = isToggle ? 'off' : (modeEl.options[0] ? modeEl.options[0].value : 'auto');
                    if (valEl) { valEl.disabled = true; valEl.value = ''; }
                    // Also clear config.advanced_vllm entry if present
                    try {
                        if (config.advanced_vllm && config.advanced_vllm[key]) {
                            delete config.advanced_vllm[key];
                        }
                    } catch(e) {}
                }
                modeEl.disabled = true;
                modeEl.title = av.reason || 'Not supported for this model';
                modeEl.style.opacity = '0.5';
                modeEl.style.cursor = 'not-allowed';
            }
            if (valEl) {
                valEl.disabled = true;
                valEl.title = av.reason || 'Not supported for this model';
                valEl.style.opacity = '0.5';
            }
            if (row) {
                row.style.opacity = '0.45';
                row.title = av.reason || 'Not supported for this model';
                row.style.background = '#f9fafb';
            }
        } else {
            if (modeEl) {
                modeEl.disabled = false;
                modeEl.title = '';
                modeEl.style.opacity = '1';
                modeEl.style.cursor = '';
            }
            if (valEl) {
                // val disabled state is controlled by mode; don't blindly enable
                var curMode = modeEl ? modeEl.value : 'auto';
                valEl.disabled = (curMode !== 'custom');
                valEl.title = '';
                valEl.style.opacity = '1';
            }
            if (row) {
                row.style.opacity = '1';
                row.title = '';
                row.style.background = '';
            }
        }
    }
    advValueFields.forEach(function(f) { gateField(f); });
    advToggleFields.forEach(function(f) { gateField(f); });
    // Speculative preset dropdown — gate the whole section on supports_mtp
    var specPreset = document.getElementById('adv-speculative-preset');
    var specFields = document.getElementById('speculative-fields');
    if (specPreset) {
        var mtpAv = availability['speculative_method'] || availability['num_speculative_tokens'];
        if (mtpAv && !mtpAv.available) {
            specPreset.disabled = true;
            specPreset.title = mtpAv.reason || 'MTP not supported for this model';
            specPreset.style.opacity = '0.5';
            if (specFields) { specFields.style.opacity = '0.45'; specFields.title = mtpAv.reason || ''; }
            // Auto-collapse speculative if it was open for unsupported model
            if (specFields && specFields.style.display !== 'none') {
                specFields.style.display = 'none';
                specPreset.value = 'off';
                try { if (typeof saveConfig === 'function') saveConfig(); } catch(e){}
            }
        } else {
            specPreset.disabled = false;
            specPreset.title = '';
            specPreset.style.opacity = '1';
            if (specFields) { specFields.style.opacity = '1'; specFields.title = ''; }
        }
    }
    // Pipeline parallel — gate
    var ppAv = availability['pipeline_parallel_size'];
    if (ppAv && !ppAv.available) {
        var ppMode = document.getElementById('adv-pipeline-parallel-size-mode');
        var ppVal = document.getElementById('adv-pipeline-parallel-size-val');
        if (ppMode) { ppMode.disabled = true; ppMode.title = ppAv.reason || ''; ppMode.style.opacity = '0.5'; }
        if (ppVal) { ppVal.disabled = true; ppVal.title = ppAv.reason || ''; }
    }
    // Show banner if any gated
    var banner = document.getElementById('adv-capability-banner');
    if (gatedCount > 0) {
        if (!banner) {
            var body = document.getElementById('advanced-vllm-body');
            if (body) {
                banner = document.createElement('div');
                banner.id = 'adv-capability-banner';
                banner.style.cssText = 'background:#fef3c7;border:1px solid #f59e0b;border-radius:8px;padding:10px 14px;margin-bottom:12px;color:#92400e;font-size:0.97em;';
                body.insertBefore(banner, body.firstChild);
            }
        }
        if (banner) {
            banner.style.display = 'block';
            banner.innerHTML = '⚠️ ' + gatedCount + ' setting(s) disabled for <strong>' + _escS(model || config.model || 'this model') + '</strong> — not supported by vLLM ' + (availability._vllm_version ? 'v' + availability._vllm_version : 'v0.31.0') + '. Hover for reason.';
        }
    } else if (banner) {
        banner.style.display = 'none';
    }
    // Also validate incompatible combos (speculative + lora) via FEATURE_INCOMPATIBILITIES hint
    try {
        if (config.lora_enabled && specPreset && specPreset.value !== 'off') {
            var specAv = availability['speculative_method'];
            if (specAv && specAv.available) {
                // Still warn — incompatibility is not a capability gate but a feature conflict
                if (typeof logToConsole === 'function') logToConsole('⚠️ LoRA and speculative decoding are incompatible (vLLM Feature×Feature matrix) — disable one', 'warning');
            }
        }
    } catch(e){}
};

window.fetchCapabilities = function(model) {
    model = (model || config.model || '').trim();
    if (!model) {
        window._capabilityAvailability = null;
        var banner = document.getElementById('adv-capability-banner');
        if (banner) banner.style.display = 'none';
        // Re-enable all gated fields (unknown model = allow all)
        advValueFields.forEach(function(f) {
            var modeEl = document.getElementById('adv-' + f + '-mode');
            var valEl = document.getElementById('adv-' + f + '-val');
            if (modeEl) { modeEl.disabled = false; modeEl.title=''; modeEl.style.opacity='1'; modeEl.style.cursor=''; }
            if (valEl) { valEl.title=''; valEl.style.opacity='1'; }
            if (modeEl && modeEl.closest('tr')) { var r=modeEl.closest('tr'); r.style.opacity='1'; r.title=''; r.style.background=''; }
        });
        advToggleFields.forEach(function(f) {
            var modeEl = document.getElementById('adv-' + f + '-mode');
            if (modeEl) { modeEl.disabled = false; modeEl.title=''; modeEl.style.opacity='1'; modeEl.style.cursor=''; }
            if (modeEl && modeEl.closest('tr')) { var r=modeEl.closest('tr'); r.style.opacity='1'; r.title=''; r.style.background=''; }
        });
        var sp = document.getElementById('adv-speculative-preset');
        if (sp) { sp.disabled=false; sp.title=''; sp.style.opacity='1'; }
        return;
    }
    var headers = {};
    if (config.hf_token) headers['X-HuggingFace-Token'] = config.hf_token;
    fetch('/api/capabilities?model=' + encodeURIComponent(model), { headers: headers })
        .then(function(r){ return r.json(); })
        .then(function(d){
            if (d.success && d.availability) {
                // Stash version for banner
                if (d.capabilities && d.capabilities.vllm_version) d.availability._vllm_version = d.capabilities.vllm_version;
                window._applyAdvCapabilities(d.availability, d.model);
                if (typeof logToConsole === 'function' && d.capabilities) {
                    var caps = d.capabilities;
                    var parts = [];
                    if (caps.is_moe) parts.push('MoE');
                    if (caps.supports_pp) parts.push('PP');
                    if (caps.supports_mtp) parts.push('MTP');
                    if (caps.is_mla) parts.push('MLA');
                    if (caps.has_hybrid_attention) parts.push('Hybrid');
                    if (caps.supports_eplb) parts.push('EPLB');
                    if (parts.length) logToConsole('ℹ️ Capabilities for ' + model + ': ' + parts.join(' · '), 'info');
                }
            } else if (!d.success && d.reason) {
                if (typeof logToConsole === 'function') logToConsole('ℹ️ Capabilities unknown for ' + model + ' (' + d.reason + ') — all settings available', 'info');
            }
        })
        .catch(function(e){ console.warn('fetchCapabilities failed', e); });
};

// Auto-fetch on model change — called from model-info.js and restore paths
window.refreshCapabilities = function() {
    window.fetchCapabilities(config.model);
};

function resetAdvVllm() {
    advValueFields.forEach(function(f) {
        var modeEl = document.getElementById('adv-' + f + '-mode');
        var valEl = document.getElementById('adv-' + f + '-val');
        // First option is the field's default mode (Auto / Default / Disabled)
        if (modeEl) modeEl.selectedIndex = 0;
        if (valEl) { valEl.disabled = true; valEl.value = ''; }
        if (f === 'disk-offload-kv') {
            var readEl = document.getElementById('adv-disk-offload-kv-read-threads');
            var writeEl = document.getElementById('adv-disk-offload-kv-write-threads');
            if (readEl) { readEl.disabled = true; readEl.value = ''; }
            if (writeEl) { writeEl.disabled = true; writeEl.value = ''; }
        }
    });
    advToggleFields.forEach(function(f) {
        var modeEl = document.getElementById('adv-' + f + '-mode');
        if (modeEl) modeEl.value = 'auto';
    });
    config.advanced_vllm = null;
    saveConfig();
}

function toggleAdvVllmCustom(enabled) {
    config.advanced_vllm_custom_enabled = enabled;
    var section = document.getElementById('adv-vllm-custom-section');
    if (section) section.style.display = enabled ? 'block' : 'none';
    saveConfig();
}

function updateExtraEnvVars() {
    var text = (document.getElementById('adv-extra-env-text') || {}).value || '';
    var envVars = [];
    text.split('\n').forEach(function(line) {
        line = line.trim();
        if (!line || line.startsWith('#')) return;
        var eq = line.indexOf('=');
        if (eq > 0) {
            envVars.push({ name: line.substring(0, eq).trim(), value: line.substring(eq + 1).trim() });
        }
    });
    config.extra_env_vars = envVars.length > 0 ? envVars : null;
    saveConfig();
}

function setAdvVllmMode(mode) {
    var formBtn = document.getElementById('adv-mode-form-btn');
    var rawBtn = document.getElementById('adv-mode-raw-btn');
    var formSection = document.getElementById('adv-vllm-form-section');
    var rawSection = document.getElementById('adv-vllm-raw-section');
    if (mode === 'raw') {
        formBtn.style.borderColor = '#cbd5e1'; formBtn.style.background = '#fafafa';
        rawBtn.style.borderColor = 'var(--rh-red-primary)'; rawBtn.style.background = 'linear-gradient(135deg,#fef2f2,#fee2e2)';
        if (formSection) formSection.style.display = 'none';
        if (rawSection) rawSection.style.display = 'block';
        populateRawFromForm();
    } else {
        rawBtn.style.borderColor = '#cbd5e1'; rawBtn.style.background = '#fafafa';
        formBtn.style.borderColor = 'var(--rh-red-primary)'; formBtn.style.background = 'linear-gradient(135deg,#fef2f2,#fee2e2)';
        if (formSection) formSection.style.display = 'block';
        if (rawSection) rawSection.style.display = 'none';
    }
    config.advanced_vllm_mode = mode;
    saveConfig();
}

function populateRawFromForm() {
    var lines = [];
    var isl = config.isl || 2048;
    var osl = config.osl || 512;

    // Auto-computed values (what the optimizer would set)
    var autoMaxModelLen = Math.ceil((isl + osl) * 1.05);
    var modelCap = (config.model_max_tokens || 0) > 1 ? config.model_max_tokens : 0;
    if (modelCap > 1) autoMaxModelLen = Math.min(autoMaxModelLen, modelCap);
    var autoBlockSize = Math.pow(2, Math.ceil(Math.log2(Math.max(1, Math.sqrt(isl + osl)))));
    autoBlockSize = Math.max(8, Math.min(512, autoBlockSize));

    var valueDefaults = {
        'max-model-len': autoMaxModelLen,
        'block-size': autoBlockSize,
    };

    var toggleDefaults = {
        'trust-remote-code': true, 'enable-prefix-caching': true,
        'disable-custom-all-reduce': false, 'enable-auto-tool-choice': false,
        'enable-expert-parallel': false, 'enable-dbo': false, 'enable-eplb': false,
        'vllm-debug-logs': false, 'nccl-debug-logs': false
    };

    // Value settings: use custom if set, otherwise auto-computed defaults
    advValueFields.forEach(function(f) {
        var modeEl = document.getElementById('adv-' + f + '-mode');
        var valEl = document.getElementById('adv-' + f + '-val');
        if (!modeEl || !valEl) return;
        if (modeEl.value === 'custom' && valEl.value) {
            lines.push('--' + f + ' ' + valEl.value);
        } else if (valueDefaults[f] != null) {
            lines.push('--' + f + ' ' + valueDefaults[f]);
        }
    });

    // Toggle flags (skip internal-only flags that don't map to vLLM args)
    var skipFlags = {'disable-log-requests':1, 'vllm-debug-logs':1, 'nccl-debug-logs':1};
    advToggleFields.forEach(function(f) {
        if (skipFlags[f]) return;
        var modeEl = document.getElementById('adv-' + f + '-mode');
        if (!modeEl) return;
        var mode = modeEl.value;
        var on = mode === 'auto' ? (toggleDefaults[f] || false) : mode === 'on';
        if (on) lines.push('--' + f);
    });

    // Always-on flags from upstream defaults
    lines.push('--disable-access-log-for-endpoints=/health,/metrics');

    // MoE/EP flags — shown commented out so users know they exist.
    // Auto-enabled at runtime when MoE model detected.
    lines.push('');
    lines.push('# MoE / Expert Parallel flags (auto-enabled for MoE models)');
    lines.push('# Uncomment to force-enable for any model:');
    var moeFlags = [
        {flag: 'enable-expert-parallel', desc: 'Split experts across GPUs'},
        {flag: 'enable-dbo', desc: 'Dual Batch Overlap (overlaps compute + comms)'},
        {flag: 'enable-eplb', desc: 'Expert-Parallel Load Balancing'},
    ];
    var moeVals = [
        {flag: 'moe-backend', val: 'deep_gemm', desc: 'MoE computation kernel'},
        {flag: 'all2all-backend', val: 'deepep_high_throughput', desc: 'EP communication (prefill)'},
    ];
    moeFlags.forEach(function(m) {
        var el = document.getElementById('adv-' + m.flag + '-mode');
        var on = el && (el.value === 'on' || (el.value === 'auto' && toggleDefaults[m.flag]));
        lines.push((on ? '' : '# ') + '--' + m.flag);
    });
    moeVals.forEach(function(m) {
        var el = document.getElementById('adv-' + m.flag + '-mode');
        var valEl = document.getElementById('adv-' + m.flag + '-val');
        var on = el && el.value === 'custom' && valEl && valEl.value;
        lines.push((on ? '' : '# ') + '--' + m.flag + ' ' + (on ? valEl.value : m.val));
    });

    var textarea = document.getElementById('adv-vllm-raw-text');
    if (textarea) {
        var header = '# vLLM serve flags — edit freely, one flag per line\n';
        header += '# Model name, --port, --tensor-parallel-size,\n';
        header += '# --gpu-memory-utilization, and --data-parallel-*\n';
        header += '# are managed by the optimizer\n\n';
        textarea.value = header + lines.join('\n');
    }
}

function updateAdvVllmRaw() {
    var textarea = document.getElementById('adv-vllm-raw-text');
    if (!textarea) return;
    config.advanced_vllm_raw = textarea.value;
    if (!config.advanced_vllm) config.advanced_vllm = {};
    config.advanced_vllm._mode = 'raw';
    config.advanced_vllm._raw_text = textarea.value;
    saveConfig();
}

document.getElementById('latency-target-input').addEventListener('change', (e) => {
    var v = parseInt(e.target.value) || 500;
    config.latency_constraint_ms = Math.max(1, Math.min(60000, v));
    saveConfig();
});

function setTpPairTopN(n) {
    config.tp_pair_top_n = n;
    [1, 2, 3, 4].forEach(v => {
        const btn = document.getElementById('tp-depth-' + v);
        if (v === n) {
            btn.style.background = 'var(--rh-red-primary)';
            btn.style.color = 'white';
            btn.style.borderColor = 'var(--rh-red-primary)';
        } else {
            btn.style.background = '#FAFAFA';
            btn.style.color = '#475569';
            btn.style.borderColor = '#cbd5e1';
        }
    });
    if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
    saveConfig();
}

function setPdSearchMode(mode) {
    config.pd_search_mode = mode;
    ['smart', 'exhaustive'].forEach(m => {
        const btn = document.getElementById('pd-search-' + m);
        if (!btn) return;
        if (m === mode) {
            btn.style.background = 'var(--rh-red-primary)';
            btn.style.color = 'white';
            btn.style.borderColor = 'var(--rh-red-primary)';
        } else {
            btn.style.background = '#FAFAFA';
            btn.style.color = '#475569';
            btn.style.borderColor = '#cbd5e1';
        }
    });
    if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
    saveConfig();
}

function setPrefixCacheMode(mode) {
    config.prefix_cache_mode = mode;
    var btnMap = {identical: 'pcm-identical', shared_prefix: 'pcm-shared', multi_group: 'pcm-multi'};
    Object.keys(btnMap).forEach(m => {
        var btns = document.querySelectorAll('#' + btnMap[m] + ', #' + btnMap[m] + '-mt');
        btns.forEach(btn => {
            if (m === mode) {
                btn.style.background = 'var(--rh-red-primary)';
                btn.style.color = 'white';
                btn.style.borderColor = 'var(--rh-red-primary)';
            } else {
                btn.style.background = '#FAFAFA';
                btn.style.color = '#475569';
                btn.style.borderColor = '#cbd5e1';
            }
        });
    });
    var groupsWrap = document.getElementById('prefix-cache-groups-wrap');
    if (groupsWrap) groupsWrap.style.display = mode === 'multi_group' ? 'block' : 'none';
    var groupsWrapMt = document.getElementById('prefix-cache-groups-wrap-mt');
    if (groupsWrapMt) groupsWrapMt.style.display = mode === 'multi_group' ? 'block' : 'none';
    updatePrefixCacheModeDesc();
    saveConfig();
}

function updatePrefixCacheModeDesc() {
    var descs = document.querySelectorAll('#prefix-cache-mode-desc, #prefix-cache-mode-desc-mt');
    if (!descs || descs.length === 0) return;
    var pct = config.prefix_cache_hit_pct || 0;
    var mode = config.prefix_cache_mode || 'identical';
    var unique = 100 - pct;
    var html;
    if (mode === 'shared_prefix') {
        html = '<strong style="color:#0369a1;">Shared Prefix</strong> &mdash; Every prompt starts with the same <strong>' + pct + '%</strong> of tokens (the shared prefix), followed by <strong>' + unique + '%</strong> unique tokens. All requests get partial cache hits &mdash; the shared portion is served from KV cache, only the unique suffix needs computation.<br><br>' +
            '<span style="color:#64748b;">Simulates: system prompts, few-shot examples, or shared context that is common across all requests.</span>';
    } else if (mode === 'multi_group') {
        var groups = config.prefix_cache_groups || 5;
        html = '<strong style="color:#0369a1;">Multi-Group</strong> &mdash; <strong>' + groups + ' distinct prompt groups</strong>, each with its own shared prefix. <strong>' + pct + '%</strong> of requests belong to one of the groups (cache hit if routed to the right pod). The remaining <strong>' + unique + '%</strong> are fully unique (cache miss).<br><br>' +
            '<span style="color:#64748b;">Simulates: multi-tenant deployments where different applications or users have different system prompts. Tests EPP routing precision &mdash; the gateway must route each request to the pod that has that specific group\'s prefix cached.</span>';
    } else {
        html = '<strong style="color:#0369a1;">Identical Prompts</strong> &mdash; <strong>' + pct + '%</strong> of requests use the exact same prompt (full cache hit). The remaining <strong>' + unique + '%</strong> are completely unique prompts (cache miss).<br><br>' +
            '<span style="color:#64748b;">Simulates: popular queries, FAQ-style workloads, or repeated API calls with the same input.</span>';
    }
    descs.forEach(desc => {
        desc.innerHTML = html;
    });
}

function toggleEppCustomMode(enabled) {
    config.epp_custom_enabled = enabled;
    var section = document.getElementById('epp-custom-section');
    if (section) section.style.display = enabled ? 'block' : 'none';
    var defSection = document.getElementById('epp-default-version-section');
    if (defSection) defSection.style.display = enabled ? 'none' : 'block';
    saveConfig();
}

function toggleEppBenchmark(enabled) {
    config.epp_benchmark = enabled;
    var cb = document.getElementById('epp-benchmark-enabled');
    if (cb) cb.checked = enabled;
    var toggle = document.getElementById('epp-benchmark-toggle');
    if (toggle) { if (enabled) toggle.classList.add('active'); else toggle.classList.remove('active'); }
    var inner = document.getElementById('epp-benchmark-inner');
    if (inner) { inner.style.display = enabled ? 'block' : 'none'; inner.style.opacity = enabled ? '1' : '0.5'; }
    saveConfig();
}

function toggleEppApplyTuned(enabled) {
    config.epp_apply_tuned = enabled;
    var cb = document.getElementById('epp-apply-tuned');
    if (cb) cb.checked = enabled;
    var toggle = document.getElementById('epp-apply-tuned-toggle');
    if (toggle) { if (enabled) toggle.classList.add('active'); else toggle.classList.remove('active'); }
    saveConfig();
}

function setEppDefaultVersion(ver) {
    if (ver === 'auto' || !ver) ver = '3.6';
    config.epp_default_version = ver;
    // Update card visuals — selected gets purple border + highlight
    document.querySelectorAll('[data-epp-default]').forEach(function(el) {
        var on = el.dataset.eppDefault === ver;
        el.style.borderColor = on ? '#7c3aed' : '#cbd5e1';
        el.style.background = on ? 'linear-gradient(135deg,#faf5ff,#f3e8ff)' : '#fafafa';
        if (on) el.classList.add('selected'); else el.classList.remove('selected');
    });
    if (typeof logToConsole === 'function') {
        var _labels = {'3.6': 'RHAIIS 3.6', '3.5': 'RHAIIS 3.5'};
        logToConsole('EPP upstream default: ' + (_labels[ver] || ver), 'info');
    }
    saveConfig();
}

function restoreEppDefaultVersion() {
    var v = config.epp_default_version;
    if (!v || v === 'auto') v = '3.6';
    setEppDefaultVersion(v);
}
// Fallback delegates in case inline onclick is blocked (CSP/proxy overlay)
document.addEventListener('click', function(e) {
    var card = e.target.closest && e.target.closest('[data-epp-default]');
    if (card && card.dataset.eppDefault) {
        setEppDefaultVersion(card.dataset.eppDefault);
        return;
    }
    var eppCard = e.target.closest && e.target.closest('[data-epp]');
    if (eppCard && eppCard.dataset.epp) {
        setEppPreset(eppCard.dataset.epp);
    }
});

function setEppPreset(preset) {
    config.epp_preset = preset;
    document.querySelectorAll('[data-epp]').forEach(function(el) {
        var on = el.dataset.epp === preset;
        if (on) {
            if (preset === 'auto') {
                el.style.borderColor = '#7c3aed';
                el.style.background = 'linear-gradient(135deg,#faf5ff,#f3e8ff)';
            } else {
                el.style.borderColor = 'var(--rh-red-primary)';
                el.style.background = 'linear-gradient(135deg,#fef2f2,#fee2e2)';
            }
            el.classList.add('selected');
        } else {
            el.style.borderColor = '#cbd5e1';
            el.style.background = '#fafafa';
            el.classList.remove('selected');
        }
    });
    if (typeof logToConsole === 'function') {
        var _eppLabels = {auto: 'Auto (Workload-Aware)', balanced: 'Balanced', cache_optimized: 'Cache Optimized', queue_balanced: 'Queue Balanced', latency_aware: 'Latency Aware', custom: 'Custom'};
        logToConsole('EPP preset: ' + (_eppLabels[preset] || preset), 'info');
    }
    var editor = document.getElementById('epp-custom-editor');
    if (editor) editor.style.display = preset === 'custom' ? 'block' : 'none';
    if (preset === 'custom') populateCustomFromAuto();
    updateAutoEppPreview();
    saveConfig();
}

function populateCustomFromAuto() {
    // Fetch the auto-derived weights and pre-fill the custom editor so the
    // user starts from the workload-aware values, not hardcoded defaults
    var payload = {
        isl: parseInt(config.isl) || 1000,
        osl: parseInt(config.osl) || 100,
        prefix_cache_hit_pct: parseInt(config.prefix_cache_hit_pct) || 0,
        prefix_cache_mode: config.prefix_cache_mode || 'identical',
        prefix_cache_groups: parseInt(config.prefix_cache_groups) || 1,
        qps: parseInt(config.users) || parseInt(config.qps) || 10,
        turns: parseInt(config.turns) || 1,
        use_corpus: !!config.use_corpus,
        latency_constraint_enabled: !!config.latency_constraint_enabled,
        lora_enabled: !!config.lora_enabled,
        lora_num_adapters: config.lora_enabled ? (parseInt(config.lora_num_adapters) || 0) : 0,
        max_num_seqs: 256,
        total_gpus: parseInt(config.total_gpus) || 16,
        architecture: 'aggregated',
        replicas: parseInt(config.total_gpus) || 16,
        lora_max_loras: config.lora_enabled
            ? Math.ceil((parseInt(config.lora_num_adapters) || 0) / (parseInt(config.total_gpus) || 16))
            : null,
    };

    fetch('/api/epp/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    })
    .then(function(r) { return r.json(); })
    .then(function(d) {
        if (!d.success) return;
        var w = d.weights;
        var fields = {
            'epp-plugin-prefix-cache': w.prefix_cache_weight > 0,
            'epp-weight-prefix-cache': w.prefix_cache_weight || 3,
            'epp-plugin-kv-cache': w.kv_cache_enabled,
            'epp-weight-kv-cache': w.kv_cache_weight || 2,
            'epp-plugin-queue': w.queue_weight > 0,
            'epp-weight-queue': w.queue_weight || 2,
            'epp-plugin-active-request': w.active_request_enabled,
            'epp-weight-active-request': w.active_request_weight || 2,
            'epp-plugin-session-aware': w.session_aware_enabled,
            'epp-weight-session-aware': w.session_aware_weight || 5,
            'epp-plugin-no-hit-lru': w.no_hit_lru_enabled,
            'epp-weight-no-hit-lru': w.no_hit_lru_weight || 1,
        };
        // LoRA affinity is a custom-only plugin (not in the standard auto result keys)
        if (w.lora_affinity_enabled) {
            fields['epp-plugin-load-aware'] = false;
        }
        Object.keys(fields).forEach(function(id) {
            var el = document.getElementById(id);
            if (!el) return;
            if (el.type === 'checkbox') {
                el.checked = !!fields[id];
            } else {
                el.value = fields[id];
            }
        });
        // Also set the session-affinity mode dropdown
        var modeEl = document.getElementById('epp-session-affinity-mode');
        if (modeEl) modeEl.value = w.session_affinity_mode || 'filter';
        // Set LRU capacity checkbox
        var lruCb = document.getElementById('epp-param-lru-capacity-enabled');
        var lruInput = document.getElementById('epp-param-lru-capacity');
        if (lruCb && lruInput) {
            var hasLru = w.no_hit_lru_enabled;
            lruCb.checked = !!hasLru;
            if (hasLru) {
                lruInput.value = w.no_hit_lru_weight ? 4000000 : 4000000;
                lruInput.disabled = false;
                lruInput.style.opacity = '1';
            } else {
                lruInput.disabled = true;
                lruInput.style.opacity = '0.5';
            }
        }
        // Trigger save so the config picks up the populated values
        updateEppCustom();
    })
    .catch(function(e) {
        console.warn('Could not pre-fill custom EPP from auto:', e);
    });
}

function updateAutoEppPreview() {
    var el = document.getElementById('epp-auto-preview');
    if (!el) return;
    var isAuto = config.epp_preset === 'auto';
    el.style.display = isAuto ? 'block' : 'none';
    if (!isAuto) return;

    // Delegate to the backend derivation — always matches the real run
    var payload = {
        isl: parseInt(config.isl) || 1000,
        osl: parseInt(config.osl) || 100,
        prefix_cache_hit_pct: parseInt(config.prefix_cache_hit_pct) || 0,
        prefix_cache_mode: config.prefix_cache_mode || 'identical',
        prefix_cache_groups: parseInt(config.prefix_cache_groups) || 1,
        qps: parseInt(config.users) || parseInt(config.qps) || 10,
        turns: parseInt(config.turns) || 1,
        use_corpus: !!config.use_corpus,
        latency_constraint_enabled: !!config.latency_constraint_enabled,
        lora_enabled: !!config.lora_enabled,
        lora_num_adapters: config.lora_enabled ? (parseInt(config.lora_num_adapters) || 0) : 0,
        max_num_seqs: 256,
        total_gpus: parseInt(config.total_gpus) || 16,
        architecture: 'aggregated',
        replicas: parseInt(config.total_gpus) || 16,
        lora_max_loras: config.lora_enabled
            ? Math.ceil((parseInt(config.lora_num_adapters) || 0) / (parseInt(config.total_gpus) || 16))
            : null,
    };

    fetch('/api/epp/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    })
    .then(function(r) { return r.json(); })
    .then(function(d) {
        if (!d.success) return;
        var w = d.weights;
        var weightsEl = document.getElementById('epp-auto-weights');
        if (weightsEl) {
            var items = [];
            var kvEnabled = (w.kv_cache_weight || 0) >= 1.5 || !!w.kv_cache_enabled;
            var activeEnabled = (w.active_request_weight || 0) >= 1.5 || !!w.active_request_enabled;
            function txt(label, val, enabled, color) {
                if (enabled === false || val === 'off' || val === 0) {
                    return '<span style="color:#94a3b8;font-size:0.95em;font-weight:500;">' + label + ' <span style="font-weight:600;">off</span></span>';
                }
                return '<span style="color:' + color + ';font-size:0.95em;font-weight:500;">' + label + ' <span style="font-weight:800;">' + val + '</span></span>';
            }
            items.push(txt('prefix', w.prefix_cache_weight, true, '#5b21b6'));
            items.push(txt('kv-cache', kvEnabled ? w.kv_cache_weight : 'off', kvEnabled, '#0369a1'));
            items.push(txt('queue', w.queue_weight, true, '#3730a3'));
            items.push(txt('active', activeEnabled ? w.active_request_weight : 'off', activeEnabled, '#15803d'));
            if (w.slo_enabled) items.push(txt('slo', w.slo_weight, true, '#92400e'));
            if (w.session_aware_enabled) {
                var sVal = (w.session_affinity_mode === 'scorer') ? w.session_aware_weight : 'filter';
                items.push(txt('session', sVal, true, '#9d174d'));
            }
            if (w.lora_affinity_enabled) items.push(txt('lora', w.lora_affinity_weight, true, '#7c3aed'));
            if (w.no_hit_lru_enabled) items.push(txt('no-hit-lru', w.no_hit_lru_weight, true, '#9a3412'));
            weightsEl.innerHTML = items.join('<span style="color:#cbd5e1;margin:0 6px;">·</span>');
            weightsEl.style.display = 'flex';
            weightsEl.style.flexWrap = 'wrap';
            weightsEl.style.alignItems = 'center';
            weightsEl.style.gap = '2px';
        }
        var reasonsEl = document.getElementById('epp-auto-reasons');
        if (reasonsEl) {
            reasonsEl.innerHTML = d.reasons.map(function(r) {
                var t = r.replace(/^\s+/, '');
                var parts = t.split(':');
                var badge = '', body = t;
                if (parts.length > 1) {
                    badge = parts[0].trim();
                    body = parts.slice(1).join(':').trim();
                }
                var badgeHtml = badge ? '<span style="background:#ede9fe;color:#6d28d9;font-size:0.80em;font-weight:700;padding:2px 6px;border-radius:999px;border:1px solid #d8b4fe;flex-shrink:0;">' + _escS(badge) + '</span>' : '';
                return '<div style="display:flex;gap:8px;align-items:flex-start;background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:14px 16px;">' + badgeHtml + '<span style="color:#475569;font-size:0.92em;line-height:1.4;flex:1;">' + _escS(body) + '</span></div>';
            }).join('');
        }
    })
    .catch(function(e) {
        console.warn('EPP preview fetch failed:', e);
    });
}


function updateEppCustom() {
    var prevEppConfig = config.epp_config || {};
    config.epp_config = {
        prefix_cache: { enabled: document.getElementById('epp-plugin-prefix-cache').checked, weight: parseFloat(document.getElementById('epp-weight-prefix-cache').value) },
        kv_cache: { enabled: document.getElementById('epp-plugin-kv-cache').checked, weight: parseFloat(document.getElementById('epp-weight-kv-cache').value) },
        queue: { enabled: document.getElementById('epp-plugin-queue').checked, weight: parseFloat(document.getElementById('epp-weight-queue').value) },
        slo: { enabled: document.getElementById('epp-plugin-slo').checked, weight: parseFloat(document.getElementById('epp-weight-slo').value) },
        precise_prefix_cache: { enabled: document.getElementById('epp-plugin-precise-prefix-cache').checked, weight: parseFloat(document.getElementById('epp-weight-precise-prefix-cache').value) },
        active_request: { enabled: document.getElementById('epp-plugin-active-request').checked, weight: parseFloat(document.getElementById('epp-weight-active-request').value) },
        no_hit_lru: { enabled: document.getElementById('epp-plugin-no-hit-lru').checked, weight: parseFloat(document.getElementById('epp-weight-no-hit-lru').value) },
        session_aware: { enabled: document.getElementById('epp-plugin-session-aware').checked, weight: parseFloat(document.getElementById('epp-weight-session-aware').value), mode: document.getElementById('epp-session-affinity-mode') ? document.getElementById('epp-session-affinity-mode').value : 'filter' },
        header_label_affinity: { enabled: document.getElementById('epp-plugin-header-label-affinity') ? document.getElementById('epp-plugin-header-label-affinity').checked : false, weight: document.getElementById('epp-weight-header-label-affinity') ? parseFloat(document.getElementById('epp-weight-header-label-affinity').value) : 3 },
        load_aware: { enabled: document.getElementById('epp-plugin-load-aware') ? document.getElementById('epp-plugin-load-aware').checked : false, weight: document.getElementById('epp-weight-load-aware') ? parseFloat(document.getElementById('epp-weight-load-aware').value) : 1 },
        token_load: { enabled: document.getElementById('epp-plugin-token-load').checked, weight: parseFloat(document.getElementById('epp-weight-token-load').value) },
    };
    if (prevEppConfig.logVerbosity) {
        config.epp_config.logVerbosity = prevEppConfig.logVerbosity;
    }
    var affinityEl = document.getElementById('epp-plugin-prefix-cache-affinity');
    if (affinityEl) {
        config.epp_config.prefixCacheAffinityEnabled = affinityEl.checked;
        config.epp_config.peakPrefillThroughput = parseInt(document.getElementById('epp-param-peak-prefill-throughput').value) || 9866;
        var penaltyEl = document.getElementById('epp-param-max-ttft-penalty');
        if (penaltyEl) config.epp_config.maxTTFTPenaltyMs = parseInt(penaltyEl.value) || 0;
        var exploreEl = document.getElementById('epp-param-exploration-probability');
        if (exploreEl) config.epp_config.explorationProbability = parseFloat(exploreEl.value) || 0;
        var thresholdEl = document.getElementById('epp-param-affinity-threshold');
        if (thresholdEl) config.epp_config.affinityThreshold = parseFloat(thresholdEl.value) || 0.8;
    }
    var lruEl = document.getElementById('epp-param-lru-capacity');
    var lruEnabled = document.getElementById('epp-param-lru-capacity-enabled');
    if (lruEl && lruEnabled) {
        if (lruEnabled.checked) {
            config.epp_config.lruCapacityPerServer = parseInt(lruEl.value) || 4000000;
        } else {
            delete config.epp_config.lruCapacityPerServer;
        }
        lruEl.disabled = !lruEnabled.checked;
        lruEl.style.opacity = lruEnabled.checked ? '1' : '0.5';
    }
    saveConfig();
}

function updateEppParams() {
    if (!config.epp_config) config.epp_config = {};
    config.epp_config.maxPrefixBlocksToMatch = parseInt(document.getElementById('epp-max-prefix-blocks').value) || 256;
    config.epp_config.lruCapacityPerServer = parseInt(document.getElementById('epp-lru-capacity').value) || 31250;
    config.epp_config.nonCachedTokens = parseInt(document.getElementById('epp-non-cached-tokens').value) || 16;
    saveConfig();
}

function updateEppAutoSuggestion() {
    var suggestion = document.getElementById('epp-auto-suggestion');
    var text = document.getElementById('epp-suggestion-text');
    if (!suggestion || !text) return;
    if (config.prefix_cache_hit_pct > 0 && config.epp_preset !== 'cache_optimized') {
        suggestion.style.display = 'block';
        text.textContent = 'You have prefix cache enabled (' + config.prefix_cache_hit_pct + '%). Consider "Cache Optimized" for better cache-aware routing.';
    } else if (config.latency_constraint_enabled && config.epp_preset !== 'latency_aware') {
        suggestion.style.display = 'block';
        text.textContent = 'You have a latency SLA enabled. Consider "Latency Aware" for SLO-based routing.';
    } else {
        suggestion.style.display = 'none';
    }
    // Auto-calculate parameters from workload settings
    var isl = config.isl || 3000;
    var osl = config.osl || 100;
    var seqLen = isl + osl;
    var blockSize = Math.pow(2, Math.ceil(Math.log2(Math.max(1, Math.sqrt(seqLen)))));
    blockSize = Math.max(8, Math.min(512, blockSize));
    if (['full_coverage','ttft','balanced','pd_only'].includes(config.goal)) blockSize = Math.max(128, blockSize);

    var cacheHitPct = config.prefix_cache_hit_pct || 0;

    // With high cache hit %, increase maxPrefixBlocksToMatch to check more blocks for hits
    // Base: ceil(ISL / block_size). With cache: multiply by 1.5-2x to catch longer shared prefixes
    var prefixMultiplier = cacheHitPct > 50 ? 2.0 : (cacheHitPct > 0 ? 1.5 : 1.0);
    var autoMaxPrefixBlocks = Math.ceil(isl / blockSize * prefixMultiplier);

    // nonCachedTokens: with high cache hits, lower threshold routes more to decode (prefix is already cached)
    var autoNonCachedTokens = cacheHitPct > 50
        ? Math.min(8, Math.max(1, Math.floor(isl / 200)))
        : Math.min(16, Math.max(1, Math.floor(isl / 100)));

    // LRU capacity from GPU VRAM
    var gpuVramMb = 80 * 1024; // default 80GB
    if (config.cluster_resources && config.cluster_resources.gpu_memory_per_gpu_mb) {
        gpuVramMb = config.cluster_resources.gpu_memory_per_gpu_mb;
    }
    // ~40% of VRAM for KV cache, each block holds block_size tokens at ~0.5KB/token
    // With high cache hit %, increase LRU capacity to track more cached prefixes
    var kvFraction = cacheHitPct > 50 ? 0.5 : 0.4;
    var availableKvMb = gpuVramMb * kvFraction;
    var kvPerBlockKb = blockSize * 0.5;
    var autoLruCapacity = Math.max(1000, Math.floor(availableKvMb * 1024 / kvPerBlockKb));

    var el;
    el = document.getElementById('epp-max-prefix-blocks');
    if (el && !el.dataset.userEdited) el.value = autoMaxPrefixBlocks;
    el = document.getElementById('epp-lru-capacity');
    if (el && !el.dataset.userEdited) el.value = autoLruCapacity;
    el = document.getElementById('epp-non-cached-tokens');
    if (el && !el.dataset.userEdited) el.value = autoNonCachedTokens;
}

// Step navigation
document.getElementById('next-step1').addEventListener('click', () => {
    if (!config.goal) {
        logToConsole('❌ Please select an optimization goal', 'error');
        return;
    }
    logToConsole(`\n📋 Step 1 Complete: ${(window.GOAL_NAMES || {})[config.goal] || config.goal}`, 'success');
    goToStep(2);
});

document.getElementById('next-step3').addEventListener('click', () => {
    if (config.model && !config.use_blis && config.model_cache_ready !== true) {
        logToConsole('⏳ Model is not downloaded yet — confirm the download first (Step 3)', 'error');
        return;
    }
    if (!config.model) {
        logToConsole('❌ Please select a model', 'error');
        return;
    }
    // BLIS gate: model must be in the simulator catalog — stale server
    // state can still carry a non-catalogue id after the gallery cleared it.
    // Also handles the race where the gallery hasn't finished loading yet
    // (allModels empty) — trigger a reload and block.
    if (config.use_blis && config.model) {
        var _galleryReady = typeof allModels !== 'undefined' && Array.isArray(allModels) && allModels.length > 0;
        var _inCatalog = _galleryReady && allModels.some(function(m){ return m.id === config.model; });
        if (!_galleryReady || !_inCatalog) {
            // If gallery not ready, kick a reload (covers initial load race)
            if (!_galleryReady && typeof loadModelGallery === 'function' && window._lastGalleryBlisMode !== !!config.use_blis) {
                try { loadModelGallery(); } catch(e) {}
            }
            window._blisGateLastWarn = window._blisGateLastWarn || 0;
            if (Date.now() - window._blisGateLastWarn > 4000) {
                window._blisGateLastWarn = Date.now();
                var _cnt = (typeof allModels !== 'undefined' && allModels.length) ? allModels.length : 119;
                logToConsole('🔬 BLIS can\u2019t simulate \u2018' + config.model + '\u2019 — it\u2019s not in the catalog (' + _cnt + ' simulatable models). Pick a model from the gallery above, or switch Step 1 back to Full configuration sweep to run any model on GPUs.', 'error');
            }
            // Highlight the gallery so the user sees where to fix it
            var _gal = document.getElementById('model-list');
            if (_gal) { _gal.style.outline = '2px solid #ef4444'; _gal.style.outlineOffset = '2px'; setTimeout(function(){ _gal.style.outline=''; _gal.style.outlineOffset=''; }, 2500); }
            document.getElementById('model-search') && document.getElementById('model-search').focus();
            return;
        }
    }
    logToConsole(`\n📋 Step 3 Complete: Model = ${config.model}`, 'success');
    if (config.hf_token) {
        logToConsole(`   HuggingFace token provided`, 'info');
    }
    goToStep(4);
});

document.getElementById('next-step4').addEventListener('click', () => {
    if (window._testPlanComputing) {
        logToConsole('⏳ Test plan still computing — wait until it finishes', 'error');
        return;
    }
    logToConsole('\n📋 Step 4 Complete: Test plan reviewed', 'success');
    goToStep(5);
});

document.getElementById('next-step5').addEventListener('click', () => {
    if (config.workload_mode === 'dataset') {
        if (!config.dataset_source) {
            logToConsole('❌ Please enter a dataset source (HuggingFace ID or file path)', 'error');
            return;
        }
        logToConsole(`\n📋 Step 5 Complete: Dataset = ${config.dataset_source} / Max Output: ${config.dataset_max_output}`, 'success');
    } else {
        logToConsole(`\n📋 Step 5 Complete: Workload = ISL:${config.isl} / OSL:${config.osl}`, 'success');
    }
    goToStep(6);
});

document.getElementById('next-step6').addEventListener('click', () => {
    const qpsMode = config.use_achievable_qps ? 'Sustainable Concurrency (auto-scaled)' : 'User-defined Concurrent Users';
    const stopInfo = config.stop_mode === 'max_requests' ? `${config.max_requests} requests` : `${config.duration}s`;
    logToConsole(`\n📋 Step 6 Complete: Test Config = ${config.users} users, ${stopInfo}, Mode: ${qpsMode}`, 'success');
    goToStep(7);
});

// Step 7: EPP & Advanced vLLM (next-step7 is in step7.html)
document.getElementById('next-step7').addEventListener('click', () => {
    logToConsole(`\n📋 Step 7 Complete: EPP & Advanced vLLM = ${config.epp_preset || 'balanced'}`, 'success');
    goToStep(8);
});

// Any storage decision change invalidates the verified model cache — the
// destination it was verified against no longer matches, and the banner
// must not claim the model is staged.
window._invalidateStagedModel = function _invalidateStagedModel() {
    if (config.model_cache_verified || config.model_cache_verified_dest) {
        window._clearStagedModel();
        if (typeof window.onModelSelectionChanged === 'function') window.onModelSelectionChanged();
    }
};

// Save storage class selection
document.getElementById('storage-class-select').addEventListener('change', (e) => {
    config.storage_class = e.target.value;
    saveConfig();
    _invalidateStagedModel();
});

// Save PVC size selection
document.getElementById('pvc-size-input').addEventListener('change', (e) => {
    config.pvc_size = parseInt(e.target.value);
    saveConfig();
    _invalidateStagedModel();
});

// Handle "Use Existing PVC" checkbox
document.getElementById('use-existing-pvc').addEventListener('change', (e) => {
    const useExisting = e.target.checked;
    config.use_existing_pvc = useExisting;
    saveConfig();
    _invalidateStagedModel();

    // Toggle visibility of fields
    document.getElementById('existing-pvc-group').style.display = useExisting ? 'block' : 'none';
    document.getElementById('storage-class-group').style.display = useExisting ? 'none' : 'block';
    document.getElementById('pvc-size-group').style.display = useExisting ? 'none' : 'block';
    document.getElementById('storage-note').style.display = useExisting ? 'none' : 'block';
    document.getElementById('existing-pvc-note').style.display = useExisting ? 'block' : 'none';

    // Fetch available PVCs when checkbox is enabled
    if (useExisting) {
        // Reset flag and fetch (user explicitly toggled checkbox)
        pvcsFetched = false;
        fetchAvailablePVCs();
    }
});

// Save existing PVC name
document.getElementById('existing-pvc-select').addEventListener('change', (e) => {
    config.existing_pvc_name = e.target.value;
    saveConfig();
    _invalidateStagedModel();
});

// Track if PVCs have been fetched to avoid duplicate requests
var pvcsFetched = false;

// Fetch available PVCs from cluster
