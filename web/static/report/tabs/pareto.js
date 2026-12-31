// tabs/pareto.js — Pareto Frontier report tab (throughput vs interactivity /
// TTFT / ITL frontiers). Cleaned: unified palette, no rainbow cfgKey groups,
// proper filtering, no overlapping annotations, responsive layout.
(function() {
    function _tagLabel(name, arch) {
        if (!name || name.indexOf('(') >= 0) return name || '';
        var a = (arch || '').toUpperCase();
        if (a === 'PD') return name + ' (PD)';
        if (a === 'EP') return name + ' (EP)';
        return name + ' (AG)';
    }

    function _isDeploymentCandidate(r) {
        if (!r) return false;
        if (r.quality === 'discard' || r.usable === false) return false;
        var tid = r.test_id || r.config_name || '';
        // Only deployment architecture configs — exclude calibration, EPP tuning,
        // concurrency/cache/LoRA sweeps and latency-search probes.
        if (tid.indexOf('step2-') === 0 || tid.indexOf('step3-') === 0) return false;
        if (tid.indexOf('step9-') === 0 || tid.indexOf('step10-') === 0) return false;
        if (tid.indexOf('step11-') === 0 || tid.indexOf('step12-') === 0 || tid.indexOf('step13-') === 0 || tid.indexOf('step14-') === 0) return false;
        if (tid.indexOf('epp') >= 0 || tid.indexOf('sweep') >= 0) return false;
        return true;
    }

    function hasBothArchitectures(data) {
        var rs = (data.all_results || []).filter(_isDeploymentCandidate);
        if (!rs.length) rs = (data.all_results || []).filter(function(r) { return r.quality !== 'discard' && r.usable !== false; });
        var hasDisagg = rs.some(function(r) { return r.architecture === 'PD' || r.architecture === 'EP'; });
        var hasAgg = rs.some(function(r) { return r.architecture === 'AGGREGATED'; });
        // Show tab if any deployment results exist — single-arch runs still get their frontier.
        return hasAgg || hasDisagg;
    }

    function build(data, ctx) {
        if (!hasBothArchitectures(data)) return '';
        var s = '';
        s += '<div class="chart-card" style="border-left:6px solid #8b5cf6;">' +
            '<div class="chart-card-header" style="background:linear-gradient(135deg,#7c3aed,#8b5cf6); color:white;">Pareto Frontier Analysis</div>' +
            '<div style="padding:14px 20px 12px; color:#334155; font-size:0.92em; line-height:1.65;">' +
            'Pareto frontiers show the <em>best achievable trade-offs</em> between competing objectives. ' +
            'A point on the frontier cannot be improved on one axis without sacrificing the other. ' +
            'Hover any point for config details; frontier lines highlight the optimal set. ' +
            '<span style="display:inline-flex; align-items:center; gap:14px; margin-top:8px; flex-wrap:wrap;">' +
            '<span style="display:inline-flex; align-items:center; gap:6px;"><span style="width:10px;height:10px;border-radius:50%;background:#ef4444;display:inline-block;"></span> Aggregated (co-located)</span>' +
            '<span style="display:inline-flex; align-items:center; gap:6px;"><span style="width:10px;height:10px;border-radius:50%;background:#2563eb;display:inline-block;"></span> Disaggregated (PD / EP)</span>' +
            '<span style="display:inline-flex; align-items:center; gap:6px;"><span style="width:18px;height:3px;background:#2563eb;display:inline-block; vertical-align:middle;"></span> frontier</span>' +
            '</span>' +
            '</div></div>';

        // Chart 1 — Throughput vs Interactivity (scaling view)
        s += '<div class="chart-card"><div class="chart-card-header">Pareto — Throughput vs Interactivity</div>' +
            '<div style="padding:8px 20px 0; color:#475569; font-size:0.88em; line-height:1.5;">' +
            'Per-user token rate (X, higher is better) vs per-GPU token rate (Y, higher is better). Top-right is ideal — more work per GPU <em>without</em> starving each user.</div>' +
            '<div class="chart-card-body"><div id="' + ctx.chartId('chart-pareto-frontier') + '" style="width:100%;height:520px;"></div></div>' +
            '<div style="padding:0 20px 12px; font-size:0.78em; color:#94a3b8; line-height:1.5;">Interactivity = total tok/s ÷ concurrency — shared across all charts via <code>prometheus_metrics.vllm_*</code> when available, else <code>output_tps_mean</code>.</div>' +
            '</div>';

        // Chart 2 — TTFT
        s += '<div class="chart-card"><div class="chart-card-header">Pareto — Throughput vs TTFT</div>' +
            '<div style="padding:8px 20px 0; color:#475569; font-size:0.88em; line-height:1.5;">' +
            'Time to first token (X, lower is better) vs throughput efficiency (Y, higher is better). Top-left is ideal — fast first token <em>and</em> high throughput.</div>' +
            '<div class="chart-card-body"><div id="' + ctx.chartId('chart-pareto-ttft') + '" style="width:100%;height:520px;"></div></div></div>';

        // Chart 3 — ITL
        s += '<div class="chart-card"><div class="chart-card-header">Pareto — Throughput vs ITL</div>' +
            '<div style="padding:8px 20px 0; color:#475569; font-size:0.88em; line-height:1.5;">' +
            'Inter-token latency (X, lower is better) vs throughput efficiency (Y, higher is better). Top-left is ideal — fast streaming with high throughput.</div>' +
            '<div class="chart-card-body"><div id="' + ctx.chartId('chart-pareto-itl') + '" style="width:100%;height:520px;"></div></div></div>';

        return s;
    }

    var LAYOUT = { margin: { t: 44, b: 56, l: 64, r: 24 }, height: 520, paper_bgcolor: 'white', plot_bgcolor: 'white', font: { family: 'Inter, ui-sans-serif, system-ui', size: 12, color: '#334155' } };
    var CONFIG = {
        responsive: true, displayModeBar: true,
        modeBarButtonsToRemove: ['select2d', 'lasso2d', 'autoScale2d'],
        displaylogo: false,
        toImageButtonOptions: { format: 'png', height: 1000, width: 1400, scale: 2 }
    };

    function plot(ctx, baseId, traces, layout) {
        var el = document.getElementById(ctx.chartId(baseId));
        if (el) Plotly.newPlot(el, traces, layout, CONFIG);
    }

    function getVllmTotalTps(r) {
        try {
            var m = r.metrics_json ? (typeof r.metrics_json === 'string' ? JSON.parse(r.metrics_json) : r.metrics_json) : {};
            var pm = (m && typeof m === 'object') ? (m.prometheus_metrics || {}) : {};
            var pAvg = (pm.vllm_prompt_tokens_rate || {}).avg;
            var gAvg = (pm.vllm_generation_tokens_rate || {}).avg;
            if (typeof pAvg === 'number' && typeof gAvg === 'number' && (pAvg + gAvg) > 0) return pAvg + gAvg;
            // fallback to flat number fields
            var pf = pm.vllm_prompt_tokens_rate, gf = pm.vllm_generation_tokens_rate;
            if (typeof pf === 'number' && typeof gf === 'number' && (pf + gf) > 0) return pf + gf;
        } catch (_) {}
        return 0;
    }

    function getConcurrency(r) {
        if (r.concurrency != null && r.concurrency > 0) return r.concurrency;
        if (r.num_users != null && r.num_users > 0) return r.num_users;
        return 100;
    }

    // Two Pareto helpers — direction matters:
    //  • max×max (interactivity): both axes higher is better → frontier is the
    //    rightmost non-dominated set (sort x descending, keep rising y).
    //  • min×max (TTFT/ITL): x lower is better, y higher is better → leftmost
    //    frontier (sort x ascending, keep rising y).
    function paretoFrontierMaxMax(points) {
        if (!points.length) return [];
        var sorted = points.slice().sort(function(a, b) { return b.x - a.x; });
        var frontier = [];
        var maxY = -Infinity;
        for (var i = 0; i < sorted.length; i++) {
            if (sorted[i].y > maxY) { frontier.push(sorted[i]); maxY = sorted[i].y; }
        }
        frontier.sort(function(a, b) { return a.x - b.x; });
        return frontier;
    }
    function paretoFrontierMinMax(points) {
        if (!points.length) return [];
        var sorted = points.slice().sort(function(a, b) { return a.x - b.x; });
        var frontier = [];
        var maxY = -Infinity;
        for (var i = 0; i < sorted.length; i++) {
            if (sorted[i].y > maxY) { frontier.push(sorted[i]); maxY = sorted[i].y; }
        }
        return frontier;
    }
    // Back-compat alias — TTFT/ITL call site used generic name
    var paretoFrontier = paretoFrontierMinMax;

    function archLabel(r) {
        var a = (r.architecture || '').toUpperCase();
        if (a === 'PD' || a === 'EP') return 'Disaggregated';
        return 'Aggregated';
    }

    function pointHover(r, xLabel, xVal, yVal, conc) {
        return _tagLabel(r.config_name, r.architecture) +
            '<br>' + xLabel + ': ' + (typeof xVal === 'number' ? (xVal < 10 ? xVal.toFixed(2) : xVal.toFixed(1)) : xVal) +
            '<br>Tok/s/GPU: ' + yVal.toFixed(0) +
            '<br>' + r.gpus + ' GPUs · c=' + conc;
    }

    function render(data, ctx) {
        if (typeof Plotly === 'undefined') return;
        var rec = data.recommendation || {};
        var runOsl = (rec && rec.workload) ? rec.workload.osl : 700;
        // Prefer OSL from run_config if available
        if (data.run_config && data.run_config.osl) runOsl = data.run_config.osl;

        // Base deployment candidates — fallback to any non-discarded if strict filter yields nothing
        var candidates = (data.all_results || []).filter(_isDeploymentCandidate);
        if (candidates.length < 2) {
            candidates = (data.all_results || []).filter(function(r) {
                if (r.quality === 'discard' || r.usable === false) return false;
                var tid = r.test_id || r.config_name || '';
                return tid.indexOf('step2-') !== 0 && tid.indexOf('step3-') !== 0;
            });
        }

        // ── 1. Throughput ↔ Interactivity (both higher is better) ──
        var interPoints = candidates.map(function(r) {
            var tput = r.throughput_mean || r.throughput_p90 || 0;
            if (!(tput > 0)) return null;
            var conc = getConcurrency(r);
            var totalTps = getVllmTotalTps(r) || r.output_tps_mean || (tput * runOsl);
            if (!(totalTps > 0)) return null;
            var inter = totalTps / conc;
            var perGpu = totalTps / (r.gpus || 1);
            if (!(inter > 0 && perGpu > 0)) return null;
            return { x: inter, y: perGpu, label: _tagLabel(r.config_name, r.architecture), arch: r.architecture, conc: conc, gpus: r.gpus, raw: r };
        }).filter(Boolean);

        if (interPoints.length > 1) {
            var interAgg = interPoints.filter(function(p) { return p.arch === 'AGGREGATED'; });
            var interDis = interPoints.filter(function(p) { return p.arch === 'PD' || p.arch === 'EP'; });
            var interAggF = paretoFrontierMaxMax(interAgg);
            var interDisF = paretoFrontierMaxMax(interDis);

            var traces = [];
            if (interAgg.length) traces.push({
                x: interAgg.map(function(p){return p.x;}), y: interAgg.map(function(p){return p.y;}),
                text: interAgg.map(function(p){return pointHover(p.raw, 'Interactivity', p.x, p.y, p.conc);}),
                name: 'Aggregated', mode: 'markers',
                marker: { color: '#f87171', size: 9, opacity: 0.85, line: { color: 'white', width: 1 } },
                hovertemplate: '<b>%{text}</b><extra></extra>'
            });
            if (interDis.length) traces.push({
                x: interDis.map(function(p){return p.x;}), y: interDis.map(function(p){return p.y;}),
                text: interDis.map(function(p){return pointHover(p.raw, 'Interactivity', p.x, p.y, p.conc);}),
                name: 'Disaggregated', mode: 'markers',
                marker: { color: '#60a5fa', size: 9, opacity: 0.85, line: { color: 'white', width: 1 } },
                hovertemplate: '<b>%{text}</b><extra></extra>'
            });
            if (interAggF.length > 1) traces.push({
                x: interAggF.map(function(p){return p.x;}), y: interAggF.map(function(p){return p.y;}),
                name: 'Aggregated — frontier', mode: 'lines',
                line: { color: '#ef4444', width: 2.5, dash: 'dot' }, hoverinfo: 'skip'
            });
            if (interDisF.length > 1) traces.push({
                x: interDisF.map(function(p){return p.x;}), y: interDisF.map(function(p){return p.y;}),
                name: 'Disaggregated — frontier', mode: 'lines',
                line: { color: '#2563eb', width: 2.5 }, hoverinfo: 'skip'
            });
            // Frontier markers — slightly larger, on top
            if (interAggF.length) traces.push({
                x: interAggF.map(function(p){return p.x;}), y: interAggF.map(function(p){return p.y;}),
                text: interAggF.map(function(p){return pointHover(p.raw, 'Interactivity', p.x, p.y, p.conc);}),
                name: 'Aggregated frontier pts', mode: 'markers', showlegend: false,
                marker: { color: '#ef4444', size: 11, symbol: 'circle', line: { color: 'white', width: 1.5 } },
                hovertemplate: '<b>%{text}</b><extra></extra>'
            });
            if (interDisF.length) traces.push({
                x: interDisF.map(function(p){return p.x;}), y: interDisF.map(function(p){return p.y;}),
                text: interDisF.map(function(p){return pointHover(p.raw, 'Interactivity', p.x, p.y, p.conc);}),
                name: 'Disaggregated frontier pts', mode: 'markers', showlegend: false,
                marker: { color: '#2563eb', size: 11, symbol: 'circle', line: { color: 'white', width: 1.5 } },
                hovertemplate: '<b>%{text}</b><extra></extra>'
            });

            plot(ctx, 'chart-pareto-frontier', traces, Object.assign({}, LAYOUT, {
                xaxis: { title: { text: 'Interactivity — tok/s per user', font: { size: 12 } }, gridcolor: '#e2e8f0', zeroline: false, rangemode: 'tozero' },
                yaxis: { title: { text: 'Throughput — tok/s per GPU', font: { size: 12 } }, gridcolor: '#e2e8f0', zeroline: false, rangemode: 'tozero' },
                legend: { x: 0, y: 1.12, xanchor: 'left', yanchor: 'bottom', orientation: 'h', bgcolor: 'rgba(255,255,255,0.92)', bordercolor: '#e2e8f0', borderwidth: 1, font: { size: 11 } },
                margin: { t: 48, b: 64, l: 72, r: 24 }
            }));
        }

        // ── 2. TTFT vs Throughput (lower TTFT, higher Tput is better → top-left frontier) ──
        var ttftPoints = candidates.map(function(r) {
            if (!(r.ttft_p90 > 0)) return null;
            var tput = r.throughput_mean || r.throughput_p90 || 0;
            var totalTps = getVllmTotalTps(r) || r.output_tps_mean || (tput * runOsl);
            var perGpu = totalTps / (r.gpus || 1);
            if (!(perGpu > 0)) return null;
            return { x: r.ttft_p90, y: perGpu, label: _tagLabel(r.config_name, r.architecture), arch: r.architecture, conc: getConcurrency(r), gpus: r.gpus, raw: r };
        }).filter(Boolean);

        if (ttftPoints.length > 1) {
            var ttftAgg = ttftPoints.filter(function(p){ return p.arch === 'AGGREGATED'; });
            var ttftDis = ttftPoints.filter(function(p){ return p.arch === 'PD' || p.arch === 'EP'; });
            var ttftAggF = paretoFrontierMinMax(ttftAgg);
            var ttftDisF = paretoFrontierMinMax(ttftDis);

            // Use 98th percentile for axis cap to keep outliers from squashing the frontier — but never cut the frontier itself
            var allX = ttftPoints.map(function(p){return p.x;}).sort(function(a,b){return a-b;});
            var p98 = allX[Math.min(Math.floor(allX.length * 0.98), allX.length - 1)];
            var frontierMaxX = Math.max.apply(null, ttftAggF.concat(ttftDisF).map(function(p){return p.x;}).concat([0]));
            var xCap = Math.max(p98 * 1.18, frontierMaxX * 1.08);

            var tTraces = [];
            if (ttftAgg.length) {
                var visAgg = ttftAgg.filter(function(p){return p.x <= xCap;});
                tTraces.push({ x: visAgg.map(function(p){return p.x;}), y: visAgg.map(function(p){return p.y;}), text: visAgg.map(function(p){return pointHover(p.raw, 'TTFT P90', p.x, p.y, p.conc);}), name: 'Aggregated', mode: 'markers', marker: { color: '#fca5a5', size: 9, opacity: 0.7, line: {color:'white', width:1}}, hovertemplate: '<b>%{text}</b><extra></extra>' });
            }
            if (ttftDis.length) {
                var visDis = ttftDis.filter(function(p){return p.x <= xCap;});
                tTraces.push({ x: visDis.map(function(p){return p.x;}), y: visDis.map(function(p){return p.y;}), text: visDis.map(function(p){return pointHover(p.raw, 'TTFT P90', p.x, p.y, p.conc);}), name: 'Disaggregated', mode: 'markers', marker: { color: '#93c5fd', size: 9, opacity: 0.7, line: {color:'white', width:1}}, hovertemplate: '<b>%{text}</b><extra></extra>' });
            }
            if (ttftAggF.length) tTraces.push({ x: ttftAggF.map(function(p){return p.x;}), y: ttftAggF.map(function(p){return p.y;}), text: ttftAggF.map(function(p){return pointHover(p.raw, 'TTFT P90', p.x, p.y, p.conc);}), name: 'Aggregated — frontier', mode: ttftAggF.length>1?'lines+markers':'markers', line: {color:'#ef4444', width:2.5, dash:'dot'}, marker:{color:'#ef4444', size:9, line:{color:'white', width:1.2}}, hovertemplate:'<b>%{text}</b><extra></extra>' });
            if (ttftDisF.length) tTraces.push({ x: ttftDisF.map(function(p){return p.x;}), y: ttftDisF.map(function(p){return p.y;}), text: ttftDisF.map(function(p){return pointHover(p.raw, 'TTFT P90', p.x, p.y, p.conc);}), name: 'Disaggregated — frontier', mode: ttftDisF.length>1?'lines+markers':'markers', line: {color:'#2563eb', width:2.5}, marker:{color:'#2563eb', size:9, line:{color:'white', width:1.2}}, hovertemplate:'<b>%{text}</b><extra></extra>' });

            plot(ctx, 'chart-pareto-ttft', tTraces, Object.assign({}, LAYOUT, {
                xaxis: { title: { text: 'TTFT P90 — ms (lower is better)', font: {size:12}}, gridcolor: '#e2e8f0', range: [0, xCap], zeroline: false },
                yaxis: { title: { text: 'Throughput — tok/s per GPU', font:{size:12}}, gridcolor: '#e2e8f0', rangemode: 'tozero', zeroline: false },
                legend: { x: 0, y: 1.12, xanchor:'left', yanchor:'bottom', orientation:'h', bgcolor:'rgba(255,255,255,0.92)', bordercolor:'#e2e8f0', borderwidth:1, font:{size:11}},
                margin: { t: 48, b: 64, l: 72, r: 24 }
            }));
        }

        // ── 3. ITL vs Throughput ──
        var itlPoints = candidates.map(function(r){
            if (!(r.itl_p90 > 0)) return null;
            var tput = r.throughput_mean || r.throughput_p90 || 0;
            var totalTps = getVllmTotalTps(r) || r.output_tps_mean || (tput * runOsl);
            var perGpu = totalTps / (r.gpus || 1);
            if (!(perGpu > 0)) return null;
            return { x: r.itl_p90, y: perGpu, label: _tagLabel(r.config_name, r.architecture), arch: r.architecture, conc: getConcurrency(r), gpus: r.gpus, raw: r };
        }).filter(Boolean);

        if (itlPoints.length > 1) {
            var itlAgg = itlPoints.filter(function(p){return p.arch==='AGGREGATED';});
            var itlDis = itlPoints.filter(function(p){return p.arch==='PD'||p.arch==='EP';});
            var itlAggF = paretoFrontierMinMax(itlAgg);
            var itlDisF = paretoFrontierMinMax(itlDis);

            var iTraces = [];
            if (itlAgg.length) iTraces.push({ x: itlAgg.map(function(p){return p.x;}), y: itlAgg.map(function(p){return p.y;}), text: itlAgg.map(function(p){return pointHover(p.raw,'ITL P90',p.x,p.y,p.conc);}), name:'Aggregated', mode:'markers', marker:{color:'#fca5a5', size:9, opacity:0.7, line:{color:'white',width:1}}, hovertemplate:'<b>%{text}</b><extra></extra>' });
            if (itlDis.length) iTraces.push({ x: itlDis.map(function(p){return p.x;}), y: itlDis.map(function(p){return p.y;}), text: itlDis.map(function(p){return pointHover(p.raw,'ITL P90',p.x,p.y,p.conc);}), name:'Disaggregated', mode:'markers', marker:{color:'#93c5fd', size:9, opacity:0.7, line:{color:'white',width:1}}, hovertemplate:'<b>%{text}</b><extra></extra>' });
            if (itlAggF.length) iTraces.push({ x: itlAggF.map(function(p){return p.x;}), y: itlAggF.map(function(p){return p.y;}), text: itlAggF.map(function(p){return pointHover(p.raw,'ITL P90',p.x,p.y,p.conc);}), name:'Aggregated — frontier', mode: itlAggF.length>1?'lines+markers':'markers', line:{color:'#ef4444', width:2.5, dash:'dot'}, marker:{color:'#ef4444', size:9, line:{color:'white',width:1.2}}, hovertemplate:'<b>%{text}</b><extra></extra>' });
            if (itlDisF.length) iTraces.push({ x: itlDisF.map(function(p){return p.x;}), y: itlDisF.map(function(p){return p.y;}), text: itlDisF.map(function(p){return pointHover(p.raw,'ITL P90',p.x,p.y,p.conc);}), name:'Disaggregated — frontier', mode: itlDisF.length>1?'lines+markers':'markers', line:{color:'#2563eb', width:2.5}, marker:{color:'#2563eb', size:9, line:{color:'white',width:1.2}}, hovertemplate:'<b>%{text}</b><extra></extra>' });

            plot(ctx, 'chart-pareto-itl', iTraces, Object.assign({}, LAYOUT, {
                xaxis: { title: { text: 'ITL P90 — ms (lower is better)', font:{size:12}}, gridcolor:'#e2e8f0', zeroline:false },
                yaxis: { title: { text: 'Throughput — tok/s per GPU', font:{size:12}}, gridcolor:'#e2e8f0', rangemode:'tozero', zeroline:false },
                legend: { x:0, y:1.12, xanchor:'left', yanchor:'bottom', orientation:'h', bgcolor:'rgba(255,255,255,0.92)', bordercolor:'#e2e8f0', borderwidth:1, font:{size:11}},
                margin: { t:48, b:64, l:72, r:24 }
            }));
        }
    }

    ReportTabs.register({
        id: 'pareto-frontier',
        label: 'Pareto Frontier',
        icon: '&#128200;',
        position: 'before:traffic',
        build: build,
        render: render
    });
})();
