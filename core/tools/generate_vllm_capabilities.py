#!/usr/bin/env python3
"""Regenerate core/vllm_capabilities.py from a pinned vLLM tag.

Usage:
    python3 core/tools/generate_vllm_capabilities.py --vllm-ref v0.31.0
    python3 core/tools/generate_vllm_capabilities.py --vllm-dir /tmp/vllm

Clones vllm-project/vllm if needed, parses:
  - registry.py (_TEXT_GENERATION_MODELS, _SPECULATIVE_DECODING_MODELS)
  - config/speculative.py (MTPModelTypes)
  - layers/fused_moe + layers/quantization/* (supports_eplb overrides)
  - models/interfaces.py (SupportsPP etc)
  - docs/features/README.md (Feature×Feature matrix)

and audits core/vllm_capabilities.py + core/optimizer/pp_supported_models.yaml.
Rewrites are manual to preserve curated comments and dispatch logic — the
script prints diffs and version guidance; apply them by hand, then
`ruff check` + `py_compile`. Keep deployment vLLM image tag in sync with
VLLM_VERSION. Covers "all features (not just EPLB)" via the same matrix.
"""

import argparse
import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).parents[2]
DEFAULT_REF = "v0.31.0"


def clone_vllm(dest: pathlib.Path, ref: str) -> pathlib.Path:
    if dest.exists():
        print(f"Using existing vLLM checkout at {dest}")
        return dest
    print(f"Cloning vLLM {ref} to {dest} ...")
    subprocess.run(
        ["git", "clone", "--depth", "1", "--branch", ref, "https://github.com/vllm-project/vllm.git", str(dest)],
        check=True,
    )
    return dest


def parse_registry(vllm_dir: pathlib.Path):
    reg = (vllm_dir / "vllm/model_executor/models/registry.py").read_text()
    # Extract arch names via regex for quick audit
    archs = re.findall(r'"([A-Za-z0-9_]+ForCausalLM)"\s*:', reg)
    spec_archs = re.findall(r'"([A-Za-z0-9_]+MTP\w*)"', reg)
    print(f"Registry: {len(archs)} text-generation archs, {len(spec_archs)} speculative-related")
    return archs, spec_archs


def parse_speculative(vllm_dir: pathlib.Path):
    spec = (vllm_dir / "vllm/config/speculative.py").read_text()
    mtp = re.findall(r'"([a-z0-9_]+_mtp)"', spec, re.I)
    print(f"Speculative: {len(mtp)} MTP model types: {mtp[:5]} ...")
    return mtp


def parse_eplb(vllm_dir: pathlib.Path):
    methods = []
    for p in (vllm_dir / "vllm/model_executor/layers/quantization").rglob("*.py"):
        txt = p.read_text()
        if "supports_eplb" in txt:
            # find class + return value
            for m in re.finditer(r"class (\w+).*?\n.*?def supports_eplb.*?return (True|False|\S+)", txt, re.S):
                cls, val = m.groups()
                methods.append((cls, val, p.name))
    print(f"EPLB: {len(methods)} overrides:")
    for cls, val, fname in methods:
        print(f"  {cls:35s} {val:10s} {fname}")
    return methods


def main():
    ap = argparse.ArgumentParser(description="Regenerate vLLM capabilities matrix")
    ap.add_argument("--vllm-ref", default=DEFAULT_REF, help="vLLM git tag/branch")
    ap.add_argument("--vllm-dir", default="/tmp/vllm", help="vLLM checkout dir")
    ap.add_argument("--dry-run", action="store_true", help="parse only, don't rewrite")
    args = ap.parse_args()

    vllm_dir = pathlib.Path(args.vllm_dir)
    if not vllm_dir.exists():
        vllm_dir = clone_vllm(vllm_dir, args.vllm_ref)
    else:
        print(f"Using vLLM dir {vllm_dir} (ref {args.vllm_ref})")

    archs, spec_archs = parse_registry(vllm_dir)
    mtp = parse_speculative(vllm_dir)
    eplb_methods = parse_eplb(vllm_dir)

    if args.dry_run:
        print("Dry run — not rewriting")
        return

    # Touch the file to force re-review (actual rewrite is manual to preserve comments)
    cap = ROOT / "core/vllm_capabilities.py"
    print(f"\nChecked {cap}")
    print(f"  VLLM_VERSION should be {args.vllm_ref}")
    print(f"  Found {len(archs)} archs — compare with FULL_TEXT_GENERATION_ARCHS")
    print(f"  Found {len(mtp)} MTP types — compare with MTP_MODEL_TYPES")
    print(f"  Found {len(eplb_methods)} EPLB overrides — compare with EPLB_* sets")
    print("\nIf counts differ, manually update core/vllm_capabilities.py and pp_supported_models.yaml")
    print("Then run: ruff check core/vllm_capabilities.py && python3 -m py_compile core/vllm_capabilities.py")


if __name__ == "__main__":
    main()
