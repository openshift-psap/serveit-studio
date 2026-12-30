"""Translate scanned cluster resources into a conservative BLIS profile."""

def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _chip(model):
    name = str(model or '').lower().replace('_', '-').replace(' ', '-')
    if 'mig' in name:
        return None
    for token, chip in (('gb200', 'gb200-nvl72'), ('gb300', 'gb300'),
                        ('rtx-pro-6000', 'rtx6000pro-server'),
                        ('rtx6000pro', 'rtx6000pro-server'),
                        ('h200', 'h200'), ('h100', 'h100'), ('b200', 'b200'),
                        ('b300', 'b300'), ('l40s', 'l40s')):
        if token in name:
            return chip
    if 'a100' in name:
        if 'sxm' in name:
            return 'a100-sxm'
        if '80' in name:
            return 'a100-80'
    return None


def resolve_simulation_nodes(resources, selected_nodes=None, override=None):
    """Keep explicit node selections binding; allow fleet sizing without a selection."""
    requested = int(override or 0)
    if requested < 0:
        raise ValueError('BLIS node count must be positive')
    selected = set(selected_nodes or [])
    if not selected:
        return requested or None
    nodes = [n for n in (_get(resources, 'nodes', []) or [])
             if _get(n, 'gpus', 0) and _get(n, 'name') in selected]
    if len(nodes) != len(selected):
        raise ValueError('selected GPU nodes are missing from the cluster scan')
    if requested > len(nodes):
        raise ValueError('BLIS node count exceeds the selected GPU nodes')
    return requested or len(nodes)


def validate_gpu_resource_selection(resources, selected_nodes, network_type, resource_key, device_classes):
    """Reject GPU class selections not verified against the scanned inventory."""
    if network_type != 'dra':
        return
    classes = set(device_classes or [])
    # The composite webhook's fixed GPU/NIC class is backed by the node's
    # homogeneous GPU inventory. Other classes need per-device model mapping.
    if classes == {'composite-gpu-nic-pair'} and resource_key == 'composite.dra.io/gpu-nic-pair':
        nodes = [n for n in (_get(resources, 'nodes', []) or [])
                 if _get(n, 'gpus', 0) and (not selected_nodes or _get(n, 'name') in selected_nodes)]
        for node in nodes:
            labels = _get(node, 'labels', {}) or {}
            try:
                physical = int(labels.get('nvidia.com/gpu.count') or 0)
                mig_devices = int(labels.get('nvidia.com/mig.count') or 0)
            except (TypeError, ValueError):
                physical = 0
                mig_devices = 1
            if physical != int(_get(node, 'gpus', 0)) or mig_devices:
                break
        else:
            if nodes:
                return
    raise ValueError('BLIS cannot verify selected DRA GPU class against node hardware')


def resolve_cluster_profile(resources, selected_nodes=None, network_type=None, selected_rdma_resources=None):
    """Return catalog identities and warnings; never invent a NIC link rate.

    BLIS models one hardware/fabric per cluster. Refuse to collapse differing
    selected GPU nodes into one profile, since doing so misprices a run.
    """
    nodes = [n for n in (_get(resources, 'nodes', []) or []) if _get(n, 'gpus', 0)]
    selected = set(selected_nodes or [])
    if selected:
        nodes = [n for n in nodes if _get(n, 'name') in selected]
        missing = selected - {_get(n, 'name') for n in nodes}
        if missing:
            raise ValueError('selected GPU nodes missing from scan: ' + ', '.join(sorted(missing)))
    elif len({str(_get(n, 'gpu_model', '')).lower() for n in nodes}) > 1:
        raise ValueError('select homogeneous GPU nodes for BLIS')
    for node in nodes:
        labels = _get(node, 'labels', {}) or {}
        try:
            mig_count = int(labels.get('nvidia.com/mig.count') or 0)
        except (TypeError, ValueError):
            raise ValueError('BLIS GPU partition inventory is invalid')
        if mig_count or any('mig' in str(key).lower() and 'count' in str(key).lower()
                            and str(value) not in ('', '0', 'false') for key, value in labels.items()):
            raise ValueError('BLIS GPU partitions are not mapped')
    models = {_chip(_get(n, 'gpu_model')) for n in nodes}
    if not nodes:
        models = {_chip(_get(resources, 'gpu_model'))}
    if None in models or len(models) != 1:
        raise ValueError('GPU model is unknown, unsupported, or heterogeneous in the selected nodes')
    if nodes and any(_get(n, 'gpu_memory_source', 'unknown') not in ('nvidia-label', 'coreweave-label')
                     for n in nodes):
        raise ValueError('BLIS GPU memory is estimated or unknown; a verified per-node VRAM label is required')
    counts = {int(_get(n, 'gpus')) for n in nodes}
    if not counts:
        count = _get(resources, 'max_gpus_per_node') or _get(resources, 'gpu_count_per_node')
        raw = _get(resources, 'gpus_per_node')
        if not count and isinstance(raw, int):
            count = raw
        counts = {int(count)} if count else set()
    if len(counts) != 1:
        raise ValueError('GPU counts per selected node are missing or heterogeneous')
    memories = {int(_get(n, 'memory_gb')) for n in nodes if _get(n, 'memory_gb', 0)}
    gpu_memories = {int(_get(n, 'gpu_memory_mb')) // int(_get(n, 'gpus'))
                    for n in nodes if _get(n, 'gpu_memory_mb', 0) and _get(n, 'gpus', 0)}
    if nodes and len(gpu_memories) == 0:
        raise ValueError('BLIS GPU memory is unavailable on selected nodes')
    if len(gpu_memories) > 1:
        raise ValueError('GPU memory differs across selected nodes')
    if nodes and not memories:
        warnings = ['host memory is unavailable on selected nodes; BLIS will fall back to its default capacity model']
    else:
        warnings = []
    if len(memories) > 1:
        warnings.append('host memory differs across selected nodes; using the smallest allocatable value')
    def transfer_interfaces(node):
        interfaces = _get(node, 'network_interfaces', []) or []
        if network_type == 'eth0':
            return [i for i in interfaces if str(_get(i, 'type', '')).lower() == 'ethernet']
        if network_type in ('nad', 'sriov_multinic', 'nmstate') and not selected_rdma_resources:
            # A generic RDMA NIC is not proof that a chosen CNI attachment or
            # SR-IOV policy uses that NIC. Require an explicit fabric override.
            return []
        if network_type in ('dra', 'shared_device', 'sriov_multinic', 'nad', 'nmstate'):
            selected = {str(v) for v in (selected_rdma_resources or []) if isinstance(v, str)}
            return [i for i in interfaces
                    if str(_get(i, 'type', '')).lower() in ('roce', 'infiniband', 'rdma')
                    and (network_type != 'dra' or _get(i, 'name') == 'dra.net')
                    and (network_type != 'shared_device' or _get(i, 'name') != 'dra.net')
                    and (not selected or _get(i, 'name') in selected)]
        rdma = [i for i in interfaces if str(_get(i, 'type', '')).lower() in ('roce', 'infiniband', 'rdma')]
        return rdma or interfaces
    interfaces = [i for n in nodes for i in transfer_interfaces(n)]
    types = set()
    speeds = set()
    for interface in interfaces:
        kind = str(_get(interface, 'type', '')).lower()
        if kind in ('roce', 'infiniband', 'ethernet'):
            types.add(kind)
        speed = float(_get(interface, 'speed_gbps', 0) or 0)
        if speed > 0:
            speeds.add(speed)
    fabric = None
    unknown_speed = any(not _get(i, 'speed_gbps', 0) for i in interfaces)
    missing_node_nics = any(not transfer_interfaces(n) for n in nodes)
    if len(types) == 1 and len(speeds) == 1 and not unknown_speed and not missing_node_nics:
        kind, speed = next(iter(types)), next(iter(speeds))
        candidates = {('roce', 200): 'roce-200g', ('roce', 400): 'roce-400g',
                      ('roce', 800): 'roce-800g', ('infiniband', 400): 'ib-400g',
                      ('infiniband', 800): 'ib-800g', ('ethernet', 100): 'ethernet-100gbe'}
        fabric = candidates.get((kind, speed))
    if fabric and fabric.endswith('-800g'):
        clamped = fabric.replace('-800g', '-400g')
        warnings.append(f'fabric {fabric!r} exceeds vendor 400G max — clamped to {clamped!r} for simulation')
        fabric = clamped
    if not fabric:
        warnings.append('network fabric or link speed is unknown, heterogeneous, or not in the BLIS catalog')
    fabric_type = next(iter(types)) if len(types) == 1 else None
    return {'hardware': next(iter(models)), 'gpus_per_node': next(iter(counts)),
            'fabric_type': fabric_type,
            'gpu_memory_per_gpu_mb': next(iter(gpu_memories)) if gpu_memories else None,
            'host_memory_gib': min(memories) if memories else None,
            'fabric': fabric, 'warnings': warnings}
