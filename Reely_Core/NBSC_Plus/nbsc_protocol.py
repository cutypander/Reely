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

# 3-bit Audio / VBI Digital Mode Flag packed in N2 FSK header (`audio_code`, 0..7)
AUDIO_CODE_NONE: int = 0
AUDIO_CODE_SPLIT_ANALOG: int = 1
AUDIO_CODE_VBI_ADPCM_4K: int = 2
AUDIO_CODE_VBI_ADPCM_6K: int = 3
AUDIO_CODE_VBI_ADPCM_8K: int = 4
AUDIO_CODE_VBI_ULAW_6K: int = 5
AUDIO_CODE_VBI_DATA_PACKET: int = 6
AUDIO_CODE_MOVIE_FDM: int = 7

# 2-bit Movie Mode FDM Audio Flags (packed in bits 13..14 when movie_mode=True & audio_code=7)
MOVIE_AUDIO_4K: int = 0
MOVIE_AUDIO_4K_GUARDED: int = 1
MOVIE_AUDIO_5K: int = 2
MOVIE_AUDIO_V2: int = 3

MOVIE_V2_WEAVE_HORIZONTAL_2P: int = 0
MOVIE_V2_WEAVE_PROGRESSIVE: int = 1
MOVIE_V2_WEAVE_QUINCUNX: int = 2
MOVIE_V2_WEAVE_4PHASE: int = 3

MOVIE_V2_WEAVE_LABELS: Dict[int, str] = {
    MOVIE_V2_WEAVE_HORIZONTAL_2P: "Horizontal 2-Phase",
    MOVIE_V2_WEAVE_PROGRESSIVE: "Progressive",
    MOVIE_V2_WEAVE_QUINCUNX: "Quincunx",
    MOVIE_V2_WEAVE_4PHASE: "4-Phase",
}

CDDA_SAMPLE_RATE: int = 44100

MOVIE_V2_PROFILE_LABELS: Dict[int, str] = {
    0: "Type I Ferric",
    1: "Type II Chrome",
    2: "Type IV Metal",
    3: "CD_AUDIO (44.1 kHz)",
}

# profile_id -> (field_samples, vs_samples, hdr_samples, nom_line, act_y, act_c)
MOVIE_V2_PROFILE_GEOM: Dict[int, Tuple[int, int, int, int, int, int]] = {
    0: (9650, 96, 424, 152, 120, 12),   # TYPE_I_FERRIC  (4.974093 fps @ 48 kHz)
    1: (6248, 80, 340, 97, 72, 9),      # TYPE_II_CHROME (7.682458 fps @ 48 kHz)
    2: (5260, 72, 260, 82, 58, 8),      # TYPE_IV_METAL  (9.125475 fps @ 48 kHz)
    3: (5020, 72, 260, 78, 54, 8),      # CD_AUDIO       (8.784861 fps @ 44.1 kHz)
}

MOVIE_V2_PROFILE_GEOM_96: Dict[int, Tuple[int, int, int, int, int, int]] = {
    0: (9890, 96, 664, 152, 120, 12),   # TYPE_I_FERRIC  96-tile (4.853387 fps @ 48 kHz)
    1: (6440, 80, 532, 97, 72, 9),      # TYPE_II_CHROME 96-tile (7.453416 fps @ 48 kHz)
    2: (5404, 72, 404, 82, 58, 8),      # TYPE_IV_METAL  96-tile (8.882309 fps @ 48 kHz)
    3: (5164, 72, 404, 78, 54, 8),      # CD_AUDIO       96-tile (8.539892 fps @ 44.1 kHz)
}


def pack_movie_v2_n_tiles(profile_id: int, weave_pattern: int = 0) -> int:
    """Pack `(profile_id 0..2, weave_pattern 0..3)` into 4-bit `n_tiles` (`1..15`)."""
    pid = int(profile_id)
    wp = int(weave_pattern)
    if not (0 <= pid <= 2):
        raise ValueError(f"Movie Mode v2 profile_id must be in 0..2, got {profile_id!r}")
    if not (0 <= wp <= 3):
        raise ValueError(f"Movie Mode v2 weave_pattern must be in 0..3, got {weave_pattern!r}")
    return (wp << 2) | (pid + 1)


def unpack_movie_v2_n_tiles(n_tiles: int) -> Tuple[int, int]:
    """Unpack Movie Mode v2 `n_tiles` nibble into `(profile_id, weave_pattern)`."""
    raw = int(n_tiles) & 0x0F
    p_code = raw & 0x03
    if p_code not in (1, 2, 3):
        raise ValueError(f"Invalid packed Movie Mode v2 n_tiles={n_tiles!r} (profile_code={p_code})")
    return (p_code - 1), ((raw >> 2) & 0x03)

MOVIE_AUDIO_ORDER: Tuple[str, ...] = ("fdm_4k", "fdm_4k_guarded", "fdm_5k")
MOVIE_AUDIO_DEFAULT: str = "fdm_4k_guarded"
MOVIE_AUDIO_LABELS: Dict[str, str] = {
    "fdm_4k": "4 kHz (Max Video BW)",
    "fdm_4k_guarded": "4 kHz Guarded (1 kHz Barrier)",
    "fdm_5k": "5 kHz (Full Warm Audio)",
}
MOVIE_AUDIO_KEY_TO_CODE: Dict[str, int] = {
    "fdm_4k": MOVIE_AUDIO_4K,
    "fdm_4k_guarded": MOVIE_AUDIO_4K_GUARDED,
    "fdm_5k": MOVIE_AUDIO_5K,
}
MOVIE_AUDIO_CODE_TO_KEY: Dict[int, str] = {v: k for k, v in MOVIE_AUDIO_KEY_TO_CODE.items()}
MOVIE_AUDIO_CODE_META: Dict[int, Dict[str, Any]] = {
    MOVIE_AUDIO_4K: {
        "key": "fdm_4k",
        "label": "4 kHz (Max Video BW)",
        "audio_lp_hz": 3900.0,
        "pilot_hz": 4050.0,
        "nom_audio_hz": 4000,
        "nom_video_lo_hz": 4000,
    },
    MOVIE_AUDIO_4K_GUARDED: {
        "key": "fdm_4k_guarded",
        "label": "4 kHz Guarded (1 kHz Barrier)",
        "audio_lp_hz": 3950.0,
        "pilot_hz": 5000.0,
        "nom_audio_hz": 4000,
        "nom_video_lo_hz": 5000,
    },
    MOVIE_AUDIO_5K: {
        "key": "fdm_5k",
        "label": "5 kHz (Full Warm Audio)",
        "audio_lp_hz": 4850.0,
        "pilot_hz": 5000.0,
        "nom_audio_hz": 5000,
        "nom_video_lo_hz": 5000,
    },
}


def normalize_movie_audio_mode(mode: Optional[str]) -> str:
    """Normalize a Movie Mode FDM audio selector key cleanly (pure-stdlib)."""
    key = str(mode or MOVIE_AUDIO_DEFAULT).strip().lower()
    if key in MOVIE_AUDIO_KEY_TO_CODE:
        return key
    return MOVIE_AUDIO_DEFAULT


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
    AUDIO_CODE_MOVIE_FDM: ("movie_fdm", "FDM Movie Audio", SAMPLE_RATE, "fdm"),
}

# 2-bit VBI Digital Phase Modulation Flag (Test #4 proven sweet spot, bits 13..14 of packed width)
VBI_MOD_FSK: int = 0
VBI_MOD_DBPSK: int = 1
VBI_MOD_DQPSK: int = 2
VBI_DATA_PAYLOAD_BYTES: int = 16

# NBSC+ Vision 3-Byte Dynamic Scene Metadata VBI Packet Constants
VISION_MAGIC: bytes = b"NV1"
VISION_AUDIO_TAG: int = 0x56  # 'V' tag preceding 3 Vision bytes in VBI audio trailer
VISION_PKT_BYTES: int = 8     # b"NV1" (3B) + Vision payload (3B) + CRC-16-CCITT (2B)
VISION_VBI_SAMPLES: int = 8 + VISION_PKT_BYTES * 8 * 2 + 8  # 144 samples (3.0 ms @ 48 kHz)
MOVIE_PREFRAME_SAMPLES: int = 176  # Fixed Channel 1 pre-frame Movie Mode header slot before Line 0 H-Sync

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
    vbi_vision_samples_per_ch: int = 0
    movie_preframe_samples: int = 0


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
    vision_vbi: bool = False
    movie_mode: bool = False

    @property
    def is_rotated_vertical(self) -> bool:
        return (int(self.aspect_flag) & 0x03) == ASPECT_9_16_ROTATED

    @property
    def aspect_label(self) -> str:
        return ASPECT_FLAG_LABELS.get(int(self.aspect_flag) & 0x03, "4:3")

    @property
    def is_movie_cinemascope(self) -> bool:
        """Flag (`2.39:1` cinemascope DAR) packed in bit 15 of `packed_w` when `movie_mode=True`."""
        return bool(self.movie_mode and self.vision_vbi)

    @property
    def output_width(self) -> int:
        if self.is_movie_mode_v2:
            return int(self.width)
        return int(self.width) * (2 if self.movie_mode else 1)

    def movie_dar_height(self, restore_dar: bool = True) -> int:
        """Compute restored display height from Movie Mode DAR (`160x60 -> 160x90 / 160x120 / 160x68`)."""
        h_tx = int(self.height)
        if self.is_movie_mode_v2:
            return h_tx
        if not self.movie_mode or not restore_dar:
            return h_tx
        out_w = self.output_width
        af = int(self.aspect_flag) & 0x03
        if self.is_movie_cinemascope:
            dar = 2.39
        elif af == ASPECT_4_3:
            dar = 4.0 / 3.0
        elif af in (ASPECT_16_9, ASPECT_9_16_ROTATED):
            dar = 16.0 / 9.0
        else:
            dar = 1.0
        raw_h = int(round((float(out_w) / dar) / 2.0)) * 2
        max_h = min(320, (int(round(float(h_tx) * 2.25)) // 2) * 2)
        target_h = max(h_tx, min(max_h, raw_h))
        return target_h if target_h > h_tx + 2 else h_tx

    def display_size(self, movie_restore_dar: bool = True) -> Tuple[int, int]:
        """Return `(display_width, display_height)` accounting for Movie Mode DAR restoration and 90° rotation."""
        out_w = self.output_width
        h_eff = self.movie_dar_height(restore_dar=movie_restore_dar)
        return (h_eff, out_w) if self.is_rotated_vertical else (out_w, h_eff)

    @property
    def display_width(self) -> int:
        return int(self.height) if self.is_rotated_vertical else self.output_width

    @property
    def display_height(self) -> int:
        return self.output_width if self.is_rotated_vertical else int(self.height)

    @property
    def is_movie_fdm(self) -> bool:
        return bool(self.movie_mode and int(self.audio_code) == AUDIO_CODE_MOVIE_FDM)

    @property
    def is_movie_mode_v2(self) -> bool:
        return bool(self.is_movie_fdm and int(self.vbi_mod_mode) == MOVIE_AUDIO_V2)

    @property
    def is_movie_v2_cd_audio(self) -> bool:
        return bool(self.is_movie_mode_v2 and int(self.chroma_div) == 4)

    @property
    def movie_v2_profile_id(self) -> int:
        if not self.is_movie_mode_v2:
            return 0
        if self.is_movie_v2_cd_audio:
            return 3
        return unpack_movie_v2_n_tiles(self.n_tiles)[0]

    @property
    def movie_v2_sample_rate(self) -> int:
        return CDDA_SAMPLE_RATE if self.is_movie_v2_cd_audio else SAMPLE_RATE

    @property
    def movie_v2_weave_pattern(self) -> int:
        return unpack_movie_v2_n_tiles(self.n_tiles)[1] if self.is_movie_mode_v2 else 0

    @property
    def movie_v2_bitmap_tiles(self) -> int:
        if not self.is_movie_mode_v2:
            return 0
        return 96 if int(self.spp_y) == 2 else 48

    @property
    def movie_v2_grid_dims(self) -> Tuple[int, int]:
        return (8, 12) if self.movie_v2_bitmap_tiles == 96 else (8, 6)

    @property
    def movie_v2_transport_mode(self) -> int:
        return int(self.spp_c) if self.is_movie_mode_v2 else 0

    @property
    def movie_v2_is_variable_fps(self) -> bool:
        return self.movie_v2_transport_mode in (2, 3, 4, 5, 6)

    @property
    def movie_v2_is_stereo(self) -> bool:
        return self.movie_v2_transport_mode in (4, 5, 6)

    @property
    def movie_fdm_code(self) -> int:
        vm = int(self.vbi_mod_mode)
        return vm if vm in MOVIE_AUDIO_CODE_META else MOVIE_AUDIO_4K_GUARDED

    @property
    def movie_fdm_key(self) -> str:
        return MOVIE_AUDIO_CODE_TO_KEY.get(self.movie_fdm_code, MOVIE_AUDIO_DEFAULT)

    @property
    def movie_fdm_params(self) -> Dict[str, Any]:
        return dict(MOVIE_AUDIO_CODE_META[self.movie_fdm_code])

    @property
    def has_audio(self) -> bool:
        ac = int(self.audio_code)
        return (AUDIO_CODE_SPLIT_ANALOG <= ac <= AUDIO_CODE_VBI_ULAW_6K) or self.is_movie_fdm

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
        if self.is_movie_mode_v2:
            prof_name = MOVIE_V2_PROFILE_LABELS.get(self.movie_v2_profile_id, "Type I Ferric")
            return f"Movie v2 FDM ({prof_name})"
        if self.is_movie_fdm:
            return f"FDM {self.movie_fdm_params['label']}"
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
        packed_w = (
            (int(self.width) & 0x0FFF)
            | ((1 if self.pal_chroma_alt else 0) << 12)
            | (vm << 13)
            | ((1 if self.vision_vbi else 0) << 15)
        )
        packed_h = (
            (int(self.height) & 0x0FFF)
            | (ac << 12)
            | ((1 if self.movie_mode else 0) << 15)
        )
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
        vision_vbi = bool((int(packed_w) >> 15) & 0x01)
        height = int(packed_h) & 0x0FFF
        audio_code = (int(packed_h) >> 12) & 0x07
        movie_mode = bool((int(packed_h) >> 15) & 0x01)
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
            vision_vbi=vision_vbi,
            movie_mode=movie_mode,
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
        if self.is_movie_mode_v2:
            p_code = int(self.n_tiles) & 0x03
            if not (1 <= int(self.n_tiles) <= 15) or p_code not in (1, 2, 3):
                return False
        else:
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
        if not (0 <= int(self.audio_code) <= AUDIO_CODE_MOVIE_FDM):
            return False
        max_vm = 3 if self.movie_mode else 2
        if not (0 <= int(self.vbi_mod_mode) <= max_vm):
            return False
        return True

    def derived_geometry(self, sample_rate: int = SAMPLE_RATE) -> NBSCGeometry:
        if self.is_movie_mode_v2:
            geom_tbl = MOVIE_V2_PROFILE_GEOM_96 if self.movie_v2_bitmap_tiles == 96 else MOVIE_V2_PROFILE_GEOM
            field_samps, _vs_s, hdr_s, nom_l, act_y, act_c = geom_tbl.get(
                self.movie_v2_profile_id, geom_tbl[0]
            )
            lines_per_field_ch = max(1, self.height // max(1, self.interlace))
            return NBSCGeometry(
                width=int(self.width),
                height=int(self.height),
                n_tiles=1,
                tw=int(self.width),
                cw=16,
                act_y=int(act_y),
                act_c=int(act_c),
                nom_line=int(nom_l),
                lines_per_field_ch=lines_per_field_ch,
                sub_per_field_ch=lines_per_field_ch,
                nom_payload_span=int(field_samps),
                vitc_gap=0,
                movie_preframe_samples=int(hdr_s),
            )
        tw = self.width // self.n_tiles
        cw = max(2, tw // self.chroma_div)
        act_y = tw * self.spp_y
        act_c = (cw * self.spp_c) if self.color else 0
        nom_line = self.hs_samples + 2 * self.porch_samples + act_y + act_c
        if self.movie_mode:
            lines_per_field_ch = max(1, self.height // self.interlace)
            movie_preframe_samps = MOVIE_PREFRAME_SAMPLES
        else:
            lines_per_field_ch = max(1, (self.height // self.interlace) // self.channels)
            movie_preframe_samps = 0
        sub_per_field_ch = lines_per_field_ch * self.n_tiles
        nom_payload_span = (
            self.vs_samples + movie_preframe_samps + sub_per_field_ch * nom_line + self.hs_samples
        )

        vbi_blk = 0
        vbi_bits_ch = 0
        vbi_samps_ch = 0
        vbi_data_samps_ch = 0
        vbi_vision_samps_ch = 0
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
        elif self.vision_vbi and not self.movie_mode:
            vbi_vision_samps_ch = VISION_VBI_SAMPLES
            nom_payload_span += vbi_vision_samps_ch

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
            vbi_vision_samples_per_ch=vbi_vision_samps_ch,
            movie_preframe_samples=movie_preframe_samps,
        )

    def exact_field_slot_samples(self, sample_rate: int = SAMPLE_RATE) -> int:
        """
        Return exact integer samples per field slot matching the encoded header.
        Newly encoded VBI streams already reserve >=24 guard samples via `solve_realtime_nbsc_fps`,
        while pre-patch Vault WAVs retain their exact historical `nom_payload_span` / `sr/fps` slot.
        """
        if self.is_movie_mode_v2:
            geom_tbl = MOVIE_V2_PROFILE_GEOM_96 if self.movie_v2_bitmap_tiles == 96 else MOVIE_V2_PROFILE_GEOM
            return int(geom_tbl.get(self.movie_v2_profile_id, geom_tbl[0])[0])
        geom = self.derived_geometry(sample_rate=sample_rate)
        if self.has_audio:
            return max(geom.nom_payload_span, int(round(float(sample_rate) / max(0.25, float(self.fps)))))
        return geom.nom_payload_span

    def exact_playback_fps(self, sample_rate: int = SAMPLE_RATE) -> float:
        """
        Return exact unquantized A/V frame rate `sample_rate / field_slot_samples`
        for 1:1 real-time A/V streams (zero 0.01-FPS drift), or `self.fps` for
        slow-time archival streams (`nom_payload_span > sr / fps`).
        """
        if self.is_movie_mode_v2:
            return float(sample_rate) / float(max(1, self.exact_field_slot_samples(sample_rate=sample_rate)))
        if self.has_audio:
            geom = self.derived_geometry(sample_rate=sample_rate)
            rt_slot = int(round(float(sample_rate) / max(0.25, float(self.fps))))
            if geom.nom_payload_span <= rt_slot:
                return float(sample_rate) / float(max(1, rt_slot))
        return max(0.25, float(self.fps))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "NBSCStreamHeader":
        is_mov = bool(d.get("movie_mode", False))
        eff_bit15 = (
            bool(d["movie_cinemascope"])
            if (is_mov and "movie_cinemascope" in d)
            else bool(d.get("vision_vbi", False))
        )
        ac_val = int(d.get("audio_code", 0)) & 0x07
        if is_mov and ac_val == AUDIO_CODE_MOVIE_FDM and "movie_audio_mode" in d:
            vm_val = MOVIE_AUDIO_KEY_TO_CODE[normalize_movie_audio_mode(d.get("movie_audio_mode"))]
        else:
            vm_val = int(d.get("vbi_mod_mode", VBI_MOD_FSK)) & 0x03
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
            audio_code=ac_val,
            pal_chroma_alt=bool(d.get("pal_chroma_alt", False)),
            vbi_mod_mode=vm_val,
            vision_vbi=eff_bit15,
            movie_mode=is_mov,
        )

    def summary_label(self) -> str:
        ch_str = "Stereo" if self.channels == 2 else "Mono"
        col_str = "Color" if self.color else "B&W"
        pal_str = " PAL-180" if self.pal_chroma_alt else ""
        rot_str = " 90°V->Upright" if self.is_rotated_vertical else ""
        aud_str = f" | {self.audio_label}" if self.has_audio else ""
        vbi_str = f" | VBI {self.vbi_mod_label}" if self.has_vbi_data else ""
        vis_str = " | Vision" if self.vision_vbi else ""
        mov_str = " | MovieMode v2" if self.is_movie_mode_v2 else (" | MovieMode" if self.movie_mode else "")
        return (
            f"{self.display_width}x{self.display_height} @ {self.fps:g} FPS "
            f"({self.interlace}:1 {ch_str} {col_str}{pal_str} [{self.aspect_label}]{rot_str}{aud_str}{vbi_str}{vis_str}{mov_str})"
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
    vision_vbi: bool = False,
    movie_mode: bool = False,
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
            vision_vbi=bool(vision_vbi),
            movie_mode=bool(movie_mode),
        )
        return hdr.derived_geometry(sr), int(round(float(sr) / f_q))

    vbi_guard = 24 if (AUDIO_CODE_VBI_ADPCM_4K <= int(audio_code) <= AUDIO_CODE_VBI_DATA_PACKET or vision_vbi) else 0

    hi_q = max(25, min(6000, int(round(float(target_fps) * 100.0))))
    g_hi, slot_hi = _eval_q(hi_q)
    if g_hi.nom_payload_span + vbi_guard <= slot_hi:
        return float(hi_q) / 100.0, g_hi, slot_hi, True

    lo_q = 25
    g_lo, slot_lo = _eval_q(lo_q)

    vbi_impossible = False
    if AUDIO_CODE_VBI_ADPCM_4K <= int(audio_code) <= AUDIO_CODE_VBI_ULAW_6K:
        _, _, vbi_sr, codec_kind = AUDIO_CODE_META[int(audio_code)]
        bits_per_samp = 4.0 if codec_kind == "adpcm" else 8.0
        vbi_samps_per_sec_ch = (bits_per_samp * float(vbi_sr) / float(max(1, channels))) * 2.0
        if vbi_samps_per_sec_ch >= float(sr) * 0.98 or g_lo.nom_payload_span + vbi_guard > slot_lo:
            vbi_impossible = True
    elif g_lo.nom_payload_span + vbi_guard > slot_lo:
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
        return float(slow_q) / 100.0, g_slow, g_slow.nom_payload_span + vbi_guard, False

    lo, hi = lo_q, hi_q
    while lo < hi:
        mid = (lo + hi + 1) // 2
        gm, sm = _eval_q(mid)
        if gm.nom_payload_span + vbi_guard <= sm:
            lo = mid
        else:
            hi = mid - 1

    # Refine locally against integer rounding parity steps in VBI byte packing
    best_q = lo
    best_g, best_slot = _eval_q(best_q)
    for q_cand in range(max(lo_q, lo - 25), min(hi_q, lo + 25) + 1):
        gc, sc = _eval_q(q_cand)
        if gc.nom_payload_span + vbi_guard <= sc and (best_g.nom_payload_span + vbi_guard > best_slot or q_cand > best_q):
            best_q, best_g, best_slot = q_cand, gc, sc

    while best_q > lo_q and best_g.nom_payload_span + vbi_guard > best_slot:
        best_q -= 1
        best_g, best_slot = _eval_q(best_q)

    return float(best_q) / 100.0, best_g, best_slot, True


def align_freeform_nbsc_dims(
    width: int,
    height: int,
    *,
    channels: int = 1,
    interlace: int = 2,
    color: bool = True,
    chroma_div: int = 4,
    max_tile_px: int = 160,
) -> Tuple[int, int, int]:
    """
    Snap arbitrary user `[width, height]` to exact NBSC+ tile, chroma-subsampling,
    and interlace/stereo row-partition boundaries: `(eff_w, eff_h, n_tiles)`.
    """
    req_w = max(32, min(384, int(width)))
    req_h = max(24, min(320, int(height)))
    ch = 2 if int(channels) >= 2 else 1
    il = max(1, min(6, int(interlace)))
    cdiv = 4 if int(chroma_div) >= 4 else 2
    tile_cap = max(32, int(max_tile_px))

    n_tiles = max(1, min(8, int(math.ceil(float(req_w) / float(tile_cap)))))
    w_unit = (cdiv * 2) if color else 2
    w_step = max(4, n_tiles * w_unit)
    h_step = max(2, il * ch)

    eff_w = max(w_step, min(384, int(round(float(req_w) / float(w_step))) * w_step))
    eff_h = max(h_step, min(320, int(round(float(req_h) / float(h_step))) * h_step))

    n_tiles = max(1, min(8, int(math.ceil(float(eff_w) / float(tile_cap)))))
    while n_tiles > 1 and ((eff_w % n_tiles) != 0 or ((eff_w // n_tiles) % w_unit) != 0):
        n_tiles -= 1
    if ((eff_w // n_tiles) % w_unit) != 0:
        w_step = max(4, n_tiles * w_unit)
        eff_w = max(w_step, min(384, int(round(float(eff_w) / float(w_step))) * w_step))
    return eff_w, eff_h, n_tiles


def compute_nbsc_live_physics(
    width: int,
    height: int,
    target_fps: float,
    *,
    channels: int = 1,
    color: bool = True,
    audio_mode: str = "vbi_video_first",
    vbi_audio_key: str = "none",
    hs_samples: int = 10,
    porch_samples: int = 6,
    vs_samples: int = 96,
    bw_low_hz: float = 35.0,
    bw_high_hz: float = 14500.0,
    encoding_mode: str = "hifi",
    tape_type: Optional[str] = None,
    sr: int = SAMPLE_RATE,
    movie_mode: bool = False,
    movie_detail_ch2: bool = False,
    movie_restore_dar: bool = True,
    movie_cinemascope: bool = False,
    src_dar: Optional[float] = None,
    movie_audio_mode: str = MOVIE_AUDIO_DEFAULT,
) -> Dict[str, Any]:
    """
    Pure-stdlib live NBSC+ physics calculator.

    Computes exact achievable 1:1 real-time FPS from `NBSCStreamHeader.derived_geometry`
    (`geom`), analog passband-sustained FPS from `[bw_low_hz, bw_high_hz]`, required
    pixel bandwidth (`req_bw_hz`), and honest clamping/smearing diagnostics.
    """
    is_movie = bool(movie_mode)
    is_ch2_detail = bool(is_movie and movie_detail_ch2)
    norm_fdm_audio = normalize_movie_audio_mode(movie_audio_mode)
    fdm_code = MOVIE_AUDIO_KEY_TO_CODE[norm_fdm_audio]
    fdm_meta = MOVIE_AUDIO_CODE_META[fdm_code]
    req_fps = max(0.25, min(60.0, float(target_fps)))
    req_ch = 2 if (is_ch2_detail or int(channels) >= 2) else 1
    if is_movie:
        eff_ch = 2 if is_ch2_detail else 1
    else:
        eff_ch = 1 if audio_mode == "channel_split_music_first" else req_ch
    is_slow = req_fps <= 4.0
    interlace = 1 if is_slow else 2
    chroma_div = 2 if is_slow else 4
    enc_mode = "worn_deck" if encoding_mode == "worn_deck" else "hifi"
    is_worn = enc_mode == "worn_deck" or (str(tape_type or "").strip().lower() == "worn_portable")
    max_tile_px = 64 if is_worn else 160

    eff_w, eff_h, n_tiles = align_freeform_nbsc_dims(
        width,
        height,
        channels=eff_ch,
        interlace=interlace,
        color=bool(color),
        chroma_div=chroma_div,
        max_tile_px=max_tile_px,
    )

    hs = max(4, min(30, int(hs_samples)))
    if (hs % 2) != 0:
        hs = min(30, hs + 1)
    porch = max(2, min(15, int(porch_samples)))
    vs = int(vs_samples) if int(vs_samples) in VS_LEN_TABLE else (192 if req_fps < 10.0 else 96)

    lo_hz = max(5.0, min(2000.0, float(bw_low_hz)))
    hi_hz = max(lo_hz + 500.0, min(23000.0, float(bw_high_hz)))
    usable_bw_hz = max(500.0, hi_hz - lo_hz)

    if is_movie:
        audio_code = AUDIO_CODE_NONE if is_ch2_detail else AUDIO_CODE_MOVIE_FDM
    elif audio_mode == "channel_split_music_first":
        audio_code = AUDIO_CODE_SPLIT_ANALOG
    elif vbi_audio_key in VBI_KEY_TO_AUDIO_CODE:
        audio_code = VBI_KEY_TO_AUDIO_CODE[vbi_audio_key]
    else:
        audio_code = AUDIO_CODE_NONE

    pal_alt = bool(color and not is_worn and not is_movie)
    vbi_mod_code = (
        fdm_code
        if (is_movie and not is_ch2_detail)
        else select_vbi_digital_mode(tape_type, enc_mode, preset_key="nbsc_plus_freeform")
    )
    vision_on = bool((not is_movie) and (audio_code != AUDIO_CODE_SPLIT_ANALOG))

    # Choose samples-per-pixel (`spp_y`, `spp_c`): crisp 1-sample pulses on broadband hi-fi,
    # or wider 2-sample pulses when worn-deck mode is active or narrow bandwidth allows it without FPS loss.
    if is_slow:
        spp_y = 3 if req_fps <= 1.5 else 2
        spp_c = spp_y
    elif is_worn:
        spp_y = 2
        spp_c = 2
    else:
        spp_y = 1
        spp_c = 1
        if hi_hz < 9200.0:
            cand_fps2, _, _, cand_ok2 = solve_realtime_nbsc_fps(
                req_fps,
                sr=sr,
                width=eff_w,
                height=eff_h,
                interlace=interlace,
                channels=eff_ch,
                color=bool(color),
                chroma_div=chroma_div,
                spp_y=2,
                spp_c=2,
                hs_samples=hs,
                porch_samples=porch,
                vs_samples=vs,
                n_tiles=n_tiles,
                aspect_flag=0,
                audio_code=audio_code,
                pal_chroma_alt=pal_alt,
                vbi_mod_mode=vbi_mod_code,
                embed_vitc=False,
                allow_slow_time=True,
                vision_vbi=vision_on,
                movie_mode=is_movie,
            )
            if cand_ok2 and cand_fps2 + 0.05 >= req_fps:
                spp_y = 2
                spp_c = 2

    slot_max_fps, max_geom, _max_slot, slot_rt_ok = solve_realtime_nbsc_fps(
        60.0,
        sr=sr,
        width=eff_w,
        height=eff_h,
        interlace=interlace,
        channels=eff_ch,
        color=bool(color),
        chroma_div=chroma_div,
        spp_y=spp_y,
        spp_c=spp_c,
        hs_samples=hs,
        porch_samples=porch,
        vs_samples=vs,
        n_tiles=n_tiles,
        aspect_flag=0,
        audio_code=audio_code,
        pal_chroma_alt=pal_alt,
        vbi_mod_mode=vbi_mod_code,
        embed_vitc=False,
        allow_slow_time=True,
        vision_vbi=vision_on,
        movie_mode=is_movie,
    )
    encoded_fps, enc_geom, field_slot, enc_rt_ok = solve_realtime_nbsc_fps(
        req_fps,
        sr=sr,
        width=eff_w,
        height=eff_h,
        interlace=interlace,
        channels=eff_ch,
        color=bool(color),
        chroma_div=chroma_div,
        spp_y=spp_y,
        spp_c=spp_c,
        hs_samples=hs,
        porch_samples=porch,
        vs_samples=vs,
        n_tiles=n_tiles,
        aspect_flag=0,
        audio_code=audio_code,
        pal_chroma_alt=pal_alt,
        vbi_mod_mode=vbi_mod_code,
        embed_vitc=is_slow and (audio_code == AUDIO_CODE_NONE),
        allow_slow_time=True,
        vision_vbi=vision_on,
        movie_mode=is_movie,
    )
    if (not is_movie) and audio_code == AUDIO_CODE_SPLIT_ANALOG and (field_slot - enc_geom.nom_payload_span) >= (VISION_VBI_SAMPLES + 24):
        vision_on = True

    # Analog passband symbol model (`[bw_low_hz, bw_high_hz]` -> sustained un-smeared FPS & pixel BW)
    sync_sym_line = max(4, int(round(float(hs + 2 * porch) / float(max(1, spp_y)))))
    line_symbols = enc_geom.tw + (enc_geom.cw if color else 0) + sync_sym_line
    vbi_sym = (
        enc_geom.vbi_audio_samples_per_ch
        + enc_geom.vbi_vision_samples_per_ch
        + enc_geom.vbi_data_samples_per_ch
        + enc_geom.movie_preframe_samples
    ) // 2
    symbols_per_field_ch = max(16, enc_geom.sub_per_field_ch * line_symbols + (vs // 2) + vbi_sym)

    bw_sustained_fps = round(min(60.0, (2.0 * usable_bw_hz) / float(symbols_per_field_ch)), 2)
    achievable_clean_fps = round(min(float(slot_max_fps), float(bw_sustained_fps)), 2)
    achievable_target_fps = round(min(float(encoded_fps), float(bw_sustained_fps)), 2)

    stream_nyquist_hz = 0.5 * float(symbols_per_field_ch) * float(encoded_fps)
    # Horizontal spatial detail knee on active scanlines (calibrated to databank 104px@11.6kHz / 160px@14.5kHz)
    spatial_knee_hz = (9000.0 / float(max(1, spp_y))) * min(1.85, max(0.55, float(eff_w) / 104.0))
    req_bw_hz = round(max(stream_nyquist_hz, spatial_knee_hz if not is_slow else stream_nyquist_hz), 1)
    smear_ratio = round(req_bw_hz / max(500.0, hi_hz), 2)
    fps_clamped = bool(req_fps > float(encoded_fps) + 0.05)
    bw_exceeded = bool(req_bw_hz > hi_hz * 1.03 or float(encoded_fps) > float(bw_sustained_fps) + 0.15)

    out_w = eff_w * (2 if is_movie else 1)
    dar_height = eff_h
    if is_movie and movie_restore_dar:
        if movie_cinemascope:
            t_dar = 2.39
        elif src_dar is not None and float(src_dar) > 0.4:
            t_dar = float(src_dar)
        elif (float(out_w) / float(max(1, eff_h))) >= 2.2:
            t_dar = 16.0 / 9.0
        else:
            t_dar = float(out_w) / float(max(1, eff_h))
        raw_dh = int(round((float(out_w) / t_dar) / 2.0)) * 2
        max_dh = min(320, (int(round(float(eff_h) * 2.25)) // 2) * 2)
        cand_dh = max(eff_h, min(max_dh, raw_dh))
        if cand_dh > eff_h + 2:
            dar_height = cand_dh
    if is_movie:
        fdm_tag = (
            f"FDM {fdm_meta['nom_audio_hz'] // 1000}k"
            + (" Guarded" if norm_fdm_audio == "fdm_4k_guarded" else "")
        )
        ch_lbl = "Movie Ch1+Ch2 Detail (Silent)" if is_ch2_detail else f"Movie 1ch ({fdm_tag})"
        if dar_height > eff_h:
            res_lbl = f"{out_w}x{eff_h} → {out_w}x{dar_height} DAR (tx {eff_w}x{eff_h})"
        else:
            res_lbl = f"{out_w}x{eff_h} (tx {eff_w}x{eff_h})"
    else:
        ch_lbl = "Stereo" if eff_ch == 2 else ("Split L=Vid/R=Aud" if audio_mode == "channel_split_music_first" else "Mono")
        res_lbl = f"{eff_w}x{eff_h}"
    clamp_tag = (
        f"Clamps {req_fps:g} -> {encoded_fps:.2f} FPS"
        if fps_clamped
        else f"Encodes {encoded_fps:.2f} FPS"
    )
    summary = (
        f"{res_lbl} {ch_lbl} | {clamp_tag} (Slot Max {slot_max_fps:.2f} FPS, "
        f"BW Clean <= {bw_sustained_fps:.2f} FPS) | Req BW ~{req_bw_hz / 1000.0:.1f} kHz vs "
        f"{lo_hz:.0f} Hz–{hi_hz / 1000.0:.1f} kHz"
    )

    return {
        "requested_width": int(width),
        "requested_height": int(height),
        "width": eff_w,
        "output_width": out_w,
        "height": eff_h,
        "dar_height": dar_height,
        "movie_mode": is_movie,
        "movie_detail_ch2": is_ch2_detail,
        "movie_audio_mode": "silent_ch2" if is_ch2_detail else norm_fdm_audio,
        "dims_snapped": (eff_w != int(width)) or (eff_h != int(height)),
        "n_tiles": n_tiles,
        "interlace": interlace,
        "chroma_div": chroma_div,
        "spp_y": spp_y,
        "spp_c": spp_c,
        "hs_samples": hs,
        "porch_samples": porch,
        "vs_samples": vs,
        "requested_channels": req_ch,
        "channels": eff_ch,
        "target_fps": req_fps,
        "encoded_fps": round(float(encoded_fps), 2),
        "slot_max_fps": round(float(slot_max_fps), 2),
        "bw_sustained_fps": bw_sustained_fps,
        "achievable_fps": round(float(encoded_fps), 2),
        "achievable_clean_fps": achievable_clean_fps,
        "achievable_target_fps": achievable_target_fps,
        "realtime_feasible": bool(enc_rt_ok and slot_rt_ok),
        "nom_payload_span": enc_geom.nom_payload_span,
        "field_slot_samples": field_slot,
        "bw_low_hz": round(lo_hz, 1),
        "bw_high_hz": round(hi_hz, 1),
        "usable_bw_hz": round(usable_bw_hz, 1),
        "req_bw_hz": req_bw_hz,
        "stream_nyquist_hz": round(stream_nyquist_hz, 1),
        "smear_ratio": smear_ratio,
        "fps_clamped": fps_clamped,
        "bw_exceeded": bw_exceeded,
        "geom": enc_geom,
        "summary": summary,
    }


def format_honest_preset_label(
    preset: Any,
    *,
    audio_mode: str = "vbi_video_first",
    vbi_audio_key: str = "none",
    bw_low_hz: float = 35.0,
    bw_high_hz: float = 14500.0,
) -> str:
    """
    Format a Quick-Fill preset label showing its true achievable 1:1 real-time FPS
    instead of misleading `30 FPS` / `15 FPS` nominal tags.
    """
    p = preset if isinstance(preset, NBSCPreset) else get_preset(str(preset))
    phys = compute_nbsc_live_physics(
        p.width,
        p.height,
        p.fps,
        channels=p.channels,
        color=True,
        audio_mode=audio_mode,
        vbi_audio_key=vbi_audio_key,
        hs_samples=p.hs_samples,
        porch_samples=p.porch_samples,
        vs_samples=p.vs_samples,
        bw_low_hz=bw_low_hz,
        bw_high_hz=bw_high_hz,
    )
    ch_str = "Stereo" if p.channels == 2 else "Mono"
    real_fps = phys["encoded_fps"]
    if abs(real_fps - float(p.fps)) > 0.15:
        fps_str = f"{real_fps:.2f} fps actual (target {p.fps:g})"
    else:
        fps_str = f"{real_fps:g} fps"
    return f"{p.width}x{p.height} {ch_str} @ {fps_str}"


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
    weave_pattern: int = 0
    weave_flag: int = 0
    movie_v2_meta: Optional[Dict[str, Any]] = None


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
    Tier 2 sub-sample H-Sync lock (noise- & untapered-tail-hardened):

      1. 13-point cubic correlation peak `pk_c` (wide-support estimate).
      2. 16x cubic zero-crossing on the bipolar `-0.92 -> +0.92` mid-sync transition
         (`hs // 2` samples clear of any untapered pre-patch chroma tail), accepted
         only within `±_HSYNC_ZC_GUARD` samples of `pk_c - 0.5`.
      3. Blend `0.35 * (best_x + 0.5) + 0.65 * pk_c`.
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
    ch_fast = 3 <= pk <= nc - 4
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
    rx_fast = 3 <= pk <= n - 4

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


def apply_black_level_chroma_coring_numpy(
    Y_norm: Any,
    cb_signed: Any,
    cr_signed: Any,
    np_mod: Any,
) -> Tuple[Any, Any]:
    """
    Soft black-level chroma coring (NumPy path).
    When luma `Y` is near black (`< 0.08`), softly attenuates tiny residual chroma
    subcarrier leak (`<= 0.018` at `Y <= 0.02`) and zeroes residual chroma below
    pitch-black (`Y <= 0.006`) while leaving true dark colors intact.
    """
    dark_w = np_mod.clip((0.08 - Y_norm) / 0.06, 0.0, 1.0)
    dead = 0.018 * dark_w
    safe_span = np_mod.maximum(1e-6, 1.2 * dead)
    g_cb = np_mod.where(dead > 0.0, np_mod.clip((np_mod.abs(cb_signed) - dead) / safe_span, 0.0, 1.0), 1.0)
    g_cr = np_mod.where(dead > 0.0, np_mod.clip((np_mod.abs(cr_signed) - dead) / safe_span, 0.0, 1.0), 1.0)
    floor_gate = np_mod.clip((Y_norm - 0.006) / 0.014, 0.0, 1.0)
    return cb_signed * g_cb * floor_gate, cr_signed * g_cr * floor_gate


def apply_black_level_chroma_coring_scalar(
    y_val: float,
    cb_signed: float,
    cr_signed: float,
) -> Tuple[float, float]:
    """Scalar pure-stdlib equivalent of `apply_black_level_chroma_coring_numpy`."""
    if y_val >= 0.08:
        return cb_signed, cr_signed
    dark_w = (0.08 - y_val) / 0.06
    if dark_w > 1.0:
        dark_w = 1.0
    dead = 0.018 * dark_w
    if dead <= 0.0:
        return cb_signed, cr_signed
    inv_span = 1.0 / (1.2 * dead)
    acb = abs(cb_signed)
    if acb <= dead:
        cb_out = 0.0
    else:
        gcb = (acb - dead) * inv_span
        cb_out = cb_signed * (1.0 if gcb >= 1.0 else gcb)
    acr = abs(cr_signed)
    if acr <= dead:
        cr_out = 0.0
    else:
        gcr = (acr - dead) * inv_span
        cr_out = cr_signed * (1.0 if gcr >= 1.0 else gcr)
    return cb_out, cr_out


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
            self.stale_delta = np_mod.zeros((H, W), dtype=np_mod.float64)
            self.row_has_data = np_mod.zeros(H, dtype=bool)
            self.has_prev_Y = np_mod.zeros(H, dtype=bool)
        else:
            self.Y_buf = [[0.5] * W for _ in range(H)]
            self.Cb_buf = [[0.5] * W for _ in range(H)]
            self.Cr_buf = [[0.5] * W for _ in range(H)]
            self.prev_Y = [[0.5] * W for _ in range(H)]
            self.stale_delta = [[0.0] * W for _ in range(H)]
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
        cur_fresh_delta = np.zeros((H, W), dtype=np.float64)

        for rec in ch_records:
            _fi, rows_ch, Y_rows, C_rows, valid_tile = rec
            for r_local, r_abs in enumerate(rows_ch):
                for ti in range(n_tiles):
                    x0, x1 = ti * tw, (ti + 1) * tw
                    if bool(valid_tile[r_local][ti]):
                        new_seg = Y_rows[r_local][x0:x1]
                        if self.row_has_data[r_abs]:
                            d_seg = np.abs(new_seg - self.Y_buf[r_abs, x0:x1])
                            cur_fresh_delta[r_abs, x0:x1] = d_seg
                            self.stale_delta[r_abs, x0:x1] = d_seg
                            self.has_prev_Y[r_abs] = True
                        fresh_Y_cur[r_abs, x0:x1] = new_seg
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
                hist_diffs = [float(np.mean(cur_fresh_delta[rf])) for rf in fresh_indices if self.has_prev_Y[rf]]
                field_motion_mean = (sum(hist_diffs) / float(len(hist_diffs))) if hist_diffs else 0.0
                for r in range(H):
                    if fresh_mask[r]:
                        continue
                    pr = max((k for k in fresh_indices if k < r), default=None)
                    nr = min((k for k in fresh_indices if k > r), default=None)
                    if pr is not None and nr is not None:
                        y_up = fresh_Y_cur[pr]
                        y_dn = fresh_Y_cur[nr]
                        alpha = float(r - pr) / float(nr - pr)
                        spatial = (1.0 - alpha) * y_up + alpha * y_dn
                        yw = fresh_Y_cur[r]

                        # Direct Field-1 vs Field-2 combing detection outside [min(up, dn), max(up, dn)]
                        lo_nb = np.minimum(y_up, y_dn)
                        hi_nb = np.maximum(y_up, y_dn)
                        comb_exc = np.maximum(0.0, np.maximum(lo_nb - yw, yw - hi_nb))
                        comb_dev = np.abs(yw - spatial)

                        # 3-field temporal motion: BOTH fresh neighbor rows must move (min) OR stale row's own last transition,
                        # so a static row bordering a moving region still weaves cleanly
                        temp_nb = np.minimum(cur_fresh_delta[pr], cur_fresh_delta[nr])
                        temp_self = self.stale_delta[r] if self.has_prev_Y[r] else comb_exc
                        temp_3f = np.maximum(temp_nb, temp_self)
                        if W >= 3:
                            temp_dil = np.maximum(
                                temp_3f,
                                np.maximum(
                                    np.pad(temp_3f[:-1], (1, 0), mode="edge"),
                                    np.pad(temp_3f[1:], (0, 1), mode="edge"),
                                ),
                            )
                        else:
                            temp_dil = temp_3f

                        w_temp = np.clip((temp_dil - 0.085) / 0.095, 0.0, 1.0)
                        w_comb = np.clip((np.maximum(comb_exc, 0.65 * comb_dev) - 0.035) / 0.075, 0.0, 1.0)
                        w = w_temp * w_comb
                        Y_disp[r] = w * spatial + (1.0 - w) * yw
                    else:
                        nb = pr if pr is not None else nr
                        spatial = fresh_Y_cur[nb]
                        local_diff = cur_fresh_delta[nb] if self.has_prev_Y[nb] else np.abs(spatial - fresh_Y_cur[r])
                        w = np.clip((local_diff - 0.06) / 0.10, 0.0, 1.0)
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
        else:
            cb, cr = apply_black_level_chroma_coring_numpy(Y_disp, cb, cr, np)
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
        cur_fresh_delta: List[List[float]] = [[0.0] * W for _ in range(H)]

        for rec in ch_records:
            _fi, rows_ch, Y_rows, C_rows, valid_tile = rec
            for r_local, r_abs in enumerate(rows_ch):
                y_src = Y_rows[r_local]
                c_src = C_rows[r_local]
                vt_row = valid_tile[r_local]
                for ti in range(n_tiles):
                    x0, x1 = ti * tw, (ti + 1) * tw
                    if bool(vt_row[ti]):
                        new_seg = list(y_src[x0:x1])
                        if self.row_has_data[r_abs]:
                            old_seg = self.Y_buf[r_abs][x0:x1]
                            d_seg = [abs(a - b) for a, b in zip(new_seg, old_seg)]
                            cur_fresh_delta[r_abs][x0:x1] = d_seg
                            self.stale_delta[r_abs][x0:x1] = d_seg
                            self.has_prev_Y[r_abs] = True
                        fresh_Y_cur[r_abs][x0:x1] = new_seg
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
            hist_sum = 0.0
            hist_cnt = 0
            inv_w = 1.0 / float(max(1, W))
            for rf in fresh_indices:
                if self.has_prev_Y[rf]:
                    hist_sum += sum(cur_fresh_delta[rf]) * inv_w
                    hist_cnt += 1
            field_motion_mean = (hist_sum / float(hist_cnt)) if hist_cnt > 0 else 0.0
            for r in range(H):
                if fresh_mask[r]:
                    continue
                pr = max((k for k in fresh_indices if k < r), default=None)
                nr = min((k for k in fresh_indices if k > r), default=None)
                if pr is not None and nr is not None:
                    alpha = float(r - pr) / float(nr - pr)
                    y_up = fresh_Y_cur[pr]
                    y_dn = fresh_Y_cur[nr]
                    spatial = self._blend_rows(y_up, y_dn, 1.0 - alpha, alpha)
                    yw_r = fresh_Y_cur[r]
                    dp = cur_fresh_delta[pr]
                    dn = cur_fresh_delta[nr]
                    has_s = self.has_prev_Y[r]
                    st_r = self.stale_delta[r]
                    t3f = [0.0] * W
                    c_metric = [0.0] * W
                    for x in range(W):
                        up_v = y_up[x]
                        dn_v = y_dn[x]
                        wv = yw_r[x]
                        lo_v = up_v if up_v <= dn_v else dn_v
                        hi_v = dn_v if up_v <= dn_v else up_v
                        ce = (lo_v - wv) if wv < lo_v else ((wv - hi_v) if wv > hi_v else 0.0)
                        cd = abs(wv - spatial[x]) * 0.65
                        c_metric[x] = ce if ce >= cd else cd
                        tn = dp[x] if dp[x] <= dn[x] else dn[x]
                        ts = st_r[x] if has_s else ce
                        t3f[x] = tn if tn >= ts else ts
                    out_r = [0.0] * W
                    for x in range(W):
                        td = t3f[x]
                        if x > 0 and t3f[x - 1] > td:
                            td = t3f[x - 1]
                        if x + 1 < W and t3f[x + 1] > td:
                            td = t3f[x + 1]
                        wt = (td - 0.085) / 0.095
                        wt = 0.0 if wt <= 0.0 else (1.0 if wt >= 1.0 else wt)
                        wc = (c_metric[x] - 0.035) / 0.075
                        wc = 0.0 if wc <= 0.0 else (1.0 if wc >= 1.0 else wc)
                        w = wt * wc
                        out_r[x] = w * spatial[x] + (1.0 - w) * yw_r[x]
                    Y_disp[r] = out_r
                else:
                    nb = pr if pr is not None else nr
                    assert nb is not None
                    spatial = fresh_Y_cur[nb]
                    d_loc = cur_fresh_delta[nb]
                    cur_r = fresh_Y_cur[r]
                    out_r = [0.0] * W
                    for x in range(W):
                        raw_w = (d_loc[x] - 0.06) * 10.0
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
                    cb, cr = apply_black_level_chroma_coring_scalar(y_val, cb_r[x] - 0.5, cr_r[x] - 0.5)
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
    vision_meta: Optional["NBSCVisionMetadata"] = None,
) -> List[List[float]]:
    """
    Encode `pcm_block` (at `AUDIO_CODE_META[audio_code][2]` Hz) into CRC-16
    protected, PRBS-scrambled bipolar NRZ waveforms (`2` samples/bit + `8`-sample
    guard margins) split evenly across `channels` tracks.
    When `vision_meta` is supplied (`hdr.vision_vbi=True`), embeds the 4-byte
    Vision trailer (`0x56` + 3 Vision bytes) at the tail of `body` with zero
    added field samples and full CRC-16 protection.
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

    if vision_meta is not None and len(body) >= 12:
        body = body[:-4] + bytes([VISION_AUDIO_TAG]) + vision_meta.to_bytes()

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


def decode_vbi_audio_field_waves_ex(
    vbi_ch_waves: Sequence[Sequence[float]],
    audio_code: int,
    expected_samples: int,
    prev_tail: float = 0.0,
    expect_vision: bool = False,
) -> Tuple[List[float], bool, Optional["NBSCVisionMetadata"]]:
    """
    Decode one field's VBI audio waveform slices across active channels plus any
    optional 4-byte Vision trailer (`expect_vision=True`).
    Returns `(float_samples[-1..+1], crc_ok, vision_meta_or_None)`.
    """
    blk = max(16, int(expected_samples))
    meta = AUDIO_CODE_META.get(int(audio_code))
    if meta is None or int(audio_code) < AUDIO_CODE_VBI_ADPCM_4K or not vbi_ch_waves:
        return [float(prev_tail) * (0.94 ** i) for i in range(blk)], False, None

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
            return [float(prev_tail) * (0.94 ** i) for i in range(blk)], False, None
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
        return [float(prev_tail) * (0.94 ** i) for i in range(blk)], False, None

    vis_meta: Optional[NBSCVisionMetadata] = None
    has_vis_tail = bool(expect_vision and len(body) >= 12 and body[-4] == VISION_AUDIO_TAG)
    if has_vis_tail:
        vis_meta = NBSCVisionMetadata.from_bytes(body[-3:])

    out = [0.0] * blk
    inv = 1.0 / 32768.0
    if codec_kind == "adpcm":
        cur_pred, cur_idx = struct.unpack_from("<hB", body, 0)
        cur_idx = max(0, min(88, cur_idx))
        nib_data = body[3:-4] if has_vis_tail else body[3:]
        n_dec = min(blk, len(nib_data) * 2)
        for i in range(n_dec):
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
        if n_dec > 0 and n_dec < blk:
            hold_v = out[n_dec - 1]
            slope_v = (out[n_dec - 1] - out[n_dec - 2]) * 0.35 if n_dec >= 2 else 0.0
            for i in range(n_dec, blk):
                sv = hold_v + slope_v * (0.65 ** (i - n_dec))
                out[i] = -0.98 if sv < -0.98 else (0.98 if sv > 0.98 else sv)
    else:
        n_dec = (blk - 4) if has_vis_tail else blk
        for i in range(n_dec):
            s = float(_ulaw_byte_to_linear(body[i])) * inv
            out[i] = -0.98 if s < -0.98 else (0.98 if s > 0.98 else s)
        if n_dec > 0 and n_dec < blk:
            hold_v = out[n_dec - 1]
            for i in range(n_dec, blk):
                out[i] = hold_v
    return out, True, vis_meta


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
    out, crc_ok, _vis = decode_vbi_audio_field_waves_ex(
        vbi_ch_waves, audio_code, expected_samples, prev_tail=prev_tail, expect_vision=False
    )
    return out, crc_ok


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


# ---------------------------------------------------------------------
# Per-Line Back-Porch Clamping & 3-Byte Dynamic Scene Metadata ("NBSC+ Vision")
# ---------------------------------------------------------------------

_SHADOW_TOE_T: float = 0.022      # ~5.6 / 255 shadow-floor boundary; pixels >= T are 100% untouched
_SHADOW_TOE_SLOPE0: float = 0.15  # 6.7x (-16.5 dB) near-zero tape hiss attenuation


def measure_porch_pair_stdlib(
    l_tbc: Sequence[float],
    hs: int,
    porch: int,
    comp_active: bool = False,
) -> Tuple[float, float]:
    """
    Robust per-line back-porch (`v_blk`) & white-reference (`v_wht`) estimator:
      - `porch == 3` (clean Hi-Fi): 3-tap symmetric de-Gibbs filter.
      - `porch >= 6`: trims 2 samples from each edge to reject both H-Sync overshoot
        and `p_blk -> p_wht` / `p_wht -> y_act` Butterworth pre/post-ringing.
      - `porch == 5`: trims 1 sample from each edge and interior mean.
      - `porch == 2 or 4`: interior median/mean.
    """
    if porch == 3 and not comp_active:
        vb = 0.30 * float(l_tbc[hs]) + 0.40 * float(l_tbc[hs + 1]) + 0.30 * float(l_tbc[hs + 2])
        vw = 0.28 * float(l_tbc[hs + 3]) + 0.62 * float(l_tbc[hs + 4]) + 0.10 * float(l_tbc[hs + 5])
        return vb, vw
    trim = 2 if porch >= 6 else 1
    i_b0, i_b1 = hs + trim, max(hs + trim + 1, hs + porch - trim)
    i_w0, i_w1 = hs + porch + trim, max(hs + porch + trim + 1, hs + 2 * porch - trim)
    b_seg = sorted(float(l_tbc[k]) for k in range(i_b0, min(len(l_tbc), i_b1)))
    w_seg = sorted(float(l_tbc[k]) for k in range(i_w0, min(len(l_tbc), i_w1)))
    if not b_seg or not w_seg:
        return float(l_tbc[hs]), float(l_tbc[min(len(l_tbc) - 1, hs + porch)])
    if len(b_seg) >= 4:
        b_core = b_seg[1:-1]
        w_core = w_seg[1:-1]
        return sum(b_core) / float(len(b_core)), sum(w_core) / float(len(w_core))
    if trim >= 2:
        return sum(b_seg) / float(len(b_seg)), sum(w_seg) / float(len(w_seg))
    mid_b = len(b_seg) // 2
    mid_w = len(w_seg) // 2
    vb = b_seg[mid_b] if (len(b_seg) % 2 == 1) else 0.5 * (b_seg[mid_b - 1] + b_seg[mid_b])
    vw = w_seg[mid_w] if (len(w_seg) % 2 == 1) else 0.5 * (w_seg[mid_w - 1] + w_seg[mid_w])
    return vb, vw


def clamp_scanline_back_porch(
    v_blk_raw: float,
    v_wht_raw: float,
    med_span: float,
    ewma_dc: List[Optional[float]],
    porch_blend: float = 0.0,
    ewma_blk: Optional[List[Optional[float]]] = None,
    ewma_wht: Optional[List[Optional[float]]] = None,
) -> Tuple[float, float, float, float]:
    """
    Per-line back-porch DC / hum clamp with outlier spike protection:
      1. Extracts common-mode wire DC offset `dc_raw = 0.5 * (v_blk_raw + v_wht_raw)`
         across both porches (`sqrt(2)` lower variance than single-porch clamping).
         Note: wire DC/hum/RC-droop is common-mode (polarity-independent), so `ewma_dc`
         stores `[prev_clamped_dc, prev_prev_clamped_dc]` sequentially line-by-line!
      2. Bounds single-line impulse spikes (`±0.22` step per line) and soft-cores tiny
         sub-LSB hiss (`< 0.008`) without lagging fast 35 Hz HPF B&W transitions.
      3. Stabilizes differential span against micro-hiss (`< 6%` jitter) or `porch_blend`.

    Returns `(v_blk_eff, v_wht_eff, span_eff, dc_clamped)`.
    """
    span_raw = float(v_wht_raw) - float(v_blk_raw)
    pol_i = 0 if span_raw >= 0.0 else 1
    pol_sign = 1.0 if pol_i == 0 else -1.0
    dc_raw = 0.5 * (float(v_blk_raw) + float(v_wht_raw))

    prev_dc = ewma_dc[0]
    if prev_dc is None:
        dc_clamped = max(-0.48, min(0.48, dc_raw))
        ewma_dc[1] = dc_clamped
        ewma_dc[0] = dc_clamped
    else:
        delta = max(-0.22, min(0.22, dc_raw - prev_dc))
        if abs(delta) < 0.008:
            dc_clamped = prev_dc + 0.55 * delta
        else:
            dc_clamped = prev_dc + (delta - (0.0036 if delta > 0.0 else -0.0036))
        dc_clamped = max(-0.48, min(0.48, dc_clamped))
        ewma_dc[1] = prev_dc
        ewma_dc[0] = dc_clamped

    abs_sp = abs(span_raw)
    ref_sp = float(med_span) if float(med_span) > 0.14 else abs_sp
    if porch_blend > 0.0 and ref_sp > 0.14 and abs(abs_sp - ref_sp) < 0.20 * ref_sp:
        abs_sp_eff = (1.0 - porch_blend) * abs_sp + porch_blend * ref_sp
    elif ref_sp > 0.14 and abs(abs_sp - ref_sp) < 0.06 * ref_sp:
        abs_sp_eff = 0.80 * abs_sp + 0.20 * ref_sp
    else:
        abs_sp_eff = abs_sp

    span_eff = pol_sign * max(0.14, abs_sp_eff)
    v_blk_eff = dc_clamped - 0.5 * span_eff
    v_wht_eff = dc_clamped + 0.5 * span_eff

    if ewma_blk is not None and ewma_wht is not None and porch_blend > 0.0:
        eb = ewma_blk[pol_i]
        ew = ewma_wht[pol_i]
        if eb is not None and ew is not None:
            cand_b = (1.0 - porch_blend) * v_blk_eff + porch_blend * eb
            cand_w = (1.0 - porch_blend) * v_wht_eff + porch_blend * ew
            if abs(cand_w - cand_b) >= 0.14:
                v_blk_eff, v_wht_eff = cand_b, cand_w
                span_eff = v_wht_eff - v_blk_eff
        ewma_blk[pol_i] = v_blk_eff if eb is None else (0.70 * eb + 0.30 * v_blk_eff)
        ewma_wht[pol_i] = v_wht_eff if ew is None else (0.70 * ew + 0.30 * v_wht_eff)

    return v_blk_eff, v_wht_eff, span_eff, dc_clamped


def estimate_intraline_droop_step(
    dc_cur: float,
    span_cur: float,
    v_blk_next: float,
    v_wht_next: float,
    med_span: float,
    dc_prev: Optional[float] = None,
) -> float:
    """
    Estimate intra-line electrical DC droop/hum delta across active luma using
    3-line monotonic slope consistency (`dc_prev -> dc_cur -> dc_next`) when `dc_prev`
    is available so isolated B&W edge ringing never injects false tilt while smooth
    60/120 Hz hum and RC capacitor droop are linearly canceled across `y_act`.
    """
    span_next = float(v_wht_next) - float(v_blk_next)
    if abs(span_next) < 0.55 * max(0.14, float(med_span)):
        return 0.0
    dc_next = 0.5 * (float(v_blk_next) + float(v_wht_next))
    d_next = dc_next - float(dc_cur)
    if abs(d_next) <= 0.006:
        return 0.0
    if dc_prev is not None:
        d_prev = float(dc_cur) - float(dc_prev)
        if d_prev * d_next <= 0.0:
            # Allow large (>0.035) RC step recovery on line 0 of a step, reject ringing
            if abs(d_next) < 0.035:
                return 0.0
            mag = 0.5 * (abs(d_next) - 0.006)
        else:
            mag = min(abs(d_next), 1.35 * abs(d_prev) + 0.006) - 0.006
    else:
        mag = abs(d_next) - 0.006
    if mag <= 0.0:
        return 0.0
    return (1.0 if d_next > 0.0 else -1.0) * min(0.18, mag)


def estimate_porch_step_ring_coeffs(
    l_tbc: Sequence[float],
    hs: int,
    porch: int,
    v_blk: float,
    v_wht: float,
    ewma_k: Optional[List[Optional[float]]] = None,
) -> Tuple[float, float, float]:
    """
    Self-calibrate the zero-phase channel step response `(k0, k1, k3)` directly
    from the known `p_blk -> p_wht` calibration step on every scanline.
      - `k0`: step attenuation at offset `0` (before & after edge), always >= 0.
      - `k1`: signed sample-`+1` response (+ overshoot on Hi-Fi LPF, - smear on worn head).
      - `k3`: secondary Gibbs lobe at offset `+3` (0 when LPF is monotonic / smeared).
    """
    span = float(v_wht) - float(v_blk)
    if abs(span) < 0.14 or porch < 3 or len(l_tbc) <= hs + porch + 1:
        if ewma_k is not None and ewma_k[0] is not None and ewma_k[1] is not None and ewma_k[2] is not None:
            return float(ewma_k[0]), float(ewma_k[1]), float(ewma_k[2])
        return 0.0, 0.0, 0.0
    pw0 = float(l_tbc[hs + porch])
    pw1 = float(l_tbc[hs + porch + 1])
    pb_m1 = float(l_tbc[hs + porch - 1])
    k0_raw = 0.5 * (((float(v_wht) - pw0) / span) + ((pb_m1 - float(v_blk)) / span))
    k1_raw = (pw1 - float(v_wht)) / span
    k0 = max(0.0, min(0.28, k0_raw))
    k1 = max(-0.16, min(0.13, k1_raw))
    k3 = max(0.0, min(0.055, 0.42 * max(0.0, k1)))
    if ewma_k is not None:
        if ewma_k[0] is None or ewma_k[1] is None or ewma_k[2] is None:
            ewma_k[0], ewma_k[1], ewma_k[2] = k0, k1, k3
        else:
            ewma_k[0] = 0.75 * float(ewma_k[0]) + 0.25 * k0
            ewma_k[1] = 0.75 * float(ewma_k[1]) + 0.25 * k1
            ewma_k[2] = 0.75 * float(ewma_k[2]) + 0.25 * k3
        return float(ewma_k[0]), float(ewma_k[1]), float(ewma_k[2])
    return k0, k1, k3


def _dering_seams_inplace(
    out: Any,
    n_len: int,
    hs: int,
    porch: int,
    act_y: int,
    act_c: int,
    v_blk: float,
    v_wht: float,
    k0: float,
    k1: float,
    k3: float,
    *,
    do_luma: bool = True,
    do_chroma: bool = True,
) -> None:
    """In-place algebraic seam step de-ringing at `p_wht -> Y[0]` and `Y[-1] -> C[0]`."""
    if k0 <= 0.005 and abs(k1) <= 0.005:
        return
    span_abs = max(0.14, abs(float(v_wht) - float(v_blk)))
    max_step = 1.5 * span_abs
    ys = hs + 2 * porch
    ye = ys + act_y
    if do_luma and act_y >= 6 and ys + 3 < n_len:
        vw = float(v_wht)
        y0_true = (float(out[ys]) - k0 * vw) / max(0.5, 1.0 - k0)
        d_wy = max(-max_step, min(max_step, y0_true - vw))
        out[ys] = vw + d_wy
        out[ys + 1] = float(out[ys + 1]) - k1 * d_wy
        out[ys + 3] = float(out[ys + 3]) + k3 * d_wy
    if do_chroma and act_c >= 6 and act_y >= 6 and ye + 3 < n_len:
        denom = max(0.38, 1.0 - 2.0 * k0)
        d_yc = max(-max_step, min(max_step, (float(out[ye]) - float(out[ye - 1])) / denom))
        out[ye - 2] = float(out[ye - 2]) + k1 * d_yc
        out[ye - 1] = float(out[ye - 1]) - k0 * d_yc
        out[ye] = float(out[ye]) + k0 * d_yc
        out[ye + 1] = float(out[ye + 1]) - k1 * d_yc
        out[ye + 3] = float(out[ye + 3]) + k3 * d_yc


def dering_scanline_seams_stdlib(
    l_tbc: Sequence[float],
    hs: int,
    porch: int,
    act_y: int,
    act_c: int,
    v_blk: float,
    v_wht: float,
    k0: float,
    k1: float,
    k3: float,
    *,
    do_luma: bool = True,
    do_chroma: bool = True,
) -> List[float]:
    """Pure-stdlib copy + algebraic seam de-ringing for scanline `l_tbc`."""
    out = [float(v) for v in l_tbc]
    _dering_seams_inplace(
        out, len(out), hs, porch, act_y, act_c, v_blk, v_wht, k0, k1, k3,
        do_luma=do_luma, do_chroma=do_chroma,
    )
    return out


def dering_scanline_seams_numpy(
    l_tbc: Any,
    hs: int,
    porch: int,
    act_y: int,
    act_c: int,
    v_blk: float,
    v_wht: float,
    k0: float,
    k1: float,
    k3: float,
    *,
    do_luma: bool = True,
    do_chroma: bool = True,
) -> Any:
    """NumPy array copy + algebraic seam de-ringing for scanline `l_tbc`."""
    out = l_tbc.copy()
    _dering_seams_inplace(
        out, int(len(out)), hs, porch, act_y, act_c, v_blk, v_wht, k0, k1, k3,
        do_luma=do_luma, do_chroma=do_chroma,
    )
    return out


_STEP_TAP_BOUNDS: Tuple[Tuple[float, float], ...] = (
    (0.0, 0.42),
    (-0.22, 0.20),
    (-0.15, 0.16),
    (-0.10, 0.10),
    (-0.06, 0.06),
)


def _solve_linear_system_stdlib(A: Sequence[Sequence[float]], b: Sequence[float]) -> List[float]:
    """Pure-stdlib partial-pivoting Gaussian elimination for small dense normal equations."""
    n = len(b)
    if n == 0:
        return []
    M = [list(map(float, A[i])) + [float(b[i])] for i in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            return [0.0] * n
        if piv != col:
            M[col], M[piv] = M[piv], M[col]
        div = M[col][col]
        row_c = M[col]
        for j in range(col, n + 1):
            row_c[j] /= div
        for r in range(n):
            if r != col and M[r][col] != 0.0:
                f = M[r][col]
                row_r = M[r]
                for j in range(col, n + 1):
                    row_r[j] -= f * row_c[j]
    return [M[i][n] for i in range(n)]


def _apply_seam_step_taps_inplace(
    arr: Any,
    n_len: int,
    seam_idx: int,
    step_amp: float,
    taps: Sequence[float],
    start_bound: int = 0,
    end_bound: Optional[int] = None,
) -> None:
    """Subtract zero-phase unit-step error symmetrically around `seam_idx`."""
    hi = n_len if end_bound is None else min(n_len, int(end_bound))
    lo = max(0, int(start_bound))
    for k, ek in enumerate(taps):
        ekf = float(ek)
        if abs(ekf) < 1e-7:
            continue
        err_r = (-ekf if k == 0 else ekf) * step_amp
        ir = seam_idx + k
        if lo <= ir < hi:
            arr[ir] = float(arr[ir]) - err_r
        il = seam_idx - 1 - k
        if lo <= il < hi:
            arr[il] = float(arr[il]) + err_r


def estimate_scanline_step_taps(
    lines_batch: Sequence[Sequence[float]],
    hs: int,
    porch: int,
    prev_taps: Optional[Sequence[float]] = None,
    n_taps: int = 5,
) -> Tuple[float, ...]:
    """
    Self-calibrate multi-tap channel step error `(e0, e1, ..., e_{K-1})` across a batch
    of alternating-polarity scanlines using only the unclipped back-porch & white-ref segments.
    Eliminates per-line wire DC offsets by demeaning, separating H-sync polarity asymmetry
    from the symmetric step response.
    """
    K = min(int(n_taps), max(2, int(porch)))
    if prev_taps is not None and len(prev_taps) >= K:
        fallback = tuple(float(prev_taps[k]) for k in range(K))
    else:
        fallback = tuple([0.0] * K)
    if porch < 3 or not lines_batch:
        return fallback

    ys = hs + 2 * porch
    P2 = 2 * porch
    s_ratio = 0.915 / 1.10
    line_info: List[Tuple[Sequence[float], float, float, float]] = []
    has_pos = False
    has_neg = False
    for l in lines_batch:
        if len(l) <= ys + 1:
            continue
        vb, vw = measure_porch_pair_stdlib(l, hs, porch)
        sp = float(vw) - float(vb)
        if abs(sp) < 0.14:
            continue
        pol = 1.0 if sp > 0.0 else -1.0
        if pol > 0.0:
            has_pos = True
        else:
            has_neg = True
        line_info.append((l, pol, 0.5 * (float(vb) + float(vw)), abs(sp)))

    if not line_info:
        return fallback
    if not (has_pos and has_neg):
        if prev_taps is not None and len(prev_taps) >= K:
            return fallback
        l0, pol0, dc0, sp0 = line_info[0]
        vb0 = dc0 - 0.5 * pol0 * sp0
        vw0 = dc0 + 0.5 * pol0 * sp0
        k0, k1, k3 = estimate_porch_step_ring_coeffs(l0, hs, porch, vb0, vw0)
        mapped = (k0, k1, 0.0, -k3, 0.0)
        return tuple(mapped[:K])

    taps = list(fallback)
    M = 1 + K
    inv_p2 = 1.0 / float(P2)
    hs_half = hs // 2
    p_mid = hs + porch
    n_lines = float(len(line_info))

    for _it in range(3):
        ATA = [[0.0] * M for _ in range(M)]
        ATy = [0.0] * M
        for l, pol, dc0, sp0 in line_info:
            vw_cur = dc0 + 0.5 * pol * sp0
            e0c = taps[0]
            y0_true = (float(l[ys]) - e0c * vw_cur) / max(0.45, 1.0 - e0c)
            d_wy_n = max(-1.5, min(1.5, (y0_true - vw_cur) / max(0.14, sp0)))
            seams = (
                (hs_half, 2.0 * s_ratio),
                (hs, -0.5 * pol - s_ratio),
                (p_mid, pol),
                (ys, d_wy_n),
            )
            X = [[0.0] * M for _ in range(P2)]
            yv = [float(l[hs + idx_l]) for idx_l in range(P2)]
            for idx_l in range(P2):
                i = hs + idx_l
                X[idx_l][0] = -0.5 * pol if idx_l < porch else 0.5 * pol
                for k in range(K):
                    bk = 0.0
                    s_w = -1.0 if k == 0 else 1.0
                    for s_idx, d_n in seams:
                        if i == s_idx + k:
                            bk += s_w * d_n
                        if i == s_idx - 1 - k:
                            bk -= s_w * d_n
                    X[idx_l][1 + k] = bk
            ym = sum(yv) * inv_p2
            xm = [sum(X[r][c] for r in range(P2)) * inv_p2 for c in range(M)]
            for r in range(P2):
                yr = yv[r] - ym
                xr = [X[r][c] - xm[c] for c in range(M)]
                for a in range(M):
                    xa = xr[a]
                    ATy[a] += xa * yr
                    row_a = ATA[a]
                    for b in range(a, M):
                        row_a[b] += xa * xr[b]
        for a in range(M):
            for b in range(a):
                ATA[a][b] = ATA[b][a]
        reg_scale = max(1e-4, 1e-4 * n_lines)
        for k in range(K):
            ATA[1 + k][1 + k] += reg_scale * (1.0 + 0.5 * float(k))
        sol = _solve_linear_system_stdlib(ATA, ATy)
        if sol[0] <= 0.14:
            return fallback
        sp_est = max(0.14, sol[0])
        inv_sp = 1.0 / sp_est
        new_taps: List[float] = []
        for k in range(K):
            lo_b, hi_b = _STEP_TAP_BOUNDS[min(k, len(_STEP_TAP_BOUNDS) - 1)]
            val = sol[1 + k] * inv_sp
            new_taps.append(lo_b if val < lo_b else (hi_b if val > hi_b else val))
        taps = new_taps
        line_info = [(l, pol, dc0, sp_est) for (l, pol, dc0, _) in line_info]

    if prev_taps is not None and len(prev_taps) >= K and any(abs(float(v)) > 1e-6 for v in prev_taps[:K]):
        return tuple(0.65 * float(prev_taps[k]) + 0.35 * taps[k] for k in range(K))
    return tuple(taps)


def dering_scanline_multitap_inplace(
    out: Any,
    n_len: int,
    hs: int,
    porch: int,
    act_y: int,
    act_c: int,
    v_blk_init: float,
    v_wht_init: float,
    taps: Sequence[float],
    *,
    do_luma: bool = True,
    do_chroma: bool = True,
    pal_end_zero: bool = False,
) -> Tuple[float, float]:
    """
    In-place polarity-unbiased porch refinement and 6-seam multi-tap algebraic
    step de-ringing across H-sync, porches, `p_wht -> Y[0]`, `Y[-1] -> C[0]`, and `C[-1] -> sync`.
    """
    span_init = float(v_wht_init) - float(v_blk_init)
    abs_sp_init = abs(span_init)
    if (
        not taps
        or float(taps[0]) <= 0.005
        or (len(taps) >= 2 and float(taps[0]) < 0.05 and abs(float(taps[1])) > 1.5 * float(taps[0]))
        or porch < 3
        or abs_sp_init < 0.14
    ):
        return float(v_blk_init), float(v_wht_init)

    ys = hs + 2 * porch
    if n_len <= ys + 1:
        return float(v_blk_init), float(v_wht_init)

    e0 = float(taps[0])
    s_ratio = 0.915 / 1.10
    hs_half = hs // 2
    p_mid = hs + porch
    trim = 2 if porch >= 6 else (1 if porch >= 4 else 0)
    b0, b1 = hs + trim, max(hs + trim + 1, p_mid - trim)
    w0, w1 = p_mid + trim, max(p_mid + trim + 1, ys - trim)

    vb = float(v_blk_init)
    vw = float(v_wht_init)
    n_lp = min(n_len, ys + 2)
    lp_src = [float(out[i]) for i in range(n_lp)]
    for _ in range(2):
        sp = vw - vb
        dc = 0.5 * (vb + vw)
        s_amp = s_ratio * abs(sp)
        max_sp = 1.5 * abs(sp)
        lp = list(lp_src)
        _apply_seam_step_taps_inplace(lp, n_lp, hs_half, 2.0 * s_amp, taps)
        _apply_seam_step_taps_inplace(lp, n_lp, hs, vb - (dc + s_amp), taps)
        _apply_seam_step_taps_inplace(lp, n_lp, p_mid, sp, taps)
        y0_est = (lp[ys] - e0 * vw) / max(0.45, 1.0 - e0)
        d_wy_p = max(-max_sp, min(max_sp, y0_est - vw))
        _apply_seam_step_taps_inplace(lp, n_lp, ys, d_wy_p, taps)
        cand_vb = sum(lp[b0:b1]) / float(max(1, b1 - b0))
        cand_vw = sum(lp[w0:w1]) / float(max(1, w1 - w0))
        cand_sp = cand_vw - cand_vb
        if (
            cand_sp * span_init > 0.0
            and abs(cand_sp) >= max(0.14, 0.65 * abs_sp_init)
            and abs(cand_sp) <= 1.35 * abs_sp_init
        ):
            vb, vw = cand_vb, cand_vw
        else:
            vb, vw = float(v_blk_init), float(v_wht_init)
            break

    sp = vw - vb
    dc = 0.5 * (vb + vw)
    abs_sp = max(0.14, abs(sp))
    max_step = 1.5 * abs_sp
    s_amp = s_ratio * abs_sp

    # 1..3: Deterministic H-sync & porch seams
    _apply_seam_step_taps_inplace(out, n_len, hs_half, 2.0 * s_amp, taps)
    _apply_seam_step_taps_inplace(out, n_len, hs, vb - (dc + s_amp), taps)
    _apply_seam_step_taps_inplace(out, n_len, p_mid, sp, taps)

    # 4: p_wht -> Y[0] (or p_wht -> C[0] when chroma-only act_y == 0)
    if do_luma and act_y >= 6 and ys + 3 < n_len:
        y0_true = (float(out[ys]) - e0 * vw) / max(0.45, 1.0 - e0)
        d_wy = max(-max_step, min(max_step, y0_true - vw))
        _apply_seam_step_taps_inplace(out, n_len, ys, d_wy, taps)
    elif do_chroma and act_y == 0 and act_c >= 6 and ys + 3 < n_len:
        c0_true = (float(out[ys]) - e0 * vw) / max(0.45, 1.0 - e0)
        d_wc = max(-max_step, min(max_step, c0_true - vw))
        _apply_seam_step_taps_inplace(out, n_len, ys, d_wc, taps)

    # 5: Y[-1] -> C[0] (or neutral guard `dc` when luma-only M5 has act_c > 0)
    ye = ys + act_y
    if do_chroma and act_c >= 6 and act_y >= 6 and ye + 3 < n_len:
        denom = max(0.30, 1.0 - 2.0 * e0)
        d_yc = max(-max_step, min(max_step, (float(out[ye]) - float(out[ye - 1])) / denom))
        _apply_seam_step_taps_inplace(out, n_len, ye, d_yc, taps)
    elif do_luma and (not do_chroma) and act_c > 0 and act_y >= 6 and ye < n_len:
        y_end_true = (float(out[ye - 1]) - e0 * dc) / max(0.45, 1.0 - e0)
        d_yg = max(-max_step, min(max_step, dc - y_end_true))
        _apply_seam_step_taps_inplace(out, n_len, ye, d_yg, taps, end_bound=ye)

    # 6: C[-1] (or Y[-1] + neutral guard) -> next line H-sync low (-s_amp around dc)
    if do_chroma and act_c >= 6 and ye + act_c <= n_len:
        c_end_nom = dc if pal_end_zero else float(out[ye + act_c - 1])
        d_cs = max(-max_step, min(max_step, (dc - s_amp) - c_end_nom))
        _apply_seam_step_taps_inplace(out, n_len, ye + act_c, d_cs, taps, end_bound=ye + act_c)
    elif do_luma and (not do_chroma) and act_y >= 6 and ye + act_c <= n_len:
        y_end_nom = dc if (pal_end_zero or act_c > 0) else float(out[ye - 1])
        d_ys = max(-max_step, min(max_step, (dc - s_amp) - y_end_nom))
        _apply_seam_step_taps_inplace(out, n_len, ye + act_c, d_ys, taps, end_bound=ye + act_c)

    return vb, vw


def dering_scanline_multitap_stdlib(
    l_tbc: Sequence[float],
    hs: int,
    porch: int,
    act_y: int,
    act_c: int,
    v_blk_init: float,
    v_wht_init: float,
    taps: Sequence[float],
    *,
    do_luma: bool = True,
    do_chroma: bool = True,
    pal_end_zero: bool = False,
) -> Tuple[List[float], float, float]:
    """Pure-stdlib copy + multi-tap 6-seam algebraic de-ringing + clean porch refinement."""
    out = [float(v) for v in l_tbc]
    vb, vw = dering_scanline_multitap_inplace(
        out,
        len(out),
        hs,
        porch,
        act_y,
        act_c,
        v_blk_init,
        v_wht_init,
        taps,
        do_luma=do_luma,
        do_chroma=do_chroma,
        pal_end_zero=pal_end_zero,
    )
    return out, vb, vw


def dering_scanline_multitap_numpy(
    l_tbc: Any,
    hs: int,
    porch: int,
    act_y: int,
    act_c: int,
    v_blk_init: float,
    v_wht_init: float,
    taps: Sequence[float],
    *,
    do_luma: bool = True,
    do_chroma: bool = True,
    pal_end_zero: bool = False,
) -> Tuple[Any, float, float]:
    """NumPy array copy + multi-tap 6-seam algebraic de-ringing + clean porch refinement."""
    out = l_tbc.copy()
    vb, vw = dering_scanline_multitap_inplace(
        out,
        int(len(out)),
        hs,
        porch,
        act_y,
        act_c,
        v_blk_init,
        v_wht_init,
        taps,
        do_luma=do_luma,
        do_chroma=do_chroma,
        pal_end_zero=pal_end_zero,
    )
    return out, vb, vw


def apply_shadow_floor_toe_scalar(y_val: float, toe: float = _SHADOW_TOE_T) -> float:
    """Smooth C^1 Hermite shadow-floor toe clamping near-zero tape hiss cleanly to black."""
    if y_val <= 0.0:
        return 0.0
    if y_val >= toe or toe <= 1e-6:
        return 1.0 if y_val > 1.0 else y_val
    u = y_val / toe
    m0 = _SHADOW_TOE_SLOPE0
    return toe * (((m0 - 1.0) * u + (2.0 - 2.0 * m0)) * u * u + m0 * u)


def apply_shadow_floor_toe_numpy(y_arr: Any, np_mod: Any, toe: float = _SHADOW_TOE_T) -> Any:
    """Vectorized C^1 Hermite shadow-floor toe (`y >= toe` is 100% bit-identical)."""
    if toe <= 1e-6:
        return y_arr
    mask = (y_arr > 0.0) & (y_arr < toe)
    if not np_mod.any(mask):
        return y_arr
    out = y_arr.copy()
    u = out[mask] / toe
    m0 = _SHADOW_TOE_SLOPE0
    out[mask] = toe * (((m0 - 1.0) * u + (2.0 - 2.0 * m0)) * u * u + m0 * u)
    return out


def _nibble_to_signed4(nib: int) -> int:
    v = int(nib) & 0x0F
    if v >= 8:
        v -= 16
    return max(-7, min(7, v))


def _signed4_to_nibble(val: int) -> int:
    c = max(-7, min(7, int(val)))
    return (c + 16) & 0x0F if c < 0 else (c & 0x0F)


@dataclass(frozen=True)
class NBSCVisionMetadata:
    """
    3-Byte Dynamic Scene Metadata ("NBSC+ Vision") carried per field in CRC-16 VBI:
      - Byte 1 (`luma_compand`, 0..255):
          Rational shadow-stretch factor `k = (luma_compand / 255) * 2.20` (`gain = 1 + k`
          in `1.00x .. 3.20x`). Lifts dark scenes out of tape hiss on encode via
          `Y_enc = (1 + k) * Y / (1 + k * Y)` (preserving `1.0` highlights unclipped) and
          divides shadow noise by `1 + k` on decode via `Y_dec = Y_rx / (1 + k * (1 - Y_rx))`.
      - Byte 2 (`chroma_bias`, 0..255):
          Two signed 4-bit nibbles `(cb_q << 4) | cr_q` (`-7..+7`, `0` = neutral, step `0.022`)
          encoding dominant `(Cb, Cr)` scene tint normalization + dark-scene saturation lift.
      - Byte 3 (`region_hint`, 0..255):
          `((band_idx_6bit & 0x3F) << 2) | (region_weight_2bit & 0x03)` encoding primary
          vertical row band (`0..63 -> 0..H-1`) and Gaussian spatial focus weight (`0..3`).
    `(0x00, 0x00, 0x00)` is strictly neutral identity across all three bytes.
    """

    luma_compand: int = 0
    chroma_bias: int = 0
    region_hint: int = 0

    @property
    def is_neutral(self) -> bool:
        return (int(self.luma_compand) == 0) and (int(self.chroma_bias) == 0) and (int(self.region_hint) == 0)

    @property
    def luma_k(self) -> float:
        return (max(0, min(255, int(self.luma_compand))) / 255.0) * 2.20

    @property
    def luma_gain(self) -> float:
        return 1.0 + self.luma_k

    @property
    def cb_bias(self) -> float:
        return float(_nibble_to_signed4((int(self.chroma_bias) >> 4) & 0x0F)) * 0.022

    @property
    def cr_bias(self) -> float:
        return float(_nibble_to_signed4(int(self.chroma_bias) & 0x0F)) * 0.022

    @property
    def chroma_gain(self) -> float:
        return 1.0 + 1.40 * (self.luma_k / 2.20)

    @property
    def band_index(self) -> int:
        return (int(self.region_hint) >> 2) & 0x3F

    @property
    def band_center_norm(self) -> float:
        return float(self.band_index) / 63.0

    @property
    def region_weight(self) -> int:
        return int(self.region_hint) & 0x03

    def row_k(self, row_abs: int, height: int) -> float:
        k = self.luma_k
        rw = self.region_weight
        if k <= 1e-6 or rw == 0:
            return k
        r_norm = float(max(0, min(max(1, height) - 1, int(row_abs)))) / float(max(1, int(height) - 1))
        d = (r_norm - self.band_center_norm) / 0.25
        mult = (1.0 - 0.12 * float(rw)) + (0.24 * float(rw)) * math.exp(-0.5 * d * d)
        return max(0.0, k * mult)

    def to_bytes(self) -> bytes:
        return bytes(
            [
                max(0, min(255, int(self.luma_compand))),
                max(0, min(255, int(self.chroma_bias))),
                max(0, min(255, int(self.region_hint))),
            ]
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> "NBSCVisionMetadata":
        if len(data) < 3:
            return cls()
        return cls(
            luma_compand=int(data[0]) & 0xFF,
            chroma_bias=int(data[1]) & 0xFF,
            region_hint=int(data[2]) & 0xFF,
        )

    @classmethod
    def from_params(
        cls,
        luma_k: float,
        cb_bias: float = 0.0,
        cr_bias: float = 0.0,
        band_center_norm: float = 0.5,
        region_weight: int = 0,
    ) -> "NBSCVisionMetadata":
        lc = max(0, min(255, int(round((max(0.0, min(2.20, float(luma_k))) / 2.20) * 255.0))))
        cb_q = _signed4_to_nibble(int(round(float(cb_bias) / 0.022)))
        cr_q = _signed4_to_nibble(int(round(float(cr_bias) / 0.022)))
        cb_byte = ((cb_q & 0x0F) << 4) | (cr_q & 0x0F)
        rw = max(0, min(3, int(region_weight)))
        bi = 0 if rw == 0 and lc == 0 else max(0, min(63, int(round(max(0.0, min(1.0, float(band_center_norm))) * 63.0))))
        rh_byte = ((bi & 0x3F) << 2) | (rw & 0x03)
        return cls(luma_compand=lc, chroma_bias=cb_byte, region_hint=rh_byte)


def encode_vision_vbi_wave(meta: NBSCVisionMetadata, amp: float = 0.62) -> List[float]:
    """
    Encode 3-byte `NBSCVisionMetadata` into a standalone 8-byte CRC-16-CCITT VBI
    waveform (`b"NV1" + 3B + CRC16`, PRBS-scrambled bipolar NRZ, `144` samples).
    """
    body = VISION_MAGIC + meta.to_bytes()
    pkt = body + struct.pack("<H", crc16_ccitt(body))
    raw_bits = [(byte >> (7 - bi)) & 1 for byte in pkt for bi in range(8)]
    mask = _prbs_mask_bits(len(raw_bits))
    scr_bits = [rb ^ mb for rb, mb in zip(raw_bits, mask)]
    a_hi = float(amp)
    a_lo = -a_hi
    out = [0.0] * 8
    for b in scr_bits:
        val = a_hi if b else a_lo
        out.append(val)
        out.append(val)
    out.extend([0.0] * 8)
    return out


def decode_vision_vbi_wave(wave_seq: Sequence[float]) -> Tuple[Optional[NBSCVisionMetadata], bool]:
    """
    Demodulate a standalone `144`-sample Vision VBI waveform and verify `b"NV1"` + CRC-16.
    Returns `(NBSCVisionMetadata_or_None, crc_ok)`.
    """
    total_bits = VISION_PKT_BYTES * 8
    need = 8 + total_bits * 2
    if not wave_seq or len(wave_seq) < need:
        return None, False
    interior = wave_seq[8 : 8 + total_bits * 2]
    dc = sum(float(x) for x in interior) / float(len(interior))
    scr_bits: List[int] = [
        1 if (0.5 * (float(interior[2 * bi]) + float(interior[2 * bi + 1])) - dc) >= 0.0 else 0
        for bi in range(total_bits)
    ]
    mask = _prbs_mask_bits(total_bits)
    plain_bits = [sb ^ mb for sb, mb in zip(scr_bits, mask)]
    pkt = bytearray(VISION_PKT_BYTES)
    for byte_i in range(VISION_PKT_BYTES):
        val = 0
        off = byte_i * 8
        for k_b in range(8):
            val = (val << 1) | plain_bits[off + k_b]
        pkt[byte_i] = val
    if bytes(pkt[:3]) != VISION_MAGIC:
        return None, False
    body = bytes(pkt[:6])
    crc_got = struct.unpack_from("<H", pkt, 6)[0]
    if crc16_ccitt(body) != crc_got:
        return None, False
    return NBSCVisionMetadata.from_bytes(body[3:6]), True


def embed_vision_in_vbi_data_payload(user_payload: bytes, meta: NBSCVisionMetadata) -> bytes:
    """Embed `b"NV1" + 3 Vision bytes` into bytes `[10:16]` of a 16-byte VBI data packet."""
    base = bytearray(bytes(user_payload or b"")[:VBI_DATA_PAYLOAD_BYTES].ljust(VBI_DATA_PAYLOAD_BYTES, b"\x00"))
    base[10:16] = VISION_MAGIC + meta.to_bytes()
    return bytes(base)


def extract_vision_from_vbi_data_payload(payload: Optional[bytes]) -> Optional[NBSCVisionMetadata]:
    """Extract `NBSCVisionMetadata` from a CRC-verified 16-byte VBI data packet if tagged `b"NV1"`."""
    if not payload:
        return None
    if len(payload) >= 16 and payload[10:13] == VISION_MAGIC:
        return NBSCVisionMetadata.from_bytes(payload[13:16])
    if len(payload) >= 6 and payload[0:3] == VISION_MAGIC:
        return NBSCVisionMetadata.from_bytes(payload[3:6])
    return None


class NBSCVisionEncoderTracker:
    """
    O(1)-memory streaming NBSC+ Vision scene analyzer with hysteresis deadband and
    bounded per-frame slew rate (preventing brightness/chroma pumping on cuts).
    """

    def __init__(self, color: bool = True) -> None:
        self.color = bool(color)
        self._init = False
        self._roll_k: float = 0.0
        self._roll_cb: float = 0.0
        self._roll_cr: float = 0.0
        self._roll_band: float = 0.5
        self._roll_rw: float = 0.0
        self._commit_k: float = 0.0
        self._commit_cb: float = 0.0
        self._commit_cr: float = 0.0
        self._active_k: float = 0.0
        self._active_cb: float = 0.0
        self._active_cr: float = 0.0
        self._active_band: float = 0.5
        self._active_rw: int = 0

    def step_and_compand_numpy(
        self,
        Y_img: Any,
        Cb_img: Any,
        Cr_img: Any,
        np_mod: Any,
    ) -> Tuple[NBSCVisionMetadata, Any, Any, Any]:
        """
        Analyze current `(Y_img, Cb_img, Cr_img)` in O(1) memory, update hysteresis +
        slewed 3-byte `NBSCVisionMetadata`, and return `(meta, Y_enc, Cb_enc, Cr_enc)`.
        """
        np = np_mod
        H = int(Y_img.shape[0])
        mean_y = float(np.mean(Y_img))
        p90_y = float(np.percentile(Y_img, 90))

        # Only stretch genuinely dark / low-key scenes so standard bright test patterns stay 1:1
        if mean_y < 0.26 and p90_y < 0.62:
            eff_ceil = max(mean_y * 1.35, p90_y * 0.72)
            raw_k = min(2.20, max(0.0, (0.48 - eff_ceil) * 4.2))
        else:
            raw_k = 0.0

        raw_cb = 0.0
        raw_cr = 0.0
        if self.color and raw_k > 0.08:
            m_cb = float(np.mean(Cb_img)) - 0.5
            m_cr = float(np.mean(Cr_img)) - 0.5
            if abs(m_cb) >= 0.025:
                raw_cb = max(-0.154, min(0.154, m_cb))
            if abs(m_cr) >= 0.025:
                raw_cr = max(-0.154, min(0.154, m_cr))

        # 8-band vertical profile for Byte 3 (`region_hint`)
        n_b = min(8, max(1, H))
        row_means = np.mean(Y_img, axis=1)
        band_sz = max(1, H // n_b)
        b_vals = [float(np.mean(row_means[bi * band_sz : min(H, (bi + 1) * band_sz)])) for bi in range(n_b)]
        min_bi = min(range(len(b_vals)), key=lambda i: b_vals[i])
        spread_b = max(b_vals) - b_vals[min_bi]
        raw_band = (float(min_bi) + 0.5) / float(n_b)
        raw_rw = 0.0
        if raw_k > 0.12 and spread_b >= 0.06:
            raw_rw = min(3.0, spread_b * 12.0)

        if not self._init:
            self._roll_k = raw_k
            self._roll_cb = raw_cb
            self._roll_cr = raw_cr
            self._roll_band = raw_band
            self._roll_rw = raw_rw
            self._commit_k = raw_k if raw_k >= 0.10 else 0.0
            self._commit_cb = raw_cb
            self._commit_cr = raw_cr
            self._active_k = self._commit_k
            self._active_cb = self._commit_cb
            self._active_cr = self._commit_cr
            self._active_band = raw_band
            self._active_rw = int(round(raw_rw))
            self._init = True
        else:
            alpha = 0.25
            self._roll_k = (1.0 - alpha) * self._roll_k + alpha * raw_k
            self._roll_cb = (1.0 - alpha) * self._roll_cb + alpha * raw_cb
            self._roll_cr = (1.0 - alpha) * self._roll_cr + alpha * raw_cr
            self._roll_band = (1.0 - alpha) * self._roll_band + alpha * raw_band
            self._roll_rw = (1.0 - alpha) * self._roll_rw + alpha * raw_rw

            # Hysteresis deadband: commit new target only on meaningful scene shift
            if abs(self._roll_k - self._commit_k) >= 0.10 or (self._roll_k < 0.04 and self._commit_k > 0.0):
                self._commit_k = 0.0 if self._roll_k < 0.04 else self._roll_k
            if abs(self._roll_cb - self._commit_cb) >= 0.022 or (abs(self._roll_cb) < 0.012 and self._commit_cb != 0.0):
                self._commit_cb = 0.0 if abs(self._roll_cb) < 0.012 else self._roll_cb
            if abs(self._roll_cr - self._commit_cr) >= 0.022 or (abs(self._roll_cr) < 0.012 and self._commit_cr != 0.0):
                self._commit_cr = 0.0 if abs(self._roll_cr) < 0.012 else self._roll_cr

            # Smooth bounded per-frame slew (prevents brightness/chroma pumping on cuts)
            dk = max(-0.18, min(0.18, self._commit_k - self._active_k))
            self._active_k = max(0.0, min(2.20, self._active_k + dk))
            dcb = max(-0.022, min(0.022, self._commit_cb - self._active_cb))
            dcr = max(-0.022, min(0.022, self._commit_cr - self._active_cr))
            self._active_cb = max(-0.154, min(0.154, self._active_cb + dcb))
            self._active_cr = max(-0.154, min(0.154, self._active_cr + dcr))
            dband = max(-0.08, min(0.08, self._roll_band - self._active_band))
            self._active_band = max(0.0, min(1.0, self._active_band + dband))
            if abs(self._roll_rw - float(self._active_rw)) >= 0.75:
                self._active_rw = max(0, min(3, int(round(self._roll_rw))))
            if self._active_k < 0.05:
                self._active_rw = 0

        meta = NBSCVisionMetadata.from_params(
            luma_k=self._active_k,
            cb_bias=self._active_cb,
            cr_bias=self._active_cr,
            band_center_norm=self._active_band,
            region_weight=self._active_rw,
        )
        if meta.is_neutral:
            return meta, Y_img, Cb_img, Cr_img

        # Apply exact quantized `meta` forward companding: lift shadow luma & boost weak dark-scene chroma
        k_vec = np.asarray([meta.row_k(r, H) for r in range(H)], dtype=np.float64)[:, None]
        Y_enc = np.clip(((1.0 + k_vec) * Y_img) / (1.0 + k_vec * Y_img), 0.0, 1.0)
        if self.color and (meta.chroma_bias != 0 or meta.luma_compand > 0):
            cg = meta.chroma_gain
            Cb_enc = np.clip(0.5 + (Cb_img - 0.5) * cg, 0.03, 0.97)
            Cr_enc = np.clip(0.5 + (Cr_img - 0.5) * cg, 0.03, 0.97)
        else:
            Cb_enc, Cr_enc = Cb_img, Cr_img
        return meta, Y_enc, Cb_enc, Cr_enc


class NBSCVisionDecoderTracker:
    """
    O(1)-memory streaming NBSC+ Vision decoder state.
    Applies exact inverse companding when CRC-16 passes, holds/decays smoothly
    across brief VBI dropouts, and stays 100% neutral on legacy WAVs.
    """

    def __init__(self, enabled: bool = False, color: bool = True) -> None:
        self.enabled = bool(enabled)
        self.color = bool(color)
        self.last_meta: NBSCVisionMetadata = NBSCVisionMetadata()
        self.miss_streak: int = 0
        self.packets_checked: int = 0
        self.packets_verified: int = 0

    def update(self, rx_meta: Optional[NBSCVisionMetadata], crc_ok: bool) -> NBSCVisionMetadata:
        if not self.enabled:
            return NBSCVisionMetadata()
        self.packets_checked += 1
        if crc_ok and rx_meta is not None:
            self.packets_verified += 1
            self.last_meta = rx_meta
            self.miss_streak = 0
            return rx_meta
        self.miss_streak += 1
        if self.miss_streak <= 4 or self.last_meta.is_neutral:
            return self.last_meta
        # Gentle decay back toward neutral on prolonged VBI loss (no sudden pop)
        decayed_k = self.last_meta.luma_k * 0.80
        decayed_cb = self.last_meta.cb_bias * 0.80
        decayed_cr = self.last_meta.cr_bias * 0.80
        self.last_meta = NBSCVisionMetadata.from_params(
            luma_k=0.0 if decayed_k < 0.04 else decayed_k,
            cb_bias=0.0 if abs(decayed_cb) < 0.011 else decayed_cb,
            cr_bias=0.0 if abs(decayed_cr) < 0.011 else decayed_cr,
            band_center_norm=self.last_meta.band_center_norm,
            region_weight=self.last_meta.region_weight if decayed_k >= 0.08 else 0,
        )
        return self.last_meta

    def decompand_field_rows(
        self,
        Y_rows: Any,
        C_rows: Any,
        rows_ch: Sequence[int],
        height: int,
        meta: NBSCVisionMetadata,
        np_mod: Optional[Any] = None,
    ) -> Tuple[Any, Any]:
        """Invert `NBSCVisionMetadata` on decoded field rows (NumPy or pure-stdlib)."""
        if not self.enabled or meta.is_neutral or not rows_ch:
            return Y_rows, C_rows

        cg = meta.chroma_gain
        inv_cg = 1.0 / max(1e-6, cg)
        cb_b = meta.cb_bias
        cr_b = meta.cr_bias
        do_chroma = bool(self.color and (meta.chroma_bias != 0 or meta.luma_compand > 0))

        if np_mod is not None:
            np = np_mod
            k_col = np.asarray([meta.row_k(r, height) for r in rows_ch], dtype=np.float64)[:, None]
            Y_dec = np.clip(Y_rows / np.maximum(1e-6, 1.0 + k_col * (1.0 - Y_rows)), 0.0, 1.0)
            # Re-apply subtle shadow-floor toe after decompanding to sweep residual floor
            Y_dec = apply_shadow_floor_toe_numpy(Y_dec, np)
            if do_chroma:
                c_lin = (C_rows - 0.5) * inv_cg
                if meta.chroma_bias != 0:
                    bias_col = np.asarray(
                        [cb_b if (int(r) % 2 == 0) else cr_b for r in rows_ch],
                        dtype=np.float64,
                    )[:, None]
                    # Stabilize dark-shadow tint (<0.30 Y) using CRC-verified Byte 2 anchor while leaving highlights 1:1
                    w_tint = 0.52 * np.clip((0.30 - Y_dec) / 0.24, 0.0, 1.0)
                    c_lin = (1.0 - w_tint) * c_lin + w_tint * bias_col
                C_dec = np.clip(0.5 + c_lin, 0.0, 1.0)
            else:
                C_dec = C_rows
            return Y_dec, C_dec

        n_r = len(rows_ch)
        Y_out = [list(row) for row in Y_rows]
        C_out = [list(row) for row in C_rows] if do_chroma else C_rows
        for r_idx in range(n_r):
            r_abs = int(rows_ch[r_idx])
            kr = meta.row_k(r_abs, height)
            y_row = Y_out[r_idx]
            if kr > 1e-6:
                for x_i, yv in enumerate(y_row):
                    yd = yv / max(1e-6, 1.0 + kr * (1.0 - yv))
                    yd = 0.0 if yd < 0.0 else (1.0 if yd > 1.0 else yd)
                    y_row[x_i] = apply_shadow_floor_toe_scalar(yd)
            if do_chroma:
                b_c = cb_b if (r_abs % 2 == 0) else cr_b
                c_row = C_out[r_idx]
                has_b = meta.chroma_bias != 0
                for x_i, cv in enumerate(c_row):
                    cl = (cv - 0.5) * inv_cg
                    if has_b:
                        yv_d = y_row[x_i]
                        wt = 0.52 * max(0.0, min(1.0, (0.30 - yv_d) / 0.24))
                        cl = (1.0 - wt) * cl + wt * b_c
                    cd = 0.5 + cl
                    c_row[x_i] = 0.0 if cd < 0.0 else (1.0 if cd > 1.0 else cd)
        return Y_out, C_out

