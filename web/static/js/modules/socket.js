// socket.js — Socket.IO init, session guard, utility helpers

var tabId = Math.random().toString(36).slice(2, 10);
var socket = io({ query: { tab_id: tabId }, path: (window.SERVEIT_BASE_PATH || '') + '/socket.io',
                  transports: window.SERVEIT_BASE_PATH ? ['polling'] : ['polling', 'websocket'] });
var initialConnectDone = false;
var _takeoverTimeout = null;

// --- Session guard ---
socket.on('session_locked', function(data) {
    document.getElementById('session-lock-user').textContent = data.username;
    document.getElementById('session-lock-time').textContent = data.connected_at;
    document.getElementById('session-lock-modal').classList.add('active');
});

socket.on('session_kicked', function(data) {
    document.getElementById('session-kicked-by').textContent = data.taken_by;
    document.getElementById('session-kicked-modal').classList.add('active');
});

socket.on('session_granted', function() {
    document.getElementById('session-lock-modal').classList.remove('active');
    if (_takeoverTimeout) { clearTimeout(_takeoverTimeout); _takeoverTimeout = null; }
    var btn = document.querySelector('#session-lock-modal .modal-footer button:last-child');
    if (btn) { btn.disabled = false; btn.textContent = 'Take Over'; }
    if (typeof loadConfig === 'function' && !window._serverConfigReceived) loadConfig();
});

// Load config as soon as socket connects — defer to ensure config.js is loaded
socket.on('connect', function() {
    setTimeout(function() {
        if (typeof loadConfig === 'function' && !window._serverConfigReceived) loadConfig();
    }, 200);
});

// Heartbeat — prove we're alive every 5 seconds
setInterval(function() { socket.emit('heartbeat'); }, 5000);

function sortReportTable(tableId, colIdx, type) {
    var table = document.getElementById(tableId);
    if (!table) return;
    var rows = Array.from(table.querySelectorAll('tr')).slice(1);
    var baselineRows = rows.filter(function(r) { return r.classList.contains('baseline-row'); });
    var dataRows = rows.filter(function(r) { return !r.classList.contains('baseline-row'); });
    var dir = table.getAttribute('data-sort-col') === String(colIdx) && table.getAttribute('data-sort-dir') === 'asc' ? 'desc' : 'asc';
    table.setAttribute('data-sort-col', colIdx);
    table.setAttribute('data-sort-dir', dir);
    dataRows.sort(function(a, b) {
        var aCell = a.cells[colIdx], bCell = b.cells[colIdx];
        var aVal, bVal;
        if (type === 'num') {
            aVal = parseFloat(aCell.getAttribute('data-val') || aCell.textContent.replace(/[^0-9.\-]/g, '')) || 0;
            bVal = parseFloat(bCell.getAttribute('data-val') || bCell.textContent.replace(/[^0-9.\-]/g, '')) || 0;
        } else {
            aVal = aCell.textContent.trim().toLowerCase();
            bVal = bCell.textContent.trim().toLowerCase();
        }
        if (aVal < bVal) return dir === 'asc' ? -1 : 1;
        if (aVal > bVal) return dir === 'asc' ? 1 : -1;
        return 0;
    });
    var tbody = table.querySelector('tbody') || table;
    dataRows.forEach(function(r) { tbody.appendChild(r); });
    baselineRows.forEach(function(r) { tbody.appendChild(r); });
}

function takeOverSession() {
    var btn = document.querySelector('#session-lock-modal .modal-footer button:last-child');
    btn.disabled = true;
    btn.innerHTML = '<span style="display:inline-block;width:16px;height:16px;border:2px solid rgba(255,255,255,0.3);border-top-color:white;border-radius:50%;animation:spin 0.6s linear infinite;vertical-align:middle;margin-right:8px;"></span>Taking over...';
    socket.emit('take_over');
    // If no response in 5 seconds, reset button and show error
    _takeoverTimeout = setTimeout(function() {
        btn.disabled = false;
        btn.textContent = 'Take Over';
        // If modal is still showing, the takeover failed
        if (document.getElementById('session-lock-modal').classList.contains('active')) {
            btn.textContent = 'Retry Take Over';
        }
    }, 5000);
}

function takeOverFromApi() {
    fetch('/api/config/unlock', {method: 'POST'})
        .then(r => r.json())
        .then(d => {
            document.getElementById('rest-control-modal').classList.remove('active');
            document.getElementById('rest-control-indicator').style.display = 'none';
            logToConsole('🔓 API control released — UI is now in control', 'success');
        })
        .catch(e => logToConsole('Failed to unlock: ' + e, 'error'));
}

function checkApiControlStatus() {
    fetch('/api/status')
        .then(r => r.json())
        .then(d => {
            var indicator = document.getElementById('rest-control-indicator');
            if (d.config_locked) indicator.style.display = '';
            else indicator.style.display = 'none';
            // Keep start/stop buttons in sync with the server's canonical flag.
            // Previously only the running=true path updated the UI, so a server
            // restart that marks the run as interrupted left Stop visible until
            // the next socket event (which may be missed on reconnect).
            var startBtn = document.getElementById('start-optimization');
            var stopBtn = document.getElementById('stop-optimization');
            if (d.running) {
                window._optimizationRunning = true;
                if (startBtn) startBtn.style.display = 'none';
                if (stopBtn) stopBtn.style.display = 'block';
                if (typeof updateRunningState === 'function') updateRunningState(true);
            } else {
                window._optimizationRunning = false;
                if (startBtn) startBtn.style.display = 'block';
                if (stopBtn) stopBtn.style.display = 'none';
                if (typeof updateRunningState === 'function') updateRunningState(false);
            }
        })
        .catch(() => {});
}

socket.on('status_update', function(data) {
    setTimeout(checkApiControlStatus, 1000);
    if (data && data.running !== undefined) {
        window._optimizationRunning = !!data.running;
        var startBtn = document.getElementById('start-optimization');
        var stopBtn = document.getElementById('stop-optimization');
        if (data.running) {
            if (startBtn) startBtn.style.display = 'none';
            if (stopBtn) stopBtn.style.display = 'block';
            if (typeof goToStep === 'function') goToStep(8, true);
        } else {
            if (startBtn) startBtn.style.display = 'block';
            if (stopBtn) stopBtn.style.display = 'none';
            try { if (typeof _activeRunCache !== 'undefined') { _activeRunCache = null; _activeRunCacheTs = 0; if (typeof _hideActiveBadge === 'function') _hideActiveBadge(); } } catch(e2) {}
        }
    }
});
setTimeout(checkApiControlStatus, 2000);
setInterval(checkApiControlStatus, 10000);

// Re-load config on reconnect (e.g. after server restart)
// The server's connect handler will either grant access or send session_locked
socket.on('connect', () => {
    if (initialConnectDone) {
        console.log('Reconnected to server...');
        // Server will replay state if we're still active, or send session_locked if not
    }
    initialConnectDone = true;
});

// Shared test-type labels — single source used by config.js / settings.js / resume.js
// ttft/throughput/balanced are legacy aliases; all optimization is now Full Coverage.
var GOAL_NAMES = {
    'full_coverage': 'Full Coverage',
    'balanced': 'Full Coverage',
    'ttft': 'Full Coverage',
    'throughput': 'Full Coverage',
    'aggregated_only': 'Aggregated Only',
    'pd_only': 'PD Only',
    'ep_only': 'EP Only',
    'config_gen': 'Generate Configs',
    'single_test': 'Single Test',
    'long_run': 'Soak Test'
};

var GOAL_COLORS = { ttft: '#10b981', throughput: '#10b981', full_coverage: '#10b981', balanced: '#10b981', 'aggregated_only': '#64748b', 'pd_only': '#8b5cf6', 'ep_only': '#0ea5e9', 'config_gen': '#06b6d4', 'single_test': '#64748b', 'long_run': '#92400e' };
var GOAL_ICONS = { ttft: '&#9878;', throughput: '&#9878;', full_coverage: '&#9878;', balanced: '&#9878;', 'aggregated_only': '&#9634;', 'pd_only': '&#8644;', 'ep_only': '&#9881;', 'config_gen': '&#128221;', 'single_test': '&#9658;', 'long_run': '&#8987;' };

// Legacy (pre-renumber) wizard step map — mirror of LEGACY_STEP_MAP in
// web/realtime.py; keep both in sync until the 8-step schema is universal.
var LEGACY_STEP_MAP = { 1: 1, 2: 3, 3: 5, 4: 6, 5: 2, 6: 7, 7: 8 };
window.LEGACY_STEP_MAP = LEGACY_STEP_MAP;

var currentStep = 1;
var config = {
    goal: 'full_coverage',
    model: null,
    isl: 3000,
    osl: 100,
    isl_stdev: null,
    osl_stdev: null,
    turns: 1,
    users: 100,
    rate_type: 'concurrent',
    duration: 300,
    stop_mode: 'duration',
    max_requests: null,
    hf_token: null,
    max_gpus: null,
    use_achievable_qps: false,
    latency_constraint_enabled: false,
    latency_constraint_ms: 500,
    latency_constraint_percentile: 'p90',
    tp_pair_top_n: 4,
    workload_mode: 'synthetic',
    dataset_source: null,
    dataset_column: null,
    dataset_max_output: 256,
    prefix_cache_hit_pct: 0,
    prefix_cache_mode: 'identical',
    prefix_cache_groups: 5,
    pd_search_mode: 'smart',
    run_description: '',
    advanced_vllm_custom_enabled: false,
    epp_custom_enabled: false,
    epp_default_version: '3.6',
    epp_calibrate_affinity: true,
    epp_preset: 'balanced',
    epp_benchmark: false,
    epp_apply_tuned: true,
    epp_config: null,
    epp_max_evals: 12,
    use_blis: false,
    blis_manual: false,
    blis_cluster_nodes: null,
    blis_gpus_per_node: null,
    blis_gpu_model: null,
    blis_host_memory_gb: null,
    blis_fabric: null,
    parallel_workloads: null,
    parallel_workloads_enabled: false,
    advanced_vllm: null
};

// Track configuration used for last test plan generation
var lastTestPlanConfig = null;

function getTestPlanConfigSignature() {
    // Create a signature of config values that affect test plan generation
    return {
        model: config.model,
        goal: config.goal,
        max_gpus: config.max_gpus || config.cluster_resources?.total_gpus,
        gpu_vram_gb: config.cluster_resources?.gpu_memory_per_gpu_mb / 1024 || 80,
        isl: config.isl,
        osl: config.osl,
        num_users: config.users || 100,
        use_existing_pvc: config.use_existing_pvc || false,
        existing_pvc_name: config.existing_pvc_name || null
    };
}

// Helper function to log to console
