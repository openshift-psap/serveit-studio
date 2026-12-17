"""Versioned, lossless benchmark job handoff and fidelity assessment."""

import hashlib
import json
import math
import re
from copy import deepcopy

import yaml

CONTRACT = 'serveit.benchmark-job'
VERSION = 1
FIELD_SOURCES = {'evaluated', 'requested', 'backend-default', 'not-modeled'}
ROLE_FIELDS = {
    'replicas', 'tensor_parallel_size', 'pipeline_parallel_size', 'data_parallel_size',
    'context_parallel_size', 'decode_context_parallel_size', 'moe_tensor_parallel_size',
    'moe_expert_parallel_size', 'max_model_len', 'max_num_seqs', 'max_num_batched_tokens',
    'block_size', 'gpu_memory_utilization', 'enable_prefix_caching',
    'enable_chunked_prefill', 'kv_cache_dtype', 'quantization',
}
BOOL_FIELDS = {'enable_prefix_caching', 'enable_chunked_prefill'}
STRING_FIELDS = {'kv_cache_dtype', 'quantization'}
POSITIVE_INTEGER_FIELDS = ROLE_FIELDS - BOOL_FIELDS - STRING_FIELDS - {'gpu_memory_utilization'}
ENGINE_KEYS = {'model', 'backend', 'backend_version', 'mode', 'agg', 'prefill', 'decode', 'router'}
TOP_KEYS = {'contract', 'version', 'request_id', 'mode', 'engine', 'workload', 'runtime',
            'router_config', 'prediction', 'provenance', 'requirements'}
WORKLOAD_KEYS = {'kind', 'input_tokens', 'output_tokens', 'rate_type', 'concurrency',
                 'requests_per_second', 'duration_seconds', 'max_requests', 'prefix_tokens',
                 'prefix_count', 'turns', 'dataset', 'trace', 'distributions', 'additional'}
RUNTIME_KEYS = {'model_image', 'scheduler_image', 'sidecar_image', 'network_type', 'kv_connector',
                'dra_device_class', 'dra_resource_key', 'additional'}
SENSITIVE_KEYS = {'password', 'token', 'api_key', 'apikey', 'secret', 'credential', 'kubeconfig', 'authorization'}
MAX_DEPTH = 30
MAX_VALUES = 20000


class ContractError(ValueError):
    pass


def _mapping(value, path):
    if not isinstance(value, dict):
        raise ContractError(f'{path} must be an object')
    return value


def _unknown(value, allowed, path):
    extra = set(value) - allowed
    if extra:
        raise ContractError(f'{path} contains unsupported fields: {", ".join(sorted(extra))}')


def _safe_content(value, path='$', depth=0, budget=None):
    if budget is None:
        budget = [MAX_VALUES]
    budget[0] -= 1
    if budget[0] < 0:
        raise ContractError('Job document contains too many values')
    if depth > MAX_DEPTH:
        raise ContractError('Job document is nested too deeply')
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ContractError(f'{path} contains a non-string key')
            normalized = key.lower().replace('-', '_')
            parts = normalized.split('_')
            if (normalized in SENSITIVE_KEYS or normalized.endswith(('_password', '_token', '_api_key', '_secret', '_credential'))
                    or any(part in ('password', 'secret', 'credential', 'kubeconfig', 'authorization') for part in parts)
                    or 'api_key' in normalized or 'access_token' in normalized or 'private_key' in normalized
                    or normalized in ('prompt', 'prompts', 'messages', 'raw_prompt', 'raw_prompts')):
                raise ContractError(f'{path}.{key} cannot contain credentials or raw prompts')
            _safe_content(item, f'{path}.{key}', depth + 1, budget)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _safe_content(item, f'{path}[{index}]', depth + 1, budget)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ContractError(f'{path} must be finite')
    elif isinstance(value, str) and (re.search(r'(?i)\b(bearer\s+\S+|hf_[A-Za-z0-9]{12,}|sk-[A-Za-z0-9_-]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)', value)
                                   or re.search(r'https?://[^\s/@:]+:[^\s/@]+@', value)
                                   or re.search(r'(?i)(?:[?&]|\b)(?:token|password|secret|api[_-]?key|credential|authorization)\s*[=:]\s*\S+', value)):
        raise ContractError(f'{path} cannot contain credentials')
    elif not isinstance(value, (str, int, float, bool, type(None))):
        raise ContractError(f'{path} contains an unsupported value')


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _unique_yaml_mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in result
        except TypeError as exc:
            raise ContractError('router_config.content contains an invalid mapping key') from exc
        if duplicate:
            raise ContractError('router_config.content contains duplicate mapping keys')
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_yaml_mapping)


def _positive_int(value, path):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ContractError(f'{path} must be a positive integer')


def _check_field(name, field, path):
    _mapping(field, path)
    _unknown(field, {'value', 'source'}, path)
    if field.get('source') not in FIELD_SOURCES or 'value' not in field:
        raise ContractError(f'{path} must include value and a valid source')
    value, source = field['value'], field['source']
    if source in ('evaluated', 'requested') and value is None:
        raise ContractError(f'{path} requires a value for {source}')
    if source == 'not-modeled' and value is not None:
        raise ContractError(f'{path} cannot state a value when not modeled')
    if value is None:
        return
    if name in POSITIVE_INTEGER_FIELDS:
        _positive_int(value, path + '.value')
    elif name in BOOL_FIELDS and not isinstance(value, bool):
        raise ContractError(f'{path}.value must be boolean')
    elif name in STRING_FIELDS and (not isinstance(value, str) or not value):
        raise ContractError(f'{path}.value must be a nonempty string')
    elif name == 'gpu_memory_utilization' and (isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1):
        raise ContractError(f'{path}.value must be greater than 0 and at most 1')


def _check_role(role, path):
    _mapping(role, path)
    _unknown(role, ROLE_FIELDS | {'extra_args', 'env'}, path)
    missing = ROLE_FIELDS - set(role)
    if missing:
        raise ContractError(f'{path} is missing fields: {", ".join(sorted(missing))}')
    for name in ROLE_FIELDS:
        _check_field(name, role[name], f'{path}.{name}')
    if 'extra_args' in role and (not isinstance(role['extra_args'], list) or any(not isinstance(x, str) for x in role['extra_args'])):
        raise ContractError(f'{path}.extra_args must be a string array')
    if 'env' in role and (not isinstance(role['env'], dict) or any(not isinstance(v, str) for v in role['env'].values())):
        raise ContractError(f'{path}.env must contain string values')


def validate_job(document):
    """Validate transport shape without changing the producer's data."""
    _mapping(document, 'job')
    _unknown(document, TOP_KEYS, 'job')
    _safe_content(document)
    if len(canonical_json(document).encode()) > 1024 * 1024:
        raise ContractError('Job document exceeds 1 MiB')
    if document.get('contract') != CONTRACT or type(document.get('version')) is not int or document.get('version') != VERSION:
        raise ContractError('Unsupported benchmark job contract or version')
    if not isinstance(document.get('request_id'), str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', document['request_id']):
        raise ContractError('request_id must be a stable identifier (1–128 characters)')
    if document.get('mode') != 'exact_validation':
        raise ContractError('mode must be exact_validation')
    engine = _mapping(document.get('engine'), 'engine')
    _unknown(engine, ENGINE_KEYS, 'engine')
    for key in ('model', 'backend'):
        if not isinstance(engine.get(key), str) or not engine[key].strip():
            raise ContractError(f'engine.{key} must be a nonempty string')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*', engine['model']):
        raise ContractError('engine.model must be an organization/repository identifier')
    if engine.get('backend_version') is not None and not isinstance(engine['backend_version'], str):
        raise ContractError('engine.backend_version must be a string or null')
    if engine.get('mode') not in ('agg', 'disagg'):
        raise ContractError('engine.mode must be agg or disagg')
    roles = ('agg',) if engine['mode'] == 'agg' else ('prefill', 'decode')
    for name in ('agg', 'prefill', 'decode'):
        role = engine.get(name)
        if name in roles:
            _check_role(role, 'engine.' + name)
        elif role is not None:
            raise ContractError(f'engine.{name} must be null for {engine["mode"]}')
    router = engine.get('router')
    if router is not None:
        _mapping(router, 'engine.router')
        _unknown(router, {'policy', 'path', 'sha256', 'version'}, 'engine.router')
        if not all(isinstance(router.get(x), str) and router[x] for x in ('policy', 'path', 'sha256')):
            raise ContractError('engine.router requires policy, path, and sha256')
        if not re.fullmatch(r'(?:sha256:)?[0-9a-fA-F]{64}', router['sha256']):
            raise ContractError('engine.router.sha256 must be a SHA-256 digest')
        if router.get('version') is not None and not isinstance(router['version'], str):
            raise ContractError('engine.router.version must be a string or null')
    workload = _mapping(document.get('workload'), 'workload')
    _unknown(workload, WORKLOAD_KEYS, 'workload')
    for key in ('input_tokens', 'output_tokens'):
        _positive_int(workload.get(key), 'workload.' + key)
    if workload.get('kind') not in ('synthetic', 'dataset', 'trace'):
        raise ContractError('workload.kind must be synthetic, dataset, or trace')
    if workload.get('rate_type') not in ('concurrent', 'constant', 'poisson', 'throughput'):
        raise ContractError('workload.rate_type is invalid')
    if workload['rate_type'] == 'concurrent':
        _positive_int(workload.get('concurrency'), 'workload.concurrency')
        if workload.get('requests_per_second') is not None:
            raise ContractError('concurrency load cannot also set requests_per_second')
    elif workload['rate_type'] in ('constant', 'poisson'):
        rate = workload.get('requests_per_second')
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or rate <= 0:
            raise ContractError('workload.requests_per_second must be positive')
        if workload.get('concurrency') is not None:
            raise ContractError('request-rate load cannot also set concurrency')
    if (workload.get('duration_seconds') is None) == (workload.get('max_requests') is None):
        raise ContractError('Set exactly one of workload.duration_seconds or workload.max_requests')
    for key in ('duration_seconds', 'max_requests', 'prefix_count', 'turns'):
        if workload.get(key) is not None:
            _positive_int(workload[key], 'workload.' + key)
    if workload.get('prefix_tokens') is not None and (isinstance(workload['prefix_tokens'], bool) or not isinstance(workload['prefix_tokens'], int) or not 0 <= workload['prefix_tokens'] <= workload['input_tokens']):
        raise ContractError('workload.prefix_tokens must be between zero and input_tokens')
    if workload.get('prefix_count') and not workload.get('prefix_tokens'):
        raise ContractError('workload.prefix_count requires prefix_tokens')
    if workload['rate_type'] == 'throughput' and (workload.get('concurrency') is not None or workload.get('requests_per_second') is not None):
        raise ContractError('throughput load cannot set a fixed concurrency or request rate')
    for key in ('dataset', 'trace', 'distributions', 'additional'):
        if workload.get(key) is not None:
            _mapping(workload[key], 'workload.' + key)
    runtime = _mapping(document.get('runtime'), 'runtime')
    _unknown(runtime, RUNTIME_KEYS, 'runtime')
    for key in ('model_image', 'scheduler_image', 'sidecar_image', 'network_type', 'kv_connector', 'dra_device_class', 'dra_resource_key'):
        if runtime.get(key) is not None and (not isinstance(runtime[key], str) or not runtime[key]):
            raise ContractError(f'runtime.{key} must be a nonempty string or null')
    for key in ('model_image', 'scheduler_image', 'sidecar_image'):
        if runtime.get(key) and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/@:-]{0,255}', runtime[key]):
            raise ContractError(f'runtime.{key} must be a valid image reference')
    if runtime.get('additional') is not None:
        _mapping(runtime['additional'], 'runtime.additional')
    for key in ('prediction', 'provenance', 'requirements'):
        if document.get(key) is not None:
            _mapping(document[key], key)
    if document.get('router_config') is not None:
        config = _mapping(document['router_config'], 'router_config')
        _unknown(config, {'content'}, 'router_config')
        if not isinstance(config.get('content'), str) or not config['content'].strip():
            raise ContractError('router_config.content must be nonempty text')
        if router is None:
            raise ContractError('router_config requires engine.router metadata')
        digest = hashlib.sha256(config['content'].encode()).hexdigest()
        if digest != router['sha256'].removeprefix('sha256:').lower():
            raise ContractError('router_config content does not match engine.router.sha256')
        try:
            # YAML aliases can expand an otherwise small document exponentially.
            if any(isinstance(event, yaml.events.AliasEvent) for event in yaml.parse(config['content'])):
                raise ContractError('router_config.content cannot contain YAML aliases')
            parsed = yaml.load(config['content'], Loader=_UniqueKeyLoader)
        except (yaml.YAMLError, RecursionError) as exc:
            raise ContractError('router_config.content must be valid YAML') from exc
        if not isinstance(parsed, dict) or parsed.get('kind') != 'EndpointPickerConfig':
            raise ContractError('router_config.content must be an EndpointPickerConfig')
        _safe_content(parsed, 'router_config.content')
    return deepcopy(document)


def canonical_json(document):
    try:
        return json.dumps(document, sort_keys=True, separators=(',', ':'), allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise ContractError('Job document must contain valid JSON values') from exc


def assess_job(document):
    """Report the deliberately narrow, reproducible execution subset."""
    job = validate_job(document)
    engine, workload, runtime = job['engine'], job['workload'], job['runtime']
    mapped, blockers, warnings = [], [], []
    def add(path, status, detail):
        {'mapped': mapped, 'blocker': blockers, 'warning': warnings}[status].append({'field': path, 'detail': detail})
    for field in ('model', 'mode'):
        add('engine.' + field, 'mapped', 'Representable by ServeIt single-test topology')
    if engine['backend'].lower() != 'vllm':
        add('engine.backend', 'blocker', 'Current ServeIt execution uses vLLM; backend substitution is not allowed')
    else:
        add('engine.backend', 'mapped', 'vLLM backend')
    if not engine.get('backend_version') or not runtime.get('model_image'):
        add('runtime.model_image', 'blocker', 'A pinned image and evaluated backend version are required for exact validation')
    else:
        add('runtime.model_image', 'mapped', 'The running vLLM package version is checked before measurement')
        if not re.search(r'@sha256:[0-9a-f]{64}$', runtime['model_image']):
            add('runtime.model_image', 'blocker', 'Exact validation requires a digest-pinned model image')
    for role_name in (('agg',) if engine['mode'] == 'agg' else ('prefill', 'decode')):
        role = engine[role_name]
        if role['replicas']['value'] != 1:
            add(f'engine.{role_name}.replicas', 'blocker', 'Exact execution currently supports one replica per role')
        for name in sorted(ROLE_FIELDS):
            field = role[name]
            path = f'engine.{role_name}.{name}'
            if field['value'] is None:
                add(path, 'warning', f'No value supplied ({field["source"]}); preserve as unknown/default')
            elif name in ('context_parallel_size', 'decode_context_parallel_size') and field['value'] != 1:
                add(path, 'blocker', 'Nontrivial parallelism requires an exact execution adapter')
            else:
                add(path, 'mapped', f'Preserved {field["source"]} value; deployment fidelity must be verified')
            if name in ('replicas', 'tensor_parallel_size', 'pipeline_parallel_size', 'max_model_len',
                        'max_num_seqs', 'max_num_batched_tokens', 'block_size', 'gpu_memory_utilization',
                        'enable_prefix_caching', 'enable_chunked_prefill') and field['value'] is None:
                add(path, 'blocker', 'An explicit value is required for exact execution')
        if role['pipeline_parallel_size']['value'] != 1:
            add(f'engine.{role_name}.pipeline_parallel_size', 'blocker', 'Only single-node pipeline size 1 is supported')
        tp, dp, moe_tp, moe_ep = (role[name]['value'] for name in ('tensor_parallel_size','data_parallel_size','moe_tensor_parallel_size','moe_expert_parallel_size'))
        if dp is None:
            add(f'engine.{role_name}.data_parallel_size', 'blocker', 'An explicit data-parallel width is required')
        if moe_ep is None:
            add(f'engine.{role_name}.moe_expert_parallel_size', 'blocker', 'An explicit expert-parallel width is required')
        if moe_tp not in (None, 1, tp):
            add(f'engine.{role_name}.moe_tensor_parallel_size', 'blocker', 'MoE tensor width must match tensor parallelism or the backend default of 1')
        if moe_ep not in (None, 1, (tp or 1) * (dp or 1)):
            add(f'engine.{role_name}.moe_expert_parallel_size', 'blocker', 'Expert width must be 1 or match TP multiplied by DP')
        if dp and dp > 1 and moe_ep != (tp or 1) * dp:
            add(f'engine.{role_name}.data_parallel_size', 'blocker', 'Multi-rank data parallelism currently requires expert parallelism')
        if engine['mode'] == 'agg' and dp and dp > 1:
            add(f'engine.{role_name}.data_parallel_size', 'blocker', 'Aggregate multi-rank routing requires an explicit per-rank inference pool')
        for name in ('enable_prefix_caching', 'enable_chunked_prefill'):
            if role[name]['value'] is False:
                add(f'engine.{role_name}.{name}', 'blocker', 'Explicit false is not represented by the current deployment template')
        if role['quantization']['value'] is not None:
            add(f'engine.{role_name}.quantization', 'blocker', 'Explicit quantization requires a validated deployment adapter')
        if role['kv_cache_dtype']['value'] not in (None, 'auto', 'fp8', 'fp8_e4m3', 'fp8_e5m2', 'bfloat16'):
            add(f'engine.{role_name}.kv_cache_dtype', 'blocker', 'Unsupported KV cache dtype')
        if role.get('extra_args') or role.get('env'):
            add('engine.' + role_name, 'blocker', 'Extra arguments and environment require explicit execution mapping')
    if engine['mode'] == 'disagg':
        for field in ('max_model_len', 'block_size', 'data_parallel_size'):
            if engine['prefill'][field]['value'] != engine['decode'][field]['value']:
                add('engine.' + field, 'blocker', 'P/D roles must use the same value for this shared deployment setting')
        if (engine['prefill']['data_parallel_size']['value'] or 1) > 1 and (
                engine['prefill']['tensor_parallel_size']['value'] != engine['decode']['tensor_parallel_size']['value']):
            add('engine.tensor_parallel_size', 'blocker', 'P/D roles with DP > 1 require equal TP for GPU allocation')
        for field in ('enable_prefix_caching', 'enable_chunked_prefill'):
            if any(engine[role][field]['value'] is None for role in ('prefill','decode')):
                add('engine.' + field, 'blocker', 'Both P/D roles must explicitly state this setting')
        if runtime.get('kv_connector') != 'NixlConnector':
            add('runtime.kv_connector', 'blocker', 'P/D requires the explicit NixlConnector')
        if not re.search(r'@sha256:[0-9a-f]{64}$', runtime.get('sidecar_image') or ''):
            add('runtime.sidecar_image', 'blocker', 'P/D requires a digest-pinned disaggregation sidecar image')
    if engine.get('router'):
        if not job.get('router_config'):
            add('router_config', 'blocker', 'Router digest alone is insufficient: provide matching configuration content')
        else:
            add('router_config', 'mapped', 'Router bytes are preserved and checked against the live ConfigMap')
    else:
        add('engine.router', 'blocker', 'Router was not specified; exact router fidelity cannot be verified')
    if not runtime.get('scheduler_image'):
        add('runtime.scheduler_image', 'blocker', 'A pinned scheduler image is required to verify router compatibility')
    elif not re.search(r'@sha256:[0-9a-f]{64}$', runtime['scheduler_image']):
        add('runtime.scheduler_image', 'blocker', 'Exact validation requires a digest-pinned scheduler image')
    if workload['kind'] != 'synthetic' or workload.get('additional') or workload.get('distributions') or workload.get('dataset') or workload.get('trace'):
        add('workload', 'blocker', 'Dataset, trace, or additional workload semantics require a validated adapter')
    for key in ('dataset', 'trace'):
        if workload.get(key) and workload['kind'] != key:
            add('workload.' + key, 'blocker', 'Workload metadata conflicts with the selected kind')
    if runtime.get('additional'):
        add('runtime.additional', 'blocker', 'Additional runtime settings require explicit execution mapping')
    if workload.get('prefix_tokens'):
        add('workload.prefix_tokens', 'blocker', 'Handoff prefix_tokens is included in input_tokens; ServeIt prefix accounting must be reconciled')
    if workload.get('prefix_tokens') == 0:
        add('workload.prefix_tokens', 'mapped', 'Explicitly disabled')
    if workload.get('turns', 1) != 1:
        add('workload.turns', 'blocker', 'Multi-turn equivalence requires a validated workload adapter')
    if workload['rate_type'] != 'concurrent':
        add('workload.rate_type', 'blocker', 'Exact execution currently supports concurrent load only')
    if workload.get('prefix_count'):
        add('workload.prefix_count', 'blocker', 'Prefix workloads require a validated adapter')
    if runtime.get('network_type') not in ('eth0', 'dra'):
        add('runtime.network_type', 'blocker', 'Explicit eth0 or dra is required by the exact execution adapter')
    if runtime.get('network_type') == 'dra' and (runtime.get('dra_device_class') != 'composite-gpu-nic-pair'
            or runtime.get('dra_resource_key') != 'composite.dra.io/gpu-nic-pair'):
        add('runtime.dra_resource_key', 'blocker', 'DRA requires the verified composite GPU/NIC class and resource key')
    if runtime.get('kv_connector') and engine['mode'] != 'disagg':
        add('runtime.kv_connector', 'blocker', 'KV connectors require a validated disaggregated adapter')
    if job.get('requirements'):
        add('requirements', 'blocker', 'Hardware requirements are not yet verified by the execution adapter')
    if engine.get('backend_version') and not re.fullmatch(r'[0-9]+(?:\.[0-9]+){1,3}(?:[A-Za-z0-9.+-]*)?', engine['backend_version']):
        add('engine.backend_version', 'blocker', 'Backend version must be a package version')
    for role_name in (('agg',) if engine['mode'] == 'agg' else ('prefill', 'decode')):
        limit = engine[role_name]['max_model_len']['value']
        if limit is not None and limit < workload['input_tokens'] + workload['output_tokens']:
            add(f'engine.{role_name}.max_model_len', 'blocker', 'Model context must fit the requested input and output tokens')
    return {'contract': CONTRACT, 'version': VERSION, 'request_id': job['request_id'],
            'accepted': True, 'ready_to_execute': not blockers, 'execution_supported': True,
            'mapped': mapped, 'blockers': blockers, 'warnings': warnings}
