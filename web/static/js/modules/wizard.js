// wizard.js — Model selector, workload mode, multi-turn, stop mode, rate type


function renderModels(models) {
    const modelList = document.getElementById('model-list');
    models.forEach(model => {
        const card = document.createElement('div');
        card.className = 'model-card';
        card.dataset.model = model.id;
        card.dataset.category = model.category;
        var _escW = (typeof escapeHtml === 'function' ? escapeHtml : function(v){return String(v==null?'':v).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');});
        card.innerHTML = `
            <div class="model-name">${_escW(model.name)}</div>
            <div class="model-desc">${_escW(model.description)}</div>
        `;
        if (config.model === model.id) {
            card.classList.add('selected');
        }
        card.addEventListener('click', function() {
            if (typeof window._modelDownloadActive === 'function' && window._modelDownloadActive()) {
                logToConsole('⏳ A model download is already in progress — wait for it to complete before switching models', 'warning');
                return;
            }
            document.querySelectorAll('.model-card').forEach(c => c.classList.remove('selected'));
            this.classList.add('selected');
            config.model = this.dataset.model;
            config.model_max_tokens = null;   // cap belongs to the old model until fetch resolves
            saveConfig();
            if (typeof refreshModelInfo === 'function') refreshModelInfo();
            if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
            if (typeof window.onModelSelectionChanged === 'function') window.onModelSelectionChanged({popup: true});
        });
        modelList.appendChild(card);
    });
}

var activeCategory = null;

function buildCategoryFilters() {
    const container = document.getElementById('model-category-filters');
    if (!container || !allModels.length) return;
    const cats = [...new Set(allModels.map(m => m.category))];
    const btnStyle = 'padding:6px 14px; border:2px solid #cbd5e1; border-radius:16px; background:white; color:#475569; font-weight:600; cursor:pointer; font-size:0.82em; font-family:inherit; transition:all 0.2s;';
    const activeStyle = 'padding:6px 14px; border:2px solid var(--rh-red-primary); border-radius:16px; background:var(--rh-red-primary); color:white; font-weight:600; cursor:pointer; font-size:0.82em; font-family:inherit; transition:all 0.2s;';

    container.innerHTML = '';
    const allBtn = document.createElement('button');
    allBtn.textContent = 'All';
    allBtn.style.cssText = activeCategory === null ? activeStyle : btnStyle;
    allBtn.onclick = () => { activeCategory = null; applyModelFilters(); buildCategoryFilters(); };
    container.appendChild(allBtn);

    cats.forEach(cat => {
        const btn = document.createElement('button');
        btn.textContent = cat;
        btn.style.cssText = activeCategory === cat ? activeStyle : btnStyle;
        btn.onclick = () => { activeCategory = cat; applyModelFilters(); buildCategoryFilters(); };
        container.appendChild(btn);
    });
}

function applyModelFilters() {
    const searchTerm = (document.getElementById('model-search').value || '').toLowerCase();
    let filtered = allModels;
    if (activeCategory) {
        filtered = filtered.filter(m => m.category === activeCategory);
    }
    if (searchTerm) {
        filtered = filtered.filter(m =>
            m.name.toLowerCase().includes(searchTerm) ||
            m.id.toLowerCase().includes(searchTerm) ||
            (m.description || '').toLowerCase().includes(searchTerm)
        );
    }
    const modelList = document.getElementById('model-list');
    modelList.innerHTML = '';
    renderModels(filtered);
}

function showModelsError() {
    var el = document.getElementById('model-list');
    if (el) el.innerHTML = '<div style="padding: 20px; text-align: center; color: #e53e3e;">Failed to load models. Please refresh the page.</div>';
}

// Gallery loader — BLIS mode swaps in the simulator's catalog
// Tracks last loaded BLIS mode to avoid redundant fetches and to reload
// when the saved config arrives after the initial gallery render.
window._lastGalleryBlisMode = window._lastGalleryBlisMode ?? null;
function loadModelGallery() {
    // Capture the intended mode for this fetch — if the user flips BLIS
    // while the request is in flight, the response is stale.
    var _fetchBlisMode = !!config.use_blis;
    var base = window.SERVEIT_BASE_PATH || '';
    var url = base + (_fetchBlisMode ? '/static/blis-models.json' : '/api/models');
    var subtitle = document.getElementById('model-gallery-subtitle');
    if (subtitle) {
        subtitle.textContent = config.use_blis
            ? 'Models the BLIS simulator can price (embedded catalog + local overlay). Simulatable end-to-end without GPU pods.'
            : 'Browse and select from popular open-source LLM models. Filter by category or search by name.';
    }
    // Custom-model entry makes no sense in simulation mode (arbitrary HF
    // paths are rarely catalogued) — hide it and the OR divider
    var customSection = document.getElementById('custom-model-toggle');
    if (customSection) customSection.style.display = config.use_blis ? 'none' : 'flex';
    var orDivider = document.getElementById('model-or-divider');
    if (orDivider) orDivider.style.display = config.use_blis ? 'none' : 'block';
    // The simulated-fleet knob (Step 4) only applies in BLIS mode
    var blisNodesRow = document.getElementById('blis-cluster-nodes-row');
    if (blisNodesRow) blisNodesRow.style.display = config.use_blis ? 'block' : 'none';
    var blisNodesInput = document.getElementById('blis-simulated-nodes');
    if (blisNodesInput && config.blis_cluster_nodes) blisNodesInput.value = config.blis_cluster_nodes;
    // Show loading placeholder and reset category filter when switching BLIS↔GPU
    // (disjoint category sets; stale filter would blank the gallery).
    var _modelListEl = document.getElementById('model-list');
    if (_modelListEl) _modelListEl.innerHTML = '<div style="padding:24px;text-align:center;color:#64748b;font-size:0.92em;">Loading models…</div>';
    if (window._lastGalleryBlisMode !== null && window._lastGalleryBlisMode !== _fetchBlisMode) {
        activeCategory = null;
        var _searchEl = document.getElementById('model-search');
        if (_searchEl) _searchEl.value = '';
    }
    fetch(url)
        .then(response => {
            if (!response.ok) throw new Error('HTTP ' + response.status);
            return response.json();
        })
        .then(models => {
            // Discard stale fetch if BLIS mode flipped while waiting — the
            // correct fetch is already in flight from updateUIFromConfig.
            if (!!config.use_blis !== _fetchBlisMode) return;
            if (!Array.isArray(models)) throw new Error('bad model list');
            window._lastGalleryBlisMode = _fetchBlisMode;
            allModels = models;
            var _ml = document.getElementById('model-list');
            if (_ml) _ml.innerHTML = '';
            buildCategoryFilters();
            renderModels(models);
            // Re-enable Next if it was disabled for a stale BLIS model and we now have a valid selection
            var _next3r = document.getElementById('next-step3');
            if (_next3r && config.model && models.some(m => m.id === config.model)) {
                _next3r.disabled = false; _next3r.style.opacity = ''; _next3r.style.cursor = '';
            }
            // Resolve the Custom Model knob now that the catalog is known —
            // deferred from updateUIFromConfig when the gallery wasn't ready.
            if (typeof window.__restoreModelSelection === 'function') {
                var _re;
                try { _re = window.__restoreModelSelection; } catch (e) { _re = null; }
                window.__restoreModelSelection = null;
                if (_re) _re();
            }
            // A previously-selected model that the BLIS catalog can't
            // simulate must not silently carry into the run
            if (config.use_blis && config.model &&
                !models.some(m => m.id === config.model)) {
                document.querySelectorAll('.model-card').forEach(c => c.classList.remove('selected'));
                // Clear stale verified state that would otherwise leak back via
                // save_config race and let Step 3 complete with an invalid model.
                var _staleModel = config.model;
                config.model = null;
                config.model_cache_verified = false;
                config.model_cache_verified_for = null;
                config.model_cache_verified_dest = null;
                config.model_cache_ready = false;
                try { localStorage.removeItem('serveit-model-download'); } catch (e) {}
                saveConfig();
                if (typeof window.refreshModelInfo === 'function') window.refreshModelInfo();
                if (typeof window.refreshTestPlanPreview === 'function') window.refreshTestPlanPreview();
                // Force-disable Next until a catalogued model is picked
                var _next3 = document.getElementById('next-step3');
                if (_next3) { _next3.disabled = true; _next3.style.opacity = '0.5'; _next3.style.cursor = 'not-allowed'; }
                if (typeof logToConsole === 'function') {
                    logToConsole('🔬 BLIS: \'' + _staleModel + '\' can\u2019t be simulated — it\u2019s not in the catalog (' + models.length + ' simulatable models). Pick a model from the gallery above, or switch back to Full sweep to run any model on GPUs.', 'warning');
                }
            }
        })
        .catch(error => {
            console.error('Failed to load models:', error);
            showModelsError();
        });
}

// Fetch models on page load
loadModelGallery();

// Model search
document.getElementById('model-search').addEventListener('input', () => applyModelFilters());

// Custom model — the download popup is reserved for the moment selection
// settles (blur/Enter); raw typing only updates the selection and the inline
// status, otherwise the dialog would re-open on every keystroke once the text
// looks like Org/Name.
// Same charset as the server-side validator (org/name, ≤96 chars per side).
const _MODEL_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,95}\/[A-Za-z0-9][A-Za-z0-9._-]{0,95}$/;
function _orgNameOf(v) {
    const val = (v || '').trim();
    return _MODEL_ID_RE.test(val) ? val : null;
}
function _applyCustomModel(val) {
    document.querySelectorAll('.model-card').forEach(c => c.classList.remove('selected'));
    config.model = val;
    config.model_max_tokens = null;
    saveConfig();
    if (typeof refreshModelInfo === 'function') refreshModelInfo();
    if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
}
// Warn at most once per 5s while a download is active — a keystroke every
// 50ms must not spam the console (the input is disabled during downloads,
// this is belt-and-braces for selections made before the lock kicked in).
var _lastDownloadWarnAt = 0;
function _warnDownloadActiveOnce() {
    var now = Date.now();
    if (now - _lastDownloadWarnAt < 5000) return;
    _lastDownloadWarnAt = now;
    if (typeof logToConsole === 'function') {
        logToConsole('⏳ A model download is already in progress — wait for it to complete before switching models', 'warning');
    }
}
document.getElementById('custom-model').addEventListener('input', (e) => {
    if (typeof window._modelDownloadActive === 'function' && window._modelDownloadActive()) {
        _warnDownloadActiveOnce();
        return;
    }
    const val = _orgNameOf(e.target.value);
    if (val) {
        _applyCustomModel(val);
        if (typeof window.onModelSelectionChanged === 'function') window.onModelSelectionChanged();
    }
});
document.getElementById('custom-model').addEventListener('change', (e) => {
    if (typeof window._modelDownloadActive === 'function' && window._modelDownloadActive()) {
        _warnDownloadActiveOnce();
        return;
    }
    const val = _orgNameOf(e.target.value);
    if (val && config.model === val) {
        // Selection settled — this is the explicit "selection" moment for
        // custom models.
        if (typeof window.onModelSelectionChanged === 'function') window.onModelSelectionChanged({popup: true});
    }
});

// HuggingFace token
document.getElementById('hf-token').addEventListener('input', (e) => {
    config.hf_token = e.target.value || null;
    saveConfig();
});

// Number inputs
['isl', 'osl', 'users', 'duration'].forEach(field => {
    document.getElementById(`${field}-input`).addEventListener('change', (e) => {
        config[field] = parseInt(e.target.value);
        saveConfig();
    });
});

// ISL/OSL stdev inputs
document.getElementById('isl-stdev-input').addEventListener('change', (e) => {
    config.isl_stdev = e.target.value ? parseInt(e.target.value) : null;
    saveConfig();
});
document.getElementById('osl-stdev-input').addEventListener('change', (e) => {
    config.osl_stdev = e.target.value ? parseInt(e.target.value) : null;
    saveConfig();
});

var turnsInput = document.getElementById('turns-input');
if (turnsInput) {
    turnsInput.addEventListener('change', (e) => {
        config.turns = Math.max(2, parseInt(e.target.value) || 3);
        saveConfig();
    });
}

// Workload Type Selector (Continuous vs Multi-Turn)
var workloadType = config.workload_type || 'continuous';

function setWorkloadType(type, skipSave) {
    workloadType = type;
    config.workload_type = type;
    // Restore paths (updateUIFromConfig, presets) pass skipSave — saving
    // from there echoes a config_updated broadcast back to this tab,
    // whose handler re-runs updateUIFromConfig + goToStep: a save/render
    // feedback loop that flickers the whole UI on every step move or
    // Apply Settings. Only explicit user clicks save.
    if (!skipSave) saveConfig();

    // Workload-1 extras: sit right under the active mode's ISL/OSL grid;
    // per-workload prefix fields only apply to single-turn shapes
    if (typeof placeWorkload1Extras === 'function') placeWorkload1Extras();
    if (typeof renderExtraWorkloads === 'function') renderExtraWorkloads();

    const continuousBtn = document.getElementById('workload-type-continuous');
    const multiturnBtn = document.getElementById('workload-type-multiturn');
    const continuousSettings = document.getElementById('continuous-settings');
    const multiturnSettings = document.getElementById('multiturn-settings');

    if (type === 'continuous') {
        continuousBtn.style.background = '#3b82f6';
        continuousBtn.style.color = 'white';
        continuousBtn.style.borderColor = '#3b82f6';
        multiturnBtn.style.background = '#f3f4f6';
        multiturnBtn.style.color = '#1f2937';
        multiturnBtn.style.borderColor = '#cbd5e1';
        continuousSettings.style.display = 'block';
        multiturnSettings.style.display = 'none';
        var gC = document.getElementById('globals-continuous');
        var gM = document.getElementById('globals-multiturn');
        if (gC) gC.style.display = 'block';
        if (gM) gM.style.display = 'none';
        // Sync inputs from multi-turn to continuous if needed
        var isl_mt = document.getElementById('isl-input-mt');
        var osl_mt = document.getElementById('osl-input-mt');
        if (isl_mt && osl_mt) {
            document.getElementById('isl-input').value = isl_mt.value || 3000;
            document.getElementById('osl-input').value = osl_mt.value || 100;
        }
    } else {
        multiturnBtn.style.background = '#3b82f6';
        multiturnBtn.style.color = 'white';
        multiturnBtn.style.borderColor = '#3b82f6';
        continuousBtn.style.background = '#f3f4f6';
        continuousBtn.style.color = '#1f2937';
        continuousBtn.style.borderColor = '#cbd5e1';
        continuousSettings.style.display = 'none';
        multiturnSettings.style.display = 'block';
        var gC = document.getElementById('globals-continuous');
        var gM = document.getElementById('globals-multiturn');
        if (gC) gC.style.display = 'none';
        if (gM) gM.style.display = 'block';
        // Sync inputs from continuous to multi-turn if needed
        var isl = document.getElementById('isl-input');
        var osl = document.getElementById('osl-input');
        if (isl && osl) {
            document.getElementById('isl-input-mt').value = isl.value || 2000;
            document.getElementById('osl-input-mt').value = osl.value || 500;
        }
        // Ensure turns is set
        config.turns = Math.max(2, parseInt(document.getElementById('turns-input-mt').value) || 10);
    }
}

function workloadTypeHover(btn, type) {
    if (type === 'continuous' && workloadType === 'continuous') {
        btn.style.background = '#1d4ed8';
    } else if (type === 'multiturn' && workloadType === 'multiturn') {
        btn.style.background = '#1d4ed8';
    } else if (type === 'continuous' && workloadType !== 'continuous') {
        btn.style.background = '#e5e7eb';
    } else if (type === 'multiturn' && workloadType !== 'multiturn') {
        btn.style.background = '#e5e7eb';
    }
}

function workloadTypeOut(btn, type) {
    if (type === 'continuous' && workloadType === 'continuous') {
        btn.style.background = '#3b82f6';
    } else if (type === 'multiturn' && workloadType === 'multiturn') {
        btn.style.background = '#3b82f6';
    } else if (type === 'continuous' && workloadType !== 'continuous') {
        btn.style.background = '#f3f4f6';
    } else if (type === 'multiturn' && workloadType !== 'multiturn') {
        btn.style.background = '#f3f4f6';
    }
}

// Initialize workload type button styles on page load
document.addEventListener('DOMContentLoaded', function() {
    setTimeout(function() {
        setWorkloadType(workloadType);
    }, 100);
});

// Add event listeners for multi-turn inputs
['isl', 'osl'].forEach(field => {
    var el = document.getElementById(`${field}-input-mt`);
    if (el) {
        el.addEventListener('change', (e) => {
            config[field] = parseInt(e.target.value);
            saveConfig();
        });
    }
});

// Multi-turn stdev listeners
document.getElementById('isl-stdev-input-mt').addEventListener('change', (e) => {
    config.isl_stdev = e.target.value ? parseInt(e.target.value) : null;
    saveConfig();
});
document.getElementById('osl-stdev-input-mt').addEventListener('change', (e) => {
    config.osl_stdev = e.target.value ? parseInt(e.target.value) : null;
    saveConfig();
});

var turnsInputMt = document.getElementById('turns-input-mt');
if (turnsInputMt) {
    turnsInputMt.addEventListener('change', (e) => {
        config.turns = Math.max(2, parseInt(e.target.value) || 10);
        saveConfig();
    });
}

// Note: the legacy "shared prefix percentage" handlers/functions were removed —
// the prefix UI is now the hit-ratio + unique-prefixes sliders in step5.html.

// Unique prefixes slider - Continuous
function updatePrefixCount(val) {
    config.prefix_count = parseInt(val);
    document.getElementById('prefix-count-value').textContent = val;
    saveConfig();
}

// Unique prefixes slider - Multi-Turn
function updatePrefixCountMT(val) {
    config.prefix_count = parseInt(val);
    document.getElementById('prefix-count-value-mt').textContent = val;
    saveConfig();
}
