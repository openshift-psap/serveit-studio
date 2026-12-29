"""PP configs must never carry speculative decoding.

vLLM cannot combine pipeline parallelism with speculative decoding (the
MTP/draft path assumes contiguous layer execution). Serving pods would
crashloop at startup. _strip_speculative_for_pp is the choke point every
PP-creating path flows through (aggregated create, calibration re-uses,
cache/LoRA sweeps, EPP tuning, speculative Step 12's non-PP guard).
"""

import types

from core.config_generator import TestConfig
from core.optimizer.config_builder import ConfigBuilderMixin


def _cfg(**kw):
    base = dict(
        test_id='t1', architecture='aggregated',
        model_name='RedHatAI/Qwen3-Next-80B-A3B-Instruct-NVFP4',
        namespace='ns', isl=100, osl=100, num_users=10,
        tensor_parallelism=4, replicas=2,
    )
    base.update(kw)
    return TestConfig(**base)


class _StubBuilder(ConfigBuilderMixin):
    def __init__(self):
        self.config = types.SimpleNamespace(
            advanced_vllm={}, advanced_vllm_custom_enabled=True)
        self.logs = []

    def log(self, msg, level='info'):
        self.logs.append((level, msg))


def test_strip_speculative_for_pp_clears_all_spec_fields():
    b = _StubBuilder()
    cfg = _cfg(speculative_method='mtp', speculative_num_tokens=3,
               speculative_model='RedHatAI/draft', prefill_speculative_num_tokens=1)
    b._strip_speculative_for_pp(cfg, 2)
    assert cfg.speculative_num_tokens is None
    assert cfg.speculative_model is None
    assert cfg.speculative_method is None
    assert cfg.prefill_speculative_num_tokens is None
    assert any('speculative' in m.lower() for _, m in b.logs), 'PP spec-strip must log a warning'


def test_strip_speculative_noop_without_pp():
    b = _StubBuilder()
    cfg = _cfg(speculative_method='mtp', speculative_num_tokens=3)
    b._strip_speculative_for_pp(cfg, 1)
    assert cfg.speculative_num_tokens == 3
    assert cfg.speculative_method == 'mtp'


def test_strip_speculative_tolerates_garbage_pp():
    b = _StubBuilder()
    cfg = _cfg(speculative_method='mtp', speculative_num_tokens=3)
    b._strip_speculative_for_pp(cfg, 'not-a-number')
    assert cfg.speculative_num_tokens == 3


def test_pp_config_renders_no_speculative_config_flag():
    """End-to-end through the template: a PP config stripped by the builder
    renders --pipeline-parallel-size and no --speculative-config."""
    import json

    from core.template_manager import TemplateManager
    tm = TemplateManager()
    b = _StubBuilder()
    cfg = _cfg(speculative_method='mtp', speculative_num_tokens=3,
               pipeline_parallel_size=2)
    b._strip_speculative_for_pp(cfg, 2)
    v = tm._prepare_template_vars(cfg)
    assert v['speculative_config_json'] is None
    assert v['prefill_speculative_config_json'] is None
    assert v['pipeline_parallel_size'] == 2
    # and a non-PP config still renders speculative decoding
    cfg2 = _cfg(speculative_method='mtp', speculative_num_tokens=3)
    v2 = tm._prepare_template_vars(cfg2)
    assert json.loads(v2['speculative_config_json'])['num_speculative_tokens'] == 3
