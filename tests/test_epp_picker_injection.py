from core.epp_calibration import inject_random_picker
from core.template_manager import TemplateManager


RAW = """apiVersion: llm-d.ai/v1alpha1
  kind: EndpointPickerConfig
plugins:
  - type: prefix-cache-affinity-filter
    parameters:
      explorationProbability: 0.2
  - type: token-load-scorer
schedulingProfiles:
  - name: default
    plugins:
      - pluginRef: prefix-cache-affinity-filter
      - pluginRef: token-load-scorer
"""


def test_inject_random_picker_into_plugins_and_profile():
    out = inject_random_picker(RAW)
    assert "  - type: random-picker" in out
    assert out.rstrip().endswith("- pluginRef: random-picker")
    # picker ref comes after the existing plugin refs, not before them
    assert out.index("pluginRef: token-load-scorer") < out.index("pluginRef: random-picker")


def test_inject_random_picker_is_idempotent():
    once = inject_random_picker(RAW)
    assert inject_random_picker(once) == once


def test_inject_random_picker_no_profiles_is_noop():
    assert inject_random_picker("plugins:\n  - type: token-load-scorer\n") == \
        "plugins:\n  - type: token-load-scorer\n"


def test_aggregated_template_uses_random_picker_only_with_exploration(tm=None):
    tm = TemplateManager()
    vars_ = dict(namespace="ns", gaie_name="g", architecture="aggregated",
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
    off = tm.render_template("prereq/gaie-configmap-aggregated.yaml.j2", **vars_,
                             epp_affinity_exploration=0)
    on = tm.render_template("prereq/gaie-configmap-aggregated.yaml.j2", **vars_,
                            epp_affinity_exploration=0.2)
    assert "max-score-picker" in off and "random-picker" not in off
    assert "random-picker" in on and "max-score-picker" not in on
