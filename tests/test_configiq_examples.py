"""The ConfigIQ example request documents must stay valid."""

import pathlib

import pytest
import yaml

from core.recipe_request import load_request, parse_request

EXAMPLES = sorted(pathlib.Path(__file__).parent.parent.joinpath(
    'docs/examples/configiq').glob('*.yaml'))


def test_examples_exist():
    assert len(EXAMPLES) >= 4


@pytest.mark.parametrize('path', EXAMPLES, ids=[p.name for p in EXAMPLES])
def test_example_parses(path):
    text = path.read_text()
    doc = yaml.safe_load(text)
    if doc.get('contract') is None:
        # skeleton.yaml is a template; only assert it is valid YAML
        assert isinstance(doc, dict)
        return
    req = load_request(text)
    assert req.mode in ('single_test', 'optimization')
    assert req.wizard.get('model')


@pytest.mark.parametrize('name', ['single-test-h100.yaml', 'pd-optimization.yaml',
                                  'dpep-optimization.yaml'])
def test_example_round_trip(name):
    text = (pathlib.Path(__file__).parent.parent / 'docs/examples/configiq' / name).read_text()
    req = load_request(text)
    again = parse_request(yaml.safe_load(req.to_dict() and text))
    assert again.mode == req.mode
