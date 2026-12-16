"""Exercise saved run descriptions in both browser rendering paths."""

import subprocess
from pathlib import Path


def test_saved_notes_are_rendered_as_text():
    root = Path(__file__).resolve().parent.parent
    script = r'''
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const payload = '<img src=x onerror=alert(1)>';
const run = {id: 7, created_at: '2026-01-01', notes: payload, model: 'org/model', status: 'completed'};
const content = {innerHTML: '', querySelectorAll: () => [], querySelector: () => ({addEventListener(){}})};
let header;
const list = {innerHTML: '', appendChild(node) { header = node.children[0]; }};
const document = {
  getElementById(id) { return id === 'resume-table-content' ? content : list; },
  createElement() { return {innerHTML:'', style:{}, children:[], appendChild(n){this.children.push(n)}}; }
};
const context = {document, fetch: () => Promise.resolve({json: () => Promise.resolve([run])}),
                 socket: {off(){}, on(){}}, console, setTimeout, Date};
vm.createContext(context);
for (const f of ['web/static/js/modules/html-escape.js', 'web/static/js/modules/resume.js',
                 'web/static/js/modules/mlflow.js']) vm.runInContext(fs.readFileSync(f, 'utf8'), context);
context.loadResumeRuns();
setTimeout(() => {
  assert(!content.innerHTML.includes(payload));
  assert(content.innerHTML.includes('&lt;img src=x onerror=alert(1)&gt;'));
  context.fetch = () => Promise.resolve({json: () => Promise.resolve({success:true,runs:[run]})});
  context.loadAllRuns();
  setTimeout(() => {
    assert(!header.innerHTML.includes(payload));
    assert(header.innerHTML.includes('&lt;img src=x onerror=alert(1)&gt;'));
  }, 0);
}, 0);
'''
    result = subprocess.run(['node', '-e', script], cwd=root, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
