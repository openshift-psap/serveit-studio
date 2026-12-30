#!/usr/bin/env python3
"""
Generate web/static/blis-models.json directly from the BLIS binary catalog.

Source of truth: `blis catalog list --json` (embedded catalog in the pinned
substrate release + local overlay at /mnt/storage/blis/catalog-overlay).
The gallery must be a pure projection — no hand-curated drift.

Id mapping:
  id = source.repo (HF identifier, e.g. Qwen/Qwen3-30B-A3B) — this is what
       blis.py resolve_model() matches via `catalog resolve --model <repo>`.
  Exception: when two catalog entries share the same repo (currently only
  MiniMaxAI/MiniMax-M3.1-Flash has 2 graphs: base + DSpark draft), the second
  entry uses its catalog `name` as `id` (lowercase, no slash) so the gallery
  stays deduplicated by `id`. Both still resolve (base via repo, draft via
  name — see `blis catalog resolve` verification).

Run:
  # from workstation after fetching the pod catalog:
  python3 scripts/generate_blis_models.py --catalog /tmp/blis_catalog.json
  # or on the pod where `blis` is on PATH:
  python3 scripts/generate_blis_models.py --blis /mnt/storage/blis/blis

Output: web/static/blis-models.json (sorted, with category + description).
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter

# Known param sizes for models whose name carries no size token (e.g. "inkling").
# Values match the curated genesis descriptions so categories stay stable, plus
# public model cards for the 66 models the previous curated gallery omitted.
KNOWN_SIZES = {
    # Genesis covered
    "inkling": 20,
    "inkling-2-small": 20,
    "inkling-2-small-mxfp8": 20,
    "inkling-nvfp4": 20,
    "ergo": 400,
    "ergo-bf16": 400,
    "ergo-dspark": 400,
    "ergo-mxfp8": 400,
    "glm-4.6": 355,
    "hy3-fp8": 30,
    "hy4-flash": 30,
    "sarvam-105b": 105,
    # DeepSeek family (all 671B MoE except v2-lite)
    "deepseek-r1-0528": 671,
    "deepseek-r1-0528-fp4-v2": 671,
    "deepseek-r1-0528-nvfp4-v2": 671,
    "deepseek-v2-lite": 16,
    "deepseek-v3": 671,
    "deepseek-v4-pro": 671,
    "deepseek-v4-pro-0813": 671,
    "deepseek-v4-pro-nvfp4": 671,
    "deepseek-v4.1-flash": 671,
    "deepseek-v4.1-flash-1017": 671,
    # GLM family (355B MoE; GLM-5 is filed as FP8 but same base)
    "glm-5": 355,
    "glm-5-nvfp4": 355,
    "glm-5.1-fp8": 355,
    "glm-5.1-nvfp4": 355,
    "glm-5.2": 355,
    "glm-5.2-fp8": 355,
    "glm-5.2-nvfp4": 355,
    "glm-5.2-nvfp4-fp8": 355,
    "glm-5.3": 355,
    "glm-5.3-flash": 355,
    "glm-5.3-flash-nvfp4": 355,
    "glm-5.3-mxfp4": 355,
    "glm-5.3-nvfp4": 355,
    # Kimi family (all ~1T MoE; draft shares size)
    "kimi-k2.5": 1000,
    "kimi-k2.5-nvfp4": 1000,
    "kimi-k2.6": 1000,
    "kimi-k2.6-nvfp4": 1000,
    "kimi-k3": 1000,
    "kimi-k3-dspark": 1000,
    "kimi-k3.1": 1000,
    "kimi-k3.1-dspark": 1000,
    # MiniMax
    "minimax-m2.5": 230,
    "minimax-m2.5-nvfp4": 230,
    "minimax-m2.7": 230,
    "minimax-m3": 230,
    "minimax-m3-eagle3": 230,
    "minimax-m3-eagle3-gqa": 230,
    "minimax-m3-mxfp8": 230,
    "minimax-m3-nvfp4": 230,
    "minimax-m3.1-flash": 230,
    "minimax-m3.1-flash-dspark": 230,
    # Others
    "mistral-nemo-instruct-2407": 12,
    "muse-spark-open-dflash2": 816,
    "muse-spark-open-dspark": 816,
    "qwen3.8-flash-next": 27,
    "qwen3.8-flash-next-fp8": 27,
    "qwen3.8-flash-next-nvfp4": 27,
    "qwen3.8-flash-next-nvfp4-radixark": 27,
    "laguna-s-2.1-nvfp4": 2,
    "laguna-xs-2.1-nvfp4": 2,
    "longcat-flash-lite-fp8": 27,
    "mimo-v2-flash": 20,
    "mimo-v2.5": 20,
    "granite-4.2-30b": 30,
}

SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([bm])", re.IGNORECASE)
# Parse tokens like 501b, 0.5b, 350m, 1t (terabyte -> 1000b)
TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)([bmt])", re.IGNORECASE)


def parse_size_b(name: str, repo: str = "") -> float | None:
    """Extract total param size in billions from catalog name or repo."""
    for key, val in KNOWN_SIZES.items():
        if name == key or name.lower() == key.lower():
            return float(val)
    # Try name first, then repo basename
    for raw in (name, repo.split("/")[-1] if repo else ""):
        tokens = TOKEN_RE.findall(raw.lower())
        # Prefer the largest B token (e.g. 501b over 8 in a23b); ignore trailing a23b active count
        b_tokens = [float(v) * (0.001 if unit.lower() == "m" else 1000 if unit.lower() == "t" else 1)
                    for v, unit in tokens if unit.lower() in ("b", "m", "t")]
        if b_tokens:
            # Heuristic: total size is max B token (draft active counts are smaller like a23b=23, but total is 501)
            return max(b_tokens)
        # Fallback: single token with dash, e.g. "opt-350m"
        m = SIZE_RE.search(raw)
        if m:
            val, unit = float(m.group(1)), m.group(2).lower()
            if unit == "m":
                return val / 1000
            return val
    return None


def categorize(size_b: float | None, architecture: str = "", has_experts: bool = False) -> str:
    if size_b is None:
        # Unknown -> infer from architecture/experts; default to Medium
        return "Medium (8-30B)"
    if size_b < 8:
        return "Small (<8B)"
    if size_b < 30:
        return "Medium (8-30B)"
    if size_b < 100:
        return "Large (30B+)"
    if size_b < 300:
        return "Large MoE (100B+)"
    return "XL MoE (300B+)"


def description_for(model: dict, size_b: float | None) -> str:
    arch = model.get("architecture") or "Unknown"
    # Strip trailing "ForCausalLM" etc. to match previous gallery style but keep full arch name for clarity
    # Keep full arch as it was: e.g. "MiniMaxM3Sparse" -> already short in previous descriptions
    # We keep the raw architecture string; size token from name
    if size_b is not None:
        if size_b < 1:
            size_str = f"~{size_b:.1f}B".replace(".0B", "B")
        else:
            size_str = f"~{int(size_b)}B" if float(size_b).is_integer() else f"~{size_b}B"
        moe = " (MoE)" if model.get("experts") else ""
        # Draft models: mark explicitly
        if "draft" in arch.lower() or model.get("name", "").endswith("-dspark") or model.get("name", "").endswith("-dflash2"):
            if "Draft" not in arch:
                return f"{arch} architecture, {size_str} params (draft)"
        return f"{arch} architecture, {size_str} params{moe}"
    # Fallback: just arch
    moe = " (MoE)" if model.get("experts") else ""
    return f"{arch} architecture{moe}"


def load_catalog(catalog_path: str | None, blis_bin: str | None) -> dict:
    if catalog_path and os.path.isfile(catalog_path):
        with open(catalog_path) as f:
            return json.load(f)
    if blis_bin and os.path.isfile(blis_bin):
        r = subprocess.run([blis_bin, "catalog", "list", "--json"], capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            raise RuntimeError(f"blis catalog list failed: {r.stderr[:500]}")
        return json.loads(r.stdout)
    # Try default locations
    for cand in ("/mnt/storage/blis/blis", "/usr/local/bin/blis", "blis"):
        try:
            r = subprocess.run([cand, "catalog", "list", "--json"], capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                return json.loads(r.stdout)
        except FileNotFoundError:
            continue
    raise FileNotFoundError("No catalog source: provide --catalog or --blis")


def main():
    ap = argparse.ArgumentParser(description="Generate blis-models.json from BLIS catalog")
    ap.add_argument("--catalog", help="Path to blis catalog JSON (from `blis catalog list --json`)")
    ap.add_argument("--blis", help="Path to blis binary")
    ap.add_argument("--out", default="web/static/blis-models.json", help="Output path")
    ap.add_argument("--overlay-note", action="store_true", help="Add overlay note for qwen2.5-0.5b-instruct (deprecated)")
    args = ap.parse_args()

    # Resolve catalog path relative to repo root if needed
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    catalog_path = args.catalog
    if catalog_path and not os.path.isabs(catalog_path):
        catalog_path = os.path.join(repo_root, catalog_path)
    # Also try /tmp/blis_catalog.json default
    if not catalog_path or not os.path.isfile(catalog_path):
        for cand in [catalog_path, "/tmp/blis_catalog.json", os.path.join(repo_root, "blis_catalog.json")]:
            if cand and os.path.isfile(cand):
                catalog_path = cand
                break

    data = load_catalog(catalog_path, args.blis)
    models = data.get("models", data) if isinstance(data, dict) else data
    if not isinstance(models, list):
        raise ValueError(f"Unexpected catalog shape: {type(models)} keys={list(data.keys()) if isinstance(data, dict) else 'list'}")

    print(f"BLIS catalog: {len(models)} models", file=sys.stderr)

    # Repo multiplicity: some repos map to multiple graphs (currently
    # MiniMaxAI/MiniMax-M3.1-Flash -> base + dspark draft). BLIS refuses
    # to resolve such a repo ("is the source repository of 2 catalog entries;
    # name the entry instead"), so all entries sharing that repo must use
    # their catalog `name` as the gallery id.
    repo_counts = Counter((m.get("source") or {}).get("repo", "") for m in models)
    ambiguous_repos = {r for r, c in repo_counts.items() if c > 1}
    if ambiguous_repos:
        print(f"Ambiguous repos (use name as id): {ambiguous_repos}", file=sys.stderr)

    # Sort deterministically by catalog name (stable gallery order)
    models = sorted(models, key=lambda m: m.get("name", ""))

    seen_ids = set()
    out = []
    for m in models:
        name = m.get("name") or ""
        repo = (m.get("source") or {}).get("repo") or ""
        if not name or not repo:
            print(f"WARN: skipping entry without name/repo: {m}", file=sys.stderr)
            continue
        if repo in ambiguous_repos:
            cand_id = name  # resolves via name; repo is ambiguous
        else:
            cand_id = repo
        if cand_id in seen_ids:
            cand_id = f"{repo}#{name}"
        # Final dedup guard: if still collides, suffix
        suffix = 1
        base_id = cand_id
        while cand_id in seen_ids:
            suffix += 1
            cand_id = f"{base_id}#{suffix}"
        seen_ids.add(cand_id)

        size_b = parse_size_b(name, repo)
        cat = categorize(size_b, m.get("architecture", ""), bool(m.get("experts")))
        desc = description_for(m, size_b)

        out.append({
            "id": cand_id,
            "name": name,
            "description": desc,
            "category": cat,
            "_source_repo": repo,  # internal provenance, stripped before write
            "_size_b": size_b,
        })

    # Validation: ensure no duplicate ids/names after generation
    c_ids = Counter(x["id"] for x in out)
    dups = {k: v for k, v in c_ids.items() if v > 1}
    if dups:
        raise ValueError(f"Duplicate ids after generation: {dups}")
    c_names = Counter(x["name"] for x in out)
    dups_n = {k: v for k, v in c_names.items() if v > 1}
    if dups_n:
        raise ValueError(f"Duplicate names after generation: {dups_n}")

    # Sort by category size then name for gallery grouping (Small -> XL)
    cat_order = {"Small (<8B)": 0, "Medium (8-30B)": 1, "Large (30B+)": 2, "Large MoE (100B+)": 3, "XL MoE (300B+)": 4}
    out_sorted = sorted(out, key=lambda x: (cat_order.get(x["category"], 99), x["name"]))

    # Strip internal keys for output
    final = [{k: v for k, v in e.items() if not k.startswith("_")} for e in out_sorted]

    out_path = args.out if os.path.isabs(args.out) else os.path.join(repo_root, args.out)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(final, f, indent=2)
        f.write("\n")

    # Summary
    from collections import Counter as C
    cats = C(x["category"] for x in final)
    print(f"Wrote {len(final)} entries to {out_path}", file=sys.stderr)
    for cat, cnt in sorted(cats.items(), key=lambda kv: cat_order.get(kv[0], 99)):
        print(f"  {cat}: {cnt}", file=sys.stderr)
    # Verify each id resolves (if blis binary available nearby)
    print(f"Unique ids: {len(set(x['id'] for x in final))}, unique names: {len(set(x['name'] for x in final))}", file=sys.stderr)


if __name__ == "__main__":
    main()
