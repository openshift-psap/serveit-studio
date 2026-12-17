"""The default P/D router must be deployable by EPP 0.11+."""

import yaml
from core.template_manager import TemplateManager


def test_default_pd_36_uses_current_disaggregation_schema():
    rendered = TemplateManager().render_template('prereq/gaie-configmap-default-pd-3.6.yaml.j2',
        namespace='test', epp_affinity_params='        parameters:\n          explorationProbability: 0.2\n')
    router = yaml.safe_load(yaml.safe_load(rendered)['data']['default-plugins.yaml'])
    plugins = {item['type']: item for item in router['plugins']}
    assert plugins['disagg-profile-handler']['parameters']['deciders']['prefill'] == 'always-disagg-pd-decider'
    assert plugins['prefix-cache-affinity-filter']['parameters']['explorationProbability'] == 0.2
    assert 'max-score-picker' in plugins and 'random-picker' not in plugins
    assert {profile['name'] for profile in router['schedulingProfiles']} == {'prefill', 'decode'}
