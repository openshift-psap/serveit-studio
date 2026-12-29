// resume.js — Resume Testing overlay, run management

function loadResumeRuns() {
    const content = document.getElementById('resume-table-content');
    content.innerHTML = '<div class="resume-empty">Loading runs...</div>';

    fetch('/api/runs_for_resume')
        .then(r => r.json())
        .then(runs => {
            if (!runs.length) {
                content.innerHTML = '<div class="resume-empty">No optimization runs found in database.</div>';
                return;
            }

            let html = '';
            // Bulk-selection action bar (hidden until something is checked)
            html += '<div id="bulk-run-bar" style="display:none;align-items:center;gap:12px;padding:10px 14px;margin-bottom:10px;background:#fef2f2;border:1px solid #fecaca;border-radius:8px;">';
            html += '<span id="bulk-run-count" style="font-weight:700;color:#991b1b;font-size:0.92em;">0 selected</span>';
            html += '<button id="bulk-delete-btn" style="padding:6px 14px;background:#dc2626;color:white;border:none;border-radius:6px;cursor:pointer;font-weight:600;font-size:0.88em;">🗑 Delete Selected</button>';
            html += '<button id="bulk-clear-btn" style="padding:6px 14px;background:white;color:#475569;border:1px solid #d1d5db;border-radius:6px;cursor:pointer;font-size:0.88em;">Clear</button>';
            html += '</div>';

            let html2 = '<table class="resume-table"><thead><tr>';
            html2 += '<th style="width:28px;"><input type="checkbox" id="select-all-runs" title="Select all non-running runs" style="cursor:pointer;"></th>';
            html2 += '<th>ID</th><th>Date</th><th>Description</th><th>Type</th><th>Model</th>';
            html2 += '<th>Workload</th><th>GPUs</th><th>Status</th><th>Progress</th><th>Actions</th>';
            html2 += '</tr></thead><tbody>';
            html = html + html2;

            runs.forEach(run => {
                const date = new Date(run.created_at).toLocaleDateString('en-US', {
                    month: 'short', day: 'numeric', year: 'numeric',
                    hour: '2-digit', minute: '2-digit'
                });

                // Test type — the current catalog (Full Coverage / BLIS Simulation /
                // Generate Configs / Single Test / Soak Test); legacy goals fall back.
                const _typeNames = (typeof window !== 'undefined' && window.GOAL_NAMES) || {};
                const _goalNorm = (run.goal || '').toLowerCase();
                const _isBlis = run.use_blis === 1 || run.use_blis === true || run.use_blis === '1' || run.use_blis === 'true';
                const _isAsym = run.asym_tp === 1 || run.asym_tp === true || run.asym_tp === '1' || run.asym_tp === 'true';
                const typeLabel = _isBlis ? 'BLIS Simulation' : (_typeNames[_goalNorm] || (run.goal ? String(run.goal).replace(/_/g, ' ') : 'Unknown'));
                let goalClass = (_goalNorm === 'ttft' || _goalNorm === 'pd_only') ? 'ttft' : 'throughput';

                const statusClass = escapeHtml(run.status || 'running');
                const completed = run.completed_tests || 0;
                const lastStep = run.last_step || 0;
                const completedSteps = run.completed_steps || [];

                // Build step progress label
                // Steps: 2=Decode TP, 3=Prefill TP, 7=PD Splits, 8=Validation, 9=Calibration
                const stepNames = {2: 'Decode TP', 3: 'Prefill TP', 7: 'PD/EP Tests', 8: 'Validation', 9: 'Calibration'};
                const allSteps = [2, 3, 7, 8, 9];
                let progressLabel = '';
                if (completed === 0) {
                    progressLabel = 'Not started';
                } else {
                    const doneSteps = allSteps.filter(s => completedSteps.includes(s));
                    const currentStepName = stepNames[lastStep] || `Step ${lastStep}`;
                    progressLabel = `${currentStepName} (${completed} tests)`;
                    if (run.status === 'stopped') progressLabel += ' Stopped';
                    if (run.status === 'interrupted') progressLabel += ' Interrupted';
                }

                // Determine if resumable
                const canResume = run.status !== 'completed' &&
                                  (run.status === 'stopped' || run.status === 'interrupted' ||
                                   run.status === 'failed' || run.status === 'running' ||
                                   completed > 0);

                // Truncate model name for display
                const modelShort = (run.model || '').split('/').pop() || run.model || '-';

                // Workload info
                let workload = '-';
                if (run.isl && run.osl) {
                    workload = `ISL=${run.isl}`;
                    if (run.isl_stdev) workload += `±${run.isl_stdev}`;
                    workload += ` OSL=${run.osl}`;
                    if (run.osl_stdev) workload += `±${run.osl_stdev}`;
                    if (run.turns && run.turns > 1) workload += ` ${run.turns}T`;
                    workload += ` × ${run.num_users || '?'} users`;
                }

                // GPUs
                const gpus = run.max_gpus ? `${run.max_gpus}` : '-';

                html += '<tr>';
                const canSelect = run.status !== 'running';
                html += `<td>${canSelect
                    ? `<input type="checkbox" class="run-select" data-run-id="${run.id}" style="cursor:pointer;">`
                    : '<input type="checkbox" disabled title="Running runs cannot be deleted" style="opacity:0.35;">'}</td>`;
                html += `<td style="font-weight: 700; color: #7c3aed;">#${run.id}</td>`;
                html += `<td style="white-space: nowrap;">${date}</td>`;
                const notesEsc = escapeHtml(run.notes || '');
                html += `<td style="font-size:0.85em;color:#475569;min-width:180px;">`;
                html += `<span class="run-notes-text" data-run-id="${run.id}" style="vertical-align:middle;" title="${notesEsc}">${notesEsc || '<span style="color:#cbd5e1;">—</span>'}</span>`;
                html += ` <span class="run-notes-edit" data-run-id="${run.id}" style="cursor:pointer;color:#94a3b8;font-size:1.1em;vertical-align:middle;" title="Edit description">&#9998;</span>`;
                html += `</td>`;
                html += `<td><span class="resume-goal-badge ${goalClass}">${escapeHtml(typeLabel)}</span>${_isAsym ? ' <span class="resume-goal-badge asym" title="Asymmetric tensor parallelism enabled in the P/D search">asym TP</span>' : ''}</td>`;
                html += `<td style="max-width: 200px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${escapeHtml(run.model || '')}">${escapeHtml(modelShort)}</td>`;
                html += `<td style="white-space: nowrap; font-size: 0.85em; color: #475569;">${escapeHtml(workload)}</td>`;
                html += `<td style="text-align: center; font-weight: 600;">${escapeHtml(gpus)}</td>`;
                html += `<td><span class="resume-status ${statusClass}">${escapeHtml(run.status || 'unknown')}</span></td>`;
                html += `<td style="white-space: nowrap;" title="${escapeHtml(completedSteps.map(s => stepNames[s] || s).join(', '))}">${escapeHtml(progressLabel)}</td>`;
                html += `<td style="white-space: nowrap;">`;
                if (canResume) {
                    html += `<button class="resume-btn" data-run-id="${run.id}" data-run-name="${escapeHtml(run.run_name || '')}" title="Resume from last completed test">▶ Resume</button> `;
                } else if (run.status === 'completed') {
                    html += `<span style="color: #059669; font-weight: 600; font-size: 0.85em;">✓ Done</span> `;
                }
                html += `<button class="restart-run-btn" data-run-id="${run.id}" data-run-name="${escapeHtml(run.run_name || '')}" title="Restart run #${run.id} from beginning" style="font-size:0.85em;padding:2px 8px;background:none;border:1px solid #d1d5db;border-radius:4px;cursor:pointer;">🔄 Rerun</button> `;
                html += `<button class="apply-settings-btn" data-run-id="${run.id}" title="Apply settings from run #${run.id} to the UI without starting" style="font-size:0.85em;padding:2px 8px;background:#f0fdf4;color:#16a34a;border:1px solid #bbf7d0;border-radius:4px;cursor:pointer;">⚙️ Apply Settings</button> `;
                html += `<button class="recreate-storage-btn" data-run-id="${run.id}" title="Recreate PVCs and download model" style="font-size:0.8em;padding:2px 8px;background:#f0f9ff;color:#0284c7;border:1px solid #bae6fd;border-radius:4px;cursor:pointer;">💾 Storage</button> `;
                html += `<button class="delete-run-btn" data-run-id="${run.id}" title="Delete run #${run.id}" style="font-size:0.85em;padding:2px 6px;background:none;border:1px solid #fecaca;border-radius:4px;cursor:pointer;color:#dc2626;">🗑</button>`;
                html += `</td>`;
                html += '</tr>';
            });

            html += '</tbody></table>';
            content.innerHTML = html;

            // Attach click handlers to resume buttons
            content.querySelectorAll('.resume-btn').forEach(btn => {
                btn.addEventListener('click', () => {
                    const runId = btn.dataset.runId;
                    const runName = btn.dataset.runName;
                    resumeRun(parseInt(runId), runName);
                });
            });

            // Attach click handlers to restart buttons
            content.querySelectorAll('.restart-run-btn').forEach(btn => {
                btn.addEventListener('click', () => {
                    const runId = parseInt(btn.dataset.runId);
                    const runName = btn.dataset.runName;
                    document.getElementById('restart-run-id').textContent = runId;
                    const modal = document.getElementById('restart-run-modal');
                    modal.classList.add('active');

                    const confirmBtn = document.getElementById('restart-run-confirm');
                    const cancelBtn = document.getElementById('restart-run-cancel');
                    const cleanup = () => {
                        modal.classList.remove('active');
                        confirmBtn.replaceWith(confirmBtn.cloneNode(true));
                        cancelBtn.replaceWith(cancelBtn.cloneNode(true));
                    };

                    cancelBtn.addEventListener('click', cleanup, { once: true });
                    confirmBtn.addEventListener('click', () => {
                        cleanup();
                        fetch(`/api/restart_run/${runId}`, { method: 'POST' })
                            .then(res => res.json())
                            .then(data => {
                                if (data.success) {
                                    logToConsole(`Cleared ${data.deleted_tests} tests from run #${runId} — restarting from beginning`, 'success');
                                    resumeRun(runId, runName);
                                } else {
                                    logToConsole(`Failed to restart run #${runId}: ${data.error}`, 'error');
                                }
                            })
                            .catch(err => logToConsole(`Failed to restart run #${runId}: ${err.message}`, 'error'));
                    }, { once: true });
                });
            });

            // Attach click handlers to Apply Settings buttons
            content.querySelectorAll('.apply-settings-btn').forEach(btn => {
                btn.addEventListener('click', () => {
                    const runId = parseInt(btn.dataset.runId);
                    applyRunSettings(runId, btn);
                });
            });

            // ── Bulk selection ──
            const bulkBar = content.querySelector('#bulk-run-bar');
            const bulkCount = content.querySelector('#bulk-run-count');
            const bulkDeleteBtn = content.querySelector('#bulk-delete-btn');
            const bulkClearBtn = content.querySelector('#bulk-clear-btn');
            const selectAll = content.querySelector('#select-all-runs');
            const runCheckboxes = () => Array.from(content.querySelectorAll('.run-select'));

            function refreshBulkBar() {
                const n = runCheckboxes().filter(cb => cb.checked).length;
                bulkCount.textContent = n + ' selected';
                bulkDeleteBtn.textContent = n > 0 ? `🗑 Delete Selected (${n})` : '🗑 Delete Selected';
                bulkBar.style.display = n > 0 ? 'flex' : 'none';
                const all = runCheckboxes();
                selectAll.checked = all.length > 0 && all.every(cb => cb.checked);
                selectAll.indeterminate = n > 0 && !selectAll.checked;
            }

            runCheckboxes().forEach(cb => cb.addEventListener('change', refreshBulkBar));
            selectAll.addEventListener('change', () => {
                runCheckboxes().forEach(cb => { cb.checked = selectAll.checked; });
                refreshBulkBar();
            });
            bulkClearBtn.addEventListener('click', () => {
                runCheckboxes().forEach(cb => { cb.checked = false; });
                refreshBulkBar();
            });

            bulkDeleteBtn.addEventListener('click', () => {
                const ids = runCheckboxes().filter(cb => cb.checked)
                    .map(cb => parseInt(cb.dataset.runId));
                if (!ids.length) return;

                // reuse the delete confirmation modal with a bulk message
                const modal = document.getElementById('delete-run-modal');
                const idSpan = document.getElementById('delete-run-id');
                const oldLabel = idSpan.textContent;
                idSpan.textContent = '';
                const headerH3 = modal.querySelector('.modal-header-text h3');
                const oldH3 = headerH3.innerHTML;
                headerH3.innerHTML = `Delete ${ids.length} runs?`;
                modal.classList.add('active');

                const confirmBtn = document.getElementById('delete-run-confirm');
                const cancelBtn = document.getElementById('delete-run-cancel');
                const cleanup = () => {
                    modal.classList.remove('active');
                    headerH3.innerHTML = oldH3;
                    idSpan.textContent = oldLabel;
                    confirmBtn.replaceWith(confirmBtn.cloneNode(true));
                    cancelBtn.replaceWith(cancelBtn.cloneNode(true));
                };
                cancelBtn.addEventListener('click', cleanup, { once: true });
                confirmBtn.addEventListener('click', () => {
                    cleanup();
                    bulkDeleteBtn.disabled = true;
                    bulkDeleteBtn.textContent = '⏳ Deleting…';
                    fetch('/api/delete_runs_bulk', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ run_ids: ids })
                    })
                        .then(res => res.json())
                        .then(data => {
                            bulkDeleteBtn.disabled = false;
                            if (data.success) {
                                logToConsole(`Deleted ${data.deleted_runs} runs (${data.deleted_tests} tests removed)` +
                                    (data.failed_runs ? ` — ${data.failed_runs} refused (running/not found)` : ''), 'success');
                                data.results.filter(r => !r.success)
                                    .forEach(r => logToConsole(`  Run #${r.id}: ${r.error}`, 'warning'));
                                loadResumeRuns();
                            } else {
                                logToConsole(`Bulk delete failed: ${data.error}`, 'error');
                                refreshBulkBar();
                            }
                        })
                        .catch(err => {
                            bulkDeleteBtn.disabled = false;
                            logToConsole(`Bulk delete failed: ${err.message}`, 'error');
                            refreshBulkBar();
                        });
                }, { once: true });
            });

            // Attach click handlers to delete buttons
            content.querySelectorAll('.delete-run-btn').forEach(btn => {
                btn.addEventListener('click', () => {
                    const runId = parseInt(btn.dataset.runId);
                    document.getElementById('delete-run-id').textContent = runId;
                    const modal = document.getElementById('delete-run-modal');
                    modal.classList.add('active');

                    const confirmBtn = document.getElementById('delete-run-confirm');
                    const cancelBtn = document.getElementById('delete-run-cancel');
                    const cleanup = () => {
                        modal.classList.remove('active');
                        confirmBtn.replaceWith(confirmBtn.cloneNode(true));
                        cancelBtn.replaceWith(cancelBtn.cloneNode(true));
                    };

                    cancelBtn.addEventListener('click', cleanup, { once: true });
                    confirmBtn.addEventListener('click', () => {
                        cleanup();
                        fetch(`/api/delete_run/${runId}`, { method: 'DELETE' })
                            .then(res => res.json())
                            .then(data => {
                                if (data.success) {
                                    logToConsole(`Deleted run #${runId} (${data.deleted_tests} tests removed)`, 'success');
                                    loadResumeRuns();
                                } else {
                                    logToConsole(`Failed to delete run #${runId}: ${data.error}`, 'error');
                                }
                            })
                            .catch(err => logToConsole(`Failed to delete run #${runId}: ${err.message}`, 'error'));
                    }, { once: true });
                });
            });
            // Attach click handlers to recreate storage buttons
            content.querySelectorAll('.recreate-storage-btn').forEach(btn => {
                btn.addEventListener('click', () => {
                    const runId = parseInt(btn.dataset.runId);
                    btn.disabled = true;
                    btn.textContent = '⏳ Working...';
                    logToConsole(`\n💾 Recreating storage for run #${runId}...`, 'info');
                    socket.emit('recreate_storage', { run_id: runId, hf_token: config.hf_token });
                });
            });

            socket.off('recreate_storage_done');
            socket.on('recreate_storage_done', function(data) {
                var btn = content.querySelector('.recreate-storage-btn[data-run-id="' + data.run_id + '"]');
                if (data.need_storage_class) {
                    var classes = data.available_classes || [];
                    var modal = document.getElementById('storage-class-modal');
                    var sel = document.getElementById('storage-class-select-modal');
                    sel.innerHTML = '';
                    classes.forEach(function(sc) {
                        var opt = document.createElement('option');
                        opt.value = sc; opt.textContent = sc;
                        sel.appendChild(opt);
                    });
                    if (!classes.length) {
                        sel.innerHTML = '<option value="">No storage classes found</option>';
                        if (window.SelectSearch) window.SelectSearch.hide(document.getElementById('storage-class-modal-filter'));
                    } else if (window.SelectSearch) {
                        window.SelectSearch.refresh(document.getElementById('storage-class-modal-filter'), sel, 'storage classes');
                    }
                    modal.classList.add('active');
                    var runId = data.run_id;
                    var confirmBtn = document.getElementById('storage-class-confirm');
                    var cancelBtn = document.getElementById('storage-class-cancel');
                    var cleanup = function() {
                        modal.classList.remove('active');
                        confirmBtn.replaceWith(confirmBtn.cloneNode(true));
                        cancelBtn.replaceWith(cancelBtn.cloneNode(true));
                    };
                    document.getElementById('storage-class-cancel').addEventListener('click', function() {
                        cleanup();
                        if (btn) { btn.disabled = false; btn.textContent = '💾 Regenerate Storage'; }
                        logToConsole('   ⚠️ Storage class required — cancelled', 'warning');
                    }, { once: true });
                    document.getElementById('storage-class-confirm').addEventListener('click', function() {
                        var chosen = sel.value;
                        cleanup();
                        if (chosen) {
                            logToConsole('   Using storage class: ' + chosen, 'info');
                            socket.emit('recreate_storage', { run_id: runId, hf_token: config.hf_token, storage_class: chosen });
                        } else {
                            if (btn) { btn.disabled = false; btn.textContent = '💾 Regenerate Storage'; }
                            logToConsole('   ⚠️ No storage class selected — cancelled', 'warning');
                        }
                    }, { once: true });
                    return;
                }
                if (btn) { btn.disabled = false; btn.textContent = '💾 Regenerate Storage'; }
                if (data.error) {
                    logToConsole('   ❌ ' + data.error, 'error');
                    if (typeof _logFailureDetails === 'function') {
                        _logFailureDetails(data);
                    } else {
                        if (data.jobs && data.jobs.length) logToConsole('   Job(s): ' + data.jobs.join(', '), 'error');
                        if (data.pvcs && data.pvcs.length) logToConsole('   PVC(s): ' + data.pvcs.join(', '), 'error');
                        if (data.mode) logToConsole('   Storage mode: ' + data.mode, 'error');
                    }
                } else {
                    logToConsole('   ✅ Storage ready — you can now resume this run', 'success');
                }
            });

            // Attach click handlers to edit-notes icons
            content.querySelectorAll('.run-notes-edit').forEach(icon => {
                icon.addEventListener('click', () => {
                    const runId = icon.dataset.runId;
                    const textSpan = content.querySelector(`.run-notes-text[data-run-id="${runId}"]`);
                    const current = textSpan.textContent === '—' ? '' : textSpan.textContent;
                    const input = document.createElement('input');
                    input.type = 'text';
                    input.value = current;
                    input.style.cssText = 'width:100%;padding:2px 6px;border:1px solid #7c3aed;border-radius:4px;font-size:0.9em;outline:none;box-sizing:border-box;';
                    input.placeholder = 'Enter description...';
                    textSpan.replaceWith(input);
                    icon.style.display = 'none';
                    input.focus();
                    const save = () => {
                        const val = input.value.trim();
                        fetch(`/api/runs/${runId}/notes`, {
                            method: 'PUT',
                            headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify({notes: val})
                        }).then(() => {
                            const newSpan = document.createElement('span');
                            newSpan.className = 'run-notes-text';
                            newSpan.dataset.runId = runId;
                            newSpan.style.cssText = 'vertical-align:middle;';
                            newSpan.title = val;
                            newSpan.textContent = val || '—';
                            input.replaceWith(newSpan);
                            icon.style.display = '';
                        });
                    };
                    input.addEventListener('blur', save);
                    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') input.blur(); if (e.key === 'Escape') { input.value = current; input.blur(); } });
                });
            });
        })
        .catch(err => {
            content.innerHTML = `<div class="resume-empty">Failed to load runs: ${err.message}</div>`;
        });
}

function resumeRun(runId, runName) {
    // Block if optimization is already running
    if (isOptimizationRunning()) {
        document.getElementById('resume-overlay').classList.remove('active');
        document.getElementById('running-modal').classList.add('active');
        return;
    }

    // Close overlay
    document.getElementById('resume-overlay').classList.remove('active');

    // Navigate to step 8 (Review & Run)
    goToStep(8);

    logToConsole('\n' + '='.repeat(55), 'info');
    logToConsole(`Resuming Run #${runId}: ${runName}`, 'success');
    logToConsole('Skipping previously completed tests', 'info');
    logToConsole('='.repeat(55), 'info');

    // Show stop button (as if optimization is already running)
    document.getElementById('start-optimization').style.display = 'none';
    document.getElementById('stop-optimization').style.display = 'block';

    // Fetch the run's saved config from DB and populate the UI immediately
    fetch('/api/runs/' + runId + '/config')
        .then(function(r) { return r.json(); })
        .then(function(runConfig) {
            if (runConfig && !runConfig.error) {
                config = Object.assign({}, config, runConfig);
                delete config.workload1;  // re-seed from the run's workload 1
                if (typeof updateUIFromConfig === 'function') updateUIFromConfig();
            }
        })
        .catch(function() {})
        .finally(function() {
            // Emit resume_optimization — loads config from DB for the optimizer
            socket.emit('resume_optimization', {
                run_id: runId,
                hf_token: config.hf_token
            });
        });
}

function applyRunSettings(runId, btn) {
    var origText = btn ? btn.textContent : '';
    if (btn) { btn.textContent = '⏳ Applying…'; btn.disabled = true; }
    fetch('/api/runs/' + runId + '/config')
        .then(function(r) { return r.json(); })
        .then(function(runConfig) {
            if (runConfig && !runConfig.error) {
                // Mark config as received to prevent the socket's
                // load_config_result from overwriting our applied settings
                window._serverConfigReceived = true;
                config = Object.assign({}, config, runConfig);
                delete config.workload1;  // the applied run's workload 1 is authoritative
                document.getElementById('resume-overlay').classList.remove('active');
                goToStep(5, true);
                // Apply UI AFTER step navigation so the step-3 form elements
                // are visible and any step-transition side effects have run.
                if (typeof updateUIFromConfig === 'function') updateUIFromConfig();
                // Save the applied config to the server so a page refresh
                // doesn't lose it
                saveConfig();
                logToConsole('⚙️ Applied settings from Run #' + runId + ' — review and start when ready', 'success');
            } else {
                logToConsole('Failed to load settings for Run #' + runId, 'error');
            }
        })
        .catch(function(err) { logToConsole('Failed to apply settings: ' + err.message, 'error'); })
        .finally(function() { if (btn) { btn.textContent = origText; btn.disabled = false; } });
}
