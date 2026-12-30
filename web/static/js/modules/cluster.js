// cluster.js — PVC listing, test plan generation, cluster scan

function fetchAvailablePVCs() {
    // Skip if already fetched
    if (pvcsFetched) {
        return;
    }
    pvcsFetched = true;
    socket.emit('list_pvcs', {});
}

document.getElementById('next-step2').addEventListener('click', () => {
    // Validate storage setup
    const useExistingPvc = document.getElementById('use-existing-pvc').checked;
    const maxGpus = config.max_gpus || config.cluster_resources?.total_gpus;

    if (config.use_blis) {
        logToConsole('\n🔬 Starting BLIS simulation without model storage setup...', 'info');
    } else if (useExistingPvc) {
        // Validate existing PVC is selected
        const existingPvcName = document.getElementById('existing-pvc-select').value;
        if (!existingPvcName) {
            logToConsole('❌ Please select an existing PVC', 'error');
            return;
        }
        config.existing_pvc_name = existingPvcName;
    } else {
        // Validate storage class is selected for new PVC
        const storageClass = document.getElementById('storage-class-select').value;
        if (!storageClass) {
            logToConsole('❌ Please select a storage class', 'error');
            return;
        }
        config.storage_class = storageClass;

        // Validate PVC size against model size
        if (config.model) {
            var sizeMatch = config.model.match(/(\d+\.?\d*)b/i);
            if (sizeMatch) {
                var modelSizeB = parseFloat(sizeMatch[1]);
                var minPvcGb = Math.ceil(modelSizeB * 1.5) + 5;
                var pvcSize = parseInt(document.getElementById('pvc-size-input').value) || 50;
                if (pvcSize < minPvcGb) {
                    logToConsole('❌ PVC size ' + pvcSize + 'Gi is too small for ' + config.model + '. Model needs ~' + Math.round(modelSizeB) + 'GB for weights + overhead. Minimum required: ' + minPvcGb + 'Gi.', 'error');
                    return;
                }
            }
        }
    }

    if (!maxGpus) {
        logToConsole('❌ Please scan cluster resources first', 'error');
        return;
    }

    // Validate node selection (skip when launcher presets are active)
    var hasPresets = config.cluster_resources && (config.cluster_resources.preset_max_gpus || config.cluster_resources.preset_nodes);
    if (!hasPresets && config.selected_nodes && config.selected_nodes.length > 0) {
        const checked = [...document.querySelectorAll('.node-select-cb:checked')];
        const selectedGpus = checked.reduce((sum, cb) => sum + parseInt(cb.dataset.gpus), 0);
        if (selectedGpus < maxGpus) {
            logToConsole('❌ Selected nodes only have ' + selectedGpus + ' GPUs but GPU limit is ' + maxGpus + '. Select more nodes or reduce the GPU limit.', 'error');
            return;
        }
    }

    saveConfig();
    logToConsole(`\n📋 Step 2 Complete: Resources configured`, 'success');
    if (config.selected_nodes && config.selected_nodes.length > 0) {
        logToConsole('   Node pinning: ' + config.selected_nodes.join(', '), 'info');
    }

    // Go to step 3 (Model)
    goToStep(3);
});

document.getElementById('start-optimization').addEventListener('click', () => {
    // Toggle buttons immediately - lock start, show stop
    document.getElementById('start-optimization').style.display = 'none';
    document.getElementById('stop-optimization').style.display = 'block';

    // Log start of optimization
    logToConsole('\n' + '='.repeat(55), 'info');
    logToConsole('Starting Optimization Process', 'success');
    logToConsole('='.repeat(55), 'info');

    const useExistingPvc = document.getElementById('use-existing-pvc').checked;
    const existingPvcName = useExistingPvc ? document.getElementById('existing-pvc-select').value : null;
    const storageClass = document.getElementById('storage-class-select').value;
    const pvcSize = parseInt(document.getElementById('pvc-size-input').value);

    // Sync config from DOM before starting — the config object can carry
    // stale values from Apply Settings or a previous run's page load, even
    // though the form fields display the correct values. Re-read the fields
    // the user can see so what's displayed is what actually runs.
    var _domSync = [
        ['isl-input', 'isl', parseInt], ['isl-input-mt', 'isl', parseInt],
        ['osl-input', 'osl', parseInt], ['osl-input-mt', 'osl', parseInt],
        ['isl-min-input', 'isl_min', parseInt], ['isl-max-input', 'isl_max', parseInt],
        ['users-input', 'users', parseInt],
    ];
    _domSync.forEach(function(pair) {
        var el = document.getElementById(pair[0]);
        if (el && el.value !== '' && !isNaN(el.value)) {
            var val = pair[2](el.value);
            if (val > 0) config[pair[1]] = val;
        }
    });
    // Workload type from the visible selector determines turns — do NOT
    // read the turns field directly (it's in the multi-turn panel which
    // may be hidden with a stale value).
    var _wtBtn = document.getElementById('workload-type-multiturn');
    var _isMultiturn = _wtBtn && _wtBtn.style.background.includes('3b82f6');
    if (!_isMultiturn) {
        config.turns = 1;
        config.workload_type = 'continuous';
    } else {
        config.workload_type = 'multiturn';
        var _turnsEl = document.getElementById('turns-input-mt');
        if (_turnsEl && _turnsEl.value && !isNaN(_turnsEl.value)) {
            config.turns = parseInt(_turnsEl.value);
        }
    }

    // Save config to database before starting — ensures backend reads latest toggle states
    saveConfig();

    // Guard: without a model the storage setup silently skips the download
    // and every vLLM pod crash-loops with LocalEntryNotFoundError (offline).
    // Try the model-card selection and the saved DB config before giving up.
    if (!config.model) {
        var _sel = document.querySelector('.model-card.selected');
        if (_sel && _sel.dataset.model) {
            config.model = _sel.dataset.model;
            logToConsole('📦 Recovered model from card selection: ' + config.model, 'info');
        }
    }
    if (!config.model) {
        logToConsole('❌ Cannot start: no model selected. Choose a model on Step 1 first.', 'error');
        document.getElementById('start-optimization').style.display = 'block';
        document.getElementById('stop-optimization').style.display = 'none';
        return;
    }

    if (config.use_blis) {
        logToConsole('\n🔬 Starting BLIS simulation without model storage setup...', 'info');
    } else if (useExistingPvc) {
        logToConsole('\n📦 Using existing PVC...', 'info');
    } else {
        logToConsole('\n📦 Setting up storage and downloading model...', 'info');
    }

    socket.emit('setup_storage', {
        existing_pvc: existingPvcName,
        use_existing_pvc: useExistingPvc,
        storage_class: storageClass,
        pvc_size: pvcSize,
        model: config.model,
        model_cache_verified: config.model_cache_verified === true,
        model_cache_verified_for: config.model_cache_verified_for || null,
        model_cache_verified_dest: config.model_cache_verified_dest || null,
        hf_token: config.hf_token,
        isl: config.isl,
        osl: config.osl,
        isl_stdev: config.isl_stdev || null,
        osl_stdev: config.osl_stdev || null,
        turns: config.turns || 1,
        num_users: config.users || 100,
        optimization_goal: config.goal || 'full_coverage',
        duration: config.duration || 300,
        stop_mode: config.stop_mode || 'duration',
        max_requests: config.max_requests || null,
        max_gpus: config.max_gpus || config.cluster_resources?.total_gpus || 16,
        use_achievable_qps: config.use_achievable_qps || false,
        latency_constraint_enabled: config.latency_constraint_enabled || false,
        latency_constraint_ms: config.latency_constraint_ms || 500,
        latency_constraint_percentile: config.latency_constraint_percentile || 'p90',
        tp_pair_top_n: config.tp_pair_top_n || 4,
        allow_asymmetric_tp: !!config.allow_asymmetric_tp,
        skip_tp16: config.skip_tp16 !== false,
        allow_intra_node_pp: !!config.allow_intra_node_pp,
        lora_enabled: !!config.lora_enabled,
        lora_num_adapters: config.lora_num_adapters || 20,
        lora_adapter_size_mb: config.lora_adapter_size_mb || null,
        lora_max_loras: config.lora_max_loras || null,
        lora_max_rank: config.lora_max_rank || null,
        lora_benchmark_mode: config.lora_benchmark_mode || 'round_robin',
        lora_sweep_enabled: !!config.lora_sweep_enabled,
        lora_sweep_levels: config.lora_sweep_levels || null,
        lora_sweep_count: config.lora_sweep_count || 5,
        pd_search_mode: config.pd_search_mode || 'smart',
        selected_nodes: config.selected_nodes || [],
        workload_mode: config.workload_mode || 'synthetic',
        dataset_source: config.dataset_source || null,
        dataset_column: config.dataset_column || null,
        dataset_max_output: config.dataset_max_output || 256,
        rate_type: config.rate_type || 'concurrent',
        prefix_cache_hit_pct: config.prefix_cache_hit_pct || 0,
        prefix_cache_mode: config.prefix_cache_mode || 'identical',
        prefix_cache_groups: config.prefix_cache_groups || 5,
        max_model_len: config.max_model_len || 8192,
        // CG9: forward qps for constant-rate workloads so backend does not default to users=1
        qps: config.qps || null,
        cache_sweep_enabled: !!config.cache_sweep_enabled,
        cache_sweep_use_calibrated: !!config.cache_sweep_use_calibrated,
        cache_sweep_mode: config.cache_sweep_mode || 'identical',
        cache_sweep_levels: config.cache_sweep_levels || null,
        cache_sweep_count: config.cache_sweep_count || null,
        cache_sweep_step_pct: config.cache_sweep_step_pct || 10,
        cache_sweep_groups: config.cache_sweep_groups || 5,
        cache_sweep_selection_mode: config.cache_sweep_selection_mode || 'architecture_aware',
        run_description: config.run_description || '',
        epp_custom_enabled: config.epp_custom_enabled === true,
        epp_preset: config.epp_preset || 'balanced',
        epp_benchmark: config.epp_benchmark || false,
        epp_config: config.epp_config || null,
        epp_max_evals: config.epp_max_evals || 12,
        parallel_workloads: (function (wl) {
            if (!wl || !wl.length) return null;
            // workload-1's card is the global shape fields — refresh from them at send time
            var w0 = Object.assign({}, wl[0], {
                isl: config.isl, osl: config.osl,
                isl_stdev: config.isl_stdev || null, osl_stdev: config.osl_stdev || null,
                isl_min: config.isl_min || null, isl_max: config.isl_max || null,
                osl_min: config.osl_min || null, osl_max: config.osl_max || null
            });
            return [w0].concat(wl.slice(1));
        })(config.parallel_workloads),
        advanced_vllm_custom_enabled: config.advanced_vllm_custom_enabled === true,
        advanced_vllm: config.advanced_vllm || null,
        image: config.image || null,
        scheduler_image: config.scheduler_image || null,
        single_test_architecture: config.single_test_architecture || null,
        single_test_tp: config.single_test_tp || (document.getElementById('single-test-tp') ? parseInt(document.getElementById('single-test-tp').value) || null : null),
        single_test_replicas: config.single_test_replicas || (document.getElementById('single-test-replicas') ? parseInt(document.getElementById('single-test-replicas').value) || null : null),
        single_test_pipeline_parallelism: config.single_test_pipeline_parallelism || (document.getElementById('single-test-pp') && config.goal === 'single_test' ? parseInt(document.getElementById('single-test-pp').value) || null : null),
        single_test_prefill_tp: config.single_test_prefill_tp || (document.getElementById('single-test-prefill-tp') ? parseInt(document.getElementById('single-test-prefill-tp').value) || null : null),
        single_test_decode_tp: config.single_test_decode_tp || (document.getElementById('single-test-decode-tp') ? parseInt(document.getElementById('single-test-decode-tp').value) || null : null),
        single_test_prefill_pods: config.single_test_prefill_pods || (document.getElementById('single-test-prefill-pods') ? parseInt(document.getElementById('single-test-prefill-pods').value) || null : null),
        single_test_decode_pods: config.single_test_decode_pods || (document.getElementById('single-test-decode-pods') ? parseInt(document.getElementById('single-test-decode-pods').value) || null : null),
        per_node_storage: !!config.per_node_storage,
        node_nfs_pvcs: config.node_nfs_pvcs || [],
        local_disk_path: config.local_disk_path || null,
        warmup_enabled: config.warmup_enabled === undefined ? true : !!config.warmup_enabled,
        warmup_duration_s: (config.warmup_duration_s === undefined || config.warmup_duration_s === null) ? null : config.warmup_duration_s,
        calibrated_load_enabled: !!config.calibrated_load_enabled,
        inferencex_sweep_enabled: !!config.inferencex_sweep_enabled,
        concurrency_sweep_levels: config.concurrency_sweep_levels || null,
        concurrency_sweep_count: config.concurrency_sweep_count || null,
        concurrency_sweep_step_pct: config.concurrency_sweep_step_pct || 20,
        concurrency_sweep_all_configs: !!config.concurrency_sweep_all_configs,
        concurrency_sweep_mode: config.concurrency_sweep_mode || 'architecture_aware',
        concurrency_sweep_use_epp_tuned: !!config.concurrency_sweep_use_epp_tuned,
        use_blis: !!config.use_blis,
        blis_manual: !!config.blis_manual,
        blis_gpu_model: config.blis_gpu_model || null,
        blis_gpus_per_node: config.blis_gpus_per_node || null,
        blis_host_memory_gb: config.blis_host_memory_gb || null,
        blis_fabric: config.blis_fabric || null,
        blis_cluster_nodes: config.blis_cluster_nodes || null
    });
});

// Handle stop optimization button
document.getElementById('stop-optimization').addEventListener('click', () => {
    // Show custom modal
    document.getElementById('stop-modal').classList.add('active');
});

// Stop modal - Cancel button
document.getElementById('stop-cancel').addEventListener('click', () => {
    document.getElementById('stop-modal').classList.remove('active');
});

// Stop modal - Confirm button
document.getElementById('stop-confirm').addEventListener('click', () => {
    // Hide modal
    document.getElementById('stop-modal').classList.remove('active');

    // Execute stop
    logToConsole('\n═══════════════════════════════════════', 'warning');
    logToConsole('🛑 Stopping Optimization Process', 'warning');
    logToConsole('═══════════════════════════════════════', 'warning');

    // Try REST API first, fall back to socket
    const tryStop = (attempt) => {
        fetch('/api/stop_optimization', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' }
        })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                logToConsole('✅ Optimization stopped', 'success');
            } else {
                logToConsole(`❌ Failed to stop: ${data.error}`, 'error');
            }
        })
        .catch(err => {
            if (attempt < 2) {
                setTimeout(() => tryStop(attempt + 1), 1000);
            } else if (window.socket && window.socket.connected) {
                window.socket.emit('stop_optimization');
                logToConsole('✅ Stop signal sent via socket', 'success');
            } else {
                logToConsole(`❌ Error stopping optimization: ${err}`, 'error');
            }
        });
    };
    tryStop(0);
});

// Close modal when clicking outside
document.getElementById('stop-modal').addEventListener('click', (e) => {
    if (e.target.id === 'stop-modal') {
        document.getElementById('stop-modal').classList.remove('active');
    }
});

function buildNicDetailRows(data) {
    if (!data.nodes_detail || data.nodes_detail.length === 0) return '';

    let rows = '';
    for (const node of data.nodes_detail) {
        if (!node.nics || node.nics.length === 0) continue;
        const shortName = node.name.length > 30 ? '...' + node.name.slice(-27) : node.name;
        // Group NICs by name (e.g., rdma/ib) and show count per node
        const nicGroups = {};
        for (const nic of node.nics) {
            const key = nic.name;
            if (!nicGroups[key]) {
                nicGroups[key] = { ...nic, count: 0 };
            }
            nicGroups[key].count += nic.count || 1;
        }
        for (const [name, nic] of Object.entries(nicGroups)) {
            const speed = nic.speed_gbps > 0 ? `${nic.speed_gbps} Gbps` : '';
            const nicInfo = nic.vendor !== 'unknown' ? `${nic.vendor} ${nic.model !== 'unknown' ? nic.model : ''}`.trim() : nic.type;
            const countStr = nic.count > 1 ? `${nic.count}× ` : '';
            rows += `<tr style="background: #f9fafb; font-size: 13px;">
                <td style="padding: 6px 8px; text-align: center; color: #6b7280;">&nbsp;&nbsp;${name}</td>
                <td style="padding: 6px 8px; text-align: center; color: #6b7280;">${countStr}${nicInfo} (${nic.type})</td>
                <td style="padding: 6px 8px; text-align: center; color: #6b7280;">${shortName} - ${speed}</td>
            </tr>`;
        }
    }
    return rows;
}

function runClusterScan() {
    var cta = document.getElementById('scan-cta');
    if (cta) cta.style.display = 'none';
    document.getElementById('scanning-status').style.display = 'block';
    document.getElementById('cluster-resources').style.display = 'none';
    var nextStep2Btn = document.getElementById('next-step2');
    if (nextStep2Btn) {
        nextStep2Btn.disabled = true;
        nextStep2Btn.textContent = 'Continue to Model → (Scanning...)';
        nextStep2Btn.style.opacity = '0.6';
    }
    window._clusterScanInProgress = true;
    logToConsole('🔍 Scanning cluster resources (explicit user request)...', 'info');
    socket.emit('scan_cluster', {});
}

function rescanCluster() {
    // Hide resources and show scanning status
    document.getElementById('cluster-resources').style.display = 'none';
    document.getElementById('scanning-status').style.display = 'block';
    document.getElementById('rescan-cluster-btn').style.display = 'none';

    // Disable Continue button during scan
    const nextStep2Btn = document.getElementById('next-step2');
    nextStep2Btn.disabled = true;
    nextStep2Btn.textContent = 'Continue to Model → (Scanning...)';
    nextStep2Btn.style.opacity = '0.6';

    logToConsole('🔍 Re-scanning cluster resources...', 'info');
    socket.emit('scan_cluster', {});
}
