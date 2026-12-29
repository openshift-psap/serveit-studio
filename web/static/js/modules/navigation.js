// navigation.js — Wizard step navigation, optimization start/stop

function selectNetwork(netId) {
    document.getElementById('selected-network-type').value = netId;
    config.network_type = netId;
    document.querySelectorAll('.net-card').forEach(function(card) {
        var selected = card.dataset.net === netId;
        card.style.borderColor = selected ? '#2A7B88' : '#CCC';
        card.style.background = selected ? '#F0F9FA' : 'white';
    });
    var nadSection = document.getElementById('nad-selector-section');
    if (nadSection) nadSection.style.display = ((netId === 'nad' || netId === 'nmstate' || netId === 'shared_device') && window._availableNads && window._availableNads.length > 0) ? 'block' : 'none';
    var sriovSection = document.getElementById('sriov-policy-section');
    if (sriovSection) sriovSection.style.display = (netId === 'sriov_multinic' && window._sriovPolicies && window._sriovPolicies.length > 0) ? 'block' : 'none';
    var sharedSection = document.getElementById('shared-device-section');
    if (sharedSection) sharedSection.style.display = (netId === 'shared_device' && window._sharedResources && window._sharedResources.length > 0) ? 'block' : 'none';
    var draSection = document.getElementById('dra-device-class-section');
    if (draSection) draSection.style.display = (netId === 'dra' && window._draDeviceClasses && window._draDeviceClasses.length > 0) ? 'block' : 'none';
    saveConfig();
}

function toggleNad(nadName, nadNamespace, checked) {
    var current = [];
    try { current = JSON.parse(config.rdma_network_annotation || '[]'); } catch(e) {}
    if (checked) {
        if (!current.some(function(n) { return n.name === nadName; })) {
            current.push({"name": nadName, "namespace": nadNamespace});
        }
    } else {
        current = current.filter(function(n) { return n.name !== nadName; });
    }
    config.rdma_network_annotation = current.length > 0 ? JSON.stringify(current) : null;
    saveConfig();
}

function selectSharedDevice(resource) {
    config.selected_shared_device = resource;
    saveConfig();
}

window._storageClassList = [];

window.handleStorageClassChange = function(selectedOption) {
    var scName = selectedOption ? selectedOption.value : '';
    var sc = window._storageClassList.find(function(s) { return s.name === scName; });
    var isLocal = sc && sc.is_local;
    var localPath = sc ? sc.local_path : '';
    var perNodeGroup = document.getElementById('per-node-storage-group');
    var toggle = document.getElementById('per-node-storage-toggle');
    var descEl = (perNodeGroup && typeof perNodeGroup.querySelector === 'function') ? perNodeGroup.querySelector('div[style*="color:#64748b"]') : null;
    if (!perNodeGroup || !toggle) return;

    if (isLocal) {
        config.per_node_storage = true;
        if (localPath) config.local_disk_path = localPath;
        toggle.classList.add('active');
        perNodeGroup.style.opacity = '1';
        perNodeGroup.style.pointerEvents = 'none';
        perNodeGroup.title = 'Local disk storage is always per-node';
        var pathNote = localPath ? ' (' + localPath + ')' : '';
        if (descEl) descEl.textContent = 'Local disk storage — each node uses its own NVMe-backed volume' + pathNote + '. Enabled automatically for local storage classes.';
    } else {
        config.local_disk_path = null;
        perNodeGroup.style.pointerEvents = 'auto';
        perNodeGroup.title = '';
        var isRWX = sc && sc.access_mode === 'ReadWriteMany';
        var isNFS = sc && (sc.provisioner || '').toLowerCase().indexOf('nfs') !== -1;
        var desc;
        if (isRWX && !isNFS) {
            desc = 'Shared RWX storage — a single PVC is created and all nodes access it simultaneously. ' +
                   'The model is downloaded once and instantly available on every node. ' +
                   'When enabled, ServeIT Studio creates one shared PVC instead of per-node volumes.';
        } else {
            desc = 'Per-node RWX storage — each node gets its own model-cache PVC backed by shared RWX-capable ' +
                   'storage (NFS/CephFS/VAST/Weka). Pods are automatically linked to their node\'s PVC via symlink. ' +
                   'The model is downloaded once per node and shared by all pods on that node.';
        }
        if (descEl) descEl.textContent = desc;
    }
    saveConfig();
    // NOTE: verified-cache invalidation on an explicit storage-class pick lives
    // in the settings.js 'change' listener for #storage-class-select — this
    // function is also called on page load (auto re-apply of the current
    // storage decision), where invalidating would wipe the verified flag on
    // every refresh.
};

function _toggleSwitch(id, checked, onChange) {
    var bg = checked ? '#2A7B88' : '#ccc';
    var tx = checked ? 'translateX(18px)' : 'translateX(0)';
    return '<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 10px;margin-bottom:4px;background:white;border:1px solid #e2e8f0;border-radius:8px;cursor:pointer;" ' +
        'onclick="var sw=this.querySelector(\'.sw-knob\');var on=sw.style.transform!==\'translateX(18px)\';sw.style.transform=on?\'translateX(18px)\':\'translateX(0)\';sw.parentElement.style.background=on?\'#2A7B88\':\'#ccc\';' + onChange + '">' +
        '<div style="flex:1;">' + id + '</div>' +
        '<div style="width:40px;height:22px;background:' + bg + ';border-radius:11px;position:relative;transition:background 0.2s;flex-shrink:0;">' +
        '<span class="sw-knob" style="position:absolute;top:2px;left:2px;width:18px;height:18px;background:white;border-radius:50%;transition:transform 0.2s;box-shadow:0 1px 3px rgba(0,0,0,0.2);display:block;transform:' + tx + ';"></span>' +
        '</div></div>';
}

function toggleDraDeviceClass(className, checked, extendedResourceName) {
    if (!config.selected_dra_classes) config.selected_dra_classes = [];
    if (checked) {
        if (config.selected_dra_classes.indexOf(className) === -1) config.selected_dra_classes.push(className);
        if (extendedResourceName) config.dra_gpu_resource_key = extendedResourceName;
    } else {
        config.selected_dra_classes = config.selected_dra_classes.filter(function(c) { return c !== className; });
        if (config.selected_dra_classes.length === 0) config.dra_gpu_resource_key = null;
    }
    saveConfig();
}

function toggleSriovPolicy(resourceName, checked) {
    if (!config.selected_sriov_policies) config.selected_sriov_policies = [];
    if (checked) {
        if (config.selected_sriov_policies.indexOf(resourceName) === -1) {
            config.selected_sriov_policies.push(resourceName);
        }
    } else {
        config.selected_sriov_policies = config.selected_sriov_policies.filter(function(p) { return p !== resourceName; });
    }
    saveConfig();
}

function isOptimizationRunning() {
    const stopBtn = document.getElementById('stop-optimization');
    return stopBtn && stopBtn.style.display !== 'none';
}

function goToStep(step, skipSave) {
    // Block navigation away from step 8 while optimization is running
    if (step !== 8 && isOptimizationRunning()) {
        document.getElementById('running-modal').classList.add('active');
        return;
    }

    // BLIS deploys nothing — but the user still scans the cluster for the
    // simulation's topology unless they describe a cluster manually.
    if (step === 2 && config.use_blis && config.blis_manual) {
        step = 3;
    }

    // Hide all sections
    for (let i = 1; i <= 8; i++) {
        const section = document.getElementById(`step${i}-section`);
        const indicator = document.getElementById(`step${i}-indicator`);

        section.style.display = 'none';
        indicator.classList.remove('active');

        if (i < step) {
            indicator.classList.add('completed');
        } else {
            indicator.classList.remove('completed');
        }
    }

    // Show current section
    document.getElementById(`step${step}-section`).style.display = 'block';
    document.getElementById(`step${step}-indicator`).classList.add('active');
    currentStep = step;
    if (!skipSave) saveConfig();
    // Re-sync the model gate whenever the user lands on Step 3 — a Step-2
    // storage change invalidates the verified cache, and the banner must
    // not keep claiming the model is staged.
    if (step === 3) {
        // Always release a stale model-download lock on arrival — the server
        // re-locks only when a download is genuinely in flight (see
        // model-cache.js releaseModelLockIfIdle). Then re-derive the gate.
        if (typeof window.releaseModelLockIfIdle === 'function') window.releaseModelLockIfIdle();
        if (typeof window.onModelSelectionChanged === 'function') window.onModelSelectionChanged();
    }

    // Update breadcrumb
    const stepTitles = {1:'Goal', 2:'Infrastructure & Deployment', 3:'Model', 4:'Test Plan', 5:'Workload', 6:'Test Config', 7:'EPP & Advanced vLLM', 8:'Review & Run'};
    const bc = document.getElementById('breadcrumb-title');
    if (bc) bc.textContent = `Step ${step}: ${stepTitles[step] || ''}`;

    // Close sidebar on mobile after navigation
    const sidebar = document.getElementById('sidebar');
    const backdrop = document.getElementById('sidebar-backdrop');
    if (sidebar) sidebar.classList.remove('open');
    if (backdrop) backdrop.classList.remove('active');

    // Update sublabels
    if (config.goal) {
        document.getElementById('step1-value').textContent = config.goal.toUpperCase();
    }
    if (config.cluster_resources && config.cluster_resources.total_gpus) {
        document.getElementById('step2-value').textContent = `${config.cluster_resources.total_gpus} GPUs`;
    }
    if (config.model) {
        const modelName = config.model.split('/').pop().substring(0, 15);
        document.getElementById('step3-value').textContent = modelName;
    }
    if (step > 4 && config.isl !== undefined && config.osl !== undefined) {
        document.getElementById('step5-value').textContent = `${config.isl}/${config.osl}`;
    }
    if (step > 5) {
        document.getElementById('step6-value').textContent = `${config.users || 100} users`;
    }
    if (step > 6) {
        const presetLabels = {balanced:'Balanced', cache_optimized:'Cache Opt.', queue_balanced:'Queue Bal.', latency_aware:'Latency', custom:'Custom'};
        document.getElementById('step7-value').textContent = presetLabels[config.epp_preset] || 'Balanced';
    }
    if (step === 4) {
        if (typeof refreshTestPlanPreview === 'function') refreshTestPlanPreview();
    }
    if (step === 7) {
        updateEppAutoSuggestion();
        if (config.epp_preset) setEppPreset(config.epp_preset);
    }
    if (step === 2) {
        // Show/hide single test deployment config
        if (typeof updateSingleTestVisibility === 'function') updateSingleTestVisibility();

        const nextStep2Btn = document.getElementById('next-step2');
        const ctaEl = document.getElementById('scan-cta');
        if (config.cluster_resources) {
            // Cached scan — re-render it, never auto-scan. The user can
            // explicitly Re-scan Hardware.
            if (typeof renderClusterResources === 'function') renderClusterResources(config.cluster_resources);
            if (ctaEl) ctaEl.style.display = 'none';
            if (nextStep2Btn) {
                nextStep2Btn.disabled = false;
                nextStep2Btn.textContent = 'Continue to Model →';
                nextStep2Btn.style.opacity = '1';
                nextStep2Btn.title = '';
            }
        } else {
            // No scan yet — wait for the explicit "Run cluster scan" click.
            document.getElementById('cluster-resources').style.display = 'none';
            document.getElementById('scanning-status').style.display = 'none';
            if (ctaEl) ctaEl.style.display = 'block';
            if (nextStep2Btn) {
                nextStep2Btn.disabled = true;
                nextStep2Btn.textContent = 'Continue to Model →';
                nextStep2Btn.style.opacity = '0.4';
                nextStep2Btn.title = 'Run the cluster scan first';
            }
        }
    }
    if (step === 8) {
        restoreConfigSummary();
    }
    if (step > 7) {
        document.getElementById('step8-value').textContent = 'Ready';
    }
}

// Make step indicators clickable to go back
for (let i = 1; i <= 8; i++) {
    document.getElementById(`step${i}-indicator`).addEventListener('click', () => {
        if (i <= currentStep && i !== currentStep) {
            if (isOptimizationRunning() && i !== 8) {
                document.getElementById('running-modal').classList.add('active');
                return;
            }
            logToConsole(`← Going back to Step ${i}`, 'info');
            goToStep(i);
        }
    });
}

// Cluster scanning happens automatically when entering step 5
// (scan-cluster button removed - auto-scan on page entry)

// Socket events
socket.on('console_log', function(data) {
    const line = document.createElement('div');
    line.className = `console-line ${data.type || 'info'}`;
    line.textContent = data.message;
    const console = document.getElementById('console-output');
    console.appendChild(line);
    if (!data.replayed) {
        console.scrollTop = console.scrollHeight;
    }

    // Persist to localStorage
    saveConsoleMessage(data.message, data.type || 'info');
});

socket.on('status_update', function(data) {
    if (data.running) {
        document.getElementById('start-optimization').style.display = 'none';
        document.getElementById('stop-optimization').style.display = 'block';
    } else {
        document.getElementById('start-optimization').style.display = 'block';
        document.getElementById('stop-optimization').style.display = 'none';
    }
});

socket.on('clear_console', function() {
    // Clear console UI when server broadcasts clear event
    document.getElementById('console-output').innerHTML = '<div class="console-line">Console cleared.</div>';
    localStorage.removeItem('serveit-console');
});

var _configSyncLock = false;
socket.on('config_updated', function(data) {
    if (_configSyncLock) return;
    _configSyncLock = true;
    // Another client updated config - sync our state without saving back
    config = { ...config, ...data.config };
    currentStep = (data.current_step !== null && data.current_step !== undefined)
        ? Math.max(1, Math.min(8, parseInt(data.current_step) || 1)) : 1;

    updateUIFromConfig();
    goToStep(currentStep, true);
    setTimeout(function() { _configSyncLock = false; }, 100);
});

socket.on('load_config_result', function(data) {
    window._serverConfigReceived = true;
    if (data.success) {
        console.log('Loaded config from server:', data);
        config = { ...config, ...data.config };
        if (data.namespace) {
            config.namespace = data.namespace;
            var instanceName = data.namespace.replace(/^serveit-/, '');
            var bcEl = document.getElementById('breadcrumb-instance');
            var bcSep = document.getElementById('breadcrumb-instance-sep');
            if (bcEl && instanceName) {
                bcEl.textContent = instanceName;
                bcEl.classList.remove('hidden');
                if (bcSep) bcSep.classList.remove('hidden');
            }
        }
        // Explicitly check for null/undefined, but allow 0 and other values
        currentStep = (data.current_step !== null && data.current_step !== undefined)
        ? Math.max(1, Math.min(8, parseInt(data.current_step) || 1)) : 1;

        // Update UI to reflect loaded state without saving back
        updateUIFromConfig();
        goToStep(currentStep, true);

        // Sync button state with server optimization_running status
        const startBtn = document.getElementById('start-optimization');
        const stopBtn = document.getElementById('stop-optimization');
        if (data.optimization_running) {
            // Optimization is running - show Stop button
            if (startBtn) startBtn.style.display = 'none';
            if (stopBtn) stopBtn.style.display = 'block';
        } else {
            // Optimization is NOT running - show Start button (unless download in progress)
            if (startBtn) {
                startBtn.style.display = 'block';
                startBtn.disabled = _storageSetupInProgress;
                if (_storageSetupInProgress) startBtn.title = 'Model download in progress...';
                else startBtn.title = '';
            }
            if (stopBtn) stopBtn.style.display = 'none';
        }
    } else {
        console.error('Failed to load config:', data.error);
        // Still update UI from localStorage fallback
        updateUIFromConfig();
        goToStep(currentStep);
    }
});

window.renderClusterResources = function(data, opts) {
    window._clusterScanInProgress = false;
    // "Scan complete" only follows a live hardware scan — cached restore
    // renders (page load / presets refresh) must not print it again.
    if (opts && opts.live === true) logToConsole('✅ Cluster scan complete!', 'success');
    logToConsole(`   Total GPUs: ${data.total_gpus}`, 'info');

    // Show GPU vendor and model if available
    let gpuInfo = data.gpu_type;
    if (data.gpu_vendor && data.gpu_vendor !== 'unknown') {
        gpuInfo = data.gpu_vendor;
        if (data.gpu_model && data.gpu_model !== 'unknown') {
            gpuInfo += ` ${data.gpu_model}`;
        }
    }
    logToConsole(`   GPU Type: ${gpuInfo}`, 'info');
    logToConsole(`   GPU Nodes: ${data.gpu_node_count}`, 'info');
    logToConsole(`   GPU Memory: ${data.total_gpu_memory_gb} GB total`, 'info');
    logToConsole(`   CPU Cores: ${data.total_cpu_cores}`, 'info');
    logToConsole(`   System RAM: ${data.total_memory_gb} GB`, 'info');
    logToConsole(`   RDMA Support: ${data.has_rdma ? 'Yes' : 'No'}`, 'info');

    // Log network interfaces with type and vendor
    if (data.total_network_interfaces > 0) {
        let nicLog = `   Network Interfaces: ${data.total_network_interfaces} total`;
        const nicDetails = [];
        if (data.network_interfaces_by_type && Object.keys(data.network_interfaces_by_type).length > 0) {
            const typesSummary = Object.entries(data.network_interfaces_by_type)
                .map(([type, count]) => `${count}× ${type}`)
                .join(', ');
            nicDetails.push(`Type: ${typesSummary}`);
        }
        if (data.network_interfaces_by_vendor && Object.keys(data.network_interfaces_by_vendor).length > 0) {
            const vendorsSummary = Object.entries(data.network_interfaces_by_vendor)
                .map(([vendor, count]) => `${count}× ${vendor}`)
                .join(', ');
            nicDetails.push(`Vendor: ${vendorsSummary}`);
        }
        if (nicDetails.length > 0) {
            nicLog += ` (${nicDetails.join(', ')})`;
        }
        logToConsole(nicLog, 'info');
    }

    logToConsole(`   Storage Classes: ${data.storage_classes.length}`, 'info');

    // Build network interfaces display
    let nicDisplay = 'None';
    if (data.total_network_interfaces > 0) {
        const nicTypes = [];
        if (data.network_interfaces_by_type) {
            for (const [type, count] of Object.entries(data.network_interfaces_by_type)) {
                nicTypes.push(`${count}× ${type}`);
            }
        }
        const nicVendors = [];
        if (data.network_interfaces_by_vendor) {
            for (const [vendor, count] of Object.entries(data.network_interfaces_by_vendor)) {
                nicVendors.push(`${count}× ${vendor}`);
            }
        }
        nicDisplay = `${data.total_network_interfaces} total`;
        if (nicTypes.length > 0) {
            nicDisplay += `<br>&nbsp;&nbsp;&nbsp;&nbsp;Type: ${nicTypes.join(', ')}`;
        }
        if (nicVendors.length > 0) {
            nicDisplay += `<br>&nbsp;&nbsp;&nbsp;&nbsp;Vendor: ${nicVendors.join(', ')}`;
        }
    }

    // Parse GPU info
    let gpuModel = '';
    let gpuAmount = data.total_gpus;
    if (data.gpu_vendor && data.gpu_vendor !== 'unknown') {
        gpuModel = data.gpu_vendor;
        if (data.gpu_model && data.gpu_model !== 'unknown') {
            gpuModel += ` ${data.gpu_model}`;
        }
    } else {
        gpuModel = data.gpu_type || '-';
    }
    const gpuMemory = Math.round(data.gpu_memory_per_gpu_mb / 1024);

    // Parse CPU info
    let cpuModel = data.cpu_model && data.cpu_model !== 'unknown' ? data.cpu_model : '-';

    // Parse host info
    let hostModel = data.host_model && data.host_model !== 'unknown' ? data.host_model : '-';

    // Parse NIC info
    let nicType = '-';
    let nicVendor = '-';
    let nicModel = '-';
    if (data.network_interfaces && data.network_interfaces.length > 0) {
        const nicTypes = [...new Set(data.network_interfaces.map(nic => nic.type).filter(t => t && t !== 'unknown'))];
        const nicVendors = [...new Set(data.network_interfaces.map(nic => nic.vendor).filter(v => v && v !== 'unknown'))];
        if (nicTypes.length > 0) nicType = nicTypes.join(', ');
        if (nicVendors.length > 0) nicVendor = nicVendors.join(', ');
    }
    if (data.nic_models && data.nic_models.length > 0) {
        nicModel = data.nic_models.join(', ');
    }

    // Provider display
    let providerName = data.provider || 'Unknown';
    const providerMap = {'ibm_cloud':'IBM Cloud','coreweave':'CoreWeave','baremetal':'Bare Metal','aws':'AWS','gcp':'GCP','azure':'Azure'};
    if (providerMap[providerName]) providerName = providerMap[providerName];

    const detectedDiv = document.getElementById('detected-config-summary');
    if (detectedDiv) {
        detectedDiv.innerHTML = '<div style="font-size:0.92em;color:#4A4A4A;"><strong>Platform:</strong> ' + providerName +
            (data.has_rdma ? ' &nbsp;·&nbsp; <strong>RDMA:</strong> Available' : '') + '</div>';
    }

    // Network selection cards
    const networkCards = document.getElementById('network-select-cards');
    const networks = data.available_networks || [];
    const autoDetected = data.network_type || 'eth0';
    // Prefer the saved selection only if it's actually available on this cluster;
    // otherwise fall back to what the scan truly detected (stale provider heuristics
    // may have persisted an unavailable type like 'dra').
    let savedNetwork = config.network_type || autoDetected;
    if (!(networks.length > 0 && networks.some(n => n.id === savedNetwork && n.available)) && config.network_type) {
        savedNetwork = autoDetected;
        config.network_type = autoDetected;
    }

    if (networkCards && networks.length > 0) {
        let cardsHtml = '';
        const icons = {'eth0':'🔌','nad':'🔗','dra':'⚡','shared_device':'📡','sriov_multinic':'🌐','nmstate':'🔧'};
        networks.forEach(function(net) {
            const isSelected = net.id === savedNetwork;
            const isRecommended = net.id === autoDetected;
            const disabled = !net.available;
            const borderColor = isSelected ? '#2A7B88' : (disabled ? '#E0E0E0' : '#CCC');
            const bg = isSelected ? '#F0F9FA' : (disabled ? '#F8F8F8' : 'white');
            const opacity = disabled ? '0.5' : '1';
            const cursor = disabled ? 'not-allowed' : 'pointer';

            cardsHtml += '<div class="net-card" data-net="' + net.id + '" ' +
                'onclick="' + (disabled ? '' : 'selectNetwork(\'' + net.id + '\')') + '" ' +
                'style="border:2px solid ' + borderColor + ';border-radius:10px;padding:14px;background:' + bg +
                ';opacity:' + opacity + ';cursor:' + cursor + ';transition:border-color 0.12s;">';
            cardsHtml += '<div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;">';
            cardsHtml += '<span style="font-size:1.3em;">' + (icons[net.id] || '🌐') + '</span>';
            cardsHtml += '<span style="font-weight:700;font-size:0.95em;color:' + (disabled ? '#999' : '#1A1A1A') + ';">' + net.name + '</span>';
            if (net.rdma && net.available) cardsHtml += '<span style="font-size:0.7em;background:#E0F2F4;color:#2A7B88;padding:1px 6px;border-radius:4px;">RDMA</span>';
            cardsHtml += '</div>';
            cardsHtml += '<div style="font-size:0.8em;color:#999;line-height:1.4;">' + net.description + '</div>';
            if (!net.available && net.reason) cardsHtml += '<div style="font-size:0.75em;color:#dc2626;margin-top:4px;">' + net.reason + '</div>';
            cardsHtml += '</div>';
        });
        networkCards.innerHTML = cardsHtml;
        document.getElementById('selected-network-type').value = savedNetwork;

        // Build NAD selector dropdown for RDMA network types
        var allNads = [];
        networks.forEach(function(net) {
            if (net.available_nads) {
                net.available_nads.forEach(function(nad) {
                    var key = nad.name + '/' + nad.namespace;
                    if (!allNads.some(function(n) { return n.name + '/' + n.namespace === key; })) {
                        allNads.push(nad);
                    }
                });
            }
        });
        window._availableNads = allNads;

        if (allNads.length > 0) {
            var showNadInit = (savedNetwork === 'nad' || savedNetwork === 'nmstate' || savedNetwork === 'shared_device');
            var savedNadList = [];
            try { savedNadList = JSON.parse(config.rdma_network_annotation || '[]'); } catch(e) {}
            var savedNadNames = savedNadList.map(function(n) { return n.name; });

            var nadHtml = '<div id="nad-selector-section" style="margin-top:12px;padding:12px 16px;background:#f0f9ff;border:1px solid #bae6fd;border-radius:8px;display:' +
                (showNadInit ? 'block' : 'none') + ';">';
            nadHtml += '<label style="font-weight:600;font-size:0.9em;color:#0c4a6e;margin-bottom:6px;display:block;">Network Attachment Definitions</label>';
            nadHtml += '<div style="font-size:0.8em;color:#075985;margin-bottom:8px;">Select which NADs to attach to inference pods. Check multiple for multi-NIC RDMA.</div>';
            allNads.forEach(function(nad) {
                var isChecked = savedNadNames.length > 0 ? savedNadNames.indexOf(nad.name) !== -1 : nad.name === 'multi-nic-inference';
                nadHtml += '<label style="display:flex;align-items:center;gap:8px;padding:8px 10px;margin-bottom:4px;background:white;border:1px solid #bae6fd;border-radius:6px;cursor:pointer;">';
                nadHtml += '<input type="checkbox" ' + (isChecked ? 'checked' : '') +
                    ' onchange="toggleNad(\'' + nad.name + '\',\'' + nad.namespace + '\',this.checked)" style="width:16px;height:16px;">';
                nadHtml += '<span style="font-size:0.9em;font-weight:600;color:#1e293b;">' + nad.name + '</span>';
                nadHtml += '</label>';
            });
            // Subnet mode toggle for NAD
            var nadSameSubnet = config.nad_same_subnet || false;
            nadHtml += '<div style="margin-top:10px;padding-top:8px;border-top:1px solid #bae6fd;">';
            nadHtml += _toggleSwitch(
                '<span style="font-size:0.85em;color:#0c4a6e;"><strong>Same subnet</strong> — all NICs share one L2 network. Turn off if each NIC is on a separate VLAN.</span>',
                nadSameSubnet,
                "config.nad_same_subnet=on;saveConfig();"
            );
            nadHtml += '</div></div>';
            networkCards.insertAdjacentHTML('afterend', nadHtml);

            // Auto-select preferred NAD if none saved
            if (savedNadNames.length === 0 && allNads.length > 0) {
                var preferred = allNads.find(function(n) { return n.name === 'multi-nic-inference'; }) || allNads[0];
                toggleNad(preferred.name, preferred.namespace, true);
            }
        }

        // Build SR-IOV policy checkboxes
        var allPolicies = [];
        networks.forEach(function(net) {
            if (net.sriov_policies) {
                net.sriov_policies.forEach(function(p) {
                    if (!allPolicies.some(function(e) { return e.resourceName === p.resourceName; })) {
                        allPolicies.push(p);
                    }
                });
            }
        });
        window._sriovPolicies = allPolicies;

        if (allPolicies.length > 0) {
            var saved = config.selected_sriov_policies || [];
            var showSrInit = (savedNetwork === 'sriov_multinic');
            var srHtml = '<div id="sriov-policy-section" style="margin-top:12px;padding:12px 16px;background:#faf5ff;border:1px solid #d8b4fe;border-radius:8px;display:' +
                (showSrInit ? 'block' : 'none') + ';">';
            srHtml += '<label style="font-weight:600;font-size:0.9em;color:#581c87;margin-bottom:6px;display:block;">SR-IOV Network Policies</label>';
            srHtml += '<div style="font-size:0.8em;color:#7e22ce;margin-bottom:8px;">Select which NICs to use for RDMA. Each checked policy creates a separate network interface on inference pods.</div>';
            allPolicies.forEach(function(p) {
                var isChecked = saved.length > 0 ? saved.indexOf(p.resourceName) !== -1 : p.isRdma;
                var rdmaBadge = p.isRdma ? ' <span style="font-size:0.7em;background:#dcfce7;color:#166534;padding:1px 5px;border-radius:3px;">RDMA</span>' : '';
                var vendorInfo = p.vendor === '15b3' ? 'Mellanox' : (p.vendor || 'unknown');
                srHtml += '<label style="display:flex;align-items:flex-start;gap:8px;padding:8px 10px;margin-bottom:4px;background:white;border:1px solid #e9d5ff;border-radius:6px;cursor:pointer;">';
                srHtml += '<input type="checkbox" ' + (isChecked ? 'checked' : '') +
                    ' onchange="toggleSriovPolicy(\'' + p.resourceName + '\',this.checked)" style="width:16px;height:16px;margin-top:2px;">';
                srHtml += '<div>';
                srHtml += '<div style="font-weight:600;font-size:0.9em;color:#1e293b;">' + p.name + rdmaBadge + '</div>';
                srHtml += '<div style="font-size:0.8em;color:#64748b;">' + vendorInfo +
                    (p.deviceID ? ' (' + p.deviceID + ')' : '') +
                    ' · ' + p.numVfs + ' VFs · MTU ' + p.mtu + '</div>';
                srHtml += '</div></label>';
            });
            // Subnet mode toggle
            var sameSubnet = config.sriov_same_subnet || false;
            srHtml += '<div style="margin-top:10px;padding-top:8px;border-top:1px solid #e9d5ff;">';
            srHtml += _toggleSwitch(
                '<span style="font-size:0.85em;color:#581c87;"><strong>Same subnet</strong> — all NICs share one L2 network. Turn off if each NIC is on a separate VLAN.</span>',
                sameSubnet,
                "config.sriov_same_subnet=on;saveConfig();"
            );
            // Exclusive PF toggle
            var exclusivePf = config.exclusive_pf || false;
            srHtml += _toggleSwitch(
                '<span style="font-size:0.85em;color:#581c87;"><strong>Exclusive PF</strong> — each pod gets dedicated NICs (1 VF per PF). Required when firmware limits RDMA to 1 VF per physical function.</span>',
                exclusivePf,
                "config.exclusive_pf=on;saveConfig();"
            );
            srHtml += '</div></div>';

            var insertAfter = document.getElementById('nad-selector-section') || networkCards;
            insertAfter.insertAdjacentHTML('afterend', srHtml);

            // Auto-select RDMA policies if none saved
            if (saved.length === 0) {
                config.selected_sriov_policies = allPolicies.filter(function(p) { return p.isRdma; }).map(function(p) { return p.resourceName; });
                saveConfig();
            }
        }

        // Build Shared Device dropdown
        var sharedResources = [];
        networks.forEach(function(net) {
            if (net.shared_resources) {
                net.shared_resources.forEach(function(r) {
                    if (sharedResources.indexOf(r) === -1) sharedResources.push(r);
                });
            }
        });
        window._sharedResources = sharedResources;

        if (sharedResources.length > 0) {
            var showShInit = savedNetwork === 'shared_device';
            var shHtml = '<div id="shared-device-section" style="margin-top:12px;padding:12px 16px;background:#fefce8;border:1px solid #fde68a;border-radius:8px;display:' +
                (showShInit ? 'block' : 'none') + ';">';
            shHtml += '<label style="font-weight:600;font-size:0.9em;color:#92400e;margin-bottom:6px;display:block;">RDMA Device Resource</label>';
            shHtml += '<div style="font-size:0.8em;color:#a16207;margin-bottom:8px;">Select which RDMA device plugin resource to request on inference pods</div>';
            shHtml += '<select id="shared-device-select" onchange="selectSharedDevice(this.value);" style="width:100%;padding:8px 12px;border:1.5px solid #fde68a;border-radius:6px;font-size:0.9em;">';
            var savedShared = config.selected_shared_device || sharedResources[0];
            sharedResources.forEach(function(r) {
                shHtml += '<option value="' + r + '"' + (r === savedShared ? ' selected' : '') + '>' + r + '</option>';
            });
            shHtml += '</select></div>';

            var insertPoint = document.getElementById('sriov-policy-section') || document.getElementById('nad-selector-section') || networkCards;
            insertPoint.insertAdjacentHTML('afterend', shHtml);

            if (!config.selected_shared_device) {
                config.selected_shared_device = sharedResources[0];
                saveConfig();
            }
        }

        // Build DRA device class checkboxes
        var draClasses = [];
        networks.forEach(function(net) {
            if (net.device_classes) {
                net.device_classes.forEach(function(c) {
                    c = typeof c === 'object' ? c : {name: c, kind: 'unknown'};
                    if (draClasses.indexOf(c) === -1) draClasses.push(c);
                });
            }
        });
        window._draDeviceClasses = draClasses;

        if (draClasses.length > 0) {
            var showDraInit = savedNetwork === 'dra';
            var savedDra = config.selected_dra_classes || [];

            // Kind-based metadata — works regardless of device class naming
            var kindMeta = {
                'gpu_nic_pair': { label: 'GPU + NIC Pair', desc: 'Pairs each GPU with its nearest RDMA NIC using PCIe affinity. Use this for multi-node inference with GPUDirect RDMA.', badge: '⭐ Recommended', badgeColor: '#166534', badgeBg: '#dcfce7', recommended: true },
                'gpu':          { label: 'GPU only',       desc: 'Allocates GPUs without RDMA NIC pairing. Use for single-node or CPU-networking workloads.', badge: 'GPU', badgeColor: '#1e40af', badgeBg: '#dbeafe', recommended: false },
                'nic':          { label: 'NIC only',       desc: 'Allocates individual RDMA network interfaces. Usually used internally by a composite driver — select a GPU+NIC Pair class instead.', badge: 'NIC', badgeColor: '#374151', badgeBg: '#f3f4f6', recommended: false },
                'unknown':      { label: 'Other',          desc: 'Device class with unrecognised selector. Not typically needed for standard inference.', badge: 'Other', badgeColor: '#374151', badgeBg: '#f3f4f6', recommended: false },
            };

            var draHtml = '<div id="dra-device-class-section" style="margin-top:12px;padding:12px 16px;background:#ecfdf5;border:1px solid #a7f3d0;border-radius:8px;display:' +
                (showDraInit ? 'block' : 'none') + ';">';
            draHtml += '<label style="font-weight:600;font-size:0.9em;color:#065f46;margin-bottom:4px;display:block;">DRA Device Classes</label>';
            draHtml += '<div style="font-size:0.8em;color:#047857;margin-bottom:10px;">Choose which device class to use. For GPU+RDMA inference, select a <strong>GPU + NIC Pair</strong> class.</div>';

            // Sort: gpu_nic_pair first, then gpu, then nic, then unknown
            var kindOrder = {gpu_nic_pair: 0, gpu: 1, nic: 2, unknown: 3};
            var sortedClasses = draClasses.slice().sort(function(a, b) {
                return (kindOrder[a.kind] || 3) - (kindOrder[b.kind] || 3);
            });

            sortedClasses.forEach(function(cls) {
                var name = cls.name || cls;
                var kind = cls.kind || 'unknown';
                var meta = kindMeta[kind] || kindMeta['unknown'];
                var isChecked = savedDra.length > 0 ? savedDra.indexOf(name) !== -1 : meta.recommended;
                var border = meta.recommended ? '2px solid #6ee7b7' : '1px solid #d1fae5';
                var bg = meta.recommended ? '#f0fdf4' : 'white';
                var badge = '<span style="font-size:0.72em;background:' + meta.badgeBg + ';color:' + meta.badgeColor + ';padding:1px 6px;border-radius:3px;font-weight:600;white-space:nowrap;">' + meta.badge + '</span>';
                draHtml += '<label style="display:flex;align-items:flex-start;gap:10px;padding:10px 12px;margin-bottom:6px;background:' + bg + ';border:' + border + ';border-radius:6px;cursor:pointer;">';
                var extRes = cls.extendedResourceName || '';
                draHtml += '<input type="checkbox" ' + (isChecked ? 'checked' : '') +
                    ' onchange="toggleDraDeviceClass(\'' + name + '\',this.checked,\'' + extRes + '\')" style="width:16px;height:16px;margin-top:2px;flex-shrink:0;">';
                draHtml += '<div style="min-width:0;">';
                draHtml += '<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">';
                draHtml += '<span style="font-size:0.88em;font-weight:700;color:#1e293b;">' + name + '</span>';
                draHtml += '<span style="font-size:0.88em;color:#64748b;font-weight:400;">— ' + meta.label + '</span>' + badge;
                draHtml += '</div>';
                draHtml += '<div style="font-size:0.78em;color:#475569;margin-top:2px;line-height:1.4;">' + meta.desc + '</div>';
                draHtml += '</div></label>';
            });
            draHtml += '</div>';

            var existing = document.getElementById('dra-device-class-section');
            if (existing) existing.remove();
            var draInsert = document.getElementById('shared-device-section') || document.getElementById('sriov-policy-section') || document.getElementById('nad-selector-section') || networkCards;
            draInsert.insertAdjacentHTML('afterend', draHtml);

            if (savedDra.length === 0) {
                // Default: select all gpu_nic_pair classes; fall back to nic-only classes
                var defaults = draClasses.filter(function(c) { return c.kind === 'gpu_nic_pair'; });
                if (defaults.length === 0) defaults = draClasses.filter(function(c) { return c.kind === 'nic'; });
                config.selected_dra_classes = defaults.map(function(c) { return c.name || c; });
                savedDra = config.selected_dra_classes;
            }
            // Always sync dra_gpu_resource_key from the selected class's extendedResourceName
            if (!config.dra_gpu_resource_key && savedDra.length > 0) {
                var selectedClass = draClasses.find(function(c) { return savedDra.indexOf(c.name) !== -1 && c.extendedResourceName; });
                if (selectedClass) {
                    config.dra_gpu_resource_key = selectedClass.extendedResourceName;
                    saveConfig();
                    // GPU resource key is a compute decision, not a storage one —
                    // the verified cache is untouched.
                }
            }
        }
    }

    // Display hardware resources table — scoped to launcher-pinned nodes
    if (typeof filterResourcesToPinnedNodes === 'function') filterResourcesToPinnedNodes(data);
    const resourcesDiv = document.getElementById('resources-summary');
    resourcesDiv.innerHTML = `
        <table style="width: 100%; border-collapse: collapse; border-top: 2px solid var(--rh-gray-400); border-bottom: 2px solid var(--rh-gray-400);">
            <thead>
                <tr style="border-bottom: 2px solid var(--rh-gray-400);">
                    <th style="padding: 12px 8px; text-align: center; font-weight: 800; text-transform: uppercase; color: var(--rh-red-primary); font-size: 0.9em;">Type</th>
                    <th style="padding: 12px 8px; text-align: center; font-weight: 800; text-transform: uppercase; color: var(--rh-red-primary); font-size: 0.9em;">Model</th>
                    <th style="padding: 12px 8px; text-align: center; font-weight: 800; text-transform: uppercase; color: var(--rh-red-primary); font-size: 0.9em;">Amount</th>
                </tr>
            </thead>
            <tbody>
                <tr>
                    <td style="padding: 10px 8px; font-weight: 600; text-align: center;">GPU</td>
                    <td style="padding: 10px 8px; text-align: center;">${gpuModel}</td>
                    <td style="padding: 10px 8px; text-align: center;">${gpuAmount} × (${gpuMemory} GB each)</td>
                </tr>
                <tr>
                    <td style="padding: 10px 8px; font-weight: 600; text-align: center;">GPU Nodes</td>
                    <td style="padding: 10px 8px; text-align: center;">-</td>
                    <td style="padding: 10px 8px; text-align: center;">${data.gpu_node_count} (${data.max_gpus_per_node} GPUs per node)</td>
                </tr>
                <tr>
                    <td style="padding: 10px 8px; font-weight: 600; text-align: center;">Total GPU VRAM</td>
                    <td style="padding: 10px 8px; text-align: center;">-</td>
                    <td style="padding: 10px 8px; text-align: center;">${data.total_gpu_memory_gb} GB</td>
                </tr>
                <tr>
                    <td style="padding: 10px 8px; font-weight: 600; text-align: center;">Host/Instance</td>
                    <td style="padding: 10px 8px; text-align: center;">${hostModel}</td>
                    <td style="padding: 10px 8px; text-align: center;">${data.gpu_node_count} nodes</td>
                </tr>
                <tr>
                    <td style="padding: 10px 8px; font-weight: 600; text-align: center;">CPU</td>
                    <td style="padding: 10px 8px; text-align: center;">${cpuModel}</td>
                    <td style="padding: 10px 8px; text-align: center;">${data.total_cpu_cores} cores</td>
                </tr>
                <tr>
                    <td style="padding: 10px 8px; font-weight: 600; text-align: center;">RAM</td>
                    <td style="padding: 10px 8px; text-align: center;">-</td>
                    <td style="padding: 10px 8px; text-align: center;">${data.total_memory_gb} GB</td>
                </tr>
                <tr>
                    <td style="padding: 10px 8px; font-weight: 600; text-align: center;">RDMA/InfiniBand</td>
                    <td style="padding: 10px 8px; text-align: center;">-</td>
                    <td style="padding: 10px 8px; text-align: center;">${data.has_rdma ? `Yes (${data.rdma_capable_nodes} nodes)` : 'No'}</td>
                </tr>
                <tr>
                    <td style="padding: 10px 8px; font-weight: 600; text-align: center;">Network Interfaces</td>
                    <td style="padding: 10px 8px; text-align: center;">${nicModel !== '-' ? nicModel : `${nicType} (${nicVendor})`}</td>
                    <td style="padding: 10px 8px; text-align: center;">${data.total_network_interfaces} total (${Math.round(data.total_network_interfaces / data.gpu_node_count)} per node)</td>
                </tr>
                ${buildNicDetailRows(data)}
                <tr>
                    <td style="padding: 10px 8px; font-weight: 600; text-align: center;">Max TP</td>
                    <td style="padding: 10px 8px; text-align: center;">-</td>
                    <td style="padding: 10px 8px; text-align: center;">${data.max_gpus_per_node}</td>
                </tr>
                <tr>
                    <td style="padding: 10px 8px; font-weight: 600; text-align: center;">TP Options</td>
                    <td style="padding: 10px 8px; text-align: center;">-</td>
                    <td style="padding: 10px 8px; text-align: center;">${data.tp_options.join(', ')}</td>
                </tr>
            </tbody>
        </table>
    `;

    // Populate storage class dropdown (with local disk detection)
    const select = document.getElementById('storage-class-select');
    if (select) {
        select.innerHTML = '<option value="">-- Select a Storage Class --</option>';
        const gpuNodeCount = data.gpu_node_count || 0;
        const gpusPerNode = data.max_gpus_per_node || 0;
        window._storageClassList = data.storage_classes || [];
        data.storage_classes.forEach(sc => {
            const option = document.createElement('option');
            option.value = sc.name;
            if (sc.is_local) {
                const gpuInfo = gpusPerNode ? ` × ${gpusPerNode} GPUs` : '';
                if (sc.gpu_nodes_covered >= gpuNodeCount && gpuNodeCount > 0) {
                    option.textContent = `${sc.name} — Local Disk (${sc.gpu_nodes_covered} nodes${gpuInfo})`;
                } else if (sc.gpu_nodes_covered > 0) {
                    option.textContent = `${sc.name} — Local Disk (${sc.gpu_nodes_covered}/${gpuNodeCount} nodes${gpuInfo})`;
                } else {
                    option.textContent = `${sc.name} — Local Disk (no nodes ready)`;
                    option.disabled = true;
                }
            } else {
                const rwx = sc.access_mode === 'ReadWriteMany' ? 'RWX' : 'RWO';
                option.textContent = `${sc.name} (${sc.provisioner}) [${rwx}]`;
            }
            option.dataset.accessMode = sc.access_mode || 'ReadWriteOnce';
            option.dataset.isLocal = sc.is_local ? '1' : '';
            option.dataset.localPath = sc.local_path || '';
            select.appendChild(option);
        });
        if (window.SelectSearch) {
            window.SelectSearch.refresh(document.getElementById('storage-class-filter'), select, 'storage classes');
        }
        if (config.storage_class) {
            select.value = config.storage_class;
            if (!select.value) config.storage_class = '';
        }
        // Trigger per-node auto-toggle for the current selection
        const selOpt = select.options[select.selectedIndex];
        if (selOpt) window.handleStorageClassChange && window.handleStorageClassChange(selOpt);
    }

    // Per-node storage toggle — enabled only when the scan found RWX-capable
    // backing for per-node PVCs (dedicated nfs-<node> classes or a shared RWX
    // class). Local/node-pinned block classes (TopoLVM etc.) don't qualify:
    // pods mount every per-node PVC, so the class must be multi-attach.
    var perNodeGroup = document.getElementById('per-node-storage-group');
    var _qs = function(el, sel) { return (el && typeof el.querySelector === 'function') ? el.querySelector(sel) : null; };
    if (perNodeGroup) {
        var nodeNfs = data.node_nfs_classes || [];
        var hasNodeNfs = nodeNfs.length > 0;
        var selectedScName = select ? select.value : '';
        var selectedSc = (window._storageClassList || []).find(function(s) { return s.name === selectedScName; });
        var selectedIsLocal = selectedSc && selectedSc.is_local;
        if (selectedIsLocal) {
            // handleStorageClassChange already ran from the auto-trigger above
        } else if (!hasNodeNfs) {
            perNodeGroup.style.opacity = '0.4';
            perNodeGroup.style.pointerEvents = 'none';
            perNodeGroup.title = 'No RWX-capable storage for per-node caching — need an nfs-<node> class or a shared RWX class (e.g. nfs-rwx); none detected';
            var _offToggle = _qs(perNodeGroup, '.vllm-toggle');
            if (_offToggle) _offToggle.classList.remove('active');
            var _offDesc = _qs(perNodeGroup, 'div[style*="color:#64748b"]');
            if (_offDesc) _offDesc.textContent = 'Requires RWX-capable storage (nfs-<node> classes or a shared RWX class such as NFS/CephFS) — none detected on this cluster.';
            if (config.per_node_storage) {
                config.per_node_storage = false;
                config.node_nfs_pvcs = [];
                saveConfig();
                if (typeof window._invalidateStagedModel === 'function') window._invalidateStagedModel();
            }
        } else {
            var _scNames = [];
            nodeNfs.forEach(function(c) {
                if (c.sc_name && _scNames.indexOf(c.sc_name) === -1) _scNames.push(c.sc_name);
            });
            var _dedicated = nodeNfs.some(function(c) { return c.kind === 'nfs-dedicated'; });
            perNodeGroup.style.opacity = '1';
            perNodeGroup.style.pointerEvents = 'auto';
            perNodeGroup.title = _dedicated
                ? 'Dedicated per-node classes matched to GPU nodes: ' + _scNames.join(', ')
                : 'Per-node PVCs on shared RWX class ' + _scNames.join(', ');
            var _desc = _qs(perNodeGroup, 'div[style*="color:#64748b"]');
            if (_desc) {
                _desc.textContent = (_dedicated
                    ? 'Each node gets its own model-cache PVC on a dedicated class (' + _scNames.join(', ') + '). '
                    : 'Each node gets its own model-cache PVC on shared RWX class ' + _scNames.join(', ') + '. ')
                    + 'The model is downloaded once per node and shared by all pods on that node.';
            }
            var _newNfs = nodeNfs.map(function(c) {
                return {suffix: c.suffix,
                        pvc_name: c.pvc_name || ('model-cache-' + c.suffix),
                        sc_name: c.sc_name || null,
                        storage_class: c.sc_name || null,
                        kind: c.kind || 'shared-rwx'};
            });
            // Invalidate only when the scan actually changed the list — a
            // cached re-render (page restore) must not wipe the verified flag.
            var _changed = JSON.stringify(config.node_nfs_pvcs || []) !== JSON.stringify(_newNfs);
            config.node_nfs_pvcs = _newNfs;
            if (_changed && typeof window._invalidateStagedModel === 'function') window._invalidateStagedModel();
        }
        if (config.per_node_storage) {
            var toggle = document.getElementById('per-node-storage-toggle');
            if (toggle) toggle.classList.add('active');
        }
    }

    // Populate max GPU dropdown
    const maxGpuSelect = document.getElementById('max-gpu-select');
    maxGpuSelect.innerHTML = `<option value="${data.total_gpus}" selected>All (${data.total_gpus} GPUs)</option>`;

    // Add powers of 2 and common GPU counts
    const gpuOptions = [];
    for (let i = 1; i < data.total_gpus; i *= 2) {
        gpuOptions.push(i);
    }
    const commonValues = [4, 8, 16, 32, 64];
    commonValues.forEach(val => {
        if (val < data.total_gpus && !gpuOptions.includes(val)) {
            gpuOptions.push(val);
        }
    });
    gpuOptions.sort((a, b) => a - b);
    gpuOptions.forEach(count => {
        const option = document.createElement('option');
        option.value = count;
        option.textContent = `${count} GPU${count > 1 ? 's' : ''}`;
        maxGpuSelect.appendChild(option);
    });

    // Initialize from config if available, otherwise default to total_gpus
    if (config.max_gpus && config.max_gpus !== data.total_gpus) {
        maxGpuSelect.value = config.max_gpus;
    } else if (!config.max_gpus) {
        // First time - initialize to total GPUs (dropdown already shows this)
        config.max_gpus = data.total_gpus;
        saveConfig();
    }

    // Save detected gateway class so optimization pipeline can use it
    if (data.gateway_class) {
        config.gateway_class = data.gateway_class;
        saveConfig();
    }

    // Add event listener for max GPU selection (replace previous to avoid duplicates)
    maxGpuSelect.onchange = (e) => {
        const newMaxGpus = parseInt(e.target.value);
        if (newMaxGpus === config.max_gpus) return;
        config.max_gpus = newMaxGpus;
        saveConfig();
        const gpuSummary = document.getElementById('config-summary-gpus');
        if (gpuSummary) gpuSummary.textContent = newMaxGpus;
        logToConsole(`✅ Maximum GPUs set to ${newMaxGpus}`, 'success');
    };

    // Display GPU usage information (hide in launcher mode)
    var _hasPresets = data.preset_max_gpus || (data.preset_nodes && data.preset_nodes.length > 0);
    const gpuUsageInfo = document.getElementById('gpu-usage-info');
    if (!_hasPresets && data.gpus_in_use == null) {
        gpuUsageInfo.textContent = 'GPU availability could not be determined. Rescan after checking cluster permissions.';
        gpuUsageInfo.style.display = 'block';
    } else if (!_hasPresets && data.gpus_in_use && data.gpus_in_use > 0) {
        gpuUsageInfo.innerHTML = `⚠️ <strong>${data.gpus_in_use} GPU${data.gpus_in_use > 1 ? 's' : ''}</strong> currently in use by other workloads. <strong>${data.gpus_available} GPU${data.gpus_available !== 1 ? 's' : ''}</strong> available.`;
        gpuUsageInfo.style.display = 'block';
    } else {
        gpuUsageInfo.style.display = 'none';
    }

    // Show max GPU selection group
    document.getElementById('max-gpu-group').style.display = 'block';

    // Populate node selection checkboxes (skip if launcher presets are active)
    var hasPresets = data.preset_max_gpus || (data.preset_nodes && data.preset_nodes.length > 0);
    if (!hasPresets && data.nodes_detail && data.nodes_detail.length > 0) {
        let nodeHtml = '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:8px;">';
        data.nodes_detail.filter(node => node.gpus > 0).forEach(node => {
            const prevSelected = config.selected_nodes && config.selected_nodes.includes(node.name);
            nodeHtml += '<label style="display:flex;align-items:center;gap:10px;padding:10px 14px;background:#f8fafc;border:2px solid ' + (prevSelected ? '#0ea5e9' : '#e2e8f0') + ';border-radius:8px;cursor:pointer;transition:border-color 0.2s;">' +
                '<input type="checkbox" class="node-select-cb" value="' + node.name + '" data-gpus="' + node.gpus + '"' + (prevSelected ? ' checked' : '') + ' style="width:18px;height:18px;accent-color:#0ea5e9;" onchange="validateNodeSelection();this.closest(\'label\').style.borderColor=this.checked?\'#0ea5e9\':\'#e2e8f0\'">' +
                '<div style="flex:1;min-width:0;">' +
                    '<div style="font-weight:600;color:#1e293b;font-size:0.95em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="' + node.name + '">' + node.name + '</div>' +
                    '<div style="font-size:0.82em;color:#64748b;">' + node.gpus + ' GPUs · ' + (node.gpu_model || 'GPU') + ' · ' + node.memory_gb + 'GB RAM</div>' +
                '</div>' +
            '</label>';
        });
        nodeHtml += '</div>';
        document.getElementById('node-select-list').innerHTML = nodeHtml;
        document.getElementById('node-select-group').style.display = 'block';

        var nodeEnabled = config.selected_nodes && config.selected_nodes.length > 0;
        document.getElementById('enable-node-select').checked = nodeEnabled;
        document.getElementById('node-select-list').style.opacity = nodeEnabled ? '1' : '0.5';
        document.querySelectorAll('.node-select-cb').forEach(function(cb) { cb.disabled = !nodeEnabled; });
        if (nodeEnabled) validateNodeSelection();
    }

    // Hide CTA, hide scanning status, show resources section
    var scanCta = document.getElementById('scan-cta');
    if (scanCta) scanCta.style.display = 'none';
    document.getElementById('scanning-status').style.display = 'none';
    document.getElementById('cluster-resources').style.display = 'block';

    // Show re-scan button (title carries the scan timestamp when known)
    var rescanBtn = document.getElementById('rescan-cluster-btn');
    rescanBtn.style.display = 'inline-block';
    if (data.scanned_at) rescanBtn.title = 'Last scanned: ' + new Date(data.scanned_at).toLocaleString();

    // Enable Continue to Model button
    const nextStep2Btn = document.getElementById('next-step2');
    nextStep2Btn.disabled = false;
    nextStep2Btn.textContent = 'Continue to Model →';
    nextStep2Btn.style.opacity = '1';

    // Store in config
    config.cluster_resources = data;
    if (typeof updateBlisBlockVisibility === 'function') updateBlisBlockVisibility();
    saveConfig();

    // Re-apply single test visibility after scan rebuilds the UI
    if (typeof updateSingleTestVisibility === 'function') updateSingleTestVisibility();
};

socket.on('cluster_scan_result', function(data) {
    window.renderClusterResources(data, { live: true });
});

socket.on('test_plan_result', function(data) {
    if (data.can_proceed) {
        // Display simplified test plan summary
        const reportHtml = `
            <div style="background: #ffffff; border: 2px solid #e5e7eb; border-radius: 8px; padding: 20px; font-family: system-ui, -apple-system, sans-serif;">
                <div style="font-size: 1.1em; font-weight: bold; margin-bottom: 16px; color: #111827; border-bottom: 2px solid #e5e7eb; padding-bottom: 8px;">
                    🧪 Test Plan Summary
                </div>

                <div style="margin-bottom: 16px;">
                    <div style="font-weight: 600; margin-bottom: 8px; color: #374151;">📊 Overview</div>
                    <div style="font-size: 0.9em; color: #6b7280; margin-bottom: 8px;">
                        • Total tests planned: ${data.tests.length}<br>
                        • Model: ${data.model_name}<br>
                        • GPUs available: ${data.max_gpus_to_use}<br>
                        • Optimization goal: ${data.optimization_goal}
                    </div>
                </div>

                <!-- Validation Status -->
                <div style="background: #fef3c7; border: 1px solid #f59e0b; padding: 12px; border-radius: 6px;">
                    <strong style="color: #92400e;">⏳ Preparing deployment templates...</strong>
                    <div style="margin-top: 4px; font-size: 0.9em; color: #78350f;">
                        Please wait while configurations are being saved.
                    </div>
                </div>

                <div style="margin-top: 12px; font-size: 0.85em; color: #6b7280;">
                    📋 View detailed test plan and VRAM calculations in the console below.
                </div>
            </div>
        `;

        var rvEl = document.getElementById('resource-validation');
        if (rvEl) rvEl.innerHTML = '';

        // Store test plan in config
        config.test_plan = data;
        saveConfig();

    } else {
        // Show error
        logToConsole('❌ ' + data.error_message, 'error');

        var rvEl2 = document.getElementById('resource-validation');
        if (rvEl2) rvEl2.innerHTML = `
            <div style="background: #fee2e2; border: 1px solid #dc2626; padding: 12px; border-radius: 6px;">
                <pre style="margin: 0; white-space: pre-wrap; font-family: monospace; font-size: 0.9em;">${data.error_message}</pre>
            </div>
        `;
    }
});

// New handler for when test plan is fully ready
socket.on('test_plan_ready', function(data) {
    if (data.ready) {
        // Enable the Start Optimization button
        const startButton = document.getElementById('start-optimization');
        if (startButton) {
            startButton.disabled = false;
            startButton.textContent = '🚀 Start Optimization';
            startButton.style.opacity = '1';
        }

        if (!config.test_plan || !config.test_plan.tests) return;

        // Update the validation status in the UI
        const reportHtml = `
            <div style="background: #ffffff; border: 2px solid #e5e7eb; border-radius: 8px; padding: 20px; font-family: system-ui, -apple-system, sans-serif;">
                <div style="font-size: 1.1em; font-weight: bold; margin-bottom: 16px; color: #111827; border-bottom: 2px solid #e5e7eb; padding-bottom: 8px;">
                    🧪 Test Plan Summary
                </div>

                <div style="margin-bottom: 16px;">
                    <div style="font-weight: 600; margin-bottom: 8px; color: #374151;">📊 Overview</div>
                    <div style="font-size: 0.9em; color: #6b7280; margin-bottom: 8px;">
                        • Total tests planned: ${config.test_plan.tests.length}<br>
                        • Model: ${config.test_plan.model_name}<br>
                        • GPUs available: ${config.test_plan.max_gpus_to_use}<br>
                        • Optimization goal: ${config.test_plan.optimization_goal}
                    </div>
                </div>

                <!-- Ready Status -->
                <div style="background: #d1fae5; border: 1px solid #059669; padding: 12px; border-radius: 6px;">
                    <strong style="color: #065f46;">✅ Ready to Start</strong>
                    <div style="margin-top: 4px; font-size: 0.9em; color: #047857;">
                        All ${config.test_plan.tests.length} test configurations have been prepared and saved.
                    </div>
                </div>

                <div style="margin-top: 12px; font-size: 0.85em; color: #6b7280;">
                    📋 View detailed test plan and VRAM calculations in the console below.
                </div>
            </div>
        `;

    }
});

socket.on('pvc_list_result', function(data) {
    const select = document.getElementById('existing-pvc-select');

    if (data.success && data.pvcs && data.pvcs.length > 0) {
        // Server already logged the PVC list, just populate dropdown

        // Populate dropdown
        select.innerHTML = '<option value="">-- Select a PVC --</option>';
        data.pvcs.forEach(pvc => {
            const option = document.createElement('option');
            option.value = pvc.name;

            // Show PVC name, size, and storage class
            let label = pvc.name;
            if (pvc.size) {
                label += ` (${pvc.size})`;
            }
            if (pvc.storage_class) {
                label += ` - ${pvc.storage_class}`;
            }

            option.textContent = label;
            select.appendChild(option);
        });

        // Restore selected PVC if available
        if (config.existing_pvc_name) {
            select.value = config.existing_pvc_name;
        }
        if (window.SelectSearch) {
            window.SelectSearch.refresh(document.getElementById('existing-pvc-filter'), select, 'PVCs');
        }
    } else {
        logToConsole('⚠️  No PVCs found in namespace', 'warning');
        select.innerHTML = '<option value="">-- No PVCs found --</option>';
        if (window.SelectSearch) window.SelectSearch.hide(document.getElementById('existing-pvc-filter'));
    }
});

var _storageSetupInProgress = false;

// One renderer for the structured failure fields — used by the
// storage_setup_result and storage_download_complete handlers.
function _logFailureDetails(data) {
    if (!data) return;
    if (data.jobs && data.jobs.length) logToConsole('   Job(s): ' + data.jobs.join(', '), 'error');
    if (data.pvcs && data.pvcs.length) logToConsole('   PVC(s): ' + data.pvcs.join(', '), 'error');
    if (data.mode) logToConsole('   Storage mode: ' + data.mode, 'error');
}

socket.on('storage_setup_result', function(data) {
    if (data.success) {
        if (data.per_node) {
            logToConsole(`✅ Per-node storage: ${data.pvc_name} PVCs (${data.storage_class})`, 'success');
            logToConsole(`   Model: ${data.model}`, 'info');
            logToConsole(`   Download Job: ${data.job_name}`, 'info');
            _storageSetupInProgress = true;
        } else if (data.existing) {
            logToConsole('✅ Storage setup complete!', 'success');
            logToConsole(`   PVC: ${data.pvc_name} (${data.storage_class})`, 'info');
            logToConsole(`   Model: ${data.model}`, 'info');
            logToConsole('✅ Model already available in PVC', 'success');
            logToConsole('\n🚀 Proceeding to test execution...', 'info');
            _storageSetupInProgress = false;
        } else {
            logToConsole('✅ Storage setup complete!', 'success');
            logToConsole(`   PVC: ${data.pvc_name} (${data.pvc_size}Gi, ${data.storage_class})`, 'info');
            logToConsole(`   Model: ${data.model}`, 'info');
            logToConsole(`   Download Job: ${data.job_name}`, 'info');
            _storageSetupInProgress = true;
        }

        // Store PVC info in config
        config.pvc_name = data.pvc_name;
        config.download_job = data.job_name;
        saveConfig();
    } else {
        logToConsole(`❌ Storage setup failed: ${data.error}`, 'error');
        _logFailureDetails(data);
        _storageSetupInProgress = false;
        var startBtn = document.getElementById('start-optimization');
        if (startBtn) { startBtn.disabled = false; startBtn.title = ''; }
    }
});

socket.on('storage_download_complete', function(data) {
    // Capture BEFORE resetting: auto_start=false payloads originate from both
    // selection-time staging (recovery = re-pick) and Start-initiated setup
    // staging (recovery = press Start again). The flag distinguishes them.
    var wasStorageSetup = _storageSetupInProgress || !!(data && data.storage_setup);
    _storageSetupInProgress = false;
    var startBtn = document.getElementById('start-optimization');
    if (startBtn) {
        startBtn.disabled = false;
        startBtn.title = '';
    }
    if (data && data.success === false) {
        // WHY: the pod failed — the download jobs never completed, so no
        // model is staged. Start is re-enabled; fix the reported cause and
        // press Start again (storage setup re-stages from scratch).
        if (typeof logToConsole === 'function') {
            var why = data.reason ? ' (' + data.reason + ')' : '';
            // auto_start=false means two different flows: selection-time
            // staging (recovery = re-pick) and Start-initiated storage-setup
            // staging (recovery = press Start again — the setup re-stages).
            var retryHint = (data.auto_start === false && !wasStorageSetup)
                ? 'Re-pick the model and press the download button to retry.'
                : 'Press Start to retry.';
            logToConsole('❌ Model download failed' + why + ' — see the job logs above for the cause. ' + retryHint, 'error');
        }
        // Selection-time failures (auto_start=false, not storage-setup) are
        // also delivered to model-cache as model_download_result{success:false},
        // which owns the wizard recovery (unlock, stale-record drop, WHY-once
        // via _resetForFailure). Only storage-setup / auto_start=true flows
        // render Job(s)/PVC(s)/Storage mode here — otherwise they'd print twice.
        if (!(data.auto_start === false && !wasStorageSetup)) {
            _logFailureDetails(data);
        }
    }
});

document.getElementById('save-console').addEventListener('click', saveConsoleToFile);
document.getElementById('clear-console').addEventListener('click', clearConsole);

// Reset button - clear database and all settings
document.getElementById('reset-indicator').addEventListener('click', () => {
    if (isOptimizationRunning()) {
        document.getElementById('running-modal').classList.add('active');
        return;
    }
    document.getElementById('reset-modal').classList.add('active');
});

// Reset modal - Cancel button
document.getElementById('reset-cancel').addEventListener('click', () => {
    document.getElementById('reset-modal').classList.remove('active');
});

// Reset modal - Confirm button
document.getElementById('reset-confirm').addEventListener('click', () => {
    // Hide modal
    document.getElementById('reset-modal').classList.remove('active');

    // Execute reset
    logToConsole('\n═══════════════════════════════════════', 'info');
    logToConsole('🔄 Resetting Database and Settings', 'warning');
    logToConsole('═══════════════════════════════════════', 'info');

    socket.emit('reset_database', {});
});

// Close modal when clicking outside
document.getElementById('reset-modal').addEventListener('click', (e) => {
    if (e.target.id === 'reset-modal') {
        document.getElementById('reset-modal').classList.remove('active');
    }
});

// Download button — show choice modal
document.getElementById('download-indicator').addEventListener('click', () => {
    document.getElementById('download-choice-modal').classList.add('active');
});

function _startDbDownload() {
    document.getElementById('download-choice-modal').classList.remove('active');
    logToConsole('\n💾 Compressing database for download...', 'info');
    var modal = document.getElementById('compress-modal');
    var bar = document.getElementById('compress-bar');
    var pctEl = document.getElementById('compress-percent');
    var statusEl = document.getElementById('compress-status');
    var sizeEl = document.getElementById('compress-size-info');
    bar.style.width = '0%'; pctEl.textContent = '0%';
    statusEl.textContent = 'Compressing...'; sizeEl.textContent = '';
    modal.classList.add('active');
    socket.emit('compress_database');
}

function _startArtifactsDownload() {
    document.getElementById('download-choice-modal').classList.remove('active');
    logToConsole('\n📦 Compressing raw test data for download...', 'info');
    var modal = document.getElementById('compress-modal');
    var bar = document.getElementById('compress-bar');
    var pctEl = document.getElementById('compress-percent');
    var statusEl = document.getElementById('compress-status');
    var sizeEl = document.getElementById('compress-size-info');
    bar.style.width = '0%'; pctEl.textContent = '0%';
    statusEl.textContent = 'Compressing raw data...'; sizeEl.textContent = '';
    modal.classList.add('active');
    socket.emit('compress_raw_data');
}

var _downloadEverythingPending = false;
function _startEverythingDownload() {
    document.getElementById('download-choice-modal').classList.remove('active');
    _downloadEverythingPending = true;
    _startDbDownload();
}

function _showDatasetCmd() {
    document.getElementById('download-choice-modal').classList.remove('active');
    var showError = function (msg) { alert(msg || 'No run config found'); };
    fetch('/api/runs')
        .then(function (r) { return r.json(); })
        .then(function (runs) {
            if (!runs || !runs.length) { showError('No runs found'); return; }
            // /api/runs no longer ships config_json — fetch the latest run's
            // full UI config (the authoritative snapshot) instead
            return fetch('/api/runs/' + runs[0].id + '/config')
                .then(function (res) {
                    if (!res.ok) throw new Error('HTTP ' + res.status);
                    return res.json();
                })
                .then(function (payload) {
                    var cfg = payload && (payload.config || payload);
                    if (!cfg || typeof cfg !== 'object' || !Object.keys(cfg).length) {
                        showError(); return;
                    }
                    _renderDatasetCmd(cfg);
                });
        })
        .catch(function (err) {
            console.warn('dataset cmd failed:', err);
            showError('Could not build the dataset command: ' + err.message);
        });
}

function _renderDatasetCmd(cfg) {
    var isl = cfg.isl || 2000;
    var osl = cfg.osl || 100;
    var model = cfg.model_name || cfg.model || 'unknown';
    var turns = cfg.turns || 1;
    var seedConfig = {
        model: model, isl: isl, osl: osl,
        isl_stdev: cfg.isl_stdev || null,
        osl_stdev: cfg.osl_stdev || null,
        turns: turns,
        use_corpus: cfg.use_corpus || false,
        hit_pct: cfg.prefix_cache_hit_pct || 0,
        prefix_cache_mode: cfg.prefix_cache_mode || 'identical',
        prefix_cache_groups: cfg.prefix_cache_groups || 5,
        prefix_tokens: cfg.prefix_tokens || 0,
        prefix_count: cfg.prefix_count || 1,
        structured_prefix: cfg.structured_prefix || false,
    };
    var firstPrompt = cfg.first_prompt_tokens || 0;
    if (firstPrompt > 0) {
        seedConfig.first_prompt_tokens = firstPrompt;
        if (cfg.first_prompt_tokens_stdev > 0) seedConfig.first_prompt_tokens_stdev = cfg.first_prompt_tokens_stdev;
        if (cfg.first_prompt_tokens_min > 0) seedConfig.first_prompt_tokens_min = cfg.first_prompt_tokens_min;
        if (cfg.first_prompt_tokens_max > 0) seedConfig.first_prompt_tokens_max = cfg.first_prompt_tokens_max;
    }
    // Remove null/zero values for compactness
    Object.keys(seedConfig).forEach(function (k) {
        if (seedConfig[k] === null || seedConfig[k] === 0 || seedConfig[k] === false) delete seedConfig[k];
    });
    var seedB64 = btoa(JSON.stringify(seedConfig));
    var cmd = '# Workload Seed\n';
    cmd += '# Paste into "Import from Seed" on any ServeIt Studio instance,\n';
    cmd += '# or use directly with the CLI to generate the dataset:\n\n';
    cmd += (turns > 1 ? 'generate_turn_dataset \\\n' : 'generate_dataset \\\n');
    cmd += '  --reproduce ' + seedB64 + ' \\\n';
    cmd += '  --output <dataset.jsonl>';
    document.getElementById('dataset-cmd-text').textContent = cmd;
    document.getElementById('dataset-cmd-modal').classList.add('active');
}

document.getElementById('dl-database-btn').addEventListener('click', _startDbDownload);
document.getElementById('dl-artifacts-btn').addEventListener('click', _startArtifactsDownload);
document.getElementById('dl-everything-btn').addEventListener('click', _startEverythingDownload);
document.getElementById('dl-dataset-cmd-btn').addEventListener('click', _showDatasetCmd);

socket.on('compression_progress', function(data) {
    var bar = document.getElementById('compress-bar');
    var pctEl = document.getElementById('compress-percent');
    var statusEl = document.getElementById('compress-status');
    var sizeEl = document.getElementById('compress-size-info');

    bar.style.width = data.percent + '%';
    pctEl.textContent = data.percent + '%';
    if (data.status) statusEl.textContent = data.status;
    if (data.original_size) {
        var mb = (data.original_size / (1024 * 1024)).toFixed(1);
        sizeEl.textContent = 'Original size: ' + mb + ' MB';
    }
});

socket.on('compression_complete', function(data) {
    var bar = document.getElementById('compress-bar');
    var pctEl = document.getElementById('compress-percent');
    var statusEl = document.getElementById('compress-status');
    var sizeEl = document.getElementById('compress-size-info');

    bar.style.width = '100%';
    pctEl.textContent = '100%';
    statusEl.textContent = 'Downloading...';

    var origMb = (data.original_size / (1024 * 1024)).toFixed(1);
    var compMb = (data.compressed_size / (1024 * 1024)).toFixed(1);
    sizeEl.textContent = origMb + ' MB -> ' + compMb + ' MB (' + data.ratio + '% smaller)';
    logToConsole('   Compressed: ' + origMb + ' MB -> ' + compMb + ' MB (' + data.ratio + '% reduction)', 'info');

    var a = document.createElement('a');
    a.href = (window.SERVEIT_BASE_PATH || '') + '/api/download_database';
    a.download = '';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);

    logToConsole('   Database download started', 'success');
    if (_downloadEverythingPending) {
        _downloadEverythingPending = false;
        setTimeout(function() { _startArtifactsDownload(); }, 2000);
    } else {
        setTimeout(function() {
            document.getElementById('compress-modal').classList.remove('active');
        }, 1000);
    }
});

socket.on('compression_error', function(data) {
    logToConsole('   Compression failed: ' + data.error, 'error');
    document.getElementById('compress-modal').classList.remove('active');
});

// (Artifacts download is now handled via the download choice modal)

socket.on('raw_compression_progress', function(data) {
    var bar = document.getElementById('compress-bar');
    var pctEl = document.getElementById('compress-percent');
    var statusEl = document.getElementById('compress-status');
    var sizeEl = document.getElementById('compress-size-info');

    bar.style.width = data.percent + '%';
    pctEl.textContent = data.percent + '%';
    if (data.status) statusEl.textContent = data.status;
    if (data.original_size) {
        var mb = (data.original_size / (1024 * 1024)).toFixed(1);
        sizeEl.textContent = 'Total raw data: ' + mb + ' MB';
    }
});

socket.on('raw_compression_complete', function(data) {
    var bar = document.getElementById('compress-bar');
    var pctEl = document.getElementById('compress-percent');
    var statusEl = document.getElementById('compress-status');
    var sizeEl = document.getElementById('compress-size-info');

    bar.style.width = '100%';
    pctEl.textContent = '100%';
    statusEl.textContent = 'Downloading...';

    var origMb = (data.original_size / (1024 * 1024)).toFixed(1);
    var compMb = (data.compressed_size / (1024 * 1024)).toFixed(1);
    sizeEl.textContent = origMb + ' MB -> ' + compMb + ' MB (' + data.ratio + '% smaller)';
    logToConsole('   Compressed: ' + origMb + ' MB -> ' + compMb + ' MB (' + data.ratio + '% reduction)', 'info');

    var a = document.createElement('a');
    a.href = (window.SERVEIT_BASE_PATH || '') + '/api/download_raw_data';
    a.download = '';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);

    logToConsole('   Raw data download started', 'success');
    setTimeout(function() {
        document.getElementById('compress-modal').classList.remove('active');
    }, 1000);
});

socket.on('raw_compression_error', function(data) {
    logToConsole('   Raw data compression failed: ' + data.error, 'error');
    document.getElementById('compress-modal').classList.remove('active');
});

// Upload database button
document.getElementById('upload-indicator').addEventListener('click', () => {
    document.getElementById('upload-db-input').click();
});

document.getElementById('upload-db-input').addEventListener('change', (e) => {
    const file = e.target.files[0];
    if (!file) return;
    e.target.value = '';

    logToConsole(`\n📤 Uploading database: ${file.name} (${(file.size / 1024).toFixed(1)} KB)...`, 'info');

    const formData = new FormData();
    formData.append('database', file);

    fetch('/api/upload_database', {
        method: 'POST',
        body: formData,
    })
    .then(res => res.json())
    .then(data => {
        if (data.success) {
            logToConsole(`✅ Imported ${data.imported_runs} run(s) with ${data.imported_tests} test(s) from "${file.name}"`, 'success');
            if (data.skipped_runs > 0) {
                logToConsole(`   ⚠️  Skipped ${data.skipped_runs} run(s) that already exist`, 'warning');
            }
            logToConsole('   Open "Resume Testing" to see imported runs', 'info');
            loadRunList();
        } else {
            logToConsole(`❌ Upload failed: ${data.error}`, 'error');
        }
    })
    .catch(err => {
        logToConsole(`❌ Upload failed: ${err.message}`, 'error');
    });
});

// Handle reset database response
socket.on('reset_complete', (data) => {
    if (data.success) {
        logToConsole('✅ Database reset complete', 'success');
        logToConsole('🔄 Reloading page...', 'info');

        // Clear localStorage
        localStorage.clear();

        // Reload page after short delay
        setTimeout(() => {
            window.location.reload();
        }, 1000);
    } else {
        logToConsole(`❌ Reset failed: ${data.error}`, 'error');
    }
});

// Handle server-side errors (e.g., validation failures)
socket.on('error', (data) => {
    // Show error message
    if (data.message) {
        logToConsole(`❌ ${data.message}`, 'error');
    }

    // Reset button states if optimization didn't start
    const startBtn = document.getElementById('start-optimization');
    const stopBtn = document.getElementById('stop-optimization');
    if (startBtn && stopBtn) {
        startBtn.style.display = 'block';
        stopBtn.style.display = 'none';
    }
});

// --- Report / Charts Overlay ---
document.getElementById('report-indicator').addEventListener('click', () => {
    const overlay = document.getElementById('charts-overlay');
    overlay.classList.add('active');
    // Load run list
    loadRunList();
});

document.getElementById('charts-close').addEventListener('click', () => {
    document.getElementById('charts-overlay').classList.remove('active');
});

// Close on Escape key
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        document.getElementById('charts-overlay').classList.remove('active');
        document.getElementById('resume-overlay').classList.remove('active');
    }
});

// --- Resume Testing Overlay ---
document.getElementById('resume-indicator').addEventListener('click', () => {
    document.getElementById('resume-overlay').classList.add('active');
    loadResumeRuns();
});

document.getElementById('resume-close').addEventListener('click', () => {
    document.getElementById('resume-overlay').classList.remove('active');
});

// Close resume overlay when clicking outside the container
document.getElementById('resume-overlay').addEventListener('click', (e) => {
    if (e.target.id === 'resume-overlay') {
        document.getElementById('resume-overlay').classList.remove('active');
    }
});
