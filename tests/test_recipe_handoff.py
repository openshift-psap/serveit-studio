"""External recipes keep intent and surface hardware compatibility."""

import io

import pytest

from core.recipe_manager import import_recipe_file


RECIPE = b'''recipe_id: benchmark-123
name: Example
goal: single_test
provenance:
  source: external-planner
  predicted:
    ttft_p95_ms: 820
requires:
  min_gpus: 8
  gpu_memory_gb: 80
  network: [rdma]
config:
  model: example/model
  single_test_tp: 4
'''


def test_import_preserves_goal_provenance_and_reports_requirements():
    hw = {'total_gpus': 8, 'gpu_memory_per_gpu_mb': 80 * 1024, 'has_rdma': True}
    result = import_recipe_file(io.BytesIO(RECIPE), hw)
    assert result['config']['goal'] == 'single_test'
    assert result['config']['recipe_provenance']['predicted']['ttft_p95_ms'] == 820
    assert result['availability']['available'] is True
    result = import_recipe_file(io.BytesIO(RECIPE), {**hw, 'total_gpus': 4})
    assert result['availability']['available'] is False
    assert '8 GPUs' in result['availability']['reasons'][0]
    assert import_recipe_file(io.BytesIO(RECIPE))['availability']['available'] is None


def test_unsupported_requirements_are_not_silently_accepted():
    data = RECIPE.replace(b'min_gpus: 8', b'unsupported_policy: true')
    with pytest.raises(ValueError, match='unsupported requirements'):
        import_recipe_file(io.BytesIO(data), {'total_gpus': 8})
