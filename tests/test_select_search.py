"""select-search.js — searchable combobox behind every fetch-populated list.

The native <select> stays in the DOM as a hidden value holder; the visible
control is a .select-combo wrapper (toggle + panel with a pinned search
input). These tests drive the real module under a vm sandbox with a fake DOM:
refresh after population, find-as-you-type filtering, keyboard picking, the
native change event reaching existing listeners, Escape clearing the search,
current-selection preservation, disabled options, and conceal/refresh around
the tag fetch lifecycle. Static checks below the dynamic tests pin the
template/wiring contract (no standalone filter inputs remain).
"""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SELECT_SEARCH = ROOT / 'web' / 'static' / 'js' / 'modules' / 'select-search.js'


def test_combobox_interaction():
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const src = fs.readFileSync(process.argv[process.argv.length - 1], 'utf8');

function makeNode(tag) {
  const listeners = {};
  const node = {
    tagName: tag, children: [], parentNode: null,
    style: {}, dataset: {}, _attrs: {},
    className: '', disabled: false, value: '', placeholder: '', textContent: '',
    selectedIndex: 0, _innerHTML: '',
    setAttribute(k, v) { this._attrs[k] = String(v); },
    getAttribute(k) { return this._attrs[k]; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener() {},
    dispatchEvent(ev) { (listeners[ev.type] || []).slice().forEach(fn => fn(ev)); return true; },
    appendChild(child) { child.parentNode = node; node.children.push(child); return child; },
    insertBefore(newNode) { newNode.parentNode = node; node.children.unshift(newNode); return newNode; },
    querySelector(sel) { return (node._byClass || {})[sel] || null; },
    querySelectorAll(sel) { return sel === '.select-combo-option' ? node.children.slice() : []; },
    contains(other) { for (let n = other; n; n = n.parentNode) if (n === node) return true; return false; },
    focus() {}, scrollIntoView() {},
    getBoundingClientRect() { return { left: 10, top: 400, bottom: 430, width: 300, right: 310 }; },
    classList: null,
  };
  node.classList = {
    add(c) { const s = node.className.split(/\s+/).filter(Boolean); if (!s.includes(c)) s.push(c); node.className = s.join(' '); },
    remove(c) { node.className = node.className.split(/\s+/).filter(x => x && x !== c).join(' '); },
    contains(c) { return node.className.split(/\s+/).includes(c); },
  };
  Object.defineProperty(node, 'innerHTML', {
    get() { return node._innerHTML; },
    set(v) {
      node._innerHTML = v;
      if (v === '') { node.children = []; return; }
      if (v.indexOf('select-combo-toggle') !== -1) {
        // Mirror the static wrapper template from select-search.js
        const toggle = makeNode('button'); toggle.className = 'select-combo-toggle';
        const label = makeNode('span'); label.className = 'select-combo-label';
        toggle.appendChild(label);
        const panel = makeNode('div'); panel.className = 'select-combo-panel'; panel.style.display = 'none';
        const wrap = makeNode('div'); wrap.className = 'select-combo-search-wrap';
        const search = makeNode('input'); search.className = 'select-combo-search';
        wrap.appendChild(search);
        const list = makeNode('div'); list.className = 'select-combo-list';
        const empty = makeNode('div'); empty.className = 'select-combo-empty'; empty.style.display = 'none';
        panel.appendChild(wrap); panel.appendChild(list); panel.appendChild(empty);
        toggle.parentNode = panel.parentNode = node;
        node.children.push(toggle, panel);
        node._byClass = {
          '.select-combo-toggle': toggle, '.select-combo-label': label,
          '.select-combo-panel': panel, '.select-combo-search': search,
          '.select-combo-list': list, '.select-combo-empty': empty,
        };
      }
    },
  });
  return node;
}
function makeOption(value, text, dataset, disabled) {
  const o = makeNode('option');
  o.value = value; o.textContent = text; o.disabled = !!disabled;
  o.dataset = dataset || {};
  return o;
}
function makeSelect(initial) {
  const sel = makeNode('select');
  sel.parentNode = makeNode('div');
  sel.parentNode.insertBefore = sel.parentNode.insertBefore.bind(sel.parentNode);
  initial.forEach(o => sel.appendChild(o));
  Object.defineProperty(sel, 'value', {
    get() { const o = sel.options[sel.selectedIndex]; return o ? o.value : ''; },
    set(v) { const i = Array.from(sel.options).findIndex(o => o.value === v); sel.selectedIndex = i === -1 ? 0 : i; },
  });
  Object.defineProperty(sel, 'options', { get() { return sel.children; } });
  sel.value = initial.find(o => o.value !== '') ? initial.find(o => o.value !== '').value : '';
  return sel;
}

const document = {
  createElement: tag => makeNode(tag),
  getElementById: () => null,           // auto-upgrade: no-op in sandbox
  addEventListener() {},
};
const sandbox = { window: { addEventListener() {}, innerHeight: 800 }, document, console };
sandbox.window.window = sandbox.window;
sandbox.Event = function Event(type) { return { type }; };
vm.createContext(sandbox);
vm.runInContext(src, sandbox);
assert.equal(typeof sandbox.SelectSearch, 'object');
const SS = sandbox.SelectSearch;

// --- refresh() after population captures the full list ----------------------
const sel = makeSelect([
  makeOption('', 'Select a tag...'),
  makeOption('v0.10.2', 'v0.10.2'),
  makeOption('v0.31.0', 'v0.31.0'),
  makeOption('v0.31.1-rc1', 'v0.31.1-rc1'),
  makeOption('v0.9.0', 'v0.9.0', null, true),   // disabled registry tag
]);
const parent = sel.parentNode;
const count = SS.refresh(sel, 'tags');
assert.equal(count, 4);
const wrapper = parent.children.find(c => c.classList.contains('select-combo'));
assert(wrapper, 'combo wrapper was not inserted next to the select');
const parts = wrapper._byClass;
assert.equal(parts['.select-combo-search'].placeholder, '🔍 Search 4 tags…');
assert.equal(sel.style.display, 'none');          // native select hidden
assert.equal(wrapper.style.display, '');          // combo revealed

// filter rows rendered; disabled one carried through
const listRows = () => parts['.select-combo-list'].children;
assert.equal(listRows().length, 5);
assert.equal(listRows().find(r => r.getAttribute('data-value') === 'v0.9.0').classList.contains('disabled'), true);

// --- typing filters rows (case-insensitive substring on text+value) ---------
let changeFired = 0;
sel.addEventListener('change', () => { changeFired++; });
assert.equal(sel.value, 'v0.10.2');   // first non-empty option selected initially
parts['.select-combo-search'].value = '0.31';
parts['.select-combo-search'].dispatchEvent({ type: 'input' });
const visible = () => listRows().filter(r => r.style.display !== 'none').map(r => r.getAttribute('data-value'));
// keepValue (current selection) rides along; non-matching placeholder is hidden
assert.deepEqual(visible().sort(), ['v0.10.2', 'v0.31.0', 'v0.31.1-rc1'].sort());

// current selection survives a non-matching query
sel.value = 'v0.31.0';
parts['.select-combo-search'].value = '0.30';
parts['.select-combo-search'].dispatchEvent({ type: 'input' });
assert(visible().includes('v0.31.0'), 'current selection was filtered out');

// --- clicking a row picks it and reaches native change listeners ------------
parts['.select-combo-search'].value = 'v0.10';
parts['.select-combo-search'].dispatchEvent({ type: 'input' });
const row = listRows().find(r => r.getAttribute('data-value') === 'v0.10.2');
parts['.select-combo-list'].dispatchEvent({ type: 'click', target: row });
assert.equal(sel.value, 'v0.10.2');
assert.equal(changeFired, 1);
assert.equal(parts['.select-combo-label'].textContent, 'v0.10.2');
assert.equal(parts['.select-combo-panel'].style.display, 'none');   // closed after pick

// disabled rows refuse to pick
sel.value = 'v0.31.0';
changeFired = 0;
parts['.select-combo-search'].value = 'v0.9';
parts['.select-combo-search'].dispatchEvent({ type: 'input' });
const dead = listRows().find(r => r.getAttribute('data-value') === 'v0.9.0');
parts['.select-combo-list'].dispatchEvent({ type: 'click', target: dead });
assert.equal(sel.value, 'v0.31.0');
assert.equal(changeFired, 0);

// --- keyboard: Escape clears the search, second Escape closes ---------------
parts['.select-combo-search'].value = '0.31';
parts['.select-combo-search'].dispatchEvent({ type: 'input' });
parts['.select-combo-search'].dispatchEvent({ type: 'keydown', key: 'Escape', stopPropagation() {} });
assert.equal(parts['.select-combo-search'].value, '');
assert.equal(visible().length, 5);
parts['.select-combo-search'].dispatchEvent({ type: 'keydown', key: 'Escape', stopPropagation() {} });
assert.equal(parts['.select-combo-panel'].style.display, 'none');

// --- conceal() hides the whole combo; refresh() reveals it again -----------
SS.conceal(sel);
assert.equal(wrapper.style.display, 'none');
SS.refresh(sel, 'tags');
assert.equal(wrapper.style.display, '');

// --- pure filter: keepValue and case-insensitivity --------------------------
const items = [
  { value: 'a', text: 'Alpha' },
  { value: 'b', text: 'BETA' },
  { value: 'c', text: 'gamma' },
];
assert.deepEqual(SS.filterItems(items, 'beta').map(i => i.value), ['b']);
assert.deepEqual(SS.filterItems(items, '').map(i => i.value), ['a', 'b', 'c']);
assert.deepEqual(SS.filterItems(items, 'zzz', 'c').map(i => i.value), ['c']);
console.log('select-search combobox OK');
'''
    result = subprocess.run(
        ['node', '-e', script, str(SELECT_SEARCH)],
        cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_no_standalone_filter_inputs_remain():
    """The separate filter boxes were replaced by the in-panel combo search."""
    stale_ids = [
        'image-tag-filter', 'scheduler-tag-filter', 'sidecar-tag-filter',
        'existing-pvc-filter', 'storage-class-filter', 'storage-class-modal-filter',
    ]
    for path in ROOT.glob('web/**/*.html'):
        body = path.read_text()
        for stale in stale_ids:
            assert f'id="{stale}"' not in body, f'{stale} still present in {path}'


def test_wiring_contract():
    """Templates still carry the selects; JS calls the single-arg refresh/hide."""
    step2 = (ROOT / 'web' / 'templates' / 'partials' / 'step2.html').read_text()
    for sid in ('image-tag-select', 'scheduler-tag-select', 'sidecar-tag-select',
                'existing-pvc-select', 'storage-class-select'):
        assert f'id="{sid}"' in step2
    modals = (ROOT / 'web' / 'templates' / 'partials' / 'modals.html').read_text()
    assert 'id="storage-class-select-modal"' in modals
    index = (ROOT / 'web' / 'templates' / 'index.html').read_text()
    assert 'select-search.js' in index

    config = (ROOT / 'web' / 'static' / 'js' / 'modules' / 'config.js').read_text()
    assert 'SelectSearch.refresh(selectEl,' in config
    navigation = (ROOT / 'web' / 'static' / 'js' / 'modules' / 'navigation.js').read_text()
    assert re.search(r'SelectSearch\.refresh\(select,', navigation)
    assert "SelectSearch.hide(select," in navigation
    resume = (ROOT / 'web' / 'static' / 'js' / 'modules' / 'resume.js').read_text()
    assert 'SelectSearch.refresh(sel,' in resume
    # No stale two-argument refresh calls (filterEl, selectEl, …) anywhere
    for path in ROOT.glob('web/static/js/**/*.js'):
        assert 'SelectSearch.refresh(filterEl' not in path.read_text(), path
