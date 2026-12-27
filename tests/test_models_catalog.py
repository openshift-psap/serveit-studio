"""Integrity of the bundled model catalog (web/data/models.json)."""

import json
import os


def _catalog():
    path = os.path.join(os.path.dirname(__file__), '..', 'web', 'data', 'models.json')
    with open(path) as f:
        return json.load(f)


def test_catalog_ids_are_unique():
    ids = [m['id'] for m in _catalog()]
    assert len(ids) == len(set(ids))


def test_catalog_entries_have_required_fields():
    for m in _catalog():
        assert m.get('id') and m.get('name') and m.get('category')


def test_known_live_entries_still_present():
    # Spot-check anchors that must never regress out of the picker.
    ids = {m['id'] for m in _catalog()}
    for anchor in ('RedHatAI/gemma-3-4b-it-FP8-dynamic',
                   'RedHatAI/granite-3.1-2b-instruct-FP8-dynamic',
                   'RedHatAI/Qwen2.5-7B-Instruct-FP8-dynamic',
                   'RedHatAI/gemma-2-27b-it-quantized.w8a16',
                   'RedHatAI/Phi-3.5-mini-instruct-FP8-KV'):
        assert anchor in ids


def test_dead_duplicate_entries_are_gone():
    ids = {m['id'] for m in _catalog()}
    for dead in ('RedHatAI/granite-3.1-2b-instruct',
                 'RedHatAI/Qwen2.5-7B-Instruct-FP8',
                 'RedHatAI/gemma-2-27b-it-FP8',
                 'RedHatAI/gemma-2-27b-it-quantized.w4a16',
                 'RedHatAI/Llama-3.1-Nemotron-70B-Instruct-HF-FP8'):
        assert dead not in ids
