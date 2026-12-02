from core.template_manager import TemplateManager


def _aggregated_vars():
    return dict(namespace="ns", gaie_name="g", architecture="aggregated",
                config_file="aggregated-config.yaml", prefix_cache_weight=2.0,
                queue_weight=1.0, kv_cache_weight=2.0, slo_weight=3.0,
                active_request_weight=2.0, no_hit_lru_weight=1.0,
                session_aware_weight=2.0, lora_affinity_weight=3.0,
                header_label_affinity_weight=3.0, load_aware_weight=1.0,
                max_prefix_blocks=256, lru_capacity=4000000,
                epp_log_verbosity=1, epp_metrics_staleness_threshold="30s",
                non_cached_tokens=16, peak_prefill_throughput=15974,
                epp_affinity_max_penalty=2000, epp_affinity_threshold=0.8,
                epp_affinity_params="")


def test_aggregated_template_keeps_max_score_picker_with_exploration():
    tm = TemplateManager()
    vars_ = _aggregated_vars()
    off = tm.render_template("prereq/gaie-configmap-aggregated.yaml.j2", **vars_,
                             epp_affinity_exploration=0)
    on = tm.render_template("prereq/gaie-configmap-aggregated.yaml.j2", **vars_,
                            epp_affinity_exploration=0.2)
    # Exploration must not swap the picker: alpha only opens the affinity
    # gate, and the load scorer still chooses among the opened candidates.
    assert "max-score-picker" in off and "random-picker" not in off
    assert "max-score-picker" in on and "random-picker" not in on
