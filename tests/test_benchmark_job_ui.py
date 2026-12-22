"""Exercise the browser handoff controls against representative API responses."""

import subprocess
from pathlib import Path


def test_benchmark_job_ui_validates_and_runs_without_rendering_html():
    root = Path(__file__).resolve().parent.parent
    script = r'''
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const nodes = {};
function node(id) {
  const n = {id, disabled: false, textContent: '', children: [], listeners: {},
    classList: {add(){}, remove(){}}, addEventListener(name, cb){this.listeners[name] = cb},
    replaceChildren(){this.children = []}, appendChild(child){this.children.push(child)}};
  if (id === 'benchmark-job-drop-label') n.querySelector = () => node('benchmark-job-drop-title');
  return nodes[id] ||= n;
}
let calls = [], blocked = true, status = 'completed';
const assessment = () => ({ready_to_execute: !blocked,
  blockers: blocked ? [{field:'engine.agg.max_model_len',detail:'<img src=x onerror=alert(1)>'}] : [], warnings: []});
const document = {getElementById: node, createElement(){return {textContent:'', click(){}}}};
const fetch = async (path, options={}) => {
  calls.push([path, options.method || 'GET']);
  let data;
  if (path.endsWith('/validate')) data = assessment();
  else if (path === '/api/benchmark-jobs') data = {request_id:'job-1',status:'prepared',assessment:assessment()};
  else if (path.endsWith('/start')) data = {status:'running',run_id:7};
  else data = {status,run_id:7,assessment:assessment()};
  return {ok:true,json:async()=>data};
};
const context = {document,fetch,console,JSON,encodeURIComponent,Blob,URL};
vm.createContext(context);
vm.runInContext(fs.readFileSync('web/static/js/modules/benchmark-job.js','utf8'), context);
(async () => {
  node('benchmark-job-file').files = [{size:10,text:async()=>JSON.stringify({request_id:'job-1'})}];
  await node('benchmark-job-file').listeners.change();
  assert(node('benchmark-job-prepare').disabled);
  assert.strictEqual(node('benchmark-job-blockers').children[0].textContent,
    'Blocker: engine.agg.max_model_len — <img src=x onerror=alert(1)>');
  blocked = false;
  await node('benchmark-job-file').listeners.change();
  assert(!node('benchmark-job-prepare').disabled);
  await node('benchmark-job-prepare').listeners.click();
  assert(!node('benchmark-job-start').disabled);
  await node('benchmark-job-start').listeners.click();
  assert(!node('benchmark-job-download').disabled);
  assert.deepStrictEqual(calls.map(call => call[0]), ['/api/benchmark-jobs/validate',
    '/api/benchmark-jobs/validate', '/api/benchmark-jobs', '/api/benchmark-jobs/job-1/start',
    '/api/benchmark-jobs/job-1']);
  status = 'failed';
  await node('benchmark-job-refresh').listeners.click();
  assert(!node('benchmark-job-download').disabled);
})().catch(error => { console.error(error); process.exit(1); });
'''
    result = subprocess.run(['node', '-e', script], cwd=root, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
