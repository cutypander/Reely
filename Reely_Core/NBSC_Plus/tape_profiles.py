#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pure-stdlib config-driven cassette tape profiles for NBSC+ Movie Mode v2."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Dict, Tuple

from .crt_recon import CRTReconConfig

DEFAULT_SR = 48000
CDDA_SAMPLE_RATE = 44100
CDDA_SECTOR_SAMPLES = 588
CDDA_SECTOR_BYTES = 2352


@dataclass(frozen=True)
class TapeChannelSpec:
    """Physical analog tape channel envelope specification."""

    lp_hz: float = 10800.0
    snr_db: float = 47.0
    saturation_drive: float = 1.25
    speed_err: float = 0.006
    wow_depth: float = 0.0018
    flutter_depth: float = 0.0007


@dataclass(frozen=True)
class SketchyPackingConfig:
    """Scanline, pre-frame header, chroma, lookahead, and DOC geometry for Movie Mode v2."""

    disp_w: int = 160
    tx_w: int = 80
    height: int = 120
    interlace: int = 2
    sr: int = DEFAULT_SR
    hs: int = 10
    porch: int = 5
    act_y: int = 120
    cw_half: int = 8
    act_c: int = 12
    vs_samples: int = 96
    hdr_spb: int = 5
    hdr_guard: int = 12
    pilot_hz: float = 3600.0
    audio_lp_hz: float = 3000.0
    vbb_hi_hz: float = 7200.0
    channel_lp_hz: float = 10800.0
    interleave_stride: int = 19
    grid_cols: int = 8
    grid_rows: int = 12
    scrub_bands: int = 6
    weave_mode: int = 0
    static_tile_mean_thr: float = 0.015
    static_tile_p90_thr: float = 0.045
    still_tile_mean_thr: float = 0.019
    still_tile_p90_thr: float = 0.052
    mv_search_radius: int = 3
    mv_conf_thr: float = 0.22
    mv_min_sad: float = 0.008
    freeze_lookahead_frames: int = 2
    scene_cut_mad_thr: float = 0.14
    doc_span_ratio: float = 0.76
    doc_burst_edge_dilate: bool = True
    doc_edge_neighbor_ratio: float = 0.90

    @property
    def lines_per_field(self) -> int:
        return self.height // self.interlace

    @property
    def n_tiles(self) -> int:
        return int(self.grid_rows) * int(self.grid_cols)

    @property
    def bitmap_bytes(self) -> int:
        return (self.n_tiles + 7) // 8

    @property
    def hdr_packet_bytes(self) -> int:
        return 4 + self.bitmap_bytes

    @property
    def hdr_bits(self) -> int:
        return 8 * self.hdr_packet_bytes

    @property
    def nom_line(self) -> int:
        return self.hs + 2 * self.porch + self.act_y + self.act_c

    @property
    def hdr_samples(self) -> int:
        return 2 * self.hdr_guard + self.hdr_bits * self.hdr_spb

    @property
    def field_samples(self) -> int:
        return self.vs_samples + self.hdr_samples + self.lines_per_field * self.nom_line + self.hs

    @property
    def fps(self) -> float:
        return float(self.sr) / float(self.field_samples)


@dataclass(frozen=True)
class TapeProfile:
    """Complete physical tape + NBSC+ Movie Mode v2 codec + CRT profile definition."""

    profile_id: int
    name: str
    reely_tier_key: str
    label: str
    tape_type: str
    channel_spec: TapeChannelSpec
    codec_cfg: SketchyPackingConfig
    crt_cfg: CRTReconConfig
    is_digital_optical: bool = False

    @property
    def native_fps(self) -> float:
        return self.codec_cfg.fps

    @property
    def native_budget_ms(self) -> float:
        return 1000.0 / max(self.codec_cfg.fps, 1e-6)


TYPE_I_FERRIC = TapeProfile(
    profile_id=0,
    name="TYPE_I_FERRIC",
    reely_tier_key="type_i",
    label="Type I Ferric (10.8 kHz | 47 dB)",
    tape_type="Type I (Fe2O3)",
    channel_spec=TapeChannelSpec(
        lp_hz=10800.0,
        snr_db=47.0,
        saturation_drive=1.25,
        speed_err=0.006,
        wow_depth=0.0018,
        flutter_depth=0.0007,
    ),
    codec_cfg=SketchyPackingConfig(
        disp_w=160,
        tx_w=80,
        height=120,
        interlace=2,
        hs=10,
        porch=5,
        act_y=120,
        cw_half=8,
        act_c=12,
        vs_samples=96,
        hdr_spb=5,
        hdr_guard=12,
        pilot_hz=3600.0,
        audio_lp_hz=3000.0,
        vbb_hi_hz=7200.0,
        channel_lp_hz=10800.0,
        interleave_stride=19,
        doc_span_ratio=0.76,
        doc_burst_edge_dilate=True,
        doc_edge_neighbor_ratio=0.90,
    ),
    crt_cfg=CRTReconConfig(grid_cols=8, grid_rows=12),
)

TYPE_II_CHROME = TapeProfile(
    profile_id=1,
    name="TYPE_II_CHROME",
    reely_tier_key="type_ii",
    label="Type II Chrome (14.8 kHz | 53 dB)",
    tape_type="Type II (CrO2 High-Bias)",
    channel_spec=TapeChannelSpec(
        lp_hz=14800.0,
        snr_db=53.0,
        saturation_drive=1.15,
        speed_err=0.0045,
        wow_depth=0.0012,
        flutter_depth=0.0005,
    ),
    codec_cfg=SketchyPackingConfig(
        disp_w=160,
        tx_w=80,
        height=120,
        interlace=2,
        hs=8,
        porch=4,
        act_y=72,
        cw_half=8,
        act_c=9,
        vs_samples=80,
        hdr_spb=4,
        hdr_guard=10,
        pilot_hz=3800.0,
        audio_lp_hz=3200.0,
        vbb_hi_hz=11000.0,
        channel_lp_hz=14800.0,
        interleave_stride=19,
        doc_span_ratio=0.76,
        doc_burst_edge_dilate=True,
        doc_edge_neighbor_ratio=0.90,
    ),
    crt_cfg=CRTReconConfig(grid_cols=8, grid_rows=12),
)

TYPE_IV_METAL = TapeProfile(
    profile_id=2,
    name="TYPE_IV_METAL",
    reely_tier_key="type_iv",
    label="Type IV Metal (18.0 kHz | 57 dB)",
    tape_type="Type IV (Metal Particle)",
    channel_spec=TapeChannelSpec(
        lp_hz=18000.0,
        snr_db=57.0,
        saturation_drive=1.08,
        speed_err=0.0035,
        wow_depth=0.0009,
        flutter_depth=0.0004,
    ),
    codec_cfg=SketchyPackingConfig(
        disp_w=160,
        tx_w=80,
        height=120,
        interlace=2,
        hs=8,
        porch=4,
        act_y=58,
        cw_half=8,
        act_c=8,
        vs_samples=72,
        hdr_spb=3,
        hdr_guard=10,
        pilot_hz=4000.0,
        audio_lp_hz=3400.0,
        vbb_hi_hz=14000.0,
        channel_lp_hz=18000.0,
        interleave_stride=19,
        doc_span_ratio=0.76,
        doc_burst_edge_dilate=True,
        doc_edge_neighbor_ratio=0.90,
    ),
    crt_cfg=CRTReconConfig(grid_cols=8, grid_rows=12),
)

CD_AUDIO = TapeProfile(
    profile_id=3,
    name="CD_AUDIO",
    reely_tier_key="cd_audio",
    label="CD_AUDIO (44.1 kHz | 19.5 kHz Flat)",
    tape_type="Red Book CD-DA (44.1 kHz PCM)",
    channel_spec=TapeChannelSpec(
        lp_hz=19500.0,
        snr_db=90.0,
        saturation_drive=1.0,
        speed_err=0.0,
        wow_depth=0.0,
        flutter_depth=0.0,
    ),
    codec_cfg=SketchyPackingConfig(
        sr=CDDA_SAMPLE_RATE,
        disp_w=160,
        tx_w=80,
        height=120,
        interlace=2,
        hs=8,
        porch=4,
        act_y=54,
        cw_half=8,
        act_c=8,
        vs_samples=72,
        hdr_spb=3,
        hdr_guard=10,
        pilot_hz=4000.0,
        audio_lp_hz=3400.0,
        vbb_hi_hz=10500.0,
        channel_lp_hz=19500.0,
        interleave_stride=19,
        doc_span_ratio=0.76,
        doc_burst_edge_dilate=True,
        doc_edge_neighbor_ratio=0.90,
    ),
    crt_cfg=CRTReconConfig(grid_cols=8, grid_rows=12),
    is_digital_optical=True,
)

PROFILE_ORDER: Tuple[str, ...] = (
    "TYPE_I_FERRIC",
    "TYPE_II_CHROME",
    "TYPE_IV_METAL",
)

OPTICAL_PROFILE_ORDER: Tuple[str, ...] = ("CD_AUDIO",)

ALL_PROFILE_ORDER: Tuple[str, ...] = (*PROFILE_ORDER, "CD_AUDIO")

TAPE_PROFILES: Dict[str, TapeProfile] = {
    "TYPE_I_FERRIC": TYPE_I_FERRIC,
    "TYPE_II_CHROME": TYPE_II_CHROME,
    "TYPE_IV_METAL": TYPE_IV_METAL,
    "CD_AUDIO": CD_AUDIO,
}

PROFILE_ID_TO_NAME: Dict[int, str] = {
    prof.profile_id: name for name, prof in TAPE_PROFILES.items()
}

REELY_TIER_TO_PROFILE_NAME: Dict[str, str] = {
    "type_i": "TYPE_I_FERRIC",
    "worn_portable": "TYPE_I_FERRIC",
    "type_ii": "TYPE_II_CHROME",
    "type_iv": "TYPE_IV_METAL",
    "cd_audio": "CD_AUDIO",
    "cd-da": "CD_AUDIO",
    "cdda": "CD_AUDIO",
    "optical": "CD_AUDIO",
}


def get_tape_profile(name_or_tier: str) -> TapeProfile:
    """Resolve a profile by canonical name (`TYPE_I_FERRIC`) or Reely tier key (`type_i`, `worn_portable`)."""
    raw = str(name_or_tier or "").strip()
    upper = raw.upper()
    if upper in TAPE_PROFILES:
        return TAPE_PROFILES[upper]
    lower = raw.lower()
    mapped = REELY_TIER_TO_PROFILE_NAME.get(lower)
    if mapped and mapped in TAPE_PROFILES:
        return TAPE_PROFILES[mapped]
    raise KeyError(
        f"Unknown TapeProfile {name_or_tier!r}. Available: {list(TAPE_PROFILES.keys())} / {list(REELY_TIER_TO_PROFILE_NAME.keys())}"
    )


def get_tape_profile_by_id(profile_id: int) -> TapeProfile:
    """Resolve a profile by numeric header ID (`0=Ferric`, `1=Chrome`, `2=Metal`)."""
    name = PROFILE_ID_TO_NAME.get(int(profile_id))
    if name is None:
        raise KeyError(f"Unknown TapeProfile id: {profile_id!r}")
    return TAPE_PROFILES[name]


def profile_with_grid(profile: TapeProfile, grid_cols: int, grid_rows: int) -> TapeProfile:
    """Return `profile` adjusted to `(grid_cols, grid_rows)` for backward-compatible 48/96-tile decode."""
    gc = int(grid_cols)
    gr = int(grid_rows)
    if profile.codec_cfg.grid_cols == gc and profile.codec_cfg.grid_rows == gr:
        return profile
    return replace(
        profile,
        codec_cfg=replace(profile.codec_cfg, grid_cols=gc, grid_rows=gr),
        crt_cfg=replace(profile.crt_cfg, grid_cols=gc, grid_rows=gr),
        is_digital_optical=profile.is_digital_optical,
    )
