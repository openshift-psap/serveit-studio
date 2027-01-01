"""
Optimization strategies for different goals.

Each strategy implements Steps 4-10 of the recipe-based optimization,
tailored to its specific optimization goal:
- TTFTStrategy: Response Time Priority (Aggregated search + PD splits)
- ThroughputStrategy: Throughput Priority (Aggregated search + EP configs)
- BalancedStrategy: Balanced Performance (Aggregated search + PD + EP)
- AggregatedOnlyStrategy: Test only aggregated (standard) configurations
- PDOnlyStrategy: Test only Prefill/Decode disaggregation splits
- EPOnlyStrategy: Test only Expert Parallelism configurations

Step 6 (Aggregated Configuration Search) runs before architecture-specific
testing, so that Step 8 comparisons require no additional tests.
"""

import logging
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .recipe_optimizer import RecipeOptimizer

logger = logging.getLogger(__name__)


class OptimizationStrategy(ABC):
    """Base class for optimization strategies.

    Each strategy receives a reference to the RecipeOptimizer and
    orchestrates Steps 4-9 for its specific optimization goal.
    """

    def __init__(self, optimizer: 'RecipeOptimizer'):
        self.opt = optimizer

    @abstractmethod
    def execute(self):
        """Execute Steps 4-9 for this optimization goal."""
        pass

    def _run_epp_tuning_if_enabled(self):
        """Step 9: EPP Tuning — runs before Step 10 so latency search uses optimal EPP weights."""
        if not getattr(self.opt.config, 'use_blis', False) and not getattr(self.opt.config, 'epp_custom_enabled', False):
            return
        if self.opt.config.epp_benchmark and not self.opt._should_stop():
            self.opt._benchmark_epp_strategies()
            self.opt._apply_best_epp_config()

    def _single_disaggregated_split(self):
        """Build the exact prefill/decode topology selected for a single run."""
        from core.optimizer.config import FeasibleSplit
        cfg = self.opt.config
        prefill_tp = cfg.single_test_prefill_tp or cfg.single_test_tp or 4
        decode_tp = cfg.single_test_decode_tp or cfg.single_test_tp or 8
        prefill_pods = cfg.single_test_prefill_pods or 1
        decode_pods = cfg.single_test_decode_pods or 1
        return FeasibleSplit(
            prefill_pods=prefill_pods, decode_pods=decode_pods,
            prefill_tp=prefill_tp, decode_tp=decode_tp,
            prefill_gpus=prefill_tp * prefill_pods, decode_gpus=decode_tp * decode_pods,
            total_gpus=prefill_tp * prefill_pods + decode_tp * decode_pods,
            prefill_pct=prefill_pods / (prefill_pods + decode_pods))

    def _run_speculative_if_enabled(self):
        """Step 12: Speculative decoding comparison."""
        if self.opt._should_run_speculative() and not self.opt._should_stop():
            self.opt._run_speculative_comparison()

    def _run_lora_sweep_if_enabled(self):
        """Step 14: LoRA adapter-count sweep."""
        if (getattr(self.opt.config, 'lora_enabled', False)
                and getattr(self.opt.config, 'lora_sweep_enabled', False)
                and not self.opt._should_stop()):
            if getattr(self.opt.config, 'use_blis', False):
                self.opt.log('BLIS: LoRA adapter sweep is not modeled; skipping', 'warning')
                return
            try:
                self.opt._run_lora_adapter_sweep()
            except Exception as e:
                self.opt.log(f"⚠️ LoRA sweep failed: {e}", 'warning')
                import traceback
                traceback.print_exc()

    def _run_cache_sweep_if_enabled(self):
        """Step 13: Cache hit sweep."""
        if (self.opt.config.cache_sweep_enabled or self.opt.config.cache_sweep_use_calibrated) and not self.opt._should_stop():
            self.opt.log("STEP 13: Cache Hit Sweep", 'decision')
            self.opt.log("-" * 80, 'info')
            try:
                self.opt._run_cache_hit_sweep()
            except Exception as e:
                self.opt.log(f"  ⚠️  Cache sweep failed; continuing with remaining steps: {e}", 'warning')
                if not hasattr(self.opt, '_skipped_tests'):
                    self.opt._skipped_tests = 0
                self.opt._skipped_tests += 1
            self.opt.log("", 'info')


class TTFTStrategy(OptimizationStrategy):
    """Response Time Priority: Aggregated search + PD disaggregation.

    Steps 4-5: Calculate feasible P/D splits from TP calibration data
    Step 6: Search for best aggregated configuration
    Step 7: Test all feasible PD splits, find Pareto front
    Step 8: Compare PD vs Aggregated (no new tests)
    Step 9: EPP Tuning (conditional)
    Step 10: Latency-bounded throughput maximization (conditional)
    Step 11: Re-test at calibrated load if overloaded
    """

    def execute(self):
        # Select TP pairs to test (supports asymmetric prefill/decode TP)
        self.opt._select_tp_pairs()

        # Steps 4-5: Calculate feasible splits
        self.opt.log("STEPS 4-5: Resource Sizing & Feasible Splits", 'decision')
        self.opt.log("-" * 80, 'info')
        self.opt._calculate_feasible_splits()
        self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 6: Aggregated configuration search
        if getattr(self.opt.config, 'skip_aggregated', False):
            self.opt.log("STEP 6: Aggregated Configuration Search — SKIPPED (disabled by user)", 'decision')
            self.opt.aggregated_search_results = []
        else:
            self.opt.log("STEP 6: Aggregated Configuration Search", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._search_aggregated_configs()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 7: Find optimal P/D split
        if getattr(self.opt.config, 'skip_pd', False):
            self.opt.log("STEP 7: P/D Split Optimization — SKIPPED (disabled by user)", 'decision')
            self.opt.pareto_results = []
        else:
            self.opt.log("STEP 7: P/D Split Optimization (Pareto Front)", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._optimize_pd_splits()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 8: Compare PD vs Aggregated (no new tests)
        if getattr(self.opt.config, 'skip_pd', False) or getattr(self.opt.config, 'skip_aggregated', False):
            self.opt.log("STEP 8: PD vs Aggregated Comparison — SKIPPED (architecture deselected)", 'decision')
        else:
            self.opt.log("STEP 8: PD vs Aggregated Comparison", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._validate_pd_vs_aggregated()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 9: EPP Tuning (before latency search so it uses optimal EPP)
        self._run_epp_tuning_if_enabled()

        # Step 10: Latency-bounded throughput maximization (only if enabled)
        if self.opt._should_run_latency_bounded_search():
            self.opt._run_latency_bounded_search()
            self.opt.log("", 'info')

        # Recalculate achievable concurrency from actual Step 7 throughput
        self.opt._recalculate_achievable_concurrency()

        # Step 11: Calibrated load / Concurrency sweep (user-controlled)
        if self.opt.config.calibrated_load_enabled and len(self.opt.pareto_results) > 0:
            self.opt._recalculate_achievable_concurrency()
            self.opt.log("STEP 11: Calibrated Load Validation", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._validate_at_calibrated_load()
            self.opt.log("", 'info')

        # Step 12: Speculative decoding comparison (conditional)
        self._run_speculative_if_enabled()

        # Step 13: Cache hit sweep (user-controlled)
        self._run_cache_sweep_if_enabled()
        self._run_lora_sweep_if_enabled()


class ThroughputStrategy(OptimizationStrategy):
    """Throughput Priority: Aggregated search + EP (Expert Parallelism).

    Steps 4-5: Enumerate EP configurations (TP x replicas)
    Step 6: Search for best aggregated configuration
    Step 7: Test EP configs at full workload, find best by throughput
    Step 8: Compare EP vs Aggregated (no new tests)
    Step 9: EPP Tuning (conditional)
    Step 10: Latency-bounded throughput maximization (conditional)
    Step 11: Re-test at calibrated load if overloaded
    """

    def execute(self):
        # Steps 4-5: Calculate EP configurations
        if getattr(self.opt.config, 'skip_ep', False):
            self.opt.log("STEPS 4-5: EP Configuration Space — SKIPPED (disabled by user)", 'decision')
            self.opt.ep_configs = []
        else:
            self.opt.log("STEPS 4-5: EP Configuration Space", 'decision')
            self.opt.log("-" * 80, 'info')
            self._calculate_ep_configs()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 6: Aggregated configuration search
        if getattr(self.opt.config, 'skip_aggregated', False):
            self.opt.log("STEP 6: Aggregated Configuration Search — SKIPPED (disabled by user)", 'decision')
            self.opt.aggregated_search_results = []
        else:
            self.opt.log("STEP 6: Aggregated Configuration Search", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._search_aggregated_configs()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 7: Test EP configurations
        if getattr(self.opt.config, 'skip_ep', False):
            self.opt.log("STEP 7: EP Configuration Testing — SKIPPED (disabled by user)", 'decision')
            self.opt.ep_results = []
        else:
            self.opt.log("STEP 7: EP Configuration Testing (Throughput Optimization)", 'decision')
            self.opt.log("-" * 80, 'info')
            self._test_ep_configs()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 7c: D-EP (DP+EP) — DeepSeek-class MoE only; own toggle (skip_dpep).
        if getattr(self.opt.config, 'skip_dpep', False):
            self.opt.log("STEP 7c: D-EP (DP+EP) Testing — SKIPPED (disabled by user)", 'decision')
        else:
            self.opt.log("STEP 7c: D-EP (DP+EP) Configuration Testing", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._calculate_dpep_configs()
            self.opt._test_dpep_configs()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 8: Compare EP vs Aggregated (no new tests)
        if getattr(self.opt.config, 'skip_ep', False) or getattr(self.opt.config, 'skip_aggregated', False):
            self.opt.log("STEP 8: EP vs Aggregated Comparison — SKIPPED (architecture deselected)", 'decision')
        else:
            self.opt.log("STEP 8: EP vs Aggregated Comparison", 'decision')
            self.opt.log("-" * 80, 'info')
            self._validate_ep_vs_aggregated()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 9: EPP Tuning (before latency search so it uses optimal EPP)
        self._run_epp_tuning_if_enabled()

        # Step 10: Latency-bounded throughput maximization (only if enabled)
        if self.opt._should_run_latency_bounded_search():
            self.opt._run_latency_bounded_search()
            self.opt.log("", 'info')

        # Step 11: Calibrated load / Concurrency sweep (user-controlled)
        if self.opt.config.calibrated_load_enabled and len(self.opt.ep_results) > 0:
            self.opt._recalculate_achievable_concurrency()
            self.opt.log("STEP 11: Calibrated Load Validation", 'decision')
            self.opt.log("-" * 80, 'info')
            self._validate_ep_at_calibrated_load()
            self.opt.log("", 'info')

        # Step 12: Speculative decoding comparison (conditional)
        self._run_speculative_if_enabled()

        # Step 13: Cache hit sweep (user-controlled)
        self._run_cache_sweep_if_enabled()
        self._run_lora_sweep_if_enabled()

    def _calculate_ep_configs(self):
        """Steps 4-5: Calculate EP configuration space using PD-style splits.

        EP uses the same prefill/decode split structure as PD, with asymmetric
        TP support. Each split has separate prefill_tp, decode_tp, and pod counts.
        """
        from .optimizer.config import FeasibleSplit

        if not getattr(self.opt, '_is_moe', False):
            self.opt.ep_configs = []
            self.opt.log('EP requires a MoE model; skipping EP configurations', 'info')
            return
        total_gpus = self.opt.config.total_gpus
        valid_tp = self.opt._get_valid_tp_options()
        # Add multi-node TP options for EP (e.g., TP16 across 2 nodes).
        # Only when RDMA is available — without RDMA, multi-node TP uses slow
        # eth0 and PP is preferred for multi-node scaling.
        has_rdma = bool(self.opt.cluster_resources and self.opt.cluster_resources.has_rdma)
        if has_rdma and self.opt.cluster_resources and self.opt.cluster_resources.gpu_node_count >= 2:
            multi_tp = self.opt.cluster_resources.get_multi_node_tp_options()
            if getattr(self.opt.config, 'skip_tp16', True):
                multi_tp = [tp for tp in multi_tp if tp != 16]
            for tp in multi_tp:
                if tp <= total_gpus and tp not in valid_tp:
                    valid_tp.append(tp)
            valid_tp.sort()

        prefill_tpsg = self.opt.optimal_prefill_tp.tpsg if self.opt.optimal_prefill_tp else 0
        decode_tpsg = self.opt.optimal_decode_tp.tpsg if self.opt.optimal_decode_tp else 0
        if prefill_tpsg > 0 and decode_tpsg > 0:
            raw_prefill_cost = self.opt.config.isl / prefill_tpsg
            decode_cost = self.opt.config.osl / decode_tpsg
            cache_hit_pct = getattr(self.opt.config, 'prefix_cache_hit_pct', 0) or 0
            if cache_hit_pct > 0:
                prefill_cost = raw_prefill_cost * (1.0 - cache_hit_pct / 100.0)
            else:
                prefill_cost = raw_prefill_cost
            total_cost = prefill_cost + decode_cost
            sustainable_qps = total_gpus / total_cost / self.opt.config.headroom
            sustainable_concurrency = max(1, int(total_gpus / (total_cost * self.opt.config.headroom)))
            concurrency = int(self.opt.config.qps)

            self.opt.log("Step 4: Cluster Capacity Analysis (EP)", 'info')
            self.opt.log(f"  Concurrency (simultaneous requests): {concurrency}", 'info')
            self.opt.log("  GPU cost per request:", 'info')
            self.opt.log(f"    Prefill: {self.opt.config.isl} ISL ÷ {prefill_tpsg:.0f} TPSG = {raw_prefill_cost:.2f} GPU-sec", 'info')
            if cache_hit_pct > 0:
                self.opt.log(f"    Prefill (cache-adjusted): {raw_prefill_cost:.2f} × {1.0 - cache_hit_pct/100:.0%} active = {prefill_cost:.2f} GPU-sec ({cache_hit_pct}% cache hit)", 'info')
            self.opt.log(f"    Decode:  {self.opt.config.osl} OSL ÷ {decode_tpsg:.0f} TPSG = {decode_cost:.2f} GPU-sec", 'info')
            self.opt.log(f"    Total:   {total_cost:.2f} GPU-sec/request", 'info')
            self.opt.log("", 'info')

            self.opt.log("Step 5: Sustainable Throughput & EP Configurations", 'info')
            self.opt.log(f"  Available: {total_gpus} GPUs", 'info')
            self.opt.log(f"  Assumed sustainable capacity: {sustainable_concurrency} users ({sustainable_qps:.2f} req/s) — estimated", 'info')

            if concurrency > sustainable_concurrency:
                self.opt.sustainable_throughput_rps = sustainable_qps
                self.opt.achievable_concurrency = sustainable_concurrency
                self.opt.log(f"  ⚠️  Requested load exceeds assumed capacity ({concurrency} > {sustainable_concurrency} users, estimated)", 'warning')
                if self.opt.config.use_achievable_qps:
                    self.opt.effective_concurrency = sustainable_concurrency
                    self.opt.log(f"  ✅ Scaling down to {sustainable_concurrency} concurrent users for benchmarks", 'success')
                else:
                    self.opt.effective_concurrency = concurrency
                    self.opt.log(f"  ℹ️  Using original concurrency ({concurrency}) — expect overload", 'overload')
            else:
                self.opt.effective_concurrency = concurrency
                self.opt.log(f"  ✅ Cluster can handle the load ({concurrency} users, assumed capacity: {sustainable_concurrency} users — estimated)", 'success')
        self.opt.log("", 'info')

        self.opt.log("EP Configurations (PD split):", 'info')
        self.opt.log(f"  Valid TP values: {valid_tp}", 'info')
        self.opt.log(f"  Total GPUs: {total_gpus}", 'info')

        ep_configs = []
        seen = set()
        num_experts = self.opt._num_experts or 0
        allow_asymmetric = getattr(self.opt.config, 'allow_asymmetric_tp', False)
        allow_decode_gt = getattr(self.opt.config, 'asymmetric_allow_decode_gt_prefill', True)
        allow_prefill_gt = getattr(self.opt.config, 'asymmetric_allow_prefill_gt_decode', True)
        for prefill_tp in valid_tp:
            for decode_tp in valid_tp:
                if prefill_tp != decode_tp:
                    if not allow_asymmetric:
                        continue
                    if decode_tp > prefill_tp and not allow_decode_gt:
                        continue
                    if prefill_tp > decode_tp and not allow_prefill_gt:
                        continue
                max_prefill_pods = total_gpus // prefill_tp
                for prefill_pods in range(1, max_prefill_pods + 1):
                    prefill_gpus = prefill_tp * prefill_pods
                    remaining = total_gpus - prefill_gpus
                    if remaining < decode_tp:
                        continue
                    decode_pods = remaining // decode_tp
                    if decode_pods < 1:
                        continue
                    decode_gpus = decode_pods * decode_tp
                    # EPLB requires num_experts % ep_ranks == 0 for both roles
                    prefill_ep = prefill_tp * prefill_pods
                    decode_ep = decode_tp * decode_pods
                    if num_experts > 0 and (num_experts % decode_ep != 0 or num_experts % prefill_ep != 0):
                        continue
                    total_used = prefill_gpus + decode_gpus
                    if total_used < total_gpus:
                        continue
                    key = (prefill_tp, decode_tp, prefill_pods, decode_pods)
                    if key in seen:
                        continue
                    seen.add(key)
                    split = FeasibleSplit(
                        prefill_pods=prefill_pods,
                        decode_pods=decode_pods,
                        prefill_tp=prefill_tp,
                        decode_tp=decode_tp,
                        prefill_gpus=prefill_gpus,
                        decode_gpus=decode_gpus,
                        total_gpus=total_used,
                        prefill_pct=(prefill_gpus / total_used) * 100,
                    )
                    ep_configs.append(split)
                    self.opt.log(f"  ✓ PTP={prefill_tp} DTP={decode_tp}: "
                                 f"{prefill_pods}P+{decode_pods}D = {total_used} GPUs "
                                 f"(prefill_EP={prefill_ep}, decode_EP={decode_ep})", 'info')

        self.opt.ep_configs = ep_configs
        self.opt.log(f"\n  EP configs to test: {len(ep_configs)}", 'success')

    def _test_ep_configs(self):
        """Step 7: Test all EP configurations at full workload.

        Tests each EP config (PD-style split) and finds the best by throughput.
        """
        if not self.opt.ep_configs:
            self.opt.log("❌ No EP configs to test!", 'error')
            return

        self.opt.log(f"Testing all {len(self.opt.ep_configs)} EP configurations...", 'info')
        self.opt.log(f"Workload: ISL={self.opt.config.isl}, OSL={self.opt.config.osl}, "
                     f"Concurrency={int(self.opt.effective_concurrency)}", 'info')

        for i, split in enumerate(self.opt.ep_configs):
            if self.opt._should_stop():
                break

            test_id = f"step7-ep-{split.prefill_pods}p{split.decode_pods}d-ptp{split.prefill_tp}-dtp{split.decode_tp}"
            self.opt.log(f"  Test {i + 1}/{len(self.opt.ep_configs)}: "
                         f"PTP={split.prefill_tp} DTP={split.decode_tp}, "
                         f"{split.prefill_pods}P+{split.decode_pods}D ({split.total_gpus} GPUs)", 'info')

            resumed = test_id in self.opt.completed_tests
            row = None
            if resumed:
                row = self.opt.completed_tests[test_id]
                result = self.opt._make_test_result_from_db(row)
                self.opt.log("    ⏩ Resuming from DB (already completed)", 'info')
            else:
                test_config = self.opt._create_ep_config(split)

                result = self.opt._execute_test(
                    test_config,
                    cleanup=True,
                    log_callback=lambda msg: self.opt.log(msg, 'info'),
                    stop_check=self.opt._should_stop
                )

                self.opt.all_test_results.append((test_config, result))
                self.opt._save_test_to_database(test_config, result)
                self.opt._check_pod_errors(test_config, result)
                self.opt._check_request_errors(test_config, result)

                if not result or not result.guidellm_success:
                    self.opt.log(f"    ⚠️  EP test {test_id} failed — skipping this config", 'warning')
                    continue

            # P2-3/P2-4: explicit None check — 0 is valid
            if result.ttft_p90 is not None:
                ttft = result.ttft_p90
            elif result.ttft_p50 is not None:
                ttft = result.ttft_p50
            else:
                ttft = 1000000.0
            if result.throughput_mean is not None:
                throughput = result.throughput_mean
            elif result.throughput_p90 is not None:
                throughput = result.throughput_p90
            else:
                throughput = 0.0

            self.opt.log(f"    ✅ TTFT p90: {ttft:.1f}ms, Throughput mean: {throughput:.2f} req/s", 'success')
            if getattr(self.opt.config, 'use_blis', False):
                if resumed:
                    import json as _json
                    try:
                        _tc = _json.loads(row.get('test_config_json') or '{}') if row else {}
                        _dbo_ok = isinstance(_tc, dict) and _tc.get('enable_dbo') is False
                    except Exception:
                        _dbo_ok = False
                else:
                    _dbo_ok = getattr(test_config, 'enable_dbo', None) is False
                if not _dbo_ok:
                    self.opt.log("    ⚠️  EP row used DBO (or DBO state unverifiable) — skipping from BLIS ranking", 'warning')
                    continue
            self.opt.ep_results.append((split, result))

        if self.opt.ep_results:
            from core.orchestrator.parser import objective_percentile
            _ep_pctl = objective_percentile(self.opt.config)
            if _ep_pctl == 'throughput':
                # P2-2: consistent throughput_p90 ranking (explicit None)
                best_split, best_result = max(
                    self.opt.ep_results,
                    key=lambda x: x[1].throughput_p90 if x[1].throughput_p90 is not None else 0.0,
                )
            else:
                # P2-4: explicit None so 0 not treated as missing
                best_split, best_result = min(
                    self.opt.ep_results,
                    key=lambda x: (
                        v if (v := getattr(x[1], f"ttft_{_ep_pctl}", None)) is not None else 1000000.0
                    ),
                )
            self.opt.best_ep_config = best_split
            self.opt.best_ep_result = best_result

            # P2-4: explicit None checks
            if best_result.ttft_p90 is not None:
                best_ttft = best_result.ttft_p90
            elif best_result.ttft_p50 is not None:
                best_ttft = best_result.ttft_p50
            else:
                best_ttft = 0
            if best_result.throughput_mean is not None:
                best_tput = best_result.throughput_mean
            elif best_result.throughput_p90 is not None:
                best_tput = best_result.throughput_p90
            else:
                best_tput = 0

            self.opt.log("", 'info')
            self.opt.log("✅ Best EP Configuration (by throughput):", 'success')
            self.opt.log(f"  PTP={best_split.prefill_tp} DTP={best_split.decode_tp}, "
                         f"{best_split.prefill_pods}P+{best_split.decode_pods}D ({best_split.total_gpus} GPUs)", 'info')
            self.opt.log(f"  TTFT p90: {best_ttft:.1f}ms, Throughput mean: {best_tput:.2f} req/s", 'info')

    def _validate_ep_vs_aggregated(self):
        """Step 8: Compare best EP config against best Aggregated from Step 6.

        No new tests — uses the best aggregated result already found in Step 6.
        """
        if not self.opt.best_ep_result or not self.opt.best_ep_config:
            self.opt.log("⚠️  No EP results to compare — skipping Step 8", 'warning')
            return

        if not self.opt.aggregated_result:
            self.opt.log("⚠️  No aggregated results to compare — skipping Step 8", 'warning')
            return

        best_cfg = self.opt.best_ep_config
        # P2-4: explicit None checks — 0 is valid
        if self.opt.best_ep_result.ttft_p90 is not None:
            best_ep_ttft = self.opt.best_ep_result.ttft_p90
        elif self.opt.best_ep_result.ttft_p50 is not None:
            best_ep_ttft = self.opt.best_ep_result.ttft_p50
        else:
            best_ep_ttft = 0
        if self.opt.best_ep_result.throughput_mean is not None:
            best_ep_tput = self.opt.best_ep_result.throughput_mean
        elif self.opt.best_ep_result.throughput_p90 is not None:
            best_ep_tput = self.opt.best_ep_result.throughput_p90
        else:
            best_ep_tput = 0

        if self.opt.aggregated_result.ttft_p90 is not None:
            agg_ttft = self.opt.aggregated_result.ttft_p90
        elif self.opt.aggregated_result.ttft_p50 is not None:
            agg_ttft = self.opt.aggregated_result.ttft_p50
        else:
            agg_ttft = 1000000.0
        if self.opt.aggregated_result.throughput_mean is not None:
            agg_tput = self.opt.aggregated_result.throughput_mean
        elif self.opt.aggregated_result.throughput_p90 is not None:
            agg_tput = self.opt.aggregated_result.throughput_p90
        else:
            agg_tput = 0.0

        self.opt.log(f"Best EP: PTP={best_cfg.prefill_tp} DTP={best_cfg.decode_tp}, "
                     f"{best_cfg.prefill_pods}P+{best_cfg.decode_pods}D ({best_cfg.total_gpus} GPUs)", 'info')
        self.opt.log(f"  TTFT p90: {best_ep_ttft:.1f}ms, Throughput mean: {best_ep_tput:.2f} req/s", 'info')
        # P2-5: guard None/ZeroDivision in replica math
        _agg_gpus = self.opt.aggregated_gpus or 0
        _agg_tp = self.opt.aggregated_tp or 0
        _agg_pp = self.opt.aggregated_pp or 1
        _den = _agg_tp * _agg_pp
        _rep_str = str(_agg_gpus // _den) if _den else "?"
        self.opt.log(f"Best Aggregated: TP={_agg_tp}, "
                     f"{_rep_str} replicas", 'info')
        self.opt.log(f"  TTFT p90: {agg_ttft:.1f}ms, Throughput mean: {agg_tput:.2f} req/s", 'info')
        self.opt.log("", 'info')

        # Compare
        ttft_diff = best_ep_ttft - agg_ttft
        ttft_pct = (ttft_diff / agg_ttft * 100) if agg_ttft > 0 else 0
        tput_diff = best_ep_tput - agg_tput
        tput_pct = (tput_diff / agg_tput * 100) if agg_tput > 0 else 0

        self.opt.log("📊 EP vs Aggregated Comparison:", 'decision')
        self.opt.log(f"  TTFT p90:       EP={best_ep_ttft:.1f}ms vs Agg={agg_ttft:.1f}ms "
                     f"({'EP wins by' if ttft_diff < 0 else 'Agg wins by'} {abs(ttft_pct):.1f}%)", 'info')
        self.opt.log(f"  Throughput mean:  EP={best_ep_tput:.2f} vs Agg={agg_tput:.2f} req/s "
                     f"({'EP wins by' if tput_diff > 0 else 'Agg wins by'} {abs(tput_pct):.1f}%)", 'info')

        if agg_tput > best_ep_tput and agg_ttft <= best_ep_ttft:
            self.opt.log("", 'info')
            self.opt.log("⚡ AGGREGATED IS BETTER — higher throughput and equal/lower TTFT", 'decision')
        elif agg_tput > best_ep_tput:
            self.opt.log("", 'info')
            self.opt.log("⚡ AGGREGATED HAS BETTER THROUGHPUT but higher TTFT — check trade-offs", 'decision')
        else:
            self.opt.log("", 'info')
            self.opt.log("✅ EP CONFIRMED — EP has equal or better throughput than Aggregated", 'decision')

    def _should_run_step10(self) -> bool:
        """Check if Step 11 should run for EP."""
        return (
            self.opt.achievable_concurrency is not None
            and not self.opt.config.use_achievable_qps
            and not self.opt.config.latency_constraint_enabled
            and len(self.opt.ep_results) > 0
        )

    def _validate_ep_at_calibrated_load(self):
        """Step 11: Re-test best EP and Aggregated at calibrated load.

        Steps 7-8 ran at the original QPS which may overload the cluster.
        This step re-runs at a sustainable rate for realistic numbers.
        """
        calibrated_concurrency = self.opt.achievable_concurrency
        if calibrated_concurrency is None:
            self.opt.log("⚠️  No overload measured — calibrated load never dropped below requested; skipping calibrated-load re-test", 'warning')
            return
        best_cfg = self.opt.best_ep_config
        best_ep_result = self.opt.best_ep_result

        overloaded_ttft = best_ep_result.ttft_p90 or best_ep_result.ttft_p50 or 0
        overloaded_tput = best_ep_result.throughput_mean or best_ep_result.throughput_p90 or 0

        self.opt.log(f"Re-testing best EP config at calibrated load ({calibrated_concurrency:.0f} users "
                     f"vs original {self.opt.config.qps:.0f} users)", 'info')
        self.opt.log(f"Best EP: PTP={best_cfg.prefill_tp} DTP={best_cfg.decode_tp}, "
                     f"{best_cfg.prefill_pods}P+{best_cfg.decode_pods}D", 'info')
        self.opt.log(f"  Step 7 results (overloaded): TTFT={overloaded_ttft:.1f}ms, "
                     f"Throughput={overloaded_tput:.2f} req/s", 'info')
        self.opt.log("", 'info')

        test_id = f"step9-ep-{best_cfg.prefill_pods}p{best_cfg.decode_pods}d-ptp{best_cfg.prefill_tp}-dtp{best_cfg.decode_tp}"

        if test_id in self.opt.completed_tests:
            row = self.opt.completed_tests[test_id]
            ep_result = self.opt._make_test_result_from_db(row)
            self.opt.log("  ⏩ EP test: resuming from DB (already completed)", 'info')
        else:
            ep_config = self.opt._create_ep_config(split=best_cfg)
            ep_config.test_id = test_id
            ep_config.num_users = int(calibrated_concurrency)
            ep_config.request_rate = int(calibrated_concurrency)

            ep_result = self.opt._execute_test(
                ep_config,
                cleanup=True,
                log_callback=lambda msg: self.opt.log(msg, 'info'),
                stop_check=self.opt._should_stop
            )

            self.opt.all_test_results.append((ep_config, ep_result))
            self.opt._save_test_to_database(ep_config, ep_result)
            self.opt._check_pod_errors(ep_config, ep_result)
            self.opt._check_request_errors(ep_config, ep_result)

            if not ep_result or not ep_result.guidellm_success:
                self.opt.log("❌ EP calibrated load test failed", 'error')
                return

        cal_ep_ttft = ep_result.ttft_p90 or ep_result.ttft_p50 or 0
        cal_ep_tput = ep_result.throughput_mean or ep_result.throughput_p90 or 0
        self.opt.calibrated_ep_result = ep_result

        self.opt.log(f"  ✅ EP at calibrated load: TTFT={cal_ep_ttft:.1f}ms, "
                     f"Throughput={cal_ep_tput:.2f} req/s", 'success')

        # --- Test Aggregated at calibrated load ---
        if not self.opt.aggregated_tp:
            self.opt.log("⚠️  No aggregated baseline — skipping aggregated re-test", 'warning')
            return
        agg_tp = self.opt.aggregated_tp
        total_gpus = self.opt.aggregated_gpus
        agg_test_id = f"step9-aggregated-tp{agg_tp}"
        # Backwards compat: check old ID format with total_gpus embedded
        if agg_test_id not in self.opt.completed_tests:
            old_id = f"step9-aggregated-{total_gpus}gpu-tp{agg_tp}"
            if old_id in self.opt.completed_tests:
                agg_test_id = old_id

        if agg_test_id in self.opt.completed_tests:
            row = self.opt.completed_tests[agg_test_id]
            agg_result = self.opt._make_test_result_from_db(row)
            self.opt.log("  ⏩ Aggregated test: resuming from DB (already completed)", 'info')
        else:
            agg_config = self.opt._create_aggregated_config(
                tp=agg_tp,
                num_gpus=total_gpus,
                isl=self.opt.config.isl,
                osl=self.opt.config.osl,
                test_id=agg_test_id,
                use_concurrency=True,
                pipeline_parallel_size=getattr(self.opt, 'aggregated_pp', None) or 1
            )
            agg_config.num_users = int(calibrated_concurrency)
            agg_config.request_rate = int(calibrated_concurrency)

            agg_result = self.opt._execute_test(
                agg_config,
                cleanup=True,
                log_callback=lambda msg: self.opt.log(msg, 'info'),
                stop_check=self.opt._should_stop
            )

            self.opt.all_test_results.append((agg_config, agg_result))
            self.opt._save_test_to_database(agg_config, agg_result)
            self.opt._check_pod_errors(agg_config, agg_result)
            self.opt._check_request_errors(agg_config, agg_result)

            if not agg_result or not agg_result.guidellm_success:
                self.opt.log("❌ Aggregated calibrated load test failed", 'error')
                self.opt.log("   EP calibrated results stand", 'warning')
                return

        cal_agg_ttft = agg_result.ttft_p90 or agg_result.ttft_p50 or 0
        cal_agg_tput = agg_result.throughput_mean or agg_result.throughput_p90 or 0
        self.opt.calibrated_agg_result = agg_result

        self.opt.log(f"  ✅ Aggregated at calibrated load: TTFT={cal_agg_ttft:.1f}ms, "
                     f"Throughput={cal_agg_tput:.2f} req/s", 'success')
        self.opt.log("", 'info')

        # --- Compare ---
        self.opt.log(f"📊 Calibrated Load Results ({int(calibrated_concurrency)} users):", 'decision')

        ttft_diff = cal_ep_ttft - cal_agg_ttft
        ttft_pct = (ttft_diff / cal_agg_ttft * 100) if cal_agg_ttft > 0 else 0
        tput_diff = cal_ep_tput - cal_agg_tput
        tput_pct = (tput_diff / cal_agg_tput * 100) if cal_agg_tput > 0 else 0

        self.opt.log(f"  TTFT p90:       EP={cal_ep_ttft:.1f}ms vs Agg={cal_agg_ttft:.1f}ms "
                     f"({'EP wins by' if ttft_diff < 0 else 'Agg wins by'} {abs(ttft_pct):.1f}%)", 'info')
        self.opt.log(f"  Throughput mean:  EP={cal_ep_tput:.2f} vs Agg={cal_agg_tput:.2f} req/s "
                     f"({'EP wins by' if tput_diff > 0 else 'Agg wins by'} {abs(tput_pct):.1f}%)", 'info')
        self.opt.log("", 'info')

        # Compare with overloaded results
        if overloaded_ttft > 0:
            ttft_improvement = ((overloaded_ttft - cal_ep_ttft) / overloaded_ttft) * 100
            self.opt.log("📉 Impact of load reduction on best EP config:", 'info')
            self.opt.log(f"  TTFT:       {overloaded_ttft:.1f}ms → {cal_ep_ttft:.1f}ms "
                         f"({ttft_improvement:+.1f}%)", 'info')
            self.opt.log(f"  Throughput: {overloaded_tput:.2f} → {cal_ep_tput:.2f} req/s", 'info')


class BalancedStrategy(OptimizationStrategy):
    """Full Coverage: Tests ALL architectures — Standard, PD, EP, PD-EP.

    Runs aggregated search first, then PD and EP optimization paths
    (including multi-node TEP/DP+EP when available), followed by a
    comprehensive comparison using stored results.
    """

    def execute(self):
        # === Planning: Steps 4-5 ===
        self.opt.log("=" * 80, 'info')
        self.opt.log("BALANCED OPTIMIZATION — Planning", 'success')
        self.opt.log("=" * 80, 'info')
        self.opt.log("", 'info')

        # Select TP pairs for PD (supports asymmetric prefill/decode TP)
        self.opt._select_tp_pairs()

        # Steps 4-5 for PD: Calculate feasible splits
        self.opt.log("STEPS 4-5: PD Resource Sizing & Feasible Splits", 'decision')
        self.opt.log("-" * 80, 'info')
        self.opt._calculate_feasible_splits()
        self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        ep_strategy = ThroughputStrategy(self.opt)

        # Steps 4-5 for EP: Calculate EP configs
        if getattr(self.opt.config, 'skip_ep', False):
            self.opt.log("STEPS 4-5: EP Configuration Space — SKIPPED (disabled by user)", 'decision')
            self.opt.ep_configs = []
        else:
            self.opt.log("STEPS 4-5: EP Configuration Space", 'decision')
            self.opt.log("-" * 80, 'info')
            ep_strategy._calculate_ep_configs()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # === Step 6: Aggregated Search (shared baseline) ===
        if getattr(self.opt.config, 'skip_aggregated', False):
            self.opt.log("STEP 6: Aggregated Configuration Search — SKIPPED (disabled by user)", 'decision')
            self.opt.aggregated_search_results = []
        else:
            self.opt.log("=" * 80, 'info')
            self.opt.log("BALANCED OPTIMIZATION — Aggregated Search", 'success')
            self.opt.log("=" * 80, 'info')
            self.opt.log("", 'info')

            self.opt.log("STEP 6: Aggregated Configuration Search", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._search_aggregated_configs()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # === Step 7: Architecture-Specific Testing ===
        self.opt.log("=" * 80, 'info')
        self.opt.log("BALANCED OPTIMIZATION — Architecture Testing", 'success')
        self.opt.log("=" * 80, 'info')
        self.opt.log("", 'info')

        # Step 7a for PD: Test P/D splits
        if getattr(self.opt.config, 'skip_pd', False):
            self.opt.log("STEP 7a: P/D Split Optimization — SKIPPED (disabled by user)", 'decision')
            self.opt.pareto_results = []
        else:
            self.opt.log("STEP 7a: P/D Split Optimization (Pareto Front)", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._optimize_pd_splits()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 7b for EP: Test EP configs
        if getattr(self.opt.config, 'skip_ep', False):
            self.opt.log("STEP 7b: EP Configuration Testing — SKIPPED (disabled by user)", 'decision')
            self.opt.ep_results = []
        else:
            self.opt.log("STEP 7b: EP Configuration Testing", 'decision')
            self.opt.log("-" * 80, 'info')
            ep_strategy._test_ep_configs()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 7c: D-EP (DP+EP) — DeepSeek-class MoE only; skipped for
        # architectures without DeepEP all-to-all. Own toggle (skip_dpep).
        if getattr(self.opt.config, 'skip_dpep', False):
            self.opt.log("STEP 7c: D-EP (DP+EP) Testing — SKIPPED (disabled by user)", 'decision')
        else:
            self.opt.log("STEP 7c: D-EP (DP+EP) Configuration Testing", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._calculate_dpep_configs()
            self.opt._test_dpep_configs()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # === Step 8: Three-way Comparison (no new tests) ===
        self.opt.log("=" * 80, 'info')
        self.opt.log("BALANCED OPTIMIZATION — Architecture Comparison", 'success')
        self.opt.log("=" * 80, 'info')
        self.opt.log("", 'info')

        self.opt.log("STEP 8: PD vs EP vs Aggregated Comparison", 'decision')
        if getattr(self.opt.config, 'skip_pd', False) or getattr(self.opt.config, 'skip_ep', False) or getattr(self.opt.config, 'skip_aggregated', False):
            self.opt.log("STEP 8: Architecture Comparison — SKIPPED (architecture deselected)", 'decision')
        else:
            self.opt.log("-" * 80, 'info')
            self._validate_three_way()
            self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        # Step 9: EPP Tuning (before latency search so it uses optimal EPP)
        self._run_epp_tuning_if_enabled()

        # Step 10: Latency-bounded throughput maximization (only if enabled)
        if self.opt._should_run_latency_bounded_search():
            self.opt._run_latency_bounded_search()
            self.opt.log("", 'info')

        # Step 11: Calibrated load / Concurrency sweep (user-controlled)
        if self.opt.config.calibrated_load_enabled and (len(self.opt.pareto_results) > 0 or len(self.opt.ep_results) > 0):
            self.opt._recalculate_achievable_concurrency()
            self.opt.log("STEP 11: Calibrated Load Validation & Concurrency Sweep", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._validate_at_calibrated_load()
            self.opt.log("", 'info')

        # Step 12: Speculative decoding comparison (conditional)
        self._run_speculative_if_enabled()

        # Step 13: Cache hit sweep (user-controlled)
        self._run_cache_sweep_if_enabled()
        self._run_lora_sweep_if_enabled()

    def _validate_three_way(self):
        """Step 8: Three-way comparison — best PD vs best EP vs Aggregated.

        No new tests — uses the best aggregated result from Step 6,
        the best PD from Step 7a, and the best EP from Step 7b.
        """
        has_pd = len(self.opt.pareto_results) > 0
        has_ep = self.opt.best_ep_result is not None
        has_agg = self.opt.aggregated_result is not None

        if not has_pd and not has_ep:
            self.opt.log("⚠️  No PD or EP results — skipping Step 8", 'warning')
            return

        if not has_agg:
            self.opt.log("⚠️  No aggregated results — skipping Step 8", 'warning')
            return

        # Get best PD config for the selected objective
        best_pd_split = None
        if has_pd:
            from core.orchestrator.parser import objective_percentile
            _pd_pctl = objective_percentile(self.opt.config)
            if _pd_pctl == 'throughput':
                best_pd_split, best_pd_result = max(
                    self.opt.pareto_results,
                    key=lambda x: x[1].throughput_mean or x[1].throughput_p90 or 0
                )
            else:
                best_pd_split, best_pd_result = min(
                    self.opt.pareto_results,
                    key=lambda x: getattr(x[1], f"ttft_{_pd_pctl}", None) or 1000000.0
                )
            pd_ttft = best_pd_result.ttft_p90 or best_pd_result.ttft_p50 or 0
            pd_tput = best_pd_result.throughput_mean or best_pd_result.throughput_p90 or 0
            self.opt.log(f"Best PD: {best_pd_split.prefill_pods}P×TP{best_pd_split.prefill_tp} + "
                         f"{best_pd_split.decode_pods}D×TP{best_pd_split.decode_tp}", 'info')
            self.opt.log(f"  TTFT p90: {pd_ttft:.1f}ms, Throughput mean: {pd_tput:.2f} req/s", 'info')

        # Get best EP config
        if has_ep:
            ep_cfg = self.opt.best_ep_config
            ep_ttft = self.opt.best_ep_result.ttft_p90 or self.opt.best_ep_result.ttft_p50 or 0
            ep_tput = self.opt.best_ep_result.throughput_mean or self.opt.best_ep_result.throughput_p90 or 0
            self.opt.log(f"Best EP: PTP={ep_cfg.prefill_tp} DTP={ep_cfg.decode_tp}, "
                         f"{ep_cfg.prefill_pods}P+{ep_cfg.decode_pods}D ({ep_cfg.total_gpus} GPUs)", 'info')
            self.opt.log(f"  TTFT p90: {ep_ttft:.1f}ms, Throughput mean: {ep_tput:.2f} req/s", 'info')

        agg_ttft = self.opt.aggregated_result.ttft_p90 or self.opt.aggregated_result.ttft_p50 or 1000000.0
        agg_tput = self.opt.aggregated_result.throughput_mean or self.opt.aggregated_result.throughput_p90 or 0.0
        self.opt.log(f"Best Aggregated: TP={self.opt.aggregated_tp}, "
                     f"{self.opt.aggregated_gpus // (self.opt.aggregated_tp * (self.opt.aggregated_pp or 1))} replicas", 'info')
        self.opt.log(f"  TTFT p90: {agg_ttft:.1f}ms, Throughput mean: {agg_tput:.2f} req/s", 'info')
        self.opt.log("", 'info')

        # Three-way comparison
        self.opt.log("📊 Three-Way Architecture Comparison:", 'decision')
        self.opt.log(f"  {'Architecture':<25} {'TTFT p90':>12} {'Throughput mean':>16}", 'info')
        self.opt.log(f"  {'-'*25} {'-'*12} {'-'*16}", 'info')
        self.opt.log(f"  {'Aggregated':<25} {agg_ttft:>10.1f}ms {agg_tput:>14.2f} req/s", 'info')

        if has_pd:
            pd_label = (f"PD ({best_pd_split.prefill_pods}P+"
                        f"{best_pd_split.decode_pods}D)")
            self.opt.log(f"  {pd_label:<25} {pd_ttft:>10.1f}ms {pd_tput:>14.2f} req/s", 'info')

        if has_ep:
            ep_label = f"EP ({ep_cfg.prefill_pods}P+{ep_cfg.decode_pods}D)"
            self.opt.log(f"  {ep_label:<25} {ep_ttft:>10.1f}ms {ep_tput:>14.2f} req/s", 'info')

        # Determine winners
        self.opt.log("", 'info')
        candidates = [('Aggregated', agg_ttft, agg_tput)]
        if has_pd:
            candidates.append(('PD', pd_ttft, pd_tput))
        if has_ep:
            candidates.append(('EP', ep_ttft, ep_tput))

        ttft_winner = min(candidates, key=lambda x: x[1])
        tput_winner = max(candidates, key=lambda x: x[2])

        self.opt.log(f"  🏆 Lowest TTFT: {ttft_winner[0]} ({ttft_winner[1]:.1f}ms)", 'success')
        self.opt.log(f"  🏆 Highest Throughput: {tput_winner[0]} ({tput_winner[2]:.2f} req/s)", 'success')

    def _should_run_step10(self) -> bool:
        """Check if Step 10 should run for balanced mode."""
        return (
            self.opt.achievable_concurrency is not None
            and not self.opt.config.use_achievable_qps
            and not self.opt.config.latency_constraint_enabled
            and (len(self.opt.pareto_results) > 0 or len(self.opt.ep_results) > 0)
        )

class SingleTestStrategy(OptimizationStrategy):
    """Single Test: Run one user-specified configuration — no sweeps, no optimization.

    Builds a TestConfig from the user's exact architecture/TP/pods, deploys,
    benchmarks, and records the result. Supports aggregated, PD, and EP.
    """

    def execute(self):
        self.opt.log("SINGLE TEST: Running user-specified configuration", 'decision')
        self.opt.log("-" * 80, 'info')

        cfg = self.opt.config
        arch = cfg.single_test_architecture or 'aggregated'

        # Respect the "what gets tested" unticks for the exact arch requested.
        skip_flag = {'aggregated': 'skip_aggregated', 'pd': 'skip_pd', 'ep': 'skip_ep'}.get(arch)
        if skip_flag and getattr(cfg, skip_flag, False):
            self.opt.log(f"SINGLE TEST: SKIPPED — {arch.upper()} disabled by user", 'decision')
            return

        # Without RDMA, PD and EP are not valid (KV transfer / expert routing
        # fall back to slow eth0) — only aggregated configs are tested.
        has_rdma = bool(self.opt.cluster_resources and self.opt.cluster_resources.has_rdma)
        if not has_rdma and arch in ('pd', 'ep') and not getattr(cfg, 'use_blis', False):
            self.opt.log(f"⛔ No RDMA detected — architecture '{arch}' is not valid "
                         f"without RDMA; forcing aggregated instead", 'warning')
            arch = 'aggregated'
            cfg.single_test_architecture = 'aggregated'

        self.opt.log(f"Architecture: {arch}", 'info')

        if arch == 'aggregated':
            tp = cfg.single_test_tp or 1
            replicas = cfg.single_test_replicas or 1
            pp = cfg.single_test_pipeline_parallelism or 1
            num_gpus = tp * pp * replicas
            pp_str = f", PP={pp}" if pp > 1 else ""
            self.opt.log(f"TP={tp}{pp_str}, {replicas} replicas ({num_gpus} GPUs)", 'info')

            test_config = self.opt._create_aggregated_config(
                tp=tp,
                num_gpus=num_gpus,
                isl=cfg.isl,
                osl=cfg.osl,
                test_id=f"single-agg-tp{tp}-pp{pp}-{replicas}r",
                use_concurrency=True,
                pipeline_parallel_size=pp,
            )

        elif arch in ('pd', 'ep'):
            split = self._single_disaggregated_split()
            self.opt.log(f"Prefill: {split.prefill_pods} pods × TP{split.prefill_tp}, "
                         f"Decode: {split.decode_pods} pods × TP{split.decode_tp} "
                         f"({split.total_gpus} GPUs)", 'info')
            test_config = (self.opt._create_pd_config(split) if arch == 'pd'
                           else self.opt._create_ep_config(split))
            test_config.test_id = (f"single-{arch}-{split.prefill_pods}p{split.decode_pods}d-"
                                   f"ptp{split.prefill_tp}-dtp{split.decode_tp}")

        else:
            self.opt.log(f"❌ Unknown architecture: {arch}", 'error')
            return

        # BLIS guards — infeasible configs must produce a failed TestResult,
        # not an empty run (so the DB/report can surface why 0 tests ran).
        if getattr(cfg, 'use_blis', False):
            try:
                _pp_check = int(getattr(test_config, 'pipeline_parallel_size', 0)
                                or getattr(cfg, 'single_test_pipeline_parallelism', 1) or 1)
            except Exception:
                _pp_check = 1
            if _pp_check and _pp_check > 1:
                msg = f"BLIS: single_test with PP={_pp_check} not simulatable — pipeline parallelism is not modeled by the simulator"
                self.opt.log(f"⛔ {msg}", 'error')
                import datetime as _dt
                from core.orchestrator.result import TestResult
                result = TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                                    deployment_success=False, deployment_ready=False,
                                    guidellm_success=False, metrics_collected=False,
                                    deployment_start_time=_dt.datetime.now().isoformat(),
                                    error_message=msg)
                self.opt._save_test_to_database(test_config, result)
                self.opt.all_test_results.append((test_config, result))
                return
            if not has_rdma and arch in ('pd', 'ep'):
                msg = f"BLIS: No RDMA detected — cannot run requested {arch.upper()} simulation (KV / expert fabric requires RDMA)"
                self.opt.log(f"⛔ {msg}", 'error')
                import datetime as _dt2
                from core.orchestrator.result import TestResult
                result = TestResult(test_id=test_config.test_id, architecture=test_config.architecture,
                                    deployment_success=False, deployment_ready=False,
                                    guidellm_success=False, metrics_collected=False,
                                    deployment_start_time=_dt2.datetime.now().isoformat(),
                                    error_message=msg)
                self.opt._save_test_to_database(test_config, result)
                self.opt.all_test_results.append((test_config, result))
                return

        self.opt.log("", 'info')
        sweep_after = (cfg.calibrated_load_enabled
                       or getattr(cfg, 'concurrency_sweep_count', None)
                       or getattr(cfg, 'concurrency_sweep_levels', None)
                       or getattr(cfg, 'epp_benchmark', False)
                       or (getattr(cfg, 'lora_sweep_enabled', False)
                           and getattr(cfg, 'lora_enabled', False)))

        # Check if already completed (resume case)
        if test_config.test_id in self.opt.completed_tests:
            self.opt.log(f"  ⏩ {test_config.test_id}: already completed — resuming from DB", 'info')
            row = self.opt.completed_tests[test_config.test_id]
            result = self.opt._make_test_result_from_db(row)
        elif getattr(cfg, 'use_blis', False):
            # BLIS simulation: no GPU pods, no guidellm — the simulator
            # runs our EPP config against the wizard's workload definition
            result = self.opt._run_blis_test(test_config)
            self.opt._save_test_to_database(test_config, result)
        else:
            result = self.opt.orchestrator.run_test(
                test_config,
                cleanup=not sweep_after,
                log_callback=lambda msg: self.opt.log(msg, 'info'),
                stop_check=self.opt._should_stop,
            )
            self.opt._save_test_to_database(test_config, result)

        self.opt.all_test_results.append((test_config, result))

        if result and result.guidellm_success:
            ttft = result.ttft_p90 or result.ttft_p50 or 0
            throughput = result.throughput_mean or result.throughput_p90 or 0
            self.opt.log(f"✅ TTFT p90: {ttft:.1f}ms, Throughput mean: {throughput:.2f} req/s", 'success')

            # Smart EPP Tuning (Step 9): benchmark EPP weight variants
            # (incl. the lora-affinity A/B) against this single config.
            # Publish the baseline result the downstream steps compare
            # against (Smart EPP tuning, calibrated load, LoRA sweep)
            if arch == 'pd':
                if not self.opt.pareto_results:
                    self.opt.pareto_results = [(split, result)]
            elif arch == 'ep':
                if not getattr(self.opt, 'best_ep_result', None):
                    self.opt.best_ep_result = result
                    self.opt.best_ep_config = split
                self.opt.ep_results = [(split, result)]
            else:
                if not self.opt.aggregated_result:
                    self.opt.aggregated_tp = tp
                    self.opt.aggregated_pp = cfg.single_test_pipeline_parallelism or None
                    self.opt.aggregated_gpus = num_gpus
                    self.opt.aggregated_result = result

            # Smart EPP Tuning (Step 9): benchmark EPP weight variants
            # (incl. the lora-affinity A/B) against this single config.
            if getattr(cfg, 'epp_benchmark', False) and not self.opt._should_stop():
                self.opt._benchmark_epp_strategies()
                self.opt._apply_best_epp_config()

            # Run calibrated load / concurrency sweep if enabled
            if cfg.calibrated_load_enabled and result:
                # Clean up the single test deployment before sweep deploys new pods
                self.opt.log("🧹 Cleaning up single test deployment before sweep...", 'info')
                if not getattr(cfg, 'use_blis', False):
                    self.opt.orchestrator.cleanup_deployment(test_config, log_callback=lambda msg: self.opt.log(msg, 'info'))
                self.opt.log("", 'info')
                self.opt.log("STEP 11: Calibrated Load / Concurrency Sweep", 'decision')
                self.opt.log("-" * 80, 'info')
                if arch == 'aggregated':
                    self.opt.aggregated_tp = tp
                    self.opt.aggregated_pp = cfg.single_test_pipeline_parallelism or None
                    self.opt.aggregated_gpus = num_gpus
                    self.opt.aggregated_result = result
                elif arch == 'pd':
                    self.opt.pareto_results = [(split, result)]
                elif arch == 'ep':
                    self.opt.best_ep_config = split
                    self.opt.best_ep_result = result
                self.opt._validate_at_calibrated_load()

            # LoRA adapter sweep (Step 14): re-test this configuration at
            # increasing adapter counts when the sweep is enabled. The
            # sweep picks its base from the published result above and
            # deploys each level fresh (per-level max_loras sizing).
            if (getattr(cfg, 'lora_enabled', False)
                    and getattr(cfg, 'lora_sweep_enabled', False)
                    and not self.opt._should_stop()):
                if getattr(cfg, 'use_blis', False):
                    self.opt.log('BLIS: LoRA adapter sweep is not modeled; skipping', 'warning')
                else:
                    self.opt.log("", 'info')
                    self.opt._run_lora_adapter_sweep()
        else:
            self.opt.log("❌ Test failed", 'error')


class AggregatedOnlyStrategy(OptimizationStrategy):
    """Aggregated Only: Skip architecture comparison, test only standard aggregated configs.

    Step 6: Search for best aggregated configuration across TP values
    Step 9: Latency-bounded throughput maximization (conditional)
    Step 11: Calibrated load / Concurrency sweep (conditional)
    """

    def execute(self):
        if getattr(self.opt.config, 'skip_aggregated', False):
            self.opt.log("Aggregated Only — SKIPPED (architecture disabled by user)", 'decision')
            self.opt.aggregated_search_results = []
            return
        self.opt.log("STEP 6: Aggregated Configuration Search", 'decision')
        self.opt.log("-" * 80, 'info')
        self.opt._search_aggregated_configs()
        self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        self._run_epp_tuning_if_enabled()

        if self.opt._should_run_latency_bounded_search():
            self.opt._run_latency_bounded_search()
            self.opt.log("", 'info')

        # Step 11: Calibrated load / Concurrency sweep
        if self.opt.config.calibrated_load_enabled and self.opt.aggregated_result:
            self.opt._validate_at_calibrated_load()
            self.opt.log("", 'info')

        self._run_speculative_if_enabled()
        self._run_cache_sweep_if_enabled()
        self._run_lora_sweep_if_enabled()


class PDOnlyStrategy(OptimizationStrategy):
    """PD Only: Test only Prefill/Decode disaggregation splits.

    Steps 4-5: Calculate feasible P/D splits from TP calibration data
    Step 7: Test all feasible PD splits, find Pareto front
    Step 9: Latency-bounded throughput maximization (conditional)
    """

    def execute(self):
        if getattr(self.opt.config, 'skip_pd', False):
            self.opt.log("PD Only — SKIPPED (architecture disabled by user)", 'decision')
            self.opt.pareto_results = []
            return
        self.opt._select_tp_pairs()

        self.opt.log("STEPS 4-5: Resource Sizing & Feasible Splits", 'decision')
        self.opt.log("-" * 80, 'info')
        self.opt._calculate_feasible_splits()
        self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        self.opt.log("STEP 7: P/D Split Optimization (Pareto Front)", 'decision')
        self.opt.log("-" * 80, 'info')
        self.opt._optimize_pd_splits()
        self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        self._run_epp_tuning_if_enabled()

        if self.opt._should_run_latency_bounded_search():
            self.opt._run_latency_bounded_search()
            self.opt.log("", 'info')

        # Step 11: Calibrated load / Concurrency sweep (user-controlled).
        # Mirrors the recipe strategy — without this, a pd_only run with the
        # Concurrency Sweep enabled silently skips it.
        if self.opt.config.calibrated_load_enabled and len(self.opt.pareto_results) > 0:
            self.opt._recalculate_achievable_concurrency()
            self.opt.log("STEP 11: Calibrated Load Validation", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._validate_at_calibrated_load()
            self.opt.log("", 'info')

        self._run_speculative_if_enabled()
        self._run_cache_sweep_if_enabled()
        self._run_lora_sweep_if_enabled()


class EPOnlyStrategy(OptimizationStrategy):
    """EP Only: Test only Expert Parallelism configurations.

    Steps 4-5: Enumerate EP configurations (TP x replicas)
    Step 7: Test EP configs at full workload, find best by throughput
    Step 9: Latency-bounded throughput maximization (conditional)
    """

    def execute(self):
        if getattr(self.opt.config, 'skip_ep', False):
            self.opt.log("EP Only — SKIPPED (architecture disabled by user)", 'decision')
            self.opt.ep_configs = []
            self.opt.ep_results = []
            return
        ep_strategy = ThroughputStrategy(self.opt)

        self.opt.log("STEPS 4-5: EP Configuration Space", 'decision')
        self.opt.log("-" * 80, 'info')
        ep_strategy._calculate_ep_configs()
        self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        self.opt.log("STEP 7: EP Configuration Testing (Throughput Optimization)", 'decision')
        self.opt.log("-" * 80, 'info')
        ep_strategy._test_ep_configs()
        self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        self._run_epp_tuning_if_enabled()

        if self.opt._should_run_latency_bounded_search():
            self.opt._run_latency_bounded_search()
            self.opt.log("", 'info')

        # Step 11: Calibrated load / Concurrency sweep (user-controlled).
        # Mirrors ThroughputStrategy — without this, an ep_only run with the
        # Concurrency Sweep enabled silently skips it.
        if self.opt.config.calibrated_load_enabled and len(self.opt.ep_results) > 0:
            self.opt._recalculate_achievable_concurrency()
            self.opt.log("STEP 11: Calibrated Load Validation", 'decision')
            self.opt.log("-" * 80, 'info')
            ep_strategy._validate_ep_at_calibrated_load()
            self.opt.log("", 'info')

        self._run_speculative_if_enabled()
        self._run_cache_sweep_if_enabled()
        self._run_lora_sweep_if_enabled()


class DPEPOnlyStrategy(OptimizationStrategy):
    """DP + EP Only: Independent GPU workers with distributed experts (TP=1).

    Each GPU runs an independent vLLM instance with full attention weights
    replicated locally and only its assigned subset of MoE experts. No TP
    all-reduce — communication is only the expert all-to-all. Best for MoE
    models with lightweight attention (MLA, DSA).

    Steps 4-5: Enumerate DPEP configurations (DP size per pod × pod count)
    Step 7: Test DPEP configurations at full workload
    Step 11: Calibrated load / Concurrency sweep (user-controlled)
    """

    def execute(self):
        if getattr(self.opt.config, 'skip_dpep', False):
            self.opt.log("DPEP Only — SKIPPED (D-EP disabled by user)", 'decision')
            return
        self.opt.log("STEPS 4-5: DPEP Configuration Space", 'decision')
        self.opt.log("-" * 80, 'info')
        self.opt._calculate_dpep_configs()
        self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        self.opt.log("STEP 7: DPEP Configuration Testing (Throughput)", 'decision')
        self.opt.log("-" * 80, 'info')
        self.opt._test_dpep_configs()
        self.opt.log("", 'info')
        if self.opt._should_stop():
            return

        self._run_epp_tuning_if_enabled()

        if self.opt._should_run_latency_bounded_search():
            self.opt._run_latency_bounded_search()
            self.opt.log("", 'info')

        # Step 11: Calibrated load / Concurrency sweep (user-controlled).
        # Same full path as PDOnlyStrategy — _validate_at_calibrated_load
        # sweeps ep_results (which carry the DPEP splits) and skips the
        # empty pd/agg branches. DPEP config rebuilds go through
        # _create_ep_config's dpep_dp_size delegation.
        if self.opt.config.calibrated_load_enabled and len(self.opt.ep_results) > 0:
            self.opt._recalculate_achievable_concurrency()
            self.opt.log("STEP 11: Calibrated Load Validation & Concurrency Sweep", 'decision')
            self.opt.log("-" * 80, 'info')
            self.opt._validate_at_calibrated_load()
            self.opt.log("", 'info')

        self._run_speculative_if_enabled()
        self._run_cache_sweep_if_enabled()
        self._run_lora_sweep_if_enabled()


class ConfigGenStrategy(OptimizationStrategy):
    """Config Generator: enumerate every deployable configuration for the
    scanned system + workload, render the EPP/inference YAMLs with full
    auto-tuning, and expose them for download. No tests, no deployment.

    Enumeration mirrors what the recipe would deploy at the real workload:
    - Aggregated: every valid TP (budget-filling replicas) + PP variants
    - PD: all valid splits per TP pair, smart-filtered to ~3 around the
      workload's analytical ideal ratio (same Smart balance as testing,
      with estimated instead of measured throughput)
    - EP: for MoE models, every valid TP x replicas
    """

    def _render_config(self, test_config, out_dir, cfg, recorded_cache):
        """Render one config's YAMLs. Returns (name, manifest_count)."""
        import os as _os
        import json as _json
        from core import PrereqManager

        name = test_config.test_id
        cfg_dir = _os.path.join(out_dir, name)
        _os.makedirs(cfg_dir, exist_ok=True)
        arch = test_config.architecture

        # 1. Inference deployment manifest(s)
        manifests_raw = self.opt._render_manifests_json(test_config) or "{}"
        manifests = _json.loads(manifests_raw) if isinstance(manifests_raw, str) else (manifests_raw or {})
        with open(_os.path.join(cfg_dir, "inference-deployment.yaml"), "w") as f:
            for mname, yaml_text in manifests.items():
                f.write(f"# ---- {mname} ----\n{yaml_text}\n")

        # 2. EPP + prereq manifests — rendered via recording kubectl,
        #    cached per architecture (same templates for all configs of
        #    one architecture)
        arch_key = f"prereq-{arch}"
        if arch_key not in recorded_cache:
            recorded = []

            class _Rec:
                def __init__(self, rc=0, stdout=""):
                    self.returncode, self.stdout, self.stderr = rc, stdout, ""
            class _RecordingKubectl:
                kubeconfig = "/dev/null"
                def run(self, args, **kw):
                    if args[:2] == ["apply", "-f"]:
                        recorded.append(kw.get("input_data") or "")
                        return _Rec(0)
                    if args and args[0] == "get":
                        # report everything missing so the manager applies it
                        return _Rec(1)
                    return _Rec(0)
                def run_json(self, args, **kw):
                    # Readiness polling: report ready so the recording run
                    # finishes instead of erroring on a missing method
                    if args and args[0] == "get":
                        return {"status": {"replicas": 1, "readyReplicas": 1,
                                           "availableReplicas": 1,
                                           "conditions": [{"type": "Available",
                                                           "status": "True"}]}}
                    return {}
            try:
                prereq_mgr = PrereqManager(
                    namespace=cfg.namespace,
                    kubectl_runner=_RecordingKubectl(),
                    scheduler_image=getattr(cfg, "scheduler_image", None),
                    gateway_class=getattr(cfg, "gateway_class", "istio"),
                )
                _ok = False
                _ok = prereq_mgr.deploy_prereqs(
                    architecture=arch,
                    log_callback=lambda msg: None,
                    epp_config=self.opt._build_epp_config(),
                    optimizer_config=cfg,
                )
                if not _ok:
                    self.opt.log(
                        f"   ⚠️  prereq render for {arch} reported failure — "
                        f"the bundle may be incomplete", 'warning')
            except Exception as _e:
                # An empty prereq bundle would ship a config that cannot
                # be applied — surface it instead of failing silently
                self.opt.log(
                    f"   ⚠️  prereq render failed for {arch}: {_e}", 'warning')
            if recorded and _ok:
                recorded_cache[arch_key] = "\n---\n".join(recorded)
            else:
                # Don't cache an incomplete render — the next config retries
                self.opt.log(
                    f"   ⚠️  prereq manifests for {arch} not cached "
                    f"(rendered={len(recorded)}, ok={_ok})", 'warning')

        _bundle = recorded_cache.get(arch_key, "")
        _prereq_path = _os.path.join(cfg_dir, "epp-prereq-manifests.yaml")
        if _bundle:
            with open(_prereq_path, "w") as f:
                f.write(_bundle)
        else:
            self.opt.log(
                f"   ⚠️  {name}: no prereq bundle available — "
                f"apply the EPP/RDMA manifests separately", 'warning')

        # The RDMA discovery ConfigMap is mounted into every model-server pod
        # (/scripts/discover_ib_hca.sh); emit it as its own file so users who
        # apply manifests individually still have it.
        try:
            # Slice the original document text (not a re-dump) so the script
            # stays a readable block scalar with its real formatting.
            _raw = recorded_cache.get(arch_key, "")
            _chunks = _raw.split("\n---\n")
            for _chunk in _chunks:
                if "name: rdma-discovery-script" in _chunk and "kind: ConfigMap" in _chunk:
                    with open(_os.path.join(cfg_dir, "rdma-discovery-script.yaml"), "w") as _f:
                        _f.write(_chunk.strip() + "\n")
                    break
        except Exception as _e:
            self.opt.log(
                f"   ⚠️  could not extract rdma-discovery-script.yaml: {_e}", 'warning')

        # 3. Raw EndpointPickerConfig
        epp = self.opt._build_epp_config() or {}
        raw = epp.get("raw_yaml")
        if raw:
            with open(_os.path.join(cfg_dir, "endpoint-picker-config.yaml"), "w") as f:
                f.write(raw)

        # 4. Config summary — auto-tuned params from the rendered YAML
        #    (computed during template rendering, not on the TestConfig)
        import re as _re
        rendered = ""
        _ip = _os.path.join(cfg_dir, "inference-deployment.yaml")
        if _os.path.isfile(_ip):
            with open(_ip) as f:
                rendered = f.read()

        def _arg(flag):
            m = _re.search(flag + r"[= ]([\d.]+)", rendered)
            return float(m.group(1)) if m else None

        # PD test configs carry prefill_replicas/decode_replicas (the
        # *_pods aliases are not populated by _create_pd_config)
        _pf_pods = (getattr(test_config, "prefill_pods", None)
                    or getattr(test_config, "prefill_replicas", None) or 0)
        _dc_pods = (getattr(test_config, "decode_pods", None)
                    or getattr(test_config, "decode_replicas", None) or 0)
        _pf_tp = (getattr(test_config, "prefill_tp", None)
                  or test_config.tensor_parallelism or 1)
        _dc_tp = (getattr(test_config, "decode_tp", None)
                  or test_config.tensor_parallelism or 1)
        _rep = getattr(test_config, "replicas", 1) or 1
        if arch in ("pd", "ep"):
            _gpus = _pf_pods * _pf_tp + _dc_pods * _dc_tp
            _replicas = _pf_pods + _dc_pods
        else:
            _gpus = test_config.tensor_parallelism * _rep
            _replicas = _rep
        # max_num_seqs / gpu_memory_utilization are computed per role and
        # kept on the TestConfig — vLLM does not receive them as CLI flags,
        # so parsing the rendered YAML would always yield null. Prefer the
        # flag when present, else the computed value.
        _is_split = arch in ("pd", "ep")
        _pf_gmu = getattr(test_config, "prefill_gpu_memory_utilization", None)
        _dc_gmu = getattr(test_config, "decode_gpu_memory_utilization", None)
        _pf_mns = getattr(test_config, "prefill_max_num_seqs", None)
        _dc_mns = getattr(test_config, "decode_max_num_seqs", None)
        summary = {
            "name": name,
            "architecture": arch,
            "tp": test_config.tensor_parallelism,
            "pp": getattr(test_config, "pipeline_parallel_size", None) or 1,
            "replicas": _replicas,
            "prefill_tp": _pf_tp if _is_split else None,
            "decode_tp": _dc_tp if _is_split else None,
            "prefill_pods": _pf_pods if _is_split else None,
            "decode_pods": _dc_pods if _is_split else None,
            "gpus": _gpus,
            "max_model_len": _arg("--max-model-len") or getattr(test_config, "max_model_len", None),
            # single-role value (prefill for PD/EP) + split values when applicable
            "max_num_seqs": (_arg("--max-num-seqs")
                             or getattr(test_config, "max_num_seqs", None)
                             or _pf_mns if _is_split else
                             (_arg("--max-num-seqs")
                              or getattr(test_config, "max_num_seqs", None))),
            "prefill_max_num_seqs": _pf_mns if _is_split else None,
            "decode_max_num_seqs": _dc_mns if _is_split else None,
            "gpu_memory_utilization": (_arg("--gpu-memory-utilization")
                                       or getattr(test_config, "gpu_memory_utilization", None)),
            "prefill_gpu_memory_utilization": _pf_gmu if _is_split else None,
            "decode_gpu_memory_utilization": _dc_gmu if _is_split else None,
            "block_size": _arg("--block-size") or getattr(test_config, "block_size", None),
        }
        with open(_os.path.join(cfg_dir, "config-summary.json"), "w") as f:
            _json.dump(summary, f, indent=1)
        return name, len(manifests)

    def execute(self):
        import os as _os
        import json as _json
        import datetime as _dt
        from core.orchestrator.result import TestResult as _TR

        self.opt.log("⚙️ CONFIG GENERATOR — enumerating configurations, no tests will run", 'decision')
        self.opt.log("-" * 80, 'info')

        cfg = self.opt.config
        total_gpus = cfg.total_gpus or 16

        out_dir = f"/mnt/storage/generated-configs/{self.opt.run_id}"
        _os.makedirs(out_dir, exist_ok=True)
        recorded_cache = {}
        configs = []
        errors = []

        # ── 1. Aggregated: every valid TP (budget-filling) + PP variants ──
        agg_tp = self.opt._get_valid_tp_options("aggregated")
        self.opt.log(f"   Aggregated: {len(agg_tp)} valid TP option(s): {agg_tp}", 'info')
        pp_supported = self.opt._load_pp_supported_architectures() if hasattr(self.opt, "_load_pp_supported_architectures") else []
        model_arch = (((self.opt._model_config or {}).get("architectures") or [""])[0]
                      if self.opt._model_config else "")
        can_pp = model_arch in pp_supported if pp_supported else False

        for tp in agg_tp:
            replicas = max(1, total_gpus // tp)
            try:
                tc = self.opt._create_aggregated_config(
                    tp=tp, num_gpus=tp * replicas, isl=cfg.isl, osl=cfg.osl,
                    test_id=f"agg-tp{tp}-{replicas}r",
                    use_concurrency=True)
                name, n = self._render_config(tc, out_dir, cfg, recorded_cache)
                configs.append(name)
            except Exception as e:
                errors.append(f"agg-tp{tp}: {e}")

            if can_pp and tp <= 4:
                for pp in (2, 4):
                    if total_gpus // (tp * pp) >= 1:
                        try:
                            tc = self.opt._create_aggregated_config(
                                tp=tp, num_gpus=total_gpus, isl=cfg.isl, osl=cfg.osl,
                                test_id=f"agg-tp{tp}-pp{pp}-{total_gpus // (tp * pp)}r",
                                use_concurrency=True, pipeline_parallel_size=pp)
                            name, n = self._render_config(tc, out_dir, cfg, recorded_cache)
                            configs.append(name)
                        except Exception as e:
                            errors.append(f"agg-tp{tp}-pp{pp}: {e}")

        # ── 2. PD: all valid splits, smart-filtered around the ideal ratio ──
        prefill_tps = self.opt._get_valid_tp_options("prefill")
        decode_tps = self.opt._get_valid_tp_options("decode")
        tp_pairs = [(ptp, dtp) for ptp in prefill_tps for dtp in decode_tps]
        self.opt.log(f"   PD: {len(tp_pairs)} TP pair(s), Smart balance filter", 'info')

        # Analytical ideal decode-pod count from the workload shape
        # (same formula as _smart_pd_search but with estimated throughput
        # ratio instead of measured: decode/prefill TPSG ratio ~ 1 for
        # balanced estimate, adjusted by ISL/OSL cache-adjusted costs)
        cache_hit = getattr(cfg, "prefix_cache_hit_pct", 0) or 0
        active_fraction = 1.0 - cache_hit / 100.0
        prefill_cost = cfg.isl * active_fraction
        decode_cost = cfg.osl
        n_pd = 0
        pd_splits = []
        for ptp, dtp in tp_pairs:
            # enumerate all valid splits for this pair (VRAM/budget-filtered)
            usable = total_gpus
            all_splits = []
            for pg in range(ptp, usable, ptp):
                dg = usable - pg
                if dg >= dtp and dg % dtp == 0:
                    all_splits.append((pg // ptp, dg // dtp, pg, dg))
            if not all_splits:
                continue
            # smart filter: ~3 splits around the analytical ideal
            total_cost = prefill_cost + decode_cost or 1
            ideal_prefill_frac = prefill_cost / total_cost
            ideal_pg = ideal_prefill_frac * usable
            scored = sorted(all_splits,
                            key=lambda s: abs(s[2] - ideal_pg))
            for pp_pods, dp_pods, pg, dg in scored[:3]:
                from core.optimizer.config import FeasibleSplit
                split = FeasibleSplit(
                    prefill_pods=pp_pods, decode_pods=dp_pods,
                    prefill_tp=ptp, decode_tp=dtp,
                    prefill_gpus=pg, decode_gpus=dg, total_gpus=usable,
                    prefill_pct=pg / usable * 100)
                try:
                    tc = self.opt._create_pd_config(split)
                    tc.test_id = f"pd-{pp_pods}p{dp_pods}d-ptp{ptp}-dtp{dtp}"
                    name, n = self._render_config(tc, out_dir, cfg, recorded_cache)
                    configs.append(name)
                    n_pd += 1
                    pd_splits.append((ptp, dtp, pp_pods, dp_pods, pg, dg, split))
                except Exception as e:
                    errors.append(f"pd-{ptp}/{dtp}: {e}")

        # ── 3. EP: MoE models only ──
        # EP reuses the PD split shape with expert-parallel flags. EPLB
        # requires num_experts % ep_ranks == 0 for BOTH roles, so only
        # splits whose per-role GPU counts divide the expert count are
        # deployable (128 experts on 16 GPUs → 8/8 is the only split).
        n_ep = 0
        is_moe = bool(getattr(self.opt, "_is_moe", False))
        num_experts = int(getattr(self.opt, "_num_experts", 0) or 0)
        if not is_moe:
            self.opt.log("   EP: skipped (not a MoE model)", 'info')
        elif num_experts <= 0:
            self.opt.log("   EP: skipped (expert count unknown)", 'info')
        else:
            # EPLB divisibility: experts % ep_ranks == 0 in both roles.
            # The template passes ONE num_redundant_experts (= decode
            # ranks) to both roles, so the redundancy must divide the
            # prefill ranks too, i.e. the smaller rank count divides the
            # larger one.
            valid_eps = [(ptp, dtp, pp, dp, pg, dg, sp)
                         for (ptp, dtp, pp, dp, pg, dg, sp) in pd_splits
                         if dg > 0 and num_experts % pg == 0 and num_experts % dg == 0
                         and (max(pg, dg) % min(pg, dg) == 0)]
            self.opt.log(
                f"   EP: {len(valid_eps)} deployable split(s) from "
                f"{len(pd_splits)} PD splits ({num_experts} experts — "
                f"both role rank counts must divide it)", 'info')
            if not valid_eps:
                self.opt.log(
                    f"   EP: no valid split — {total_gpus} GPUs across two roles "
                    f"cannot both divide {num_experts} experts (need GPUs per "
                    f"role ∈ divisors of {num_experts})", 'warning')
            for ptp, dtp, pp_pods, dp_pods, pg, dg, split in valid_eps:
                try:
                    tc = self.opt._create_ep_config(split)
                    tc.test_id = f"ep-{pp_pods}p{dp_pods}d-ptp{ptp}-dtp{dtp}"
                    name, n = self._render_config(tc, out_dir, cfg, recorded_cache)
                    configs.append(name)
                    n_ep += 1
                except Exception as e:
                    errors.append(f"ep-{ptp}/{dtp}-{pp_pods}p{dp_pods}d: {e}")

        # ── Index + DB placeholder rows ──
        index = {"configs": configs, "total": len(configs),
                 "aggregated": len(configs) - n_pd - n_ep, "pd": n_pd, "ep": n_ep,
                 "errors": errors}
        with open(_os.path.join(out_dir, "index.json"), "w") as f:
            _json.dump(index, f, indent=1)

        # Save one test row per config so the report builder has data
        # (the report route 404s with zero test_configurations rows).
        # The generated-configs tab reads from the API; these rows just
        # make the report shell render.
        from core.config_generator import TestConfig as _TC
        for name in configs:
            _sp = _os.path.join(out_dir, name, "config-summary.json")
            _summary = {}
            try:
                with open(_sp) as f:
                    _summary = _json.load(f)
            except Exception:
                pass
            _tc = _TC(
                test_id=name,
                architecture=_summary.get("architecture", "aggregated"),
                model_name=cfg.model_name,
                namespace=cfg.namespace,
                isl=cfg.isl, osl=cfg.osl,
                num_users=int(getattr(cfg, "qps", 100) or 100),
                tensor_parallelism=_summary.get("tp", 1),
                replicas=_summary.get("replicas", 1),
                max_model_len=_summary.get("max_model_len"),
            )
            _tc.test_config_json = _json.dumps(_summary)
            _result = _TR(
                test_id=name,
                architecture=_summary.get("architecture", "aggregated"),
                deployment_success=True,
                deployment_ready=True,
                guidellm_success=True,
                metrics_collected=True,
                deployment_start_time=_dt.datetime.now().isoformat(),
                service_endpoint="config-generator",
            )
            _result.blis_metrics = _summary
            self.opt._save_test_to_database(_tc, _result)

        self.opt.log("", 'info')
        self.opt.log(f"📁 Generated {len(configs)} configurations: "
                     f"{index['aggregated']} aggregated, {n_pd} PD, {n_ep} EP", 'success')
        if errors:
            self.opt.log(f"   ⚠️ {len(errors)} render error(s): {errors[:3]}", 'warning')
        self.opt.log(f"📁 Output: {out_dir}", 'success')
        self.opt.log(f"📥 Download all: /api/runs/{self.opt.run_id}/configs", 'success')
        self.opt.log(f"📥 Download one: /api/runs/{self.opt.run_id}/configs/<name>", 'success')


class LongRunStrategy(OptimizationStrategy):
    """Long Run (Soak): ONE deployment, N benchmark cycles of the SAME
    workload — for memory-leak / CPU-drift / degradation detection.

    The deployment is created once (cycle 1) and reused by every subsequent
    cycle via the runner's ♻️ reuse path: all cycles share deploy_key while
    each keeps its own test_id (own DB row, artifacts, profiles). The
    workload is identical every cycle so cross-cycle comparison is
    apples-to-apples. Between cycles a random 1-5 min settle pause lets
    caches quiesce. Failed cycles are recorded and the run continues.
    """

    def _resource_snapshot(self, deploy_key):
        """Sample pod RSS/CPU right after a cycle (leak trend signal)."""
        import subprocess
        try:
            r = subprocess.run(
                ["kubectl", "get", "pods", "-n", self.opt.orchestrator.namespace,
                 "-l", f"llm-d.ai/test-id={deploy_key}",
                 "-o", "jsonpath={range .items[*]}{.metadata.name}{'\\n'}{end}"],
                capture_output=True, text=True, timeout=20)
            pods = [p for p in r.stdout.strip().split("\n") if p]
            if not pods:
                return None
            snap = {}
            for pod in pods:
                t = subprocess.run(
                    ["kubectl", "top", "pod", pod, "-n", self.opt.orchestrator.namespace,
                     "--no-headers"],
                    capture_output=True, text=True, timeout=20)
                if t.returncode == 0 and t.stdout.strip():
                    parts = t.stdout.split()
                    if len(parts) >= 3:
                        try:
                            snap[pod] = {
                                "cpu_m": int(parts[1].rstrip("m")) if parts[1].endswith("m") else int(float(parts[1])),
                                "rss_mb": int(parts[2].rstrip("Mi")) if parts[2].endswith("Mi") else int(float(parts[2])),
                            }
                        except ValueError:
                            pass
                # Memory breakdown of the vLLM server process (smaps_rollup):
                # anonymous vs private vs swap — a leak shows as monotonic
                # anonymous growth while total RSS creeps up
                m = subprocess.run(
                    ["kubectl", "exec", pod, "-n", self.opt.orchestrator.namespace,
                     "-c", "vllm", "--", "bash", "-c",
                     # Match the vLLM server process specifically: its cmdline is
                     # 'python3 /tmp/_vllm_patched serve ...'. A plain substring
                     # grep also matched this exec'd shell (cmdline contains the
                     # string as a grep argument) and read the shell's smaps.
                     "PID=$(for p in /proc/[0-9]*; do "
                     "tr '\\0' ' ' < $p/cmdline 2>/dev/null | grep -q '^python3 /tmp/_vllm_patched' && basename $p && break; done); "
                     "[ -n \"$PID\" ] && cat /proc/$PID/smaps_rollup 2>/dev/null || true"],
                    capture_output=True, text=True, timeout=20)
                if m.returncode == 0 and m.stdout:
                    entry = snap.setdefault(pod, {})
                    for line in m.stdout.split("\n"):
                        kv = line.split(":", 1)
                        if len(kv) != 2:
                            continue
                        k = kv[0].strip()
                        try:
                            v_kb = int(kv[1].strip().split()[0])
                        except (ValueError, IndexError):
                            continue
                        if k == "Rss":
                            entry["proc_rss_mb"] = round(v_kb / 1024, 1)
                        elif k == "Pss":
                            entry["pss_mb"] = round(v_kb / 1024, 1)
                        elif k == "Anonymous":
                            entry["anon_mb"] = round(v_kb / 1024, 1)
                        elif k == "Private_Dirty":
                            entry["priv_mb"] = round(v_kb / 1024, 1)
                        elif k == "Swap":
                            entry["swap_mb"] = round(v_kb / 1024, 1)
            return snap or None
        except Exception:
            return None

    def execute(self):
        import copy
        import time as _time

        cfg = self.opt.config
        cycles = max(1, int(getattr(cfg, 'long_run_cycles', 10) or 10))

        self.opt.log("LONG RUN (SOAK): one deployment, cycled workload", 'decision')
        self.opt.log("-" * 80, 'info')
        self.opt.log(f"Cycles: {cycles} | Workload: identical every cycle | Settle pause: 90s fixed", 'info')

        arch = cfg.single_test_architecture or 'aggregated'
        has_rdma = bool(self.opt.cluster_resources and self.opt.cluster_resources.has_rdma)
        if not has_rdma and arch in ('pd', 'ep') and not getattr(cfg, 'use_blis', False):
            self.opt.log(f"⛔ No RDMA — architecture '{arch}' not valid; forcing aggregated", 'warning')
            arch = 'aggregated'
            cfg.single_test_architecture = 'aggregated'

        if arch == 'aggregated':
            tp = cfg.single_test_tp or 1
            replicas = cfg.single_test_replicas or 1
            pp = cfg.single_test_pipeline_parallelism or 1
            num_gpus = tp * pp * replicas
            base = self.opt._create_aggregated_config(
                tp=tp, num_gpus=num_gpus, isl=cfg.isl, osl=cfg.osl,
                test_id=f"longrun-agg-tp{tp}-pp{pp}-{replicas}r",
                use_concurrency=True, pipeline_parallel_size=pp,
            )
        elif arch in ('pd', 'ep'):
            split = self._single_disaggregated_split()
            base = (self.opt._create_pd_config(split) if arch == 'pd'
                    else self.opt._create_ep_config(split))
            base.test_id = (f"longrun-{arch}-{split.prefill_pods}p{split.decode_pods}d-"
                            f"ptp{split.prefill_tp}-dtp{split.decode_tp}")
        else:
            self.opt.log(f"❌ Unknown architecture: {arch}", 'error')
            return

        # BLIS guards — infeasible long-run configs produce a failed TestResult, not empty
        if getattr(cfg, 'use_blis', False):
            try:
                _pp_lr = int(getattr(base, 'pipeline_parallel_size', 0)
                             or getattr(cfg, 'single_test_pipeline_parallelism', 1) or 1)
            except Exception:
                _pp_lr = 1
            if _pp_lr and _pp_lr > 1:
                msg = f"BLIS: long_run with PP={_pp_lr} not simulatable — pipeline parallelism is not modeled by the simulator"
                self.opt.log(f"⛔ {msg}", 'error')
                import datetime as _dt_lr
                from core.orchestrator.result import TestResult
                result = TestResult(test_id=base.test_id, architecture=base.architecture,
                                    deployment_success=False, deployment_ready=False,
                                    guidellm_success=False, metrics_collected=False,
                                    deployment_start_time=_dt_lr.datetime.now().isoformat(),
                                    error_message=msg)
                self.opt._save_test_to_database(base, result)
                self.opt.all_test_results.append((base, result))
                return
            if not has_rdma and arch in ('pd', 'ep'):
                msg = f"BLIS: No RDMA detected — cannot run requested {arch.upper()} simulation (KV / expert fabric requires RDMA)"
                self.opt.log(f"⛔ {msg}", 'error')
                import datetime as _dt_lr2
                from core.orchestrator.result import TestResult
                result = TestResult(test_id=base.test_id, architecture=base.architecture,
                                    deployment_success=False, deployment_ready=False,
                                    guidellm_success=False, metrics_collected=False,
                                    deployment_start_time=_dt_lr2.datetime.now().isoformat(),
                                    error_message=msg)
                self.opt._save_test_to_database(base, result)
                self.opt.all_test_results.append((base, result))
                return

        # All cycles share one deployment identity
        base.deploy_key = base.test_id

        # Long-run test-ids are deterministic (longrun-<arch>-tpN-...-cNNN),
        # so a previous run's artifacts at the same paths would be
        # overwritten cycle by cycle. Archive them before cycle 1 writes.
        try:
            import glob
            import os
            import shutil
            import time as _t
            _art = [] if getattr(cfg, 'use_blis', False) else glob.glob(f"/mnt/storage/test-artifacts/{base.test_id}-c*")
            _res = [] if getattr(cfg, 'use_blis', False) else glob.glob(f"/mnt/storage/results/{base.test_id}-c*")
            if _art or _res:
                _stamp = _t.strftime('%Y%m%d-%H%M%S')
                _adir = f"/mnt/storage/test-artifacts/run-archive-{_stamp}"
                _rdir = f"/mnt/storage/results-run-archive-{_stamp}"
                if _art:
                    os.makedirs(_adir, exist_ok=True)
                    for d in _art:
                        shutil.move(d, os.path.join(_adir, os.path.basename(d)))
                if _res:
                    os.makedirs(_rdir, exist_ok=True)
                    for d in _res:
                        shutil.move(d, os.path.join(_rdir, os.path.basename(d)))
                self.opt.log(
                    f"   📦 Archived {len(_art)} artifact dir(s) + {len(_res)} results dir(s) "
                    f"from a previous run → run-archive-{_stamp}", 'info')
        except Exception as e:
            self.opt.log(f"   ⚠️ Artifact archive failed (non-fatal): {e}", 'warning')
        self.opt.log(f"Deployment: {base.deploy_key} (created once, reused for all cycles)", 'info')

        completed = 0
        for cycle in range(1, cycles + 1):
            if self.opt._should_stop():
                self.opt.log("🛑 Long run stopped by user", 'warning')
                break

            cycle_id = f"{base.test_id}-c{cycle:03d}"
            if cycle_id in self.opt.completed_tests:
                self.opt.log(f"  ⏩ Cycle {cycle}/{cycles}: already completed — resuming", 'info')
                continue

            self.opt.log("", 'info')
            self.opt.log(f"🔄 CYCLE {cycle}/{cycles} — {cycle_id}", 'decision')

            cycle_cfg = copy.deepcopy(base)
            cycle_cfg.test_id = cycle_id
            cycle_cfg.deploy_key = base.deploy_key
            self.opt.log(
                f"   Workload: ISL={cycle_cfg.isl} OSL={cycle_cfg.osl} users={cycle_cfg.num_users} "
                f"hit%={getattr(cycle_cfg, 'prefix_cache_hit_pct', None)} "
                f"turn_delay={getattr(cycle_cfg, 'turn_delay', None)}", 'info')

            result = None
            # One retry per cycle: soak runs are long, and a transient
            # transport error (kubectl exec stream reset) would otherwise
            # leave a hole in the cycle series.
            for _attempt in (1, 2):
                try:
                    if getattr(cfg, 'use_blis', False):
                        # BLIS simulation: no deployment to reuse, no guidellm
                        # workers — each cycle is an independent simulation of
                        # the same scenario (deterministic: identical cycles
                        # prove pipeline stability; there is no drift to catch
                        # in a DES)
                        result = self.opt._run_blis_test(cycle_cfg)
                    else:
                        result = self.opt.orchestrator.run_test(
                            cycle_cfg,
                            cleanup=False,
                            log_callback=lambda msg: self.opt.log(msg, 'info'),
                            stop_check=self.opt._should_stop,
                        )
                except Exception as e:
                    self.opt.log(f"  ⚠️ Cycle {cycle} raised: {e}", 'warning')
                    result = None
                    if _attempt == 1 and not self.opt._should_stop():
                        self.opt.log(f"  ↻ Retrying cycle {cycle} once", 'info')
                        continue
                    # Failure result for the DB save path — a real TestResult
                    # with defaults (the bare duck-typed object crashed the
                    # saver, which reads .gpu_utilization and friends)
                    import datetime as _dt
                    from core.orchestrator.result import TestResult as _TR
                    result = _TR(
                        test_id=cycle_id,
                        architecture=base.architecture,
                        deployment_success=False,
                        deployment_ready=False,
                        guidellm_success=False,
                        metrics_collected=False,
                        deployment_start_time=_dt.datetime.now().isoformat(),
                        error_message=f"cycle exception: {e}",
                    )
                    break

                if (result and getattr(result, 'guidellm_success', False)) \
                        or _attempt == 2 or self.opt._should_stop():
                    break
                self.opt.log(f"  ↻ Cycle {cycle} did not complete — retrying once", 'info')

            # Leak signal: pod RSS/CPU right after this cycle
            if not getattr(cfg, 'use_blis', False):
                try:
                    result.resource_snapshot = self._resource_snapshot(base.deploy_key)
                    if result.resource_snapshot:
                        rss = sum(v["rss_mb"] for v in result.resource_snapshot.values())
                        self.opt.log(f"   📊 Pod resources: {len(result.resource_snapshot)} pods, "
                                     f"{rss} MiB total RSS", 'info')
                except Exception:
                    pass

            try:
                self.opt._save_test_to_database(cycle_cfg, result)
            except Exception as e:
                self.opt.log(f"  ⚠️ DB save failed for cycle {cycle}: {e}", 'warning')
            self.opt.all_test_results.append((cycle_cfg, result))
            completed += 1

            if result and getattr(result, 'guidellm_success', False):
                ttft = result.ttft_p90 or result.ttft_p50 or 0
                tps = result.throughput_mean or result.throughput_p90 or 0
                self.opt.log(f"  ✅ Cycle {cycle}: TTFT p90 {ttft:.1f}ms, {tps:.2f} req/s", 'success')
            else:
                self.opt.log(f"  ❌ Cycle {cycle} failed — recorded, continuing", 'warning')

            # Hygiene: kill leftover guidellm worker processes on the
            # workload pod — they hold GiBs of RSS across cycles and
            # eventually exhaust the pod (fork failures starve the next
            # cycle's benchmark). Zombies are reaped by the pod's PID 1.
            if not getattr(cfg, 'use_blis', False):
                try:
                    import subprocess as _sp
                    import os as _os
                    _wp = getattr(self.opt.orchestrator, "_guidellm_pod_name", None)
                    if not _wp:
                        _r = _sp.run(
                            ["kubectl", "get", "pods", "-n", self.opt.orchestrator.namespace,
                             "-l", "app=serveit-workload",
                             "-o", "jsonpath={.items[0].metadata.name}"],
                            capture_output=True, text=True, timeout=15,
                            env=dict(_os.environ))
                        _wp = _r.stdout.strip() if _r.returncode == 0 else ""
                    if _wp:
                        _sp.run(
                            ["kubectl", "exec", _wp, "-n", self.opt.orchestrator.namespace,
                             "--", "bash", "-c",
                             "pkill -f guidellm 2>/dev/null; pkill -f pt_data_worker 2>/dev/null; true"],
                            capture_output=True, timeout=30,
                            env=dict(_os.environ))
                except Exception:
                    pass

            # Fixed settle pause between cycles (not after the last) —
            # identical every cycle so cross-cycle timing is comparable
            if cycle < cycles and not self.opt._should_stop() and not getattr(cfg, 'use_blis', False):
                pause = 90  # 90 seconds, fixed
                self.opt.log(f"  ⏸️ Settle pause: 90s before cycle {cycle + 1}", 'info')
                for _ in range(pause):
                    if self.opt._should_stop():
                        break
                    _time.sleep(1)

        self.opt.log("", 'info')
        self.opt.log(f"LONG RUN COMPLETE: {completed}/{cycles} cycles executed", 'decision')
        self.opt.log("   Deployment left for end-of-run cleanup (pods were never restarted between cycles)", 'info')
