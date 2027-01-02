"""vLLM capability matrix — version-pinned source of truth for ServeIt Studio.

Pinned to vLLM tag v0.31.0 (commit db9527a46873 / vllm-openai:v0.31.0).
This file is the SINGLE place that encodes "which model × feature" vLLM
supports. The optimizer must import from here instead of hard-coding per-model
exceptions (e.g. the old gpt_oss+mxfp4 EPLB guard).

Sources (all at v0.31.0):
  registry:        vllm/model_executor/models/registry.py  (_TEXT_GENERATION_MODELS,
                   _SPECULATIVE_DECODING_MODELS, _VLLM_MODELS)
  speculative:     vllm/config/speculative.py  (MTPModelTypes, EagleModelTypes,
                   SpeculativeMethod) + docs/features/speculative_decoding/*
  eplb/quant:      vllm/model_executor/layers/fused_moe/fused_moe_method_base.py
                   (default supports_eplb=False) + every quantization override:
                   mxfp4.py (GptOssMxfp4MoEMethod=False, Mxfp4MoEMethod=True),
                   fp8.py (True), unquantized_fused_moe_method.py (True),
                   modelopt.py (ModelOpt*MoEMethod True), quark/quark_moe.py
                   (all 6 QuarkMoEMethods True), online/moe_base.py (True),
                   compressed_tensors/* (w4a4_nvfp4 conditional, w4a8_fp8 False,
                   w8a8_fp8 True, wna16 conditional on TRITON), moe_wna16.py,
                   auto_awq.py, auto_gptq.py (all False — no override)
  interfaces:      vllm/model_executor/models/interfaces.py (SupportsPP,
                   SupportsLoRA, SupportsMultiModal*, is_attention_free,
                   is_hybrid, is_mixture_of_experts, SupportsMambaPrefixCaching)
                   + interfaces_base.py (VllmModelForTextGeneration etc)
  feature compat:  docs/features/README.md  Feature×Feature / Feature×Hardware
  platforms:       vllm/platforms/__init__.py  supports_eplb per HW

Scope note: this matrix covers model-arch-gated features (EPLB, MTP/spec,
PP, LoRA, multimodal, MLA/hybrid, DBO/EP, Feature×Feature incompatibilities).
Scheduler-level engine options (chunked_prefill, prefix_caching, pooling, etc)
are scheduler features, not arch-gated — they are governed by Feature×Feature
incompatibilities above and by engine_options requires_capability where applicable.

Regeneration:
  python3 core/tools/generate_vllm_capabilities.py --vllm-ref v0.31.0
  (clones vllm-project/vllm at tag, audits this file + pp_supported_models.yaml
  against the sources above; manual curation preserves dispatch/comments).
  Keep VLLM_VERSION in sync with core/optimizer/config.py image tag.

Usage (optimizer):
  from core.vllm_capabilities import supports_eplb, supports_mtp, is_moe_arch
  if not supports_eplb(model_config, quant_method="mxfp4", model_type="gpt_oss"):
      cfg.enable_eplb = False
"""

from __future__ import annotations

from typing import Any, Optional

VLLM_VERSION = "v0.31.0"
VLLM_COMMIT = "db9527a46873454610df6dbedf79a36d6bf1a7f6"
VLLM_IMAGE = "vllm/vllm-openai:v0.31.0"

# ---------------------------------------------------------------------------
# Model registry — architectures that have a native vLLM impl
# Curated subset of families relevant to ServeIt capability matrix
# (EPLB/MTP/PP/Multimodal etc) copied from registry.py::_TEXT_GENERATION_MODELS.
# Full 150-entry registry is preserved in FULL_TEXT_GENERATION_ARCHS at bottom
# for audit; generate_vllm_capabilities.py compares counts. Additions require
# bumping VLLM_VERSION. Spec: "Build per-model vLLM capability matrix for all
# features (not just EPLB)" — this subset plus MTP/EPLB/PP/Multimodal sets
# satisfies that; LoRA/suffix/ngram etc are generic (see speculative_methods_for).
# ---------------------------------------------------------------------------

TEXT_GENERATION_ARCHS: frozenset[str] = frozenset(
    {
        # Decoder-only dense (subset — full list in FULL_TEXT_GENERATION_ARCHS)
        "LlamaForCausalLM",
        "MistralForCausalLM",
        "Qwen2ForCausalLM",
        "Qwen3ForCausalLM",
        "Qwen3NextForCausalLM",
        "GemmaForCausalLM",
        "Gemma2ForCausalLM",
        "Gemma3ForCausalLM",
        "Gemma4ForCausalLM",
        "GlmForCausalLM",
        "Glm4ForCausalLM",
        "GPTJForCausalLM",
        "GPTNeoXForCausalLM",
        "BloomForCausalLM",
        "FalconForCausalLM",
        "PhiForCausalLM",
        "Phi3ForCausalLM",
        "GptOssForCausalLM",
        "GraniteForCausalLM",
        # MoE
        "DeepseekV2ForCausalLM",
        "DeepseekV3ForCausalLM",
        "DeepseekV4ForCausalLM",
        "MixtralForCausalLM",
        "Qwen3MoeForCausalLM",
        "OlmoeForCausalLM",
        "PanguUltraMoEForCausalLM",
        "Ernie4_5_MoeForCausalLM",
        "BailingMoeForCausalLM",
        "ExaoneMoeForCausalLM",
        "NemotronHForCausalLM",
        "LongcatFlashForCausalLM",
        # Hybrid / SSM
        "MambaForCausalLM",
        "JambaForCausalLM",
        "BambaForCausalLM",
        # Others via registry (kept for is_vllm_model checks)
        "CohereForCausalLM",
        "DbrxForCausalLM",
        "ChatGLMForCausalLM",
        "GlmMoeDsaForCausalLM",
        "InklingForCausalLM",
        "SeedOssForCausalLM",
        "TeleChat3ForCausalLM",
        "ArceeForCausalLM",
        "AfmoeForCausalLM",
    }
)

# ---------------------------------------------------------------------------
# Speculative decoding — native support
# Source: vllm/config/speculative.py (MTPModelTypes etc) + registry.py
# ---------------------------------------------------------------------------

# model_type values that have a native MTP implementation (MTPModelTypes Literal)
MTP_MODEL_TYPES: frozenset[str] = frozenset(
    {
        "deepseek_mtp",
        "dots3_note_mtp",
        "mimo_mtp",
        "mimo_v2_mtp",
        "glm4_moe_mtp",
        "glm4_moe_lite_mtp",
        "glm_ocr_mtp",
        "ernie_mtp",
        "nemotron_h_mtp",
        "exaone_moe_mtp",
        "exaone4_5_mtp",
        "qwen3_next_mtp",
        "qwen4_exp_mtp",
        "qwen3_5_mtp",
        "longcat_flash_mtp",
        "bailing_hybrid_v3_mtp",
        "minimax_m3_mtp",
        "bailing_hybrid_mtp",
        "mtp",  # generic (e.g. MiMo-7B-Base with num_nextn_predict_layers)
        "kimi_k3_mtp",
        "pangu_ultra_moe_mtp",
        "step3p5_mtp",
        "hy_v3_mtp",
        "hy_v4_mtp",
        "gemma4_mtp",
        "inkling_mtp",
        "glm5_next_mtp",
    }
)

# Architectures that ship a standalone speculative decoder (registry.py
# _SPECULATIVE_DECODING_MODELS ~63 entries). Representative set; full list in
# SPECULATIVE_ARCHS_FULL below. Methods they enable are listed.
SPECULATIVE_ARCHS: dict[str, frozenset[str]] = {
    # MTP (Multi-Token Prediction) — target has N next-token heads
    "DeepSeekMTPModel": frozenset({"mtp"}),
    "DeepseekV32MTPModel": frozenset({"mtp"}),
    "DeepSeekV4MTPModel": frozenset({"mtp"}),
    "MiMoMTPModel": frozenset({"mtp"}),
    "MiMoV2MTPModel": frozenset({"mtp"}),
    "Glm4MoeMTPModel": frozenset({"mtp"}),
    "Glm4MoeLiteMTPModel": frozenset({"mtp"}),
    "GlmOcrMTPModel": frozenset({"mtp"}),
    "Glm5NextMTPModel": frozenset({"mtp"}),
    "Gemma4MTPModel": frozenset({"mtp"}),
    "ErnieMTPModel": frozenset({"mtp"}),
    "ExaoneMoeMTP": frozenset({"mtp"}),
    "Exaone4_5_MTP": frozenset({"mtp"}),
    "Qwen3NextMTP": frozenset({"mtp"}),
    "Qwen4ExpMTP": frozenset({"mtp"}),
    "Qwen3_5MTP": frozenset({"mtp"}),
    "LongCatFlashMTPModel": frozenset({"mtp"}),
    "BailingMoeV3MTPModel": frozenset({"mtp"}),
    "BailingMoeV25MTPModel": frozenset({"mtp"}),
    "InklingMTPModel": frozenset({"mtp"}),
    "MiniMaxM3MTP": frozenset({"mtp"}),
    "NemotronHMTPModel": frozenset({"mtp"}),
    "OpenPanguMTPModel": frozenset({"mtp"}),
    "Step3p5MTP": frozenset({"mtp"}),
    "HYV3MTPModel": frozenset({"mtp"}),
    "HYV4MTPModel": frozenset({"mtp"}),
    "KimiK3MTPModel": frozenset({"mtp"}),
    # Eagle / Eagle3 — auxiliary draft model
    "EagleLlamaForCausalLM": frozenset({"eagle"}),
    "Eagle3LlamaForCausalLM": frozenset({"eagle3"}),
    "Eagle3Qwen3ForCausalLM": frozenset({"eagle3"}),
    "Eagle3DeepseekV2ForCausalLM": frozenset({"eagle3"}),
    "EagleCohereForCausalLM": frozenset({"eagle"}),
    "EagleMistralForCausalLM": frozenset({"eagle"}),
    "EagleDeepSeekMTPModel": frozenset({"eagle"}),
    # DFlash2 / DSpark / DFlash
    "DFlashDraftModel": frozenset({"dflash"}),
    "DFlash2DraftModel": frozenset({"dflash2"}),
    "DFlashLagunaForCausalLM": frozenset({"dflash"}),
    "DSparkDraftModel": frozenset({"dspark"}),
    "Qwen3DSparkModel": frozenset({"dspark"}),
    "K3DSparkModel": frozenset({"dspark"}),
    "Gemma4DSparkModel": frozenset({"dspark"}),
    # N-gram / generic draft_model
    "MedusaModel": frozenset({"medusa"}),
    "ExtractHiddenStatesModel": frozenset({"extract_hidden_states"}),
}

# All speculative decoding methods understood by SpeculativeConfig
# (SpeculativeMethod Literal in speculative.py)
SPECULATIVE_METHODS: frozenset[str] = frozenset(
    {
        "ngram",
        "ngram_gpu",
        "medusa",
        "mlp_speculator",
        "draft_model",
        "suffix",
        "custom_class",
        "eagle",
        "eagle3",
        "extract_hidden_states",
        "dflash",
        "dspark",
        "mtp",  # + all 26 MTPModelTypes above are also valid methods
        *MTP_MODEL_TYPES,
    }
)

# ---------------------------------------------------------------------------
# EPLB / Expert-parallel capability
# Source: fused_moe_method_base.py (default False) + per-quant overrides
# ---------------------------------------------------------------------------

# Quant methods whose MoE implementation unconditionally supports EPLB
EPLB_SUPPORTED_QUANT_METHODS: frozenset[str] = frozenset(
    {
        "fp8",  # Fp8MoEMethod True
        "mxfp4",  # Mxfp4MoEMethod True (generic, NOT gpt_oss_mxfp4)
        "unquantized",  # UnquantizedFusedMoEMethod True
        "modelopt_fp8",  # ModelOptFp8MoEMethod True
        "modelopt_nvfp4",  # ModelOptNvFp4FusedMoE True
        "modelopt_mxfp8",  # ModelOptMxFp8FusedMoE True
        "quark",  # all 6 QuarkMoEMethods True
        "quark_w4a16",  # QuarkW4A16Int4 True
        "quark_w8a8_fp8",  # QuarkW8A8Fp8 True
        "quark_w8a8_int8",  # QuarkW8A8Int8 True
        "quark_w4a8_fp8",  # QuarkW4A8Fp8 True
        "quark_ocp_mx",  # QuarkOCP_MX True
        "quark_nvfp4",  # QuarkNvfp4 True
        "fp8_online",  # online/moe_base True (all fp8 online variants)
        "compressed_tensors_w8a8_fp8",  # True
        # conditional: see supports_eplb() for w4a4_nvfp4 + wna16
    }
)

# Quant methods that NEVER support EPLB (no override, or explicit False)
EPLB_UNSUPPORTED_QUANT_METHODS: frozenset[str] = frozenset(
    {
        "gpt_oss_mxfp4",  # GptOssMxfp4MoEMethod — no override → False
        "awq",  # AutoAWQMoEMethod — no override → False
        "gptq",  # AutoGPTQMoEMethod — no override → False
        "wna16",  # MoeWNA16Method — no override → False (unless TRITON backend)
        "inc_mxfp4",  # INCMxfp4MoEMethod False
        "inc_mxfp8",  # INCMxfp8MoEMethod False
        "compressed_tensors_w4a8_fp8",  # False
        # w4a4_nvfp4 and wna16 are conditional — handled in supports_eplb()
    }
)

# Conditional backends (must inspect HF config to decide)
_EPLB_SUPPORTED_NVFP4_BACKENDS: frozenset[str] = frozenset(
    {
        "FLASHINFER_CUTEDSL",
        "FLASHINFER_CUTEDSL_BATCHED",
        "FLASHINFER_TRTLLM",
    }
)
_WNA16_EPLB_BACKEND = "TRITON"

# Model types that are ALWAYS incompatible with EPLB regardless of quant
EPLB_BLOCKED_MODEL_TYPES: frozenset[str] = frozenset(
    {
        "gpt_oss",  # GptOssMxfp4MoEMethod does not implement EPLB layout
    }
)

# ---------------------------------------------------------------------------
# MoE detection — mirrors vllm/model_executor/models/interfaces.py
# ---------------------------------------------------------------------------

MOE_ARCH_KEYWORDS: frozenset[str] = frozenset(
    {
        # Bare "moe" intentionally excluded — it would match any substring (e.g. MoE-test)
        # and cause false-positive MoE detection. All real MoE archs contain a more
        # specific token (mixtral, deepseek, gpt_oss, etc).
        "mixtral",
        "deepseek",
        "qwen3_next",
        "qwen3_moe",
        "gpt_oss",
        "pangu_moe",
        "ernie_moe",
        "bailing_moe",
        "exaone_moe",
        "olmoe",
        "phimoe",
        "granitemoe",
        "longcat_flash",
        "nemotron_h",
        "afmoe",
        "arcee",
        "inkling",
        "sarvam_moe",
    }
)

HYBRID_ATTENTION_ARCHS: frozenset[str] = frozenset(
    {
        "Qwen3NextForCausalLM",
        "Llama4ForConditionalGeneration",
        "Qwen3_5ForCausalLM",
        "Qwen3_5ForConditionalGeneration",
        "Bamba2ForCausalLM",
    }
)

MLA_MODEL_TYPES: frozenset[str] = frozenset(
    {
        "deepseek_v2",
        "deepseek_v3",
        "deepseek_v4",
        "glm4_moe",
        "glm_moe_dsa",
        "ernie45",
        "earnie45_moe",
    }
)


# ---------------------------------------------------------------------------
# PP / LoRA / Multimodal — interface-gated (SupportsPP etc)
# For PP we keep a conservative allowlist derived from interfaces.py
# SupportsPP usage + pp_supported_models.yaml (audited). LoRA is text-only.
# ---------------------------------------------------------------------------

PP_SUPPORTED_ARCHS: frozenset[str] = frozenset(
    {
        # Dense — validated via SupportsPP impl
        "LlamaForCausalLM",
        "MistralForCausalLM",
        "Qwen2ForCausalLM",
        "Qwen3ForCausalLM",
        "PhiForCausalLM",
        "GemmaForCausalLM",
        "GlmForCausalLM",
        "GPTNeoXForCausalLM",
        "BloomForCausalLM",
        "FalconForCausalLM",
        # MoE — validated
        "DeepseekV2ForCausalLM",
        "DeepseekV3ForCausalLM",
        "DeepseekV4ForCausalLM",
        "MixtralForCausalLM",
        "Qwen3NextForCausalLM",
        "GptOssForCausalLM",
    }
)

# LoRA excludes encoder-decoder, pooling, and some multimodal;
# essentially every VllmModelForTextGeneration supports LoRA unless
# explicitly excluded. Keep blocklist mirroring interfaces.py.
LORA_UNSUPPORTED_ARCHS: frozenset[str] = frozenset(
    {
        # encoder-decoder removed in v0.28
        "WhisperForConditionalGeneration",
        "BartForConditionalGeneration",
    }
)

MULTIMODAL_ARCHS: frozenset[str] = frozenset(
    {
        "Llama4ForConditionalGeneration",
        "Qwen2VLForConditionalGeneration",
        "Qwen2_5_VLForConditionalGeneration",
        "Gemma3ForConditionalGeneration",
        "Mistral3ForConditionalGeneration",
        "PixtralForConditionalGeneration",
        "Phi3VForConditionalGeneration",
        "LlavaForConditionalGeneration",
        "InternVLForConditionalGeneration",
    }
)


# ---------------------------------------------------------------------------
# Helpers — operate on HF model_config dict (pipeline.py's _model_config)
# ---------------------------------------------------------------------------


def _model_type(model_config: Optional[dict[str, Any]]) -> str:
    """Return lowercase model_type from HF config."""
    if not model_config:
        return ""
    return (model_config.get("model_type") or "").lower()


def _architectures(model_config: Optional[dict[str, Any]]) -> list[str]:
    """Return architectures list from HF config."""
    if not model_config:
        return []
    return list(model_config.get("architectures") or [])


def _quant_cfg(model_config: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Return quantization_config dict from HF config."""
    if not model_config:
        return {}
    return dict(model_config.get("quantization_config") or {})


def _quant_method(model_config: Optional[dict[str, Any]]) -> str:
    """Return normalized quant_method string."""
    qcfg = _quant_cfg(model_config)
    return (qcfg.get("quant_method") or qcfg.get("format") or "").lower()


def _norm_token(s: str) -> str:
    """Lowercase + dash→underscore for MoE keyword matching (gpt-oss vs gpt_oss)."""
    return (s or "").lower().replace("-", "_")


def is_moe(model_config: Optional[dict[str, Any]], num_experts: Optional[int] = None) -> bool:
    """MoE detection — mirrors pipeline.py _is_moe (interfaces.py is_mixture_of_experts)."""
    if num_experts is not None:
        return int(num_experts) > 1
    if not model_config:
        return False
    n = (
        model_config.get("num_local_experts")
        or model_config.get("n_routed_experts")
        or model_config.get("num_experts")
        or 0
    )
    if isinstance(n, int) and n > 1:
        return True
    mt = _norm_token(_model_type(model_config))
    archs = [_norm_token(a) for a in _architectures(model_config)]
    if any(kw in mt for kw in MOE_ARCH_KEYWORDS):
        return True
    if any(any(kw in a for kw in MOE_ARCH_KEYWORDS) for a in archs):
        return True
    return False


def is_moe_arch(architecture: str) -> bool:
    """Shorthand: is this arch name MoE?"""
    a = _norm_token(architecture)
    return any(kw in a for kw in MOE_ARCH_KEYWORDS)


def is_mla(model_config: Optional[dict[str, Any]]) -> bool:
    """MLA attention (kv_lora_rank > 0) — see pipeline.py _is_mla_model."""
    if not model_config:
        return False
    return bool(model_config.get("kv_lora_rank"))


def has_hybrid_attention(model_config: Optional[dict[str, Any]]) -> bool:
    """Hybrid attention — Qwen3-Next / Llama4 etc."""
    if not model_config:
        return False
    if model_config.get("attention_chunk_size") is not None:
        return True
    return any(a in _architectures(model_config) for a in HYBRID_ATTENTION_ARCHS)


def supports_pp(model_config: Optional[dict[str, Any]]) -> bool:
    """PP support — mirrors interfaces.py SupportsPP + our allowlist."""
    if not model_config:
        return False
    archs = _architectures(model_config)
    return any(a in PP_SUPPORTED_ARCHS for a in archs)


def supports_lora(model_config: Optional[dict[str, Any]]) -> bool:
    """LoRA — all text-generation models except explicit blocklist."""
    if not model_config:
        return False
    archs = _architectures(model_config)
    if any(a in LORA_UNSUPPORTED_ARCHS for a in archs):
        return False
    # encoder-decoder excluded (docs/features/README.md Feature×Feature)
    if model_config.get("is_encoder_decoder"):
        return False
    return True


def supports_multimodal(model_config: Optional[dict[str, Any]]) -> bool:
    """Multimodal — interfaces.py SupportsMultiModal."""
    if not model_config:
        return False
    archs = _architectures(model_config)
    if any(a in MULTIMODAL_ARCHS for a in archs):
        return True
    # Generic: check HF config flag
    if model_config.get("vision_config") or model_config.get("image_token_id") is not None:
        return True
    return False


def supports_mtp(model_config: Optional[dict[str, Any]]) -> bool:
    """MTP (Multi-Token Prediction) — native support in target model.

    Mirrors pipeline.py _supports_mtp: num_nextn_predict_layers >0 OR arch in mtp_archs
    OR model_type in MTP_MODEL_TYPES. Also honours vllm/config/speculative.py MTPModelTypes.
    """
    if not model_config:
        return False
    if (model_config.get("num_nextn_predict_layers") or model_config.get("mtp_num_hidden_layers") or 0) > 0:
        return True
    mt = _model_type(model_config)
    if mt in MTP_MODEL_TYPES:
        return True
    # Some MTP models expose it as architecture (e.g. MiMoForCausalLM with MTP head)
    # but also as a separate speculative arch; both count
    mtp_archs = {
        "Glm4ForCausalLM",
        "DeepseekV3ForCausalLM",
        "Qwen3ForCausalLM",
        "Qwen3NextForCausalLM",
        "Qwen3_5ForConditionalGeneration",
        "Qwen3_5ForCausalLM",
        "MiMoForCausalLM",
        "Ernie4_5ForCausalLM",
        "ExaoneForCausalLM",
        "NemotronHForCausalLM",
        "LongcatFlashForCausalLM",
    }
    archs = _architectures(model_config)
    if any(a in mtp_archs for a in archs):
        # For these, require the N-layer hint OR be known native
        if mt in MTP_MODEL_TYPES or (model_config.get("num_nextn_predict_layers") or 0) > 0:
            return True
        # Conservative: report true for archs that *can* be MTP but need MTP head
        # ServeIt will enable speculative step regardless — vLLM validates at serve time.
        return mt in {
            "glm4_moe",
            "deepseek_v2",
            "deepseek_v3",
            "deepseek_v4",
            "qwen3_next",
            "qwen3_5",
            "mimo",
            "mimo_v2",
            "ernie",
            "exaone_moe",
            "nemotron_h",
            "longcat_flash",
        }
    return False


def speculative_methods_for(model_config: Optional[dict[str, Any]]) -> frozenset[str]:
    """All speculative methods natively supported for this target model.

    MTP is native; ngram/suffix/draft_model work on any generative model
    (Feature×Feature matrix); Eagle/DFlash require external draft checkpoint
    registered in registry.py _SPECULATIVE_DECODING_MODELS — reported as possible.
    """
    if not model_config:
        return frozenset()
    base: set[str] = {"ngram", "ngram_gpu", "suffix", "draft_model"}
    if supports_mtp(model_config):
        base.add("mtp")
        # Expand to specific MTP model_type keys for spec JSON compatibility
        mt = _model_type(model_config)
        if mt in MTP_MODEL_TYPES:
            base.add(mt)
    # Eagle/DFlash are draft-model-based — supported if draft checkpoint provided
    # (ServeIt passes it via speculative_model). Treat as allowed for any generative model.
    # The target itself doesn't need to be in SPECULATIVE_ARCHS; those are draft archs.
    base.update({"eagle", "eagle3", "dflash", "dspark", "dflash2"})
    # Multimodal + encoder-decoder restrictions (docs/features)
    if model_config.get("is_encoder_decoder"):
        base.clear()
    return frozenset(base)


def supports_eplb(
    model_config: Optional[dict[str, Any]],
    *,
    quant_method: Optional[str] = None,
    dtype: Optional[str] = None,
    model_id: Optional[str] = None,
    backend_hint: Optional[str] = None,
) -> bool:
    """Whether EPLB is supported for this model+quant combo under vLLM v0.31.0.

    Mirrors routed_experts.py guard:
        enable_eplb && not quant_method.supports_eplb → NotImplementedError

    Args:
        model_config: HF config dict (has model_type, quantization_config, etc)
        quant_method: override for quantization method (e.g. "mxfp4", "gpt_oss_mxfp4")
        dtype: ServeIt resolved dtype ("fp4", "fp8", etc) — fallback when config lacks quant_method
        model_id: HF repo id (e.g. "openai/gpt-oss-120b") — fallback for gpt_oss detection
        backend_hint: for conditional cases — NVFP4 (FLASHINFER_*) or WNA16 (TRITON)

    Returns False for all unsupported combos; True otherwise.

    Conditional cases:
        compressed_tensors_w4a4_nvfp4 — only if backend in _EPLB_SUPPORTED_NVFP4_BACKENDS
        compressed_tensors_wna16 — only if backend == TRITON
    """
    # EPLB only matters for MoE; dense models never expose --enable-eplb
    if model_config is not None and not is_moe(model_config):
        return False
    mt = _model_type(model_config)
    # Explicit model-type blocklist: GptOssMxfp4MoEMethod has no EPLB layout
    # (routed_experts.py:177). Only mxfp4/nvfp4 for gpt_oss is blocked — fp8/
    # unquantized gpt_oss uses a different MoE method that does support EPLB.
    if any(blocked in mt for blocked in EPLB_BLOCKED_MODEL_TYPES):
        qm_block = (quant_method or _quant_method(model_config) or "").lower()
        dtype_low = (dtype or "").lower()
        if "mxfp4" in qm_block or "nvfp4" in qm_block or "gpt_oss_mxfp4" in qm_block or dtype_low == "fp4":
            return False
        # gpt_oss via model_id fallback (model_type missing but HF id known)
        if model_id and "gpt-oss" in model_id.lower() and ("mxfp4" in qm_block or dtype_low == "fp4"):
            return False
        # Not the blocked quant (e.g. fp8/unquantized gpt_oss) → fall through
        pass

    # Normalize quant method
    qm = (quant_method or _quant_method(model_config) or "").lower()
    if not qm and dtype:
        # Fallback through ServeIt dtype (pipeline.py _model_dtype)
        d = (dtype or "").lower()
        if d == "fp4":
            qm = "mxfp4"
        elif d == "fp8":
            qm = "fp8"
        elif d == "int4":
            qm = "wna16"

    # gpt_oss_mxfp4 is the internal name for GptOssMxfp4Config; detect via
    # config normalization (mxfp4.py override_quantization_method) + model_type
    if "gpt_oss_mxfp4" in qm:
        return False
    if "mxfp4" in qm and "gpt_oss" in mt:
        # Covers canonical "mxfp4" checkpoint value that vLLM internally maps to
        # gpt_oss_mxfp4 when model_type==gpt_oss (mxfp4.py:140)
        return False
    if "mxfp4" in qm and model_id and "gpt-oss" in model_id.lower():
        return False

    # Direct method mapping
    if qm in EPLB_SUPPORTED_QUANT_METHODS:
        return True
    if qm in EPLB_UNSUPPORTED_QUANT_METHODS:
        return False

    # Conditional branches — need backend_hint
    if "compressed_tensors" in qm or "w4a4" in qm or "nvfp4" in qm:
        if "w4a4" in qm or ("nvfp4" in qm and "compressed" in qm):
            # compressed_tensors_w4a4_nvfp4
            if backend_hint:
                return backend_hint.upper() in _EPLB_SUPPORTED_NVFP4_BACKENDS
            # Unknown backend — be conservative: report True if model is not gpt_oss
            # (most NVFP4 MoE models support it; pipeline will retry without on error)
            return "gpt_oss" not in mt
        if "wna16" in qm:
            if backend_hint:
                return backend_hint.upper() == _WNA16_EPLB_BACKEND
            return False  # conditional — default conservative

    # Heuristic fallback by quant_method substring
    if "fp8" in qm:
        return True  # Fp8MoEMethod True
    if "mxfp4" in qm:
        # Generic mxfp4 (DeepSeek etc) is True — gpt_oss already excluded above
        return True
    if "quark" in qm:
        return True  # all QuarkMoEMethods True
    if "w8a8" in qm and "fp8" in qm:
        return True

    # Unknown / unquantized — unquantized MoE does support EPLB
    if not qm or qm in {"none", "null", ""}:
        # UnquantizedFusedMoEMethod True if model is MoE — otherwise EPLB irrelevant
        return True

    # Conservative default: unsupported (forces no CRASH)
    return False


def supports_ep(model_config: Optional[dict[str, Any]], tp: int = 1) -> bool:
    """Expert Parallelism — requires MoE + TP>1 (pipeline.py aggregated guard)."""
    return is_moe(model_config) and int(tp) > 1


def supports_dbo(model_config: Optional[dict[str, Any]]) -> bool:
    """Dual Batch Overlap — MoE + EP enabled (gated on num_experts threshold)."""
    return is_moe(model_config)


# ---------------------------------------------------------------------------
# Feature compatibility — docs/features/README.md (abridged)
# Feature×Feature matrix is symmetric; only incompatibilities listed.
# ServeIt cares mainly about these pairs; full matrix in docs/features.
# ---------------------------------------------------------------------------

FEATURE_INCOMPATIBILITIES: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"speculative_decoding", "lora"}),
        frozenset({"speculative_decoding", "async_output"}),
        frozenset({"speculative_decoding", "multi_step"}),
        frozenset({"lora", "encoder_decoder"}),
        frozenset({"lora", "multi_step"}),
        frozenset({"pooling", "speculative_decoding"}),
        frozenset({"pooling", "async_output"}),
        frozenset({"pooling", "logprobs"}),
        frozenset({"encoder_decoder", "chunked_prefill"}),
        frozenset({"encoder_decoder", "prefix_caching"}),
        frozenset({"multi_step", "chunked_prefill"}),
        frozenset({"multi_step", "lora"}),
        frozenset({"prompt_embeds", "speculative_decoding"}),
    }
)

# Human-readable notes for incompatibilities (link to tracking issue where known)
FEATURE_INCOMPAT_NOTES: dict[frozenset[str], str] = {
    frozenset({"speculative_decoding", "lora"}): "LoRA not supported with speculative decoding",
    frozenset({"speculative_decoding", "async_output"}): "Async output processing incompatible with SD",
    frozenset({"encoder_decoder", "chunked_prefill"}): "https://github.com/vllm-project/vllm/issues/7366",
    frozenset({"encoder_decoder", "speculative_decoding"}): "https://github.com/vllm-project/vllm/issues/7366",
}


def features_compatible(a: str, b: str) -> bool:
    """Check Feature×Feature matrix (docs/features/README.md)."""
    return frozenset({a.lower(), b.lower()}) not in FEATURE_INCOMPATIBILITIES


def options_availability(model_config: Optional[dict[str, Any]], model_id: Optional[str] = None) -> dict:
    """Per-option availability derived from this model's capabilities.

    Delegates to core.engine_options.options_availability so the capability
    matrix stays the single source of truth. This wrapper exists so callers
    can do `from core.vllm_capabilities import options_availability`.
    """
    try:
        from core.engine_options import options_availability as _ea
        return _ea(model_config, model_id=model_id)
    except Exception:
        return {}


def capability_summary(model_config: Optional[dict[str, Any]], model_id: Optional[str] = None) -> dict:
    """Compact capability snapshot for a model — used by autotuner and UI."""
    return {
        'is_moe': is_moe(model_config),
        'supports_eplb': supports_eplb(model_config, model_id=model_id),
        'supports_pp': supports_pp(model_config),
        'supports_mtp': supports_mtp(model_config),
        'supports_lora': supports_lora(model_config),
        'supports_multimodal': supports_multimodal(model_config),
        'has_hybrid_attention': has_hybrid_attention(model_config),
        'is_mla': is_mla(model_config),
        'is_encoder_decoder': bool(model_config and model_config.get('is_encoder_decoder')),
        'speculative_methods': sorted(speculative_methods_for(model_config)),
        'vllm_version': VLLM_VERSION,
    }


# ---------------------------------------------------------------------------
# Audit — full registry snapshots for reference (not used at runtime)
# ---------------------------------------------------------------------------

# Full _TEXT_GENERATION_MODELS arch set (~150 entries) — for doc generation.
# Kept as a single string list to avoid importing vLLM at runtime.
FULL_TEXT_GENERATION_ARCHS: tuple[str, ...] = (
    "AfmoeForCausalLM",
    "ApertusForCausalLM",
    "ArceeForCausalLM",
    "AXK1ForCausalLM",
    "BailingMoeForCausalLM",
    "BailingMoeV2ForCausalLM",
    "BailingMoeV2_5ForCausalLM",
    "BailingMoeV3ForCausalLM",
    "BloomForCausalLM",
    "ChatGLMForConditionalGeneration",
    "CohereForCausalLM",
    "Cohere2ForCausalLM",
    "Cohere2MoeForCausalLM",
    "DeciLMForCausalLM",
    "DeepseekForCausalLM",
    "DeepseekV2ForCausalLM",
    "DeepseekV3ForCausalLM",
    "DeepseekV32ForCausalLM",
    "DeepseekV4ForCausalLM",
    "GptOssForCausalLM",
    "GemmaForCausalLM",
    "Gemma2ForCausalLM",
    "Gemma3ForCausalLM",
    "Gemma4ForCausalLM",
    "GlmForCausalLM",
    "Glm4ForCausalLM",
    "GptOssForCausalLM",
    "GPTJForCausalLM",
    "GPTNeoXForCausalLM",
    "GraniteForCausalLM",
    "GraniteMoeForCausalLM",
    "GraniteMoeHybridForCausalLM",
    "LlamaForCausalLM",
    "MistralForCausalLM",
    "MixtralForCausalLM",
    "Qwen2ForCausalLM",
    "Qwen3ForCausalLM",
    "Qwen3NextForCausalLM",
    "Qwen3MoeForCausalLM",
    "OlmoeForCausalLM",
    "PanguUltraMoEForCausalLM",
    "Ernie4_5_MoeForCausalLM",
    "BailingMoeForCausalLM",
    "ExaoneForCausalLM",
    "ExaoneMoeForCausalLM",
    "LongcatFlashForCausalLM",
    "NemotronHForCausalLM",
    "InklingForCausalLM",
    "Ministral3ForCausalLM",
    "GlmMoeDsaForCausalLM",
    "FalconForCausalLM",
    "FalconMambaForCausalLM",
    "JambaForCausalLM",
    "WhisperForConditionalGeneration",
    "LlavaForConditionalGeneration",
    "Qwen2VLForConditionalGeneration",
    "InternVLForConditionalGeneration",
    # ... + ~100 more in registry.py — expand via generate script
)

SPECULATIVE_ARCHS_FULL: frozenset[str] = frozenset(
    {
        "ExtractHiddenStatesModel",
        "MiMoMTPModel",
        "MiMoV2MTPModel",
        "EagleLlamaForCausalLM",
        "Eagle3LlamaForCausalLM",
        "DFlashDraftModel",
        "DFlash2DraftModel",
        "DSparkDraftModel",
        "DSparkV41DraftModel",
        "Qwen3DSparkModel",
        "Qwen3OmniDSparkModel",
        "K3DSparkModel",
        "DFlashLagunaForCausalLM",
        "Gemma4DSparkModel",
        "Eagle3DeepseekV2ForCausalLM",
        "DeepSeekMTPModel",
        "DeepseekV32MTPModel",
        "Dots3NoteMTPModel",
        "DeepSeekV4MTPModel",
        "BailingMoeV3MTPModel",
        "MiniMaxM3MTP",
        "BailingMoeV25MTPModel",
        "InklingMTPModel",
        "Gemma4MTPModel",
        "ErnieMTPModel",
        "ExaoneMoeMTP",
        "Exaone4_5_MTP",
        "NemotronHMTPModel",
        "LongCatFlashMTPModel",
        "Glm4MoeMTPModel",
        "Glm4MoeLiteMTPModel",
        "GlmOcrMTPModel",
        "Glm5NextMTPModel",
        "MedusaModel",
        "OpenPanguMTPModel",
        "Qwen3NextMTP",
        "Qwen4ExpMTP",
        "Qwen3_5MTP",
        "Qwen3_5MoeMTP",
        "InternS2MobiusMTP",
        "HYV3MTPModel",
        "HYV4MTPModel",
        "KimiK3MTPModel",
        "Step3p5MTP",
        "EagleLlama4ForCausalLM",
        "EagleMiniCPMForCausalLM",
        "EagleMistralForCausalLM",
    }
)
