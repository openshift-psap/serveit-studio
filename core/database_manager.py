"""
Database manager for ServeIt Studio optimization results.
Provides immediate persistence of test results to SQLite database.
"""

import sqlite3
import json
import os
from contextlib import contextmanager
from datetime import datetime
from typing import Optional, Dict, Any, List
from pathlib import Path

from .config_generator import TestConfig
from .test_orchestrator import TestResult
from .metrics_analyzer import MetricsAnalyzer
from .secret_store import encrypt, decrypt, PREFIX


def _attempt_is_better(new_p99, new_tps, new_tput_p90, prev_p99, prev_tps, prev_tput_p90,
                       goal='latency', percentile='p99', new_quality=None, prev_quality=None):
    """True if attempt A (new) beats attempt B (previous best in the main table).

    Throughput-objective runs keep the higher throughput_p90; latency runs keep
    the lower TTFT at the configured percentile. A quality='discard' attempt
    never displaces a trusted row. Missing measurements never win.
    """
    if new_quality == 'discard':
        # A degraded attempt never displaces a trusted one.
        return False
    if prev_quality == 'discard' and new_quality != 'discard':
        # An unmeasurable challenger never displaces a discarded row either —
        # the replacement must carry evidence of its own.
        if goal == 'throughput':
            return (new_tput_p90 or 0) > 0
        return (new_p99 is not None and new_p99 > 0)
    if goal == 'throughput':
        if (new_tput_p90 or 0) <= 0:
            return False
        if (prev_tput_p90 or 0) <= 0:
            return True
        if abs(new_tput_p90 - prev_tput_p90) > 1e-6:
            return new_tput_p90 > prev_tput_p90
        return (new_tps or 0) > (prev_tps or 0)
    new_latency = new_p99  # caller passes the configured percentile column
    prev_latency = prev_p99
    if new_latency is None or new_latency <= 0:
        return False  # missing or phantom measurement never wins
    if prev_latency is None or prev_latency <= 0:
        return True  # a real measurement beats an empty/phantom incumbent
    if abs(new_latency - prev_latency) > 1e-9:
        return new_latency < prev_latency
    return (new_tps or 0) > (prev_tps or 0)


class DatabaseManager:
    """
    Manages database operations for ServeIt Studio optimization runs.
    Supports immediate test result persistence.
    """

    def __init__(self, db_path: str = '/mnt/storage/serveit.db'):
        """
        Initialize database manager.

        Args:
            db_path: Path to SQLite database file
        """
        self.db_path = db_path
        self._ensure_tables()

    @contextmanager
    def get_connection(self):
        """Get database connection with automatic commit/rollback."""
        conn = sqlite3.connect(self.db_path)
        if self.db_path != ':memory:':
            os.chmod(self.db_path, 0o600)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _ensure_tables(self):
        """Ensure required tables exist."""
        with self.get_connection() as conn:
            cursor = conn.cursor()

            # Create optimization_runs table if not exists
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS optimization_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_name TEXT UNIQUE NOT NULL,
                    model TEXT NOT NULL,
                    isl INTEGER NOT NULL,
                    osl INTEGER NOT NULL,
                    num_users INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    optimal_config TEXT,
                    notes TEXT,
                    current_test_index INTEGER DEFAULT 0,
                    last_deployed_config TEXT,
                    deployment_status TEXT,
                    pods_deployed TEXT,
                    goal TEXT,
                    test_duration INTEGER DEFAULT 300,
                    max_gpus INTEGER DEFAULT 16,
                    use_achievable_qps INTEGER DEFAULT 0,
                    isl_stdev INTEGER,
                    osl_stdev INTEGER,
                    turns INTEGER DEFAULT 1,
                    config_json TEXT,
                    constraint_notes TEXT,
                    latency_constraint_enabled INTEGER DEFAULT 0,
                    latency_constraint_ms INTEGER DEFAULT 500,
                    latency_constraint_percentile TEXT DEFAULT 'p99',
                    workload_mode TEXT DEFAULT 'synthetic',
                    dataset_source TEXT,
                    dataset_column TEXT,
                    dataset_max_output INTEGER DEFAULT 256,
                    rate_type TEXT DEFAULT 'concurrent',
                    prefix_cache_hit_pct INTEGER DEFAULT 0,
                    prefix_cache_seed INTEGER,
                    recipe_request_yaml TEXT
                )
            ''')

            # Create test_configurations table if not exists
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS test_configurations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    config_name TEXT NOT NULL,
                    prefill_pods INTEGER NOT NULL,
                    decode_pods INTEGER NOT NULL,
                    tensor_parallelism INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    ttft_p50 REAL,
                    ttft_p90 REAL,
                    ttft_p95 REAL,
                    ttft_p99 REAL,
                    itl_p50 REAL,
                    itl_p90 REAL,
                    itl_p95 REAL,
                    itl_p99 REAL,
                    throughput_p50 REAL,
                    throughput_p90 REAL,
                    throughput_p95 REAL,
                    throughput_p99 REAL,
                    gpu_utilization REAL,
                    kv_cache_usage REAL,
                    started_at TEXT,
                    completed_at TEXT,
                    metrics_json TEXT,
                    manifests_yaml TEXT,
                    architecture TEXT,
                    decode_tp INTEGER,
                    guidellm_raw_json TEXT,
                    guidellm_command TEXT,
                    test_config_json TEXT,
                    lora_num_adapters INTEGER,
                    lora_max_loras INTEGER,
                    profiles_blob TEXT,
                    quality TEXT DEFAULT 'ok',
                    FOREIGN KEY (run_id) REFERENCES optimization_runs (id),
                    UNIQUE(run_id, config_name)
                )
            ''')

            # Migrations: add columns to existing tables (no-op on fresh DBs)
            _migrations = [
                ('optimization_runs', 'goal', 'TEXT'),
                ('optimization_runs', 'test_duration', 'INTEGER DEFAULT 300'),
                ('optimization_runs', 'max_gpus', 'INTEGER DEFAULT 16'),
                ('optimization_runs', 'use_achievable_qps', 'INTEGER DEFAULT 0'),
                ('optimization_runs', 'isl_stdev', 'INTEGER'),
                ('optimization_runs', 'osl_stdev', 'INTEGER'),
                ('optimization_runs', 'turns', 'INTEGER DEFAULT 1'),
                ('optimization_runs', 'config_json', 'TEXT'),
                ('optimization_runs', 'constraint_notes', 'TEXT'),
                ('optimization_runs', 'latency_constraint_enabled', 'INTEGER DEFAULT 0'),
                ('optimization_runs', 'latency_constraint_ms', 'INTEGER DEFAULT 500'),
                ('optimization_runs', 'latency_constraint_percentile', "TEXT DEFAULT 'p99'"),
                ('optimization_runs', 'workload_mode', "TEXT DEFAULT 'synthetic'"),
                ('optimization_runs', 'dataset_source', 'TEXT'),
                ('optimization_runs', 'dataset_column', 'TEXT'),
                ('optimization_runs', 'dataset_max_output', 'INTEGER DEFAULT 256'),
                ('optimization_runs', 'rate_type', "TEXT DEFAULT 'concurrent'"),
                ('optimization_runs', 'prefix_cache_hit_pct', 'INTEGER DEFAULT 0'),
                    ('mlflow_config', 'project_name', 'TEXT'),
                ('optimization_runs', 'prefix_cache_seed', 'INTEGER'),
                ('optimization_runs', 'recipe_request_yaml', 'TEXT'),
                ('test_configurations', 'manifests_yaml', 'TEXT'),
                ('test_configurations', 'architecture', 'TEXT'),
                ('test_configurations', 'decode_tp', 'INTEGER'),
                ('test_configurations', 'guidellm_raw_json', 'TEXT'),
                ('test_configurations', 'guidellm_command', 'TEXT'),
                ('test_configurations', 'test_config_json', 'TEXT'),
                ('test_configurations', 'lora_num_adapters', 'INTEGER'),
                ('test_configurations', 'lora_max_loras', 'INTEGER'),
                ('test_configurations', 'profiles_blob', 'TEXT'),
                ('test_configurations', 'quality', "TEXT DEFAULT 'ok'"),
            ]
            for table, col, col_type in _migrations:
                try:
                    cursor.execute(f'ALTER TABLE {table} ADD COLUMN {col} {col_type}')
                except sqlite3.OperationalError:
                    pass

            # Create optuna_trials table for per-trial Optuna search results
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS optuna_trials (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    optimization_step TEXT NOT NULL,
                    trial_number INTEGER NOT NULL,
                    trial_params_json TEXT NOT NULL,
                    test_id TEXT NOT NULL,
                    guidellm_success INTEGER,
                    ttft_ms REAL,
                    throughput REAL,
                    target_percentile TEXT,
                    constraint_target_ms REAL,
                    meets_constraint INTEGER,
                    objective_value REAL,
                    trial_state TEXT,
                    created_at TEXT NOT NULL,
                    metrics_json TEXT,
                    FOREIGN KEY (run_id) REFERENCES optimization_runs (id),
                    UNIQUE(run_id, optimization_step, trial_number)
                )
            ''')

            # Create optuna_studies table for study-level summaries
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS optuna_studies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    optimization_step TEXT NOT NULL,
                    constraint_config_json TEXT,
                    search_range_json TEXT,
                    total_trials INTEGER,
                    feasible_trials INTEGER,
                    best_trial_number INTEGER,
                    best_params_json TEXT,
                    best_throughput REAL,
                    best_latency_ms REAL,
                    best_config_source TEXT,
                    study_status TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    FOREIGN KEY (run_id) REFERENCES optimization_runs (id),
                    UNIQUE(run_id, optimization_step)
                )
            ''')

            # Create latency_search_trials table for binary search results
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS latency_search_trials (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    architecture TEXT NOT NULL,
                    trial_number INTEGER NOT NULL,
                    search_phase TEXT NOT NULL,
                    concurrency INTEGER NOT NULL,
                    test_id TEXT NOT NULL,
                    guidellm_success INTEGER,
                    meets_sla INTEGER,
                    ttft_p50 REAL,
                    ttft_p90 REAL,
                    ttft_p95 REAL,
                    ttft_p99 REAL,
                    itl_p50 REAL,
                    itl_p90 REAL,
                    itl_p95 REAL,
                    itl_p99 REAL,
                    throughput_p50 REAL,
                    throughput_p90 REAL,
                    throughput_p95 REAL,
                    throughput_p99 REAL,
                    target_ms REAL,
                    target_percentile TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES optimization_runs (id),
                    UNIQUE(run_id, architecture, trial_number)
                )
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS pod_error_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    test_id TEXT NOT NULL,
                    architecture TEXT,
                    summary TEXT,
                    errors_json TEXT NOT NULL,
                    pod_count INTEGER,
                    error_count INTEGER,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES optimization_runs (id)
                )
            ''')

            cursor.execute('''
                CREATE TABLE IF NOT EXISTS mlflow_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    tracking_uri TEXT NOT NULL,
                    username TEXT,
                    password TEXT,
                    experiment_name TEXT,
                    updated_at TEXT
                )
            ''')

            existing = conn.execute('SELECT password FROM mlflow_config WHERE id = 1').fetchone()
            if existing and existing['password'] and not existing['password'].startswith(PREFIX):
                conn.execute('PRAGMA secure_delete = ON')
                conn.execute('UPDATE mlflow_config SET password = ? WHERE id = 1',
                             (encrypt(existing['password'], self.db_path),))

    def get_mlflow_config(self) -> Optional[Dict]:
        with self.get_connection() as conn:
            row = conn.execute('SELECT * FROM mlflow_config WHERE id = 1').fetchone()
            if row:
                result = dict(row)
                result['password'] = decrypt(result.get('password'), self.db_path)
                return result
            return None

    def save_mlflow_config(self, tracking_uri: str, username: str = None,
                           password: str = None, experiment_name: str = None,
                           insecure_tls: bool = False, project_name: str = None):
        with self.get_connection() as conn:
            # Add missing columns (older installs)
            for col, default in (('insecure_tls', 'INTEGER DEFAULT 1'),
                                 ('project_name', 'TEXT')):
                try:
                    conn.execute(f'ALTER TABLE mlflow_config ADD COLUMN {col} {default}')
                except Exception:
                    pass
            if password is None:
                existing = conn.execute('SELECT password FROM mlflow_config WHERE id = 1').fetchone()
                if existing:
                    password = existing['password']
            if project_name is None:
                existing = conn.execute('SELECT project_name FROM mlflow_config WHERE id = 1').fetchone()
                if existing and existing['project_name']:
                    project_name = existing['project_name']
            password = encrypt(password, self.db_path)
            conn.execute('''
                INSERT INTO mlflow_config (id, tracking_uri, username, password, experiment_name, project_name, insecure_tls, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    tracking_uri=excluded.tracking_uri,
                    username=excluded.username,
                    password=excluded.password,
                    experiment_name=excluded.experiment_name,
                    project_name=excluded.project_name,
                    insecure_tls=excluded.insecure_tls,
                    updated_at=excluded.updated_at
            ''', (tracking_uri, username, password, experiment_name, project_name, 1 if insecure_tls else 0, datetime.now().isoformat()))

    def save_pod_errors(self, run_id: int, test_id: str, errors_json: str,
                        architecture: Optional[str] = None):
        """Save pod error scan results."""
        scan_data = json.loads(errors_json)
        with self.get_connection() as conn:
            conn.execute('''
                INSERT INTO pod_error_logs
                (run_id, test_id, architecture, summary, errors_json,
                 pod_count, error_count, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                run_id, test_id, architecture,
                scan_data.get('summary', ''),
                errors_json,
                len(scan_data.get('pod_reports', [])),
                sum(len(r.get('errors', [])) for r in scan_data.get('pod_reports', [])),
                datetime.now().isoformat()
            ))

    def create_optimization_run(
        self,
        run_name: str,
        model: str,
        isl: int,
        osl: int,
        num_users: int,
        notes: Optional[str] = None,
        config_dict: Optional[Dict[str, Any]] = None,
        recipe_request_yaml: Optional[str] = None,
    ) -> int:
        """
        Create a new optimization run record.

        Args:
            run_name: Unique name for the run
            model: Model name/path
            isl: Input sequence length
            osl: Output sequence length
            num_users: Number of concurrent users
            notes: Optional notes
            config_dict: Full RecipeOptimizerConfig as dict (from config.to_dict())
            recipe_request_yaml: Original recipe-request YAML (redacted) for report display

        Returns:
            run_id: ID of created run
        """
        config_json = json.dumps(config_dict) if config_dict else None

        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute('''
                    INSERT INTO optimization_runs
                    (run_name, model, isl, osl, num_users, status, created_at, notes,
                     goal, test_duration, max_gpus, use_achievable_qps,
                     isl_stdev, osl_stdev, turns, config_json,
                     latency_constraint_enabled, latency_constraint_ms,
                     latency_constraint_percentile,
                     workload_mode, dataset_source, dataset_column, dataset_max_output,
                     rate_type, prefix_cache_hit_pct, prefix_cache_seed,
                     recipe_request_yaml)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    run_name,
                    model,
                    isl,
                    osl,
                    num_users,
                    'running',
                    datetime.now().isoformat(),
                    notes,
                    config_dict.get('objective') if config_dict else None,
                    config_dict.get('test_duration', 300) if config_dict else 300,
                    config_dict.get('total_gpus', 16) if config_dict else 16,
                    1 if (config_dict or {}).get('use_achievable_qps') else 0,
                    config_dict.get('isl_stdev') if config_dict else None,
                    config_dict.get('osl_stdev') if config_dict else None,
                    config_dict.get('turns', 1) if config_dict else 1,
                    config_json,
                    1 if (config_dict or {}).get('latency_constraint_enabled') else 0,
                    config_dict.get('latency_constraint_ms', 500) if config_dict else 500,
                    config_dict.get('latency_constraint_percentile', 'p99') if config_dict else 'p99',
                    config_dict.get('workload_mode', 'synthetic') if config_dict else 'synthetic',
                    config_dict.get('dataset_source') if config_dict else None,
                    config_dict.get('dataset_column') if config_dict else None,
                    config_dict.get('dataset_max_output', 256) if config_dict else 256,
                    config_dict.get('rate_type', 'concurrent') if config_dict else 'concurrent',
                    config_dict.get('prefix_cache_hit_pct', 0) if config_dict else 0,
                    config_dict.get('prefix_cache_seed') if config_dict else None,
                    recipe_request_yaml,
                ))
            except sqlite3.OperationalError as e:
                if 'no such column' in str(e).lower() and 'recipe_request_yaml' in str(e).lower():
                    cursor.execute('''
                        INSERT INTO optimization_runs
                        (run_name, model, isl, osl, num_users, status, created_at, notes,
                         goal, test_duration, max_gpus, use_achievable_qps,
                         isl_stdev, osl_stdev, turns, config_json,
                         latency_constraint_enabled, latency_constraint_ms,
                         latency_constraint_percentile,
                         workload_mode, dataset_source, dataset_column, dataset_max_output,
                         rate_type, prefix_cache_hit_pct, prefix_cache_seed)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        run_name,
                        model,
                        isl,
                        osl,
                        num_users,
                        'running',
                        datetime.now().isoformat(),
                        notes,
                        config_dict.get('objective') if config_dict else None,
                        config_dict.get('test_duration', 300) if config_dict else 300,
                        config_dict.get('total_gpus', 16) if config_dict else 16,
                        1 if (config_dict or {}).get('use_achievable_qps') else 0,
                        config_dict.get('isl_stdev') if config_dict else None,
                        config_dict.get('osl_stdev') if config_dict else None,
                        config_dict.get('turns', 1) if config_dict else 1,
                        config_json,
                        1 if (config_dict or {}).get('latency_constraint_enabled') else 0,
                        config_dict.get('latency_constraint_ms', 500) if config_dict else 500,
                        config_dict.get('latency_constraint_percentile', 'p99') if config_dict else 'p99',
                        config_dict.get('workload_mode', 'synthetic') if config_dict else 'synthetic',
                        config_dict.get('dataset_source') if config_dict else None,
                        config_dict.get('dataset_column') if config_dict else None,
                        config_dict.get('dataset_max_output', 256) if config_dict else 256,
                        config_dict.get('rate_type', 'concurrent') if config_dict else 'concurrent',
                        config_dict.get('prefix_cache_hit_pct', 0) if config_dict else 0,
                        config_dict.get('prefix_cache_seed') if config_dict else None,
                    ))
                else:
                    raise
            return cursor.lastrowid

    def insert_test_result(
        self,
        run_id: int,
        test_config: TestConfig,
        test_result: TestResult,
        metrics: Optional[Dict[str, Any]] = None,
        manifests_yaml: Optional[str] = None,
        objective: Optional[str] = None,
        percentile: Optional[str] = None,
        quality: Optional[str] = None,
    ):
        """Insert test result immediately after test completes.

        Analyzes metrics.json to fill in missing data and calculate per-GPU breakdowns.

        Args:
            run_id: ID of the optimization run
            test_config: Test configuration
            test_result: Test result from orchestrator
            metrics: Additional metrics (guidellm + Thanos)
            objective: 'latency' or 'throughput' — drives best-attempt selection
            percentile: latency percentile used for latency objective (p50/p90/p95/p99)
            quality: NIXL-derived quality flag for the attempt
        """
        # Extract architecture info
        architecture = test_config.architecture or 'aggregated'

        # For pd/ep, use prefill/decode counts; for aggregated, use replicas
        if architecture in ('pd', 'ep'):
            prefill_pods = test_config.prefill_replicas or 0
            decode_pods = test_config.decode_replicas or 0
        else:
            prefill_pods = test_config.replicas or 0
            decode_pods = 0

        # Default metrics if not provided; never consume a caller's live object
        quality = quality if quality is not None else ('discard' if (
            (getattr(test_result, 'request_total', 0) or 0) > 0 and (
                (getattr(test_result, 'nixl_errors', 0) or 0) / (getattr(test_result, 'request_total', 1) or 1) > 0.03
                or (getattr(test_result, 'request_errored', 0) or 0) / (getattr(test_result, 'request_total', 1) or 1) > 0.03
            )) else None)
        metrics = dict(metrics or {})

        # Extract metrics from test_result if available
        status = 'completed' if test_result.guidellm_success else 'failed'

        # Analyze metrics.json file to extract missing data (GPU util, KV cache, per-GPU throughput)
        gpu_utilization = test_result.gpu_utilization
        kv_cache_usage = test_result.kv_cache_usage
        per_gpu_throughput = None
        analyzed_data = {}

        metrics_file_path = getattr(test_result, 'metrics_file', None) or getattr(test_result, 'metrics_output', None)
        if metrics_file_path:
            try:
                metrics_path = Path(metrics_file_path)
                if metrics_path.exists():
                    analyzer = MetricsAnalyzer()

                    # Build guidellm result dict for analyzer
                    guidellm_data = {
                        'throughput_p90': test_result.throughput_p90,
                        'output_tokens': test_config.osl if hasattr(test_config, 'osl') else 1000
                    }

                    analyzed = analyzer.analyze_metrics_file(
                        metrics_path,
                        guidellm_data,
                        test_config.tensor_parallelism
                    )

                    # Fill in missing GPU utilization from DCGM
                    if analyzed.avg_gpu_utilization is not None and gpu_utilization is None:
                        gpu_utilization = analyzed.avg_gpu_utilization

                    # Fill in missing KV cache from vLLM or inference pool
                    if analyzed.kv_cache_usage_pct is not None and kv_cache_usage is None:
                        kv_cache_usage = analyzed.kv_cache_usage_pct

                    # Get per-GPU throughput
                    if analyzed.avg_throughput_per_gpu is not None:
                        per_gpu_throughput = analyzed.avg_throughput_per_gpu

                    # Store analyzed data for metrics_json
                    analyzed_data = {
                        'avg_gpu_memory_gb': analyzed.avg_gpu_memory_used_gb,
                        'peak_gpu_memory_gb': analyzed.peak_gpu_memory_used_gb,
                        'avg_power_watts': analyzed.avg_power_watts,
                        'peak_power_watts': analyzed.peak_power_watts,
                        'per_pod_metrics': [
                            {
                                'pod_name': p.pod_name,
                                'gpu_count': p.gpu_count,
                                'avg_gpu_util': p.avg_gpu_utilization,
                                'throughput_tokens_sec': p.avg_throughput_tokens_per_sec,
                                'throughput_per_gpu': p.avg_throughput_per_gpu
                            }
                            for p in (analyzed.pods or [])
                        ],
                        'missing_vllm_metrics': analyzed.missing_vllm_metrics,
                        'data_sources': analyzed.data_sources
                    }

            except Exception as e:
                # Log but don't fail the insert
                import logging
                logging.getLogger(__name__).warning(f"Failed to analyze metrics: {e}")

        # Extract Prometheus metric summaries from the raw metrics file
        prometheus_summaries = {}
        # BLIS runs carry simulator-derived summaries in the metrics dict
        # (prometheus-shaped so the report tables read them natively)
        if isinstance(metrics, dict) and isinstance(metrics.get("prometheus_metrics"), dict):
            prometheus_summaries = metrics.pop("prometheus_metrics")
        if metrics_file_path:
            try:
                prometheus_summaries = MetricsAnalyzer.extract_prometheus_summaries(Path(metrics_file_path))
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(f"Failed to extract Prometheus summaries: {e}")

        # Serialize full metrics as JSON (includes all guidellm + Prometheus data)
        metrics_json = json.dumps({
            'success': test_result.guidellm_success,
            'workloads': getattr(test_result, 'workloads', None),
            'deployment_success': test_result.deployment_success,
            'deployment_ready': test_result.deployment_ready,
            # TTFT (ms)
            'ttft_p50': test_result.ttft_p50,
            'ttft_p90': test_result.ttft_p90,
            'ttft_p95': test_result.ttft_p95,
            'ttft_p99': test_result.ttft_p99,
            'ttft_mean': getattr(test_result, 'ttft_mean', None),
            'ttft_min': getattr(test_result, 'ttft_min', None),
            'ttft_max': getattr(test_result, 'ttft_max', None),
            'ttft_std_dev': getattr(test_result, 'ttft_std_dev', None),
            'ttft_p25': getattr(test_result, 'ttft_p25', None),
            'ttft_p75': getattr(test_result, 'ttft_p75', None),
            # ITL (ms)
            'itl_p50': test_result.itl_p50,
            'itl_p90': test_result.itl_p90,
            'itl_p95': test_result.itl_p95,
            'itl_p99': test_result.itl_p99,
            'itl_mean': getattr(test_result, 'itl_mean', None),
            'itl_min': getattr(test_result, 'itl_min', None),
            'itl_max': getattr(test_result, 'itl_max', None),
            'itl_std_dev': getattr(test_result, 'itl_std_dev', None),
            # Throughput (req/s)
            'throughput_p50': test_result.throughput_p50,
            'throughput_p90': test_result.throughput_p90,
            'throughput_p95': test_result.throughput_p95,
            'throughput_p99': test_result.throughput_p99,
            'throughput_mean': getattr(test_result, 'throughput_mean', None),
            # TPOT (ms)
            'tpot_mean': getattr(test_result, 'tpot_mean', None),
            'tpot_p50': getattr(test_result, 'tpot_p50', None),
            'tpot_p90': getattr(test_result, 'tpot_p90', None),
            'tpot_p95': getattr(test_result, 'tpot_p95', None),
            'tpot_p99': getattr(test_result, 'tpot_p99', None),
            # Long-run leak signal (pod RSS/CPU after the benchmark)
            'resource_snapshot': getattr(test_result, 'resource_snapshot', None),
            # Per-pod CPU/memory time series (Resources tab)
            'resource_series': getattr(test_result, 'resource_series', None),
            # E2E request latency (seconds)
            'e2e_latency_mean': getattr(test_result, 'e2e_latency_mean', None),
            'e2e_latency_p50': getattr(test_result, 'e2e_latency_p50', None),
            'e2e_latency_p90': getattr(test_result, 'e2e_latency_p90', None),
            'e2e_latency_p95': getattr(test_result, 'e2e_latency_p95', None),
            'e2e_latency_p99': getattr(test_result, 'e2e_latency_p99', None),
            # Output tokens/sec (decode throughput)
            'output_tps_mean': getattr(test_result, 'output_tps_mean', None),
            'output_tps_p50': getattr(test_result, 'output_tps_p50', None),
            'output_tps_p90': getattr(test_result, 'output_tps_p90', None),
            'output_tps_p95': getattr(test_result, 'output_tps_p95', None),
            'output_tps_p99': getattr(test_result, 'output_tps_p99', None),
            # Token counts
            'prompt_tokens_mean': getattr(test_result, 'prompt_tokens_mean', None),
            'output_tokens_mean': getattr(test_result, 'output_tokens_mean', None),
            # Window-exact total token throughput (comparable across tests)
            'tokens_per_second': getattr(test_result, 'tokens_per_second', None),
            # Concurrency
            'concurrency_mean': getattr(test_result, 'concurrency_mean', None),
            'concurrency_p50': getattr(test_result, 'concurrency_p50', None),
            'concurrency_p90': getattr(test_result, 'concurrency_p90', None),
            # Request totals
            'request_total': getattr(test_result, 'request_total', None),
            'request_successful': getattr(test_result, 'request_successful', None),
            'request_incomplete': getattr(test_result, 'request_incomplete', None),
            'request_errored': getattr(test_result, 'request_errored', None),
            # Benchmark timing
            'benchmark_duration_s': getattr(test_result, 'benchmark_duration_s', None),
            'warmup_duration_s': getattr(test_result, 'warmup_duration_s', None),
            'configured_duration_s': getattr(test_result, 'configured_duration_s', None),
            'requests_exhausted': getattr(test_result, 'requests_exhausted', None),
            'duration_exceeded': getattr(test_result, 'duration_exceeded', None),
            'created_requests': getattr(test_result, 'created_requests', None),
            'measurement_end_reason': (
                getattr(test_result, 'measurement_end_reason', None)
                or ('duration_exceeded' if getattr(test_result, 'duration_exceeded', None)
                    else 'requests_exhausted' if getattr(test_result, 'requests_exhausted', None)
                    else 'failed' if not getattr(test_result, 'guidellm_success', True)
                    else 'completed')
            ),
            # Infrastructure metrics
            'gpu_utilization': gpu_utilization,
            'kv_cache_usage': kv_cache_usage,
            'cache_hit_pct': getattr(test_result, 'cache_hit_pct', None),
            'per_gpu_throughput_tokens_sec': per_gpu_throughput,
            'error_message': test_result.error_message,
            'analyzed_metrics': analyzed_data,
            'prometheus_metrics': prometheus_summaries,
            'additional_metrics': metrics,
            'vllm_available_kv_gb': getattr(test_result, 'vllm_available_kv_gb', None),
            'vllm_fixed_overhead_gb': getattr(test_result, 'vllm_fixed_overhead_gb', None),
            'vllm_gpu_blocks': getattr(test_result, 'vllm_gpu_blocks', None),
            'nixl_errors': getattr(test_result, 'nixl_errors', 0),
            'warmup_probe_errors': getattr(test_result, 'warmup_probe_errors', None),
            'guidellm_retries': getattr(test_result, 'guidellm_retries', 0),
            'model_load_time_s': getattr(test_result, 'model_load_time_s', None),
            'pod_timings': getattr(test_result, 'pod_timings', None),
        })

        # Pod pprof profiles: summary rides in metrics_json (top functions,
        # cpu_pct); raw-file base64 blobs go to their own column so the
        # report (live + downloaded) can serve the original .prof files.
        profiles_blob = None
        profiles_summary = getattr(test_result, 'profiles', None)
        if profiles_summary:
            try:
                blob_map = {}
                for entry in ([profiles_summary.get('epp')] if profiles_summary.get('epp') else []) + \
                            (profiles_summary.get('vllm') or []):
                    # Parsed CPU summaries carry the raw profile as 'blob'
                    if entry and entry.get('blob'):
                        blob_map[f"{entry['pod']}-cpu.prof"] = entry.pop('blob')
                for fentry in profiles_summary.get('files') or []:
                    if fentry.get('blob'):
                        blob_map[f"{fentry['pod']}-{fentry['ptype']}.prof"] = fentry.pop('blob')
                if blob_map:
                    profiles_blob = json.dumps(blob_map)
                metrics_json = json.loads(metrics_json)
                metrics_json['pprof'] = profiles_summary
                metrics_json = json.dumps(metrics_json)
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(f"Failed to persist profiles: {e}")

        # Serialize full TestConfig for report detail view
        from dataclasses import asdict
        tc_dict = asdict(test_config)
        for key in ('hf_token', 'selected_nodes', 'rdma_device_resources'):
            tc_dict.pop(key, None)

        # Record the EPP config that was ACTUALLY deployed, not just the
        # requested preset. test-config.json previously showed e.g. "3.6 +
        # affinity filter" while manifests.yaml deployed the 3.5 scorer, so
        # artifacts disagreed about what ran.
        try:
            import yaml
            manifests = json.loads(manifests_yaml) if manifests_yaml else {}
            for name, body in (manifests.items() if isinstance(manifests, dict) else []):
                txt = body if isinstance(body, str) else json.dumps(body)
                low = str(name).lower()
                if 'endpointpickerconfig' in txt.lower():
                    parsed = yaml.safe_load(txt)
                    data = parsed.get('data', {}) if isinstance(parsed, dict) else {}
                    for candidate in data.values():
                        if not isinstance(candidate, str):
                            continue
                        router = yaml.safe_load(candidate)
                        if isinstance(router, dict) and router.get('kind') == 'EndpointPickerConfig':
                            tc_dict['epp_deployed_config'] = candidate
                            tc_dict['epp_deployed_plugins'] = [p['type'] for p in router.get('plugins', [])
                                                               if isinstance(p, dict) and isinstance(p.get('type'), str)]
                            break
                if 'deployment' in low or 'image:' in txt:
                    if 'epp-deployment' in low:
                        try:
                            deployed = yaml.safe_load(txt)
                            containers = deployed['spec']['template']['spec']['containers']
                            image = next(c['image'] for c in containers if c.get('name') == 'epp')
                            tc_dict['epp_deployed_image'] = image
                        except (KeyError, TypeError, StopIteration):
                            pass
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Could not extract deployed EPP config: {e}")

        test_config_json = json.dumps(tc_dict)

        with self.get_connection() as conn:
            # Explicit atomic read-modify-write so concurrent savers serialize.
            # SQLite tracks the explicit BEGIN and skips its implicit transaction.
            conn.execute('BEGIN IMMEDIATE')
            cursor = conn.cursor()
            # Every attempt is preserved, and the main table keeps the BEST
            # result found for a config: min TTFT p99 (tie: max tok/s).
            # A worse re-run must not clobber the best measurement — it is
            # appended to test_configurations_history instead, and the
            # winning attempt is restored to the main table.
            _keep_old = False
            _prev_cols = None
            _prev_row = None
            _prev_cols = [r[1] for r in cursor.execute("PRAGMA table_info(test_configurations)")]
            # Align history schema with the live table; on failure, fall back
            # to saving without keep-best rather than losing the measurement.
            try:
                cursor.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='test_configurations_history'"
                )
                if not cursor.fetchone():
                    cursor.execute(
                        """
                        CREATE TABLE IF NOT EXISTS test_configurations_history AS
                        SELECT datetime('now') AS archived_at, * FROM test_configurations WHERE 0
                        """
                    )
                else:
                    history_cols = [r[1] for r in cursor.execute("PRAGMA table_info(test_configurations_history)")]
                    for col in cursor.execute("PRAGMA table_info(test_configurations)").fetchall():
                        if col[1] not in history_cols:
                            declared = col[2] if col[2] else 'TEXT'
                            cursor.execute(f"ALTER TABLE test_configurations_history ADD COLUMN {col[1]} {declared}")
                _history_cols = [r[1] for r in cursor.execute("PRAGMA table_info(test_configurations_history)")]
                _shared = [c for c in _prev_cols if c in _history_cols]
                _col_list = ', '.join(_shared) if _shared else None
                if not _col_list:
                    raise RuntimeError('test_configurations_history is missing shared columns')
            except Exception as archive_exc:
                import logging
                logging.getLogger(__name__).warning(
                    f"History archive setup failed; existing rows will not be overwritten: {archive_exc}"
                )
                _col_list = None
            _prev = cursor.execute(
                "SELECT * FROM test_configurations WHERE run_id = ? AND config_name = ?",
                (run_id, test_config.test_id),
            ).fetchone()
            if _prev is not None:
                _prev_row = dict(zip(_prev_cols, _prev))
                _prev_quality = _prev_row.get('quality', 'ok') or 'ok'
                if _prev_row.get("status") == "completed":
                    if status == "completed":
                        try:
                            prev_tps = json.loads(_prev_row.get("metrics_json") or "{}").get("tokens_per_second")
                        except Exception:
                            prev_tps = None
                        try:
                            new_tps = json.loads(metrics_json).get("tokens_per_second")
                        except Exception:
                            new_tps = None
                        goal = objective or 'latency'
                        pctl = percentile or 'p99'
                        # Pick the right latency column for the configured percentile
                        prev_pct = {'p50': _prev_row.get('ttft_p50'), 'p90': _prev_row.get('ttft_p90'),
                                    'p95': _prev_row.get('ttft_p95'), 'p99': _prev_row.get('ttft_p99')}.get(pctl)
                        new_pct = {'p50': test_result.ttft_p50, 'p90': test_result.ttft_p90,
                                   'p95': test_result.ttft_p95, 'p99': test_result.ttft_p99}.get(pctl)
                        new_wins = _attempt_is_better(
                            new_pct, new_tps, test_result.throughput_p90,
                            prev_pct, prev_tps, _prev_row.get('throughput_p90'),
                            goal=goal, percentile=pctl, new_quality=quality,
                            prev_quality=_prev_quality)
                        _keep_old = not new_wins
                    else:
                        # Never overwrite a trusted completed row with a failed attempt.
                        _keep_old = True
                if not _keep_old and _col_list:
                    # this attempt supersedes the previous one — archive it
                    # first, otherwise the INSERT OR REPLACE below destroys
                    # it with no trace. On failure, roll back the whole save.
                    cursor.execute(
                        f"""
                        INSERT INTO test_configurations_history (archived_at, {_col_list})
                        SELECT datetime('now'), {_col_list} FROM test_configurations
                        WHERE run_id = ? AND config_name = ?
                        """,
                        (run_id, test_config.test_id),
                    )
            if _col_list is None and _prev is not None:
                # History is unavailable: either attempt of this config could
                # be destroyed by the write below, and there is no archive to
                # preserve it. Refuse loudly — the caller logs the failure and
                # the incumbent measurement stays intact.
                raise RuntimeError(
                    'test_configurations_history is unavailable; refusing to overwrite '
                    f'the existing measurement for config {test_config.test_id!r} without archiving it'
                )
            cursor.execute('''
                INSERT OR REPLACE INTO test_configurations
                (run_id, config_name, prefill_pods, decode_pods, tensor_parallelism,
                 status, ttft_p50, ttft_p90, ttft_p95, ttft_p99,
                 itl_p50, itl_p90, itl_p95, itl_p99,
                 throughput_p50, throughput_p90, throughput_p95, throughput_p99,
                 gpu_utilization, kv_cache_usage, started_at, completed_at, metrics_json,
                 manifests_yaml, architecture, decode_tp, guidellm_command, test_config_json,
                 lora_num_adapters, lora_max_loras, profiles_blob, quality)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                run_id,
                test_config.test_id,
                prefill_pods,
                decode_pods,
                test_config.tensor_parallelism,
                status,
                test_result.ttft_p50,
                test_result.ttft_p90,
                test_result.ttft_p95,
                test_result.ttft_p99,
                test_result.itl_p50,
                test_result.itl_p90,
                test_result.itl_p95,
                test_result.itl_p99,
                test_result.throughput_p50,
                test_result.throughput_p90,
                test_result.throughput_p95,
                test_result.throughput_p99,
                gpu_utilization,
                kv_cache_usage,
                datetime.now().isoformat(),
                datetime.now().isoformat(),
                metrics_json,
                manifests_yaml,
                architecture,
                getattr(test_config, 'decode_tp', None),
                getattr(test_config, '_guidellm_command', None),
                test_config_json,
                test_config.lora_num_adapters if getattr(test_config, 'lora_enabled', False) else None,
                getattr(test_config, 'lora_max_loras', None),
                profiles_blob,
                quality or 'ok',
            ))
            if _keep_old and _prev_row is not None and _prev_cols:
                # The previous attempt was better: the new attempt must be
                # archived BEFORE the incumbent is restored, otherwise it is
                # silently destroyed. On any failure the transaction rolls
                # back, leaving the incumbent intact — the error propagates
                # to the caller instead of vanishing with the measurement.
                try:
                    if not _col_list:
                        raise RuntimeError('history archive is unavailable')
                    cursor.execute(
                        f"""
                        INSERT INTO test_configurations_history (archived_at, {_col_list})
                        SELECT datetime('now'), {_col_list} FROM test_configurations
                        WHERE run_id = ? AND config_name = ?
                        """,
                        (run_id, test_config.test_id),
                    )
                    collist = ", ".join(_prev_cols)
                    placeholders = ", ".join("?" * len(_prev_cols))
                    cursor.execute(
                        f"INSERT OR REPLACE INTO test_configurations ({collist}) VALUES ({placeholders})",
                        tuple(_prev_row[c] for c in _prev_cols),
                    )
                except Exception as restore_exc:
                    # Fail the whole save: rolling back preserves the incumbent
                    # measurement rather than silently promoting a worse row.
                    raise RuntimeError(f"Keep-best restore failed: {restore_exc}") from restore_exc
            return {'kept_existing': _keep_old}

    def insert_optuna_trial(
        self,
        run_id: int,
        optimization_step: str,
        trial_number: int,
        trial_params: Dict[str, Any],
        test_id: str,
        guidellm_success: bool,
        ttft_ms: Optional[float],
        throughput: Optional[float],
        target_percentile: str,
        constraint_target_ms: float,
        meets_constraint: bool,
        objective_value: float,
        trial_state: str = 'COMPLETE',
        metrics: Optional[Dict[str, Any]] = None,
    ):
        """Insert a single Optuna trial result."""
        import math
        obj_val = None if (objective_value is None or math.isinf(objective_value)) else objective_value
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT OR REPLACE INTO optuna_trials
                (run_id, optimization_step, trial_number, trial_params_json,
                 test_id, guidellm_success, ttft_ms, throughput,
                 target_percentile, constraint_target_ms, meets_constraint,
                 objective_value, trial_state, created_at, metrics_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                run_id, optimization_step, trial_number,
                json.dumps(trial_params),
                test_id,
                1 if guidellm_success else 0,
                ttft_ms, throughput,
                target_percentile, constraint_target_ms,
                1 if meets_constraint else 0,
                obj_val, trial_state,
                datetime.now().isoformat(),
                json.dumps(metrics) if metrics else None,
            ))

    def insert_optuna_study(
        self,
        run_id: int,
        optimization_step: str,
        constraint_config: Dict[str, Any],
        search_range: Dict[str, Any],
        total_trials: int,
        feasible_trials: int,
        best_trial_number: Optional[int],
        best_params: Optional[Dict[str, Any]],
        best_throughput: Optional[float],
        best_latency_ms: Optional[float],
        best_config_source: str,
        study_status: str,
    ):
        """Insert or update an Optuna study summary."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT OR REPLACE INTO optuna_studies
                (run_id, optimization_step, constraint_config_json,
                 search_range_json, total_trials, feasible_trials,
                 best_trial_number, best_params_json, best_throughput,
                 best_latency_ms, best_config_source, study_status,
                 created_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                run_id, optimization_step,
                json.dumps(constraint_config),
                json.dumps(search_range),
                total_trials, feasible_trials,
                best_trial_number,
                json.dumps(best_params) if best_params else None,
                best_throughput, best_latency_ms,
                best_config_source, study_status,
                datetime.now().isoformat(),
                datetime.now().isoformat(),
            ))

    def get_optuna_trials(self, run_id: int, optimization_step: Optional[str] = None) -> List[Dict[str, Any]]:
        """Get all Optuna trials for a run, optionally filtered by step."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if optimization_step:
                cursor.execute('''
                    SELECT * FROM optuna_trials
                    WHERE run_id = ? AND optimization_step = ?
                    ORDER BY trial_number ASC
                ''', (run_id, optimization_step))
            else:
                cursor.execute('''
                    SELECT * FROM optuna_trials
                    WHERE run_id = ?
                    ORDER BY optimization_step, trial_number ASC
                ''', (run_id,))
            return [dict(row) for row in cursor.fetchall()]

    def insert_latency_search_trial(
        self,
        run_id: int,
        architecture: str,
        trial_number: int,
        search_phase: str,
        concurrency: int,
        test_id: str,
        guidellm_success: bool,
        meets_sla: bool,
        result=None,
        target_ms: float = 0,
        target_percentile: str = '',
    ):
        """Insert a latency binary search trial with full percentile data."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT OR REPLACE INTO latency_search_trials
                (run_id, architecture, trial_number, search_phase,
                 concurrency, test_id, guidellm_success, meets_sla,
                 ttft_p50, ttft_p90, ttft_p95, ttft_p99,
                 itl_p50, itl_p90, itl_p95, itl_p99,
                 throughput_p50, throughput_p90, throughput_p95, throughput_p99,
                 target_ms, target_percentile, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                run_id, architecture, trial_number, search_phase,
                concurrency, test_id,
                1 if guidellm_success else 0,
                1 if meets_sla else 0,
                getattr(result, 'ttft_p50', None) if result else None,
                getattr(result, 'ttft_p90', None) if result else None,
                getattr(result, 'ttft_p95', None) if result else None,
                getattr(result, 'ttft_p99', None) if result else None,
                getattr(result, 'itl_p50', None) if result else None,
                getattr(result, 'itl_p90', None) if result else None,
                getattr(result, 'itl_p95', None) if result else None,
                getattr(result, 'itl_p99', None) if result else None,
                getattr(result, 'throughput_p50', None) if result else None,
                getattr(result, 'throughput_p90', None) if result else None,
                getattr(result, 'throughput_p95', None) if result else None,
                getattr(result, 'throughput_p99', None) if result else None,
                target_ms, target_percentile,
                datetime.now().isoformat(),
            ))

    def get_latency_search_trials(
        self, run_id: int, architecture: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Get all latency search trials for a run, optionally filtered by architecture."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if architecture:
                cursor.execute('''
                    SELECT * FROM latency_search_trials
                    WHERE run_id = ? AND architecture = ?
                    ORDER BY trial_number ASC
                ''', (run_id, architecture))
            else:
                cursor.execute('''
                    SELECT * FROM latency_search_trials
                    WHERE run_id = ?
                    ORDER BY architecture, trial_number ASC
                ''', (run_id,))
            return [dict(row) for row in cursor.fetchall()]
