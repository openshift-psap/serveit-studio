(function () {
    const overlay = document.getElementById('benchmark-job-overlay');
    const fileInput = document.getElementById('benchmark-job-file');
    const summary = document.getElementById('benchmark-job-summary');
    const blockers = document.getElementById('benchmark-job-blockers');
    const warnings = document.getElementById('benchmark-job-warnings');
    const prepare = document.getElementById('benchmark-job-prepare');
    const start = document.getElementById('benchmark-job-start');
    const refresh = document.getElementById('benchmark-job-refresh');
    const download = document.getElementById('benchmark-job-download');
    let job = null;
    let preparedId = null;
    let generation = 0;

    function showItems(node, label, items) {
        node.replaceChildren();
        (items || []).forEach(function (item) {
            const li = document.createElement('li');
            li.textContent = label + ': ' + item.field + ' — ' + item.detail;
            node.appendChild(li);
        });
    }
    async function request(path, options) {
        const response = await fetch(path, options);
        const body = await response.json();
        if (!response.ok) {
            const error = new Error(body.error || 'Request failed (' + response.status + ')');
            error.assessment = body.assessment;
            throw error;
        }
        return body;
    }
    function displayAssessment(assessment) {
        showItems(blockers, 'Blocker', assessment.blockers);
        showItems(warnings, 'Warning', assessment.warnings);
        summary.textContent = assessment.ready_to_execute
            ? 'Job is compatible. Prepare it before starting.'
            : 'Job cannot start until the listed blockers are resolved.';
        prepare.disabled = !assessment.ready_to_execute;
    }
    function reset() {
        generation++;
        job = null;
        preparedId = null;
        prepare.disabled = start.disabled = refresh.disabled = download.disabled = true;
        blockers.replaceChildren();
        warnings.replaceChildren();
    }
    document.getElementById('benchmark-job-indicator').addEventListener('click', function () {
        overlay.classList.add('active');
    });
    document.getElementById('benchmark-job-close').addEventListener('click', function () {
        overlay.classList.remove('active');
    });
    fileInput.addEventListener('change', async function () {
        reset();
        const current = generation;
        const file = fileInput.files && fileInput.files[0];
        if (!file) return;
        try {
            if (file.size > 1024 * 1024) throw new Error('Job exceeds 1 MiB.');
            const parsed = JSON.parse(await file.text());
            const assessment = await request('/api/benchmark-jobs/validate', {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(parsed),
            });
            if (current !== generation) return;
            job = parsed;
            displayAssessment(assessment);
        } catch (error) {
            if (current === generation) summary.textContent = 'Validation failed: ' + error.message;
        }
    });
    prepare.addEventListener('click', async function () {
        if (!job) return;
        const current = generation;
        const submitted = job;
        prepare.disabled = true;
        try {
            const result = await request('/api/benchmark-jobs', {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(submitted),
            });
            if (current !== generation) return;
            preparedId = result.request_id;
            displayAssessment(result.assessment);
            prepare.disabled = true;
            start.disabled = !result.assessment.ready_to_execute || result.status !== 'prepared';
            refresh.disabled = false;
            summary.textContent = 'Job ' + preparedId + ': ' + result.status;
        } catch (error) {
            if (current !== generation) return;
            if (error.assessment) displayAssessment(error.assessment);
            summary.textContent = 'Preparation failed: ' + error.message;
            prepare.disabled = Boolean(error.assessment && !error.assessment.ready_to_execute);
        }
    });
    async function updateStatus() {
        if (!preparedId) return;
        const current = generation;
        const requestId = preparedId;
        const result = await request('/api/benchmark-jobs/' + encodeURIComponent(requestId));
        if (current !== generation) return;
        summary.textContent = 'Job ' + requestId + ': ' + result.status + (result.run_id ? ' (run ' + result.run_id + ')' : '') + (result.error ? ' — ' + result.error : '');
        start.disabled = result.status !== 'prepared' || !result.assessment.ready_to_execute;
        download.disabled = !result.run_id || !['completed', 'failed', 'stopped', 'interrupted'].includes(result.status);
    }
    start.addEventListener('click', async function () {
        if (!preparedId) return;
        const current = generation;
        const requestId = preparedId;
        start.disabled = true;
        fileInput.disabled = true;
        try {
            await request('/api/benchmark-jobs/' + encodeURIComponent(requestId) + '/start', {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
            });
            if (current === generation) await updateStatus();
        } catch (error) {
            if (current === generation) {
                if (error.assessment) displayAssessment(error.assessment);
                prepare.disabled = true;
                summary.textContent = 'Start failed: ' + error.message + '. Refresh status before retrying.';
            }
        } finally { fileInput.disabled = false; }
    });
    refresh.addEventListener('click', async function () {
        try { await updateStatus(); } catch (error) { summary.textContent = 'Status failed: ' + error.message; }
    });
    download.addEventListener('click', async function () {
        if (!preparedId) return;
        const current = generation;
        const requestId = preparedId;
        try {
            const result = await request('/api/benchmark-jobs/' + encodeURIComponent(requestId) + '/measurements');
            if (current !== generation) return;
            const url = URL.createObjectURL(new Blob([JSON.stringify(result.bundle, null, 2)], { type: 'application/json' }));
            const link = document.createElement('a');
            link.href = url;
            link.download = 'benchmark-measurements.json';
            link.click();
            URL.revokeObjectURL(url);
        } catch (error) { summary.textContent = 'Measurement download failed: ' + error.message; }
    });
})();
