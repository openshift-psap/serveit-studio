// tabs/attention.js — Attention (error-rate) report tab. One implementation for live + offline.
(function() {
    var _esc = (window.ReportHelpers && window.ReportHelpers.escHtml) || function(v){return String(v==null?'':v).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');};

    function fmtDuration(s) {
        if (s == null) return '-';
        if (s >= 60) return Math.floor(s/60) + 'm ' + (s%60) + 's';
        return s + 's';
    }

    function archBadge(arch) {
        var a = String(arch||'').toUpperCase();
        var cls = 'arch-unknown';
        if (a === 'PD') cls = 'arch-pd';
        else if (a === 'EP') cls = 'arch-ep';
        else if (a === 'AG' || a === 'AGGREGATED') cls = 'arch-aggregated';
        else if (a === 'DPEP') cls = 'arch-ep';
        return '<span class="arch-badge ' + cls + '">' + _esc(a) + '</span>';
    }

    function pctColor(pct) {
        if (pct == null) return '#64748b';
        if (pct >= 5) return '#dc2626';
        if (pct >= 1.5) return '#d97706';
        if (pct > 0) return '#059669';
        return '#059669';
    }

    function build(data, ctx) {
        var attn = data.attention;
        // Fallback: derive from all_results if backend hasn't been deployed yet
        if (!attn || !attn.groups) {
            var fallback = [];
            (data.all_results || []).forEach(function(r){
                if (r.request_errored && r.request_errored > 0) fallback.push(r);
            });
            if (!fallback.length && !(data.all_results||[]).length) return '';
            // Build minimal grouped structure from fallback
            attn = { groups: [{ category: 'All Tests', entries: fallback.map(function(r){
                return {
                    test_id: r.test_id || r.config_name || '',
                    display_label: r.config_name || r.test_id || '',
                    architecture: r.architecture || 'UNKNOWN',
                    duration_s: r.test_config ? (r.test_config.test_duration || null) : null,
                    request_total: r.request_total,
                    request_errored: r.request_errored,
                    error_pct: r.request_total ? Math.round(r.request_errored/r.request_total*10000)/100 : null,
                    gpus: r.gpus, tp: r.tp, prefill_pods: r.prefill_pods, decode_pods: r.decode_pods,
                    prefill_tp: r.prefill_tp, decode_tp: r.decode_tp, status: r.status||'completed'
                };
            })}], summary: { total_tests: (data.all_results||[]).length, error_tests: fallback.length, total_requests: null, total_errors: null, overall_pct: null } };
        }
        var groups = attn.groups || [];
        var summary = attn.summary || {};
        var totalWithErrors = 0;
        groups.forEach(function(g){ totalWithErrors += (g.entries||[]).length; });

        var s = '';
        s += '<div class="chart-card" style="border-left:6px solid #dc2626;">' +
            '<div class="chart-card-header" style="background:linear-gradient(135deg,#dc2626,#f87171); color:white;">\u26A0\uFE0F Attention — Request Errors</div>' +
            '<div style="padding:12px 20px; color:#1e293b; font-size:0.93em; line-height:1.6;">' +
            'Tests with <strong>failed requests</strong> (HTTP 5xx, disconnects, timeouts). ' +
            'Only tests that had <strong>request_errored &gt; 0</strong> are shown — grouped by category ' +
            '(TP sweep / Architecture sweep / EPP tuning / Cache sweep, etc.). ' +
            'Covers <strong>all tests in the run</strong>, not just the pre-test calibration. ' +
            'Heavy 30k/3k workloads allow <code>request_errored / request_total &lt; 1.5%</code> to pass; higher rates are flagged.' +
            '</div></div>';

        // Summary — structured card with background (was bare flex with no CSS in live report)
        var pctTxt = summary.overall_pct != null ? summary.overall_pct.toFixed(2) + '%' : '-';
        var totalReqTxt = summary.total_requests != null ? summary.total_requests.toLocaleString() : '-';
        var totalErrTxt = summary.total_errors != null ? summary.total_errors.toLocaleString() : '-';
        s += '<div class="chart-card" style="border-left:6px solid #e2e8f0;">';
        s += '<div class="chart-card-header" style="background:linear-gradient(135deg,#334155,#475569); color:white; font-size:0.95em;">Summary</div>';
        s += '<div style="padding:10px 12px; background:#f8fafc;">';
        s += '<div class="stat-row" style="justify-content:flex-start; background:transparent; padding:4px;">';
        s += '<div class="stat-card"><div class="val">' + _esc(summary.total_tests != null ? summary.total_tests : '-') + '</div><div class="lbl">Total Tests</div></div>';
        s += '<div class="stat-card" style="border-color:' + (totalWithErrors>0 ? '#fca5a5' : '#bbf7d0') + '"><div class="val" style="color:' + (totalWithErrors>0 ? '#dc2626' : '#059669') + '">' + totalWithErrors + '</div><div class="lbl">Tests With Errors</div></div>';
        s += '<div class="stat-card"><div class="val">' + _esc(totalReqTxt) + '</div><div class="lbl">Total Requests (error tests)</div></div>';
        s += '<div class="stat-card"><div class="val" style="color:' + pctColor(summary.overall_pct) + '">' + _esc(totalErrTxt) + '</div><div class="lbl">Total Errors</div></div>';
        s += '<div class="stat-card"><div class="val" style="color:' + pctColor(summary.overall_pct) + '">' + _esc(pctTxt) + '</div><div class="lbl">Overall Error %</div></div>';
        s += '</div>';
        s += '</div></div>';

        if (!totalWithErrors) {
            s += '<div style="margin:16px 20px; padding:16px 20px; background:#f0fdf4; border:1px solid #bbf7d0; border-radius:8px; color:#065f46; font-size:0.95em;">' +
                '<strong style="color:#059669;">\u2705 No errors</strong> — every test completed with 0 failed requests.' +
                '</div>';
            return s;
        }

        // Per-category tables
        var tblCounter = 0;
        groups.forEach(function(g){
            var entries = g.entries || [];
            if (!entries.length) return;
            tblCounter++;
            var tblId = 'attention-tbl-' + tblCounter + '-' + (ctx.runId || '0');
            var catColorMap = {
                'TP Sweep': '#0e7490',
                'Architecture Sweep – Aggregated': '#059669',
                'Architecture Sweep – PD': '#2563eb',
                'Architecture Sweep – EP': '#7c3aed',
                'Architecture Sweep – DPEP': '#7c3aed',
                'Calibrated Load': '#0891b2',
                'EPP Tuning': '#d97706',
                'Concurrency Sweep': '#16a34a',
                'Speculative Decoding': '#9333ea',
                'Cache Sweep': '#7c3aed',
                'LoRA Sweep': '#c026d3',
                'Single Test': '#334155',
                'Long Run': '#475569',
                'Other': '#64748b'
            };
            var catColor = catColorMap[g.category] || '#64748b';
            s += '<div class="chart-card" style="margin-top:16px; border:1px solid ' + catColor + '; border-left:6px solid ' + catColor + ';">';
            s += '<div class="chart-card-header" style="background:linear-gradient(135deg,' + catColor + ',' + catColor + 'cc); color:white; font-size:1.05em;">' + _esc(g.category) + ' <span style="font-weight:400; opacity:0.9;">— ' + entries.length + ' test' + (entries.length===1?'':'s') + ' with errors</span></div>';
            s += '<div style="padding:0; overflow-x:auto;"><table class="results-table" id="' + _esc(tblId) + '" style="font-size:0.85em; min-width:900px;">';
            s += '<thead><tr>';
            s += '<th style="cursor:pointer;" onclick="sortReportTable(\'' + _esc(tblId) + '\',0,\'str\')">Test Name &#x21C5;</th>';
            s += '<th style="cursor:pointer;" onclick="sortReportTable(\'' + _esc(tblId) + '\',1,\'str\')">Architecture &#x21C5;</th>';
            s += '<th style="cursor:pointer;" onclick="sortReportTable(\'' + _esc(tblId) + '\',2,\'str\')">Configuration &#x21C5;</th>';
            s += '<th style="cursor:pointer;" onclick="sortReportTable(\'' + _esc(tblId) + '\',3,\'num\')">Duration &#x21C5;</th>';
            s += '<th style="cursor:pointer;" onclick="sortReportTable(\'' + _esc(tblId) + '\',4,\'num\')">Total Requests &#x21C5;</th>';
            s += '<th style="cursor:pointer;" onclick="sortReportTable(\'' + _esc(tblId) + '\',5,\'num\')">Errors &#x21C5;</th>';
            s += '<th style="cursor:pointer;" onclick="sortReportTable(\'' + _esc(tblId) + '\',6,\'num\')">Error % &#x21C5;</th>';
            s += '</tr></thead><tbody>';
            entries.forEach(function(e){
                var pct = e.error_pct;
                var pctTxt = pct != null ? pct.toFixed(2) + '%' : '-';
                var pctStyle = pct != null ? 'color:' + pctColor(pct) + '; font-weight:700;' : 'color:#64748b;';
                // flag high error
                var rowStyle = '';
                if (pct != null && pct >= 1.5) rowStyle = ' style="background:#fef2f2;"';
                else if (pct != null && pct > 0) rowStyle = '';

                var cfg = e.display_label || e.test_id || '';
                // fallback config detail if display_label is raw id
                if (!cfg || cfg === e.test_id) {
                    var parts = [];
                    if (e.prefill_pods || e.decode_pods) {
                        if (e.architecture && e.architecture.toUpperCase() === 'AGGREGATED' || e.architecture === 'AG') {
                            var tp = e.tp || '?';
                            var tot = (e.prefill_pods||0)+(e.decode_pods||0);
                            var pp = e.pp ? ' PPx' + e.pp : '';
                            cfg = tot + '\u00D7TP' + tp + pp;
                        } else {
                            cfg = (e.prefill_pods||0) + 'P\u00D7TP' + (e.prefill_tp||e.tp||'?') + ' + ' + (e.decode_pods||0) + 'D\u00D7TP' + (e.decode_tp||e.tp||'?');
                        }
                        if (e.gpus) cfg += ' (' + e.gpus + ' GPU)';
                    }
                }

                var durTxt = fmtDuration(e.duration_s);
                var totalTxt = e.request_total != null ? e.request_total.toLocaleString() : '-';
                var errTxt = e.request_errored != null ? e.request_errored.toLocaleString() : '-';

                s += '<tr' + rowStyle + '>';
                s += '<td title="' + _esc(e.test_id||'') + '" style="max-width:280px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">' + _esc(e.test_id||'') + '</td>';
                s += '<td>' + archBadge(e.architecture) + '</td>';
                s += '<td>' + _esc(cfg) + '</td>';
                s += '<td data-val="' + (e.duration_s!=null?e.duration_s:0) + '">' + _esc(durTxt) + '</td>';
                s += '<td data-val="' + (e.request_total||0) + '" style="text-align:right;">' + _esc(totalTxt) + '</td>';
                s += '<td data-val="' + (e.request_errored||0) + '" style="text-align:right; color:#dc2626; font-weight:600;">' + _esc(errTxt) + '</td>';
                s += '<td data-val="' + (pct!=null?pct:0) + '" style="text-align:right; ' + pctStyle + '">' + _esc(pctTxt) + '</td>';
                s += '</tr>';
            });
            s += '</tbody></table></div>';
            // Legend for this category
            s += '<div style="padding:8px 16px; font-size:0.78em; color:#64748b; border-top:1px solid #e2e8f0; background:#f8fafc;">' +
                '<span style="display:inline-block; width:10px; height:10px; background:#fef2f2; border:1px solid #fca5a5; border-radius:2px; vertical-align:middle; margin-right:4px;"></span> \u22651.5% error (heavy-workload tolerance) &nbsp; ' +
                '<span style="display:inline-block; width:10px; height:10px; background:#fff; border:1px solid #e2e8f0; border-radius:2px; vertical-align:middle; margin-right:4px;"></span> &lt;1.5% tolerated &nbsp; ' +
                'Duration = configured/measured benchmark duration.' +
                '</div>';
            s += '</div>';
        });

        // Overall footnote
        s += '<div style="padding:10px 20px; font-size:0.82em; color:#64748b; line-height:1.6;">' +
            '<strong>Note:</strong> <code>request_incomplete</code> (in-flight at the horizon) is not counted as an error — closed-loop workloads deterministically end with the configured concurrency still in-flight; those are allowed up to the concurrency allowance. ' +
            'Only <code>request_errored</code> (5xx/disconnect) is shown here.' +
            '</div>';

        return s;
    }

    ReportTabs.register({
        id: 'attention', label: 'Attention', icon: '&#9888;',
        position: 'before:configurations',
        build: build
    });
})();
