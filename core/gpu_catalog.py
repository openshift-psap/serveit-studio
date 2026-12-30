"""
Precompiled GPU SKU catalog.

Instead of guessing VRAM from a loose substring (and being wrong about
H100 SXM vs NVL, H200 vs H200 NVL, etc.), the scanner matches the product
string reported by the node (``nvidia.com/gpu.product`` / NFD labels)
against a pinned SKU table with exact per-GPU memory and the
AISimulators-style spec block (see aisimulators.configiq.dev/systems).

Sources and provenance:
- aisim specs copied from AISimulators `/systems?include=specs`,
  simulator=aisim, catalog dated 2026-12.
- Extra datacenter SKUs marked ``source='curated'`` are from vendor
  datasheets and may differ by a few MB from what a node reports;
  nodes carrying ``nvidia.com/gpu.memory`` or ``gpu.nvidia.com/vram``
  labels always win over the catalog.

The catalog is deliberately explicit: no pattern matching beyond the
anchored entries, no model-name-specific guesses with made-up numbers.
Unknown products return None — callers decide how to degrade.
"""

from dataclasses import dataclass
from typing import List, Optional
import re

# vram_mb = per-GPU memory in MiB. For aisim entries it is exactly
# memory_bytes // 2^20 (never a hand-typed number); curated entries use
# binary GiB from vendor datasheets. Nodes with nvidia.com/gpu.memory or
# gpu.nvidia.com/vram labels always win over these values.
CATALOG_VERSION = '2026-12'


@dataclass(frozen=True)
class GpuSku:
    id: str                    # AISimulators system id (aisim)
    name: str                  # display name
    vendor: str                # nvidia | amd | intel
    architecture: str          # hopper | blackwell | ampere | ada-lovelace | ...
    memory_bytes: int          # per-GPU total memory
    vram_mb: int               # per-GPU memory in MiB
    memory_bandwidth_bytes: int
    bf16_tflops: float
    tdp_watts: float
    gpus_per_node: int
    source: str                # aisim-v0.15.0 | curated
    patterns: tuple            # regexes matched against the normalized product string


_SKUS: List[GpuSku] = [
    GpuSku('a100_sxm', 'NVIDIA A100-SXM4-80GB', 'nvidia', 'ampere',
           85899345920, 81920, 2039000000000, 312.0, 400.0, 8,
           'aisim-v0.15.0', (r'\ba100\b.*sxm', r'\ba100-80gb-sxm\b', r'a100 sxm')),
    GpuSku('h100_sxm', 'NVIDIA H100 80GB HBM3', 'nvidia', 'hopper',
           85899345920, 81920, 3350000000000, 989.0, 700.0, 8,
           'aisim-v0.15.0', (r'\bh100\b.*(80gb|hbh3|hbm3)', r'\bh100-sxm\b', r'h100 sxm')),
    GpuSku('h200_sxm', 'NVIDIA H200', 'nvidia', 'hopper',
           143771 * 1024 * 1024, 143771, 4800000000000, 989.5, 700.0, 8,
           'aisim-v0.15.0', (r'\bh200\b',)),
    GpuSku('b200_sxm', 'NVIDIA B200', 'nvidia', 'blackwell',
           193273528320, 184320, 7700000000000, 2250.0, 1000.0, 8,
           'aisim-v0.15.0', (r'\bb200\b',)),
    GpuSku('b300_sxm', 'NVIDIA B300 SXM6 AC', 'nvidia', 'blackwell',
           309237645312, 294912, 7750000000000, 2250.0, 1100.0, 8,
           'curated', (r'\bb300\b',)),
    # NVL72 rack domain — must precede generic gb200/gb300 so the specific
    # 72-GPU pattern matches first (generic \bgb200\b would otherwise shadow).
    GpuSku('gb200_nvl72', 'NVIDIA GB200 NVL72', 'nvidia', 'blackwell',
           199715979264, 190464, 8000000000000, 2500.0, 1200.0, 72,
           'curated', (r'\bgb200.*nvl72\b', r'\bgb200-nvl72\b', r'\bgb200_nvl72\b')),
    GpuSku('gb300_nvl72', 'NVIDIA GB300 NVL72', 'nvidia', 'blackwell',
           309237645312, 294912, 8000000000000, 2500.0, 1400.0, 72,
           'curated', (r'\bgb300.*nvl72\b', r'\bgb300-nvl72\b', r'\bgb300_nvl72\b')),
    GpuSku('gb200', 'NVIDIA GB200', 'nvidia', 'blackwell',
           199715979264, 190464, 8000000000000, 2500.0, 1200.0, 4,
           'curated', (r'\bgb200\b',)),
    GpuSku('gb300', 'NVIDIA GB300', 'nvidia', 'blackwell',
           309237645312, 294912, 8000000000000, 2500.0, 1400.0, 4,
           'curated', (r'\bgb300\b',)),
    GpuSku('l40s', 'NVIDIA L40S', 'nvidia', 'ada-lovelace',
           48305799168, 46068, 864000000000, 362.05, 350.0, 8,
           'aisim-v0.15.0', (r'\bl40s\b',)),
    GpuSku('rtx_pro_6000_server', 'NVIDIA RTX PRO 6000 Blackwell Server Edition',
           'nvidia', 'blackwell', 102641958912, 97887, 1597000000000, 467.8, 600.0, 8,
           'aisim-v0.15.0', (r'\brtx[-\s_]?pro[-\s_]?6000\b', r'\brtx6000[-\s_]?pro\b')),
    GpuSku('b60', 'Intel(R) Arc(TM) Pro B60 Graphics', 'intel', 'Other',
           25769803776, 24576, 456000000000, 98.304, 200.0, 8,
           'aisim-v0.15.0', (r'\bb60\b',)),
    # Curated extras (not in the aisim catalog): exact VRAM from vendor datasheets.
    GpuSku('h100_nvl', 'NVIDIA H100 NVL', 'nvidia', 'hopper',
           94 * 1024 * 2**20, 94 * 1024, 3938000000000, 835.0, 350.0, 8,
           'curated', (r'\bh100\b.*nvl',)),
    GpuSku('a100_40', 'NVIDIA A100-PCIE-40GB', 'nvidia', 'ampere',
           40 * 1024 * 2**20, 40 * 1024, 1555000000000, 312.0, 250.0, 8,
           'curated', (r'\ba100\b[^0-9]*40\s*gb',)),
    GpuSku('mi300x', 'AMD Instinct MI300X', 'amd', 'cdna3',
           192 * 1024 * 2**20, 192 * 1024, 5200000000000, 1300.0, 750.0, 8,
           'curated', (r'\bmi300x\b',)),
    GpuSku('mi250', 'AMD Instinct MI250', 'amd', 'cdna2',
           128 * 1024 * 2**20, 128 * 1024, 3276800000000, 362.0, 560.0, 2,
           'curated', (r'\bmi250\b',)),
]

_COMPILED = [(re.compile(pattern, re.IGNORECASE), sku)
             for sku in _SKUS for pattern in sku.patterns]


def normalize(product: Optional[str]) -> str:
    text = str(product or '').strip().lower()
    text = re.sub(r'^(nvidia|amd|intel)\s+', '', text)
    text = re.sub(r'[_\s]+', '-', text)
    return text


def match_gpu(product: Optional[str]) -> Optional[GpuSku]:
    """Match a product string reported by a node to a SKU, or None."""
    text = normalize(product)
    if not text:
        return None
    for regex, sku in _COMPILED:
        if regex.search(text):
            return sku
    return None


def catalog_version() -> str:
    return CATALOG_VERSION
