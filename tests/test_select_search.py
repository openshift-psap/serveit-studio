"""select-search.js — the client-side filter behind every fetch-populated
<select> (image tags, PVCs, storage classes) behaves under a fake DOM.

The lists can hold thousands of entries (vLLM tags); the filter must substring-
match case-insensitively, never strand the current selection, preserve data-*
and disabled attributes, and clear on Escape.
"""

import subprocess
from pathlib import Path


def test_select_search_filter():
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const src = fs.readFileSync('web/static/js/modules/select-search.js', 'utf8');

function fakeOption(value, text, dataset, disabled) {
  return { value, textContent: text, disabled: !!disabled, dataset: dataset || {} };
}
function fakeSelect(initial) {
  const sel = { options: [], value: '' };
  Object.defineProperty(sel, 'innerHTML', {
    get() { return this._h || ''; },
    set(v) { this._h = v; if (v === '') this.options = []; },
  });
  sel.appendChild = function (o) { this.options.push(o); };
  initial.forEach(o => sel.appendChild(o));
  sel.value = initial.find(o => o.value !== '')?.value || '';
  return sel;
}
function fakeFilter() {
  const handlers = {};
  return {
    value: '', placeholder: '', style: {},
    addEventListener(type, fn) { (handlers[type] = handlers[type] || []).push(fn); },
    dispatchEvent(ev) { (handlers[ev.type] || []).forEach(fn => fn(ev)); return true; },
    _fire(type, ev) { ev = ev || { type }; (handlers[type] || []).forEach(fn => fn(ev)); },
  };
}
const document = { getElementById: () => null, createElement: () => fakeOption('', '', {}) };
const sandbox = { window: null, document, console };
sandbox.window = sandbox;
sandbox.Event = function (type) { return { type }; };
vm.createContext(sandbox);
vm.runInContext(src, sandbox);
assert.equal(typeof sandbox.SelectSearch, 'object');
const SS = sandbox.SelectSearch;

const tags = [
  fakeOption('', 'Select a tag...'),
  fakeOption('v0.10.2', 'v0.10.2'),
  fakeOption('v0.31.0', 'v0.31.0'),
  fakeOption('v0.31.1-rc1', 'v0.31.1-rc1'),
  fakeOption('v0.9.0', 'v0.9.0'),
];
const sel = fakeSelect(tags);
sel.value = 'v0.31.0';
const filter = fakeFilter();
SS.attach(filter, sel);

// refresh snapshots the full list and advertises the count
const n = SS.refresh(filter, sel, 'tags');
assert.equal(n, 4);
assert.equal(filter.placeholder, '🔍 Filter 4 tags…');

// substring filter, case-insensitive
filter.value = '0.31';
filter._fire('input');
assert.deepEqual(sel.options.map(o => o.value), ['', 'v0.31.0', 'v0.31.1-rc1']);

// the current selection survives even when it does not match the query
filter.value = '0.30';
filter._fire('input');
assert.deepEqual(sel.options.map(o => o.value), ['', 'v0.31.0']);
assert.equal(sel.value, 'v0.31.0');

// clearing restores the full list
filter.value = '';
filter._fire('input');
assert.equal(sel.options.length, 5);

// dataset and disabled flags survive a re-render
const scSel = fakeSelect([
  fakeOption('', '-- Select --'),
  fakeOption('lvms-vg', 'lvms-vg (topolvm.io) [RWO]', { accessMode: 'ReadWriteOnce', isLocal: '1' }, false),
  fakeOption('dead-sc', 'dead-sc (no nodes) [RWO]', { accessMode: 'ReadWriteOnce' }, true),
]);
SS.refresh(null, scSel, 'storage classes');
filter.value = 'lvms';
SS.render(scSel, scSel._selectSearchItems, 'lvms');
const kept = scSel.options.find(o => o.value === 'lvms-vg');
assert.equal(kept.dataset.accessMode, 'ReadWriteOnce');
assert.equal(kept.dataset.isLocal, '1');
SS.render(scSel, scSel._selectSearchItems, 'dead');
const deadOpt = scSel.options.find(o => o.value === 'dead-sc');
assert.equal(deadOpt.disabled, true);

// Escape clears the filter
filter.value = '0.31';
filter._fire('input');
filter._fire('keydown', { type: 'keydown', key: 'Escape', stopPropagation() {} });
assert.equal(filter.value, '');
assert.equal(sel.options.length, 5);

console.log('select-search filter OK');
'''
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(['node', '-e', script], cwd=root, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
