"""Translate scanned cluster resources into a conservative BLIS profile."""

def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _chip(model):
    name = str(model or '').lower().replace('_', '-').replace(' ', '-')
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


def resolve_cluster_profile(resources, selected_nodes=None):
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
    models = {_chip(_get(n, 'gpu_model')) for n in nodes}
    if not nodes:
        models = {_chip(_get(resources, 'gpu_model'))}
    if None in models or len(models) != 1:
        raise ValueError('GPU model is unknown, unsupported, or heterogeneous in the selected nodes')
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
    warnings = []
    if len(memories) > 1:
        warnings.append('host memory differs across selected nodes; using the smallest allocatable value')
    def transfer_interfaces(node):
        interfaces = _get(node, 'network_interfaces', []) or []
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
    if not fabric:
        warnings.append('network fabric or link speed is unknown, heterogeneous, or not in the BLIS catalog')
    return {'hardware': next(iter(models)), 'gpus_per_node': next(iter(counts)),
            'host_memory_gib': min(memories) if memories else None,
            'fabric': fabric, 'warnings': warnings}
