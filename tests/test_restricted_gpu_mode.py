import pytest
import yaml

from core.config_generator import TestConfig
from core.template_manager import TemplateManager


def config(**overrides):
    values = dict(test_id='restricted-test', architecture='aggregated', model_name='test/model',
                  namespace='test', isl=128, osl=32, num_users=1, tensor_parallelism=1,
                  replicas=1, network_type='eth0', restricted_gpu_mode=True)
    values.update(overrides)
    return TestConfig(**values)


def test_restricted_aggregated_pod_has_no_host_privileges():
    rendered = TemplateManager().render_aggregated(config())
    lws = next(x for x in yaml.safe_load_all(rendered) if x and x.get('kind') == 'LeaderWorkerSet')
    pod = lws['spec']['leaderWorkerTemplate']['leaderTemplate']['spec']
    assert not pod.get('hostPID')
    assert all('hostPath' not in volume for volume in pod['volumes'])
    container = next(x for x in pod['containers'] if x['name'] == 'vllm')
    assert not container['securityContext'].get('privileged')
    assert container['securityContext']['allowPrivilegeEscalation'] is False
    assert 'expected $_tp_size isolated GPUs' in container['args'][0]


@pytest.mark.parametrize('changes', [dict(network_type='dra'), dict(local_disk_path='/tmp/x'),
                                   dict(architecture='pd'), dict(lws_size=2), dict(lora_enabled=True)])
def test_restricted_mode_rejects_unverified_configurations(changes):
    with pytest.raises(ValueError, match='Restricted GPU mode'):
        TemplateManager()._prepare_template_vars(config(**changes))
