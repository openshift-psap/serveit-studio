"""renderClusterResources keeps the live-scan banner gated and never echoes
hardware details to the console.

Hardware details (Total GPUs / GPU Type / RDMA / …) render on the
Infrastructure & Deployment page — they are not console output. The only
console signal is '✅ Cluster scan complete!', gated behind {live: true},
which only the cluster_scan_result socket handler passes.
"""

import subprocess
from pathlib import Path


def test_scan_banner_requires_live_flag():
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const path = 'web/static/js/modules/navigation.js';
const src = fs.readFileSync(path, 'utf8');
const start = src.indexOf('window.renderClusterResources');
const end = src.indexOf("socket.on('cluster_scan_result'");
assert(start !== -1 && end > start, 'renderClusterResources slice not found');
const slice = src.slice(start, end);

function fakeElement() {
  const el = {
    innerHTML: '', textContent: '', value: '', title: '', disabled: false, checked: false,
    style: {}, dataset: {}, options: [], selectedIndex: 0,
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false } },
    appendChild() {}, insertAdjacentHTML() {}, remove() {},
  };
  Object.defineProperty(el, 'innerHTML', { get() { return this._h || '' }, set(v) { this._h = v } });
  return el;
}

const logged = [];
const logToConsole = (msg, type) => logged.push({ msg, type });
const document = {
  getElementById: () => fakeElement(),
  createElement: () => fakeElement(),
  querySelectorAll: () => [],
};
const config = {};
const saveConfig = () => {};
const buildNicDetailRows = () => '';
const sandbox = { window: null, document, logToConsole, config, saveConfig, buildNicDetailRows, console };
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(slice, sandbox);
assert.equal(typeof sandbox.renderClusterResources, 'function');

const data = {
  total_gpus: 16, gpu_node_count: 2, total_gpu_memory_gb: 2246, gpu_memory_per_gpu_mb: 114688,
  total_cpu_cores: 318, total_memory_gb: 3524, has_rdma: true, rdma_capable_nodes: 2,
  gpu_type: 'NVIDIA H200', gpu_vendor: 'nvidia', gpu_model: 'H200', total_network_interfaces: 32,
  network_interfaces_by_type: { 'RoCE': 32 }, network_interfaces_by_vendor: { 'Mellanox': 32 },
  network_interfaces: [{ type: 'RoCE', vendor: 'Mellanox' }], nic_models: ['ConnectX-7'], nic_speeds: {},
  nodes_detail: [], storage_classes: [], tp_options: [1, 2, 4, 8], max_gpus_per_node: 8,
  provider: 'baremetal', network_type: 'dra', available_networks: [], scanned_at: '2026-12-27T19:50:35',
  node_nfs_classes: [], preset_max_gpus: null, preset_nodes: null, gpus_in_use: null, gpus_available: null,
  gateway_class: 'egw',
};

// Cached render (page restore): banner must NOT be logged, hardware dump must NOT be logged
sandbox.renderClusterResources(data);
assert(!logged.some(l => l.msg.includes('Cluster scan complete!')), 'cached render printed the live-scan banner');
assert(!logged.some(l => l.msg.includes('Total GPUs')), 'cached render printed hardware details');
assert(logged.length === 0, 'cached render logged anything at all: ' + JSON.stringify(logged));

// Explicit non-live flag behaves the same
logged.length = 0;
sandbox.renderClusterResources(data, { live: false });
assert(!logged.some(l => l.msg.includes('Cluster scan complete!')), '{live:false} printed the live-scan banner');
assert(!logged.some(l => l.msg.includes('Total GPUs')), '{live:false} printed hardware details');

// Live scan (cluster_scan_result handler): banner IS logged, hardware dump is NOT
logged.length = 0;
sandbox.renderClusterResources(data, { live: true });
assert(logged.some(l => l.msg.includes('Cluster scan complete!')), 'live scan did not print the banner');
assert(!logged.some(l => l.msg.includes('Total GPUs')), 'live scan printed hardware details');
assert(logged.length === 1, 'live scan logged more than the banner: ' + JSON.stringify(logged));

// And the socket handler passes the live flag through
const handlerStart = src.indexOf("socket.on('cluster_scan_result'");
assert(handlerStart !== -1, 'cluster_scan_result handler not found');
assert(src.slice(handlerStart, handlerStart + 200).includes('{ live: true }'), 'cluster_scan_result handler does not pass {live: true}');

console.log('renderClusterResources banner gate OK');
'''
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(['node', '-e', script], cwd=root, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
