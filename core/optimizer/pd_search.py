"""Steps 4-7: PD split search — feasible splits, pareto, validation."""

from typing import List


from core.optimizer.config import FeasibleSplit

class PDSearchMixin:
    """Mixin providing PD search methods for RecipeOptimizer."""

    def _select_tp_pairs(self):
        """
        Select (prefill_tp, decode_tp) pairs to test in Step 7.

        Builds the cross-product of the top-N prefill TPs and top-N decode TPs,
        then deduplicates.  N is controlled by config.tp_pair_top_n (1=fast, 2=thorough).
        """
        use_ttft = self.config.objective == 'ttft'
        top_n = self.config.tp_pair_top_n

        # Rank prefill TPs: by TTFT (lower=better) for ttft objective, by TPSG otherwise
        if use_ttft:
            prefill_ranked = sorted(self.prefill_tp_results, key=lambda r: r['ttft_p90'] or float('inf'))
        else:
            prefill_ranked = sorted(self.prefill_tp_results, key=lambda r: r['tpsg'], reverse=True)
        # Rank decode TPs: always by TPSG (decode throughput efficiency)
        decode_ranked = sorted(self.decode_tp_results, key=lambda r: r['tpsg'], reverse=True)

        top_prefill = [r['tp'] for r in prefill_ranked[:top_n]]
        top_decode = [r['tp'] for r in decode_ranked[:top_n]]

        prefill_metric = "TTFT" if use_ttft else "TPSG"
        self.log(f"  Top-{top_n} prefill TPs (by {prefill_metric}): {top_prefill}", 'info')
        self.log(f"  Top-{top_n} decode TPs (by TPSG): {top_decode}", 'info')

        # Cross-product of top-N × top-N, deduplicated, primary pair first.
        # Asymmetric TP (prefill TP ≠ decode TP) is supported by NIXL in both
        # directions but disabled by default to reduce search space.
        seen = set()
        skipped = []
        self._selected_tp_pairs = []

        # Primary pair: best prefill × best decode (always first)
        primary = (top_prefill[0], top_decode[0])

        allow_asymmetric = getattr(self.config, 'allow_asymmetric_tp', False)
        allow_decode_gt = getattr(self.config, 'asymmetric_allow_decode_gt_prefill', True)
        allow_prefill_gt = getattr(self.config, 'asymmetric_allow_prefill_gt_decode', True)
        skip_tp16 = getattr(self.config, 'skip_tp16', True)
        # MLA models (kv_lora_rank, e.g. DeepSeek/GLM-DSA) replicate the latent
        # KV across TP ranks: per-engine KV = per-GPU blocks x TP, so a
        # heterogeneous P/D TP pair fails the NIXL handshake assertion
        # ("KV cache sizes must match between P and D when replicated") on
        # upstream vLLM images — the engine core dies on the first transfer.
        # Allowed by default for images with heterogeneous MLA TP support
        # (e.g. quay.io/bbenshab/vllm:llm-d-cuda-asym-mla); opt back into the
        # skip via Advanced Settings -> skip-asymmetric-mla-tp.
        is_mla = getattr(self, '_is_mla_model', False)
        adv = getattr(self.config, 'advanced_vllm', None) or {}
        skip_asym_mla = (adv.get('skip_asymmetric_mla_tp') or {}).get('mode') == 'on'
        all_pairs = [primary] + [(ptp, dtp) for ptp in top_prefill for dtp in top_decode if (ptp, dtp) != primary]
        for ptp, dtp in all_pairs:
            if (ptp, dtp) in seen:
                continue
            seen.add((ptp, dtp))
            if skip_tp16 and (ptp == 16 or dtp == 16):
                skipped.append((ptp, dtp))
                continue
            if ptp != dtp:
                if is_mla and skip_asym_mla:
                    skipped.append((ptp, dtp))
                    continue
                if not allow_asymmetric:
                    skipped.append((ptp, dtp))
                    continue
                if dtp > ptp and not allow_decode_gt:
                    skipped.append((ptp, dtp))
                    continue
                if ptp > dtp and not allow_prefill_gt:
                    skipped.append((ptp, dtp))
                    continue
            self._selected_tp_pairs.append((ptp, dtp))

        if skipped:
            skipped_str = ', '.join(f'(PTP={p}, DTP={d})' for p, d in skipped)
            self.log(f"  Skipped {len(skipped)} TP pairs", 'info')
            self.log(f"     Affected: [{skipped_str}]", 'info')
            if is_mla and skip_asym_mla:
                self.log("     Asymmetric pairs skipped for MLA model (kv_lora_rank): "
                         "upstream vLLM images crash the decode engine on the first "
                         "NIXL transfer. Disable 'skip-asymmetric-mla-tp' in Advanced "
                         "Settings when using an image with heterogeneous MLA TP "
                         "support (e.g. quay.io/bbenshab/vllm:llm-d-cuda-asym-mla).", 'info')
            self.log("     Pairs skipped by 'Skip TP16' or asymmetric TP filters "
                     "(adjust in Test Config to override)", 'info')
        if is_mla and not skip_asym_mla:
            self.log("  ℹ️  MLA model with asymmetric P/D TP pairs allowed — requires a "
                     "vLLM image with heterogeneous MLA TP support "
                     "(quay.io/bbenshab/vllm:llm-d-cuda-asym-mla); upstream images "
                     "crash on the first KV transfer.", 'info')

        # Fall back to symmetric if everything was filtered
        if not self._selected_tp_pairs:
            for tp in top_prefill:
                self._selected_tp_pairs.append((tp, tp))

        for ptp, dtp in self._selected_tp_pairs:
            label = f"TP={ptp}" if ptp == dtp else f"Prefill TP={ptp}, Decode TP={dtp}"
            tag = " (primary)" if (ptp, dtp) == primary else ""
            self.log(f"  ✅ {label}{tag}", 'success')

    def _usable_gpus_for_tp(self, tp: int) -> int:
        """Count GPUs on nodes that can actually host pods with this TP.

        For multi-node TP (tp > gpus_per_node), groups of nodes are used
        together. A pod with TP=16 on 8-GPU nodes spans 2 nodes.
        """
        if not self.cluster_resources:
            return self.config.total_gpus
        gpu_nodes = [n for n in self.cluster_resources.nodes if n.gpus > 0]
        if not gpu_nodes:
            return self.config.total_gpus
        gpus_per_node = self.cluster_resources.max_gpus_per_node
        if tp > gpus_per_node:
            if tp % gpus_per_node != 0:
                return 0
            nodes_per_pod = tp // gpus_per_node
            usable_node_groups = len(gpu_nodes) // nodes_per_pod
            usable = usable_node_groups * tp
        else:
            usable = sum(n.gpus for n in gpu_nodes if n.gpus >= tp)
        return min(usable, self.config.total_gpus)

    def _generate_splits_for_tp_pair(self, prefill_tp: int, decode_tp: int) -> List[FeasibleSplit]:
        """Generate all valid splits for a (prefill_tp, decode_tp) pair."""
        usable_gpus = self._usable_gpus_for_tp(max(prefill_tp, decode_tp))
        if usable_gpus < prefill_tp + decode_tp:
            return []

        min_prefill_pods = 1

        splits = []
        for prefill_gpus in range(prefill_tp, usable_gpus, prefill_tp):
            decode_gpus = usable_gpus - prefill_gpus
            if decode_gpus >= decode_tp and decode_gpus % decode_tp == 0:
                prefill_pods = prefill_gpus // prefill_tp
                if prefill_pods < min_prefill_pods:
                    continue
                prefill_pct = (prefill_gpus / usable_gpus) * 100
                splits.append(FeasibleSplit(
                    prefill_pods=prefill_pods,
                    decode_pods=decode_gpus // decode_tp,
                    prefill_tp=prefill_tp,
                    decode_tp=decode_tp,
                    prefill_gpus=prefill_gpus,
                    decode_gpus=decode_gpus,
                    total_gpus=usable_gpus,
                    prefill_pct=prefill_pct
                ))
        return splits

    def _smart_pd_search(self, tp_pairs: List[tuple]) -> List[FeasibleSplit]:
        """Calculate mathematically optimal P/D splits from calibration data.

        For each TP pair, uses measured per-pod throughput from Steps 2-3 to
        compute the balanced prefill/decode ratio, then returns ~3 candidate
        splits around that optimum.
        """
        import math

        prefill_by_tp = {r['tp']: r for r in self.prefill_tp_results}
        decode_by_tp = {r['tp']: r for r in self.decode_tp_results}

        smart_splits = []

        for ptp, dtp in tp_pairs:
            prefill_thr = prefill_by_tp.get(ptp, {}).get('throughput_p90', 0)
            decode_thr = decode_by_tp.get(dtp, {}).get('throughput_p90', 0)

            if prefill_thr <= 0 or decode_thr <= 0:
                self.log(f"  ⚠️  Skipping PTP={ptp}/DTP={dtp}: missing throughput data", 'warning')
                continue

            all_valid = self._generate_splits_for_tp_pair(ptp, dtp)
            if not all_valid:
                continue

            usable_gpus = self._usable_gpus_for_tp(max(ptp, dtp))
            r = decode_thr / prefill_thr
            cache_hit_pct = getattr(self.config, 'prefix_cache_hit_pct', 0) or 0
            if cache_hit_pct > 0:
                active_fraction = 1.0 - cache_hit_pct / 100.0
                r_adjusted = r * active_fraction
            else:
                r_adjusted = r
            d_ideal = usable_gpus / (r_adjusted * ptp + dtp)

            candidates_d = sorted({
                max(1, math.floor(d_ideal) - 1),
                max(1, math.floor(d_ideal)),
                max(1, math.ceil(d_ideal)),
                math.ceil(d_ideal) + 1,
            })

            self.log(f"  Smart search PTP={ptp}/DTP={dtp}:", 'info')
            self.log(f"    Prefill: {prefill_thr:.2f} req/s/pod, Decode: {decode_thr:.2f} req/s/pod", 'info')
            if cache_hit_pct > 0:
                self.log(f"    Raw ratio P:D = {r:.2f}:1, cache-adjusted = {r_adjusted:.2f}:1 ({cache_hit_pct}% cache hit)", 'info')
            self.log(f"    Balanced ratio P:D = {r_adjusted:.2f}:1, ideal decode pods = {d_ideal:.1f}", 'info')

            valid_by_decode = {s.decode_pods: s for s in all_valid}
            max_prefill_pct = max(getattr(self, 'max_throughput_pct', 50) * 2, 40)
            self.log(f"    Filter: max_prefill_pct={max_prefill_pct:.1f}% (max_throughput_pct={getattr(self, 'max_throughput_pct', 'NOT SET')})", 'info')
            selected = []
            for d in candidates_d:
                if d in valid_by_decode:
                    s = valid_by_decode[d]
                    if s.prefill_pct > max_prefill_pct:
                        self.log(f"    ✂️  Filtered {s.prefill_pods}P+{s.decode_pods}D ({s.prefill_pct:.1f}% > {max_prefill_pct:.1f}%)", 'info')
                        continue
                    selected.append(s)

            # Always include the closest-to-ideal split per TP pair
            if not selected and all_valid:
                best = min(all_valid, key=lambda s: abs(s.decode_pods - d_ideal))
                selected.append(best)

            # Include max-decode edge split (most decode-heavy) if within 1.5× of ideal
            max_decode = max(valid_by_decode.keys())
            if max_decode in valid_by_decode and valid_by_decode[max_decode] not in selected:
                if max_decode <= 1.5 * d_ideal:
                    selected.append(valid_by_decode[max_decode])

            # If too few candidates, add by proximity to ideal (respecting prefill cap)
            if len(selected) < 2 and all_valid:
                by_distance = sorted(all_valid, key=lambda s: abs(s.decode_pods - d_ideal))
                for s in by_distance:
                    if s not in selected and s.prefill_pct <= max_prefill_pct:
                        selected.append(s)
                    if len(selected) >= 3:
                        break

            for s in selected:
                self.log(f"    -> {s.prefill_pods}P + {s.decode_pods}D "
                         f"({s.prefill_pct:.1f}% prefill)", 'info')

            smart_splits.extend(selected)

        seen = set()
        unique = []
        for s in smart_splits:
            key = (s.prefill_pods, s.decode_pods, s.prefill_tp, s.decode_tp)
            if key not in seen:
                seen.add(key)
                unique.append(s)

        unique.sort(key=lambda s: (s.prefill_tp, s.decode_tp, s.prefill_pct))

        exhaustive_count = sum(len(self._generate_splits_for_tp_pair(p, d)) for p, d in tp_pairs)
        self.log(f"  Smart PD search: {len(unique)} candidates (vs {exhaustive_count} exhaustive)", 'success')
        return unique

    def _calculate_feasible_splits(self):
        """
        Steps 4-5: Calculate ideal P/D ratio and select splits to test.

        Uses optimal TPs from Steps 2-3 to calculate resource requirements,
        enumerate all valid splits, then select those nearest the ideal ratio.
        Supports asymmetric TP — prefill and decode can use different TP values.
        """
        # Step 4: Cluster capacity analysis
        # config.qps is concurrency (simultaneous in-flight requests), NOT requests/sec.
        # GPU cost per request (GPU-seconds): cost = tokens / TPSG
        prefill_tpsg = self.optimal_prefill_tp.tpsg
        decode_tpsg = self.optimal_decode_tp.tpsg

        if prefill_tpsg <= 0 or decode_tpsg <= 0:
            self.log("❌ Cannot calculate GPU splits: TPSG values are zero or negative", 'error')
            self.log(f"   Prefill TPSG: {prefill_tpsg}, Decode TPSG: {decode_tpsg}", 'error')
            self.log("   This indicates benchmark failures. Check gateway configuration and pod health.", 'error')
            raise ValueError(f"Invalid TPSG values: prefill={prefill_tpsg}, decode={decode_tpsg}")

        raw_prefill_cost = self.config.isl / prefill_tpsg
        decode_cost = self.config.osl / decode_tpsg

        cache_hit_pct = getattr(self.config, 'prefix_cache_hit_pct', 0) or 0
        if cache_hit_pct > 0:
            active_prefill_fraction = 1.0 - cache_hit_pct / 100.0
            prefill_cost = raw_prefill_cost * active_prefill_fraction
        else:
            prefill_cost = raw_prefill_cost

        total_cost = prefill_cost + decode_cost

        total_gpus = self.config.total_gpus
        if total_cost == 0:
            self.log('⚠️  Total GPU cost per request is 0 — isl/osl or TPSG may be 0; capacity analysis skipped', 'warning')
            self.max_throughput_pct = 0
            sustainable_qps = 0
        else:
            max_throughput_pct = (prefill_cost / total_cost) * 100
            self.max_throughput_pct = max_throughput_pct
            sustainable_qps = total_gpus / total_cost / (self.config.headroom or 1)
        concurrency = self.config.qps

        self.log("Step 4: Cluster Capacity Analysis", 'info')
        self.log(f"  Concurrency (simultaneous requests): {concurrency:.0f}", 'info')
        self.log("  GPU cost per request:", 'info')
        self.log(f"    Prefill: {self.config.isl} ISL ÷ {prefill_tpsg:.0f} TPSG = {raw_prefill_cost:.2f} GPU-sec", 'info')
        if cache_hit_pct > 0:
            self.log(f"    Prefill (cache-adjusted): {raw_prefill_cost:.2f} × {active_prefill_fraction:.1%} active = {prefill_cost:.2f} GPU-sec "
                     f"({cache_hit_pct}% prefix cache hit)", 'info')
        self.log(f"    Decode:  {self.config.osl} OSL ÷ {decode_tpsg:.0f} TPSG = {decode_cost:.2f} GPU-sec", 'info')
        self.log(f"    Total:   {total_cost:.2f} GPU-sec/request", 'info')
        self.log(f"  Max-throughput prefill ratio: {max_throughput_pct:.1f}%", 'info')

        if self.config.objective == 'ttft':
            prefill_tp = self.optimal_prefill_tp.tp
            decode_tp = self.optimal_decode_tp.tp
            ideal_decode_gpus = min(int(concurrency) * decode_tp,
                                    total_gpus - prefill_tp)
            self.ideal_prefill_pct = ((total_gpus - ideal_decode_gpus) / total_gpus) * 100
            ideal_decode_pods = ideal_decode_gpus // decode_tp
            self.log(f"  Latency-optimal prefill ratio: {self.ideal_prefill_pct:.1f}%"
                     f" (targeting {ideal_decode_pods} decode pods for {int(concurrency)} users)", 'info')
        else:
            self.ideal_prefill_pct = max_throughput_pct

        self.log("", 'info')

        self.log(f"Step 5: Sustainable Throughput (with {self.config.headroom}x headroom)", 'info')
        self.log(f"  Available: {total_gpus} GPUs", 'info')
        self.log(f"  Sustainable QPS: {total_gpus} ÷ {total_cost:.2f} ÷ {self.config.headroom} = {sustainable_qps:.2f} req/s", 'info')

        sustainable_concurrency = max(1, int(total_gpus / (total_cost * self.config.headroom)))

        self._gpu_sizing = {
            'concurrency': concurrency,
            'isl': self.config.isl,
            'osl': self.config.osl,
            'prefill_tpsg': round(prefill_tpsg, 1),
            'decode_tpsg': round(decode_tpsg, 1),
            'prefill_cost': round(prefill_cost, 2),
            'decode_cost': round(decode_cost, 2),
            'total_cost': round(total_cost, 2),
            'headroom': self.config.headroom,
            'max_throughput_pct': round(max_throughput_pct, 1),
            'ideal_prefill_pct': round(self.ideal_prefill_pct, 1),
            'sustainable_throughput_rps': round(sustainable_qps, 2),
            'sustainable_concurrency': sustainable_concurrency,
            'total_gpus': total_gpus,
        }

        # Sustainable concurrency: max concurrent users before overload.
        # Each request uses total_cost GPU-seconds, so max concurrent = GPUs / (cost × headroom)
        sustainable_concurrency = max(1, int(total_gpus / (total_cost * self.config.headroom)))

        if concurrency > sustainable_concurrency:
            self.sustainable_throughput_rps = sustainable_qps
            self.achievable_concurrency = sustainable_concurrency
            self.log(f"  Requested concurrency: {concurrency:.0f} users", 'info')
            self.log(f"  Assumed sustainable capacity: {sustainable_concurrency} users ({sustainable_qps:.2f} req/s) — estimated from TPSG model", 'info')
            self.log(f"  ⚠️  Requested load exceeds assumed capacity ({concurrency:.0f} > {sustainable_concurrency} users, estimated)", 'warning')
            if self.config.use_achievable_qps:
                self.effective_concurrency = sustainable_concurrency
                self.log(f"  ✅ Scaling down to {sustainable_concurrency} concurrent users for Steps 7-8", 'success')
            else:
                self.effective_concurrency = int(self.config.qps)
                self.log(f"  ℹ️  Using original concurrency ({concurrency:.0f}) for Steps 7-8 — expect overload", 'overload')
                if self.config.latency_constraint_enabled:
                    self.log("  ℹ️  Step 10 will find max throughput under latency SLA", 'info')
                else:
                    self.log(f"  ℹ️  Step 11 will re-test at sustainable load ({sustainable_concurrency} users)", 'info')
        else:
            self.effective_concurrency = int(self.config.qps)
            self.log(f"  ✅ Cluster can handle the load ({concurrency:.0f} users, assumed capacity: {sustainable_concurrency} users — estimated)", 'success')

        self.log("", 'info')

        # Enumerate valid splits
        tp_pairs_to_test = getattr(self, '_selected_tp_pairs', None)
        if tp_pairs_to_test is None:
            tp_pairs_to_test = [(self.optimal_prefill_tp.tp, self.optimal_decode_tp.tp)]

        self.log("Feasible P/D Splits:", 'info')
        for ptp, dtp in tp_pairs_to_test:
            if ptp == dtp:
                self.log(f"  Testing: TP={ptp} (symmetric)", 'info')
            else:
                self.log(f"  Testing: Prefill TP={ptp}, Decode TP={dtp} (asymmetric)", 'info')

        # Generate splits for all selected TP pairs
        all_valid_splits = []
        for ptp, dtp in tp_pairs_to_test:
            tp_splits = self._generate_splits_for_tp_pair(ptp, dtp)
            all_valid_splits.extend(tp_splits)
            label = f"TP={ptp}" if ptp == dtp else f"PTP={ptp}/DTP={dtp}"
            self.log(f"  {label}: {len(tp_splits)} valid splits", 'info')

        self.log(f"  Total valid splits: {len(all_valid_splits)}", 'info')

        # Select splits to test based on search mode
        import re
        resumed_step7 = {name: row for name, row in self.completed_tests.items() if name.startswith('step7-')}

        if self.config.pd_search_mode == 'smart':
            self.log("\n  Search mode: Smart (calculated ~3 splits per TP pair)", 'info')
            planned = self._smart_pd_search(tp_pairs_to_test)

            if resumed_step7:
                self.log(f"  Resuming: found {len(resumed_step7)} completed step7 tests", 'info')
                planned_ids = {f"step7-{s.prefill_pods}p{s.decode_pods}d-ptp{s.prefill_tp}-dtp{s.decode_tp}" for s in planned}
                self.feasible_splits = list(planned)
                for name, row in resumed_step7.items():
                    if name not in planned_ids:
                        m = re.match(r'step7-(\d+)p(\d+)d-ptp(\d+)-dtp(\d+)', name)
                        if m:
                            pp, dp, ptp_v, dtp_v = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
                            self.feasible_splits.append(FeasibleSplit(
                                prefill_pods=pp, decode_pods=dp,
                                prefill_tp=ptp_v, decode_tp=dtp_v,
                                prefill_gpus=pp * ptp_v, decode_gpus=dp * dtp_v,
                                total_gpus=pp * ptp_v + dp * dtp_v,
                                prefill_pct=(pp * ptp_v / (pp * ptp_v + dp * dtp_v)) * 100
                            ))
            else:
                self.feasible_splits = planned

            self.feasible_splits.sort(key=lambda s: (s.prefill_tp, s.decode_tp, s.prefill_pct))
        else:
            # Exhaustive mode: test all valid splits (original behavior)
            self.log("\n  Search mode: Exhaustive (all valid splits)", 'info')
            max_splits = self.config.max_pd_splits

            if resumed_step7:
                self.log(f"  Resuming: found {len(resumed_step7)} completed step7 tests", 'info')

                split_by_id = {}
                for s in all_valid_splits:
                    tid = f"step7-{s.prefill_pods}p{s.decode_pods}d-ptp{s.prefill_tp}-dtp{s.decode_tp}"
                    split_by_id[tid] = s

                completed_split_ids = set()
                self.feasible_splits = []
                for name in sorted(resumed_step7.keys()):
                    if name in split_by_id:
                        self.feasible_splits.append(split_by_id[name])
                        completed_split_ids.add(name)
                    else:
                        m = re.match(r'step7-(\d+)p(\d+)d-ptp(\d+)-dtp(\d+)', name)
                        if m:
                            pp, dp, ptp_v, dtp_v = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
                            self.feasible_splits.append(FeasibleSplit(
                                prefill_pods=pp, decode_pods=dp,
                                prefill_tp=ptp_v, decode_tp=dtp_v,
                                prefill_gpus=pp * ptp_v, decode_gpus=dp * dtp_v,
                                total_gpus=pp * ptp_v + dp * dtp_v,
                                prefill_pct=(pp * ptp_v / (pp * ptp_v + dp * dtp_v)) * 100
                            ))
                            completed_split_ids.add(name)

                candidates = [s for s in all_valid_splits
                              if f"step7-{s.prefill_pods}p{s.decode_pods}d-ptp{s.prefill_tp}-dtp{s.decode_tp}" not in completed_split_ids]
                if max_splits > 0:
                    remaining_slots = max_splits - len(self.feasible_splits)
                    if remaining_slots > 0:
                        candidates.sort(key=lambda s: abs(s.prefill_pct - self.ideal_prefill_pct))
                        self.feasible_splits.extend(candidates[:remaining_slots])
                else:
                    self.feasible_splits.extend(candidates)

                self.feasible_splits.sort(key=lambda s: (s.prefill_tp, s.decode_tp, s.prefill_pct))
            elif max_splits <= 0 or len(all_valid_splits) <= max_splits:
                self.feasible_splits = all_valid_splits
                self.feasible_splits.sort(key=lambda s: (s.prefill_tp, s.decode_tp, s.prefill_pct))
            else:
                by_pair = {}
                for s in all_valid_splits:
                    key = (s.prefill_tp, s.decode_tp)
                    by_pair.setdefault(key, []).append(s)

                selected = []
                for key, splits in by_pair.items():
                    best = min(splits, key=lambda s: abs(s.prefill_pct - self.ideal_prefill_pct))
                    selected.append(best)

                selected_set = set(id(s) for s in selected)
                remaining = [s for s in all_valid_splits if id(s) not in selected_set]
                remaining.sort(key=lambda s: abs(s.prefill_pct - self.ideal_prefill_pct))
                slots_left = max_splits - len(selected)
                if slots_left > 0:
                    selected.extend(remaining[:slots_left])

                self.feasible_splits = selected
                self.feasible_splits.sort(key=lambda s: (s.prefill_tp, s.decode_tp, s.prefill_pct))

        for split in self.feasible_splits:
            self.log(f"  ✓ {split.prefill_pods}P×TP{split.prefill_tp} + {split.decode_pods}D×TP{split.decode_tp} "
                    f"= {self.config.total_gpus} GPUs ({split.prefill_pct:.1f}% prefill)", 'info')

        active_tp_pairs = len(set((s.prefill_tp, s.decode_tp) for s in self.feasible_splits))
        self.log(f"\n  Candidate pool: {len(self.feasible_splits)} splits across {active_tp_pairs} TP pairs"
                 f" (adaptive search will test ~1-4 per TP pair)", 'success')

    def _search_aggregated_configs(self):
        """
        Step 6: Search for the best aggregated configuration.

        Tests all valid TP values with the full ISL+OSL workload using
        all available GPUs. This finds the actual best aggregated config
        before PD/EP testing, so the architecture comparison in Step 8
        requires no additional tests.
        """
        valid_tp = self._get_valid_tp_options()
        total_gpus = self.config.total_gpus

        self.log(f"Testing aggregated at full workload: ISL={self.config.isl}, OSL={self.config.osl}", 'info')
        self.log(f"TP values: {valid_tp}, GPUs: {total_gpus}", 'info')

        for i, tp in enumerate(valid_tp):
            if self._should_stop():
                break

            # Clean up any leftover test deployments from a previous iteration.
            # When a test fails (pod errors or guidellm failure), run_test skips
            # cleanup and leaves the LWS running. The next iteration deploys a
            # different test_id, so the pre-deploy check doesn't find or remove
            # the old deployment. Delete all serveit-test resources to start clean.
            if not getattr(self.config, 'use_blis', False):
                self.orchestrator.deployment_manager.kubectl.run(
                    ['delete', 'leaderworkerset', '-l', 'component=serveit-test',
                     '-n', self.config.namespace, '--ignore-not-found=true'],
                    check=False
                )
                self.orchestrator.deployment_manager.kubectl.run(
                    ['delete', 'service', '-l', 'component=serveit-test',
                     '-n', self.config.namespace, '--ignore-not-found=true'],
                    check=False
                )

            replicas = total_gpus // tp
            if replicas < 1:
                continue
            actual_gpus = tp * replicas

            test_id = f"step6-agg-tp{tp}-{replicas}r"
            self.log(f"  Test {i + 1}/{len(valid_tp)}: TP={tp}, {replicas} replicas ({actual_gpus} GPUs)", 'info')

            if test_id in self.completed_tests:
                row = self.completed_tests[test_id]
                result = self._make_test_result_from_db(row)
                self.log("    ⏩ Resuming from DB (already completed)", 'info')
            else:
                test_config = self._create_aggregated_config(
                    tp=tp,
                    num_gpus=actual_gpus,
                    isl=self.config.isl,
                    osl=self.config.osl,
                    test_id=test_id,
                    use_concurrency=True
                )

                result = self._execute_test(
                    test_config,
                    cleanup=True,
                    log_callback=lambda msg: self.log(msg, 'info'),
                    stop_check=self._should_stop
                )

                self.all_test_results.append((test_config, result))
                self._save_test_to_database(test_config, result)

                if self._should_stop():
                    break

                if not result or not result.guidellm_success:
                    self.log("    ⚠️  Test failed — retrying", 'warning')
                    result = self._execute_test(
                        test_config, cleanup=True,
                        log_callback=lambda msg: self.log(msg, 'info'),
                        stop_check=self._should_stop
                    )
                    self.all_test_results.append((test_config, result))
                    self._save_test_to_database(test_config, result)
                    if not result or not result.guidellm_success:
                        self.log(f"    ⚠️  PD test {test_id} failed after retries — skipping this config", 'warning')
                        continue

            ttft = result.ttft_p90 or result.ttft_p50 or 1000000.0
            throughput = result.throughput_mean or result.throughput_p90 or 0.0

            self.log(f"    ✅ TTFT p90: {ttft:.1f}ms, Throughput mean: {throughput:.2f} req/s", 'success')
            self.aggregated_search_results.append((tp, 1, result))

        # Also test pipeline parallelism variants.
        # Without RDMA, multi-node TP falls back to slow eth0, so multi-node
        # scaling is done via PP — each pipeline stage sits on its own node with
        # node-local TP; PP capped at node_count. Applies to all objectives.
        # With RDMA, PP only runs when the user opts in to same-node PP
        # (allow_intra_node_pp): the whole PP pod footprint (tp×pp GPUs) must
        # fit one node — e.g. TP4×PP2. The same-node tier REPLACES the
        # multi-node tier when enabled (never both). PP cannot be combined
        # with speculative decoding; _create_aggregated_config strips
        # speculative settings for PP configs. Single-node clusters get only
        # the same-node tier.
        gpu_node_count = self.cluster_resources.gpu_node_count if self.cluster_resources else 1
        has_rdma = self.cluster_resources.has_rdma if self.cluster_resources else False
        gpus_per_node = self.cluster_resources.max_gpus_per_node if self.cluster_resources else 8
        allow_intra_node = bool(getattr(self.config, 'allow_intra_node_pp', False))
        pp_multi_node = gpu_node_count >= 2 and not has_rdma
        run_pp = pp_multi_node or allow_intra_node
        if getattr(self.config, 'skip_pp', False):
            self.log("Pipeline Parallelism (PP) — SKIPPED (disabled by user)", 'decision')
        elif run_pp and getattr(self.config, 'use_blis', False):
            self.log("🔬 BLIS: Pipeline Parallelism is not mapped by the simulator — PP tests skipped", 'decision')
        elif run_pp:
            # Check if model supports Pipeline Parallelism before testing
            if not self._supports_pp:
                self.log("⚠️  Skipping PP tests — not in PP allowlist (PP is a vLLM SupportsPP option)", 'warning')
                self.log(f"    Add arch to pp_supported_models.yaml to enable; using TP for {gpu_node_count}-node scaling", 'info')
            else:
                if allow_intra_node:
                    # Same-node opt-in REPLACES the multi-node tier: the whole
                    # PP pod footprint must stay within one node's GPUs
                    self.log("Testing same-node PP variants (user opt-in; PP pod fits a single node):", 'info')
                else:
                    self.log(f"Testing aggregated PP variants (no RDMA, {gpu_node_count} nodes):", 'info')
                from core.tp_options import pp_variant_grid
                for tp, pp in pp_variant_grid(valid_tp, total_gpus=total_gpus,
                                              gpu_node_count=gpu_node_count, has_rdma=has_rdma,
                                              gpus_per_node=gpus_per_node,
                                              allow_intra_node=allow_intra_node):
                    if self._should_stop():
                        break
                    replicas = total_gpus // (tp * pp)
                    actual_gpus = tp * pp * replicas

                    test_id = f"step6-agg-tp{tp}-pp{pp}-{replicas}r"
                    self.log(f"  PP Test: TP={tp}, PP={pp}, {replicas} replicas ({actual_gpus} GPUs)", 'info')

                    if test_id in self.completed_tests:
                        row = self.completed_tests[test_id]
                        result = self._make_test_result_from_db(row)
                        self.log("    ⏩ Resuming from DB (already completed)", 'info')
                    else:
                        test_config = self._create_aggregated_config(
                            tp=tp,
                            num_gpus=actual_gpus,
                            isl=self.config.isl,
                            osl=self.config.osl,
                            test_id=test_id,
                            use_concurrency=True,
                            pipeline_parallel_size=pp
                        )

                        result = self._execute_test(
                            test_config,
                            cleanup=True,
                            log_callback=lambda msg: self.log(msg, 'info'),
                            stop_check=self._should_stop
                        )

                        self.all_test_results.append((test_config, result))
                        self._save_test_to_database(test_config, result)

                        if self._should_stop():
                            break

                        if not result or not result.guidellm_success:
                            self.log("    ⚠️  Test failed — retrying", 'warning')
                            result = self._execute_test(
                                test_config, cleanup=True,
                                log_callback=lambda msg: self.log(msg, 'info'),
                                stop_check=self._should_stop
                            )
                            self.all_test_results.append((test_config, result))
                            self._save_test_to_database(test_config, result)
                            if not result or not result.guidellm_success:
                                self.log(f"    ⚠️  PP test {test_id} failed after retries — skipping this config", 'warning')
                                continue

                    if result and result.guidellm_success:
                        ttft = result.ttft_p90 or result.ttft_p50 or 1000000.0
                        throughput = result.throughput_mean or result.throughput_p90 or 0.0
                        self.log(f"    ✅ TTFT p90: {ttft:.1f}ms, Throughput mean: {throughput:.2f} req/s", 'success')
                        self.aggregated_search_results.append((tp, pp, result))

        # Also test DP (data parallel) variants for MoE models on multi-node clusters
        # Skip if model fits on 1 GPU (TP=1 valid) — independent replicas are simpler and faster
        # BLIS simulator does not map aggregated DP/expert-parallel — skip in sim mode
        if getattr(self.config, 'use_blis', False):
            self.log("  DP aggregated tests skipped — simulator does not map DP/expert-parallel (aggregated)", 'decision')
        min_valid_tp = min(valid_tp) if valid_tp else 1
        if (not getattr(self.config, 'use_blis', False)
                and self._is_moe and min_valid_tp > 1
                and self.cluster_resources and self.cluster_resources.gpu_node_count >= 2):
            gpus_per_node = self.cluster_resources.max_gpus_per_node
            for tp in valid_tp:
                if self._should_stop():
                    break
                if tp > gpus_per_node:
                    continue  # DP doesn't apply to multi-node TP
                dp_size = total_gpus // tp
                if dp_size <= 1:
                    continue  # No DP benefit with single replica
                dp_local = gpus_per_node // tp if tp <= gpus_per_node else 1

                test_id = f"step6-agg-tp{tp}-dp{dp_size}"
                self.log(f"  DP Test: TP={tp}, DP={dp_size} (dp_local={dp_local})", 'info')

                if test_id in self.completed_tests:
                    row = self.completed_tests[test_id]
                    result = self._make_test_result_from_db(row)
                    self.log("    ⏩ Resuming from DB (already completed)", 'info')
                else:
                    test_config = self._create_aggregated_config(
                        tp=tp, num_gpus=total_gpus,
                        isl=self.config.isl, osl=self.config.osl,
                        test_id=test_id, use_concurrency=True
                    )
                    test_config.data_parallel_size = dp_size
                    test_config.data_parallel_size_local = dp_local
                    # Global DP spans pods: each pod hosts dp_local ranks
                    # (dp_local × tp GPUs). Deploying dp_size pods would
                    # over-subscribe the cluster by a factor of dp_local
                    # (e.g. tp=2/dp=8/dp_local=4 demanded 64 GPUs on a
                    # 16-GPU cluster and the run wedged on capacity).
                    test_config.replicas = max(1, -(-dp_size // dp_local))
                    test_config.gpus_per_pod = dp_local * tp
                    test_config.enable_expert_parallel = True
                    # Recompute pod resources for the true per-pod GPU count
                    # (original was sized for tp GPUs, not dp_local*tp)
                    eff_tp = test_config.gpus_per_pod
                    mem2, cpu2 = self._get_pod_resources(tp=eff_tp, total_pods=test_config.replicas)
                    test_config.memory_request = mem2
                    test_config.memory_limit = mem2
                    test_config.cpu_request = cpu2
                    test_config.cpu_limit = cpu2

                    result = self._execute_test(
                        test_config, cleanup=True,
                        log_callback=lambda msg: self.log(msg, 'info'),
                        stop_check=self._should_stop
                    )
                    self.all_test_results.append((test_config, result))
                    self._save_test_to_database(test_config, result)

                if result and result.guidellm_success:
                    ttft = result.ttft_p90 or 1e6
                    tput = result.throughput_mean or result.throughput_p90 or 0
                    self.log(f"    ✅ TTFT p90: {ttft:.1f}ms, Throughput mean: {tput:.2f} req/s", 'success')
                    self.aggregated_search_results.append((tp, 1, result))

        if not self.aggregated_search_results:
            if self._should_stop():
                self.log("🛑 Optimization stopped — aggregated search interrupted (no successful aggregated configs yet)", 'warning')
            else:
                self.log("❌ No aggregated test results!", 'error')
            return

        # Select best based on optimization objective
        from core.orchestrator.parser import objective_percentile
        _pctl = objective_percentile(self.config)
        if _pctl == 'throughput':
            best_tp, best_pp, best_result = max(
                self.aggregated_search_results,
                key=lambda x: x[2].throughput_p90 if x[2].throughput_p90 else 0.0
            )
            criterion = "highest throughput"
        else:
            best_tp, best_pp, best_result = min(
                self.aggregated_search_results,
                key=lambda x: getattr(x[2], f"ttft_{_pctl}", None) or 1000000.0
            )
            criterion = f"lowest TTFT {_pctl}"

        self.aggregated_result = best_result
        self.aggregated_tp = best_tp
        self.aggregated_pp = best_pp if best_pp and best_pp > 1 else None
        self.aggregated_gpus = total_gpus

        best_ttft = best_result.ttft_p90 or best_result.ttft_p50 or 0
        best_tput = best_result.throughput_mean or best_result.throughput_p90 or 0

        pp_str = f" xPP={best_pp}" if best_pp and best_pp > 1 else ""
        self.log("", 'info')
        self.log(f"✅ Best Aggregated: TP={best_tp}{pp_str}, {total_gpus // (best_tp * best_pp) if best_pp and best_pp > 1 else total_gpus // best_tp} replicas "
                 f"(selected by {criterion})", 'success')
        self.log(f"   TTFT p90: {best_ttft:.1f}ms, Throughput mean: {best_tput:.2f} req/s", 'info')

    def _save_waiting_ratio(self, test_id, waiting):
        """Save per-pod waiting breakdown to DB for resume support."""
        if not self.db_manager or not self.run_id:
            return
        decode_wait, prefill_wait, ratio = waiting
        try:
            import json as _json
            with self.db_manager.get_connection() as conn:
                row = conn.execute(
                    'SELECT metrics_json FROM test_configurations WHERE run_id=? AND config_name=?',
                    (self.run_id, test_id)).fetchone()
                if row and row[0]:
                    mj = _json.loads(row[0])
                    mj['decode_avg_waiting'] = round(decode_wait, 4)
                    mj['prefill_avg_waiting'] = round(prefill_wait, 4)
                    mj['waiting_ratio'] = round(ratio, 4)
                    conn.execute(
                        'UPDATE test_configurations SET metrics_json=? WHERE run_id=? AND config_name=?',
                        (_json.dumps(mj), self.run_id, test_id))
        except Exception:
            pass

    def _get_waiting_ratio(self, result):
        """Extract per-pod waiting ratio (decode/prefill) from test metrics.

        Returns (decode_avg_waiting, prefill_avg_waiting, ratio) or None.
        Tries: 1) DB stored values, 2) metrics file, 3) fallback path.
        """
        import json as _json

        # Try DB first (saved by _save_waiting_ratio)
        if self.db_manager and self.run_id and result.test_id:
            try:
                with self.db_manager.get_connection() as conn:
                    row = conn.execute(
                        'SELECT metrics_json FROM test_configurations WHERE run_id=? AND config_name=?',
                        (self.run_id, result.test_id)).fetchone()
                    if row and row[0]:
                        mj = _json.loads(row[0])
                        if 'decode_avg_waiting' in mj and 'prefill_avg_waiting' in mj:
                            d = mj['decode_avg_waiting']
                            p = mj['prefill_avg_waiting']
                            r = mj.get('waiting_ratio', d / max(p, 0.01))
                            return d, p, r
            except Exception:
                pass

        # Fall back to metrics file
        data = None
        if result.metrics_file:
            try:
                with open(result.metrics_file) as f:
                    data = _json.load(f)
            except Exception:
                pass

        if data is None and result.test_id:
            import os
            fallback_path = os.path.join(
                os.environ.get('HOME_STORAGE_DIR', '/mnt/storage'),
                'results', result.test_id, 'metrics.json')
            try:
                with open(fallback_path) as f:
                    data = _json.load(f)
            except Exception:
                pass

        if data is None:
            return None

        metrics = data.get('metrics', {})
        waiting_key = [k for k in metrics if 'num_requests_waiting' in k]
        if not waiting_key:
            return None

        val = metrics[waiting_key[0]]
        if not isinstance(val, dict) or 'data' not in val:
            return None

        results = val.get('data', {}).get('result', [])
        if not results:
            return None

        prefill_avgs, decode_avgs = [], []
        for r in results:
            pod = r.get('metric', {}).get('pod', '')
            values = r.get('values', [])
            nums = [float(v[1]) for v in values if v[1] != 'NaN']
            if not nums:
                continue
            # Trim ramp-up (first 20%) and ramp-down (last 10%) for steady-state average
            n = len(nums)
            start = n // 5
            end = n - n // 10
            trimmed = nums[start:end] if end > start else nums
            avg = sum(trimmed) / len(trimmed) if trimmed else 0
            if 'prefill' in pod:
                prefill_avgs.append(avg)
            elif 'decode' in pod:
                decode_avgs.append(avg)

        if not prefill_avgs or not decode_avgs:
            return None

        prefill_avg = sum(prefill_avgs) / len(prefill_avgs)
        decode_avg = sum(decode_avgs) / len(decode_avgs)
        ratio = decode_avg / max(prefill_avg, 0.01)

        return decode_avg, prefill_avg, ratio

    def _compute_balanced_split(self, ptp, dtp, tested_split, decode_wait, prefill_wait):
        """Compute the next split by shifting pods toward the bottleneck side.

        Uses capped ratio to prevent wild jumps. Shift is limited to 25%
        of total pods per iteration for gradual convergence.
        """
        import math
        current_d = tested_split.decode_pods
        current_p = tested_split.prefill_pods
        total_pods = current_d + current_p
        max_shift = max(1, total_pods // 4)

        if decode_wait > prefill_wait:
            ratio = decode_wait / max(prefill_wait, 0.01)
            capped = min(ratio, 3.0)
            shift = max(1, int((capped - 1) * current_d))
            shift = min(shift, max_shift)
            ideal_d = current_d + shift
        else:
            ratio = prefill_wait / max(decode_wait, 0.01)
            capped = min(ratio, 3.0)
            shift = max(1, int((capped - 1) * current_p))
            shift = min(shift, max_shift)
            ideal_d = current_d - shift

        total_gpus = tested_split.total_gpus
        max_d = (total_gpus - ptp) // dtp
        ideal_d = max(1, min(max_d, ideal_d))

        candidate_d_values = sorted({max(1, math.floor(ideal_d)), max(1, math.ceil(ideal_d))})

        all_valid = {s.decode_pods: s for s in self._generate_splits_for_tp_pair(ptp, dtp)}
        if not all_valid:
            return None

        # Find closest valid split to ideal
        best = None
        best_dist = float('inf')
        for d_target in candidate_d_values:
            for d_actual in sorted(all_valid.keys(), key=lambda d: abs(d - d_target)):
                dist = abs(d_actual - ideal_d)
                if dist < best_dist:
                    best_dist = dist
                    best = all_valid[d_actual]
                break

        return best

    def _run_split_test(self, split, test_num, total):
        """Run a single PD split test. Returns (split, result) or raises on failure."""
        test_id = f"step7-{split.prefill_pods}p{split.decode_pods}d-ptp{split.prefill_tp}-dtp{split.decode_tp}"
        self.log(f"  Test {test_num}/{total}: "
                f"{split.prefill_pods}P×TP{split.prefill_tp} + "
                f"{split.decode_pods}D×TP{split.decode_tp} ({split.prefill_pct:.0f}% prefill)", 'info')

        if test_id in self.completed_tests:
            row = self.completed_tests[test_id]
            result = self._make_test_result_from_db(row)
            self.log("    ⏩ Resuming from DB (already completed)", 'info')
        else:
            test_config = self._create_pd_config(split)

            result = self._execute_test(
                test_config,
                cleanup=True,
                log_callback=lambda msg: self.log(msg, 'info'),
                stop_check=self._should_stop
            )

            self.all_test_results.append((test_config, result))
            self._save_test_to_database(test_config, result)
            self._check_pod_errors(test_config, result)
            self._check_request_errors(test_config, result)

            if not result or not result.guidellm_success:
                if self._is_memory_failure(result):
                    self.log(f"    ❌ OOM failure — skipping {test_id} (needs higher TP)", 'warning')
                    return None
                if result and 'BLIS: skipping — unsupported settings' in str(result.error_message or ''):
                    # Deterministic unsupported-config failure — infra restart cannot help
                    self.log(f"    ⚠️  PD test {test_id} blocked by unsupported BLIS settings — skipping retry", 'warning')
                    return None
                self.log("    ⚠️  Test failed — restarting infra and retrying", 'warning')
                self._restart_infra_pods()
                import time as _time; _time.sleep(15)
                result = self._execute_test(
                    test_config, cleanup=True,
                    log_callback=lambda msg: self.log(msg, 'info'),
                    stop_check=self._should_stop
                )
                self.all_test_results.append((test_config, result))
                self._save_test_to_database(test_config, result)
                if not result or not result.guidellm_success:
                    self.log(f"    ⚠️  PD test {test_id} failed after retries — skipping this config", 'warning')
                    return None

        ttft = result.ttft_p90 or result.ttft_p50 or 1000000.0
        throughput = result.throughput_mean or result.throughput_p90 or 0.0
        self.log(f"    ✅ TTFT p90: {ttft:.1f}ms, Throughput mean: {throughput:.2f} req/s", 'success')

        return result

    def _optimize_pd_splits(self):
        """
        Step 7: Adaptive P/D split search.

        For each TP pair: test the calibration-based ideal split first, then
        use the vLLM waiting ratio (decode vs prefill per-pod queue depth)
        to compute and test a rebalanced split. Iterates up to 4 times per
        TP pair until the waiting ratio is balanced (0.9-1.1).
        """
        if not self.feasible_splits:
            self.log("❌ No feasible splits to test!", 'error')
            return

        isl_s = f"ISL={self.config.isl}" + (f"(σ={self.config.isl_stdev})" if self.config.isl_stdev else "")
        osl_s = f"OSL={self.config.osl}" + (f"(σ={self.config.osl_stdev})" if self.config.osl_stdev else "")
        turns_s = f", Turns={self.config.turns}" if self.config.turns > 1 else ""
        rate_label = f"Concurrency={int(self.config.qps)}" if self.config.rate_type == 'concurrent' else f"Rate={int(self.config.qps)} req/s ({self.config.rate_type})"
        self.log(f"Workload: {isl_s}, {osl_s}, {rate_label}{turns_s}", 'info')

        # Group feasible splits by TP pair
        from collections import defaultdict
        splits_by_tp = defaultdict(list)
        for s in self.feasible_splits:
            splits_by_tp[(s.prefill_tp, s.decode_tp)].append(s)
        # Start each TP pair from the balanced throughput ratio (50% of max-throughput + latency-optimal)
        # This avoids starting at extreme splits like 1P+31D
        balanced_start_pct = (self.max_throughput_pct + self.ideal_prefill_pct) / 2
        for tp_splits in splits_by_tp.values():
            tp_splits.sort(key=lambda s: abs(s.prefill_pct - balanced_start_pct))

        # Check if Step 7 already completed (all TP pairs have at least one test in DB)
        step7_completed = {name for name in self.completed_tests if name.startswith('step7-')}
        if step7_completed:
            all_pairs_tested = all(
                any(f"ptp{ptp}-dtp{dtp}" in name for name in step7_completed)
                for ptp, dtp in splits_by_tp
            )
            if all_pairs_tested:
                self.log(f"  ⏩ All {len(splits_by_tp)} TP pairs already tested — resuming from DB", 'info')
                for name in sorted(step7_completed):
                    row = self.completed_tests[name]
                    result = self._make_test_result_from_db(row)
                    import re
                    m = re.match(r'step7-(\d+)p(\d+)d-ptp(\d+)-dtp(\d+)', name)
                    if m and result:
                        from core.optimizer.config import FeasibleSplit
                        pp, dp, ptp_v, dtp_v = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
                        split = FeasibleSplit(prefill_pods=pp, decode_pods=dp, prefill_tp=ptp_v, decode_tp=dtp_v,
                                             prefill_gpus=pp*ptp_v, decode_gpus=dp*dtp_v, total_gpus=pp*ptp_v+dp*dtp_v,
                                             prefill_pct=(pp*ptp_v/(pp*ptp_v+dp*dtp_v))*100)
                        self.pareto_results.append((split, result))
                pareto_front = self._find_pareto_front()
                self.log(f"✅ Resumed {len(self.pareto_results)} results, {len(pareto_front)} Pareto optimal", 'success')
                return

        test_num = 0
        total_planned = len(self.feasible_splits)
        max_iterations = 4

        for (ptp, dtp), tp_splits in splits_by_tp.items():
            if self._should_stop():
                break

            tp_label = f"TP={ptp}" if ptp == dtp else f"PTP={ptp}/DTP={dtp}"
            self.log(f"\n  --- {tp_label}: {len(tp_splits)} initial candidates ---", 'info')

            tested_keys = set()
            iteration = 0

            # Start with the first planned split (calibration-based ideal)
            current_split = tp_splits[0]

            while iteration < max_iterations and not self._should_stop():
                iteration += 1
                split_key = (current_split.prefill_pods, current_split.decode_pods)

                if split_key in tested_keys:
                    self.log(f"    ⏭️  Already tested {current_split.prefill_pods}P+{current_split.decode_pods}D, stopping iteration", 'info')
                    break

                tested_keys.add(split_key)
                test_num += 1

                result = self._run_split_test(current_split, test_num, total_planned)
                if result is None or self._should_stop():
                    if result and not getattr(result, 'nixl_degraded', False):
                        self.pareto_results.append((current_split, result))
                    break
                if not getattr(result, 'nixl_degraded', False):
                    self.pareto_results.append((current_split, result))
                else:
                    self.log("  ⚠️  Discarded from Pareto — NIXL-degraded result", 'warning')

                # Analyze waiting ratio to decide next split
                waiting = self._get_waiting_ratio(result)
                if waiting is not None:
                    test_id = f"step7-{current_split.prefill_pods}p{current_split.decode_pods}d-ptp{ptp}-dtp{dtp}"
                    self._save_waiting_ratio(test_id, waiting)
                if waiting is None:
                    self.log("    ℹ️  No vLLM waiting metrics — testing remaining planned splits", 'info')
                    # Fall back to testing remaining planned splits
                    for s in tp_splits[1:]:
                        if self._should_stop():
                            break
                        sk = (s.prefill_pods, s.decode_pods)
                        if sk in tested_keys:
                            continue
                        tested_keys.add(sk)
                        test_num += 1
                        r = self._run_split_test(s, test_num, total_planned)
                        if r is not None:
                            self.pareto_results.append((s, r))
                    break

                decode_wait, prefill_wait, ratio = waiting
                self.log(f"    📊 Waiting ratio: decode={decode_wait:.1f}/pod, prefill={prefill_wait:.1f}/pod, ratio={ratio:.2f}", 'info')

                # Balanced enough (0.7-1.4) — no need to iterate further for this TP
                if 0.9 <= ratio <= 1.1:
                    self.log(f"    ✅ Balanced (ratio {ratio:.2f} within 0.9-1.1) — moving to next TP pair", 'success')
                    break

                # Both sides truly idle — no queue pressure anywhere, split is fine
                if decode_wait < 0.05 and prefill_wait < 0.05:
                    self.log("    ✅ No queue pressure on either side — split is balanced", 'info')
                    break

                # One side at 0 means it's over-provisioned — shift pods to the other side
                if prefill_wait < 0.05 and decode_wait > 0:
                    self.log(f"    📊 Prefill idle (wait={prefill_wait:.2f}), decode has queue ({decode_wait:.2f}) — shifting to more decode", 'info')
                elif decode_wait < 0.05 and prefill_wait > 0:
                    self.log(f"    📊 Decode idle (wait={decode_wait:.2f}), prefill has queue ({prefill_wait:.2f}) — shifting to more prefill", 'info')

                # Compute rebalanced split
                next_split = self._compute_balanced_split(ptp, dtp, current_split, decode_wait, prefill_wait)
                if next_split is None or (next_split.prefill_pods, next_split.decode_pods) in tested_keys:
                    self.log("    ℹ️  No new split to test — stopping iteration", 'info')
                    break

                direction = "more decode" if ratio > 1.1 else "more prefill"
                self.log(f"    🔄 Rebalancing: {direction} → "
                        f"{next_split.prefill_pods}P+{next_split.decode_pods}D "
                        f"(iteration {iteration + 1}/{max_iterations})", 'info')
                current_split = next_split

        # Find Pareto front from results
        pareto_front = self._find_pareto_front()

        self.log("", 'info')
        self.log(f"✅ Found {len(pareto_front)} Pareto optimal configurations:", 'success')
        for i, (split, result) in enumerate(pareto_front, 1):
            ttft = result.ttft_p90 or result.ttft_p50 or 0
            throughput = result.throughput_mean or result.throughput_p90 or 0
            self.log(f"  {i}. {split.prefill_pods}P×TP{split.prefill_tp} + {split.decode_pods}D×TP{split.decode_tp}: "
                    f"TTFT={ttft:.1f}ms, Throughput={throughput:.2f} req/s", 'info')

    def _validate_pd_vs_aggregated(self):
        """
        Step 8: Compare best PD config against best Aggregated from Step 6.

        No new tests — uses the best aggregated result already found in Step 6
        and the best PD result from Step 7.
        """
        if not self.pareto_results:
            self.log("⚠️  No PD results to compare — skipping Step 8", 'warning')
            return

        if not self.aggregated_result:
            self.log("⚠️  No aggregated results to compare — skipping Step 8", 'warning')
            return

        # Best PD by the selected objective
        from core.orchestrator.parser import objective_percentile
        if objective_percentile(self.config) == 'throughput':
            best_split, best_pd_result = max(
                self.pareto_results,
                key=lambda x: x[1].throughput_mean or x[1].throughput_p90 or 0
            )
        else:
            _pctl = objective_percentile(self.config)
            best_split, best_pd_result = min(
                self.pareto_results,
                key=lambda x: getattr(x[1], f"ttft_{_pctl}", None) or 1000000.0
            )

        best_pd_ttft = best_pd_result.ttft_p90 or best_pd_result.ttft_p50 or 0
        best_pd_tput = best_pd_result.throughput_mean or best_pd_result.throughput_p90 or 0

        agg_ttft = self.aggregated_result.ttft_p90 or self.aggregated_result.ttft_p50 or 1000000.0
        agg_tput = self.aggregated_result.throughput_mean or self.aggregated_result.throughput_p90 or 0.0

        self.log(f"Best PD: {best_split.prefill_pods}P×TP{best_split.prefill_tp} + "
                f"{best_split.decode_pods}D×TP{best_split.decode_tp}", 'info')
        self.log(f"  TTFT p90: {best_pd_ttft:.1f}ms, Throughput mean: {best_pd_tput:.2f} req/s", 'info')
        self.log(f"Best Aggregated: TP={self.aggregated_tp}, "
                f"{self.aggregated_gpus // (self.aggregated_tp * (self.aggregated_pp or 1))} replicas", 'info')
        self.log(f"  TTFT p90: {agg_ttft:.1f}ms, Throughput mean: {agg_tput:.2f} req/s", 'info')
        self.log("", 'info')

        # Compare
        ttft_diff = best_pd_ttft - agg_ttft
        ttft_pct = (ttft_diff / agg_ttft * 100) if agg_ttft > 0 else 0
        tput_diff = best_pd_tput - agg_tput
        tput_pct = (tput_diff / agg_tput * 100) if agg_tput > 0 else 0

        self.log("📊 PD vs Aggregated Comparison:", 'decision')
        self.log(f"  TTFT p90:       PD={best_pd_ttft:.1f}ms vs Agg={agg_ttft:.1f}ms "
                f"({'PD wins by' if ttft_diff < 0 else 'Agg wins by'} {abs(ttft_pct):.1f}%)", 'info')
        self.log(f"  Throughput mean:  PD={best_pd_tput:.2f} vs Agg={agg_tput:.2f} req/s "
                f"({'PD wins by' if tput_diff > 0 else 'Agg wins by'} {abs(tput_pct):.1f}%)", 'info')

        if agg_ttft < best_pd_ttft and agg_tput >= best_pd_tput:
            self.log("", 'info')
            self.log("⚡ AGGREGATED IS BETTER — lower TTFT and equal/higher throughput", 'decision')
        elif agg_ttft < best_pd_ttft:
            self.log("", 'info')
            self.log("⚡ AGGREGATED HAS BETTER TTFT but lower throughput — check the report for trade-offs", 'decision')
        else:
            self.log("", 'info')
            self.log("✅ PD CONFIRMED — PD has equal or better TTFT than Aggregated", 'decision')
