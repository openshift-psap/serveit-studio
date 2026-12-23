"""Compact architecture-aware model size estimation.

Used by the test-plan preview to compute minimum TP candidates. Roughly
accurate (±15%) — the pipeline's authoritative estimators
(`RecipeOptimizer._estimate_weight_memory_from_config`) remain in place
for the run itself. Consumers must treat sizes as estimates.
"""

import math


def estimate_weight_memory_gb(model_config: dict) -> float:
    """Estimate weight memory in GB from a Hugging Face config.json dict."""
    cfg = model_config or {}
    # Multimodal models nest the LLM config under text_config
    if isinstance(cfg.get('text_config'), dict):
        cfg = dict(cfg, **cfg['text_config'])
    hidden = cfg.get('hidden_size') or 0
    vocab = cfg.get('vocab_size') or 0
    layers = cfg.get('num_hidden_layers') or 0
    if not (hidden and vocab and layers):
        raise ValueError('model config lacks hidden_size/vocab_size/num_hidden_layers')

    intermediate = cfg.get('intermediate_size') or hidden * 4
    moe_intermediate = cfg.get('moe_intermediate_size') or intermediate
    n_experts = (cfg.get('n_routed_experts')
                 or cfg.get('num_local_experts')
                 or cfg.get('num_experts')
                 or 1)
    n_shared = cfg.get('n_shared_experts', 0) or 0
    kv_lora = cfg.get('kv_lora_rank') or 0
    q_lora = cfg.get('q_lora_rank') or 0

    # Attention params per layer (q/k/v/o; optional LoRA/MLA ranks for DeepSeek-style).
    if kv_lora:
        q_dim = q_lora or hidden
        attn_per_layer = hidden * q_dim * 3 + hidden * hidden  # approx: q/k/v(low-rank-ish) + o
    else:
        heads = cfg.get('num_attention_heads', 0) or 0
        head_dim = cfg.get('head_dim') or (hidden // max(heads, 1))
        attn_per_layer = hidden * (heads * head_dim) * 4   # q,k,v,o projections (dense upper bound)

    # FFN params per layer.
    if n_experts > 1:
        shared = max(n_shared, 1)
        ffn_per_layer = (n_experts + shared) * moe_intermediate * hidden * 3
    else:
        ffn_per_layer = intermediate * hidden * 3

    # Embedding params: vocab x hidden (in+out; often tied — keep upper bound).
    embed = 2 * vocab * hidden

    # Norms: RMSNorm ~ 1x hidden per layer + final norm.
    norms = layers * hidden + hidden

    params = layers * (attn_per_layer + ffn_per_layer) + embed + norms

    qcfg = cfg.get('quantization_config', {}) or {}
    quant = str(qcfg.get('quant_method', '') or '').lower()
    if 'nvfp4' in quant or 'fp4' in quant or 'w4a4' in quant or 'int4' in quant:
        bytes_per_param = 0.6   # packed 4-bit + scale overhead
    elif 'fp8' in quant:
        bytes_per_param = 1.15
    else:
        bytes_per_param = 2.1   # fp16/bf16 default for preview purposes
    return math.ceil(params * bytes_per_param / 1e9)
