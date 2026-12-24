"""The report displays the simulated hardware from each test's scenario."""
import subprocess
from pathlib import Path


def test_test_settings_reports_hardware_and_marks_older_runs_unavailable():
    root = Path(__file__).resolve().parents[1]
    script = r'''
const assert = require('assert');
let tab;
global.ReportTabs = {register: t => { tab = t; }};
require('./web/static/report/tabs/test-settings.js');
function row(id, cluster, scenario) {
  return {test_id:id, metrics_json: JSON.stringify({additional_metrics: {
    blis_command:'run --scenario x', blis_cluster:cluster, blis_scenario:scenario
  }})};
}
const hardware = {hardware:'h200', nodes:1, gpus_per_node:8, host_memory_gib:1762};
const config = {isl:1024,osl:128};
const html = tab.build({run_config:config, all_results:[
  row('step-1',hardware,'cluster:\n  hardware: h200'),
  row('<step-2>',{hardware:'h200',nodes:2,gpus_per_node:8,fabric:'roce-200g'},null)
]}, {});
assert(html.includes('Simulated hardware'));
assert(html.includes('1762 GiB'));
assert(html.includes('roce-200g'));
assert(html.includes('&lt;step-2&gt;'));
assert(html.includes('Scenario and deployment YAML'));
assert(html.includes('Not stated'));
const legacy = tab.build({run_config:config, all_results:[row('old',null,null)]}, {});
assert(legacy.includes('Hardware was not recorded in this report'));
const first = row('calibration', hardware, 'CALIBRATION-SCENARIO');
const second = row('full-shape', hardware, 'FULL-SCENARIO');
second.metrics_json = JSON.stringify({additional_metrics:{blis_command:'FULL-COMMAND',
  blis_workload_spec:'LATER-WORKLOAD', blis_epp_config:'LATER-EPP'}});
const mixed = tab.build({run_config:config, all_results:[first,second]}, {});
assert(mixed.includes('<strong>calibration</strong>'));
assert(mixed.includes('CALIBRATION-SCENARIO'));
assert(!mixed.includes('LATER-WORKLOAD'));
assert(!mixed.includes('LATER-EPP'));
'''
    result = subprocess.run(['node', '-e', script], cwd=root, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
