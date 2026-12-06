#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pluggable pure-stdlib transport layer specs & planning helpers for NBSC+ Movie Mode v2."""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Any, Dict, List, Sequence, Tuple, Union

TRANSPORT_MONO_BASE: int = 1
TRANSPORT_MONO_DIRTY_ROW: int = 2
TRANSPORT_MONO_BURST_3_1: int = 3
TRANSPORT_STEREO_PINGPONG: int = 4
TRANSPORT_STEREO_SPLIT_YC: int = 5
TRANSPORT_STEREO_PARALLEL_LR: int = 6

TRANSPORT_MONO_AUTO: str = "mono_auto"
TRANSPORT_STEREO_AUTO: str = "stereo_auto"
MODESWAP_PAUSE_SAMPLES_DEFAULT: int = 2400  # 50.0 ms @ 48 kHz


@dataclass(frozen=True)
class MovieV2TransportSpec:
    """Transport framing behavior indexed by `NBSCStreamHeader.spp_c` (1..6)."""

    mode_id: int
    name: str
    label: str
    channels: int
    variable_length: bool
    allow_dirty_row_skip: bool
    allow_burst_3_1: bool
    extra_hdr_bytes: int


TRANSPORT_SPECS: Dict[int, MovieV2TransportSpec] = {
    TRANSPORT_MONO_BASE: MovieV2TransportSpec(
        mode_id=TRANSPORT_MONO_BASE,
        name="mono_base",
        label="Mono Base (Fixed 60L | 96t)",
        channels=1,
        variable_length=False,
        allow_dirty_row_skip=False,
        allow_burst_3_1=False,
        extra_hdr_bytes=0,
    ),
    TRANSPORT_MONO_DIRTY_ROW: MovieV2TransportSpec(
        mode_id=TRANSPORT_MONO_DIRTY_ROW,
        name="mono_dirty_row",
        label="Mono Dirty-Row Skip (Variable FPS)",
        channels=1,
        variable_length=True,
        allow_dirty_row_skip=True,
        allow_burst_3_1=False,
        extra_hdr_bytes=2,
    ),
    TRANSPORT_MONO_BURST_3_1: MovieV2TransportSpec(
        mode_id=TRANSPORT_MONO_BURST_3_1,
        name="mono_burst_3_1",
        label="Mono Dirty-Row + 3:1 Action Burst",
        channels=1,
        variable_length=True,
        allow_dirty_row_skip=True,
        allow_burst_3_1=True,
        extra_hdr_bytes=2,
    ),
    TRANSPORT_STEREO_PINGPONG: MovieV2TransportSpec(
        mode_id=TRANSPORT_STEREO_PINGPONG,
        name="stereo_pingpong",
        label="Stereo Ping-Pong (L/R Alternating Full-BW)",
        channels=2,
        variable_length=True,
        allow_dirty_row_skip=True,
        allow_burst_3_1=False,
        extra_hdr_bytes=2,
    ),
    TRANSPORT_STEREO_SPLIT_YC: MovieV2TransportSpec(
        mode_id=TRANSPORT_STEREO_SPLIT_YC,
        name="stereo_split_yc",
        label="Stereo Split-Track (L=Luma, R=Aud+Chroma)",
        channels=2,
        variable_length=True,
        allow_dirty_row_skip=True,
        allow_burst_3_1=False,
        extra_hdr_bytes=2,
    ),
    TRANSPORT_STEREO_PARALLEL_LR: MovieV2TransportSpec(
        mode_id=TRANSPORT_STEREO_PARALLEL_LR,
        name="stereo_parallel_lr",
        label="Stereo Parallel L+R Split-Lines",
        channels=2,
        variable_length=True,
        allow_dirty_row_skip=True,
        allow_burst_3_1=False,
        extra_hdr_bytes=2,
    ),
}

_TRANSPORT_NAME_ALIASES: Dict[str, int] = {
    "mono_base": TRANSPORT_MONO_BASE,
    "base": TRANSPORT_MONO_BASE,
    "fixed": TRANSPORT_MONO_BASE,
    "mono_dirty_row": TRANSPORT_MONO_DIRTY_ROW,
    "dirty_row": TRANSPORT_MONO_DIRTY_ROW,
    "dirty": TRANSPORT_MONO_DIRTY_ROW,
    "mono_burst_3_1": TRANSPORT_MONO_BURST_3_1,
    "burst_3_1": TRANSPORT_MONO_BURST_3_1,
    "burst": TRANSPORT_MONO_BURST_3_1,
    "stereo_pingpong": TRANSPORT_STEREO_PINGPONG,
    "pingpong": TRANSPORT_STEREO_PINGPONG,
    "ping_pong": TRANSPORT_STEREO_PINGPONG,
    "stereo_split_yc": TRANSPORT_STEREO_SPLIT_YC,
    "split_yc": TRANSPORT_STEREO_SPLIT_YC,
    "split_track": TRANSPORT_STEREO_SPLIT_YC,
    "stereo_split": TRANSPORT_STEREO_SPLIT_YC,
    "stereo_parallel_lr": TRANSPORT_STEREO_PARALLEL_LR,
    "parallel_lr": TRANSPORT_STEREO_PARALLEL_LR,
    "parallel": TRANSPORT_STEREO_PARALLEL_LR,
    "stereo_parallel": TRANSPORT_STEREO_PARALLEL_LR,
}


def get_transport_spec(mode_or_name: Union[int, str, MovieV2TransportSpec]) -> MovieV2TransportSpec:
    """Resolve a Movie Mode v2 transport spec by integer ID (`1..6`) or name."""
    if isinstance(mode_or_name, MovieV2TransportSpec):
        return mode_or_name
    if isinstance(mode_or_name, int) or (isinstance(mode_or_name, str) and mode_or_name.strip().isdigit()):
        mid = int(mode_or_name)
        if mid in TRANSPORT_SPECS:
            return TRANSPORT_SPECS[mid]
        raise KeyError(f"Unknown Movie Mode v2 transport mode_id={mid!r}")
    key = str(mode_or_name or "mono_base").strip().lower()
    if key in _TRANSPORT_NAME_ALIASES:
        return TRANSPORT_SPECS[_TRANSPORT_NAME_ALIASES[key]]
    raise KeyError(f"Unknown Movie Mode v2 transport {mode_or_name!r}")


def stereo_baseband_cfg(cfg: Any, *, luma_only: bool = False) -> Any:
    """Return full-bandwidth baseband scanline geometry matched to tape tier."""
    lp = float(cfg.channel_lp_hz)
    if lp <= 12000.0:
        return replace(
            cfg,
            hs=8,
            porch=4,
            act_y=(76 if luma_only else 80),
            act_c=(0 if luma_only else 8),
            vs_samples=80,
            hdr_spb=4,
            hdr_guard=10,
            vbb_hi_hz=lp,
        )
    if lp <= 16000.0:
        return replace(
            cfg,
            hs=8,
            porch=4,
            act_y=(50 if luma_only else 54),
            act_c=(0 if luma_only else 7),
            vs_samples=72,
            hdr_spb=3,
            hdr_guard=10,
            vbb_hi_hz=lp,
        )
    return replace(
        cfg,
        hs=6,
        porch=4,
        act_y=(42 if luma_only else 45),
        act_c=(0 if luma_only else 6),
        vs_samples=64,
        hdr_spb=3,
        hdr_guard=10,
        vbb_hi_hz=lp,
    )


def stereo_split_chroma_cfg(cfg: Any) -> Any:
    """Return Ch-R chroma+header FDM geometry for `STEREO_SPLIT_YC` (full 16-px chroma)."""
    lp = float(cfg.channel_lp_hz)
    if lp <= 12000.0:
        return replace(cfg, hs=8, porch=4, act_y=0, act_c=24, cw_half=8, vs_samples=80, hdr_spb=5, hdr_guard=10)
    if lp <= 16000.0:
        return replace(cfg, hs=8, porch=4, act_y=0, act_c=22, cw_half=8, vs_samples=80, hdr_spb=4, hdr_guard=10)
    return replace(cfg, hs=8, porch=4, act_y=0, act_c=20, cw_half=8, vs_samples=72, hdr_spb=3, hdr_guard=10)


def split_parallel_rows(
    tx_rows: Sequence[int],
    nom_line_l: int,
    nom_line_r: int,
    overhead_l: int,
    overhead_r: int,
) -> Tuple[List[int], List[int]]:
    """Partition `tx_rows` across Ch L and Ch R using time-balanced Bresenham scattering."""
    rows = list(tx_rows)
    n_tx = len(rows)
    if n_tx <= 1:
        return rows, []
    lo_n = min(6, n_tx // 2)
    hi_n = max(lo_n, max(n_tx - 6, n_tx - (n_tx // 2)))
    best_nl = n_tx // 2
    best_dur = 1 << 60
    nl_l = max(1, int(nom_line_l))
    nl_r = max(1, int(nom_line_r))
    ov_l = int(overhead_l)
    ov_r = int(overhead_r)
    for n_l in range(lo_n, hi_n + 1):
        n_r = n_tx - n_l
        dur = max(ov_l + n_l * nl_l, ov_r + n_r * nl_r)
        if dur < best_dur:
            best_dur = dur
            best_nl = n_l
    rows_l: List[int] = []
    rows_r: List[int] = []
    acc = 0
    for r in rows:
        acc += best_nl
        if acc >= n_tx:
            rows_l.append(int(r))
            acc -= n_tx
        else:
            rows_r.append(int(r))
    return rows_l, rows_r


def stereo_slot_samples(transport_mode: int, cfg: Any, n_tx: int) -> int:
    """Return exact deterministic 48 kHz stereo slot sample count shared by encoder & decoder."""
    m = int(transport_mode)
    n = max(1, int(n_tx))
    if m == TRANSPORT_STEREO_PINGPONG:
        cfg_bb = stereo_baseband_cfg(cfg, luma_only=False)
        hdr_eff = int(cfg_bb.hdr_samples) + 16 * int(cfg_bb.hdr_spb)
        return int(cfg_bb.vs_samples + hdr_eff + n * cfg_bb.nom_line + cfg_bb.hs)
    if m == TRANSPORT_STEREO_SPLIT_YC:
        cfg_l = stereo_baseband_cfg(cfg, luma_only=True)
        cfg_r = stereo_split_chroma_cfg(cfg)
        len_l = int(cfg_l.vs_samples + n * cfg_l.nom_line + cfg_l.hs)
        hdr_r = int(cfg_r.hdr_samples) + 16 * int(cfg_r.hdr_spb)
        len_r = int(cfg_r.vs_samples + hdr_r + n * cfg_r.nom_line + cfg_r.hs)
        return max(len_l, len_r)
    if m == TRANSPORT_STEREO_PARALLEL_LR:
        cfg_r = stereo_baseband_cfg(cfg, luma_only=False)
        ov_l = int(cfg.vs_samples + int(cfg.hdr_samples) + 16 * int(cfg.hdr_spb) + cfg.hs)
        ov_r = int(cfg_r.vs_samples + int(cfg_r.hdr_samples) + 16 * int(cfg_r.hdr_spb) + cfg_r.hs)
        rows_l, rows_r = split_parallel_rows(list(range(n)), cfg.nom_line, cfg_r.nom_line, ov_l, ov_r)
        return max(ov_l + len(rows_l) * int(cfg.nom_line), ov_r + len(rows_r) * int(cfg_r.nom_line))
    if m == TRANSPORT_MONO_BASE:
        return int(cfg.field_samples)
    hdr_eff = int(cfg.hdr_samples) + 16 * int(cfg.hdr_spb)
    return int(cfg.vs_samples + hdr_eff + n * cfg.nom_line + cfg.hs)


def resolve_auto_transport(mode_or_name: Union[int, str, MovieV2TransportSpec]) -> Tuple[MovieV2TransportSpec, bool]:
    """Resolve explicit transport spec or `mono_auto`/`stereo_auto` opening transport + flag."""
    if isinstance(mode_or_name, MovieV2TransportSpec):
        return mode_or_name, False
    if isinstance(mode_or_name, str):
        key = mode_or_name.strip().lower()
        if key in ("mono_auto", "auto"):
            return TRANSPORT_SPECS[TRANSPORT_MONO_DIRTY_ROW], True
        if key == "stereo_auto":
            return TRANSPORT_SPECS[TRANSPORT_STEREO_PINGPONG], True
    return get_transport_spec(mode_or_name), False


def modeswap_header_cfg(cur_mode: int, cfg: Any) -> Any:
    """Return the active channel config used to transmit/receive `0xA7` Mode-Swap headers."""
    m = int(cur_mode)
    if m == TRANSPORT_STEREO_PINGPONG:
        return stereo_baseband_cfg(cfg, luma_only=False)
    if m == TRANSPORT_STEREO_SPLIT_YC:
        return stereo_split_chroma_cfg(cfg)
    return cfg


def modeswap_slot_samples(
    cur_mode: int, cfg: Any, pause_samples: int = MODESWAP_PAUSE_SAMPLES_DEFAULT
) -> int:
    """Exact 48 kHz length of dual-copy `0xA7` Mode-Swap packet + `pause_samples` buffer window."""
    cc = modeswap_header_cfg(cur_mode, cfg)
    hdr_eff = int(cc.hdr_samples) + 16 * int(cc.hdr_spb)
    return int(cc.vs_samples) + 2 * (hdr_eff + int(cc.hs)) + max(0, int(pause_samples))


def safe_interleave_stride(n_lines: int, preferred: int = 19) -> int:
    """Return a coprime scanline permutation stride for any transmitted line count `n_lines`."""
    n = max(1, int(n_lines))
    if n <= 2:
        return 1
    pref = int(preferred)
    if 2 <= pref < n and math.gcd(n, pref) == 1:
        return pref
    target = max(2, min(n - 2, int(round(0.32 * float(n)))))
    for d in range(n):
        for cand in (target + d, target - d):
            if 2 <= cand < n and math.gcd(n, cand) == 1:
                return cand
    for cand in range(n - 1, 0, -1):
        if math.gcd(n, cand) == 1:
            return cand
    return 1


def compute_tx_row_list(
    height: int,
    grid_rows: int,
    fi: int,
    interlace_step: int,
    band_tx_mask: int,
) -> List[int]:
    """Build exact sorted list of active scanline row indices transmitted in one field."""
    h = max(1, int(height))
    step = max(1, int(interlace_step))
    start = int(fi) % step
    if step >= 3:
        return list(range(start, h, step))
    g_rows = max(1, int(grid_rows))
    mask = int(band_tx_mask)
    rows_out = [
        r for r in range(start, h, step)
        if (mask >> min(g_rows - 1, (r * g_rows) // h)) & 1
    ]
    if not rows_out:
        return list(range(start, h, step))
    return rows_out


def select_field_transport_plan(
    bitmap: Sequence[int],
    grid_rows: int,
    grid_cols: int,
    band_warm_fields: Sequence[int],
    scrub_band: int,
    scrub_bands: int,
    frame_mad: float,
    mv_active_tiles: int,
    scene_cut: bool,
    in_cooldown: bool,
    transport_spec: MovieV2TransportSpec,
    burst_active_prev: bool,
    fi_2: int,
    fi_3: int,
    height: int = 120,
) -> Dict[str, Any]:
    """Select per-field `2:1` vs `3:1` interlace step and active `band_tx_mask` with hysteresis."""
    g_rows = max(1, int(grid_rows))
    g_cols = max(1, int(grid_cols))
    full_mask = (1 << g_rows) - 1
    n_scrub = max(1, int(scrub_bands))
    sb = int(scrub_band) % n_scrub

    if (not transport_spec.variable_length) or scene_cut:
        return {
            "interlace_step": 2,
            "band_tx_mask": full_mask,
            "tx_rows": compute_tx_row_list(height, g_rows, int(fi_2) % 2, 2, full_mask),
            "n_tx_lines": int(height) // 2,
            "burst_active": False,
            "burst_fi": 0,
            "field_parity": int(fi_2) % 2,
        }

    # Hysteresis gate for Adaptive 3:1 Action Burst (40 lines/field instead of 60)
    burst_active = False
    if transport_spec.allow_burst_3_1:
        if burst_active_prev:
            burst_active = (float(frame_mad) >= 0.018 and int(mv_active_tiles) >= 12) or (
                float(frame_mad) >= 0.032
            )
        else:
            burst_active = (float(frame_mad) >= 0.026 and int(mv_active_tiles) >= 16) or (
                float(frame_mad) >= 0.040 and int(mv_active_tiles) >= 14
            )

    if burst_active:
        bfi = int(fi_3) % 3
        tx_rows = compute_tx_row_list(height, g_rows, bfi, 3, full_mask)
        return {
            "interlace_step": 3,
            "band_tx_mask": full_mask,
            "tx_rows": tx_rows,
            "n_tx_lines": len(tx_rows),
            "burst_active": True,
            "burst_fi": bfi,
            "field_parity": int(fi_2) % 2,
        }

    if in_cooldown:
        return {
            "interlace_step": 2,
            "band_tx_mask": full_mask,
            "tx_rows": compute_tx_row_list(height, g_rows, int(fi_2) % 2, 2, full_mask),
            "n_tx_lines": int(height) // 2,
            "burst_active": False,
            "burst_fi": 0,
            "field_parity": int(fi_2) % 2,
        }

    # Dirty-Row Packing (2:1 interlace): skip bands where all cols are frozen & >= 4 warm fields elapsed
    band_mask = 0
    for ty in range(g_rows):
        row_start = ty * g_cols
        any_active = any(int(bitmap[row_start + tx]) != 0 for tx in range(g_cols))
        is_scrub = (ty % n_scrub) == sb
        warm_ok = (ty < len(band_warm_fields)) and (int(band_warm_fields[ty]) >= 4)
        if any_active or is_scrub or (not warm_ok):
            band_mask |= 1 << ty
    if band_mask == 0:
        # Ensure at least scrub bands are transmitted for crisp TBC H-Sync lock
        for ty in range(g_rows):
            if (ty % n_scrub) == sb:
                band_mask |= 1 << ty
        if band_mask == 0:
            band_mask = 1

    f2 = int(fi_2) % 2
    tx_rows = compute_tx_row_list(height, g_rows, f2, 2, band_mask)
    return {
        "interlace_step": 2,
        "band_tx_mask": int(band_mask),
        "tx_rows": tx_rows,
        "n_tx_lines": len(tx_rows),
        "burst_active": False,
        "burst_fi": 0,
        "field_parity": f2,
    }
