// tabs/long-run.js — Long Run (Soak) trends
// Groups long-run cycle configs (config_name ends -cNNN) by deployment,
// showing per-cycle metrics and resource trends for leak detection.
(function() {
    var H = window.ReportHelpers;

    var CYCLE_RE = /-c(\d+)$/;

    function rawName(r) {
        // test_id carries the raw config name; config_name is the display label
        return r.test_id || r.config_name || '';
    }

    function cycles(data) {
        var out = [];
        (data.all_results || []).forEach(function(r) {
            if (r.quality === 'discard' || r.usable === false) return;
            var m = rawName(r).match(CYCLE_RE);
            if (m) {
                r._cycle = parseInt(m[1], 10);
                r._base = rawName(r).replace(CYCLE_RE, '');
                out.push(r);
            }
        });
        out.sort(function(a, b) { return a._cycle - b._cycle; });
        return out;
    }

    function byBase(rows) {
        var g = {};
        rows.forEach(function(r) { (g[r._base] = g[r._base] || []).push(r); });
        return g;
    }

    function mj(r) {
        if (r._mj === undefined) {
            try { r._mj = JSON.parse(r.metrics_json || '{}') || {}; }
            catch (e) { r._mj = {}; }
        }
        return r._mj;
    }

    function tc(r) {
        if (r._tc === undefined) {
            // charts payload carries the parsed object as test_config; older
            // shapes may carry a JSON string as test_config_json
            var raw = r.test_config;
            if (raw && typeof raw === 'string') {
                try { r._tc = JSON.parse(raw) || {}; } catch (e) { r._tc = {}; }
            } else {
                r._tc = raw || {};
                if (!r._tc.isl && r.test_config_json) {
                    try { r._tc = JSON.parse(r.test_config_json) || {}; } catch (e) {}
                }
            }
        }
        return r._tc;
    }

    function eppHeap(r) {
        var h = (mj(r).pprof || {}).epp_heap;
        return h ? h.inuse_mb : null;
    }

    function anonTotal(r) {
        var snap = mj(r).resource_snapshot;
        if (!snap) return null;
        var t = 0, n = 0;
        Object.keys(snap).forEach(function(p) {
            // A real vLLM server process has hundreds of MB anonymous; tiny
            // values mean the smaps read hit the wrong process (exec shell) —
            // treat as missing so one bad cycle can't break the trend
            if (snap[p].anon_mb != null && snap[p].anon_mb >= 50) { t += snap[p].anon_mb; n++; }
        });
        return n ? t : null;
    }

    function torchPods(r) {
        return ((mj(r).pprof || {}).torch || []).filter(function(t) { return t.parsed; });
    }

    function blisTel(r) {
        var a = mj(r).additional_metrics;
        return (a && a.blis) ? a : null;
    }

    function activePods(r) {
        var t = torchPods(r);
        return t.filter(function(p) { return p.kernel_count; }).length;
    }

    // Routing coverage: pods that completed at least one request in this
    // cycle, from vLLM's per-pod request counter. Independent of the torch
    // profiler, which can miss a pod's trace window.
    function usedPods(r) {
        var pm = mj(r).prometheus_metrics || {};
        var per = pm.vllm_requests_per_pod;
        if (!per || typeof per !== 'object') return null;
        var n = 0;
        Object.keys(per).forEach(function(p) { if ((per[p] || 0) > 0) n++; });
        return n;
    }

    // Full fleet pod list: every pod observed anywhere in the run — raw
    // torch entries (parsed or not) and resource snapshots. Pods that
    // never served load still get a (permanently dark) heatmap row.
    function fleetPods(rows) {
        // The row list is the union of every pod that appears in ANY cycle's
        // profile or resource snapshot, plus the deployment's pod list when
        // the collector recorded one. Profiles are per-cycle and can be
        // missing (pod restart, failed trace export, offline export that
        // stripped pprof), and dropping a pod from the union silently
        // removes its ROW from the heatmaps — the fleet then looks smaller
        // than it is. A null cell is honest; a missing row is not.
        var seen = {};
        rows.forEach(function(r) {
            (((mj(r).pprof || {}).torch) || []).forEach(function(t) { if (t && t.pod) seen[t.pod] = 1; });
            var snap = mj(r).resource_snapshot || {};
            Object.keys(snap).forEach(function(p) { seen[p] = 1; });
            var series = mj(r).resource_series || {};
            (Array.isArray(series.pods) ? series.pods : []).forEach(function(p) {
                if (p) seen[p] = 1;
            });
        });
        return Object.keys(seen).sort();
    }

    function fleetSize(rows) {
        return fleetPods(rows).length;
    }

    // Total GPU kernel time across pods for one cycle
    function fleetGpuMs(r) {
        return torchPods(r).reduce(function(a, t) {
            return a + (t.kernel_count ? (t.total_cuda_ms || 0) : 0);
        }, 0);
    }

    function tokPerSec(r) {
        var m = mj(r);
        // Prefer server-side prompt+generation rates: they exist for both
        // real (vLLM histogram) and simulated (engine report) runs, so the
        // column compares like with like. tokens_per_second is the fallback
        // for older rows (real runs store guidellm's client-side total there).
        // Offline reports strip prometheus_metrics but keep flat
        // equivalents on the row (_prompt_tps_avg / _gen_tps_avg)
        var fp = r._prompt_tps_avg != null ? r._prompt_tps_avg : m._prompt_tps_avg;
        var fg = r._gen_tps_avg != null ? r._gen_tps_avg : m._gen_tps_avg;
        if (fp != null || fg != null) return (fp || 0) + (fg || 0);
        var pm = m.prometheus_metrics || (m.additional_metrics || {}).prometheus_metrics || {};
        var p = (pm.vllm_prompt_tokens_rate || {}).avg;
        var g = (pm.vllm_generation_tokens_rate || {}).avg;
        if (p != null || g != null) return (p || 0) + (g || 0);
        return m.tokens_per_second != null ? m.tokens_per_second : m.output_tps_mean;
    }

    function rssTotal(r) {
        var snap = mj(r).resource_snapshot;
        if (!snap) return null;
        var t = 0;
        Object.keys(snap).forEach(function(p) { t += snap[p].rss_mb || 0; });
        return t;
    }

    function cpuTotal(r) {
        var snap = mj(r).resource_snapshot;
        if (!snap) return null;
        var t = 0;
        Object.keys(snap).forEach(function(p) { t += snap[p].cpu_m || 0; });
        return t;
    }

    function fmt(v, d) {
        if (v === null || v === undefined) return '—';
        return v.toFixed(d === undefined ? 1 : d);
    }

    function build(data, ctx) {
        var rows = cycles(data);
        if (!rows.length) return '';
        var groups = byBase(rows);

        var s = '';
        s += '<div class="chart-card" style="margin-top:16px; border-left:6px solid #7c3aed;">' +
            '<div class="chart-card-header" style="background:linear-gradient(135deg,#7c3aed,#a78bfa);">&#128260; Long Run (Soak) — Cycle Trends</div>' +
            '<div style="padding:12px 20px 4px; color:#1e293b; font-size:0.93em; line-height:1.6;">' +
            'One deployment, the same workload every cycle. Pods are never restarted between cycles — ' +
            'watch for monotonic growth in pod RSS (memory leak) or TTFT drift (degradation).</div></div>';

        Object.keys(groups).forEach(function(base) {
            s += buildGroup(ctx, base, groups[base]);
        });
        return s;
    }

    function buildGroup(ctx, base, rows) {
        var id = ctx.chartId('lr-' + base.replace(/[^a-z0-9]/gi, ''));
        var s = '';
        var _escLR = (typeof H !== 'undefined' && H.escHtml) ? H.escHtml : (window.ReportHelpers && window.ReportHelpers.escHtml) ? window.ReportHelpers.escHtml : function(v){return String(v==null?'':v).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');};
        s += '<div class="chart-card" style="margin-top:16px; border-left:6px solid #8b5cf6;">' +
            '<div class="chart-card-header" style="background:linear-gradient(135deg,#7c3aed,#8b5cf6);">' +
            _escLR(base) + ' — ' + rows.length + ' cycles</div>';

        // Leak flag: monotonic RSS growth across >=4 cycles
        // Leak signal: ANONYMOUS memory (proc smaps) is the real one — total
        // RSS includes file-backed page cache (weights mmap, CUDA libs) that
        // grows with cache warming, not leaks. Fall back to RSS only when
        // anon data is absent (older runs). Require >= 5% total growth to
        // avoid flagging noise.
        var anonSeries = rows.map(anonTotal).filter(function(v) { return v !== null; });
        var rssSeries = rows.map(rssTotal).filter(function(v) { return v !== null; });
        var leak = false, leakSeries = null, leakLabel = '';
        if (anonSeries.length >= 3) {
            var monotonic = anonSeries.every(function(v, i) { return i === 0 || v >= anonSeries[i - 1] * 0.995; });
            var growth = (anonSeries[anonSeries.length - 1] / anonSeries[0]) - 1;
            if (monotonic && growth >= 0.05) {
                leak = true; leakSeries = anonSeries;
                leakLabel = 'Anonymous memory';
            }
        } else if (rssSeries.length >= 3) {
            var monotonic = rssSeries.every(function(v, i) { return i === 0 || v >= rssSeries[i - 1] * 0.995; });
            var growth = (rssSeries[rssSeries.length - 1] / rssSeries[0]) - 1;
            if (monotonic && growth >= 0.05) {
                leak = true; leakSeries = rssSeries;
                leakLabel = 'Pod RSS (no anon data — may be page cache)';
            }
        }
        // EPP heap growth (Go pprof inuse_space) — require >= 20% growth
        var heapSeries = rows.map(eppHeap).filter(function(v) { return v !== null; });
        var heapLeak = false;
        if (heapSeries.length >= 3) {
            var hMono = heapSeries.every(function(v, i) { return i === 0 || v >= heapSeries[i - 1] * 0.98; });
            var hGrowth = (heapSeries[heapSeries.length - 1] / heapSeries[0]) - 1;
            heapLeak = hMono && hGrowth >= 0.20;
        }
        if (leak) {
            s += '<div style="margin:10px 20px; padding:8px 14px; background:#fef2f2; border:1px solid #fca5a5; ' +
                'border-radius:8px; color:#991b1b; font-size:0.88em;">' +
                '&#9888;&#65039; Possible memory leak: ' + leakLabel + ' grew monotonically across cycles ' +
                '(' + leakSeries[0] + ' MiB &#8594; ' + leakSeries[leakSeries.length - 1] + ' MiB, ' +
                '+' + (((leakSeries[leakSeries.length - 1] / leakSeries[0]) - 1) * 100).toFixed(1) + '%)</div>';
        } else if (anonSeries.length >= 3) {
            var aGrowth = (anonSeries[anonSeries.length - 1] / anonSeries[0]) - 1;
            var aPct = (aGrowth >= 0 ? '+' : '') + (aGrowth * 100).toFixed(1) + '%';
            if (aGrowth < 0.05) {
                s += '<div style="margin:10px 20px; padding:8px 14px; background:#f0fdf4; border:1px solid #86efac; ' +
                    'border-radius:8px; color:#166534; font-size:0.88em;">' +
                    '&#10003; No memory leak: anonymous memory stable across cycles ' +
                    '(' + anonSeries[0] + ' MiB &#8594; ' + anonSeries[anonSeries.length - 1] + ' MiB, ' + aPct + ')</div>';
            } else {
                s += '<div style="margin:10px 20px; padding:8px 14px; background:#fffbeb; border:1px solid #fcd34d; ' +
                    'border-radius:8px; color:#92400e; font-size:0.88em;">' +
                    '&#9888;&#65039; Anonymous memory grew ' + aPct + ' across cycles (not monotonic) — ' +
                    'watch the RSS trend; intermittent growth can still be a slow leak</div>';
            }
        }
        if (heapLeak) {
            s += '<div style="margin:10px 20px; padding:8px 14px; background:#fef2f2; border:1px solid #fca5a5; ' +
                'border-radius:8px; color:#991b1b; font-size:0.88em;">' +
                '&#9888;&#65039; EPP heap growth: inuse_space grew monotonically across cycles ' +
                '(' + heapSeries[0] + ' MB &#8594; ' + heapSeries[heapSeries.length - 1] + ' MB, ' +
                '+' + (((heapSeries[heapSeries.length - 1] / heapSeries[0]) - 1) * 100).toFixed(1) + '%)</div>';
        }

        // Trend charts row. A grid keeps the cards equal-width; chart divs
        // with no data are removed by line() so the remaining charts fill
        // the row instead of leaving gaps.
        s += '<div class="longrun-trend-grid">';
        s += '<div id="' + id + '-ttft"></div>';
        s += '<div id="' + id + '-tps"></div>';
        s += '<div id="' + id + '-rss"></div>';
        s += '<div id="' + id + '-heap"></div>';
        s += '</div>';

        var isBlis = rows.some(blisTel);
        if (isBlis) {
            // Saturation verdict from the composite detector
            var tS = blisTel(rows[rows.length - 1]) || {};
            var satV = (tS.saturation || {}).composite || (tS.saturation || {}).settle;
            if (satV) {
                var satColor = satV === 'OVERLOADED' ? '#b91c1c' :
                               (satV === 'BACKLOGGED' || satV === 'SATURATED') ? '#b45309' : '#166534';
                s += '<div style="margin:10px 20px; padding:8px 14px; background:#fef2f2; border:1px solid #fecaca; ' +
                    'border-radius:8px; color:' + satColor + '; font-size:0.88em; font-weight:600;">' +
                    '\u26A0 Saturation verdict (composite detector): ' + satV +
                    (satV === 'OVERLOADED'
                        ? ' — the cluster cannot sustain this offered load; requests queue faster than they complete.'
                        : ' — load is within the cluster\'s sustainable range.') + '</div>';
            }
            var engBits = [];
            if (tS.blis_cache_hit_rate != null) engBits.push('prefix cache hit <strong>' + (tS.blis_cache_hit_rate * 100).toFixed(1) + '%</strong>');
            if (tS.blis_in_flight_requests_max != null) engBits.push('in-flight peak <strong>' + Math.round(tS.blis_in_flight_requests_max) + '</strong> (mean ' + Math.round(tS.blis_in_flight_requests_mean || 0) + ')');
            if (tS.blis_kv_capacity_tokens_per_replica != null) engBits.push('KV capacity <strong>' + (tS.blis_kv_capacity_tokens_per_replica / 1000).toFixed(0) + 'k tok/replica</strong>');
            // Batch depth and KV-ceiling use make "did we actually load the
            // fleet" visible: 1-2/inst is the latency regime, near the
            // sequence ceiling is saturation.
            var _nInst = tS.instances ? Object.keys(tS.instances).length
                        : (tS.instance_tokens ? Object.keys(tS.instance_tokens).length : 0);
            var _lastR = rows[rows.length - 1] || {};
            var _tokReq = (Number(_lastR.isl) || 0) + (Number(_lastR.osl) || 0);
            if (_nInst && tS.blis_in_flight_requests_mean != null) {
                var _depth = tS.blis_in_flight_requests_mean / _nInst;
                var _depthTxt = 'batch depth <strong>' + _depth.toFixed(1) + '/inst</strong>';
                if (_tokReq > 0 && tS.blis_kv_capacity_tokens_per_replica) {
                    var _allow = tS.blis_kv_capacity_tokens_per_replica / _tokReq;
                    if (_allow > 0) {
                        _depthTxt += ' (<strong>' + (100 * _depth / _allow).toFixed(1) +
                            '% of KV ceiling</strong>, &asymp;' + Math.round(_allow) +
                            ' seq/inst)';
                    }
                }
                engBits.push(_depthTxt);
            }
            if (tS.blis_gateway_queue_delay_p90_ms != null && tS.blis_gateway_queue_delay_p90_ms > 0) engBits.push('gateway queue p90 ' + tS.blis_gateway_queue_delay_p90_ms.toFixed(0) + 'ms');
            if (engBits.length) {
                s += '<div style="margin:0 20px 10px; padding:8px 14px; background:#f0fdf4; border:1px solid #bbf7d0; ' +
                    'border-radius:8px; color:#166534; font-size:0.85em;">Engine: ' + engBits.join(' &middot; ') + '</div>';
            }
            // TTFT composition headline: queue wait vs prefill compute
            var t0 = blisTel(rows[rows.length - 1]) || {};
            if (t0.queue_share_pct != null) {
                var qsColor = t0.queue_share_pct > 70 ? '#b91c1c' : (t0.queue_share_pct > 40 ? '#92400e' : '#166534');
                s += '<div style="margin:10px 20px; padding:8px 14px; background:#f8fafc; border:1px solid #cbd5e1; ' +
                    'border-radius:8px; color:' + qsColor + '; font-size:0.88em;">' +
                    '&#9201; TTFT composition: <strong>' + t0.queue_share_pct + '% queue wait</strong> (' +
                    (100 - t0.queue_share_pct) + '% prefill compute). ' +
                    (t0.queue_share_pct > 70 ? 'The cluster is queue-bound — TTFT improves with more replicas or admission control, not faster GPUs.'
                     : t0.queue_share_pct > 40 ? 'Mixed: queueing and prefill both contribute.'
                     : 'Compute-bound — TTFT tracks prefill speed.') + '</div>';
            }
            // Simulated run: no GPU pods to profile — the simulator's own
            // telemetry replaces the GPU panels
            var ts = (blisTel(rows[rows.length - 1]) || {}).trace_stats;
            var tsNote = ts ? (' <strong>' + ts.kept + ' of ' + (ts.kept + ts.dropped_over_budget) +
                ' trace requests servable</strong> — ' + ts.dropped_over_budget + ' exceed the model\'s ' +
                ts.max_input_tokens.toLocaleString() + '-token context budget and are dropped at conversion (they would 400 on a real deployment).') : '';
            s += '<div class="chart-card-header" style="background:linear-gradient(135deg,#0d9488,#2dd4bf); font-size:0.9em; margin:14px 20px 0;">Simulated Routing — requests served per instance (BLIS)</div>';
            s += '<div style="margin:0 20px 6px; color:#475569; font-size:0.82em; line-height:1.5;">' +
                '<strong>How it\'s measured:</strong> per-request <code>instance</code> from the simulator\'s Result — which simulated instance the embedded llm-d router sent each request to. Colour is <strong>&times; fair share</strong> (1.00 = an even split; &ge;1.5&times; = hotspot, &le;0.5&times; = starved). Concentration exposes routing/affinity skew exactly like the pod-share heatmap does on real runs.' + tsNote +
                '</div>';
            s += '<div id="' + id + '-pods-activity" style="margin:0 20px 8px; width:calc(100% - 40px);"></div>';
            s += '<div class="chart-card-header" style="background:linear-gradient(135deg,#0891b2,#22d3ee); font-size:0.9em; margin:14px 20px 0;">Work Distribution — % of cluster token work per instance (BLIS)</div>';
            s += '<div style="margin:0 20px 6px; color:#475569; font-size:0.82em; line-height:1.5;">' +
                '<strong>How it\'s measured:</strong> <code>instance\'s (prompt + output) tokens ÷ cluster tokens</code> per cycle — how the workload\'s actual processing is split across simulated instances, the direct analog of the pod GPU-work share on real runs. Colour is <strong>&times; fair share</strong>: 1.00 = exact fair share, &ge;1.5&times; hotspot, &le;0.5&times; starved.' +
                '</div>';
            s += '<div id="' + id + '-pods-share" style="margin:0 20px 8px; width:calc(100% - 40px);"></div>';
            s += '<div class="chart-card-header" style="background:linear-gradient(135deg,#0d9488,#2dd4bf); font-size:0.9em; margin:14px 20px 0;">Instance Occupancy — request residence timeline (BLIS)</div>';
            s += '<div style="margin:0 20px 6px; color:#475569; font-size:0.82em; line-height:1.5;">' +
                '<strong>How it\'s measured:</strong> each bar is one request\'s residence (arrival &#8594; completion) on its instance\'s row — the simulated analog of the GPU-busy view on real runs. Burst arrivals show as stacked bars at the window start.' +
                '</div>';
            s += '<div id="' + id + '-blis-occupancy" style="margin:0 20px 8px; width:calc(100% - 40px);"></div>';
            s += '<div class="chart-card-header" style="background:linear-gradient(135deg,#7c3aed,#a78bfa); font-size:0.9em; margin:14px 20px 0;">Per-Request Latency — latest cycle (BLIS replay)</div>';
            s += '<div style="margin:0 20px 6px; color:#475569; font-size:0.82em; line-height:1.5;">' +
                '<strong>How it\'s measured:</strong> per-request <code>ttft_us</code> against arrival time from the replayed trace — burst arrivals queueing behind prefill show as latency spikes.' +
                '</div>';
            s += '<div id="' + id + '-blis-scatter" style="margin:0 20px 8px; width:calc(100% - 40px);"></div>';
        } else {
        // Pod activity distribution — which pods actually served load.
        // Concentration (few lit rows while the fleet idles) exposes
        // routing/affinity skew, the hidden cause of batched-decode
        // slowdowns.
        s += '<div class="chart-card-header" style="background:linear-gradient(135deg,#0d9488,#2dd4bf); font-size:0.9em; margin:14px 20px 0;">GPU Utilization — % of the profile window each pod\'s GPU was busy (500 engine steps)</div>';
        s += '<div style="margin:0 20px 6px; color:#475569; font-size:0.82em; line-height:1.5;">' +
            '<strong>How it\'s measured:</strong> <code>Σ(CUDA kernel durations) ÷ (trace window span)</code> — the fraction of time each pod\'s GPU had work (same semantics as nvidia-smi GPU-UTIL, not SM occupancy). ' +
            'Straggler pods (little traffic) are computed over the profiling-load window for comparability.' +
            '</div>';
        s += '<div id="' + id + '-pods-activity" style="margin:0 20px 8px; width:calc(100% - 40px);"></div>';
        s += '<div class="chart-card-header" style="background:linear-gradient(135deg,#0891b2,#22d3ee); font-size:0.9em; margin:14px 20px 0;">Work Distribution — % of cluster GPU work per pod</div>';
        s += '<div style="margin:0 20px 6px; color:#475569; font-size:0.82em; line-height:1.5;">' +
            '<strong>How it\'s measured:</strong> <code>pod\'s kernel time ÷ cluster kernel time</code> — how the cluster\'s actual GPU work is split across pods. Colour is <strong>&times; fair share</strong>: 1.00 = exact fair share, &ge;1.5&times; hotspot, &le;0.5&times; starved.' +
            '</div>';
        s += '<div id="' + id + '-pods-share" style="margin:0 20px 8px; width:calc(100% - 40px);"></div>';
        s += '<div style="margin:0 20px 12px; color:#475569; font-size:0.8em; line-height:1.5;">' +
            '<strong>Blank cell = no profiler sample in that cycle</strong> (the trace export missed that pod), ' +
            'not an idle pod and not zero requests. For request routing, use the per-pod server counters, not this GPU-work view.' +
            '</div>';
        }

        // Per-cycle table
        var tblId = id + '-tbl';
        s += '<table class="results-table" id="' + tblId + '" style="font-size:0.82em; margin:8px 20px; width:calc(100% - 40px);">' +
            (function() {
                var cols = [['Cycle', 'num'], ['ISL', 'num'], ['OSL', 'num'], ['Users', 'num'],
                            ['Hit %', 'num'], ['TTFT p90', 'num'], ['TTFT p95', 'num'], ['TTFT p99', 'num'],
                            ['ITL p90', 'num'], ['ITL p95', 'num'], ['ITL p99', 'num'], ['Tokens/s', 'num'],
                            ['Sched p95', 'num'], ['Queue %', 'num'], ['Preempt', 'num'], ['SLO %', 'num'], ['Cache %', 'num'], ['InFlight', 'num'],
                            ['Pod RSS', 'num'], ['Anon', 'num'], ['EPP Heap', 'num'], ['Pod CPU', 'num'],
                            ['Pods used', 'num'], ['Trace samples', 'num'], ['Status', 'str']];
                var h = '<tr>';
                cols.forEach(function(c, i) {
                    h += '<th style="cursor:pointer;" onclick="sortReportTable(\'' + tblId + '\',' + i +
                         ',\'' + c[1] + '\')">' + c[0] + ' &#x21C5;</th>';
                });
                return h + '</tr>';
            })();
        rows.forEach(function(r) {
            var c = tc(r), m = mj(r);
            var rss = rssTotal(r), cpu = cpuTotal(r);
            var ok = r.status === 'completed' || m.success;
            s += '<tr>' +
                '<td style="font-weight:600;" data-val="' + r._cycle + '">' + _escLR(r.config_name || ('#' + r._cycle)) + '</td>' +
                '<td data-val="' + (c.isl || 0) + '">' + (c.isl != null ? c.isl : '—') + '</td>' +
                '<td data-val="' + (c.osl || 0) + '">' + (c.osl != null ? c.osl : '—') + '</td>' +
                '<td data-val="' + (c.num_users || 0) + '">' + (c.num_users != null ? c.num_users : '—') + '</td>' +
                '<td data-val="' + (c.prefix_cache_hit_pct || 0) + '">' + (c.prefix_cache_hit_pct != null ? c.prefix_cache_hit_pct : '—') + '</td>' +
                '<td data-val="' + (r.ttft_p90 || 0) + '">' + (r.ttft_p90 != null ? fmt(r.ttft_p90, 0) + 'ms' : '—') + '</td>' +
                '<td data-val="' + (r.ttft_p95 || 0) + '">' + (r.ttft_p95 != null ? fmt(r.ttft_p95, 0) + 'ms' : '—') + '</td>' +
                '<td data-val="' + (r.ttft_p99 || 0) + '">' + (r.ttft_p99 != null ? fmt(r.ttft_p99, 0) + 'ms' : '—') + '</td>' +
                '<td data-val="' + (r.itl_p90 || 0) + '">' + (r.itl_p90 != null ? fmt(r.itl_p90, 1) + 'ms' : '—') + '</td>' +
                '<td data-val="' + (r.itl_p95 || 0) + '">' + (r.itl_p95 != null ? fmt(r.itl_p95, 1) + 'ms' : '—') + '</td>' +
                '<td data-val="' + (r.itl_p99 || 0) + '">' + (r.itl_p99 != null ? fmt(r.itl_p99, 1) + 'ms' : '—') + '</td>' +
                '<td data-val="' + (tokPerSec(r) || 0) + '">' + (tokPerSec(r) != null ? fmt(tokPerSec(r), 0) : '—') + '</td>' +
                (function(m2){
                    var am = m2.additional_metrics || {};
                    var pm = m2.prometheus_metrics || {};
                    function cell(val, fmtFn){ return '<td data-val="' + (val != null ? val : 0) + '">' + (val != null ? fmtFn(val) : '—') + '</td>'; }
                    // Sched p95: BLIS-only (real runs expose no per-request
                    // scheduling-delay breakdown). Queue %: BLIS share OR
                    // real vLLM queue-time/TTFT ratio — the same TTFT
                    // composition signal from the engine histograms.
                    var queue = am.queue_share_pct;
                    if (queue == null && pm.vllm_queue_time_rate && pm.vllm_ttft_sum_rate) {
                        var qt = pm.vllm_queue_time_rate.avg, ts = pm.vllm_ttft_sum_rate.avg;
                        if (qt != null && ts != null && ts > 0) queue = Math.round(1000 * qt / ts) / 10;
                    }
                    // Preempt: BLIS count OR real vLLM preemption rate
                    var preempt = (am.blis_preemptions != null) ? am.blis_preemptions
                        : (pm.vllm_preemptions_rate && pm.vllm_preemptions_rate.avg != null
                            ? pm.vllm_preemptions_rate.avg : null);
                    // Cache %: BLIS engine report OR real hits/queries ratio
                    var cache = am.blis_cache_hit_rate;
                    if (cache == null && pm.blis_cache_hit_ratio && pm.blis_cache_hit_ratio.avg != null) {
                        cache = Number(pm.blis_cache_hit_ratio.avg);
                    } else if (cache == null && pm.vllm_prefix_cache_hits_rate && pm.vllm_prefix_cache_queries_rate) {
                        var h = pm.vllm_prefix_cache_hits_rate.avg, q = pm.vllm_prefix_cache_queries_rate.avg;
                        if (h != null && q > 0) cache = h / q;
                    }
                    // InFlight: BLIS max OR real running max
                    var inflight = am.blis_in_flight_requests_max;
                    if (inflight == null && pm.vllm_requests_running) inflight = pm.vllm_requests_running.max;
                    return cell(am.blis_sched_p95, function(v){return fmt(v,0)+'ms';}) +
                           cell(queue, function(v){return v+'%';}) +
                           cell(preempt, function(v){return v;}) +
                           cell(am.blis_slo_attainment, function(v){return Math.round(v*100)+'%';}) +
                           cell(cache, function(v){return (v*100).toFixed(1)+'%';}) +
                           cell(inflight, function(v){return Math.round(v);});
                })(mj(r)) +
                '<td data-val="' + (rss || 0) + '">' + (rss != null ? (rss / 1024).toFixed(1) + ' GiB' : '—') + '</td>' +
                '<td data-val="' + (anonTotal(r) || 0) + '">' + (anonTotal(r) != null ? (anonTotal(r) / 1024).toFixed(1) + ' GiB' : '—') + '</td>' +
                '<td data-val="' + (eppHeap(r) || 0) + '">' + (eppHeap(r) != null ? fmt(eppHeap(r), 1) + ' MB' : '—') + '</td>' +
                '<td data-val="' + (cpu || 0) + '">' + (cpu != null ? fmt(cpu, 0) + 'm' : '—') + '</td>' +
                '<td data-val="' + (usedPods(r) == null ? -1 : usedPods(r)) + '">' +
                    (usedPods(r) == null ? '—' : usedPods(r) + '/' + fleetSize(rows)) + '</td>' +
                '<td data-val="' + activePods(r) + '">' + activePods(r) + '/' + fleetSize(rows) + '</td>' +
                '<td data-val="' + (ok ? 'completed' : 'failed') + '">' + (ok ? '<span style="color:#16a34a;">&#10003;</span>' :
                    '<span style="color:#dc2626;">&#10007;</span>') + '</td></tr>';
        });
        s += '</table></div>';
        return s;
    }

    function render(data, ctx) {
        if (typeof Plotly === 'undefined') return;
        var rows = cycles(data);
        var groups = byBase(rows);

        Object.keys(groups).forEach(function(base) {
            var id = ctx.chartId('lr-' + base.replace(/[^a-z0-9]/gi, ''));
            var rs = groups[base];
            var xs = rs.map(function(r) { return '#' + r._cycle; });

            function line(elId, ys, title, color, unit) {
                var el = document.getElementById(elId);
                if (!el) return;
                var hasData = ys.some(function(v) { return v !== null; });
                if (!hasData) {
                    // drop the empty cell so the others fill the row
                    if (el.parentNode) el.parentNode.removeChild(el);
                    return;
                }
                Plotly.newPlot(el, [{
                    x: xs, y: ys, type: 'scatter', mode: 'lines+markers',
                    marker: { color: color }, line: { color: color }
                }], {
                    margin: { l: 55, r: 15, t: 30, b: 30 },
                    title: { text: title, font: { size: 12 } },
                    // one tick per cycle — Plotly thins labels by default
                    // (2, 4, 6 …) which hides individual data points
                    xaxis: {
                        title: 'cycle',
                        tickmode: 'array',
                        tickvals: xs,
                        ticktext: xs.map(function (v) { return String(v).replace('#', ''); }),
                        tickangle: xs.length > 12 ? -45 : 0,
                        tickfont: { size: xs.length > 12 ? 9 : 11 },
                        automargin: true
                    },
                    yaxis: { title: unit },
                    plot_bgcolor: '#fff', height: 240
                }, { displayModeBar: false, responsive: true });
                // Charts built in a hidden pane get a 0/odd width; resize
                // once layout settles and again on the next frame
                requestAnimationFrame(function() {
                    try { Plotly.Plots.resize(el); } catch (e) {}
                });
            }

            line(id + '-ttft', rs.map(function(r) { return r.ttft_p90 || null; }),
                 'TTFT p90 (ms) — drift check', '#2563eb', 'ms');
            line(id + '-ttft-p95', rs.map(function(r) { return r.ttft_p95 || null; }),
                 'TTFT p95 (ms) — exploration cost', '#7c3aed', 'ms');
            line(id + '-ttft-p99', rs.map(function(r) { return r.ttft_p99 || null; }),
                 'TTFT p99 (ms) — tail check', '#dc2626', 'ms');
            line(id + '-tps', rs.map(function(r) { return tokPerSec(r); }),
                 'Token Throughput (tok/s)', '#059669', 'tok/s');
            line(id + '-rss', rs.map(function(r) { return rssTotal(r); }),
                 'Total Pod RSS (MiB) — leak check', '#dc2626', 'MiB');
            line(id + '-heap', rs.map(function(r) { return eppHeap(r); }),
                 'EPP Heap inuse (MB) — Go pprof', '#ea580c', 'MB');

            // Simulated runs: render the simulator's telemetry instead of
            // the GPU heatmaps (there are no pods to profile)
            if (rs.some(blisTel)) {
                (function() {
                    // 1. Routing heatmap: requests per instance per cycle
                    var instSeen = {};
                    rs.forEach(function(r) {
                        var t = blisTel(r);
                        ['instances', 'instance_tokens'].forEach(function(k) {
                            if (t && t[k]) Object.keys(t[k]).forEach(function(i) { instSeen[i] = 1; });
                        });
                        if (t && t.instance_report) Object.keys(t.instance_report).forEach(function(i) { instSeen[i] = 1; });
                    });
                    var _instNum = function(i) { var m = /(\d+)/.exec(String(i)) ; return m ? parseInt(m[1], 10) : 0; };
                    var insts = Object.keys(instSeen).sort(function(a, b) {
                        var d = _instNum(a) - _instNum(b); return d !== 0 ? d : String(a).localeCompare(String(b));
                    });
                    var _instH = Math.max(220, insts.length * 22 + 90);
                    var heatLayout = {
                        margin: { l: 70, r: 15, t: 8, b: 48 },
                        xaxis: {
                            title: 'cycle', dtick: 1,
                            tickfont: { size: 8, family: 'monospace' },
                            tickangle: rs.length > 20 ? -45 : 0, automargin: true
                        },
                        yaxis: { automargin: true, tickfont: H.MONO_9 },
                        plot_bgcolor: '#fff',
                        height: _instH
                    };
                    var heatOpts = { displayModeBar: false, responsive: true };
                    var elR = document.getElementById(id + '-pods-activity');
                    if (elR && insts.length) {
                        // x fair share keeps the panel comparable across
                        // instance counts: 1.00 = the router split traffic
                        // exactly evenly. Raw counts ride in customdata.
                        var zR = [], cR = [];
                        insts.forEach(function(i) {
                            var zr = [], cr = [];
                            rs.forEach(function(r) {
                                var t = blisTel(r), v = null, tot = 0;
                                if (t && t.instances && t.instances[i] != null) v = t.instances[i];
                                else if (t && t.instance_report && t.instance_report[i]) {
                                    v = t.instance_report[i].completed_requests != null
                                        ? t.instance_report[i].completed_requests : null;
                                }
                                if (t && t.instances) {
                                    Object.keys(t.instances).forEach(function(k) { tot += t.instances[k] || 0; });
                                } else if (t && t.instance_report) {
                                    Object.keys(t.instance_report).forEach(function(k) {
                                        tot += (t.instance_report[k].completed_requests || 0);
                                    });
                                }
                                if (v == null || !tot) { zr.push(null); cr.push(null); return; }
                                zr.push(Math.round(100 * v * insts.length / tot) / 100);
                                cr.push(v);
                            });
                            zR.push(zr); cR.push(cr);
                        });
                        Plotly.newPlot(elR, [{
                            x: xs, y: insts, z: zR, type: 'heatmap',
                            colorscale: 'Reds', customdata: cR,
                            colorbar: { title: { text: 'x fair share', side: 'right' }, thickness: 12 },
                            zmin: 0.5, zmax: 1.5,
                            hovertemplate: '%{y} @ %{x}<br>%{customdata} requests &middot; %{z:.2f}x fair share<extra></extra>',
                            xgap: 1, ygap: 1
                        }], JSON.parse(JSON.stringify(heatLayout)), heatOpts);
                    } else if (elR) {
                        elR.innerHTML = '<div style="padding:18px; color:#64748b; font-size:0.88em; text-align:center;">' +
                            'No routing telemetry recorded for this run (cycles saved before the BLIS report integration).</div>';
                    }

                    // 2. Work distribution: % of fleet token work per instance
                    //    (fallback: request-count share for cycles saved
                    //    before token counts were persisted)
                    var elS = document.getElementById(id + '-pods-share');
                    if (elS && insts.length) {
                        var zW = insts.map(function(i) {
                            return rs.map(function(r) {
                                var t = blisTel(r);
                                if (!t) return null;
                                // Full per-instance token totals (all requests)
                                if (t.instance_tokens) {
                                    var tot0 = 0;
                                    Object.keys(t.instance_tokens).forEach(function(k) { tot0 += t.instance_tokens[k] || 0; });
                                    var mine0 = t.instance_tokens[i] || 0;
                                    if (tot0 > 0) return Math.round(1000 * mine0 / tot0) / 10;
                                }
                                if (!t.per_request) return null;
                                var mine = 0, total = 0, hasTok = false;
                                t.per_request.forEach(function(p) {
                                    var w = (p.prompt_tokens != null)
                                        ? (p.prompt_tokens + p.output_tokens) : null;
                                    if (w != null) { hasTok = true; total += w; if (p.instance === i) mine += w; }
                                });
                                if (hasTok && total > 0) return Math.round(1000 * mine / total) / 10;
                                // fallback: request-count share
                                var n = (t.instances && t.instances[i]) || 0;
                                var tot = 0;
                                Object.keys(t.instances || {}).forEach(function(k) { tot += t.instances[k]; });
                                return tot > 0 ? Math.round(1000 * n / tot) / 10 : null;
                            });
                        });
                        var zWr = zW.map(function(row) {
                            return row.map(function(v) {
                                return v == null ? null
                                    : Math.round(10 * v * insts.length / 100) / 10;
                            });
                        });
                        Plotly.newPlot(elS, [{
                            x: xs, y: insts, z: zWr, type: 'heatmap',
                            colorscale: 'Reds', customdata: zW,
                            colorbar: { title: { text: 'x fair share', side: 'right' }, thickness: 12 },
                            zmin: 0.5, zmax: 1.5,
                            hovertemplate: '%{y} @ %{x}<br>%{customdata:.1f}% of cluster work &middot; %{z:.2f}x fair share<extra></extra>',
                            xgap: 1, ygap: 1
                        }], JSON.parse(JSON.stringify(heatLayout)), heatOpts);
                    } else if (elS) {
                        elS.innerHTML = '<div style="padding:18px; color:#64748b; font-size:0.88em; text-align:center;">' +
                            'No work-distribution telemetry recorded for this run.</div>';
                    }

                    // cycles carrying per-request telemetry (shared by the
                    // occupancy and scatter panels — defined before first use)
                    var withRows = rs.filter(function(r) { var t = blisTel(r); return t && t.per_request && t.per_request.length; });
                    // 2b. Instance occupancy: per-request residence Gantt
                    //     (arrival -> completion on the instance's row).
                    //     Heatmap bucketing degenerated on sparse replays
                    //     (14 survivors all arrive in the first seconds —
                    //     one lit column); bars read at any density.
                    var elO = document.getElementById(id + '-blis-occupancy');
                    if (elO && withRows.length) {
                        var occSrc = withRows[withRows.length - 1];
                        var tOcc = blisTel(occSrc);
                        var reqs = tOcc.per_request;
                        var palette = ['#2563eb', '#dc2626', '#059669', '#d97706', '#7c3aed', '#0891b2', '#db2777', '#65a30d'];
                        var gTraces = insts.map(function(i, yi) {
                            var rs = reqs.filter(function(p) { return p.instance === i; });
                            return {
                                x: [].concat.apply([], rs.map(function(p) { return [p.arrival_s, p.arrival_s + p.e2e_ms / 1000.0, null]; })),
                                y: [].concat.apply([], rs.map(function() { return [i, i, null]; })),
                                mode: 'lines', type: 'scatter', name: i,
                                line: { color: palette[yi % palette.length], width: 5 },
                                hoverinfo: 'skip',
                                showlegend: false
                            };
                        });
                        // hover markers per request
                        gTraces.push({
                            x: reqs.map(function(p) { return p.arrival_s; }),
                            y: reqs.map(function(p) { return p.instance; }),
                            mode: 'markers', type: 'scatter', name: 'requests',
                            marker: { size: 8, color: '#0f172a', symbol: 'circle' },
                            text: reqs.map(function(p) {
                                // session ids look like
                                // 'concurrency_W3-burst_user_32_round_5_...'
                                var sess = String(p.session || '');
                                var m = /concurrency_([^_]+)_user_(\d+)/.exec(sess);
                                var label = m ? (m[1] + ' · user ' + m[2]) : sess;
                                return label + ' · TTFT ' + p.ttft_ms.toFixed(0) + 'ms · ' +
                                    (p.e2e_ms / 1000).toFixed(2) + 's residence';
                            }),
                            hovertemplate: '%{text}<extra>%{y}</extra>',
                            showlegend: false
                        });
                        var tMaxG = 0;
                        reqs.forEach(function(p) { tMaxG = Math.max(tMaxG, p.arrival_s + p.e2e_ms / 1000.0); });
                        Plotly.newPlot(elO, gTraces, {
                            margin: { l: 70, r: 15, t: 8, b: 40 },
                            xaxis: { title: 'time (s)', gridcolor: '#e2e8f0' },
                            yaxis: { automargin: true, tickfont: H.MONO_9, categoryorder: 'category ascending' },
                            plot_bgcolor: '#fff', height: Math.max(180, insts.length * 24 + 70)
                        }, { displayModeBar: false, responsive: true });
                    } else if (elO) {
                        elO.innerHTML = '<div style="padding:18px; color:#64748b; font-size:0.88em; text-align:center;">' +
                            'No per-request telemetry recorded for this run.</div>';
                    }

                    // 3. Per-request TTFT scatter from the latest cycle with rows
                    var elS = document.getElementById(id + '-blis-scatter');
                    if (elS && withRows.length) {
                        var last = withRows[withRows.length - 1];
                        var t = blisTel(last);
                        var instColors = {};
                        var palette = ['#2563eb', '#dc2626', '#059669', '#d97706', '#7c3aed', '#0891b2', '#db2777', '#65a30d'];
                        var traces = {};
                        t.per_request.forEach(function(p) {
                            (traces[p.instance] = traces[p.instance] || []).push(p);
                        });
                        var data = Object.keys(traces).map(function(i, idx) {
                            return {
                                x: traces[i].map(function(p) { return p.arrival_s; }),
                                y: traces[i].map(function(p) { return p.ttft_ms; }),
                                mode: 'markers', type: 'scatter', name: i,
                                marker: { size: 6, color: palette[idx % palette.length], opacity: 0.75 },
                                text: traces[i].map(function(p) { return p.session; }),
                                hovertemplate: '%{text} @ %{x}s<br>TTFT %{y:.0f}ms<extra>' + i + '</extra>'
                            };
                        });
                        var fate = t.fate || {};
                        Plotly.newPlot(elS, data, {
                            margin: { l: 55, r: 15, t: 30, b: 40 },
                            title: { text: 'TTFT vs arrival — cycle #' + last._cycle +
                                     ' (' + (fate.completed || 0) + ' completed, ' +
                                     (((fate.dropped || {}).unservable != null) ? (fate.dropped.unservable + ' unservable, ') : '') +
                                     (t.per_request.length) + ' shown)', font: { size: 12 } },
                            xaxis: { title: 'arrival (s)' },
                            yaxis: { title: 'TTFT (ms)' },
                            plot_bgcolor: '#fff', height: 280,
                            showlegend: Object.keys(traces).length > 1 && Object.keys(traces).length <= 8
                        }, { displayModeBar: false, responsive: true });
                    } else if (elS) {
                        elS.innerHTML = '<div style="padding:18px; color:#64748b; font-size:0.88em; text-align:center;">' +
                            'No per-request telemetry recorded for this run.</div>';
                    }
                })();
                return; // skip the GPU heatmaps below — no pods exist
            }

            // Two honest views of pod GPU activity:
            //   1. UTILIZATION — % of the benchmark each pod's GPU spent
            //      executing kernels (GPU-ms / test duration). Answers
            //      "did the GPUs work hard?" (run 173: ~4% = hardly).
            //   2. SHARE — % of the cluster's total GPU work per pod.
            //      Answers "which pods did the work?" (concentration).
            // NOTE: 'Teal' is not a valid plotly-2.35 colorscale — it
            // silently fell back to the default scale where 0 = DARK
            // BLUE, painting idle pods as the heaviest. YlGnBu is valid
            // and reads light at 0, dark at max.
            (function() {
                var pods = fleetPods(rs);
                if (pods.length < 2) return;
                var yLabels = pods.map(function(p) { return p.replace(/^aggregated-|^prefill-|^decode-/, ''); });
                var xsA = rs.map(function(r) { return '#' + r._cycle; });
                var heatLayout = {
                    margin: { l: 70, r: 15, t: 8, b: 48 },
                    xaxis: {
                        title: 'cycle',
                        dtick: 1,
                        tickfont: { size: 8, family: 'monospace' },
                        tickangle: rs.length > 20 ? -45 : 0,
                        automargin: true
                    },
                    yaxis: { automargin: true, tickfont: H.MONO_9 },
                    plot_bgcolor: '#fff',
                    height: Math.max(180, pods.length * 24 + 60)
                };
                var heatOpts = { displayModeBar: false, responsive: true };

                function podGpuMs(r, p) {
                    var t = torchPods(r).filter(function(x) { return x.pod === p; })[0];
                    return (t && t.kernel_count) ? (t.total_cuda_ms || 0) : 0;
                }

                // 1. Utilization: GPU-ms / the PROFILE WINDOW wall span.
                // The window is the 500 recorded engine steps — NOT the
                // whole benchmark. Dividing window-limited GPU time by the
                // full test duration understated utilization ~6x. Use the
                // recorded window_s when present; for older summaries
                // estimate it as 500 steps x the observed ITL (the decode
                // step interval).
                // Only pods with a RECORDED window_s (trace timestamp span)
                // get a utilization value. Earlier runs deleted traces
                // before the parser recorded the window — estimating it
                // (500 x ITL) produced numbers that contradicted the
                // memory-bound decode physics, so no estimates.
                function windowSec(t) {
                    if (!t) return null;
                    // Force-stopped straggler: its trace window includes
                    // post-load idle time from the export gate (~300s of
                    // waiting), diluting the duty cycle ~30x vs self-stopped
                    // pods (~11s windows). Use the profiling-load window for
                    // these pods so the heatmap stays comparable across pods.
                    if (t.forced_stop && t.load_window_s) return t.load_window_s;
                    return t.window_s || null;
                }
                var elU = document.getElementById(id + '-pods-activity');
                if (elU) {
                    var zU = pods.map(function(p) {
                        return rs.map(function(r) {
                            var t = torchPods(r).filter(function(x) { return x.pod === p; })[0];
                            var w = windowSec(t);
                            return w ? Math.round(1000 * podGpuMs(r, p) / (w * 1000)) / 10 : null;
                        });
                    });
                    var hasAnyWindow = zU.some(function(row) { return row.some(function(v) { return v !== null; }); });
                    if (!hasAnyWindow) {
                        elU.innerHTML = '<div style="padding:18px; color:#64748b; font-size:0.88em; text-align:center;">' +
                            'GPU utilization unavailable for this run — the profile-window duration was not recorded. ' +
                            'Runs after the parser fix record it from trace timestamps.</div>';
                    } else {
                    Plotly.newPlot(elU, [{
                        x: xsA, y: yLabels, z: zU, type: 'heatmap',
                        colorscale: 'Reds',
                        colorbar: { title: { text: '% busy', side: 'right' }, thickness: 12 },
                        zmin: 0, zmax: 100,
                        hovertemplate: '%{y} @ %{x}<br>GPU busy %{z:.1f}% of the profile window<extra></extra>',
                        xgap: 1, ygap: 1
                    }], JSON.parse(JSON.stringify(heatLayout)), heatOpts);
                    }
                }

                // 2. Share of cluster GPU work
                var elS = document.getElementById(id + '-pods-share');
                if (elS) {
                    // Same semantic as the BLIS panel: x fair share, so a
                    // balanced fleet reads pale in both views and only real
                    // concentration turns red.
                    // A pod with no usable profiler sample in a cycle must be
                    // a BLANK cell, not 0%. A 0% share reads as "this pod did
                    // no work", which is false: the trace export can miss a
                    // pod entirely (force-stopped straggler) while the router
                    // still sent it requests. Only a recorded window is a
                    // sample; everything else is null so Plotly leaves the
                    // cell empty.
                    function shareSample(r, p) {
                        var t = torchPods(r).filter(function(x) { return x.pod === p; })[0];
                        if (!t || !t.kernel_count) return null;
                        return windowSec(t) ? t : null;
                    }
                    var zS = pods.map(function(p) {
                        return rs.map(function(r) {
                            var t = shareSample(r, p);
                            if (!t) return null;
                            var fleetMs = fleetGpuMs(r);
                            if (!(fleetMs > 0)) return null;
                            var pct = 1000 * (t.total_cuda_ms || 0) / fleetMs;
                            return Math.round(10 * pct * pods.length / 100) / 10;
                        });
                    });
                    var cS = pods.map(function(p) {
                        return rs.map(function(r) {
                            var t = shareSample(r, p);
                            if (!t) return null;
                            var fleetMs = fleetGpuMs(r);
                            return fleetMs > 0 ? Math.round(1000 * (t.total_cuda_ms || 0) / fleetMs) / 10 : null;
                        });
                    });
                    Plotly.newPlot(elS, [{
                        x: xsA, y: yLabels, z: zS, type: 'heatmap',
                        colorscale: 'Reds', customdata: cS,
                        colorbar: { title: { text: 'x fair share', side: 'right' }, thickness: 12 },
                        zmin: 0.5, zmax: 1.5,
                        hovertemplate: '%{y} @ %{x}<br>%{customdata:.1f}% of cluster GPU work &middot; %{z:.2f}x fair share<extra></extra>',
                        xgap: 1, ygap: 1
                    }], JSON.parse(JSON.stringify(heatLayout)), heatOpts);
                }
            })();
        });
    }

    ReportTabs.register({
        id: 'long-run',
        label: 'Long Run',
        icon: '&#128260;',
        position: 'after:configurations',
        build: build,
        render: render
    });
})();
