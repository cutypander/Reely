#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nbsc_protocol.py - Pure-Stdlib NBSC v2 Protocol Models, Framing & Frame Compositor
================================================================================
Single source of truth for NBSC ("NTSC By Sound" Cassette) protocol constants,
preset definitions, Hamming(7,4)+CRC-16 header packets, pure-Python WAV signature
detection, and shared offline/live BT.601 frame reconstruction (`NBSCFrameCompositor`).

Zero heavy DSP imports at module import time (loads `numpy` lazily only when
present and requested at runtime, falling back cleanly to pure Python stdlib).
"""

import array
from dataclasses import asdict, dataclass
import math
import os
import struct
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple
import wave

# ---------------------------------------------------------------------
# Core NBSC Physical Layer & Control Plane Constants
# ---------------------------------------------------------------------

SAMPLE_RATE: int = 48000
PILOT_HZ: float = 1500.0
PILOT_LOCK_RANGE_HZ: Tuple[float, float] = (1320.0, 1680.0)
FSK_F0_HZ: float = 1200.0
FSK_F1_HZ: float = 2400.0
LEADER_BAUD: int = 300
VITC_BAUD: int = 600
PACKET_MAGIC: bytes = b"N2"
SYNC_PREAMBLE_BITS: Tuple[int, ...] = tuple(
    int(b) for byte in (0xAA, 0xAA, 0xEB, 0x90) for b in f"{byte:08b}"
)
FIELD_SYNC_HZ: Tuple[float, ...] = (640.0, 780.0, 950.0, 1130.0, 1380.0, 1660.0)
VS_LEN_TABLE: Tuple[int, ...] = (96, 128, 192)

# 2-bit Aspect / Vertical-Rotation Flag embedded in N2 FSK header (`aspect_flag`)
ASPECT_4_3: int = 0
ASPECT_16_9: int = 1
ASPECT_9_16_ROTATED: int = 2
ASPECT_1_1: int = 3
ASPECT_FLAG_LABELS: Dict[int, str] = {
    ASPECT_4_3: "4:3",
    ASPECT_16_9: "16:9",
    ASPECT_9_16_ROTATED: "9:16",
    ASPECT_1_1: "1:1",
}

# 3-bit Audio / VBI Digital Mode Flag packed in N2 FSK header (`audio_code`, 0..6)
AUDIO_CODE_NONE: int = 0
AUDIO_CODE_SPLIT_ANALOG: int = 1
AUDIO_CODE_VBI_ADPCM_4K: int = 2
AUDIO_CODE_VBI_ADPCM_6K: int = 3
AUDIO_CODE_VBI_ADPCM_8K: int = 4
AUDIO_CODE_VBI_ULAW_6K: int = 5
AUDIO_CODE_VBI_DATA_PACKET: int = 6

VBI_KEY_TO_AUDIO_CODE: Dict[str, int] = {
    "adpcm_4k": AUDIO_CODE_VBI_ADPCM_4K,
    "adpcm_6k": AUDIO_CODE_VBI_ADPCM_6K,
    "adpcm_8k": AUDIO_CODE_VBI_ADPCM_8K,
    "ulaw_6k": AUDIO_CODE_VBI_ULAW_6K,
}

# audio_code -> (key, short_label, audio_sr_hz, codec_kind)
AUDIO_CODE_META: Dict[int, Tuple[str, str, int, str]] = {
    AUDIO_CODE_NONE: ("none", "None", 0, "none"),
    AUDIO_CODE_SPLIT_ANALOG: ("split_analog", "Analog Track R", SAMPLE_RATE, "analog"),
    AUDIO_CODE_VBI_ADPCM_4K: ("adpcm_4k", "VBI 4k ADPCM", 4000, "adpcm"),
    AUDIO_CODE_VBI_ADPCM_6K: ("adpcm_6k", "VBI 6k ADPCM", 6000, "adpcm"),
    AUDIO_CODE_VBI_ADPCM_8K: ("adpcm_8k", "VBI 8k ADPCM", 8000, "adpcm"),
    AUDIO_CODE_VBI_ULAW_6K: ("ulaw_6k", "VBI 6k u-Law", 6000, "ulaw"),
    AUDIO_CODE_VBI_DATA_PACKET: ("vbi_data", "VBI Data", 0, "vbi_data"),
}

# 2-bit VBI Digital Phase Modulation Flag (Test #4 proven sweet spot, bits 13..14 of packed width)
VBI_MOD_FSK: int = 0
VBI_MOD_DBPSK: int = 1
VBI_MOD_DQPSK: int = 2
VBI_DATA_PAYLOAD_BYTES: int = 16

VBI_MOD_KEY_TO_CODE: Dict[str, int] = {
    "fsk": VBI_MOD_FSK,
    "nrz": VBI_MOD_FSK,
    "dbpsk": VBI_MOD_DBPSK,
    "dqpsk": VBI_MOD_DQPSK,
}

# vbi_mod_mode -> (key, short_label, carrier_hz, sym_rate_hz, raw_kbps)
VBI_MOD_META: Dict[int, Tuple[str, str, float, float, float]] = {
    VBI_MOD_FSK: ("fsk", "FSK 0.6k", 2400.0, 600.0, 0.6),
    VBI_MOD_DBPSK: ("dbpsk", "180° DBPSK 1.2k", 2400.0, 1200.0, 1.2),
    VBI_MOD_DQPSK: ("dqpsk", "90° DQPSK 2.4k", 4800.0, 1200.0, 2.4),
}


def select_vbi_digital_mode(
    tape_type: Optional[str],
    encoding_mode: str = "hifi",
    preset_key: str = "",
) -> int:
    """
    Select Test #4 proven VBI modulation per deck/tape tier:
      - Type II / Type IV on Sharp R10 -> 90 deg DQPSK (2.4 kbps)
      - Type I Ferric -> 180 deg DBPSK (1.2 kbps)
      - Worn Portable / worn_deck -> FSK (0.6 kbps)
      - Legacy None tier -> FSK (0.6 kbps, 100% backward-compatible)
    """
    if encoding_mode == "worn_deck" or tape_type == "worn_portable":
        return VBI_MOD_FSK
    if tape_type in ("type_ii", "type_iv"):
        return VBI_MOD_DQPSK
    if tape_type == "type_i":
        return VBI_MOD_DBPSK
    return VBI_MOD_FSK


def classify_aspect_flag(width: int, height: int, *, rotated_cw90: bool = False) -> int:
    """Return 2-bit aspect/orientation flag (`00=4:3`, `01=16:9`, `10=9:16 rotated`, `11=1:1`)."""
    if rotated_cw90 or int(height) > int(width):
        return ASPECT_9_16_ROTATED
    ratio = float(max(1, int(width))) / float(max(1, int(height)))
    if ratio <= 1.15:
        return ASPECT_1_1
    if ratio >= 1.55:
        return ASPECT_16_9
    return ASPECT_4_3


def rotate_rgb24_ccw90_bytes(rgb_bytes: bytes, width: int, height: int) -> Tuple[bytes, int, int]:
    """
    Rotate a contiguous RGB24 image 90 degrees counter-clockwise (inverse of
    FFmpeg `transpose=1` 90° clockwise rotation used before vertical encoding).
    Returns `(rotated_rgb_bytes, new_width, new_height)` where `(new_width, new_height) == (height, width)`.
    """
    w = max(1, int(width))
    h = max(1, int(height))
    expected = w * h * 3
    if len(rgb_bytes) != expected:
        return rgb_bytes, w, h
    np_mod = _try_import_numpy()
    if np_mod is not None:
        arr = np_mod.frombuffer(rgb_bytes, dtype=np_mod.uint8).reshape((h, w, 3))
        rot = np_mod.ascontiguousarray(np_mod.rot90(arr, k=1))
        return rot.tobytes(), h, w

    new_w = h
    new_h = w
    out = bytearray(expected)
    row_stride = w * 3
    for nx_row in range(new_h):
        old_x = (w - 1) - nx_row
        dst_base = nx_row * new_w * 3
        src_off = old_x * 3
        for ny_col in range(new_w):
            src_idx = ny_col * row_stride + src_off
            dst_idx = dst_base + ny_col * 3
            out[dst_idx : dst_idx + 3] = rgb_bytes[src_idx : src_idx + 3]
    return bytes(out), new_w, new_h

# Legacy NBSC v1 FM + QAM constants kept for backward-compatible decoding
VSYNC_HZ: float = 950.0
HSYNC_HZ: float = 1200.0
CHROMA_HZ: float = 9000.0
LUMA_F0_HZ: float = 2400.0
LUMA_DF_HZ: float = 3600.0
VSYNC_SAMPLES: int = 576
HSYNC_SAMPLES: int = 96
BURST_SAMPLES: int = 48
BURST_AMP: float = 0.28
CHROMA_AMP: float = 0.24
LUMA_AMP: float = 0.62

# Shared UI ordering and simulation profiles
PRESET_ORDER: Tuple[str, ...] = (
    "r10_fast",
    "r10_standard",
    "r10_hifi",
    "r10_archival_320",
    "r10_rt_15fps",
    "r10_rt_30fps",
    "r10_stereo_30fps",
    "nbsc_plus_80_15m",
    "nbsc_plus_104_15m",
    "nbsc_plus_128_15s",
    "nbsc_plus_160_15s",
    "nbsc_plus_80_30m",
    "nbsc_plus_104_30s",
    "nbsc_plus_128_30s",
    "nbsc_plus_200_15s_exp",
)

TAPE_SIM_PROFILES: Tuple[str, ...] = (
    "clean",
    "sharp_r10_fresh",
    "aged_type1_tape",
    "torture_worn_deck",
    "sony_tcm37v_worn",
    "sony_tcm37v_extreme",
)

# (key, display_label, target_buffer_ms_or_None)
LIVE_BUFFER_PROFILES: Tuple[Tuple[str, str, Optional[float]], ...] = (
    ("auto", "Auto Adaptive (~600ms RT / 0ms Slow)", None),
    ("low_03", "Low Latency (~300 ms)", 300.0),
    ("balanced_06", "Balanced Deck (~600 ms)", 600.0),
    ("deck_12", "Anti-Wow (~1200 ms)", 1200.0),
    ("heavy_20", "Heavy Tape Jitter (~2000 ms)", 2000.0),
)

LIVE_BUFFER_KEYS: Tuple[str, ...] = tuple(item[0] for item in LIVE_BUFFER_PROFILES)


def resolve_buffer_target_ms(
    buffer_mode: str,
    fps: float,
    wow_flutter_pct: float = 0.0,
) -> Tuple[float, int]:
    """Return `(target_ms, min_start_frames)` for a given buffer mode, video FPS, and wow jitter."""
    safe_fps = max(0.25, float(fps))
    frame_ms = 1000.0 / safe_fps
    if buffer_mode == "auto":
        if safe_fps <= 3.0:
            return 0.0, 1
        extra_ms = min(1150.0, max(0.0, float(wow_flutter_pct) - 0.15) * 320.0)
        base_ms = 550.0 if safe_fps <= 18.0 else 650.0
        target = round(base_ms + extra_ms, 1)
        max_f = 28 if extra_ms > 0.0 else (10 if safe_fps <= 18.0 else 18)
        min_f = max(2, min(max_f, int(math.ceil(target / frame_ms))))
        return target, min_f

    target_ms = 600.0
    for key, _lbl, val in LIVE_BUFFER_PROFILES:
        if key == buffer_mode and val is not None:
            target_ms = float(val)
            break

    if safe_fps <= 2.5:
        # Slow-scan / archival stills should paint immediately when decoded
        return target_ms, 1
    min_f = max(2, min(28, int(math.ceil(target_ms / frame_ms))))
    return target_ms, min_f


def _try_import_numpy() -> Optional[Any]:
    """Lazily return `numpy` if installed in the active Python environment, else None."""
    try:
        import numpy as np
        return np
    except ImportError:
        return None


# ---------------------------------------------------------------------
# Typed Protocol & Streaming Data Models
# ---------------------------------------------------------------------

@dataclass(frozen=True)
class NBSCPreset:
    """Encoder/decoder timing preset inside the Sharp R10 (30 Hz - 12 kHz) band."""

    key: str
    label: str
    short_label: str
    width: int
    height: int
    target_pixels: int
    fps: float
    interlace: int
    spp_y: int
    spp_c: int
    chroma_div: int
    channels: int
    embed_vitc: bool
    hs_samples: int
    porch_samples: int
    vs_samples: int
    tag_hz: float
    samples_per_px: int = 3
    allow_slow_time: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "label": self.label,
            "width": self.width,
            "height": self.height,
            "target_pixels": self.target_pixels,
            "fps": self.fps,
            "interlace": self.interlace,
            "spp_y": self.spp_y,
            "spp_c": self.spp_c,
            "chroma_div": self.chroma_div,
            "channels": self.channels,
            "embed_vitc": self.embed_vitc,
            "hs_samples": self.hs_samples,
            "porch_samples": self.porch_samples,
            "vs_samples": self.vs_samples,
            "tag_hz": self.tag_hz,
            "samples_per_px": self.samples_per_px,
            "allow_slow_time": self.allow_slow_time,
        }


_PRESET_SPECS: Tuple[NBSCPreset, ...] = (
    NBSCPreset(
        key="r10_fast",
        label="Archival Fast (~64x48 @ 2 FPS)",
        short_label="Fast (~64x48 @ 2 FPS)",
        width=64,
        height=48,
        target_pixels=3072,
        fps=2.0,
        interlace=1,
        spp_y=2,
        spp_c=2,
        chroma_div=2,
        channels=1,
        embed_vitc=True,
        hs_samples=20,
        porch_samples=8,
        vs_samples=192,
        tag_hz=2000.0,
    ),
    NBSCPreset(
        key="r10_standard",
        label="Archival Standard (~128x96 @ 2 FPS)",
        short_label="Standard (~128x96 @ 2 FPS)",
        width=128,
        height=96,
        target_pixels=12288,
        fps=2.0,
        interlace=1,
        spp_y=2,
        spp_c=2,
        chroma_div=2,
        channels=1,
        embed_vitc=True,
        hs_samples=20,
        porch_samples=8,
        vs_samples=192,
        tag_hz=2200.0,
    ),
    NBSCPreset(
        key="r10_hifi",
        label="Archival Hi-Fi (~240x180 @ 1 FPS)",
        short_label="Hi-Fi (~240x180 @ 1 FPS)",
        width=240,
        height=180,
        target_pixels=43200,
        fps=1.0,
        interlace=1,
        spp_y=2,
        spp_c=2,
        chroma_div=2,
        channels=1,
        embed_vitc=True,
        hs_samples=20,
        porch_samples=8,
        vs_samples=192,
        tag_hz=2500.0,
    ),
    NBSCPreset(
        key="r10_archival_320",
        label="Archival 320p (~320x240 Still/Slow)",
        short_label="Archival 320p (Still/Slow)",
        width=320,
        height=240,
        target_pixels=76800,
        fps=0.5,
        interlace=1,
        spp_y=2,
        spp_c=2,
        chroma_div=2,
        channels=1,
        embed_vitc=True,
        hs_samples=20,
        porch_samples=8,
        vs_samples=192,
        tag_hz=2650.0,
    ),
    NBSCPreset(
        key="r10_rt_15fps",
        label="Real-Time 15 FPS Mono (~64x48, 3:1 Int)",
        short_label="Real-Time 15 FPS Mono (3:1 Int)",
        width=64,
        height=48,
        target_pixels=3072,
        fps=15.0,
        interlace=3,
        spp_y=2,
        spp_c=2,
        chroma_div=4,
        channels=1,
        embed_vitc=False,
        hs_samples=18,
        porch_samples=6,
        vs_samples=128,
        tag_hz=2100.0,
    ),
    NBSCPreset(
        key="r10_rt_30fps",
        label="Real-Time 30 FPS Mono Exp (~64x48, 6:1 Int)",
        short_label="Real-Time 30 FPS Mono (6:1 Int)",
        width=64,
        height=48,
        target_pixels=3072,
        fps=30.0,
        interlace=6,
        spp_y=2,
        spp_c=2,
        chroma_div=4,
        channels=1,
        embed_vitc=False,
        hs_samples=16,
        porch_samples=6,
        vs_samples=96,
        tag_hz=2350.0,
    ),
    NBSCPreset(
        key="r10_stereo_30fps",
        label="Real-Time 30 FPS Stereo L+R (~64x48, 3:1 Int)",
        short_label="Real-Time 30 FPS Stereo L+R",
        width=64,
        height=48,
        target_pixels=3072,
        fps=30.0,
        interlace=3,
        spp_y=2,
        spp_c=2,
        chroma_div=4,
        channels=2,
        embed_vitc=False,
        hs_samples=16,
        porch_samples=6,
        vs_samples=96,
        tag_hz=2750.0,
    ),
    NBSCPreset(
        key="nbsc_plus_80_15m",
        label="NBSC+ 80x60 @ 15 FPS Mono (2:1 Int | Worn Safe)",
        short_label="NBSC+ 80x60 @ 15 FPS Mono (Worn Safe)",
        width=80,
        height=60,
        target_pixels=4800,
        fps=15.0,
        interlace=2,
        spp_y=1,
        spp_c=1,
        chroma_div=4,
        channels=1,
        embed_vitc=False,
        hs_samples=12,
        porch_samples=10,
        vs_samples=128,
        tag_hz=2100.0,
        samples_per_px=1,
        allow_slow_time=True,
    ),
    NBSCPreset(
        key="nbsc_plus_104_15m",
        label="NBSC+ 104x78 @ 15 FPS Mono (2:1 Int | Split/Ferric)",
        short_label="NBSC+ 104x78 @ 15 FPS Mono (Split/Ferric)",
        width=104,
        height=78,
        target_pixels=8112,
        fps=15.0,
        interlace=2,
        spp_y=1,
        spp_c=1,
        chroma_div=4,
        channels=1,
        embed_vitc=False,
        hs_samples=10,
        porch_samples=6,
        vs_samples=96,
        tag_hz=2100.0,
        samples_per_px=1,
        allow_slow_time=True,
    ),
    NBSCPreset(
        key="nbsc_plus_128_15s",
        label="NBSC+ 128x96 @ 15 FPS Stereo (2:1 Int | Type I Cap)",
        short_label="NBSC+ 128x96 @ 15 FPS Stereo (Type I Cap)",
        width=128,
        height=96,
        target_pixels=12288,
        fps=15.0,
        interlace=2,
        spp_y=1,
        spp_c=1,
        chroma_div=4,
        channels=2,
        embed_vitc=False,
        hs_samples=10,
        porch_samples=6,
        vs_samples=96,
        tag_hz=2200.0,
        samples_per_px=1,
        allow_slow_time=True,
    ),
    NBSCPreset(
        key="nbsc_plus_160_15s",
        label="NBSC+ 160x120 @ 15 FPS Stereo (2:1 Int | Chrome/Metal)",
        short_label="NBSC+ 160x120 @ 15 FPS Stereo (Chrome/Metal)",
        width=160,
        height=120,
        target_pixels=19200,
        fps=15.0,
        interlace=2,
        spp_y=1,
        spp_c=1,
        chroma_div=4,
        channels=2,
        embed_vitc=False,
        hs_samples=8,
        porch_samples=4,
        vs_samples=96,
        tag_hz=2500.0,
        samples_per_px=1,
        allow_slow_time=True,
    ),
    NBSCPreset(
        key="nbsc_plus_80_30m",
        label="NBSC+ 80x60 @ 30 FPS Mono (2:1 Int | Type I 30 FPS)",
        short_label="NBSC+ 80x60 @ 30 FPS Mono (Type I 30 FPS)",
        width=80,
        height=60,
        target_pixels=4800,
        fps=30.0,
        interlace=2,
        spp_y=1,
        spp_c=1,
        chroma_div=4,
        channels=1,
        embed_vitc=False,
        hs_samples=10,
        porch_samples=6,
        vs_samples=96,
        tag_hz=2350.0,
        samples_per_px=1,
        allow_slow_time=True,
    ),
    NBSCPreset(
        key="nbsc_plus_104_30s",
        label="NBSC+ 104x78 @ 30 FPS Stereo (2:1 Int | Chrome)",
        short_label="NBSC+ 104x78 @ 30 FPS Stereo (Chrome)",
        width=104,
        height=78,
        target_pixels=8112,
        fps=30.0,
        interlace=2,
        spp_y=1,
        spp_c=1,
        chroma_div=4,
        channels=2,
        embed_vitc=False,
        hs_samples=10,
        porch_samples=4,
        vs_samples=96,
        tag_hz=2750.0,
        samples_per_px=1,
        allow_slow_time=True,
    ),
    NBSCPreset(
        key="nbsc_plus_128_30s",
        label="NBSC+ 128x96 @ 30 FPS Stereo (2:1 Int | Type IV Metal)",
        short_label="NBSC+ 128x96 @ 30 FPS Stereo (Type IV Metal)",
        width=128,
        height=96,
        target_pixels=12288,
        fps=30.0,
        interlace=2,
        spp_y=1,
        spp_c=1,
        chroma_div=4,
        channels=2,
        embed_vitc=False,
        hs_samples=8,
        porch_samples=4,
        vs_samples=96,
        tag_hz=2750.0,
        samples_per_px=1,
        allow_slow_time=True,
    ),
    NBSCPreset(
        key="nbsc_plus_200_15s_exp",
        label="NBSC+ 200x150 @ 15 FPS Stereo (Experimental / Above Cliff)",
        short_label="NBSC+ 200x150 @ 15 FPS Stereo (Experimental)",
        width=200,
        height=150,
        target_pixels=30000,
        fps=15.0,
        interlace=2,
        spp_y=1,
        spp_c=1,
        chroma_div=4,
        channels=2,
        embed_vitc=False,
        hs_samples=8,
        porch_samples=4,
        vs_samples=96,
        tag_hz=2650.0,
        samples_per_px=1,
        allow_slow_time=True,
    ),
)

NBSC_PRESETS: Dict[str, NBSCPreset] = {p.key: p for p in _PRESET_SPECS}
NBSC_PRESETS_DICT: Dict[str, Dict[str, Any]] = {k: NBSC_PRESETS[k].to_dict() for k in PRESET_ORDER}
NBSC_PRESET_CHOICES: Tuple[Tuple[str, str], ...] = tuple(
    (k, NBSC_PRESETS[k].short_label) for k in PRESET_ORDER
)
PRESETS_TAG_HZ: Tuple[float, ...] = tuple(sorted({float(NBSC_PRESETS[k].tag_hz) for k in PRESET_ORDER}))


def get_preset(key: str) -> NBSCPreset:
    """Return `NBSCPreset` by key, defaulting cleanly to `r10_standard`."""
    return NBSC_PRESETS.get(key, NBSC_PRESETS["r10_standard"])


@dataclass(frozen=True)
class NBSCGeometry:
    """Derived sample-level field/line timings for an `NBSCStreamHeader`."""

    width: int
    height: int
    n_tiles: int
    tw: int
    cw: int
    act_y: int
    act_c: int
    nom_line: int
    lines_per_field_ch: int
    sub_per_field_ch: int
    nom_payload_span: int
    vitc_gap: int
    vbi_audio_block_samples: int = 0
    vbi_audio_bits_per_ch: int = 0
    vbi_audio_samples_per_ch: int = 0
    vbi_data_samples_per_ch: int = 0


@dataclass(frozen=True)
class NBSCStreamHeader:
    """Decoded & CRC-verified NBSC v2 stream descriptor from leader or VITC."""

    width: int
    height: int
    fps: float
    interlace: int = 1
    channels: int = 1
    color: bool = True
    chroma_div: int = 2
    embed_vitc: bool = True
    spp_y: int = 2
    spp_c: int = 2
    hs_samples: int = 20
    porch_samples: int = 8
    vs_samples: int = 192
    n_tiles: int = 1
    copy_rem: int = 0
    version: int = 2
    aspect_flag: int = 0
    audio_code: int = 0
    pal_chroma_alt: bool = False
    vbi_mod_mode: int = VBI_MOD_FSK

    @property
    def is_rotated_vertical(self) -> bool:
        return (int(self.aspect_flag) & 0x03) == ASPECT_9_16_ROTATED

    @property
    def aspect_label(self) -> str:
        return ASPECT_FLAG_LABELS.get(int(self.aspect_flag) & 0x03, "4:3")

    @property
    def display_width(self) -> int:
        return int(self.height) if self.is_rotated_vertical else int(self.width)

    @property
    def display_height(self) -> int:
        return int(self.width) if self.is_rotated_vertical else int(self.height)

    @property
    def has_audio(self) -> bool:
        return AUDIO_CODE_SPLIT_ANALOG <= int(self.audio_code) <= AUDIO_CODE_VBI_ULAW_6K

    @property
    def has_vbi_data(self) -> bool:
        return int(self.audio_code) == AUDIO_CODE_VBI_DATA_PACKET

    @property
    def vbi_mod_label(self) -> str:
        meta = VBI_MOD_META.get(int(self.vbi_mod_mode), VBI_MOD_META[VBI_MOD_FSK])
        return meta[1]

    @property
    def is_split_audio(self) -> bool:
        return int(self.audio_code) == AUDIO_CODE_SPLIT_ANALOG

    @property
    def is_vbi_audio(self) -> bool:
        return AUDIO_CODE_VBI_ADPCM_4K <= int(self.audio_code) <= AUDIO_CODE_VBI_ULAW_6K

    @property
    def audio_label(self) -> str:
        meta = AUDIO_CODE_META.get(int(self.audio_code), AUDIO_CODE_META[AUDIO_CODE_NONE])
        return meta[1]

    @property
    def vbi_audio_sr_hz(self) -> int:
        meta = AUDIO_CODE_META.get(int(self.audio_code), AUDIO_CODE_META[AUDIO_CODE_NONE])
        return int(meta[2]) if self.is_vbi_audio else 0

    @property
    def vbi_codec_kind(self) -> str:
        meta = AUDIO_CODE_META.get(int(self.audio_code), AUDIO_CODE_META[AUDIO_CODE_NONE])
        return meta[3] if self.is_vbi_audio else "none"

    def pack_bits(self, copy_rem: Optional[int] = None) -> List[int]:
        """Serialize header to `SYNC_PREAMBLE_BITS + 196` Hamming(7,4)-protected CRC-16 bits."""
        rem = self.copy_rem if copy_rem is None else int(copy_rem)
        af = int(self.aspect_flag) & 0x03
        ac = int(self.audio_code) & 0x07
        vm = int(self.vbi_mod_mode) & 0x03
        flags = (
            (1 if self.color else 0)
            | ((1 if self.channels == 2 else 0) << 1)
            | ((int(self.interlace) & 0x07) << 2)
            | ((1 if self.chroma_div >= 4 else 0) << 5)
            | ((1 if self.embed_vitc else 0) << 6)
            | ((af & 0x01) << 7)
        )
        packed_w = (int(self.width) & 0x0FFF) | ((1 if self.pal_chroma_alt else 0) << 12) | (vm << 13)
        packed_h = (int(self.height) & 0x0FFF) | (ac << 12)
        spp_byte = (
            (((af >> 1) & 0x01) << 7)
            | ((int(self.spp_y) & 0x07) << 4)
            | (int(self.spp_c) & 0x0F)
        )
        sync_byte = (((int(self.hs_samples) // 2) & 0x0F) << 4) | (int(self.porch_samples) & 0x0F)
        vs_samps = int(self.vs_samples)
        vs_code = VS_LEN_TABLE.index(vs_samps) if vs_samps in VS_LEN_TABLE else 2
        tile_vs_byte = ((rem & 0x03) << 6) | ((vs_code & 0x03) << 4) | (int(self.n_tiles) & 0x0F)
        fps_x100 = max(1, min(65000, int(round(float(self.fps) * 100.0))))

        body = struct.pack(
            "<2sBHHHBBB",
            PACKET_MAGIC,
            flags,
            packed_w,
            packed_h,
            fps_x100,
            spp_byte,
            sync_byte,
            tile_vs_byte,
        )
        pkt = body + struct.pack("<H", crc16_ccitt(body))
        bits: List[int] = list(SYNC_PREAMBLE_BITS)
        for byte in pkt:
            bits.extend(hamming74_encode_nibble((byte >> 4) & 0x0F))
            bits.extend(hamming74_encode_nibble(byte & 0x0F))
        return bits

    @classmethod
    def unpack_bits(cls, payload_bits: Sequence[int]) -> Optional["NBSCStreamHeader"]:
        """Decode 196 Hamming(7,4) bits, verify magic + CRC-16, and check geometry sanity."""
        if len(payload_bits) < 196:
            return None
        raw = bytearray()
        for idx_b in range(14):
            off = idx_b * 14
            hi = hamming74_decode_7bits(payload_bits[off : off + 7])
            lo = hamming74_decode_7bits(payload_bits[off + 7 : off + 14])
            raw.append(((hi & 0x0F) << 4) | (lo & 0x0F))
        pkt = bytes(raw)
        if pkt[:2] != PACKET_MAGIC:
            return None
        crc_calc = crc16_ccitt(pkt[:12])
        crc_got = struct.unpack_from("<H", pkt, 12)[0]
        if crc_calc != crc_got:
            return None
        _magic, flags, packed_w, packed_h, fps_x100, spp_byte, sync_byte, tile_vs_byte, _ = struct.unpack(
            "<2sBHHHBBBH", pkt
        )
        width = int(packed_w) & 0x0FFF
        pal_chroma_alt = bool((int(packed_w) >> 12) & 0x01)
        vbi_mod_mode = (int(packed_w) >> 13) & 0x03
        height = int(packed_h) & 0x0FFF
        audio_code = (int(packed_h) >> 12) & 0x07
        interlace = max(1, (flags >> 2) & 0x07)
        copy_rem = (tile_vs_byte >> 6) & 0x03
        vs_code = (tile_vs_byte >> 4) & 0x03
        vs_samps = VS_LEN_TABLE[vs_code] if vs_code < len(VS_LEN_TABLE) else 192
        af0 = (flags >> 7) & 0x01
        af1 = (spp_byte >> 7) & 0x01
        aspect_flag = (af1 << 1) | af0
        hdr = cls(
            version=2,
            color=bool(flags & 0x01),
            channels=2 if (flags & 0x02) else 1,
            interlace=interlace,
            chroma_div=4 if (flags & 0x20) else 2,
            embed_vitc=bool(flags & 0x40),
            width=int(width),
            height=height,
            fps=fps_x100 / 100.0,
            spp_y=max(1, (spp_byte >> 4) & 0x07),
            spp_c=max(1, spp_byte & 0x0F),
            hs_samples=max(4, 2 * ((sync_byte >> 4) & 0x0F)),
            porch_samples=max(2, sync_byte & 0x0F),
            vs_samples=vs_samps,
            n_tiles=max(1, tile_vs_byte & 0x0F),
            copy_rem=copy_rem,
            aspect_flag=aspect_flag,
            audio_code=audio_code,
            pal_chroma_alt=pal_chroma_alt,
            vbi_mod_mode=vbi_mod_mode,
        )
        return hdr if hdr.is_sane() else None

    def is_sane(self) -> bool:
        """Guard downstream allocation against corrupt/accidental headers."""
        if not (16 <= self.width <= 512 and 16 <= self.height <= 480):
            return False
        if not (0.2 <= float(self.fps) <= 60.0):
            return False
        if not (1 <= self.interlace <= 6):
            return False
        if self.channels not in (1, 2):
            return False
        if not (1 <= self.n_tiles <= 8) or (self.width % self.n_tiles) != 0:
            return False
        if (self.width // self.n_tiles) < 4:
            return False
        if self.chroma_div not in (2, 4):
            return False
        if not (1 <= self.spp_y <= 6) or not (1 <= self.spp_c <= 6):
            return False
        if not (4 <= self.hs_samples <= 30) or not (2 <= self.porch_samples <= 15):
            return False
        if self.vs_samples not in VS_LEN_TABLE:
            return False
        if not (0 <= int(self.aspect_flag) <= 3):
            return False
        if not (0 <= int(self.audio_code) <= 6):
            return False
        if not (0 <= int(self.vbi_mod_mode) <= 2):
            return False
        return True

    def derived_geometry(self, sample_rate: int = SAMPLE_RATE) -> NBSCGeometry:
        tw = self.width // self.n_tiles
        cw = max(2, tw // self.chroma_div)
        act_y = tw * self.spp_y
        act_c = (cw * self.spp_c) if self.color else 0
        nom_line = self.hs_samples + 2 * self.porch_samples + act_y + act_c
        lines_per_field_ch = max(1, (self.height // self.interlace) // self.channels)
        sub_per_field_ch = lines_per_field_ch * self.n_tiles
        nom_payload_span = self.vs_samples + sub_per_field_ch * nom_line + self.hs_samples

        vbi_blk = 0
        vbi_bits_ch = 0
        vbi_samps_ch = 0
        vbi_data_samps_ch = 0
        if self.is_vbi_audio:
            vbi_blk = max(16, int(round(float(self.vbi_audio_sr_hz) / max(0.25, float(self.fps)))))
            if self.vbi_codec_kind == "adpcm":
                pkt_bytes = 3 + ((vbi_blk + 1) // 2) + 2
            else:
                pkt_bytes = vbi_blk + 2
            total_bits = pkt_bytes * 8
            vbi_bits_ch = int(math.ceil(total_bits / float(max(1, self.channels))))
            vbi_samps_ch = 8 + vbi_bits_ch * 2 + 8
            nom_payload_span += vbi_samps_ch
        elif self.has_vbi_data:
            vbi_data_samps_ch = vbi_dpsk_packet_samples(VBI_DATA_PAYLOAD_BYTES, int(self.vbi_mod_mode), sr=sample_rate)
            nom_payload_span += vbi_data_samps_ch

        vitc_gap = int(round((228.0 / float(VITC_BAUD) + 0.04) * sample_rate)) if self.embed_vitc else 0
        return NBSCGeometry(
            width=self.width,
            height=self.height,
            n_tiles=self.n_tiles,
            tw=tw,
            cw=cw,
            act_y=act_y,
            act_c=act_c,
            nom_line=nom_line,
            lines_per_field_ch=lines_per_field_ch,
            sub_per_field_ch=sub_per_field_ch,
            nom_payload_span=nom_payload_span,
            vitc_gap=vitc_gap,
            vbi_audio_block_samples=vbi_blk,
            vbi_audio_bits_per_ch=vbi_bits_ch,
            vbi_audio_samples_per_ch=vbi_samps_ch,
            vbi_data_samples_per_ch=vbi_data_samps_ch,
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "NBSCStreamHeader":
        return cls(
            version=int(d.get("version", 2)),
            color=bool(d.get("color", True)),
            channels=int(d.get("channels", 1)),
            interlace=max(1, int(d.get("interlace", 1))),
            chroma_div=int(d.get("chroma_div", 2)),
            embed_vitc=bool(d.get("embed_vitc", True)),
            width=int(d["width"]),
            height=int(d["height"]),
            fps=float(d["fps"]),
            spp_y=int(d.get("spp_y", 2)),
            spp_c=int(d.get("spp_c", 2)),
            hs_samples=int(d.get("hs_samples", 20)),
            porch_samples=int(d.get("porch_samples", 8)),
            vs_samples=int(d.get("vs_samples", 192)),
            n_tiles=max(1, int(d.get("n_tiles", 1))),
            copy_rem=int(d.get("copy_rem", 0)),
            aspect_flag=int(d.get("aspect_flag", 0)) & 0x03,
            audio_code=int(d.get("audio_code", 0)) & 0x07,
            pal_chroma_alt=bool(d.get("pal_chroma_alt", False)),
            vbi_mod_mode=int(d.get("vbi_mod_mode", VBI_MOD_FSK)) & 0x03,
        )

    def summary_label(self) -> str:
        ch_str = "Stereo" if self.channels == 2 else "Mono"
        col_str = "Color" if self.color else "B&W"
        pal_str = " PAL-180" if self.pal_chroma_alt else ""
        rot_str = " 90°V->Upright" if self.is_rotated_vertical else ""
        aud_str = f" | {self.audio_label}" if self.has_audio else ""
        vbi_str = f" | VBI {self.vbi_mod_label}" if self.has_vbi_data else ""
        return (
            f"{self.display_width}x{self.display_height} @ {self.fps:g} FPS "
            f"({self.interlace}:1 {ch_str} {col_str}{pal_str} [{self.aspect_label}]{rot_str}{aud_str}{vbi_str})"
        )


def solve_realtime_nbsc_fps(
    target_fps: float,
    *,
    sr: int = SAMPLE_RATE,
    width: int,
    height: int,
    interlace: int,
    channels: int,
    color: bool,
    chroma_div: int,
    spp_y: int,
    spp_c: int,
    hs_samples: int,
    porch_samples: int,
    vs_samples: int,
    n_tiles: int,
    aspect_flag: int,
    audio_code: int,
    pal_chroma_alt: bool = False,
    vbi_mod_mode: int = VBI_MOD_FSK,
    embed_vitc: bool = False,
    allow_slow_time: bool = True,
) -> Tuple[float, NBSCGeometry, int, bool]:
    """
    Solve the highest 0.01-FPS-quantized frame rate (`<= target_fps`) whose
    `derived_geometry(sr).nom_payload_span <= round(sr / fps)`, guaranteeing
    1:1 real-time field slots with zero sample overflow.

    Returns `(solved_fps, geom, field_slot_samps, realtime_feasible)`.
    """

    def _eval_q(q: int) -> Tuple[NBSCGeometry, int]:
        f_q = float(q) / 100.0
        hdr = NBSCStreamHeader(
            width=width,
            height=height,
            fps=f_q,
            interlace=interlace,
            channels=channels,
            color=bool(color),
            chroma_div=chroma_div,
            embed_vitc=bool(embed_vitc),
            spp_y=spp_y,
            spp_c=spp_c,
            hs_samples=hs_samples,
            porch_samples=porch_samples,
            vs_samples=vs_samples,
            n_tiles=n_tiles,
            aspect_flag=aspect_flag,
            audio_code=audio_code,
            pal_chroma_alt=bool(pal_chroma_alt),
            vbi_mod_mode=vbi_mod_mode,
        )
        return hdr.derived_geometry(sr), int(round(float(sr) / f_q))

    hi_q = max(25, min(6000, int(round(float(target_fps) * 100.0))))
    g_hi, slot_hi = _eval_q(hi_q)
    if g_hi.nom_payload_span <= slot_hi:
        return float(hi_q) / 100.0, g_hi, slot_hi, True

    lo_q = 25
    g_lo, slot_lo = _eval_q(lo_q)

    vbi_impossible = False
    if AUDIO_CODE_VBI_ADPCM_4K <= int(audio_code) <= AUDIO_CODE_VBI_ULAW_6K:
        _, _, vbi_sr, codec_kind = AUDIO_CODE_META[int(audio_code)]
        bits_per_samp = 4.0 if codec_kind == "adpcm" else 8.0
        vbi_samps_per_sec_ch = (bits_per_samp * float(vbi_sr) / float(max(1, channels))) * 2.0
        if vbi_samps_per_sec_ch >= float(sr) * 0.98 or g_lo.nom_payload_span > slot_lo:
            vbi_impossible = True
    elif g_lo.nom_payload_span > slot_lo:
        vbi_impossible = True

    if vbi_impossible:
        if not allow_slow_time:
            aud_lbl = AUDIO_CODE_META.get(int(audio_code), ("unknown", "Audio", 0, "none"))[1]
            raise ValueError(
                f"Selected audio mode '{aud_lbl}' on {channels}ch exceeds 48 kHz real-time "
                f"tape sample capacity; select Stereo channels or a lower-bitrate VBI codec."
            )
        base_no_vbi = max(1, g_hi.nom_payload_span - g_hi.vbi_audio_samples_per_ch - g_hi.vbi_data_samples_per_ch)
        slow_fps = min(float(hi_q) / 100.0, max(1.0, round(float(sr) / (2.5 * float(base_no_vbi)), 2)))
        slow_q = max(lo_q, min(hi_q, int(round(slow_fps * 100.0))))
        g_slow, _ = _eval_q(slow_q)
        return float(slow_q) / 100.0, g_slow, g_slow.nom_payload_span, False

    lo, hi = lo_q, hi_q
    while lo < hi:
        mid = (lo + hi + 1) // 2
        gm, sm = _eval_q(mid)
        if gm.nom_payload_span <= sm:
            lo = mid
        else:
            hi = mid - 1

    # Refine locally against integer rounding parity steps in VBI byte packing
    best_q = lo
    best_g, best_slot = _eval_q(best_q)
    for q_cand in range(max(lo_q, lo - 25), min(hi_q, lo + 25) + 1):
        gc, sc = _eval_q(q_cand)
        if gc.nom_payload_span <= sc and (best_g.nom_payload_span > best_slot or q_cand > best_q):
            best_q, best_g, best_slot = q_cand, gc, sc

    while best_q > lo_q and best_g.nom_payload_span > best_slot:
        best_q -= 1
        best_g, best_slot = _eval_q(best_q)

    return float(best_q) / 100.0, best_g, best_slot, True


@dataclass
class NBSCVideoFrame:
    """Single decoded RGB24 frame queued in `NBSCPlaybackBuffer` for paced display."""

    rgb_bytes: bytes
    width: int
    height: int
    frame_index: int
    field_index: int
    fps: float
    speed_ratio: float
    dropouts_concealed: int
    decode_ms: float
    capture_ts: float
    vitc_recovered: bool = False
    audio_pcm_48k: bytes = b""


@dataclass
class NBSCLiveTelemetry:
    """Lightweight status snapshot for live playback UIs (contains zero image buffers)."""

    session_id: int
    state: str
    verified: bool
    source_label: str
    backend: str
    width: int = 0
    height: int = 0
    fps: float = 0.0
    interlace: int = 1
    channels: int = 1
    buffer_mode: str = "auto"
    buffer_ms: float = 0.0
    target_buffer_ms: float = 0.0
    queued_frames: int = 0
    max_frames: int = 90
    frames_decoded: int = 0
    frames_displayed: int = 0
    frames_dropped: int = 0
    rebuffer_count: int = 0
    dropouts_concealed: int = 0
    avg_decode_ms: float = 0.0
    speed_ratio: float = 1.0
    pilot_hz: float = 0.0
    vitc_recovered: bool = False
    paused: bool = False
    aspect_flag: int = 0
    aspect_label: str = "4:3"
    auto_rotated_vertical: bool = False
    has_audio: bool = False
    audio_label: str = "None"
    pal_chroma_alt: bool = False
    vbi_mod_label: str = "FSK 0.6k"
    status_text: str = "Standby -- waiting for verified NBSC pilot + N2 header."

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------
# Pure-Stdlib Framing, ECC, Goertzel & WAV Signature Detection
# ---------------------------------------------------------------------

def crc16_ccitt(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def hamming74_encode_nibble(n: int) -> List[int]:
    d3 = (n >> 3) & 1
    d2 = (n >> 2) & 1
    d1 = (n >> 1) & 1
    d0 = n & 1
    p1 = d3 ^ d2 ^ d0
    p2 = d3 ^ d1 ^ d0
    p3 = d2 ^ d1 ^ d0
    return [p1, p2, d3, p3, d2, d1, d0]


def hamming74_decode_7bits(cw: Sequence[int]) -> int:
    b = [int(x) & 1 for x in cw]
    s1 = b[0] ^ b[2] ^ b[4] ^ b[6]
    s2 = b[1] ^ b[2] ^ b[5] ^ b[6]
    s3 = b[3] ^ b[4] ^ b[5] ^ b[6]
    err = (s3 << 2) | (s2 << 1) | s1
    if 1 <= err <= 7:
        b[err - 1] ^= 1
    return (b[2] << 3) | (b[4] << 2) | (b[5] << 1) | b[6]


def goertzel_power(samples: Sequence[float], sr: int, freq: float) -> float:
    w = 2.0 * math.pi * freq / float(sr)
    c = 2.0 * math.cos(w)
    s1 = 0.0
    s2 = 0.0
    for x in samples:
        s0 = x + c * s1 - s2
        s2 = s1
        s1 = s0
    return max(0.0, s1 * s1 + s2 * s2 - c * s1 * s2)


def parabolic_peak(arr: Sequence[float], idx: int) -> float:
    if 0 < idx < len(arr) - 1:
        a = float(arr[idx - 1])
        b = float(arr[idx])
        c = float(arr[idx + 1])
        denom = a - 2.0 * b + c
        if abs(denom) > 1e-12:
            return float(idx) + max(-0.5, min(0.5, 0.5 * (a - c) / denom))
    return float(idx)


# ---------------------------------------------------------------------
# Tier 2 Sub-Sample Fractional Phase TBC Helpers (NumPy + Pure-Stdlib)
# ---------------------------------------------------------------------

def _make_keys_cubic_tap_table(offsets: Sequence[float]) -> Tuple[Tuple[float, int, float, float, float, float], ...]:
    table = []
    for off in offsets:
        rb = math.floor(off)
        f = off - rb
        f2 = f * f
        f3 = f2 * f
        w0 = -0.5 * f + f2 - 0.5 * f3
        w1 = 1.0 - 2.5 * f2 + 1.5 * f3
        w2 = 0.5 * f + 2.0 * f2 - 1.5 * f3
        w3 = -0.5 * f2 + 0.5 * f3
        table.append((off, int(rb), w0, w1, w2, w3))
    return tuple(table)


_HSYNC_ZC_TABLE = _make_keys_cubic_tap_table([-1.5 + 2.0 * i / 16.0 for i in range(17)])
_HSYNC_CORR_TABLE = _make_keys_cubic_tap_table([-0.75 + 1.5 * i / 12.0 for i in range(13)])
# Detrended zero-phase line-phase smoother. A 7-tap Gaussian over-smoothed real
# head-scrape flutter on aged Type I tape (+48% still-frame shimmer), while the
# 3-tap [1/4, 1/2, 1/4] kernel beat Tier 1 on Y/C/RGB-PSNR and shimmer everywhere.
_PHASE_SMOOTH_WEIGHTS: Tuple[float, float, float] = (0.25, 0.50, 0.25)
# Guarded zero-crossing window (samples) around the cubic correlation peak and blend.
_HSYNC_ZC_GUARD: float = 0.45
_HSYNC_ZC_BLEND: float = 0.35


def _bc_cubic_weights(f: Any) -> Tuple[Any, Any, Any, Any]:
    """
    Mitchell-Netravali BC-spline (`B = 0.5`, `C = 0.25`) 4-tap weights for
    fractional offset `f` in [0, 1). Works elementwise on floats or NumPy arrays.

    Unlike Keys/Catmull-Rom (`a = -0.5`), this kernel has negligible negative
    lobes, so it does not ring on `spp_y = 1` Nyquist-limited tape luma (Keys
    lost ~1 dB Y-PSNR there). Weights sum to exactly 1 for every `f`.
    """
    g = 1.0 - f
    w1 = (f * f * f) - 1.75 * (f * f) + (5.0 / 6.0)
    w2 = (g * g * g) - 1.75 * (g * g) + (5.0 / 6.0)
    t0 = 1.0 + f
    t3 = 2.0 - f
    w0 = (((-2.0 * t0 + 10.5) * t0 - 18.0) * t0 + 10.0) / 6.0
    w3 = (((-2.0 * t3 + 10.5) * t3 - 18.0) * t3 + 10.0) / 6.0
    return w0, w1, w2, w3


def cubic_interp_1d_numpy(y: Any, x: Any) -> Any:
    """Vectorized Mitchell-Netravali (`B=0.5, C=0.25`) cubic resampler for Tier 2 TBC."""
    np_mod = _try_import_numpy()
    if np_mod is None:
        return cubic_interp_1d_stdlib(y, x)
    y_arr = y if (hasattr(y, "dtype") and y.dtype == np_mod.float64 and y.ndim == 1) else np_mod.asarray(y, dtype=np_mod.float64)
    x_arr = x if (hasattr(x, "dtype") and x.dtype == np_mod.float64) else np_mod.asarray(x, dtype=np_mod.float64)
    n = len(y_arr)
    if n == 0:
        return np_mod.zeros_like(x_arr, dtype=np_mod.float64)
    xi = np_mod.floor(x_arr).astype(np_mod.int64)
    f = x_arr - xi
    max_i = n - 1
    i0 = np_mod.clip(xi - 1, 0, max_i)
    i1 = np_mod.clip(xi, 0, max_i)
    i2 = np_mod.clip(xi + 1, 0, max_i)
    i3 = np_mod.clip(xi + 2, 0, max_i)
    w0, w1, w2, w3 = _bc_cubic_weights(f)
    return w0 * y_arr[i0] + w1 * y_arr[i1] + w2 * y_arr[i2] + w3 * y_arr[i3]


def cubic_interp_1d_stdlib(y: Sequence[float], x: Sequence[float]) -> List[float]:
    """Pure-Python Mitchell-Netravali (`B=0.5, C=0.25`) cubic resampler (NumPy-free fallback)."""
    n = len(y)
    if n == 0:
        return [0.0] * len(x)
    max_i = n - 1
    out = [0.0] * len(x)
    floor = math.floor
    k56 = 5.0 / 6.0
    for idx_k, pos in enumerate(x):
        xi = floor(pos)
        f = pos - xi
        i0 = 0 if xi - 1 < 0 else (max_i if xi - 1 > max_i else xi - 1)
        i1 = 0 if xi < 0 else (max_i if xi > max_i else xi)
        i2 = 0 if xi + 1 < 0 else (max_i if xi + 1 > max_i else xi + 1)
        i3 = 0 if xi + 2 < 0 else (max_i if xi + 2 > max_i else xi + 2)
        g = 1.0 - f
        f2 = f * f
        g2 = g * g
        t0 = 1.0 + f
        t3 = 2.0 - f
        w0 = (((-2.0 * t0 + 10.5) * t0 - 18.0) * t0 + 10.0) / 6.0
        w1 = f2 * f - 1.75 * f2 + k56
        w2 = g2 * g - 1.75 * g2 + k56
        w3 = (((-2.0 * t3 + 10.5) * t3 - 18.0) * t3 + 10.0) / 6.0
        out[idx_k] = w0 * y[i0] + w1 * y[i1] + w2 * y[i2] + w3 * y[i3]
    return out


def hsync_phase_refine(rx: Any, corr_h: Any, pk_i: int, np_mod: Optional[Any] = None) -> float:
    """
    Tier 2 sub-sample H-Sync lock (Test #4 Case 04, noise-hardened).

    1. 13-point cubic correlation peak `pk_c` (robust, wide-support estimate).
    2. 16x cubic zero-crossing on the bipolar H-Sync transition, accepted only
       within `±_HSYNC_ZC_GUARD` samples of `pk_c - 0.5` so a noisy/worn edge
       can never yank the lock by a whole sample.
    3. Blend `0.35 * zero_crossing + 0.65 * pk_c`.
    """
    n = len(rx)
    nc = len(corr_h)
    if n < 6 or nc < 6:
        return parabolic_peak(corr_h, pk_i)

    pk = int(pk_i)
    max_rx = n - 1
    max_ch = nc - 1

    pk_c = float(pk)
    best_c_val = -1e18
    ch_fast = (3 <= pk <= nc - 4)
    for off, rb, w0, w1, w2, w3 in _HSYNC_CORR_TABLE:
        base = pk + rb
        if ch_fast:
            cval = (
                w0 * float(corr_h[base - 1])
                + w1 * float(corr_h[base])
                + w2 * float(corr_h[base + 1])
                + w3 * float(corr_h[base + 2])
            )
        else:
            j0 = 0 if base - 1 < 0 else (max_ch if base - 1 > max_ch else base - 1)
            j1 = 0 if base < 0 else (max_ch if base > max_ch else base)
            j2 = 0 if base + 1 < 0 else (max_ch if base + 1 > max_ch else base + 1)
            j3 = 0 if base + 2 < 0 else (max_ch if base + 2 > max_ch else base + 2)
            cval = (
                w0 * float(corr_h[j0])
                + w1 * float(corr_h[j1])
                + w2 * float(corr_h[j2])
                + w3 * float(corr_h[j3])
            )
        if cval > best_c_val:
            best_c_val = cval
            pk_c = float(pk) + off

    idx_m2 = 0 if pk - 2 < 0 else (max_rx if pk - 2 > max_rx else pk - 2)
    idx_p1 = 0 if pk + 1 < 0 else (max_rx if pk + 1 > max_rx else pk + 1)
    dc = 0.5 * (float(rx[idx_m2]) + float(rx[idx_p1]))

    target = pk_c - 0.5
    best_x = target
    best_dist = 1e9
    prev_val = 0.0
    prev_pos = 0.0
    rx_fast = (3 <= pk <= n - 4)

    for j, (off, rb, w0, w1, w2, w3) in enumerate(_HSYNC_ZC_TABLE):
        base = pk + rb
        if rx_fast:
            val = (
                w0 * float(rx[base - 1])
                + w1 * float(rx[base])
                + w2 * float(rx[base + 1])
                + w3 * float(rx[base + 2])
                - dc
            )
        else:
            j0 = 0 if base - 1 < 0 else (max_rx if base - 1 > max_rx else base - 1)
            j1 = 0 if base < 0 else (max_rx if base > max_rx else base)
            j2 = 0 if base + 1 < 0 else (max_rx if base + 1 > max_rx else base + 1)
            j3 = 0 if base + 2 < 0 else (max_rx if base + 2 > max_rx else base + 2)
            val = (
                w0 * float(rx[j0])
                + w1 * float(rx[j1])
                + w2 * float(rx[j2])
                + w3 * float(rx[j3])
                - dc
            )
        cur_pos = float(pk) + off
        if j > 0 and prev_val <= 0.0 and val > 0.0:
            den = val - prev_val
            frac = (-prev_val / den) if den > 1e-9 else (-prev_val / 1e-9)
            xc = prev_pos + frac * 0.125
            d = abs(xc - target)
            if d < best_dist and d <= _HSYNC_ZC_GUARD:
                best_dist = d
                best_x = xc
        prev_val = val
        prev_pos = cur_pos

    return _HSYNC_ZC_BLEND * (best_x + 0.5) + (1.0 - _HSYNC_ZC_BLEND) * pk_c


def detrended_phase_smooth(tracked: Sequence[float], np_mod: Optional[Any] = None) -> List[float]:
    """
    Zero-lag detrended `[1/4, 1/2, 1/4]` line-phase smoother: rejects single-line
    zero-crossing noise while keeping real capstan wow and head-scrape flutter
    (and both endpoint phases) intact.
    """
    n = len(tracked)
    if n < 3:
        return [float(v) for v in tracked]
    t0 = float(tracked[0])
    slope = (float(tracked[-1]) - t0) / float(n - 1)
    detr = [float(tracked[i]) - (t0 + slope * float(i)) for i in range(n)]
    padded = [detr[0]] + detr + [detr[-1]]
    wa, wb, wc = _PHASE_SMOOTH_WEIGHTS
    return [t0 + slope * float(i) + wa * padded[i] + wb * padded[i + 1] + wc * padded[i + 2] for i in range(n)]


def decode_fsk_bits_stdlib(mono: Sequence[float], sr: int, baud: int) -> Optional[NBSCStreamHeader]:
    """Pure-Python lightweight scanner returning verified `NBSCStreamHeader` or None."""
    base_win = max(16, int(round(sr / float(baud))))
    if len(mono) < base_win * 40:
        return None
    pat_16 = [int(b) for b in f"{0xEB:08b}{0x90:08b}"]
    for sp_try in (1.0, 1.02, 0.98, 1.035, 0.965):
        spb = (float(sr) / float(baud)) / sp_try
        win = max(12, int(round(spb)))
        step = max(4, int(round(spb / 4.0)))
        ov = spb / float(step)
        f0_s = FSK_F0_HZ * sp_try
        f1_s = FSK_F1_HZ * sp_try
        soft: List[int] = []
        pos = 0
        while pos + win <= len(mono):
            seg = mono[pos : pos + win]
            e1 = goertzel_power(seg, sr, f1_s)
            e0 = goertzel_power(seg, sr, f0_s)
            soft.append(1 if e1 >= e0 else 0)
            pos += step
        n_s = len(soft)
        max_i = n_s - int(round((16 + 196) * ov)) - 1
        i = 0
        while i < max_i:
            matches = sum(1 for k in range(16) if soft[int(round(i + k * ov))] == pat_16[k])
            if matches >= 14:
                pay_bits = [soft[int(round(i + (16 + k) * ov))] for k in range(196)]
                hdr = NBSCStreamHeader.unpack_bits(pay_bits)
                if hdr is not None:
                    return hdr
            i += 1
    return None


def is_nbsc_wav(wav_path: str) -> bool:
    """
    Lightweight stdlib WAV signature check (zero NumPy/SciPy import overhead).
    Detects BOTH NBSC v2 (1500 Hz pure-sine pilot + 1200/2400 Hz FSK or CRC-16 N2 packet)
    and legacy NBSC v1 (1500 Hz pilot + preset tag / 950 Hz V-Sync).
    """
    if not wav_path or not os.path.isfile(wav_path):
        return False
    try:
        with wave.open(wav_path, "rb") as wf:
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            n_frames = wf.getnframes()
            if sw != 2 or sr < 16000 or n_frames < int(0.4 * sr):
                return False
            to_read = min(n_frames, int(6.5 * sr))
            raw = wf.readframes(to_read)
    except Exception:
        return False

    arr = array.array("h")
    arr.frombytes(raw)
    if sys.byteorder != "little":
        arr.byteswap()
    inv = 1.0 / 32768.0
    if n_ch == 1:
        mono = [v * inv for v in arr]
    else:
        mono = [arr[i] * inv for i in range(0, len(arr) - n_ch + 1, n_ch)]

    win = max(256, int(0.025 * sr))
    step = max(128, int(0.015 * sr))
    pilot_hits = 0
    fsk_or_tag_hits = 0
    pos = 0
    pilot_grid = (1440.0, 1470.0, 1500.0, 1530.0, 1560.0)
    f0_grid = (1160.0, 1200.0, 1240.0)
    f1_grid = (2320.0, 2400.0, 2480.0)
    while pos <= len(mono) - win:
        seg = mono[pos : pos + win]
        tot = sum(x * x for x in seg) * len(seg) * 0.5 + 1e-9
        if tot > 1e-5:
            p_1500 = max(goertzel_power(seg, sr, f) for f in pilot_grid)
            p_adj = goertzel_power(seg, sr, 1300.0) + goertzel_power(seg, sr, 1700.0)
            p_other = goertzel_power(seg, sr, 1200.0) + goertzel_power(seg, sr, 2400.0)
            if p_1500 > 0.36 * tot and p_1500 > 1.8 * p_adj and p_1500 > 2.4 * p_other:
                pilot_hits += 1
            p_fsk = max(goertzel_power(seg, sr, f) for f in f0_grid) + max(goertzel_power(seg, sr, f) for f in f1_grid)
            tag_best = max(goertzel_power(seg, sr, thz) for thz in PRESETS_TAG_HZ)
            if p_fsk > 0.36 * tot or tag_best > 0.38 * tot:
                fsk_or_tag_hits += 1
        pos += step

    win_vs = max(128, int(0.012 * sr))
    step_vs = max(64, int(0.006 * sr))
    vsync_hits = 0
    pos_vs = 0
    while pos_vs <= len(mono) - win_vs:
        seg_v = mono[pos_vs : pos_vs + win_vs]
        tot_v = sum(x * x for x in seg_v) * len(seg_v) * 0.5 + 1e-9
        if tot_v > 1e-5 and goertzel_power(seg_v, sr, VSYNC_HZ) > 0.45 * tot_v:
            vsync_hits += 1
        pos_vs += step_vs

    if pilot_hits >= 5 and (fsk_or_tag_hits >= 1 or vsync_hits >= 1):
        return True

    if decode_fsk_bits_stdlib(mono, sr, LEADER_BAUD) is not None:
        return True
    if decode_fsk_bits_stdlib(mono, sr, VITC_BAUD) is not None:
        return True
    return False


# ---------------------------------------------------------------------
# Shared Stateful BT.601 Frame Compositor (NumPy + Pure-Stdlib)
# ---------------------------------------------------------------------

# PAL-180° comb coring limit (chroma units 0..1): the comb may move a chroma
# sample by at most this much, which fully cancels small polarity-dependent tape
# error while refusing to smear genuine vertical colour edges.
_PAL_COMB_CORE_LIMIT: float = 0.03


def pal_chroma_polarity(r_abs: int, ti: int) -> float:
    """
    PAL-180° physical chroma polarity (+1 / -1) for frame row `r_abs`, tile `ti`.

    Every consecutive same-component row pair `(r, r + 2)` in the same tile column
    gets opposite polarity for ANY `(interlace, channels, n_tiles)` layout, which
    is what the decoder comb needs to cancel polarity-dependent tape error.
    """
    return 1.0 if (((int(r_abs) // 2) + int(ti)) % 2 == 1) else -1.0


def pal_chroma_same_as_luma(r_abs: int, ti: int, sub_idx: int) -> bool:
    """True when PAL-180° chroma shares the luma polarity of sub-line `sub_idx`."""
    luma_pol = 1.0 if (int(sub_idx) % 2 == 0) else -1.0
    return pal_chroma_polarity(r_abs, ti) * luma_pol > 0.0


class NBSCFrameCompositor:
    """
    Shared progressive/interlaced NBSC v2 frame reconstructor used by BOTH the
    offline MP4 transcoder (`NBSCVideoCodec`) and the real-time streaming decoder
    (`NBSCStreamDecoder`).

    Implements:
      - Temporal tile Dropout Concealment (DOC) from previous scanlines
      - Spatial linear row fill for initial missing lines
      - Vertical BT.601 Cb (even) / Cr (odd) chroma line interpolation
      - Motion-adaptive deinterlacing (0.14 row motion threshold)
      - BT.601 YCbCr -> RGB24 byte/uint8 conversion
    """

    def __init__(self, header: NBSCStreamHeader, use_numpy: Optional[bool] = None) -> None:
        self.header = header
        self.geom = header.derived_geometry()
        self.frame_count = 0

        np_mod = _try_import_numpy() if (use_numpy is None or use_numpy) else None
        self._np = np_mod
        self.backend = "numpy" if np_mod is not None else "stdlib"

        H, W = self.geom.height, self.geom.width
        if np_mod is not None:
            self.Y_buf = np_mod.full((H, W), 0.5, dtype=np_mod.float64)
            self.Cb_buf = np_mod.full((H, W), 0.5, dtype=np_mod.float64)
            self.Cr_buf = np_mod.full((H, W), 0.5, dtype=np_mod.float64)
            self.prev_Y = np_mod.full((H, W), 0.5, dtype=np_mod.float64)
            self.row_has_data = np_mod.zeros(H, dtype=bool)
            self.has_prev_Y = np_mod.zeros(H, dtype=bool)
        else:
            self.Y_buf = [[0.5] * W for _ in range(H)]
            self.Cb_buf = [[0.5] * W for _ in range(H)]
            self.Cr_buf = [[0.5] * W for _ in range(H)]
            self.prev_Y = [[0.5] * W for _ in range(H)]
            self.row_has_data = [False] * H
            self.has_prev_Y = [False] * H

    def push_field_u8(self, ch_records: Sequence[Tuple[int, List[int], Any, Any, Any]]) -> Any:
        """Merge channel records `(fi, rows_ch, Y_rows, C_rows, valid_tile)` into an `(H, W, 3)` uint8 frame (NumPy mode)."""
        if self._np is None:
            rgb_b = self._push_field_stdlib(ch_records)
            return rgb_b
        return self._push_field_numpy_u8(ch_records)

    def push_field_rgb_bytes(self, ch_records: Sequence[Tuple[int, List[int], Any, Any, Any]]) -> bytes:
        """Merge channel records into packed `W*H*3` RGB24 `bytes` for live UI rendering."""
        if self._np is not None:
            return self._push_field_numpy_u8(ch_records).tobytes()
        return self._push_field_stdlib(ch_records)

    def _push_field_numpy_u8(self, ch_records: Sequence[Tuple[int, List[int], Any, Any, Any]]) -> Any:
        np = self._np
        W = self.geom.width
        H = self.geom.height
        tw = self.geom.tw
        n_tiles = self.geom.n_tiles
        color = self.header.color
        interlace = self.header.interlace

        fresh_mask = np.zeros(H, dtype=bool)
        fresh_Y_cur = self.Y_buf.copy()

        for rec in ch_records:
            _fi, rows_ch, Y_rows, C_rows, valid_tile = rec
            for r_local, r_abs in enumerate(rows_ch):
                for ti in range(n_tiles):
                    x0, x1 = ti * tw, (ti + 1) * tw
                    if bool(valid_tile[r_local][ti]):
                        fresh_Y_cur[r_abs, x0:x1] = Y_rows[r_local][x0:x1]
                        if color:
                            if r_abs % 2 == 0:
                                self.Cb_buf[r_abs, x0:x1] = C_rows[r_local][x0:x1]
                            else:
                                self.Cr_buf[r_abs, x0:x1] = C_rows[r_local][x0:x1]
                        fresh_mask[r_abs] = True
                        self.row_has_data[r_abs] = True
                    elif self.has_prev_Y[r_abs]:
                        fresh_Y_cur[r_abs, x0:x1] = self.prev_Y[r_abs, x0:x1]

        for r in range(H):
            if not self.row_has_data[r]:
                pr = next((k for k in range(r - 1, -1, -1) if fresh_mask[k] or self.row_has_data[k]), None)
                nr = next((k for k in range(r + 1, H) if fresh_mask[k] or self.row_has_data[k]), None)
                if pr is not None and nr is not None:
                    w_p = float(nr - r) / float(nr - pr)
                    fresh_Y_cur[r] = w_p * fresh_Y_cur[pr] + (1.0 - w_p) * fresh_Y_cur[nr]
                elif pr is not None:
                    fresh_Y_cur[r] = fresh_Y_cur[pr]
                elif nr is not None:
                    fresh_Y_cur[r] = fresh_Y_cur[nr]

        pal_alt = bool(self.header.pal_chroma_alt)
        cb_src = self.Cb_buf
        cr_src = self.Cr_buf
        if color:
            even_valid = [r for r in range(0, H, 2) if self.row_has_data[r]]
            odd_valid = [r for r in range(1, H, 2) if self.row_has_data[r]]
            if pal_alt:
                cb_src = self._pal_comb(self.Cb_buf, even_valid, use_np=True)
                cr_src = self._pal_comb(self.Cr_buf, odd_valid, use_np=True)

            Cb_out = cb_src.copy()
            Cr_out = cr_src.copy()
            if even_valid:
                for r in range(H):
                    if not (r % 2 == 0 and self.row_has_data[r]):
                        pr = max((k for k in even_valid if k <= r), default=None)
                        nr = min((k for k in even_valid if k >= r), default=None)
                        if pr is not None and nr is not None and pr != nr:
                            alpha = float(r - pr) / float(nr - pr)
                            Cb_out[r] = (1.0 - alpha) * cb_src[pr] + alpha * cb_src[nr]
                        elif pr is not None:
                            Cb_out[r] = cb_src[pr]
                        elif nr is not None:
                            Cb_out[r] = cb_src[nr]
            if odd_valid:
                for r in range(H):
                    if not (r % 2 == 1 and self.row_has_data[r]):
                        pr = max((k for k in odd_valid if k <= r), default=None)
                        nr = min((k for k in odd_valid if k >= r), default=None)
                        if pr is not None and nr is not None and pr != nr:
                            alpha = float(r - pr) / float(nr - pr)
                            Cr_out[r] = (1.0 - alpha) * cr_src[pr] + alpha * cr_src[nr]
                        elif pr is not None:
                            Cr_out[r] = cr_src[pr]
                        elif nr is not None:
                            Cr_out[r] = cr_src[nr]
        else:
            Cb_out = self.Cb_buf.copy()
            Cr_out = self.Cr_buf.copy()

        Y_disp = fresh_Y_cur.copy()
        if interlace > 1 and self.frame_count > 0:
            fresh_indices = np.flatnonzero(fresh_mask)
            if len(fresh_indices) >= 2:
                diff_row = np.zeros((H, W), dtype=np.float64)
                hist_diffs = []
                for rf in fresh_indices:
                    if self.has_prev_Y[rf]:
                        d_r = np.abs(fresh_Y_cur[rf] - self.prev_Y[rf])
                        diff_row[rf] = d_r
                        hist_diffs.append(float(np.mean(d_r)))
                field_motion_mean = (sum(hist_diffs) / float(len(hist_diffs))) if hist_diffs else 0.0
                for r in range(H):
                    if fresh_mask[r]:
                        continue
                    pr = max((k for k in fresh_indices if k < r), default=None)
                    nr = min((k for k in fresh_indices if k > r), default=None)
                    if pr is not None and nr is not None:
                        alpha = float(r - pr) / float(nr - pr)
                        spatial = (1.0 - alpha) * fresh_Y_cur[pr] + alpha * fresh_Y_cur[nr]
                        local_diff = np.maximum(diff_row[pr], diff_row[nr])
                    else:
                        nb = pr if pr is not None else nr
                        spatial = fresh_Y_cur[nb]
                        local_diff = diff_row[nb]
                    w = np.clip((local_diff - 0.04) / 0.10, 0.0, 1.0)
                    Y_disp[r] = w * spatial + (1.0 - w) * fresh_Y_cur[r]
                if color and field_motion_mean > 0.16:
                    flash_mask = (Y_disp > 0.88) | (Y_disp < 0.08)
                    if np.any(flash_mask):
                        Cb_out = np.where(flash_mask, 0.25 * Cb_out + 0.375, Cb_out)
                        Cr_out = np.where(flash_mask, 0.25 * Cr_out + 0.375, Cr_out)

        for rf in np.flatnonzero(fresh_mask):
            self.prev_Y[rf] = self.Y_buf[rf] if self.has_prev_Y[rf] else fresh_Y_cur[rf]
            self.has_prev_Y[rf] = True
        self.Y_buf = fresh_Y_cur
        self.frame_count += 1

        cb = Cb_out - 0.5
        cr = Cr_out - 0.5
        if not color:
            cb = cb * 0.0
            cr = cr * 0.0
        Rr = np.clip(Y_disp + 1.402 * cr, 0.0, 1.0)
        Gr = np.clip(Y_disp - 0.344136 * cb - 0.714136 * cr, 0.0, 1.0)
        Br = np.clip(Y_disp + 1.772 * cb, 0.0, 1.0)
        rgb = np.stack([Rr, Gr, Br], axis=-1)
        return np.round(rgb * 255.0).astype(np.uint8)

    @staticmethod
    def _blend_rows(r0: Sequence[float], r1: Sequence[float], w0: float, w1: float) -> List[float]:
        return [w0 * a + w1 * b for a, b in zip(r0, r1)]

    def _pal_comb(self, buf: Any, valid_rows: Sequence[int], use_np: bool) -> Any:
        """
        PAL-180° adjacent-line chroma comb over same-component rows (`r-2, r, r+2`).

        Consecutive same-component rows carry opposite physical chroma polarity, so
        polarity-dependent tape errors (+e / -e) cancel. Interior rows use the
        zero-phase `[1/4, 1/2, 1/4]` kernel (no vertical chroma shift vs. luma);
        edge rows with a single valid neighbour fall back to `[1/2, 1/2]`.
        Never mutates `buf` (the persistent per-row chroma store).
        """
        if len(valid_rows) < 2:
            return buf
        lim = float(_PAL_COMB_CORE_LIMIT)
        valid_set = set(valid_rows)
        out = buf.copy() if use_np else [list(row) for row in buf]
        np_mod = self._np
        for r in valid_rows:
            has_p = (r - 2) in valid_set
            has_n = (r + 2) in valid_set
            if not (has_p or has_n):
                continue
            if use_np:
                if has_p and has_n:
                    comb = 0.25 * buf[r - 2] + 0.50 * buf[r] + 0.25 * buf[r + 2]
                else:
                    comb = 0.5 * (buf[r - 2 if has_p else r + 2] + buf[r])
                out[r] = buf[r] + np_mod.clip(comb - buf[r], -lim, lim)
            else:
                cur = buf[r]
                if has_p and has_n:
                    comb_l = [0.25 * a + 0.50 * b + 0.25 * c for a, b, c in zip(buf[r - 2], cur, buf[r + 2])]
                else:
                    comb_l = self._blend_rows(buf[r - 2 if has_p else r + 2], cur, 0.5, 0.5)
                row_o = [0.0] * len(cur)
                for x, (cv, mv) in enumerate(zip(cur, comb_l)):
                    dv = mv - cv
                    row_o[x] = cv + (lim if dv > lim else (-lim if dv < -lim else dv))
                out[r] = row_o
        return out

    def _push_field_stdlib(self, ch_records: Sequence[Tuple[int, List[int], Any, Any, Any]]) -> bytes:
        W = self.geom.width
        H = self.geom.height
        tw = self.geom.tw
        n_tiles = self.geom.n_tiles
        color = self.header.color
        interlace = self.header.interlace

        fresh_mask = [False] * H
        fresh_Y_cur: List[List[float]] = [list(row) for row in self.Y_buf]

        for rec in ch_records:
            _fi, rows_ch, Y_rows, C_rows, valid_tile = rec
            for r_local, r_abs in enumerate(rows_ch):
                y_src = Y_rows[r_local]
                c_src = C_rows[r_local]
                vt_row = valid_tile[r_local]
                for ti in range(n_tiles):
                    x0, x1 = ti * tw, (ti + 1) * tw
                    if bool(vt_row[ti]):
                        fresh_Y_cur[r_abs][x0:x1] = y_src[x0:x1]
                        if color:
                            if r_abs % 2 == 0:
                                self.Cb_buf[r_abs][x0:x1] = c_src[x0:x1]
                            else:
                                self.Cr_buf[r_abs][x0:x1] = c_src[x0:x1]
                        fresh_mask[r_abs] = True
                        self.row_has_data[r_abs] = True
                    elif self.has_prev_Y[r_abs]:
                        fresh_Y_cur[r_abs][x0:x1] = self.prev_Y[r_abs][x0:x1]

        for r in range(H):
            if not self.row_has_data[r]:
                pr = next((k for k in range(r - 1, -1, -1) if fresh_mask[k] or self.row_has_data[k]), None)
                nr = next((k for k in range(r + 1, H) if fresh_mask[k] or self.row_has_data[k]), None)
                if pr is not None and nr is not None:
                    w_p = float(nr - r) / float(nr - pr)
                    fresh_Y_cur[r] = self._blend_rows(fresh_Y_cur[pr], fresh_Y_cur[nr], w_p, 1.0 - w_p)
                elif pr is not None:
                    fresh_Y_cur[r] = list(fresh_Y_cur[pr])
                elif nr is not None:
                    fresh_Y_cur[r] = list(fresh_Y_cur[nr])

        pal_alt = bool(self.header.pal_chroma_alt)
        cb_src: List[List[float]] = self.Cb_buf
        cr_src: List[List[float]] = self.Cr_buf
        if color:
            even_valid = [r for r in range(0, H, 2) if self.row_has_data[r]]
            odd_valid = [r for r in range(1, H, 2) if self.row_has_data[r]]
            if pal_alt:
                cb_src = self._pal_comb(self.Cb_buf, even_valid, use_np=False)
                cr_src = self._pal_comb(self.Cr_buf, odd_valid, use_np=False)

            Cb_out: List[List[float]] = [list(row) for row in cb_src]
            Cr_out: List[List[float]] = [list(row) for row in cr_src]
            if even_valid:
                for r in range(H):
                    if not (r % 2 == 0 and self.row_has_data[r]):
                        pr = max((k for k in even_valid if k <= r), default=None)
                        nr = min((k for k in even_valid if k >= r), default=None)
                        if pr is not None and nr is not None and pr != nr:
                            alpha = float(r - pr) / float(nr - pr)
                            Cb_out[r] = self._blend_rows(cb_src[pr], cb_src[nr], 1.0 - alpha, alpha)
                        elif pr is not None:
                            Cb_out[r] = list(cb_src[pr])
                        elif nr is not None:
                            Cb_out[r] = list(cb_src[nr])
            if odd_valid:
                for r in range(H):
                    if not (r % 2 == 1 and self.row_has_data[r]):
                        pr = max((k for k in odd_valid if k <= r), default=None)
                        nr = min((k for k in odd_valid if k >= r), default=None)
                        if pr is not None and nr is not None and pr != nr:
                            alpha = float(r - pr) / float(nr - pr)
                            Cr_out[r] = self._blend_rows(cr_src[pr], cr_src[nr], 1.0 - alpha, alpha)
                        elif pr is not None:
                            Cr_out[r] = list(cr_src[pr])
                        elif nr is not None:
                            Cr_out[r] = list(cr_src[nr])
        else:
            Cb_out = [list(row) for row in self.Cb_buf]
            Cr_out = [list(row) for row in self.Cr_buf]

        Y_disp: List[List[float]] = [list(row) for row in fresh_Y_cur]
        fresh_indices = [r for r, ok in enumerate(fresh_mask) if ok]
        if interlace > 1 and self.frame_count > 0 and len(fresh_indices) >= 2:
            diff_row: List[List[float]] = [[0.0] * W for _ in range(H)]
            hist_sum = 0.0
            hist_cnt = 0
            inv_w = 1.0 / float(max(1, W))
            for rf in fresh_indices:
                if self.has_prev_Y[rf]:
                    cur_r = fresh_Y_cur[rf]
                    prv_r = self.prev_Y[rf]
                    d_r = [abs(a - b) for a, b in zip(cur_r, prv_r)]
                    diff_row[rf] = d_r
                    hist_sum += sum(d_r) * inv_w
                    hist_cnt += 1
            field_motion_mean = (hist_sum / float(hist_cnt)) if hist_cnt > 0 else 0.0
            for r in range(H):
                if fresh_mask[r]:
                    continue
                pr = max((k for k in fresh_indices if k < r), default=None)
                nr = min((k for k in fresh_indices if k > r), default=None)
                if pr is not None and nr is not None:
                    alpha = float(r - pr) / float(nr - pr)
                    spatial = self._blend_rows(fresh_Y_cur[pr], fresh_Y_cur[nr], 1.0 - alpha, alpha)
                    dp = diff_row[pr]
                    dn = diff_row[nr]
                    d_loc = [a if a >= b else b for a, b in zip(dp, dn)]
                else:
                    nb = pr if pr is not None else nr
                    assert nb is not None
                    spatial = fresh_Y_cur[nb]
                    d_loc = diff_row[nb]
                cur_r = fresh_Y_cur[r]
                out_r = [0.0] * W
                for x in range(W):
                    raw_w = (d_loc[x] - 0.04) * 10.0
                    w = 0.0 if raw_w <= 0.0 else (1.0 if raw_w >= 1.0 else raw_w)
                    out_r[x] = w * spatial[x] + (1.0 - w) * cur_r[x]
                Y_disp[r] = out_r
            if color and field_motion_mean > 0.16:
                for r in range(H):
                    y_r = Y_disp[r]
                    cb_r = Cb_out[r]
                    cr_r = Cr_out[r]
                    for x in range(W):
                        yv = y_r[x]
                        if yv > 0.88 or yv < 0.08:
                            cb_r[x] = 0.25 * cb_r[x] + 0.375
                            cr_r[x] = 0.25 * cr_r[x] + 0.375

        for rf in fresh_indices:
            self.prev_Y[rf] = list(self.Y_buf[rf]) if self.has_prev_Y[rf] else list(fresh_Y_cur[rf])
            self.has_prev_Y[rf] = True
        self.Y_buf = fresh_Y_cur
        self.frame_count += 1

        out = bytearray(H * W * 3)
        idx = 0
        if color:
            for r in range(H):
                y_r = Y_disp[r]
                cb_r = Cb_out[r]
                cr_r = Cr_out[r]
                for x in range(W):
                    y_val = y_r[x]
                    cb = cb_r[x] - 0.5
                    cr = cr_r[x] - 0.5
                    rr = y_val + 1.402 * cr
                    gg = y_val - 0.344136 * cb - 0.714136 * cr
                    bb = y_val + 1.772 * cb
                    out[idx] = 0 if rr <= 0.0 else (255 if rr >= 1.0 else int(rr * 255.0 + 0.5))
                    out[idx + 1] = 0 if gg <= 0.0 else (255 if gg >= 1.0 else int(gg * 255.0 + 0.5))
                    out[idx + 2] = 0 if bb <= 0.0 else (255 if bb >= 1.0 else int(bb * 255.0 + 0.5))
                    idx += 3
        else:
            for r in range(H):
                y_r = Y_disp[r]
                for x in range(W):
                    y_val = y_r[x]
                    px = 0 if y_val <= 0.0 else (255 if y_val >= 1.0 else int(y_val * 255.0 + 0.5))
                    out[idx] = px
                    out[idx + 1] = px
                    out[idx + 2] = px
                    idx += 3
        return bytes(out)


# ---------------------------------------------------------------------
# Pure-Stdlib VBI Digital Audio Codec (4-bit IMA-ADPCM / 8-bit u-Law + PRBS + CRC-16)
# ---------------------------------------------------------------------

_IMA_INDEX_TABLE: Tuple[int, ...] = (
    -1, -1, -1, -1, 2, 4, 6, 8,
    -1, -1, -1, -1, 2, 4, 6, 8,
)

_IMA_STEP_TABLE: Tuple[int, ...] = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31,
    34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143,
    157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658,
    724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024,
    3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899,
    15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
)


def _prbs_mask_bits(n_bits: int) -> List[int]:
    """Deterministic 16-bit LFSR scrambler to keep VBI NRZ waveforms DC-balanced."""
    lfsr = 0xA55A
    out = [0] * int(n_bits)
    for i in range(int(n_bits)):
        bit = ((lfsr >> 0) ^ (lfsr >> 2) ^ (lfsr >> 3) ^ (lfsr >> 5)) & 1
        out[i] = lfsr & 1
        lfsr = ((lfsr >> 1) | (bit << 15)) & 0xFFFF
    return out


def _linear_to_ulaw_byte(sample_i16: int) -> int:
    sign = 0x80 if sample_i16 < 0 else 0
    mag = -sample_i16 if sample_i16 < 0 else sample_i16
    if mag > 32635:
        mag = 32635
    mag += 0x84
    exp = 7
    mask = 0x4000
    while exp > 0 and (mag & mask) == 0:
        exp -= 1
        mask >>= 1
    mant = (mag >> (exp + 3)) & 0x0F
    return (~(sign | (exp << 4) | mant)) & 0xFF


def _ulaw_byte_to_linear(u_byte: int) -> int:
    u = (~int(u_byte)) & 0xFF
    sign = u & 0x80
    exp = (u >> 4) & 0x07
    mant = u & 0x0F
    mag = (((mant << 3) + 0x84) << exp) - 0x84
    return -mag if sign else mag


def encode_vbi_audio_field_waves(
    pcm_block: Sequence[float],
    audio_code: int,
    channels: int,
    amp: float = 0.62,
) -> List[List[float]]:
    """
    Encode `pcm_block` (at `AUDIO_CODE_META[audio_code][2]` Hz) into CRC-16
    protected, PRBS-scrambled bipolar NRZ waveforms (`2` samples/bit + `8`-sample
    guard margins) split evenly across `channels` tracks.
    """
    meta = AUDIO_CODE_META.get(int(audio_code))
    if meta is None or int(audio_code) < AUDIO_CODE_VBI_ADPCM_4K:
        return [[] for _ in range(max(1, int(channels)))]

    codec_kind = meta[3]
    n_ch = max(1, min(2, int(channels)))
    blk = max(16, len(pcm_block))
    pcm_i16 = [
        max(-32767, min(32767, int(round(float(pcm_block[i] if i < len(pcm_block) else 0.0) * 32767.0))))
        for i in range(blk)
    ]

    if codec_kind == "adpcm":
        pred = pcm_i16[0]
        max_delta = max((abs(pcm_i16[i] - pcm_i16[i - 1]) for i in range(1, blk)), default=0) // 4
        idx = 0
        while idx < 80 and _IMA_STEP_TABLE[idx] < max_delta:
            idx += 1
        nibbles: List[int] = [0] * blk
        cur_pred = pred
        cur_idx = idx
        for i, s in enumerate(pcm_i16):
            step = _IMA_STEP_TABLE[cur_idx]
            diff = s - cur_pred
            nib = 8 if diff < 0 else 0
            if diff < 0:
                diff = -diff
            vpdiff = step >> 3
            if diff >= step:
                nib |= 4
                diff -= step
                vpdiff += step
            if diff >= (step >> 1):
                nib |= 2
                diff -= step >> 1
                vpdiff += step >> 1
            if diff >= (step >> 2):
                nib |= 1
                vpdiff += step >> 2
            cur_pred = max(-32768, cur_pred - vpdiff) if (nib & 8) else min(32767, cur_pred + vpdiff)
            cur_idx = max(0, min(88, cur_idx + _IMA_INDEX_TABLE[nib]))
            nibbles[i] = nib
        n_nib_bytes = (blk + 1) // 2
        nib_bytes = bytearray(n_nib_bytes)
        for bi in range(n_nib_bytes):
            hi_n = nibbles[2 * bi]
            lo_n = nibbles[2 * bi + 1] if (2 * bi + 1) < blk else 0
            nib_bytes[bi] = ((hi_n & 0x0F) << 4) | (lo_n & 0x0F)
        body = struct.pack("<hB", int(pred), int(idx)) + bytes(nib_bytes)
    else:
        body = bytes(_linear_to_ulaw_byte(s) for s in pcm_i16)

    pkt = body + struct.pack("<H", crc16_ccitt(body))
    raw_bits = [(byte >> (7 - bi)) & 1 for byte in pkt for bi in range(8)]
    mask = _prbs_mask_bits(len(raw_bits))
    scr_bits = [rb ^ mb for rb, mb in zip(raw_bits, mask)]

    bits_per_ch = int(math.ceil(len(scr_bits) / float(n_ch)))
    total_padded = bits_per_ch * n_ch
    if len(scr_bits) < total_padded:
        scr_bits.extend([0] * (total_padded - len(scr_bits)))

    a_hi = float(amp)
    a_lo = -a_hi
    guard = [0.0] * 8
    waves: List[List[float]] = []
    for ch_i in range(n_ch):
        ch_bits = scr_bits[ch_i * bits_per_ch : (ch_i + 1) * bits_per_ch]
        w = list(guard)
        for b in ch_bits:
            val = a_hi if b else a_lo
            w.append(val)
            w.append(val)
        w.extend(guard)
        waves.append(w)
    return waves


def decode_vbi_audio_field_waves(
    vbi_ch_waves: Sequence[Sequence[float]],
    audio_code: int,
    expected_samples: int,
    prev_tail: float = 0.0,
) -> Tuple[List[float], bool]:
    """
    Decode one field's VBI audio waveform slices across active channels.
    Returns `(float_samples[-1..+1], crc_ok)`; on CRC mismatch applies smooth decay
    comfort concealment from `prev_tail` rather than emitting harsh bit-error clicks.
    """
    blk = max(16, int(expected_samples))
    meta = AUDIO_CODE_META.get(int(audio_code))
    if meta is None or int(audio_code) < AUDIO_CODE_VBI_ADPCM_4K or not vbi_ch_waves:
        return [float(prev_tail) * (0.94 ** i) for i in range(blk)], False

    codec_kind = meta[3]
    n_ch = len(vbi_ch_waves)
    body_len = (3 + ((blk + 1) // 2)) if codec_kind == "adpcm" else blk
    pkt_bytes_len = body_len + 2
    total_bits = pkt_bytes_len * 8
    bits_per_ch = int(math.ceil(total_bits / float(n_ch)))

    rx_bits: List[int] = []
    for ch_wave in vbi_ch_waves:
        need = 8 + bits_per_ch * 2
        if len(ch_wave) < need:
            return [float(prev_tail) * (0.94 ** i) for i in range(blk)], False
        interior = ch_wave[8 : 8 + bits_per_ch * 2]
        dc = sum(interior) / float(len(interior))
        for bi in range(bits_per_ch):
            val = 0.5 * (float(interior[2 * bi]) + float(interior[2 * bi + 1])) - dc
            rx_bits.append(1 if val >= 0.0 else 0)

    scr_bits = rx_bits[:total_bits]
    mask = _prbs_mask_bits(total_bits)
    plain_bits = [sb ^ mb for sb, mb in zip(scr_bits, mask)]
    pkt = bytearray(pkt_bytes_len)
    for byte_i in range(pkt_bytes_len):
        val = 0
        off = byte_i * 8
        for k_b in range(8):
            val = (val << 1) | plain_bits[off + k_b]
        pkt[byte_i] = val

    body = bytes(pkt[:-2])
    crc_got = struct.unpack_from("<H", pkt, len(body))[0]
    if crc16_ccitt(body) != crc_got:
        return [float(prev_tail) * (0.94 ** i) for i in range(blk)], False

    out = [0.0] * blk
    inv = 1.0 / 32768.0
    if codec_kind == "adpcm":
        cur_pred, cur_idx = struct.unpack_from("<hB", body, 0)
        cur_idx = max(0, min(88, cur_idx))
        nib_data = body[3:]
        for i in range(blk):
            byte_v = nib_data[i // 2]
            nib = ((byte_v >> 4) & 0x0F) if (i % 2 == 0) else (byte_v & 0x0F)
            step = _IMA_STEP_TABLE[cur_idx]
            vpdiff = step >> 3
            if nib & 4:
                vpdiff += step
            if nib & 2:
                vpdiff += step >> 1
            if nib & 1:
                vpdiff += step >> 2
            cur_pred = max(-32768, cur_pred - vpdiff) if (nib & 8) else min(32767, cur_pred + vpdiff)
            cur_idx = max(0, min(88, cur_idx + _IMA_INDEX_TABLE[nib]))
            s = float(cur_pred) * inv
            out[i] = -0.98 if s < -0.98 else (0.98 if s > 0.98 else s)
    else:
        for i in range(blk):
            s = float(_ulaw_byte_to_linear(body[i])) * inv
            out[i] = -0.98 if s < -0.98 else (0.98 if s > 0.98 else s)
    return out, True


def float_samples_to_pcm16_48k_bytes(
    samples: Sequence[float],
    src_sr: int,
    target_n_48k: int,
    gain: float = 1.0,
) -> bytes:
    """Resample float [-1..1] mono audio from `src_sr` to `target_n_48k` @ 48 kHz PCM16 LE."""
    n_dst = max(0, int(target_n_48k))
    if n_dst <= 0 or not samples:
        return b""
    np_mod = _try_import_numpy()
    if np_mod is not None:
        arr = np_mod.asarray(samples, dtype=np_mod.float64)
        if len(arr) != n_dst:
            xp = np_mod.arange(len(arr), dtype=np_mod.float64)
            x_new = np_mod.linspace(0.0, float(max(0, len(arr) - 1)), n_dst)
            arr = np_mod.interp(x_new, xp, arr)
        if abs(float(gain) - 1.0) > 1e-4:
            arr = np_mod.tanh(arr * float(gain) * 1.15) / math.tanh(1.15)
        pcm = np_mod.clip(np_mod.round(arr * 32767.0), -32767, 32767).astype("<i2")
        return pcm.tobytes()

    n_in = len(samples)
    out = array.array("h", [0]) * n_dst
    step = float(max(0, n_in - 1)) / float(max(1, n_dst - 1))
    g = float(gain)
    soft_k = g * 1.15
    inv_norm = 1.0 / math.tanh(1.15)
    for i in range(n_dst):
        pos = i * step
        i0 = int(pos)
        i1 = i0 + 1 if i0 + 1 < n_in else i0
        frac = pos - i0
        val = float(samples[i0]) * (1.0 - frac) + float(samples[i1]) * frac
        if abs(g - 1.0) > 1e-4:
            val = math.tanh(val * soft_k) * inv_norm
        iv = int(round(val * 32767.0))
        out[i] = -32767 if iv < -32767 else (32767 if iv > 32767 else iv)
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


# ---------------------------------------------------------------------
# 90-deg DQPSK & 180-deg DBPSK VBI Digital Packet Modem (Test #4 Win)
# ---------------------------------------------------------------------

_VBI_GUARD_SAMPLES: int = 16
_VBI_DBPSK_ANGLES: Tuple[float, float] = (0.0, math.pi)
_VBI_DQPSK_ANGLES: Tuple[float, ...] = (
    math.pi * 0.25,
    math.pi * 0.75,
    math.pi * 1.25,
    math.pi * 1.75,
)
_VBI_DQPSK_BITS: Tuple[Tuple[int, int], ...] = (
    (0, 0),
    (0, 1),
    (1, 1),
    (1, 0),
)
_VBI_DQPSK_BITPAIR_TO_IDX: Dict[Tuple[int, int], int] = {
    pair: idx for idx, pair in enumerate(_VBI_DQPSK_BITS)
}


def vbi_dpsk_packet_samples(
    payload_bytes_len: int = VBI_DATA_PAYLOAD_BYTES,
    mode: int = VBI_MOD_DQPSK,
    sr: int = SAMPLE_RATE,
) -> int:
    """Total audio sample length of one modulated VBI data packet + guards."""
    m = int(mode) if int(mode) in VBI_MOD_META else VBI_MOD_FSK
    sym_rate = float(VBI_MOD_META[m][3])
    sps = max(6, int(round(float(sr) / sym_rate)))
    n_bits = (max(1, int(payload_bytes_len)) + 2) * 8
    bps = 2 if m == VBI_MOD_DQPSK else 1
    n_pre = 8 if m == VBI_MOD_FSK else 16
    n_syms = (n_bits + bps - 1) // bps
    return (2 * _VBI_GUARD_SAMPLES) + (n_pre + n_syms) * sps


def modulate_vbi_dpsk_packet(
    payload: bytes,
    mode: int = VBI_MOD_DQPSK,
    sr: int = SAMPLE_RATE,
    amp: float = 0.72,
) -> List[float]:
    """
    Modulate `payload` + CRC-16 (<H) using:
      - `VBI_MOD_DQPSK` (2): 90 deg pi/4-DQPSK @ 4800 Hz, 1200 sym/s = 2.4 kbps (Type II/IV)
      - `VBI_MOD_DBPSK` (1): 180 deg DBPSK @ 2400 Hz, 1200 sym/s = 1.2 kbps (Type I)
      - `VBI_MOD_FSK`   (0): Continuous-phase BFSK @ 2400 Hz, 600 sym/s = 0.6 kbps (Worn/Legacy)
    """
    m = int(mode) if int(mode) in VBI_MOD_META else VBI_MOD_FSK
    _, _, carrier_hz, sym_rate, _ = VBI_MOD_META[m]
    sps = max(6, int(round(float(sr) / sym_rate)))
    eff_sym_rate = float(sr) / float(sps)

    data = bytes(payload)
    pkt = data + struct.pack("<H", crc16_ccitt(data))
    tx_bits = [(byte >> (7 - bi)) & 1 for byte in pkt for bi in range(8)]
    guard = [0.0] * _VBI_GUARD_SAMPLES
    out = list(guard)

    if m == VBI_MOD_FSK:
        f0 = max(600.0, carrier_hz - 0.55 * eff_sym_rate)
        f1 = min(0.42 * float(sr), carrier_hz + 0.55 * eff_sym_rate)
        all_bits = [1, 0, 1, 0, 1, 0, 1, 0] + tx_bits
        ph = 0.0
        scale = 2.0 * math.pi / float(sr)
        for b in all_bits:
            w = scale * (f1 if b else f0)
            for _ in range(sps):
                out.append(float(amp) * math.sin(ph))
                ph += w
        out.extend(guard)
        return out

    # Shaped Hann pulse matching Test #4 raised-window PSK burst
    pulse = [0.5 * (1.0 - math.cos(2.0 * math.pi * (k + 1) / float(sps + 1))) for k in range(sps)]
    pk_p = max(pulse) + 1e-9
    pulse = [v / pk_p for v in pulse]

    # 16-symbol +1+0j training preamble for AGC & carrier phase/freq estimation
    syms_re_im: List[Tuple[float, float]] = [(1.0, 0.0)] * 16
    abs_ang = 0.0
    if m == VBI_MOD_DQPSK:
        if len(tx_bits) % 2 != 0:
            tx_bits.append(0)
        for bi in range(0, len(tx_bits), 2):
            idx = _VBI_DQPSK_BITPAIR_TO_IDX[(tx_bits[bi], tx_bits[bi + 1])]
            abs_ang += _VBI_DQPSK_ANGLES[idx]
            syms_re_im.append((math.cos(abs_ang), math.sin(abs_ang)))
    else:
        for b in tx_bits:
            abs_ang += _VBI_DBPSK_ANGLES[b & 1]
            syms_re_im.append((math.cos(abs_ang), math.sin(abs_ang)))

    w_c = 2.0 * math.pi * float(carrier_hz) / float(sr)
    sample_idx = 0
    for c_re, c_im in syms_re_im:
        for k_s in range(sps):
            env = pulse[k_s]
            ang = w_c * float(sample_idx)
            out.append(float(amp) * env * (c_re * math.cos(ang) - c_im * math.sin(ang)))
            sample_idx += 1

    out.extend(guard)
    return out


def demodulate_vbi_dpsk_packet(
    rx: Sequence[float],
    expected_payload_len: int = VBI_DATA_PAYLOAD_BYTES,
    mode: int = VBI_MOD_DQPSK,
    sr: int = SAMPLE_RATE,
    speed_hint: float = 1.0,
) -> Tuple[Optional[bytes], bool, float]:
    """
    Demodulate a received VBI digital packet (`DQPSK`, `DBPSK`, or `FSK`).
    Returns `(payload_bytes_or_None, crc_ok, phase_rms_deg)`.
    """
    m = int(mode) if int(mode) in VBI_MOD_META else VBI_MOD_FSK
    _, _, carrier_hz, sym_rate, _ = VBI_MOD_META[m]
    sp = max(0.75, min(1.25, float(speed_hint)))
    sps = max(6, int(round(float(sr) / sym_rate)))
    eff_sym_rate = float(sr) / float(sps)
    eff_sps = float(sps) / sp

    exp_len = max(1, int(expected_payload_len))
    n_bits = (exp_len + 2) * 8
    n_pre = 8 if m == VBI_MOD_FSK else 16
    bps = 2 if m == VBI_MOD_DQPSK else 1
    n_data_syms = (n_bits + bps - 1) // bps
    min_need = int((_VBI_GUARD_SAMPLES + (n_pre + n_data_syms) * sps * 0.85) / sp)
    n_rx = len(rx)
    if n_rx < max(32, min_need):
        return None, False, 180.0

    p0_nom = float(_VBI_GUARD_SAMPLES) / sp
    rx_f = [float(v) for v in rx]

    if m == VBI_MOD_FSK:
        f0_rx = max(400.0, carrier_hz - 0.55 * eff_sym_rate) * sp
        f1_rx = min(0.45 * float(sr), carrier_hz + 0.55 * eff_sym_rate) * sp
        w_f = max(4, int(round(eff_sps)))
        soft = [0.0] * n_rx
        c0_re, c0_im = [0.0] * (n_rx + 1), [0.0] * (n_rx + 1)
        c1_re, c1_im = [0.0] * (n_rx + 1), [0.0] * (n_rx + 1)
        w0 = 2.0 * math.pi * f0_rx / float(sr)
        w1 = 2.0 * math.pi * f1_rx / float(sr)
        for i, xv in enumerate(rx_f):
            a0 = w0 * i
            a1 = w1 * i
            c0_re[i + 1] = c0_re[i] + xv * math.cos(a0)
            c0_im[i + 1] = c0_im[i] - xv * math.sin(a0)
            c1_re[i + 1] = c1_re[i] + xv * math.cos(a1)
            c1_im[i + 1] = c1_im[i] - xv * math.sin(a1)
        half_l = w_f // 2
        half_r = w_f - half_l
        for i in range(n_rx):
            a = 0 if i < half_l else i - half_l
            b = n_rx if i + half_r > n_rx else i + half_r
            e0 = math.hypot(c0_re[b] - c0_re[a], c0_im[b] - c0_im[a])
            e1 = math.hypot(c1_re[b] - c1_re[a], c1_im[b] - c1_im[a])
            soft[i] = (e1 - e0) / float(max(1, b - a))

        pre_ref = (1.0, -1.0, 1.0, -1.0, 1.0, -1.0, 1.0, -1.0)
        best_off, best_corr = 0.0, -1e18
        for step_i in range(-8, 9):
            d_s = (step_i / 8.0) * eff_sps
            sc = 0.0
            for k_i in range(8):
                idx_s = int(round(p0_nom + 0.5 * eff_sps + d_s + k_i * eff_sps))
                if 0 <= idx_s < n_rx:
                    sc += pre_ref[k_i] * soft[idx_s]
            if sc > best_corr:
                best_corr = sc
                best_off = d_s

        data0 = p0_nom + 0.5 * eff_sps + best_off + 8.0 * eff_sps
        bit_off = 0.0
        prev_s = 0.0
        rx_bits: List[int] = []
        for bi in range(n_bits):
            cur_pos = data0 + bi * eff_sps + bit_off
            idx_s = 0 if int(round(cur_pos)) < 0 else (n_rx - 1 if int(round(cur_pos)) >= n_rx else int(round(cur_pos)))
            cs = soft[idx_s]
            rx_bits.append(1 if cs >= 0.0 else 0)
            if bi > 0 and (cs >= 0.0) != (prev_s >= 0.0):
                m_lo = max(0, int(round(cur_pos - 0.85 * eff_sps)))
                m_hi = min(n_rx - 1, int(round(cur_pos - 0.15 * eff_sps)))
                if m_hi > m_lo:
                    zc_i = min(range(m_lo, m_hi + 1), key=lambda idx: abs(soft[idx]))
                    err_t = float(zc_i) - (cur_pos - 0.5 * eff_sps)
                    d_off = max(-0.20 * eff_sps, min(0.20 * eff_sps, 0.15 * err_t))
                    bit_off = max(-1.8 * eff_sps, min(1.8 * eff_sps, bit_off + d_off))
            prev_s = cs
        ph_rms = 0.0
    else:
        f_rx = float(carrier_hz) * sp
        w_rx = 2.0 * math.pi * f_rx / float(sr)
        bb_re = [0.0] * n_rx
        bb_im = [0.0] * n_rx
        np_mod = _try_import_numpy()
        sp_sig = None
        if np_mod is not None:
            try:
                from scipy import signal as sp_sig  # type: ignore
            except Exception:
                sp_sig = None

        if np_mod is not None and sp_sig is not None:
            arr_rx = np_mod.asarray(rx_f, dtype=np_mod.float64)
            t_r = np_mod.arange(n_rx, dtype=np_mod.float64) / float(sr)
            bb_raw = arr_rx * np_mod.exp(-1j * 2.0 * math.pi * f_rx * t_r)
            lp_f = min(0.45 * float(sr), max(800.0, eff_sym_rate * 1.15))
            sos = sp_sig.butter(3, lp_f, btype="lowpass", fs=sr, output="sos")
            bb_c = (sp_sig.sosfiltfilt(sos, np_mod.real(bb_raw)) + 1j * sp_sig.sosfiltfilt(sos, np_mod.imag(bb_raw))) * 2.0
            bb_re = bb_c.real.tolist()
            bb_im = bb_c.imag.tolist()
        else:
            raw_re = [rx_f[i] * math.cos(w_rx * i) * 2.0 for i in range(n_rx)]
            raw_im = [-rx_f[i] * math.sin(w_rx * i) * 2.0 for i in range(n_rx)]
            w_lp = max(3, int(round(0.42 * eff_sps)) | 1)
            half_lp = w_lp // 2
            # 2-pass symmetric boxcar (= triangular zero-phase baseband LPF)
            for _pass in range(2):
                pre_re = [0.0] * (n_rx + 1)
                pre_im = [0.0] * (n_rx + 1)
                ar = ai = 0.0
                for k in range(n_rx):
                    ar += raw_re[k]
                    ai += raw_im[k]
                    pre_re[k + 1] = ar
                    pre_im[k + 1] = ai
                nxt_re = [0.0] * n_rx
                nxt_im = [0.0] * n_rx
                for k in range(n_rx):
                    a = 0 if k < half_lp else k - half_lp
                    b = n_rx if k + half_lp + 1 > n_rx else k + half_lp + 1
                    inv_cnt = 1.0 / float(b - a)
                    nxt_re[k] = (pre_re[b] - pre_re[a]) * inv_cnt
                    nxt_im[k] = (pre_im[b] - pre_im[a]) * inv_cnt
                raw_re, raw_im = nxt_re, nxt_im
            bb_re, bb_im = raw_re, raw_im

        best_t_off = 0.0
        best_e = -1.0
        for step_i in range(-4, 5):
            d_s = (step_i / 8.0) * eff_sps
            e_sum = 0.0
            for k_i in range(2, n_pre - 1):
                c_lo = max(0, int(round(p0_nom + d_s + (k_i + 0.25) * eff_sps)))
                c_hi = min(n_rx, int(round(p0_nom + d_s + (k_i + 0.75) * eff_sps)))
                if c_hi > c_lo:
                    cnt = float(c_hi - c_lo)
                    mr = sum(bb_re[c_lo:c_hi]) / cnt
                    mi = sum(bb_im[c_lo:c_hi]) / cnt
                    e_sum += math.hypot(mr, mi)
            if e_sum > best_e:
                best_e = e_sum
                best_t_off = d_s
        sym0 = p0_nom + best_t_off

        def _sample_sym(k_idx: float, t_off: float = 0.0) -> Tuple[float, float]:
            c_lo = max(0, int(round(sym0 + t_off + (k_idx + 0.25) * eff_sps)))
            c_hi = min(n_rx, int(round(sym0 + t_off + (k_idx + 0.75) * eff_sps)))
            if c_hi <= c_lo:
                return 0.0, 0.0
            inv_cnt = 1.0 / float(c_hi - c_lo)
            return sum(bb_re[c_lo:c_hi]) * inv_cnt, sum(bb_im[c_lo:c_hi]) * inv_cnt

        pre_vals = [_sample_sym(float(k_i)) for k_i in range(2, n_pre)]
        mag_ref = max(1e-6, sum(math.hypot(r, im) for r, im in pre_vals) / float(max(1, len(pre_vals))))
        diff_re = diff_im = 0.0
        for k_i in range(len(pre_vals) - 1):
            r0, i0 = pre_vals[k_i]
            r1, i1 = pre_vals[k_i + 1]
            diff_re += r1 * r0 + i1 * i0
            diff_im += i1 * r0 - r1 * i0
        freq_step = math.atan2(diff_im, diff_re) if math.hypot(diff_re, diff_im) > 1e-6 else 0.0

        prev_r, prev_i = pre_vals[-1]
        pmag = max(1e-6, math.hypot(prev_r, prev_i))
        prev_r /= pmag
        prev_i /= pmag

        sym_t_off = 0.0
        rx_bits = []
        pe_sq = 0.0
        const_angles = _VBI_DQPSK_ANGLES if m == VBI_MOD_DQPSK else _VBI_DBPSK_ANGLES
        const_pts = [(math.cos(a), math.sin(a)) for a in const_angles]

        for s_i in range(n_data_syms):
            k_f = float(n_pre + s_i)
            zr, zi = _sample_sym(k_f, sym_t_off)
            zr /= mag_ref
            zi /= mag_ref
            rot_a = -freq_step * float(s_i + 1)
            ca, sa = math.cos(rot_a), math.sin(rot_a)
            rr = zr * ca - zi * sa
            ri = zr * sa + zi * ca

            ze_r, ze_i = _sample_sym(k_f, sym_t_off - 0.25 * eff_sps)
            zl_r, zl_i = _sample_sym(k_f, sym_t_off + 0.25 * eff_sps)
            ze = math.hypot(ze_r, ze_i)
            zl = math.hypot(zl_r, zl_i)
            if ze + zl > 1e-6:
                nudge = 0.12 * eff_sps * (zl - ze) / (ze + zl)
                d_t = max(-0.25 * eff_sps, min(0.25 * eff_sps, nudge))
                sym_t_off = max(-1.8 * eff_sps, min(1.8 * eff_sps, sym_t_off + d_t))

            # Differential product: current * conj(previous) cancels slow carrier wow
            dr = rr * prev_r + ri * prev_i
            di = ri * prev_r - rr * prev_i
            dmag = math.hypot(dr, di)
            if dmag > 1e-6:
                dr /= dmag
                di /= dmag
            prev_r, prev_i = rr, ri

            best_k = 0
            best_dot = -1e18
            for k_c, (cr_c, ci_c) in enumerate(const_pts):
                dot = dr * cr_c + di * ci_c
                if dot > best_dot:
                    best_dot = dot
                    best_k = k_c

            true_a = const_angles[best_k]
            got_a = math.atan2(di, dr)
            d_ang = math.degrees(math.atan2(math.sin(got_a - true_a), math.cos(got_a - true_a)))
            pe_sq += d_ang * d_ang

            if m == VBI_MOD_DQPSK:
                b0, b1 = _VBI_DQPSK_BITS[best_k]
                rx_bits.append(b0)
                rx_bits.append(b1)
            else:
                rx_bits.append(best_k & 1)

        ph_rms = math.sqrt(pe_sq / float(max(1, n_data_syms)))

    pkt_len = exp_len + 2
    out_bytes = bytearray(pkt_len)
    for byte_i in range(pkt_len):
        val = 0
        off = byte_i * 8
        for k_b in range(8):
            val = (val << 1) | (rx_bits[off + k_b] & 1 if off + k_b < len(rx_bits) else 0)
        out_bytes[byte_i] = val

    body = bytes(out_bytes[:exp_len])
    crc_got = struct.unpack_from("<H", out_bytes, exp_len)[0]
    crc_ok = crc16_ccitt(body) == crc_got
    return (body if crc_ok else None), crc_ok, round(ph_rms, 2)
