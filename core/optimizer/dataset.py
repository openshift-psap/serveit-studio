"""Dataset generation for optimization workloads."""

import os
import hashlib


def _random_pool_size(concurrency, isl, osl, duration, max_requests=None):
    if max_requests:
        return max(int(max_requests) * 3, 100)
    from core.optimizer.tp_calibration import _calibration_pool_size
    streams = max(1, int(concurrency or 1))
    seconds = int(duration or 300)
    return max(streams * seconds * 3, _calibration_pool_size(streams, isl, osl, seconds) * 3, 100)


def apply_multi_turn_prefix_config(config, log=None):
    """Derive prefix_tokens/prefix_count for multi-turn synthetic workloads.

    Pure config mapping (no dataset I/O). MUST run before max_model_len is
    computed: guidellm adds prefix_buckets tokens ON TOP of prompt_tokens,
    so the final turn of an N-turn conversation needs
    prefix + N*isl + (N-1)*osl tokens of context. When this ran only at
    dataset-prep time (after max_model_len), the prefix was missing from
    the context budget and late-turn requests 400'd on context length
    (run-56: prefix 1800 needed, only 1635 headroom in the 5% multiplier).

    Idempotent: skips when prefix_tokens is already set. Returns True when
    the config was updated.
    """
    if int(getattr(config, 'turns', 1) or 1) <= 1:
        return False
    if getattr(config, 'prefix_tokens', None):
        return False
    hit_pct = int(getattr(config, 'prefix_cache_hit_pct', 0) or 0)
    if hit_pct <= 0:
        return False
    isl = int(config.isl or 0)
    cache_mode = getattr(config, 'prefix_cache_mode', 'identical') or 'identical'
    prefix_tokens = int(isl * hit_pct / 100)
    if cache_mode == 'multi_group':
        groups = int(getattr(config, 'prefix_cache_groups', 5) or 5)
    else:
        groups = 1
    config.prefix_tokens = prefix_tokens
    config.prefix_count = groups
    if log:
        log(f"   Multi-turn prefix cache: {cache_mode}, {hit_pct}% → "
            f"prefix_tokens={prefix_tokens}, prefix_count={groups}", 'info')
    return True


class DatasetMixin:
    """Mixin providing dataset generation methods for RecipeOptimizer."""

    def _dataset_mode(self):
        """Return the dataset generation mode based on config."""
        if getattr(self.config, 'dataset_source_mode', None) == 'wekatrace':
            return 'wekatrace'
        return 'corpus' if getattr(self.config, 'use_corpus', False) else 'random'

    def _compute_dataset_seed(self, **overrides):
        """Compute a deterministic seed from ALL dataset parameters.

        Includes model, ISL, OSL, stdev, mode, hit_pct, turns, corpus,
        first_prompt_tokens, prefix_tokens — everything that affects
        the generated dataset. Two different configs always produce
        different seeds.
        """
        cfg = self.config
        parts = [
            str(overrides.get('model', cfg.model_name)),
            str(overrides.get('isl', cfg.isl)),
            str(overrides.get('osl', cfg.osl)),
            str(overrides.get('isl_stdev', cfg.isl_stdev or 0)),
            str(overrides.get('osl_stdev', cfg.osl_stdev or 0)),
            str(overrides.get('mode', self._dataset_mode())),
            str(overrides.get('hit_pct', cfg.prefix_cache_hit_pct or 0)),
            str(overrides.get('cache_mode', cfg.prefix_cache_mode or 'identical')),
            str(overrides.get('groups', cfg.prefix_cache_groups or 0)),
            str(overrides.get('turns', getattr(cfg, 'turns', 1) or 1)),
            str(overrides.get('first_prompt_tokens', getattr(cfg, 'first_prompt_tokens', 0) or 0)),
            str(overrides.get('prefix_tokens', getattr(cfg, 'prefix_tokens', 0) or 0)),
            str(overrides.get('prefix_count', getattr(cfg, 'prefix_count', 1) or 1)),
            str(overrides.get('use_corpus', getattr(cfg, 'use_corpus', False))),
        ]
        seed_input = ':'.join(parts)
        return int(hashlib.sha256(seed_input.encode()).hexdigest()[:8], 16)

    def _save_seed_config(self, seed, config_dict):
        """Save seed → config mapping to database for reproduction."""
        if not self.db_manager:
            return
        try:
            import json
            from datetime import datetime
            with self.db_manager.get_connection() as conn:
                conn.execute(
                    'INSERT OR REPLACE INTO dataset_seeds (seed, config_json, created_at) VALUES (?, ?, ?)',
                    (seed, json.dumps(config_dict), datetime.now().isoformat())
                )
        except Exception as e:
            self.log(f"   Warning: failed to save seed config: {e}", 'warning')

    def _generate_random_dataset(self):
        """Generate a dataset with unique random prompts on the workload pod.

        Runs generate_dataset script on the workload pod via kubectl exec.
        The dataset is written directly to the workload pod's shared storage.
        """
        isl = self.config.isl
        osl = self.config.osl
        mode = self._dataset_mode()
        seed = getattr(self.config, 'prefix_cache_seed', None)
        if not seed:
            seed = self._compute_dataset_seed(mode=mode)

        # Concurrency is not a request rate: fast models can process many
        # requests per stream per second and exhaust a duration-based file.
        # Use the same bounded-throughput estimate as TP calibration, with
        # additional slack. Preserve explicit max-request sizing.
        pool_size = _random_pool_size(getattr(self.config, 'qps', 1), isl, osl,
                                      getattr(self.config, 'test_duration', 300),
                                      getattr(self.config, 'max_requests', None))

        # WekaTrace: the converter's per-request token cap changes dataset
        # content — bake it into the path so a cap change busts the cache
        # instead of reusing a dataset generated under the old limit.
        _wt_cap = ''
        if mode == 'wekatrace':
            mml = getattr(self.config, 'max_model_len', None)
            if mml:
                _osl_cap = int(getattr(self.config, 'osl', 512) or 512)
                _wt_cap = f'-cap{int(mml) - _osl_cap - 512}'

        dataset_path = f'/mnt/storage/prefix-cache-datasets/{mode}-workload-{isl}-{osl}-{seed}{_wt_cap}.jsonl'

        # Ensure workload pod is running
        self.orchestrator.ensure_guidellm_pod(self.config, log_callback=lambda msg: self.log(msg, 'info'))

        kubectl = self.orchestrator.deployment_manager.kubectl
        pod_name = self.orchestrator._guidellm_pod_name
        exists = kubectl.run(
            ['exec', pod_name, '-n', self.config.namespace, '--',
             'test', '-f', dataset_path], check=False
        ).returncode == 0

        isl_stdev = self.config.isl_stdev or 0
        osl_stdev = self.config.osl_stdev or 0

        if exists:
            self.log(f"   Reusing existing random dataset on workload pod: {os.path.basename(dataset_path)}", 'info')
        else:
            corpus_note = ' (real text corpus)' if mode == 'corpus' else ''
            self.log(f"Generating {mode} dataset on workload pod: {pool_size} rows, ISL={isl}, OSL={osl}{corpus_note}", 'info')
            if mode == 'wekatrace':
                traces_path = getattr(self.config, 'wekatrace_source', '/app/traces/cc-traces-weka.jsonl')
                max_traces = int(getattr(self.config, 'wekatrace_max_traces', 0) or 0)
                cmd = (
                    f'generate_wekatrace_dataset'
                    f' --traces "{traces_path}"'
                    f' --model "{self.config.model_name}"'
                    f' --output {dataset_path}'
                    f' --max-traces {max_traces}'
                    f' --block-content corpus'
                    f' --seed {seed}'
                )
                # Cap request ISL at the model's context budget so trace
                # requests beyond max_model_len don't 400 on context length.
                if _wt_cap:
                    cmd += f' --max-is-tokens {_wt_cap[4:]}'
            else:
                cmd = (
                    f'generate_dataset'
                    f' --model "{self.config.model_name}"'
                    f' --isl {isl} --osl {osl}'
                    f' --seed {seed} --rows {pool_size}'
                    f' --output {dataset_path}'
                    f' --mode {mode}'
                )
                if isl_stdev > 0:
                    cmd += f' --isl-stdev {isl_stdev}'
                if osl_stdev > 0:
                    cmd += f' --osl-stdev {osl_stdev}'

            result = kubectl.run(
                ['exec', pod_name, '-n', self.config.namespace, '--', 'bash', '-c', cmd],
                check=False, timeout=3600
            )
            if result.returncode != 0:
                self.log(f"   ❌ Dataset generation failed: {result.stderr[:200]}", 'error')
                raise RuntimeError("Failed to generate random dataset on workload pod")
            if result.stderr:
                for line in result.stderr.strip().splitlines():
                    self.log(f"   {line}", 'info')

        self.random_dataset_path = dataset_path
        self._save_seed_config(seed, {
            'type': 'single_turn', 'model': self.config.model_name,
            'isl': isl, 'osl': osl, 'isl_stdev': isl_stdev, 'osl_stdev': osl_stdev,
            'mode': mode, 'rows': pool_size, 'use_corpus': getattr(self.config, 'use_corpus', False),
        })
        return dataset_path

    def _generate_calibration_dataset(self, isl: int, osl: int, label: str = 'calibration', pool_size: int = 0):
        """Generate a dataset for calibration tests.

        Pre-generates prompts so guidellm doesn't regenerate synthetic
        tokens for every test in the sweep. Especially important for
        long-context prefill (ISL=100K) where synthetic generation is slow.
        """
        seed = self._compute_dataset_seed(isl=isl, osl=osl, mode='calibration')

        pool_size = max(pool_size, 10)
        dataset_path = f'/mnt/storage/prefix-cache-datasets/calibration-{label}-{isl}-{osl}-{seed}.jsonl'

        try:
            self.orchestrator.ensure_guidellm_pod(self.config, log_callback=lambda msg: self.log(msg, 'info'))
            kubectl = self.orchestrator.deployment_manager.kubectl
            pod_name = self.orchestrator._guidellm_pod_name

            exists = kubectl.run(
                ['exec', pod_name, '-n', self.config.namespace, '--',
                 'test', '-f', dataset_path], check=False
            ).returncode == 0

            if exists:
                self.log(f"   Reusing calibration dataset ({label}): {os.path.basename(dataset_path)}", 'info')
            else:
                # Calibration always uses synthetic (random) mode — corpus mode
                # fails for very short ISL (e.g. ISL=1 for decode calibration).
                mode = 'random'
                self.log(f"   Generating calibration dataset ({label}, synthetic): {pool_size} rows, ISL={isl}, OSL={osl}", 'info')
                cmd = (
                    f'generate_dataset'
                    f' --model "{self.config.model_name}"'
                    f' --isl {isl} --osl {osl}'
                    f' --seed {seed} --rows {pool_size}'
                    f' --output {dataset_path}'
                    f' --mode {mode}'
                )
                result = kubectl.run(
                    ['exec', pod_name, '-n', self.config.namespace, '--', 'bash', '-c', cmd],
                    check=False, timeout=3600
                )
                if result.returncode != 0:
                    self.log("   ⚠️  Calibration dataset generation failed, falling back to synthetic", 'warning')
                    return None

            return dataset_path
        except Exception as e:
            self.log(f"   ⚠️  Calibration dataset generation failed ({e}), falling back to synthetic", 'warning')
            return None

    def _generate_prefix_cache_dataset(self):
        """Generate a prefix cache dataset on the workload pod.

        For single-turn: uses the fast generate_dataset script.
        For multi-turn: delegates to generate_turn_dataset with prefix_buckets
        mapped from the prefix cache mode settings.
        """
        hit_pct = self.config.prefix_cache_hit_pct
        isl = self.config.isl
        osl = self.config.osl
        is_multi_turn = getattr(self.config, 'turns', 1) > 1

        # Multi-turn with prefix cache: map prefix cache modes to prefix_buckets.
        # Keep workload in synthetic mode — guidellm generates conversations
        # natively (turns, delays, first_prompt_tokens, prefix_buckets) and its
        # file-based loader cannot consume generate_turn_dataset's flat
        # conversation_turns JSONL (see pipeline.py TODO). The prefix buckets are
        # plumbed into the synthetic data args by the orchestrator.
        if is_multi_turn:
            # Derivation lives in apply_multi_turn_prefix_config (also runs
            # pre-max_model_len in the pipeline); call for the log line and
            # any config not yet derived.
            apply_multi_turn_prefix_config(self.config, log=self.log)
            self.log("   Multi-turn workload uses guidellm synthetic mode with real "
                     "corpus text (wikitext-103 baked into the workload image, patched "
                     "into the text generator) — turns, delays, and prefix buckets "
                     "stay native", 'info')
            return

        cache_mode = self.config.prefix_cache_mode or 'identical'
        groups_str = str(self.config.prefix_cache_groups or 5) if cache_mode == 'multi_group' else '0'
        if self.config.prefix_cache_seed is not None:
            seed = self.config.prefix_cache_seed
        else:
            seed = self._compute_dataset_seed(hit_pct=hit_pct, cache_mode=cache_mode, groups=int(groups_str))
            self.config.prefix_cache_seed = seed

        gpu_vram_gb = getattr(self, '_gpu_vram_gb', 80.0)
        total_gpus = self.config.total_gpus
        model_size_gb = self._estimate_model_size_gb()
        available_cache_gb = max(1, total_gpus * gpu_vram_gb * 0.9 - model_size_gb)
        cacheable_tokens = available_cache_gb * 1024 * 1024 * 1024 / 512
        cacheable_sequences = max(100, int(cacheable_tokens / isl))
        pool_size = max(1000, int(cacheable_sequences * 1.5))
        min_rows = int(getattr(self.config, 'qps', 100) * getattr(self.config, 'test_duration', 300) * 1.5)
        pool_size = max(pool_size, min_rows)
        if getattr(self.config, 'use_corpus', False):
            pool_size = min(pool_size, min_rows)  # corpus: cap at actual need, no excess
        else:
            pool_size = min(pool_size, 100000)

        dataset_path = f'/mnt/storage/prefix-cache-datasets/prefix-cache-{cache_mode}-{seed}.jsonl'

        corpus_label = ' (real text corpus)' if getattr(self.config, 'use_corpus', False) else ''
        self.log(f"Generating prefix cache dataset: {hit_pct}% hit ratio, {pool_size} rows, seed={seed}{corpus_label}", 'info')
        self.log(f"   Estimated cacheable sequences: {cacheable_sequences}", 'info')
        self.log(f"   Mode: {cache_mode}", 'info')

        # Ensure workload pod is running
        self.orchestrator.ensure_guidellm_pod(self.config, log_callback=lambda msg: self.log(msg, 'info'))

        kubectl = self.orchestrator.deployment_manager.kubectl
        pod_name = self.orchestrator._guidellm_pod_name
        exists = kubectl.run(
            ['exec', pod_name, '-n', self.config.namespace, '--',
             'test', '-f', dataset_path], check=False
        ).returncode == 0

        isl_stdev = self.config.isl_stdev or 0
        osl_stdev = self.config.osl_stdev or 0
        groups = int(self.config.prefix_cache_groups or 5) if cache_mode == 'multi_group' else 0
        structured_prefix = getattr(self.config, 'structured_prefix', False)

        if exists:
            self.log(f"   Reusing existing dataset: {os.path.basename(dataset_path)}", 'info')
        else:
            if structured_prefix and hit_pct > 0:
                prefix_groups = groups if groups > 0 else 5
                max_isl = isl + (int(isl_stdev) if isl_stdev > 0 else 0)
                cmd = (
                    f'generate_dataset'
                    f' --model "{self.config.model_name}"'
                    f' --isl {isl} --osl {osl}'
                    f' --seed {seed} --rows {pool_size}'
                    f' --output {dataset_path}'
                    f' --mode prefix_group'
                    f' --hit-pct {hit_pct}'
                    f' --prefix-groups {prefix_groups}'
                )
                self.log(f"   Structured prefix mode: {prefix_groups} groups, {hit_pct}% prefix per row (ISL {isl}-{max_isl})", 'info')
            else:
                cmd = (
                    f'generate_dataset'
                    f' --model "{self.config.model_name}"'
                    f' --isl {isl} --osl {osl}'
                    f' --seed {seed} --rows {pool_size}'
                    f' --output {dataset_path}'
                    f' --mode cache --hit-pct {hit_pct}'
                )
            if isl_stdev > 0:
                cmd += f' --isl-stdev {isl_stdev}'
            if osl_stdev > 0:
                cmd += f' --osl-stdev {osl_stdev}'
            if getattr(self.config, 'use_corpus', False):
                cmd += ' --use-corpus'

            result = kubectl.run(
                ['exec', pod_name, '-n', self.config.namespace, '--', 'bash', '-c', cmd],
                check=False, timeout=3600
            )
            if result.returncode != 0:
                self.log(f"   ❌ Dataset generation failed: {result.stderr[:200]}", 'error')
                raise RuntimeError("Failed to generate prefix cache dataset on workload pod")
            if result.stderr:
                for line in result.stderr.strip().splitlines():
                    self.log(f"   {line}", 'info')

        self.config.workload_mode = 'dataset'
        self.config.dataset_source = dataset_path
        self.config.dataset_column = 'prompt'
        self.config.dataset_max_output = osl
        self.log("   Workload switched to dataset mode for prefix cache simulation", 'info')

        self._save_seed_config(seed, {
            'type': 'single_turn', 'model': self.config.model_name,
            'isl': isl, 'osl': osl, 'isl_stdev': isl_stdev, 'osl_stdev': osl_stdev,
            'mode': 'prefix_group' if (structured_prefix and hit_pct > 0) else 'cache',
            'hit_pct': hit_pct, 'prefix_groups': groups if cache_mode == 'multi_group' else 0,
            'rows': pool_size, 'use_corpus': getattr(self.config, 'use_corpus', False),
        })

        # Persist seed to DB so resume regenerates the same dataset
        if self.run_id and self.db_manager:
            try:
                with self.db_manager.get_connection() as conn:
                    conn.execute(
                        'UPDATE optimization_runs SET prefix_cache_seed = ? WHERE id = ?',
                        (seed, self.run_id)
                    )
            except Exception as e:
                self.log(f"   Warning: failed to persist seed to DB: {e}", 'warning')
