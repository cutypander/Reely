#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nbsc_movie_v2.py - NBSC+ Movie Mode v2 ("Sketchy Packing") Streaming Encoder
=============================================================================
Production streaming encoder integrating Movie Mode v2 research cleanly into Reely:
  - Pure stdlib at import time (lazy NumPy/SciPy loading via `_load_nbsc_dsp_backends`).
  - Standard Reely `NBSCStreamHeader` (`vbi_mod_mode == MOVIE_AUDIO_V2 (3)`) in a
    1500 Hz pilot + Hamming(7,4)/CRC-16 FSK leader so `is_nbsc_wav()` and
    `NBSCStreamVerifier` recognize Movie Mode v2 tapes natively.
  - Zero-overhead bit packing:
      * Stream-level `(profile_id 0..2, weave_pattern 0..3)` packed into the 4-bit
        `NBSCStreamHeader.n_tiles` nibble via `pack_movie_v2_n_tiles`.
      * Per-frame 1-bit `weave_flag` packed into bit 3 of `ctrl` inside the 10-byte
        (80-bit) PRBS-whitened hardened pre-frame header alongside 3-bit `scrub_slot`.
  - Bounded O(1)-RAM two-pass audio + lockstep frame-by-frame video/audio streaming
    (throwaway Pass 1 peak scan -> Pass 2 lockstep `AudioLookaheadProcessor` +
    `SketchyActivityAnalyzer` + `_MovieFDMEncoderStream`).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
import os
import shutil
import struct
import subprocess
import time
from typing import Any, Callable, Deque, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union
import wave

from .audio_lookahead import AudioLookaheadConfig, AudioLookaheadProcessor
from .crt_recon import CRTReconConfig, DownvoltedCRTReconstructor
from .event_hooks import EventHookEmitter
from .nbsc_codec import (
    NBSCVideoCodec,
    _FloatBlockQueue,
    _MovieFDMEncoderStream,
    _OverlapSaveBlockFilter,
    _StreamingAudioPipe,
    _load_nbsc_dsp_backends,
)
from .nbsc_protocol import (
    AUDIO_CODE_MOVIE_FDM,
    MOVIE_AUDIO_V2,
    MOVIE_V2_WEAVE_PROGRESSIVE,
    PILOT_HZ,
    SAMPLE_RATE,
    NBSCStreamHeader,
    NBSCVideoFrame,
    apply_black_level_chroma_coring_numpy,
    apply_shadow_floor_toe_numpy,
    clamp_scanline_back_porch,
    crc16_ccitt,
    cubic_interp_1d_numpy,
    dering_scanline_multitap_numpy,
    detrended_phase_smooth,
    estimate_scanline_step_taps,
    hsync_phase_refine,
    measure_porch_pair_stdlib,
    pack_movie_v2_n_tiles,
)
from .tape_profiles import (
    CDDA_SECTOR_SAMPLES,
    SketchyPackingConfig,
    TapeProfile,
    get_tape_profile,
    get_tape_profile_by_id,
    profile_with_grid,
)
from .nbsc_movie_v2_transport import (
    MODESWAP_PAUSE_SAMPLES_DEFAULT,
    MovieV2TransportSpec,
    TRANSPORT_MONO_BASE,
    compute_tx_row_list,
    get_transport_spec,
    modeswap_slot_samples,
    resolve_auto_transport,
    safe_interleave_stride,
    select_field_transport_plan,
    stereo_slot_samples,
)
from .telemetry import DecoderFrameState, EncoderFrameTruth, TelemetryEngine

PREFRAME_MAGIC: int = 0xA5
PREFRAME_MAGIC_96: int = 0xA6
PREFRAME_MAGIC_MODESWAP: int = 0xA7
PREFRAME_MAGIC_VLEN: int = 0xA8
MOVIE_V2_FIELD_SYNC_HZ: Tuple[float, float] = (1500.0, 2300.0)
_SCRUB_ORDER_6: Tuple[int, ...] = (0, 4, 1, 5, 2, 3)


def compute_movie_v2_scrub_slot(f_idx: int, scrub_bands: int, interlace: int = 2) -> int:
    """
    Compute the background scrub-band slot for field `f_idx`, decoupled from interlace parity.
    Holds each slot across a full interlace cycle and swaps adjacent pairs on odd cycles so
    every `(band, field_parity, cb_phase)` combination receives equal refresh coverage.
    """
    n_sb = max(1, int(scrub_bands))
    step = max(1, int(interlace))
    pair_idx = int(f_idx) // step
    cyc = pair_idx // n_sb
    pos = pair_idx % n_sb
    if n_sb == 6:
        return int(_SCRUB_ORDER_6[pos ^ (cyc & 1)])
    if n_sb >= 2 and (n_sb % 2 == 0):
        return int((pos ^ (cyc & 1)) % n_sb)
    return int(pos)


def build_interleave_perm(n_lines: int = 60, stride: int = 19) -> List[int]:
    """Deterministic bijection `slot_t -> logical_line_k` scattering contiguous bursts."""
    if math.gcd(n_lines, stride) != 1:
        raise ValueError(f"Interleave stride {stride} must be coprime with n_lines {n_lines}")
    return [(t * stride) % n_lines for t in range(n_lines)]


def invert_perm(perm: Sequence[int]) -> List[int]:
    """Invert a permutation `slot_t -> line_k` into `line_k -> slot_t`."""
    inv = [0] * len(perm)
    for t, k in enumerate(perm):
        inv[int(k)] = int(t)
    return inv


def _prbs_mask(n_bits: int, seed: int = 0x5A3C) -> List[int]:
    """Generate deterministic 16-bit LFSR whitening mask for pre-frame headers."""
    st = int(seed) & 0xFFFF
    if st == 0:
        st = 0x5A3C
    out: List[int] = []
    for _ in range(n_bits):
        b = ((st >> 15) ^ (st >> 13) ^ (st >> 12) ^ (st >> 10)) & 1
        st = ((st << 1) | b) & 0xFFFF
        out.append(b)
    return out


def pack_preframe_header_bytes(
    frame_mode: int,
    cb_phase: int,
    scene_cut: bool,
    scrub_slot: int,
    bitmap_48: Sequence[int],
    *,
    weave_flag: int = 0,
    n_tiles: Optional[int] = None,
    band_tx_mask: Optional[int] = None,
    interlace_step: int = 2,
    burst_fi: int = 0,
) -> Tuple[bytes, bytes]:
    """Pack 10B (48t 0xA5), 16B (96t 0xA6), or 18B (variable-FPS 0xA8) pre-frame header packet."""
    eff_tiles = int(n_tiles) if n_tiles is not None else (96 if len(bitmap_48) > 48 else 48)
    bm_len = max(6, (eff_tiles + 7) // 8)
    use_vlen = band_tx_mask is not None
    eff_mode = 1 if (use_vlen and int(interlace_step) == 3) else int(frame_mode)
    magic = PREFRAME_MAGIC_VLEN if use_vlen else (PREFRAME_MAGIC_96 if eff_tiles == 96 else PREFRAME_MAGIC)
    ctrl = (
        ((eff_mode & 0x03) << 6)
        | ((int(cb_phase) & 0x01) << 5)
        | ((1 if scene_cut else 0) << 4)
        | ((int(weave_flag) & 0x01) << 3)
        | (int(scrub_slot) & 0x07)
    )
    bm_bytes = bytearray(bm_len)
    for i in range(eff_tiles):
        if i < len(bitmap_48) and int(bitmap_48[i]):
            bm_bytes[i // 8] |= 1 << (7 - (i % 8))
    body = bytes([magic, ctrl & 0xFF]) + bytes(bm_bytes)
    if use_vlen:
        t_word = (
            (int(band_tx_mask) & 0x0FFF)
            | ((int(burst_fi) & 0x03) << 12)
            | ((1 if int(interlace_step) == 3 else 0) << 14)
        )
        body += struct.pack(">H", t_word)
    crc = crc16_ccitt(body)
    return body + struct.pack(">H", crc), bytes(bm_bytes)


def encode_sketchy_header_wave(
    frame_mode: int,
    cb_phase: int,
    scene_cut: bool,
    scrub_slot: int,
    bitmap_48: Sequence[int],
    cfg: SketchyPackingConfig,
    *,
    weave_flag: int = 0,
    band_tx_mask: Optional[int] = None,
    interlace_step: int = 2,
    burst_fi: int = 0,
    np_mod: Any = None,
) -> Any:
    """Encode 10B (80b), 16B (128b), or 18B (144b) PRBS-whitened hardened pre-frame header waveform."""
    if np_mod is None:
        np_mod, _, _ = _load_nbsc_dsp_backends()
    n_tiles = int(cfg.n_tiles)
    pkt, _bm = pack_preframe_header_bytes(
        frame_mode,
        cb_phase,
        scene_cut,
        scrub_slot,
        bitmap_48,
        weave_flag=weave_flag,
        n_tiles=n_tiles,
        band_tx_mask=band_tx_mask,
        interlace_step=interlace_step,
        burst_fi=burst_fi,
    )
    n_bits = 8 * len(pkt)

    bits: List[int] = []
    for by in pkt:
        for bi in range(7, -1, -1):
            bits.append((by >> bi) & 1)
    mask = _prbs_mask(n_bits)
    spb = int(cfg.hdr_spb)
    g = int(cfg.hdr_guard)
    w = [0.0] * g
    for b, m in zip(bits, mask):
        val = 0.68 if (b ^ m) else -0.68
        w.extend([val] * spb)
    w.extend([0.0] * g)
    return np_mod.asarray(w, dtype=np_mod.float64)


def decode_sketchy_header_wave(
    wave_seq: Sequence[float],
    cfg: SketchyPackingConfig,
    *,
    extra_hdr_bytes: int = 0,
    allow_modeswap: bool = False,
    np_mod: Any = None,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Demodulate pre-frame header slot (`10B`, `16B`, or `18B`) with timing sweep & skew fallback."""
    if np_mod is None:
        np_mod, _, _ = _load_nbsc_dsp_backends()
    arr = np_mod.asarray(wave_seq, dtype=np_mod.float64)
    spb = int(cfg.hdr_spb)
    g = int(cfg.hdr_guard)
    n_tiles = int(cfg.n_tiles)
    ext_b = max(0, int(extra_hdr_bytes))
    pkt_bytes = int(cfg.hdr_packet_bytes) + ext_b
    n_bits = 8 * pkt_bytes
    magic = PREFRAME_MAGIC_VLEN if ext_b == 2 else (PREFRAME_MAGIC_96 if n_tiles == 96 else PREFRAME_MAGIC)
    valid_magics = (magic, PREFRAME_MAGIC_MODESWAP) if (allow_modeswap and ext_b >= 2) else (magic,)
    n_tot = len(arr)
    mask = _prbs_mask(n_bits)
    wt = np_mod.zeros(spb, dtype=np_mod.float64)
    if spb >= 5:
        wt[1:-1] = 1.0 / float(spb - 2)
    elif spb == 4:
        wt[1:3] = 0.5
    elif spb == 3:
        wt[:] = np_mod.array([0.15, 0.70, 0.15], dtype=np_mod.float64)
    else:
        wt[:] = 1.0 / float(max(1, spb))

    crc_off = pkt_bytes - 2
    idx_base = None
    for skew in (1.0, 0.996, 1.004):
        if skew == 1.0:
            a_use = arr
        else:
            if idx_base is None:
                idx_base = np_mod.arange(n_tot, dtype=np_mod.float64)
            mid = 0.5 * float(max(1, n_tot - 1))
            cx = np_mod.clip((idx_base - mid) * skew + mid, 0.0, float(max(0, n_tot - 1)))
            a_use = np_mod.interp(cx, idx_base, arr)
        for off in (0, -1, 1, -2, 2):
            s0 = g + off
            if s0 < 0 or s0 + n_bits * spb > n_tot:
                continue
            seg = a_use[s0 : s0 + n_bits * spb].reshape((n_bits, spb))
            syms = seg @ wt
            dc_mean = float(np_mod.mean(syms))
            for dc in (0.0, dc_mean):
                raw = bytearray(pkt_bytes)
                for bi in range(pkt_bytes):
                    val = 0
                    for k in range(8):
                        idx = bi * 8 + k
                        bit = (1 if (syms[idx] - dc) >= 0.0 else 0) ^ mask[idx]
                        val = (val << 1) | bit
                    raw[bi] = val
                if raw[0] not in valid_magics:
                    continue
                exp_crc = struct.unpack(">H", bytes(raw[crc_off:pkt_bytes]))[0]
                if crc16_ccitt(bytes(raw[:crc_off])) == exp_crc:
                    bm_end = 2 + ((n_tiles + 7) // 8)
                    bm = [
                        1 if (raw[2 + (i // 8)] & (1 << (7 - (i % 8)))) else 0
                        for i in range(n_tiles)
                    ]
                    if raw[0] == PREFRAME_MAGIC_MODESWAP:
                        p_samps = struct.unpack(">H", bytes(raw[bm_end : bm_end + 2]))[0]
                        return {
                            "is_mode_swap": True,
                            "cur_mode": int(raw[1] & 0x0F),
                            "next_mode": int((raw[1] >> 4) & 0x0F),
                            "pause_samples": int(p_samps),
                            "bitmap": bm,
                        }, True
                    ctrl = raw[1]
                    out_d: Dict[str, Any] = {
                        "is_mode_swap": False,
                        "frame_mode": (ctrl >> 6) & 0x03,
                        "cb_phase": (ctrl >> 5) & 0x01,
                        "scene_cut": bool((ctrl >> 4) & 0x01),
                        "weave_flag": (ctrl >> 3) & 0x01,
                        "scrub_slot": ctrl & 0x07,
                        "bitmap": bm,
                    }
                    if ext_b >= 2:
                        t_word = struct.unpack(">H", bytes(raw[bm_end : bm_end + 2]))[0]
                        out_d["band_tx_mask"] = t_word & 0x0FFF
                        out_d["burst_fi"] = (t_word >> 12) & 0x03
                        out_d["interlace_step"] = 3 if ((t_word >> 14) & 0x01) else 2
                    return out_d, True
    return None, False


def pack_modeswap_header_bytes(
    cur_mode: int,
    next_mode: int,
    pause_samples: int,
    bitmap: Sequence[int],
    *,
    n_tiles: Optional[int] = None,
) -> bytes:
    """Pack 18-byte (`0xA7`) PRBS-ready Mode-Swap call packet with CRC-16."""
    eff_tiles = int(n_tiles) if n_tiles is not None else (96 if len(bitmap) > 48 else 48)
    bm_len = max(6, (eff_tiles + 7) // 8)
    bm_bytes = bytearray(bm_len)
    for i in range(eff_tiles):
        if i < len(bitmap) and int(bitmap[i]):
            bm_bytes[i // 8] |= 1 << (7 - (i % 8))
    mode_byte = ((int(next_mode) & 0x0F) << 4) | (int(cur_mode) & 0x0F)
    body = (
        bytes([PREFRAME_MAGIC_MODESWAP, mode_byte])
        + bytes(bm_bytes)
        + struct.pack(">H", max(0, min(65535, int(pause_samples))))
    )
    return body + struct.pack(">H", crc16_ccitt(body))


def encode_modeswap_header_wave(
    cur_mode: int,
    next_mode: int,
    pause_samples: int,
    bitmap: Sequence[int],
    cfg: SketchyPackingConfig,
    *,
    np_mod: Any = None,
) -> Any:
    """Encode 18-byte `0xA7` Mode-Swap packet as PRBS-whitened NRZ waveform."""
    if np_mod is None:
        np_mod, _, _ = _load_nbsc_dsp_backends()
    pkt = pack_modeswap_header_bytes(cur_mode, next_mode, pause_samples, bitmap, n_tiles=cfg.n_tiles)
    n_bits = 8 * len(pkt)
    bits: List[int] = []
    for by in pkt:
        for bi in range(7, -1, -1):
            bits.append((by >> bi) & 1)
    mask = _prbs_mask(n_bits)
    spb = int(cfg.hdr_spb)
    g = int(cfg.hdr_guard)
    w = [0.0] * g
    for b, m in zip(bits, mask):
        w.extend([0.68 if (b ^ m) else -0.68] * spb)
    w.extend([0.0] * g)
    return np_mod.asarray(w, dtype=np_mod.float64)


def encode_modeswap_frame_wave(
    np_mod: Any,
    cur_mode: int,
    next_mode: int,
    pause_samples: int,
    bitmap: Sequence[int],
    cfg: SketchyPackingConfig,
    vs_wave0: Any,
    sync_p: Any,
) -> Any:
    """Emit dual-copy `0xA7` Mode-Swap call + `pause_samples` reconfiguration window."""
    hdr_w = encode_modeswap_header_wave(cur_mode, next_mode, pause_samples, bitmap, cfg, np_mod=np_mod)
    pause_z = np_mod.zeros(max(0, int(pause_samples)), dtype=np_mod.float64)
    return np_mod.concatenate([vs_wave0, hdr_w, sync_p, hdr_w, sync_p, pause_z])


def compute_cdda_sector_pad_samples(total_samples: int) -> int:
    """Return trailing zero-sample count needed to pad a WAV to an exact 588-sample Red Book sector."""
    n = max(0, int(total_samples))
    rem = n % CDDA_SECTOR_SAMPLES
    return (CDDA_SECTOR_SAMPLES - rem) % CDDA_SECTOR_SAMPLES


def ch_l_fdm_mtf_alpha(profile: TapeProfile) -> float:
    """Return Ch-L FDM horizontal MTF boost gain (disabled `0.0` on clean digital/CD_AUDIO profiles)."""
    if bool(getattr(profile, "is_digital_optical", False)) or int(getattr(profile, "profile_id", 0)) == 3:
        return 0.0
    return 0.16


def build_movie_v2_stream_header(
    profile: TapeProfile,
    weave_pattern: Optional[int] = None,
    *,
    embed_vitc: bool = False,
    transport_mode: Union[int, str] = TRANSPORT_MONO_BASE,
) -> NBSCStreamHeader:
    """Build standard Reely `NBSCStreamHeader` signaling Movie Mode v2."""
    c = profile.codec_cfg
    wp = int(c.weave_mode if weave_pattern is None else weave_pattern)
    is_cd_opt = bool(getattr(profile, "is_digital_optical", False) or int(profile.profile_id) == 3)
    n_tiles_packed = pack_movie_v2_n_tiles(2 if is_cd_opt else profile.profile_id, wp)
    chroma_div_sig = 4 if is_cd_opt else 2
    spp_sig = 2 if int(c.n_tiles) == 96 else 1
    tspec = get_transport_spec(transport_mode)
    return NBSCStreamHeader(
        version=2,
        color=True,
        channels=int(tspec.channels),
        interlace=int(c.interlace),
        chroma_div=chroma_div_sig,
        embed_vitc=bool(embed_vitc),
        width=int(c.disp_w),
        height=int(c.height),
        fps=round(float(c.fps), 2),
        spp_y=spp_sig,
        spp_c=int(tspec.mode_id),
        hs_samples=int(c.hs),
        porch_samples=int(c.porch),
        vs_samples=96,
        n_tiles=n_tiles_packed,
        copy_rem=0,
        aspect_flag=0,
        audio_code=AUDIO_CODE_MOVIE_FDM,
        pal_chroma_alt=True,
        vbi_mod_mode=MOVIE_AUDIO_V2,
        vision_vbi=False,
        movie_mode=True,
    )


def build_movie_v2_leader_wave(
    np_mod: Any,
    hdr: NBSCStreamHeader,
    sr: int = SAMPLE_RATE,
    *,
    worn_deck: bool = False,
) -> Tuple[Any, int]:
    """Build Reely-compatible opening pilot + Hamming(7,4)/CRC-16 FSK leader."""
    n_leader_copies = 4 if worn_deck else 3
    gap_sec = 0.04 if worn_deck else 0.03
    pilot_dur_sec = 2.75 if worn_deck else 0.60
    pilot_amp = 0.88 if worn_deck else 0.72

    t_pil = np_mod.arange(int(pilot_dur_sec * sr), dtype=np_mod.float64) / float(sr)
    pil_wave = pilot_amp * np_mod.sin(2.0 * math.pi * PILOT_HZ * t_pil)
    edge = int(0.01 * sr)
    if edge > 1 and len(pil_wave) > 2 * edge:
        pil_wave[:edge] *= np_mod.linspace(0.0, 1.0, edge)
        pil_wave[-edge:] *= np_mod.linspace(1.0, 0.2, edge)

    fsk_gap = np_mod.zeros(int(gap_sec * sr), dtype=np_mod.float64)
    parts: List[Any] = [np_mod.zeros(int(0.10 * sr), dtype=np_mod.float64), pil_wave]
    pkt_bits_c0 = hdr.pack_bits(copy_rem=0)
    for c_rem in range(n_leader_copies - 1, -1, -1):
        pkt_bits = pkt_bits_c0 if c_rem == 0 else hdr.pack_bits(copy_rem=c_rem)
        parts.append(fsk_gap)
        parts.append(NBSCVideoCodec._modulate_fsk_bits(np_mod, pkt_bits, NBSCVideoCodec.LEADER_BAUD, sr=sr, amp=0.72))
    parts.append(np_mod.zeros(int(0.05 * sr), dtype=np_mod.float64))
    leader = np_mod.concatenate(parts)
    return leader, len(leader)


_MV_SHIFTS_FAST: Tuple[Tuple[int, int], ...] = (
    (-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, -1), (-1, 1), (1, 1),
    (-2, 0), (2, 0), (0, -2), (0, 2), (-2, -2), (2, -2), (-2, 2), (2, 2),
    (-3, 0), (3, 0), (0, -3), (0, 3),
)


def estimate_macroblock_motion_vectors(
    np_mod: Any,
    y_cur: Any,
    y_prev: Any,
    grid_rows: int,
    grid_cols: int,
    radius: int = 3,
) -> Tuple[Any, Any, Any, Any, Any]:
    """Estimate per-macroblock `(vx, vy)` integer velocity vectors & match confidence via vectorized SAD."""
    rows, cols = int(grid_rows), int(grid_cols)
    yc = np_mod.asarray(y_cur, dtype=np_mod.float32)
    yp_raw = np_mod.asarray(y_prev, dtype=np_mod.float32)
    H, W = yc.shape
    zeros_i = np_mod.zeros((rows, cols), dtype=np_mod.int16)
    zeros_f = np_mod.zeros((rows, cols), dtype=np_mod.float32)
    if radius <= 0 or rows <= 0 or cols <= 0 or (H % rows) != 0 or (W % cols) != 0:
        return zeros_i, zeros_i.copy(), zeros_f, zeros_f.copy(), zeros_f.copy()

    th, tw = H // rows, W // cols
    cur_b = yc.reshape((rows, th, cols, tw))
    sad0 = np_mod.abs(cur_b - yp_raw.reshape((rows, th, cols, tw))).mean(axis=(1, 3))
    best_sad = sad0.copy()
    best_vx = zeros_i.copy()
    best_vy = zeros_i.copy()

    rad = int(radius)
    yp = np_mod.pad(yp_raw, ((rad, rad), (rad, rad)), mode="edge")
    for dx, dy in _MV_SHIFTS_FAST:
        if abs(dx) > rad or abs(dy) > rad:
            continue
        shifted = yp[rad + dy : rad + dy + H, rad + dx : rad + dx + W]
        sad = np_mod.abs(cur_b - shifted.reshape((rows, th, cols, tw))).mean(axis=(1, 3))
        # Slight tie-break bias toward zero velocity prevents flat noise from generating false vectors
        better = sad < (best_sad - 0.0015)
        if np_mod.any(better):
            best_sad = np_mod.where(better, sad, best_sad)
            best_vx = np_mod.where(better, -int(dx), best_vx)
            best_vy = np_mod.where(better, -int(dy), best_vy)

    mv_conf = np_mod.where(sad0 > 1e-4, 1.0 - best_sad / np_mod.maximum(sad0, 1e-4), 0.0)
    return best_vx, best_vy, sad0, best_sad, mv_conf


class SketchyActivityAnalyzer:
    """Bounded FPS-normalized lookahead analyzer generating 8x12 / 8x6 MV-guided YCbCr bitmaps."""

    def __init__(self, cfg: SketchyPackingConfig, *, weave_pattern: Optional[int] = None) -> None:
        self._np, _, _ = _load_nbsc_dsp_backends()
        self.cfg = cfg
        self.weave_pattern = int(cfg.weave_mode if weave_pattern is None else weave_pattern) & 0x03
        self.lookahead_frames: int = max(3, min(8, int(round(0.95 * float(cfg.fps)))))
        self._buf: Deque[Tuple[int, Any, Any, Any]] = deque()
        self._prev_y: Optional[Any] = None
        self._prev_cb: Optional[Any] = None
        self._prev_cr: Optional[Any] = None
        self._ref_y: Optional[Any] = None
        self._ref_cb: Optional[Any] = None
        self._ref_cr: Optional[Any] = None

        rows = int(cfg.grid_rows)
        cols = int(cfg.grid_cols)
        n_tiles = rows * cols
        self._calm_streak: List[int] = [0] * n_tiles
        self._tile_frozen: List[bool] = [False] * n_tiles
        self._post_cut_cooldown: int = 0
        self._tile_boxes_cache: Dict[Tuple[int, int], List[Tuple[int, int, int, int, int, int]]] = {}

        H = int(cfg.height)
        self._r_map = self._np.minimum(rows - 1, (self._np.arange(H, dtype=self._np.int64) * rows) // H)
        self._c_map = self._np.minimum(cols - 1, (self._np.arange(cfg.tx_w, dtype=self._np.int64) * cols) // cfg.tx_w)

    def _get_tile_boxes(self, H: int, W_hr: int) -> List[Tuple[int, int, int, int, int, int]]:
        key = (int(H), int(W_hr))
        boxes = self._tile_boxes_cache.get(key)
        if boxes is None:
            rows, cols = int(self.cfg.grid_rows), int(self.cfg.grid_cols)
            boxes = []
            for ty in range(rows):
                y0 = (ty * H) // rows
                y1 = max(y0 + 1, ((ty + 1) * H) // rows)
                for tx in range(cols):
                    x0 = (tx * W_hr) // cols
                    x1 = max(x0 + 1, ((tx + 1) * W_hr) // cols)
                    boxes.append((ty, tx, y0, y1, x0, x1))
            self._tile_boxes_cache[key] = boxes
        return boxes

    def _ycbcr_diff(
        self,
        y1: Any,
        cb1: Any,
        cr1: Any,
        y2: Any,
        cb2: Any,
        cr2: Any,
    ) -> Any:
        np = self._np
        dy = np.abs(y1 - y2)
        dcb = 1.6 * np.abs(cb1 - cb2)
        dcr = 1.6 * np.abs(cr1 - cr2)
        return np.maximum(dy, np.maximum(dcb, dcr))

    def _chroma_diff(self, cb1: Any, cr1: Any, cb2: Any, cr2: Any) -> Any:
        np = self._np
        return np.maximum(1.6 * np.abs(cb1 - cb2), 1.6 * np.abs(cr1 - cr2))

    def ring_buffer_nbytes(self) -> int:
        """Return total byte footprint of the lookahead ring buffer."""
        total = 0
        for _idx, y_b, cb_b, cr_b in self._buf:
            total += int(getattr(y_b, "nbytes", 0))
            total += int(getattr(cb_b, "nbytes", 0))
            total += int(getattr(cr_b, "nbytes", 0))
        return total

    def _analyze_cur(
        self,
        f_idx: int,
        Y_cur: Any,
        Cb_cur: Any,
        Cr_cur: Any,
        lookahead: Sequence[Tuple[int, Any, Any, Any]],
    ) -> Dict[str, Any]:
        np = self._np
        c = self.cfg
        Y_f32 = np.asarray(Y_cur, dtype=np.float32)
        Cb_f32 = np.asarray(Cb_cur, dtype=np.float32)
        Cr_f32 = np.asarray(Cr_cur, dtype=np.float32)
        H, W_hr = Y_f32.shape
        rows, cols = int(c.grid_rows), int(c.grid_cols)
        n_tiles = rows * cols
        boxes = self._get_tile_boxes(H, W_hr)
        cb_phase = (f_idx // c.interlace) & 1

        scene_cut = False
        if self._prev_y is None or self._prev_cb is None or self._prev_cr is None:
            scene_cut = True
            mot_fwd = np.ones((H, W_hr), dtype=np.float32)
            mot_ref = mot_fwd
            frame_mad = 1.0
        else:
            mot_fwd = self._ycbcr_diff(Y_f32, Cb_f32, Cr_f32, self._prev_y, self._prev_cb, self._prev_cr)
            if self._ref_y is not None and self._ref_cb is not None and self._ref_cr is not None:
                mot_ref = self._ycbcr_diff(Y_f32, Cb_f32, Cr_f32, self._ref_y, self._ref_cb, self._ref_cr)
            else:
                mot_ref = mot_fwd
            frame_mad = float(np.mean(mot_fwd))
            cut_tile_mean_thr = 0.048
            cut_tile_p90_thr = 0.12
            cut_tile_frac_thr = 0.60
            cut_frac_min_mad = 0.055
            fwd_cut_tiles = 0
            for _ty, _tx, y0, y1, x0, x1 in boxes:
                fp = mot_fwd[y0:y1, x0:x1]
                if (float(np.mean(fp)) > cut_tile_mean_thr) or (
                    float(np.percentile(fp, 90.0)) > cut_tile_p90_thr
                ):
                    fwd_cut_tiles += 1
            if self._post_cut_cooldown > 0:
                if frame_mad >= c.scene_cut_mad_thr:
                    scene_cut = True
            elif (frame_mad >= c.scene_cut_mad_thr) or (
                (frame_mad >= cut_frac_min_mad) and ((float(fwd_cut_tiles) / float(n_tiles)) >= cut_tile_frac_thr)
            ):
                scene_cut = True

        if scene_cut:
            self._post_cut_cooldown = 4
            self._calm_streak = [0] * n_tiles
            self._tile_frozen = [False] * n_tiles

        in_cooldown = self._post_cut_cooldown > 0

        if lookahead:
            _n_idx, y_n0, cb_n0, cr_n0 = lookahead[0]
            cb_n0_f = np.asarray(cb_n0, dtype=np.float32)
            cr_n0_f = np.asarray(cr_n0, dtype=np.float32)
            mot_nxt = self._ycbcr_diff(
                np.asarray(y_n0, dtype=np.float32),
                cb_n0_f,
                cr_n0_f,
                Y_f32,
                Cb_f32,
                Cr_f32,
            )
            d_chr_nxt = self._chroma_diff(cb_n0_f, cr_n0_f, Cb_f32, Cr_f32)
            la_slice = lookahead[: max(1, int(c.freeze_lookahead_frames))]
            mot_la = mot_nxt.copy()
            for _l_idx, y_f, cb_f, cr_f in la_slice[1:]:
                np.maximum(
                    mot_la,
                    self._ycbcr_diff(
                        np.asarray(y_f, dtype=np.float32),
                        np.asarray(cb_f, dtype=np.float32),
                        np.asarray(cr_f, dtype=np.float32),
                        Y_f32,
                        Cb_f32,
                        Cr_f32,
                    ),
                    out=mot_la,
                )
        else:
            mot_nxt = mot_fwd
            d_chr_nxt = (
                self._chroma_diff(Cb_f32, Cr_f32, self._prev_cb, self._prev_cr)
                if self._prev_cb is not None and self._prev_cr is not None
                else np.zeros((H, W_hr), dtype=np.float32)
            )
            mot_la = np.zeros((H, W_hr), dtype=np.float32)

        p90_tile_mad = 0.0
        edge_density = float(np.mean(np.abs(np.diff(Y_f32, axis=1)))) if W_hr > 1 else 0.0

        scrub_band = compute_movie_v2_scrub_slot(f_idx, c.scrub_bands, c.interlace)
        bitmap: List[int] = [1] * n_tiles
        frozen_tiles: List[int] = []
        motion_tiles: List[int] = []
        vx_grid = np.zeros((rows, cols), dtype=np.int16)
        vy_grid = np.zeros((rows, cols), dtype=np.int16)
        has_vel = np.zeros((rows, cols), dtype=bool)
        pred_wake = np.zeros((rows, cols), dtype=bool)

        if scene_cut:
            frame_mode = 0
            p90_tile_mad = 1.0
            motion_tiles = list(range(n_tiles))
            self._post_cut_cooldown = max(0, self._post_cut_cooldown - 1)
        else:
            vx_grid, vy_grid, sad0_g, _bsad_g, mv_conf = estimate_macroblock_motion_vectors(
                np,
                Y_f32,
                self._prev_y,
                rows,
                cols,
                radius=int(c.mv_search_radius),
            )
            has_vel = (
                (np.hypot(vx_grid.astype(np.float32), vy_grid.astype(np.float32)) >= 1.0)
                & (mv_conf >= float(c.mv_conf_thr))
                & (sad0_g >= float(c.mv_min_sad))
            )
            ys_i, xs_i = np.nonzero(has_vel)
            for r_i, c_i in zip(ys_i, xs_i):
                dr = int(np.sign(int(vy_grid[r_i, c_i])))
                dc = int(np.sign(int(vx_grid[r_i, c_i])))
                nr, nc = int(r_i) + dr, int(c_i) + dc
                if 0 <= nr < rows and 0 <= nc < cols:
                    pred_wake[nr, nc] = True

            mot_cur = np.maximum(mot_fwd, mot_nxt)
            d_chr_cur = np.maximum(
                self._chroma_diff(Cb_f32, Cr_f32, self._prev_cb, self._prev_cr),
                d_chr_nxt,
            )
            d_chr_ref = (
                self._chroma_diff(Cb_f32, Cr_f32, self._ref_cb, self._ref_cr)
                if self._ref_cb is not None and self._ref_cr is not None
                else d_chr_cur
            )

            tile_mads: List[float] = []
            for ty, tx, y0, y1, x0, x1 in boxes:
                t_id = ty * cols + tx
                p_cur = mot_cur[y0:y1, x0:x1]
                p_ref = mot_ref[y0:y1, x0:x1]
                m_cur = float(np.mean(p_cur))
                m_ref = float(np.mean(p_ref))
                tile_mads.append(max(m_cur, m_ref))

                p90_cur = float(np.percentile(p_cur, 90.0))
                p90_ref = float(np.percentile(p_ref, 90.0))
                p98_cur = float(np.percentile(p_cur, 98.0))
                p98_ref = float(np.percentile(p_ref, 98.0))

                dc_c = d_chr_cur[y0:y1, x0:x1]
                dc_r = d_chr_ref[y0:y1, x0:x1]
                chr_cur_mv = (float(np.mean(dc_c)) > c.static_tile_mean_thr) or (
                    float(np.percentile(dc_c, 90.0)) > c.static_tile_p90_thr
                )
                chr_ref_mv = (float(np.mean(dc_r)) > c.static_tile_mean_thr) or (
                    float(np.percentile(dc_r, 90.0)) > c.static_tile_p90_thr
                )
                mv_wake = bool(has_vel[ty, tx] or pred_wake[ty, tx])

                is_cur_moving = (
                    chr_cur_mv
                    or mv_wake
                    or (m_cur > c.still_tile_mean_thr)
                    or (p90_cur > c.still_tile_p90_thr)
                    or (p98_cur > 0.14)
                )
                is_ref_drifted = (
                    chr_ref_mv
                    or (m_ref > c.still_tile_mean_thr)
                    or (p90_ref > c.still_tile_p90_thr)
                    or (p98_ref > 0.14)
                )

                if lookahead:
                    p_la = mot_la[y0:y1, x0:x1]
                    m_la = float(np.mean(p_la))
                    p90_la = float(np.percentile(p_la, 90.0))
                    p98_la = float(np.percentile(p_la, 98.0))
                    is_la_moving = (m_la > c.still_tile_mean_thr) or (p90_la > c.still_tile_p90_thr) or (p98_la > 0.14)
                else:
                    is_la_moving = False

                if is_cur_moving:
                    self._calm_streak[t_id] = 0
                    self._tile_frozen[t_id] = False
                elif is_ref_drifted:
                    if self._tile_frozen[t_id]:
                        self._calm_streak[t_id] = 0
                        self._tile_frozen[t_id] = False
                    else:
                        # Already awake with calm source: flush opposite interlace parity before re-freezing
                        self._calm_streak[t_id] += 1
                        self._tile_frozen[t_id] = False
                else:
                    self._calm_streak[t_id] += 1
                    if (
                        (not self._tile_frozen[t_id])
                        and (not in_cooldown)
                        and (self._calm_streak[t_id] >= 3)
                        and (not is_la_moving)
                    ):
                        self._tile_frozen[t_id] = True

                if in_cooldown:
                    bitmap[t_id] = 1
                    motion_tiles.append(t_id)
                elif (ty % max(1, int(c.scrub_bands))) == scrub_band:
                    bitmap[t_id] = 1
                else:
                    if self._tile_frozen[t_id]:
                        bitmap[t_id] = 0
                        frozen_tiles.append(t_id)
                    else:
                        bitmap[t_id] = 1
                        motion_tiles.append(t_id)

            if tile_mads:
                p90_tile_mad = float(np.percentile(np.asarray(tile_mads, dtype=np.float64), 90.0))
            if in_cooldown:
                frame_mode = 0
                self._post_cut_cooldown = max(0, self._post_cut_cooldown - 1)
            elif len(frozen_tiles) == 0:
                frame_mode = 0
            elif len(motion_tiles) == 0:
                frame_mode = 3
            else:
                frame_mode = 2

        frozen_rows: List[int] = [
            rr for rr in range(rows) if all(bitmap[rr * cols + cc] == 0 for cc in range(cols))
        ]
        frozen_cols: List[int] = [
            cc for cc in range(cols) if all(bitmap[rr * cols + cc] == 0 for rr in range(rows))
        ]
        n_scrub_tiles = sum(cols for rr in range(rows) if (rr % max(1, int(c.scrub_bands))) == scrub_band)
        frozen_all_non_scrub = bool(
            (not scene_cut) and (not in_cooldown) and (len(frozen_tiles) == (n_tiles - n_scrub_tiles))
        )

        # Per-frame weave toggle in ctrl bit 3: 0 when Progressive mode, cut/cooldown, or all-base frame_mode == 0
        weave_flag = (
            0
            if (self.weave_pattern == MOVIE_V2_WEAVE_PROGRESSIVE or scene_cut or in_cooldown or frame_mode == 0)
            else 1
        )
        Y_f64 = Y_f32.astype(np.float64)
        Cb_f64 = Cb_f32.astype(np.float64)
        Cr_f64 = Cr_f32.astype(np.float64)
        Y_base = 0.5 * (Y_f64[:, 0::2] + Y_f64[:, 1::2])
        if weave_flag == 1:
            Y_sub = Y_f64[:, cb_phase::2]
            grid_arr = np.asarray(bitmap, dtype=np.float64).reshape((rows, cols))
            mv_mask = grid_arr[self._r_map[:, None], self._c_map[None, :]] > 0.5
            Y_tx = np.where(mv_mask, Y_base, Y_sub)
        else:
            Y_tx = Y_base

        n_c_full = 2 * c.cw_half
        blk_w = W_hr // n_c_full
        Cb_16 = Cb_f64.reshape(H, n_c_full, blk_w).mean(axis=2)
        Cr_16 = Cr_f64.reshape(H, n_c_full, blk_w).mean(axis=2)

        truth = EncoderFrameTruth(
            frame_idx=int(f_idx),
            grid_mode=int(frame_mode),
            grid_cols=int(cols),
            grid_rows=int(rows),
            total_rows=int(H),
            total_cols=int(W_hr),
            frozen_full=False,
            frozen_tiles=tuple(i for i, b in enumerate(bitmap) if b == 0),
            frozen_rows=tuple(frozen_rows),
            frozen_cols=tuple(frozen_cols),
        )
        self._prev_y = Y_f32.copy()
        self._prev_cb = Cb_f32.copy()
        self._prev_cr = Cr_f32.copy()
        if self._ref_y is None or self._ref_cb is None or self._ref_cr is None or scene_cut or in_cooldown:
            self._ref_y = Y_f32.copy()
            self._ref_cb = Cb_f32.copy()
            self._ref_cr = Cr_f32.copy()
        else:
            step = max(1, int(c.interlace))
            f_par = int(f_idx) % step
            for ty, tx, y0, y1, x0, x1 in boxes:
                t_id = ty * cols + tx
                if bitmap[t_id] == 1:
                    y_start = y0 + ((f_par - y0) % step)
                    self._ref_y[y_start:y1:step, x0:x1] = Y_f32[y_start:y1:step, x0:x1]
                    self._ref_cb[y_start:y1:step, x0:x1] = Cb_f32[y_start:y1:step, x0:x1]
                    self._ref_cr[y_start:y1:step, x0:x1] = Cr_f32[y_start:y1:step, x0:x1]
        mv_mag = np.where(has_vel, np.hypot(vx_grid.astype(np.float32), vy_grid.astype(np.float32)), 0.0)
        mv_active = int(np.sum(has_vel))
        mv_vec_masked = np.where(has_vel[:, :, None], np.stack([vx_grid, vy_grid], axis=-1), 0)
        sum_vx = float(np.sum(mv_vec_masked[:, :, 0]))
        sum_vy = float(np.sum(mv_vec_masked[:, :, 1]))
        mv_mag_sum = float(np.sum(mv_mag))
        mv_coherence = float(math.hypot(sum_vx, sum_vy) / mv_mag_sum) if (mv_active > 0 and mv_mag_sum > 1e-6) else 0.0
        mean_luma = float(np.mean(Y_f32))
        dark_luma_frac = float(np.mean(Y_f32 < 0.16))
        return {
            "frame_idx": int(f_idx),
            "frame_mode": int(frame_mode),
            "cb_phase": int(cb_phase),
            "scene_cut": bool(scene_cut),
            "in_post_cut_cooldown": bool(in_cooldown),
            "weave_flag": int(weave_flag),
            "scrub_slot": int(scrub_band),
            "bitmap": bitmap,
            "grid_cols": int(cols),
            "grid_rows": int(rows),
            "n_tiles": int(n_tiles),
            "mv_active_tiles": mv_active,
            "mv_mean_mag": round(float(mv_mag[has_vel].mean()) if mv_active > 0 else 0.0, 3),
            "mv_max_mag": round(float(mv_mag.max()) if mv_active > 0 else 0.0, 3),
            "mv_coherence": round(mv_coherence, 4),
            "mv_vec_mean": (
                round(sum_vx / float(max(1, mv_active)), 3),
                round(sum_vy / float(max(1, mv_active)), 3),
            ),
            "mean_luma": round(mean_luma, 4),
            "dark_luma_frac": round(dark_luma_frac, 4),
            "motion_vectors": mv_vec_masked,
            "frozen_all_non_scrub": frozen_all_non_scrub,
            "frame_mad": float(frame_mad),
            "p90_tile_mad": float(p90_tile_mad),
            "edge_density": float(edge_density),
            "Y_tx": Y_tx,
            "Cb_16": Cb_16,
            "Cr_16": Cr_16,
            "truth": truth,
        }

    def push_frame(self, f_idx: int, Y_cur: Any, Cb_cur: Any, Cr_cur: Any) -> Optional[Dict[str, Any]]:
        np = self._np
        self._buf.append((
            int(f_idx),
            np.asarray(Y_cur, dtype=np.float16),
            np.asarray(Cb_cur, dtype=np.float16),
            np.asarray(Cr_cur, dtype=np.float16),
        ))
        if len(self._buf) <= self.lookahead_frames:
            return None
        idx_c, y_c, cb_c, cr_c = self._buf.popleft()
        return self._analyze_cur(idx_c, y_c, cb_c, cr_c, list(self._buf))

    def flush(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        while self._buf:
            idx_c, y_c, cb_c, cr_c = self._buf.popleft()
            out.append(self._analyze_cur(idx_c, y_c, cb_c, cr_c, list(self._buf)))
        return out


def _scan_peak_audio_gain(
    np_mod: Any,
    sp_signal: Any,
    cfg: SketchyPackingConfig,
    audio_pass1_iter: Optional[Iterable[Any]],
) -> float:
    """Pass 1 O(1)-RAM throwaway audio bandpass peak scan returning FDM audio gain."""
    if audio_pass1_iter is None:
        return 1.0
    sos_pk = sp_signal.butter(3, [80.0, float(cfg.audio_lp_hz)], btype="bandpass", fs=float(cfg.sr), output="sos")
    pk_ols = _OverlapSaveBlockFilter(
        np_mod,
        lambda s: sp_signal.sosfiltfilt(sos_pk, s),
        core_size=65536,
        halo_size=4096,
    )
    pk_a = 1e-9
    for chunk in audio_pass1_iter:
        arr = np_mod.asarray(chunk, dtype=np_mod.float64).ravel()
        if len(arr) == 0:
            continue
        for fb in pk_ols.push(arr):
            if len(fb) > 0:
                pk_a = max(pk_a, float(np_mod.max(np_mod.abs(fb))))
    for fb in pk_ols.flush():
        if len(fb) > 0:
            pk_a = max(pk_a, float(np_mod.max(np_mod.abs(fb))))
    return min(3.0, 0.28 / max(pk_a, 1e-4))


def _encode_field_waveform(
    np_mod: Any,
    it: Dict[str, Any],
    cfg: SketchyPackingConfig,
    perm: Sequence[int],
    vs_waves: Sequence[Any],
    sync_p: Any,
    br_pos: Any,
    wr_pos: Any,
    br_neg: Any,
    wr_neg: Any,
    yx_src: Any,
    yx_dst: Any,
    cx_src: Any,
    cx_dst: Any,
    *,
    tx_rows: Optional[Sequence[int]] = None,
    band_tx_mask: Optional[int] = None,
    interlace_step: int = 2,
    burst_fi: int = 0,
    field_parity: Optional[int] = None,
) -> Any:
    """Encode a fixed or variable-length interlaced Movie Mode v2 field into analog baseband."""
    f_idx = int(it["frame_idx"])
    fi = int(field_parity) % max(1, cfg.interlace) if field_parity is not None else (f_idx % cfg.interlace)
    Y_tx = it["Y_tx"]
    Cb_16 = it["Cb_16"]
    Cr_16 = it["Cr_16"]
    hdr_w = encode_sketchy_header_wave(
        it["frame_mode"],
        it["cb_phase"],
        it["scene_cut"],
        it["scrub_slot"],
        it["bitmap"],
        cfg,
        weave_flag=int(it.get("weave_flag", 0)),
        band_tx_mask=band_tx_mask,
        interlace_step=interlace_step,
        burst_fi=burst_fi,
        np_mod=np_mod,
    )
    parts: List[Any] = [vs_waves[fi], hdr_w]
    row_list = list(tx_rows) if tx_rows is not None else list(range(fi, cfg.height, cfg.interlace))
    n_tx = len(row_list)
    use_perm = perm if len(perm) == n_tx else build_interleave_perm(n_tx, safe_interleave_stride(n_tx, cfg.interleave_stride))
    for slot_t in range(n_tx):
        line_k = use_perm[slot_t]
        r_abs = row_list[line_k]
        is_pos = (slot_t % 2) == 0
        pol = 1.0 if is_pos else -1.0
        c_pol = 1.0 if ((r_abs // 8) % 2 == 1) else -1.0

        y_s = np_mod.interp(yx_dst, yx_src, Y_tx[r_abs])
        c_mode = (r_abs // 2) % 4
        if c_mode == 0:
            c_8 = Cb_16[r_abs, : cfg.cw_half]
        elif c_mode == 1:
            c_8 = Cb_16[r_abs, cfg.cw_half :]
        elif c_mode == 2:
            c_8 = Cr_16[r_abs, : cfg.cw_half]
        else:
            c_8 = Cr_16[r_abs, cfg.cw_half :]
        c_s = np_mod.interp(cx_dst, cx_src, c_8)
        if cfg.act_c >= 6:
            c_wave = np_mod.empty(cfg.act_c, dtype=np_mod.float64)
            c_wave[:-1] = c_pol * (c_s * 1.10 - 0.55)
            c_wave[-1] = c_wave[-2]
        else:
            c_wave = c_pol * (c_s * 1.10 - 0.55)
            c_wave[-1] = 0.0

        parts.extend([
            sync_p,
            br_pos if is_pos else br_neg,
            wr_pos if is_pos else wr_neg,
            pol * (y_s * 1.10 - 0.55),
            c_wave,
        ])
    parts.append(sync_p)
    return np_mod.concatenate(parts)


def encode_movie_v2_stream(
    rgb_frame_iter: Iterable[Any],
    audio_pass1_iter: Optional[Iterable[Any]],
    audio_pass2_iter: Optional[Iterable[Any]],
    out_wav_path: str,
    profile: TapeProfile,
    *,
    weave_pattern: Optional[int] = None,
    transport_mode: Union[int, str, MovieV2TransportSpec] = TRANSPORT_MONO_BASE,
    worn_deck: bool = False,
    hook_logger: Optional[EventHookEmitter] = None,
    scene: str = "",
    run_tag: str = "",
    collect_truths: bool = False,
    collect_timeline: bool = False,
    progress_cb: Optional[Callable[[int], None]] = None,
    media_time_cb: Optional[Callable[[int, float], None]] = None,
    _vclock: Optional[Dict[str, Any]] = None,
    mode_swap_plan: Optional[Dict[int, int]] = None,
    director: Optional[Any] = None,
    pause_samples: int = MODESWAP_PAUSE_SAMPLES_DEFAULT,
) -> Dict[str, Any]:
    """Stream-encode RGB frames and audio iterators into a Movie Mode v2 FDM WAV in O(1) RAM."""
    np_m, sp_signal, _ = _load_nbsc_dsp_backends()
    c = profile.codec_cfg
    wp = int(c.weave_mode if weave_pattern is None else weave_pattern) & 0x03
    tspec, auto_dir = resolve_auto_transport(transport_mode)
    if auto_dir and director is None:
        from .nbsc_movie_v2_director import MovieV2AutoDirector

        director = MovieV2AutoDirector(channels=int(tspec.channels))
    if tspec.channels == 2:
        from .nbsc_movie_v2_stereo import encode_movie_v2_stereo_stream

        return encode_movie_v2_stereo_stream(
            rgb_frame_iter,
            audio_pass1_iter,
            audio_pass2_iter,
            out_wav_path,
            profile,
            weave_pattern=wp,
            transport_mode=tspec,
            worn_deck=worn_deck,
            hook_logger=hook_logger,
            scene=scene,
            run_tag=run_tag,
            collect_truths=collect_truths,
            collect_timeline=collect_timeline,
            progress_cb=progress_cb,
            media_time_cb=media_time_cb,
            _vclock=_vclock,
            mode_swap_plan=mode_swap_plan,
            director=director,
            pause_samples=pause_samples,
        )
    os.makedirs(os.path.dirname(os.path.abspath(out_wav_path)), exist_ok=True)

    # Pass 1: throwaway peak scan in bounded O(1) RAM
    fdm_gain_aud = _scan_peak_audio_gain(np_m, sp_signal, c, audio_pass1_iter)

    # Pass 2 setup: streaming 3-frame lookahead audio conditioner
    la_cfg = AudioLookaheadConfig(
        sr=c.sr,
        fps=c.fps,
        max_cutoff_hz=float(c.audio_lp_hz),
        loud_cutoff_hz=round(0.60 * float(c.audio_lp_hz), 1),
    )
    la_proc = AudioLookaheadProcessor(la_cfg, hook_logger=hook_logger, scene=scene, run_tag=run_tag)
    aud_iter: Optional[Iterator[Any]] = iter(audio_pass2_iter) if audio_pass2_iter is not None else None
    aud_eof = aud_iter is None
    aud_flushed = aud_iter is None

    fdm_aud_q = _FloatBlockQueue(np_m)
    leadin_n = int(round(0.02 * c.sr))
    fdm_aud_q.push_one(np_m.zeros(leadin_n, dtype=np_m.float64))

    fade_n = max(2, int(round(0.005 * c.sr)))
    fade_pos = 0

    def _apply_head_fade(blk: Any) -> Any:
        nonlocal fade_pos
        if fade_pos >= fade_n or len(blk) == 0:
            return blk
        n_apply = min(len(blk), fade_n - fade_pos)
        idx = np_m.arange(fade_pos, fade_pos + n_apply, dtype=np_m.float64)
        ramp = 0.5 * (1.0 - np_m.cos(math.pi * idx / float(fade_n - 1)))
        out_b = blk.copy()
        out_b[:n_apply] *= ramp
        fade_pos += n_apply
        return out_b

    def _next_audio_chunk() -> Optional[Any]:
        if aud_iter is None:
            return None
        try:
            return next(aud_iter)
        except StopIteration:
            return None

    # Video & FDM pipelines (bypass 19.5 kHz analog-tape brickwall on digital optical CD_AUDIO)
    is_cd_opt = bool(getattr(profile, "is_digital_optical", False) or int(getattr(profile, "profile_id", 0)) == 3)
    sos_bp = sp_signal.butter(4, [35.0, float(c.channel_lp_hz)], btype="bandpass", fs=float(c.sr), output="sos")
    vid_ols = _OverlapSaveBlockFilter(
        np_m,
        (lambda s: np_m.asarray(s, dtype=np_m.float64).copy()) if is_cd_opt else (lambda s: sp_signal.sosfiltfilt(sos_bp, s)),
        core_size=65536,
        halo_size=8192,
    )
    fdm_enc = _MovieFDMEncoderStream(
        np_m,
        pilot_hz=c.pilot_hz,
        audio_lp_hz=c.audio_lp_hz,
        vbb_hi_hz=c.vbb_hi_hz,
        audio_gain=fdm_gain_aud,
        sr=c.sr,
    )

    t_vs = np_m.arange(c.vs_samples, dtype=np_m.float64) / float(c.sr)
    win_vs = np_m.ones(c.vs_samples, dtype=np_m.float64)
    if c.vs_samples > 16:
        win_vs[:8] = np_m.linspace(0.2, 1.0, 8)
        win_vs[-8:] = np_m.linspace(1.0, 0.2, 8)
    vs_waves = [0.78 * np_m.sin(2.0 * math.pi * f_hz * t_vs) * win_vs for f_hz in MOVIE_V2_FIELD_SYNC_HZ]

    sync_p = np_m.concatenate([np_m.full(c.hs // 2, -0.92), np_m.full(c.hs - (c.hs // 2), +0.92)])
    br_pos = np_m.full(c.porch, -0.55, dtype=np_m.float64)
    wr_pos = np_m.full(c.porch, +0.55, dtype=np_m.float64)
    br_neg = np_m.full(c.porch, +0.55, dtype=np_m.float64)
    wr_neg = np_m.full(c.porch, -0.55, dtype=np_m.float64)

    yx_src = np_m.arange(c.tx_w, dtype=np_m.float64)
    yx_dst = np_m.linspace(0.0, float(c.tx_w - 1), c.act_y)
    cx_src = np_m.arange(c.cw_half, dtype=np_m.float64)
    cx_dst = np_m.linspace(0.0, float(c.cw_half - 1), (c.act_c - 1) if c.act_c >= 6 else c.act_c)
    perm_base = build_interleave_perm(c.lines_per_field, c.interleave_stride)
    perm_cache: Dict[int, List[int]] = {c.lines_per_field: perm_base}

    hdr = build_movie_v2_stream_header(profile, weave_pattern=wp, transport_mode=tspec.mode_id)
    leader_wave, fdm_start = build_movie_v2_leader_wave(np_m, hdr, sr=c.sr, worn_deck=worn_deck)

    analyzer = SketchyActivityAnalyzer(c, weave_pattern=wp)
    vid_q = _FloatBlockQueue(np_m)
    written_samples = 0
    emitted_vid_samples = 0
    tx_lines_sum = 0
    frames_encoded = 0
    video_fields_emitted = 0
    field_parity_cnt = 0
    band_warm_fields = [0] * c.grid_rows
    burst_active = False
    fi_3_counter = 0
    eff_fps_ewma = float(c.fps)
    encoder_truths: List[EncoderFrameTruth] = []
    encoder_timeline: List[Dict[str, Any]] = []
    prev_src_idx: Optional[int] = None

    active_spec = tspec
    swap_events: List[Dict[str, Any]] = []
    next_swap_fi = -1

    with wave.open(out_wav_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(c.sr)
        pcm_lead = np_m.clip(np_m.round(leader_wave * 32767.0), -32767, 32767).astype("<i2")
        wf.writeframes(pcm_lead.tobytes())
        written_samples += len(leader_wave)

        def _drain_fdm(force: bool = False) -> None:
            nonlocal written_samples, aud_eof, aud_flushed
            min_b = 1 if force else 16384
            while vid_q.total_len >= min_b:
                take = vid_q.total_len if force else min(vid_q.total_len, 32768)
                v_seg = vid_q.pop(take)

                # Prime audio queue from AudioLookaheadProcessor BEFORE any EOF zero-padding
                while fdm_aud_q.total_len < take and not aud_flushed:
                    if not aud_eof:
                        raw_blk = _next_audio_chunk()
                        if raw_blk is None:
                            aud_eof = True
                        else:
                            arr_a = np_m.asarray(raw_blk, dtype=np_m.float64).ravel()
                            if len(arr_a) == 0:
                                continue
                            out_blk = la_proc.push(arr_a)
                            if len(out_blk) > 0:
                                fdm_aud_q.push_one(_apply_head_fade(out_blk))
                    if aud_eof and not aud_flushed:
                        tail_blk = la_proc.flush()
                        aud_flushed = True
                        if len(tail_blk) > 0:
                            fdm_aud_q.push_one(_apply_head_fade(tail_blk))

                if fdm_aud_q.total_len < take:
                    fdm_aud_q.push_one(np_m.zeros(take - fdm_aud_q.total_len, dtype=np_m.float64))
                a_seg = fdm_aud_q.pop(take)

                for fb in fdm_enc.push(v_seg, a_seg):
                    pcm = np_m.clip(np_m.round(fb * 32767.0), -32767, 32767).astype("<i2")
                    wf.writeframes(pcm.tobytes())
                    written_samples += len(fb)

            if force:
                fl_list = [fb for fb in fdm_enc.flush() if len(fb) > 0]
                if fl_list:
                    fl_all = np_m.concatenate(fl_list) if len(fl_list) > 1 else fl_list[0].copy()
                    tail_fade = min(len(fl_all), max(16, int(round(0.005 * c.sr))))
                    if tail_fade > 1:
                        idx_tf = np_m.arange(tail_fade, dtype=np_m.float64)
                        fl_all[-tail_fade:] *= 0.5 * (1.0 + np_m.cos(math.pi * idx_tf / float(tail_fade - 1)))
                    pcm = np_m.clip(np_m.round(fl_all * 32767.0), -32767, 32767).astype("<i2")
                    wf.writeframes(pcm.tobytes())
                    written_samples += len(fl_all)

        def _emit_item(it: Dict[str, Any]) -> None:
            nonlocal frames_encoded, video_fields_emitted, field_parity_cnt, prev_src_idx, emitted_vid_samples, tx_lines_sum
            nonlocal burst_active, fi_3_counter, eff_fps_ewma, active_spec, next_swap_fi
            if collect_truths:
                encoder_truths.append(it["truth"])

            t_cur_s = float(emitted_vid_samples) / float(c.sr)
            req_next: Optional[int] = None
            if mode_swap_plan and (frames_encoded in mode_swap_plan):
                req_next = int(mode_swap_plan[frames_encoded])
            elif director is not None and frames_encoded > 0:
                req_next = director.observe_and_decide(it, active_spec.mode_id, t_cur_s)

            if req_next is not None and int(req_next) != int(active_spec.mode_id):
                new_spec = get_transport_spec(int(req_next))
                if new_spec.channels != 1:
                    raise ValueError(f"Mono stream cannot swap to stereo mode {req_next}")
                swap_arr = encode_modeswap_frame_wave(
                    np_m,
                    active_spec.mode_id,
                    new_spec.mode_id,
                    int(pause_samples),
                    it["bitmap"],
                    c,
                    vs_waves[0],
                    sync_p,
                )
                s0_sw = emitted_vid_samples
                sw_len = len(swap_arr)
                emitted_vid_samples += sw_len
                swap_events.append({
                    "field_idx": int(frames_encoded),
                    "from_mode": int(active_spec.mode_id),
                    "to_mode": int(new_spec.mode_id),
                    "pause_samples": int(pause_samples),
                    "t_sec": round(float(s0_sw) / float(c.sr), 4),
                })
                if _vclock is not None:
                    _vclock["emitted_samples"] = emitted_vid_samples
                    _vclock["fields"] = frames_encoded + 1
                vid_q.push_blocks(vid_ols.push(swap_arr))
                _drain_fdm(force=False)
                if collect_timeline:
                    s0_abs_sw = fdm_start + s0_sw
                    encoder_timeline.append({
                        "field_idx": int(frames_encoded),
                        "t_start_ms": round(float(s0_abs_sw) * 1000.0 / float(c.sr), 3),
                        "t_end_ms": round(float(s0_abs_sw + sw_len) * 1000.0 / float(c.sr), 3),
                        "dt_ms": round(float(sw_len) * 1000.0 / float(c.sr), 3),
                        "inst_fps": round(float(c.sr) / float(max(1, sw_len)), 4),
                        "src_frame_idx": int(it["frame_idx"]),
                        "src_frame_delta": 0,
                        "mode_swap": True,
                        "swap_from": int(active_spec.mode_id),
                        "swap_to": int(new_spec.mode_id),
                        "pause_samples": int(pause_samples),
                        "tx_lines_count": 0,
                        "interlace_step": 0,
                        "band_tx_mask": 0,
                        "transport_mode": int(active_spec.mode_id),
                        "frame_mode": 0,
                        "cb_phase": 0,
                        "scene_cut": True,
                        "scrub_slot": 0,
                        "bitmap_hex": "ff" * max(6, (c.n_tiles + 7) // 8),
                        "frame_mad": round(float(it.get("frame_mad", 0.0)), 5),
                        "mv_active_tiles": int(it.get("mv_active_tiles", 0)),
                        "mv_coherence": float(it.get("mv_coherence", 0.0)),
                        "dark_luma_frac": float(it.get("dark_luma_frac", 0.0)),
                        "mean_luma": float(it.get("mean_luma", 0.0)),
                    })
                frames_encoded += 1
                active_spec = new_spec
                burst_active = False
                fi_3_counter = 0
                field_parity_cnt = 0
                band_warm_fields[:] = [0] * c.grid_rows
                it = dict(it)
                it["bitmap"] = [1] * c.n_tiles

            cur_f_par = field_parity_cnt % max(1, c.interlace)
            if active_spec.variable_length:
                plan = select_field_transport_plan(
                    it["bitmap"],
                    c.grid_rows,
                    c.grid_cols,
                    band_warm_fields,
                    it["scrub_slot"],
                    c.scrub_bands,
                    it.get("frame_mad", 0.0),
                    it.get("mv_active_tiles", 0),
                    bool(it["scene_cut"]),
                    bool(it.get("in_post_cut_cooldown", False)),
                    active_spec,
                    burst_active,
                    cur_f_par,
                    fi_3_counter,
                    height=c.height,
                )
                burst_active = bool(plan["burst_active"])
                istep = int(plan["interlace_step"])
                bmask = int(plan["band_tx_mask"])
                tx_rows = plan["tx_rows"]
                bfi = int(plan["burst_fi"])
                f_par = int(plan["field_parity"])
                n_tx = len(tx_rows)
                fi_3_counter = (fi_3_counter + 1) % 3
                p_use = perm_cache.get(n_tx)
                if p_use is None:
                    p_use = build_interleave_perm(n_tx, safe_interleave_stride(n_tx, c.interleave_stride))
                    perm_cache[n_tx] = p_use
                field_arr = _encode_field_waveform(
                    np_m,
                    it,
                    c,
                    p_use,
                    vs_waves,
                    sync_p,
                    br_pos,
                    wr_pos,
                    br_neg,
                    wr_neg,
                    yx_src,
                    yx_dst,
                    cx_src,
                    cx_dst,
                    tx_rows=tx_rows,
                    band_tx_mask=bmask,
                    interlace_step=istep,
                    burst_fi=bfi,
                    field_parity=f_par,
                )
                if it["scene_cut"] or it.get("in_post_cut_cooldown", False):
                    band_warm_fields[:] = [0] * c.grid_rows
                else:
                    for ty in range(c.grid_rows):
                        if (bmask >> ty) & 1:
                            band_warm_fields[ty] = min(16, band_warm_fields[ty] + 1)
            else:
                istep = int(c.interlace)
                bmask = (1 << c.grid_rows) - 1
                bfi = 0
                n_tx = int(c.lines_per_field)
                field_arr = _encode_field_waveform(
                    np_m,
                    it,
                    c,
                    perm_base,
                    vs_waves,
                    sync_p,
                    br_pos,
                    wr_pos,
                    br_neg,
                    wr_neg,
                    yx_src,
                    yx_dst,
                    cx_src,
                    cx_dst,
                    field_parity=cur_f_par,
                )

            f_len = len(field_arr)
            s0_rel = emitted_vid_samples
            emitted_vid_samples += f_len
            tx_lines_sum += n_tx
            inst_fps_cur = float(c.sr) / float(max(1, f_len))
            eff_fps_ewma = 0.70 * eff_fps_ewma + 0.30 * inst_fps_cur
            video_fields_emitted += 1
            field_parity_cnt += 1
            if _vclock is not None:
                _vclock["emitted_samples"] = emitted_vid_samples
                _vclock["fields"] = frames_encoded + 1
                _vclock["video_fields"] = video_fields_emitted
                _vclock["eff_fps"] = eff_fps_ewma

            vid_q.push_blocks(vid_ols.push(field_arr))
            _drain_fdm(force=False)
            if collect_timeline:
                s0 = fdm_start + s0_rel
                s1 = s0 + f_len
                t0_ms = float(s0) * 1000.0 / float(c.sr)
                t1_ms = float(s1) * 1000.0 / float(c.sr)
                dt_ms = float(f_len) * 1000.0 / float(c.sr)
                src_i = int(it["frame_idx"])
                src_d = (src_i - prev_src_idx) if prev_src_idx is not None else 0
                prev_src_idx = src_i
                pkt_b, bm_b = pack_preframe_header_bytes(
                    it["frame_mode"],
                    it["cb_phase"],
                    it["scene_cut"],
                    it["scrub_slot"],
                    it["bitmap"],
                    weave_flag=int(it.get("weave_flag", 0)),
                    n_tiles=c.n_tiles,
                    band_tx_mask=(bmask if active_spec.variable_length else None),
                    interlace_step=istep,
                    burst_fi=bfi,
                )
                tr = it["truth"]
                bm_hex_s = bm_b.hex()
                encoder_timeline.append({
                    "field_idx": int(frames_encoded),
                    "t_start_ms": round(t0_ms, 3),
                    "t_end_ms": round(t1_ms, 3),
                    "dt_ms": round(dt_ms, 3),
                    "inst_fps": round(1000.0 / max(1e-3, dt_ms), 4),
                    "src_frame_idx": src_i,
                    "src_frame_delta": int(src_d),
                    "header_hex": pkt_b.hex(),
                    "weave_pattern": int(wp),
                    "weave_flag": int(it.get("weave_flag", 0)),
                    "frame_mode": int(it["frame_mode"]),
                    "cb_phase": int(it["cb_phase"]),
                    "scene_cut": bool(it["scene_cut"]),
                    "scrub_slot": int(it["scrub_slot"]),
                    "tx_lines_count": int(n_tx),
                    "interlace_step": int(istep),
                    "band_tx_mask": int(bmask),
                    "transport_mode": int(active_spec.mode_id),
                    "profile": str(profile.name),
                    "grid_cols": int(c.grid_cols),
                    "grid_rows": int(c.grid_rows),
                    "n_tiles": int(c.n_tiles),
                    "bitmap_hex": bm_hex_s,
                    "bitmap_48_hex": bm_hex_s,
                    "frozen_tiles": len(tr.frozen_tiles),
                    "frozen_rows": len(tr.frozen_rows),
                    "frozen_cols": len(tr.frozen_cols),
                    "mv_active_tiles": int(it.get("mv_active_tiles", 0)),
                    "mv_mean_mag": float(it.get("mv_mean_mag", 0.0)),
                    "mv_max_mag": float(it.get("mv_max_mag", 0.0)),
                    "frame_mad": round(float(it.get("frame_mad", 0.0)), 5),
                    "p90_tile_mad": round(float(it.get("p90_tile_mad", 0.0)), 5),
                    "edge_density": round(float(it.get("edge_density", 0.0)), 5),
                    "audio_class": str(la_proc.last_audio_class),
                    "audio_cutoff_hz": round(float(la_proc.last_cutoff_hz), 1),
                })
            frames_encoded += 1
            if progress_cb is not None:
                progress_cb(frames_encoded)
            if media_time_cb is not None:
                media_time_cb(
                    frames_encoded,
                    float(emitted_vid_samples) / float(max(1, c.sr)),
                )

        for fi, rgb in enumerate(rgb_frame_iter):
            fr_f = np_m.asarray(rgb, dtype=np_m.float64) / 255.0
            R, G, B = fr_f[:, :, 0], fr_f[:, :, 1], fr_f[:, :, 2]
            Y_im = np_m.clip(0.299 * R + 0.587 * G + 0.114 * B, 0.0, 1.0)
            Cb_im = np_m.clip(-0.168736 * R - 0.331264 * G + 0.5 * B + 0.5, 0.0, 1.0)
            Cr_im = np_m.clip(0.5 * R - 0.418688 * G - 0.081312 * B + 0.5, 0.0, 1.0)
            it = analyzer.push_frame(fi, Y_im, Cb_im, Cr_im)
            if it is not None:
                _emit_item(it)

        for it in analyzer.flush():
            _emit_item(it)

        # Clean tail guard frame before EOF flush
        vid_q.push_blocks(vid_ols.push(np_m.zeros(c.field_samples, dtype=np_m.float64)))
        vid_q.push_blocks(vid_ols.flush())
        _drain_fdm(force=True)
        if bool(getattr(profile, "is_digital_optical", False) or int(profile.profile_id) == 3):
            pad_sec = compute_cdda_sector_pad_samples(written_samples)
            if pad_sec > 0:
                wf.writeframes(b"\x00\x00" * pad_sec)
                written_samples += pad_sec

    eff_mean_fps = (
        float(frames_encoded) * float(c.sr) / float(max(1, emitted_vid_samples))
        if emitted_vid_samples > 0
        else float(c.fps)
    )
    return {
        "out_wav_path": out_wav_path,
        "profile_name": profile.name,
        "profile_id": int(profile.profile_id),
        "weave_pattern": int(wp),
        "transport_mode": int(tspec.mode_id),
        "transport_name": str(tspec.name),
        "auto_director": bool(auto_dir or director is not None),
        "mode_swaps": swap_events,
        "variable_fps": bool(tspec.variable_length or bool(swap_events)),
        "fps": float(c.fps),
        "effective_fps": round(eff_mean_fps, 4),
        "effective_mean_fps": round(eff_mean_fps, 4),
        "mean_tx_lines": round(float(tx_lines_sum) / float(max(1, frames_encoded)), 2),
        "frames_encoded": int(frames_encoded),
        "emitted_vid_samples": int(emitted_vid_samples),
        "written_samples": int(written_samples),
        "sample_rate": int(c.sr),
        "sector_aligned": bool(written_samples % CDDA_SECTOR_SAMPLES == 0),
        "fdm_start_sample": int(fdm_start),
        "audio_leadin_samples": int(leadin_n),
        "fdm_gain_aud": float(fdm_gain_aud),
        "min_audio_cutoff_hz": float(la_proc.min_cutoff_seen),
        "min_audio_gain": float(la_proc.min_gain_seen),
        "stream_header": hdr.to_dict(),
        "encoder_truths": encoder_truths if collect_truths else [],
        "encoder_timeline": encoder_timeline if collect_timeline else [],
    }


def _iter_variable_fps_rgb_frames(
    np_mod: Any,
    ffmpeg: str,
    clip_path: str,
    width: int,
    height: int,
    base_fps: float,
    sr: int,
    vclock: Dict[str, Any],
    *,
    src_pull_fps: float = 24.0,
    max_duration_sec: Optional[float] = None,
) -> Iterator[Any]:
    """Pull RGB frames matched 1:1 to live cumulative variable-FPS tape time in O(1) RAM."""
    src_iter = _iter_ffmpeg_rgb_frames(
        np_mod, ffmpeg, clip_path, width, height, src_pull_fps, max_duration_sec=max_duration_sec
    )
    try:
        cur_fr = next(src_iter)
    except StopIteration:
        return
    cur_idx = 0
    dt_src = 1.0 / float(max(1.0, src_pull_fps))
    prev_t = -1.0
    fi = 0
    while True:
        fields_out = int(vclock.get("video_fields", vclock.get("fields", 0)))
        init_fps = float(vclock.get("init_fps", base_fps))
        emitted_samps = int(vclock.get("emitted_samples", 0))
        eff_fps = max(float(base_fps), float(vclock.get("eff_fps", base_fps)))
        if fields_out == 0:
            tgt_t = float(fi) / float(max(0.25, init_fps))
        else:
            lead = max(0, fi - fields_out)
            tgt_t = (float(emitted_samps) / float(sr)) + (float(lead) / eff_fps)
        if prev_t >= 0.0:
            tgt_t = max(prev_t + 0.012, tgt_t)
        prev_t = tgt_t

        want_idx = int(round(tgt_t / dt_src))
        eof_hit = False
        while cur_idx < want_idx:
            try:
                cur_fr = next(src_iter)
                cur_idx += 1
            except StopIteration:
                eof_hit = True
                break
        if eof_hit:
            break
        yield cur_fr
        fi += 1


def _iter_ffmpeg_rgb_frames(
    np_mod: Any,
    ffmpeg: str,
    clip_path: str,
    width: int,
    height: int,
    fps: float,
    *,
    max_duration_sec: Optional[float] = None,
) -> Iterator[Any]:
    """Yield `(height, width, 3)` uint8 frames one by one from FFmpeg stdout in O(1) RAM."""
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-i", clip_path]
    if max_duration_sec is not None and float(max_duration_sec) > 0.0:
        cmd.extend(["-t", f"{max(0.25, float(max_duration_sec)):.2f}"])
    cmd.extend([
        "-vf",
        f"scale={int(width)}:{int(height)}:flags=area,fps={float(fps):.5f}",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ])
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=131072)
    frame_bytes = int(width) * int(height) * 3
    try:
        assert proc.stdout is not None
        while True:
            buf = bytearray()
            while len(buf) < frame_bytes:
                chunk = proc.stdout.read(frame_bytes - len(buf))
                if not chunk:
                    break
                buf.extend(chunk)
            if len(buf) < frame_bytes:
                break
            yield np_mod.frombuffer(buf, dtype=np_mod.uint8).reshape((int(height), int(width), 3)).copy()
    finally:
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=5.0)
        except Exception:
            proc.kill()
            proc.wait()


def _iter_streaming_audio_pipe(
    np_mod: Any,
    ffmpeg: str,
    clip_path: str,
    sr: int,
    *,
    max_duration_sec: Optional[float] = None,
) -> Iterator[Any]:
    """Yield mono float64 audio chunks from `_StreamingAudioPipe` and always close cleanly."""
    pipe = _StreamingAudioPipe(
        np_mod,
        ffmpeg,
        clip_path,
        sr=sr,
        max_duration_sec=max_duration_sec,
    )
    try:
        if not pipe.probe_has_audio():
            return
        while True:
            blk = pipe.read_chunk(16384)
            if len(blk) == 0:
                break
            yield blk
    finally:
        pipe.close()


def encode_movie_v2_wav(
    clip_path: str,
    out_wav_path: str,
    profile_or_tier: Union[str, TapeProfile] = "type_i",
    *,
    weave_pattern: Optional[int] = None,
    transport_mode: Union[int, str, MovieV2TransportSpec] = TRANSPORT_MONO_BASE,
    worn_deck: Optional[bool] = None,
    hook_logger: Optional[EventHookEmitter] = None,
    scene: str = "",
    run_tag: str = "",
    max_duration_sec: Optional[float] = None,
    collect_truths: bool = False,
    collect_timeline: bool = False,
    progress_cb: Optional[Callable[[int], None]] = None,
    media_time_cb: Optional[Callable[[int, float], None]] = None,
    mode_swap_plan: Optional[Dict[int, int]] = None,
    director: Optional[Any] = None,
    pause_samples: int = MODESWAP_PAUSE_SAMPLES_DEFAULT,
) -> Dict[str, Any]:
    """Stream-encode any FFmpeg-readable clip into an NBSC+ Movie Mode v2 FDM WAV."""
    np_m, _, _ = _load_nbsc_dsp_backends()
    if isinstance(profile_or_tier, TapeProfile):
        profile = profile_or_tier
        eff_worn = bool(worn_deck) if worn_deck is not None else False
    else:
        key_raw = str(profile_or_tier or "type_i").strip()
        profile = get_tape_profile(key_raw)
        eff_worn = bool(worn_deck) if worn_deck is not None else (key_raw.lower() == "worn_portable")

    ff = shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg is required for encode_movie_v2_wav")

    c = profile.codec_cfg
    tspec, auto_dir = resolve_auto_transport(transport_mode)
    pass1_iter = _iter_streaming_audio_pipe(np_m, ff, clip_path, c.sr, max_duration_sec=max_duration_sec)
    pass2_iter = _iter_streaming_audio_pipe(np_m, ff, clip_path, c.sr, max_duration_sec=max_duration_sec)
    if tspec.variable_length or auto_dir or bool(mode_swap_plan) or (director is not None):
        init_fps = (
            float(c.sr) / float(max(1, stereo_slot_samples(tspec.mode_id, c, c.lines_per_field)))
            if tspec.channels == 2
            else float(c.fps)
        )
        vclock: Dict[str, Any] = {
            "emitted_samples": 0,
            "fields": 0,
            "video_fields": 0,
            "init_fps": init_fps,
            "eff_fps": init_fps,
        }
        rgb_iter = _iter_variable_fps_rgb_frames(
            np_m,
            ff,
            clip_path,
            c.disp_w,
            c.height,
            c.fps,
            c.sr,
            vclock,
            src_pull_fps=(30.0 if tspec.channels == 2 else 24.0),
            max_duration_sec=max_duration_sec,
        )
    else:
        vclock = None
        rgb_iter = _iter_ffmpeg_rgb_frames(
            np_m, ff, clip_path, c.disp_w, c.height, c.fps, max_duration_sec=max_duration_sec
        )
    return encode_movie_v2_stream(
        rgb_iter,
        pass1_iter,
        pass2_iter,
        out_wav_path,
        profile,
        weave_pattern=weave_pattern,
        transport_mode=transport_mode,
        worn_deck=eff_worn,
        hook_logger=hook_logger,
        scene=scene,
        run_tag=run_tag,
        collect_truths=collect_truths,
        collect_timeline=collect_timeline,
        progress_cb=progress_cb,
        media_time_cb=media_time_cb,
        _vclock=vclock,
        mode_swap_plan=mode_swap_plan,
        director=director,
        pause_samples=pause_samples,
    )


NATIVE_BUDGET_MS: float = 201.0
PI_HEADROOM_BUDGET_MS: float = 111.0


@dataclass
class AutoThrottleConfig:
    """Budget & priority-shedding configuration for real-time / Pi-class Movie v2 decoding."""

    budget_ms: float = PI_HEADROOM_BUDGET_MS
    warn_frac: float = 0.72
    high_frac: float = 0.85
    crit_frac: float = 0.95
    hysteresis_frames: int = 2
    recovery_ratio: float = 0.80
    simulated_slowdown_factor: float = 1.0


@dataclass
class ThrottleDecision:
    """Per-frame shedding flags and telemetry drop names."""

    level: int
    load_frac: float
    effective_ms: float
    enable_sharpening: bool
    dering_n_taps: int
    enable_refinement: bool
    intentional_drops: Tuple[str, ...] = field(default_factory=tuple)


class AutoThrottleController:
    """Progressive priority pass-shedder (`sharpening -> dering_taps -> refinement`)."""

    def __init__(self, cfg: Optional[AutoThrottleConfig] = None) -> None:
        self.cfg = cfg if cfg is not None else AutoThrottleConfig()
        self.level: int = 0
        self._ewma_frac: float = 0.0
        self._cool_streak: int = 0
        self.history: List[Dict[str, Any]] = []
        self.peak_level: int = 0
        self.shed_events_by_type: Dict[str, int] = {
            "sharpening": 0,
            "dering_taps": 0,
            "refinement": 0,
        }

    def current_decision(
        self, effective_ms: float = 0.0, load_frac: float = 0.0
    ) -> ThrottleDecision:
        drops: List[str] = []
        if self.level >= 1:
            drops.append("sharpening")
        if self.level >= 2:
            drops.append("dering_taps")
        if self.level >= 3:
            drops.append("refinement")
        return ThrottleDecision(
            level=self.level,
            load_frac=round(float(load_frac), 4),
            effective_ms=round(float(effective_ms), 3),
            enable_sharpening=(self.level < 1),
            dering_n_taps=(3 if self.level >= 2 else 5),
            enable_refinement=(self.level < 3),
            intentional_drops=tuple(drops),
        )

    def observe_frame(self, raw_frame_ms: float) -> ThrottleDecision:
        """Update throttle state after finishing a frame and return decision for next."""
        c = self.cfg
        eff_ms = float(raw_frame_ms) * float(c.simulated_slowdown_factor)
        frac = eff_ms / max(float(c.budget_ms), 1e-6)
        if not self.history:
            self._ewma_frac = frac
        else:
            self._ewma_frac = 0.55 * self._ewma_frac + 0.45 * frac
        load = max(frac, self._ewma_frac)

        target_up = 0
        if load >= c.crit_frac:
            target_up = 3
        elif load >= c.high_frac:
            target_up = 2
        elif load >= c.warn_frac:
            target_up = 1

        if target_up > self.level:
            self.level = target_up
            self._cool_streak = 0
        elif self.level > 0:
            cur_thr = (
                c.crit_frac
                if self.level == 3
                else (c.high_frac if self.level == 2 else c.warn_frac)
            )
            if load < cur_thr * c.recovery_ratio:
                self._cool_streak += 1
                if self._cool_streak >= max(1, int(c.hysteresis_frames)):
                    self.level -= 1
                    self._cool_streak = 0
            else:
                self._cool_streak = 0

        self.peak_level = max(self.peak_level, self.level)
        dec = self.current_decision(effective_ms=eff_ms, load_frac=frac)
        for d in dec.intentional_drops:
            if d in self.shed_events_by_type:
                self.shed_events_by_type[d] += 1
        self.history.append({
            "raw_ms": round(float(raw_frame_ms), 3),
            "effective_ms": dec.effective_ms,
            "load_frac": dec.load_frac,
            "level": dec.level,
            "intentional_drops": list(dec.intentional_drops),
        })
        return dec


def apply_vertical_scanline_coring(
    np_mod: Any,
    y_plane: Any,
    thr: float = 0.045,
    thr_p4: float = 0.040,
    h_coh: float = 0.0,
) -> Any:
    """Suppress Period-4 and Period-2 scanline ripple while preserving 2D detail via optional horizontal coherence."""
    y = np_mod.asarray(y_plane, dtype=np_mod.float64)
    if y.shape[0] < 2:
        return np_mod.clip(y, 0.0, 1.0)
    use_coh = (float(h_coh) > 0.0) and (y.shape[0] >= 3) and (y.shape[1] >= 3)
    if use_coh:
        coh_scale = max(float(h_coh), 1e-6)

        def _coh_core(dv_arr: Any, t_val: float) -> Any:
            dv_h = dv_arr.copy()
            dv_h[:, 1:-1] = 0.25 * dv_arr[:, :-2] + 0.50 * dv_arr[:, 1:-1] + 0.25 * dv_arr[:, 2:]
            coh = np_mod.clip(1.0 - np_mod.abs(dv_arr - dv_h) / coh_scale, 0.0, 1.0)
            half_t = max(0.5 * t_val, 1e-6)
            t = np_mod.clip((t_val - np_mod.abs(dv_h)) / half_t, 0.0, 1.0) * coh
            return 0.5 * t * dv_h

        if y.shape[0] >= 5 and float(thr_p4) > 0.0:
            y_p4 = y.copy()
            y_p4[2:-2, :] = y[2:-2, :] - _coh_core(y[2:-2, :] - 0.5 * (y[:-4, :] + y[4:, :]), max(float(thr_p4), 1e-6))
            y = np_mod.clip(y_p4, 0.0, 1.0)
        out = y.copy()
        out[1:-1, :] = y[1:-1, :] - _coh_core(y[1:-1, :] - 0.5 * (y[:-2, :] + y[2:, :]), max(float(thr), 1e-6))
        return np_mod.clip(out, 0.0, 1.0)

    if y.shape[0] >= 5 and float(thr_p4) > 0.0:
        thr4 = max(float(thr_p4), 1e-6)
        half4 = max(0.5 * thr4, 1e-6)
        y_p4 = y.copy()
        y_avg2 = 0.5 * (y[:-4, :] + y[4:, :])
        dv2 = y[2:-2, :] - y_avg2
        t2 = np_mod.clip((thr4 - np_mod.abs(dv2)) / half4, 0.0, 1.0)
        y_p4[2:-2, :] = y[2:-2, :] - 0.5 * t2 * dv2
        for rb, rr in ((0, 2), (1, 3), (-2, -4), (-1, -3)):
            dvb = y[rb, :] - y[rr, :]
            tb = np_mod.clip((thr4 - np_mod.abs(dvb)) / half4, 0.0, 1.0)
            y_p4[rb, :] = y[rb, :] - 0.5 * tb * dvb
        y = np_mod.clip(y_p4, 0.0, 1.0)
    out = y.copy()
    thr_f = max(float(thr), 1e-6)
    half_thr = max(0.5 * thr_f, 1e-6)
    if y.shape[0] >= 3:
        y_avg = 0.5 * (y[:-2, :] + y[2:, :])
        dv = y[1:-1, :] - y_avg
        t = np_mod.clip((thr_f - np_mod.abs(dv)) / half_thr, 0.0, 1.0)
        out[1:-1, :] = y[1:-1, :] - 0.5 * t * dv
    dv0 = y[0, :] - y[1, :]
    t0 = np_mod.clip((thr_f - np_mod.abs(dv0)) / half_thr, 0.0, 1.0)
    out[0, :] = y[0, :] - 0.5 * t0 * dv0
    dv1 = y[-1, :] - y[-2, :]
    t1 = np_mod.clip((thr_f - np_mod.abs(dv1)) / half_thr, 0.0, 1.0)
    out[-1, :] = y[-1, :] - 0.5 * t1 * dv1
    return np_mod.clip(out, 0.0, 1.0)


def smooth_split8_center_seam(np_mod: Any, grid: Any, cw_half: int) -> Any:
    """Feather the `cw_half - 1 | cw_half` split-half boundary against seam steps or 1-column edge droop."""
    h, w = grid.shape
    if cw_half < 3 or w < cw_half + 2 or h <= 0:
        return grid
    out = grid.copy()
    l1 = grid[:, cw_half - 2]
    lc = grid[:, cw_half - 1]
    rc = grid[:, cw_half]
    r1 = grid[:, cw_half + 1]
    jump = np_mod.abs(rc - lc)
    nb_grad = np_mod.maximum(np_mod.abs(lc - l1), np_mod.abs(rc - r1))
    mid_nb = 0.5 * (l1 + rc)
    droop_lc = (np_mod.abs(lc - mid_nb) > 0.004) & ((lc - l1) * (lc - rc) > 0.0) & (np_mod.abs(l1 - rc) < 0.025)
    need = (jump > np_mod.maximum(0.008, 1.5 * nb_grad)) | droop_lc
    if np_mod.any(need):
        out[:, cw_half - 1] = np_mod.where(droop_lc, mid_nb, np_mod.where(need, 0.25 * l1 + 0.50 * lc + 0.25 * rc, lc))
        out[:, cw_half] = np_mod.where(droop_lc, rc, np_mod.where(need, 0.25 * lc + 0.50 * rc + 0.25 * r1, rc))
    return out


def restore_baseband_mtf_numpy(
    np_mod: Any,
    sp_ndimage: Any,
    y_plane: Any,
    *,
    sigma: float = 1.6,
    h_gain: float = 1.2,
    v_gain: float = 0.70,
    noise_thr: float = 0.0005,
) -> Any:
    """Noise-gated 2D baseband MTF boost recovering dark facial & edge detail without magnifying flat tape hiss."""
    y = np_mod.nan_to_num(np_mod.asarray(y_plane, dtype=np_mod.float64), nan=0.0, posinf=1.0, neginf=0.0)
    if sp_ndimage is None or y.shape[0] < 4 or y.shape[1] < 4 or (h_gain <= 0.0 and v_gain <= 0.0):
        return np_mod.clip(y, 0.0, 1.0)
    yb_h = sp_ndimage.gaussian_filter(y, sigma=(0.0, float(sigma)), mode="nearest")
    yb_v = sp_ndimage.gaussian_filter(y, sigma=(float(sigma), 0.0), mode="nearest")
    dh = y - yb_h
    dv = y - yb_v
    loc_var = sp_ndimage.gaussian_filter(dh * dh, sigma=1.2, mode="nearest")
    act = np_mod.clip((np_mod.sqrt(np_mod.maximum(loc_var, 0.0)) - float(noise_thr)) / max(float(noise_thr) * 2.0, 1e-6), 0.0, 1.0)
    v_gate = np_mod.clip(np_mod.abs(dh) / 0.0025, 0.0, 1.0)
    return np_mod.clip(y + act * (float(h_gain) * dh + float(v_gain) * v_gate * dv), 0.0, 1.0)


def equalize_and_core_frozen_cb_hr(
    np_mod: Any,
    y_cb_hr: Any,
    y_base_hr: Any,
    warm_static: Any,
    mv_bool: Any,
    grid_rows: int,
    grid_cols: int,
    *,
    max_phase_delta: float = 0.04,
    dh_thr: float = 0.035,
) -> Any:
    """Equalize even/odd column gain offsets on frozen tiles and core subtle horizontal mesh."""
    y_clean = np_mod.asarray(y_cb_hr, dtype=np_mod.float64).copy()
    y_base = np_mod.asarray(y_base_hr, dtype=np_mod.float64)
    H, W = y_clean.shape
    mv_arr = np_mod.asarray(mv_bool, dtype=bool).reshape((int(grid_rows), int(grid_cols)))
    ws_arr = np_mod.asarray(warm_static, dtype=bool)
    for ty in range(int(grid_rows)):
        r0 = (ty * H) // int(grid_rows)
        r1 = max(r0 + 1, ((ty + 1) * H) // int(grid_rows))
        for tx in range(int(grid_cols)):
            if bool(mv_arr[ty, tx]):
                continue
            x0 = (tx * W) // int(grid_cols)
            x1 = max(x0 + 1, ((tx + 1) * W) // int(grid_cols))
            if not np_mod.any(ws_arr[r0:r1, x0:x1]):
                continue
            even = y_clean[r0:r1, x0:x1:2]
            odd = y_clean[r0:r1, x0 + 1 : x1 : 2]
            min_w = min(even.shape[1], odd.shape[1])
            if min_w > 0:
                e_sub = even[:, :min_w]
                o_sub = odd[:, :min_w]
                pair_diff = e_sub - o_sub
                calm_mask = np_mod.abs(pair_diff) < 0.06
                if np_mod.any(calm_mask):
                    delta = float(
                        np_mod.clip(
                            np_mod.mean(pair_diff[calm_mask]),
                            -float(max_phase_delta),
                            float(max_phase_delta),
                        )
                    )
                    e_sub -= 0.5 * delta
                    o_sub += 0.5 * delta

    if W >= 2:
        dh = y_clean[:, 0 : W - 1 : 2] - y_clean[:, 1:W:2]
        thr_f = max(float(dh_thr), 1e-6)
        half_thr = max(0.5 * thr_f, 1e-6)
        t_h = np_mod.clip((thr_f - np_mod.abs(dh)) / half_thr, 0.0, 1.0)
        t_h_full = np_mod.repeat(t_h, 2, axis=1)
        if t_h_full.shape[1] < W:
            pad_c = np_mod.zeros((H, W - t_h_full.shape[1]), dtype=np_mod.float64)
            t_h_full = np_mod.concatenate([t_h_full, pad_c], axis=1)
        t_h_full = t_h_full[:, :W]
        y_clean = (1.0 - t_h_full) * y_clean + t_h_full * y_base
    return np_mod.clip(y_clean, 0.0, 1.0)


class NBSCMovieV2StreamDecoder:
    """O(1)-RAM streaming NBSC+ Movie Mode v2 decoder with hold-and-relock resilience.

    Combines chunked overlap-save Wiener EQ, rolling local V-Sync / H-Sync TBC tracking,
    hold-and-relock dropout/splice survival, priority pass-shedding, and Downvolted CRT
    `480x360` reconstruction while keeping demodulated audio locked to Field 0 V-Sync.
    """

    def __init__(
        self,
        header: NBSCStreamHeader,
        speed_init: float = 1.0,
        start_abs: int = 0,
        sample_rate: int = SAMPLE_RATE,
        *,
        enable_crt: bool = True,
        enable_chroma_coring: bool = True,
        early_exit: bool = True,
        throttle_cfg: Optional[AutoThrottleConfig] = None,
        telemetry: Optional[TelemetryEngine] = None,
        scene: str = "",
        run_tag: str = "",
        clean_refs_160: Optional[Sequence[Any]] = None,
        throttle_matched_refs_160: Optional[Sequence[Any]] = None,
        speed_comp_factor: float = 1.0,
        allow_continuous_freewheel: bool = False,
    ) -> None:
        self._np, _, self._sp_ndimage = _load_nbsc_dsp_backends()
        np = self._np

        self.header = header
        base_prof = get_tape_profile_by_id(header.movie_v2_profile_id)
        g_cols, g_rows = header.movie_v2_grid_dims
        self.profile = profile_with_grid(base_prof, g_cols, g_rows)
        self.cfg = self.profile.codec_cfg
        self.weave_pattern = int(header.movie_v2_weave_pattern) & 0x03
        self.transport_spec = get_transport_spec(header.movie_v2_transport_mode or TRANSPORT_MONO_BASE)
        self._is_varlen: bool = bool(self.transport_spec.variable_length)
        self._extra_hdr_bytes: int = int(self.transport_spec.extra_hdr_bytes)
        self._hdr_samples_eff: int = int(
            self.cfg.hdr_samples + (8 * self._extra_hdr_bytes * self.cfg.hdr_spb)
        )
        self._full_field_samples: int = int(
            self.cfg.vs_samples
            + self._hdr_samples_eff
            + self.cfg.lines_per_field * self.cfg.nom_line
            + self.cfg.hs
        )
        self._min_tx_lines: int = max(
            8,
            min(
                len(compute_tx_row_list(self.cfg.height, self.cfg.grid_rows, f_p, 2, 1 << ty))
                for ty in range(self.cfg.grid_rows)
                for f_p in (0, 1)
            ),
        )
        self._min_field_samples: int = int(
            self.cfg.vs_samples
            + self._hdr_samples_eff
            + self._min_tx_lines * self.cfg.nom_line
            + self.cfg.hs
        )
        self._expected_field_samples: float = float(
            self._full_field_samples if self._is_varlen else self.cfg.field_samples
        )
        self._last_hdr_ok: bool = True
        self._perm_cache: Dict[int, List[int]] = {
            self.cfg.lines_per_field: build_interleave_perm(
                self.cfg.lines_per_field, self.cfg.interleave_stride
            )
        }
        self._tx_rows_total: int = 0
        self.sr = int(sample_rate or self.cfg.sr)
        self.speed_init = max(0.75, min(1.30, float(speed_init or 1.0)))
        self.speed_ratio = self.speed_init
        self._start_abs = max(0, int(start_abs))
        self._enable_crt = bool(enable_crt)
        self._enable_chroma_coring = bool(enable_chroma_coring)
        self._early_exit = bool(early_exit)
        self.allow_continuous_freewheel: bool = bool(allow_continuous_freewheel)

        self.telemetry = telemetry
        self._scene = str(scene)
        self._run_tag = str(run_tag)
        self._clean_refs_160 = list(clean_refs_160) if clean_refs_160 else None
        self._throttle_matched_refs_160 = (
            list(throttle_matched_refs_160) if throttle_matched_refs_160 else None
        )
        self._speed_comp_factor = float(speed_comp_factor or 1.0)

        self.throttle = AutoThrottleController(throttle_cfg) if throttle_cfg is not None else None
        self._dec_decision = (
            self.throttle.current_decision()
            if self.throttle is not None
            else ThrottleDecision(
                level=0,
                load_frac=0.0,
                effective_ms=0.0,
                enable_sharpening=True,
                dering_n_taps=5,
                enable_refinement=True,
                intentional_drops=(),
            )
        )
        self.crt = DownvoltedCRTReconstructor(self.profile.crt_cfg)

        from .nbsc_live import _MovieFDMDemodStream

        c = self.cfg
        self._fdm_demod = _MovieFDMDemodStream(
            pilot_hz=c.pilot_hz,
            audio_lp_hz=c.audio_lp_hz,
            speed_hint=self.speed_init,
            sr=self.sr,
            np_mod=np,
        )
        self._eq_cache: Dict[int, Any] = {}
        self._vid_ols = _OverlapSaveBlockFilter(
            np,
            self._wiener_eq_block,
            core_size=8192,
            halo_size=2048,
        )

        self._rx_buf = np.empty(0, dtype=np.float64)
        self._rx_origin: int = 0
        self._aud_buf = np.empty(0, dtype=np.float64)
        self._aud_origin: int = 0
        self._aud_pos: float = 0.0
        self._eof: bool = False

        # V-Sync & H-Sync parameters
        self._vs_len_s = max(32, int(round(float(c.vs_samples) / self.speed_init)))
        self._kern_vs = np.ones(self._vs_len_s, dtype=np.float64) / float(self._vs_len_s)
        self._est_period = float(self._expected_field_samples) / self.speed_init
        self._need_payload = int(
            0.88 * float(self._min_field_samples if self._is_varlen else c.field_samples) / self.speed_init
        )
        self._hs_eff = max(6, int(round(float(c.hs) / self.speed_init)))
        self._sync_p = np.concatenate([
            np.full(self._hs_eff // 2, -0.92, dtype=np.float64),
            np.full(self._hs_eff - (self._hs_eff // 2), +0.92, dtype=np.float64),
        ])

        self._locked_initial: bool = False
        self._cur_c: int = self._start_abs
        self._v0_abs: int = self._start_abs
        self._expected_fi: int = 0
        self._missed_fields: int = 0
        self._relock_pending: bool = False
        self._consec_hdr_fail: int = 0
        self._need_relock_parity: bool = False

        # Precomputed geometry tables
        self._perm = build_interleave_perm(c.lines_per_field, c.interleave_stride)
        self._line_off_np = np.arange(c.nom_line, dtype=np.float64)
        self._yx_dec_src = np.linspace(0.0, float(c.tx_w - 1), c.act_y)
        self._yx_dec_dst = np.arange(c.tx_w, dtype=np.float64)
        self._cx_dec_src = np.linspace(0.0, float(c.cw_half - 1), max(2, (c.act_c - 1) if c.act_c >= 6 else c.act_c))
        self._cx_dec_dst = np.arange(c.cw_half, dtype=np.float64)
        self._c_xp = np.arange(2 * c.cw_half, dtype=np.float64)
        self._c_xi = np.linspace(0.0, float(2 * c.cw_half - 1), c.disp_w)
        self._r_grid_map = np.minimum(
            c.grid_rows - 1, (np.arange(c.height, dtype=np.int64) * c.grid_rows) // c.height
        )
        self._c_grid_map = np.minimum(
            c.grid_cols - 1, (np.arange(c.disp_w, dtype=np.int64) * c.grid_cols) // c.disp_w
        )
        self._c_grid_tx_map = np.minimum(
            c.grid_cols - 1, (np.arange(c.tx_w, dtype=np.int64) * c.grid_cols) // c.tx_w
        )

        # Compositor & TBC state
        self._Y_base_tx = np.zeros((c.height, c.tx_w), dtype=np.float64)
        self._Y_cb_hr = np.zeros((c.height, c.disp_w), dtype=np.float64)
        self._cb_age = np.full((c.height, c.disp_w), 99, dtype=np.int32)
        self._row_has_data = np.zeros(c.height, dtype=bool)
        self._row_cb_mask = np.zeros((c.height, c.grid_cols), dtype=np.uint8)
        self._cached_valid_row = np.zeros(c.height, dtype=bool)
        self._row_fresh_age = np.full(c.height, 99, dtype=np.int32)
        self._Cb_16 = np.full((c.height, 2 * c.cw_half), 0.5, dtype=np.float64)
        self._Cr_16 = np.full((c.height, 2 * c.cw_half), 0.5, dtype=np.float64)
        self._chroma_valid = np.zeros((c.height, 4), dtype=bool)

        self._last_bitmap = [1] * (c.grid_rows * c.grid_cols)
        self._last_weave_flag: int = 0
        self._span_hist: List[float] = []
        self._span_hist_pos: List[float] = []
        self._span_hist_neg: List[float] = []
        self._ewma_dc: List[Optional[float]] = [None, None]
        self._ewma_step_taps: Optional[Tuple[float, ...]] = None
        self._est_stride = float(c.nom_line) / self.speed_init

        self._last_rgb_160: Optional[Any] = None
        self._last_rgb_480: Optional[Any] = None

        # Telemetry & runtime metrics
        self.frames_decoded: int = 0
        self.dropouts_concealed: int = 0
        self.loss_of_lock_fields: int = 0
        self.crc_checks: int = 0
        self.crc_passes: int = 0
        self.mode_counts: Dict[int, int] = {0: 0, 1: 0, 2: 0, 3: 0}
        self._scanlines_total: int = 0
        self._scanlines_skipped: int = 0
        self._crt_tiles_total: int = 0
        self._crt_tiles_skipped: int = 0
        self._decode_ms_sum: float = 0.0
        self._crt_ms_sum: float = 0.0
        self._total_ms_sum: float = 0.0
        self._aud_out_frac_err: float = 0.0
        self._mode_swaps: List[Dict[str, Any]] = []
        self._mode_frame_counts: Dict[int, int] = {}

    def _apply_modeswap_state(self, next_mode: int, swap_slot_samps: int) -> None:
        new_spec = get_transport_spec(int(next_mode))
        self.transport_spec = new_spec
        self._is_varlen = bool(new_spec.variable_length)
        self._extra_hdr_bytes = int(new_spec.extra_hdr_bytes)
        self._hdr_samples_eff = int(self.cfg.hdr_samples + (8 * self._extra_hdr_bytes * self.cfg.hdr_spb))
        self._full_field_samples = int(
            self.cfg.vs_samples + self._hdr_samples_eff + self.cfg.lines_per_field * self.cfg.nom_line + self.cfg.hs
        )
        self._min_field_samples = int(
            self.cfg.vs_samples + self._hdr_samples_eff + self._min_tx_lines * self.cfg.nom_line + self.cfg.hs
        )
        self._expected_field_samples = float(swap_slot_samps)
        self._est_period = float(swap_slot_samps) / max(0.75, min(1.30, float(self.speed_ratio)))
        self._need_payload = int(
            0.88 * float(self._min_field_samples if self._is_varlen else self.cfg.field_samples) / self.speed_init
        )
        self._last_hdr_ok = True
        self._need_relock_parity = True

    def _wiener_eq_block(self, ext: Any) -> Any:
        np = self._np
        n = len(ext)
        if n < 16:
            return ext.copy()
        w_eq = self._eq_cache.get(n)
        if w_eq is None:
            c = self.cfg
            fr = np.fft.rfftfreq(n, d=1.0 / float(self.sr))
            f_eff = fr / max(0.85, min(1.15, self.speed_init))
            vbb_hi = max(1000.0, float(c.vbb_hi_hz))
            # Gentle +1.0 dB DC-normalized Gaussian bell (compensates rolled-off Ferric HF)
            # paired with a smooth Gaussian stopband above 1.02*vbb_hi (prevents 11 kHz Gibbs ringing & +/- porch bias)
            u = np.maximum(0.0, f_eff - 1.02 * vbb_hi) / max(0.22 * vbb_hi, 1.0)
            lp = np.exp(-0.5 * (u * u))
            b_peak = 0.12
            bell = np.exp(-0.5 * ((f_eff - 0.72 * vbb_hi) / max(0.28 * vbb_hi, 1.0)) ** 2)
            bell_dc = math.exp(-0.5 * ((0.0 - 0.72) / 0.28) ** 2)
            w_eq = ((1.0 + b_peak * bell) / (1.0 + b_peak * bell_dc)) * lp
            self._eq_cache[n] = w_eq
        return np.fft.irfft(np.fft.rfft(ext) * w_eq, n=n)

    @property
    def signal_lost(self) -> bool:
        """Only declare hard signal loss after ~45 consecutive unrecoverable dead fields (unless freewheel enabled)."""
        if self.allow_continuous_freewheel:
            return False
        return bool(self._missed_fields >= 45)

    @property
    def has_sync_lock(self) -> bool:
        """True while the decoder holds initial lock and is actively tracking live sync."""
        return bool(self._locked_initial and self._missed_fields == 0)

    def set_allow_continuous_freewheel(self, enabled: bool) -> None:
        """Toggle continuous sync-hunting / freewheel tolerance in-place without clearing state."""
        self.allow_continuous_freewheel = bool(enabled)

    def set_crt_enabled(self, enabled: bool) -> None:
        """Toggle live CRT `480x360` vs raw `160x120` output."""
        self._enable_crt = bool(enabled)

    def _local_vsync_metrics(
        self, g_lo: int, g_hi: int, field_indices: Sequence[int]
    ) -> Optional[Tuple[int, Dict[int, Tuple[Any, Any]]]]:
        np = self._np
        rx_end = self._rx_origin + len(self._rx_buf)
        s0 = max(self._rx_origin, int(g_lo))
        s1 = min(rx_end, int(g_hi))
        if s1 - s0 < 8:
            return None
        pad = self._vs_len_s
        w0 = max(self._rx_origin, s0 - pad)
        w1 = min(rx_end, s1 + pad)
        seg = self._rx_buf[w0 - self._rx_origin : w1 - self._rx_origin]
        rms_seg = np.maximum(
            0.004, np.sqrt(np.maximum(1e-5, np.convolve(seg * seg, self._kern_vs, mode="same")))
        )
        t_win = np.arange(len(seg), dtype=np.float64) / float(self.sr)
        sl = slice(s0 - w0, s1 - w0)
        res: Dict[int, Tuple[Any, Any]] = {}
        for fi in field_indices:
            f_hz = MOVIE_V2_FIELD_SYNC_HZ[int(fi) % len(MOVIE_V2_FIELD_SYNC_HZ)]
            mix = seg * np.exp(-1j * 2.0 * math.pi * (float(f_hz) * self.speed_init) * t_win)
            env = np.abs(np.convolve(mix, self._kern_vs, mode="same"))
            score = env / rms_seg
            res[int(fi)] = (score[sl], env[sl])
        return s0, res

    def _get_perm(self, n_tx: int) -> List[int]:
        p = self._perm_cache.get(n_tx)
        if p is None:
            p = build_interleave_perm(n_tx, safe_interleave_stride(n_tx, self.cfg.interleave_stride))
            self._perm_cache[n_tx] = p
        return p

    def _slice_frame_audio_pcm(self, n_out_samples: Optional[int] = None) -> bytes:
        """Slice & speed-correct exact PCM16 audio locked to video cursor."""
        np = self._np
        c = self.cfg
        n_out = max(1, int(n_out_samples if n_out_samples is not None else c.field_samples))
        if self._is_varlen:
            eff_spd = max(0.75, min(1.30, float(self.speed_ratio)))
        else:
            eff_spd = max(0.75, min(1.30, float(c.field_samples) / max(1.0, self._est_period)))
        step_in = float(n_out) / eff_spd
        aud_end = self._aud_origin + len(self._aud_buf)
        avail = float(aud_end) - self._aud_pos
        if len(self._aud_buf) >= 2 and avail >= 2.0:
            src_pos = self._aud_pos + np.arange(n_out, dtype=np.float64) / eff_spd
            max_rel = float(max(0, len(self._aud_buf) - 1))
            rel = np.clip(src_pos - float(self._aud_origin), 0.0, max_rel)
            xp = np.arange(len(self._aud_buf), dtype=np.float64)
            aud_seg = np.interp(rel, xp, self._aud_buf)
            over = src_pos > float(aud_end - 1)
            if np.any(over):
                aud_seg = np.where(over, 0.0, aud_seg)
            pcm = np.clip(np.round(aud_seg * 32767.0), -32767, 32767).astype("<i2").tobytes()
        else:
            pcm = b"\x00\x00" * n_out
        self._aud_pos += step_in
        keep_a = max(self._aud_origin, int(self._aud_pos) - 2048)
        del_a = keep_a - self._aud_origin
        if del_a >= 4096 and del_a <= len(self._aud_buf):
            self._aud_buf = self._aud_buf[del_a:].copy()
            self._aud_origin = keep_a
        return pcm

    def _trim_rx_history(self, consumed_vs_c: int) -> None:
        keep_g = max(
            self._rx_origin,
            min(self._cur_c - int(0.65 * self._est_period), int(consumed_vs_c) - int(0.30 * self._est_period)),
        )
        del_n = keep_g - self._rx_origin
        if del_n >= 4096 and del_n <= len(self._rx_buf):
            self._rx_buf = self._rx_buf[del_n:].copy()
            self._rx_origin = keep_g

    def _emit_held_field(self, vs_c: int, fi: int, hdr_ok: bool) -> NBSCVideoFrame:
        np = self._np
        c = self.cfg
        self._missed_fields += 1
        self.loss_of_lock_fields += 1
        self.dropouts_concealed += c.lines_per_field
        self._row_fresh_age.fill(99)

        if self._last_rgb_160 is not None:
            rgb_160 = self._last_rgb_160
        else:
            rgb_160 = np.zeros((c.height, c.disp_w, 3), dtype=np.uint8)
        if self._enable_crt:
            if self._last_rgb_480 is not None:
                rgb_out = self._last_rgb_480
            else:
                rgb_out = np.zeros((self.crt.out_h, self.crt.out_w, 3), dtype=np.uint8)
        else:
            rgb_out = rgb_160

        out_h, out_w = rgb_out.shape[:2]
        field_rows = tuple(range(fi, c.height, c.interlace))
        f_idx = self.frames_decoded
        self.frames_decoded += 1
        cur_mid = int(self.transport_spec.mode_id)
        self._mode_frame_counts[cur_mid] = self._mode_frame_counts.get(cur_mid, 0) + 1
        self.mode_counts[0] = self.mode_counts.get(0, 0) + 1

        if self.telemetry is not None:
            ref_i = self._clean_refs_160[min(f_idx, len(self._clean_refs_160) - 1)] if self._clean_refs_160 else None
            tref_i = (
                self._throttle_matched_refs_160[min(f_idx, len(self._throttle_matched_refs_160) - 1)]
                if self._throttle_matched_refs_160
                else None
            )
            dec_st = DecoderFrameState(
                frame_idx=int(f_idx),
                field_idx=int(fi),
                f_start_abs=int(max(0, vs_c - self._vs_len_s // 2)),
                f_end_abs=int(max(0, vs_c - self._vs_len_s // 2 + int(round(self._est_period)))),
                rows_transmitted=field_rows,
                dropped_rows_concealed=field_rows,
                header_crc_ok=bool(hdr_ok),
                decoded_grid_mode=0,
                intentional_drops=tuple(self._dec_decision.intentional_drops),
            )
            self.telemetry.record_decoder_frame(
                self._scene,
                self._run_tag,
                dec_st,
                frame_rgb=rgb_160,
                clean_ref_rgb=ref_i,
                throttle_matched_ref_rgb=tref_i,
                speed_comp_factor=self._speed_comp_factor,
            )

        n_exp = int(round(self._expected_field_samples)) if self._is_varlen else int(c.field_samples)
        if self._is_varlen:
            self._last_hdr_ok = False
        pcm = self._slice_frame_audio_pcm(n_out_samples=n_exp)
        eff_fps = (float(self.sr) / float(max(1, n_exp))) if self._is_varlen else float(c.fps)
        meta = {
            "frame_idx": int(f_idx),
            "field_idx": int(fi),
            "profile_id": int(self.profile.profile_id),
            "weave_pattern": int(self.weave_pattern),
            "weave_flag": int(self._last_weave_flag),
            "frame_mode": 0,
            "scene_cut": False,
            "header_crc_ok": bool(hdr_ok),
            "loss_of_lock": True,
            "dropped_rows": field_rows,
            "grid_cols": int(c.grid_cols),
            "grid_rows": int(c.grid_rows),
            "n_tiles": int(c.n_tiles),
            "bitmap": tuple(int(b) for b in self._last_bitmap),
            "bitmap_48": tuple(int(b) for b in self._last_bitmap),
            "decode_ms": 0.0,
            "crt_ms": 0.0,
            "total_ms": 0.0,
            "throttle_level": int(self._dec_decision.level),
            "intentional_drops": tuple(self._dec_decision.intentional_drops),
            "crt_tiles_skipped": 0,
            "interlace_step": int(c.interlace),
            "band_tx_mask": (1 << c.grid_rows) - 1,
            "tx_lines_count": int(len(field_rows)),
            "field_samples_actual": int(n_exp),
            "sample_rate": int(self.sr),
            "transport_mode": int(self.transport_spec.mode_id),
            "variable_fps": bool(self._is_varlen),
        }
        self._cur_c = int(vs_c)
        self._expected_fi = (fi + 1) % max(1, c.interlace)
        self._trim_rx_history(vs_c)
        return NBSCVideoFrame(
            rgb_bytes=rgb_out.tobytes(),
            width=int(out_w),
            height=int(out_h),
            frame_index=int(f_idx),
            field_index=int(fi),
            fps=float(eff_fps),
            speed_ratio=float(self.speed_ratio),
            dropouts_concealed=int(c.lines_per_field),
            decode_ms=0.0,
            capture_ts=time.monotonic(),
            vitc_recovered=False,
            audio_pcm_48k=pcm,
            weave_pattern=int(self.weave_pattern),
            weave_flag=int(self._last_weave_flag),
            movie_v2_meta=meta,
        )

    def _decode_one_field(self, vs_c: int, fi: int, *, relock_cut: bool) -> Optional[NBSCVideoFrame]:
        np = self._np
        c = self.cfg
        rx_end = self._rx_origin + len(self._rx_buf)
        t_f0 = time.perf_counter()

        # Local H-Sync correlation slice around predicted field
        max_field_s = self._full_field_samples if self._is_varlen else c.field_samples
        exp_field_s = self._expected_field_samples if self._is_varlen else float(c.field_samples)
        cur_spd = max(0.75, min(1.30, float(self.speed_ratio if self._is_varlen else self.speed_init)))
        f_lo = max(self._rx_origin, int(vs_c) - int(0.08 * exp_field_s / cur_spd))
        f_hi = min(rx_end, int(vs_c) + int(1.18 * float(max_field_s) / cur_spd))
        if f_hi - f_lo < c.nom_line:
            return self._emit_held_field(vs_c, fi, hdr_ok=False)

        field_seg = self._rx_buf[f_lo - self._rx_origin : f_hi - self._rx_origin]
        corr_h = np.correlate(field_seg, self._sync_p, mode="same")
        n_f = len(field_seg)

        self._ewma_dc[0] = None
        self._ewma_dc[1] = None
        nom_str = float(c.nom_line) / self.speed_init
        self._est_stride = max(0.88 * nom_str, min(1.12 * nom_str, self._est_stride))

        l0_est = int(round((vs_c - f_lo) + (c.vs_samples // 2 + self._hdr_samples_eff + c.hs // 2) / self.speed_init))
        pad_s = max(18, int(0.32 * self._est_stride))
        lo0 = max(0, l0_est - pad_s)
        hi0 = min(n_f - 1, l0_est + pad_s)
        if hi0 <= lo0 + 2:
            if self._eof and float(np.sqrt(np.mean(field_seg * field_seg))) < 0.08:
                return None
            return self._emit_held_field(vs_c, fi, hdr_ok=False)

        p0_idx = lo0 + int(np.argmax(corr_h[lo0:hi0]))
        tracked: List[float] = [hsync_phase_refine(field_seg, corr_h, p0_idx, np_mod=np)]
        h_peak = float(corr_h[p0_idx])
        half_w = max(4, min(int(0.14 * self._est_stride), int(round(0.65 * self._hs_eff))))

        # Fast dual-copy 0xA7 Mode-Swap check before line-tail tracking
        sw_hdr_len = int(c.hdr_samples + 16 * c.hdr_spb)
        sw_spd = max(0.75, min(1.30, float(self.speed_ratio if self._is_varlen else self.speed_init)))
        sw_dec: Optional[Dict[str, Any]] = None
        c1_vs_s0 = float(vs_c - f_lo) + (float(c.vs_samples) / 2.0) / sw_spd
        for sw_s0 in (
            c1_vs_s0,
            tracked[0] - (float(c.hs) / 2.0 + float(sw_hdr_len)) / sw_spd,
            tracked[0] + (float(c.hs) / 2.0) / sw_spd,
        ):
            if -4.0 <= sw_s0 and (sw_s0 + float(sw_hdr_len) / sw_spd) < float(n_f + 4):
                s_idx_sw = np.clip(
                    sw_s0 + np.arange(sw_hdr_len, dtype=np.float64) / sw_spd,
                    0.0,
                    float(n_f - 1),
                )
                hw_sw = cubic_interp_1d_numpy(field_seg, s_idx_sw)
                d_sw, ok_sw = decode_sketchy_header_wave(
                    hw_sw, c, extra_hdr_bytes=2, allow_modeswap=True, np_mod=np
                )
                if ok_sw and d_sw is not None and d_sw.get("is_mode_swap"):
                    sw_dec = d_sw
                    break
        if sw_dec is not None:
            from_m = int(self.transport_spec.mode_id)
            to_m = int(sw_dec["next_mode"])
            p_samps = int(sw_dec["pause_samples"])
            sw_slot = modeswap_slot_samples(from_m, c, p_samps)
            self.crc_checks += 1
            self.crc_passes += 1
            self._missed_fields = 0
            self._consec_hdr_fail = 0
            self._last_bitmap = list(sw_dec["bitmap"])
            self._apply_modeswap_state(to_m, sw_slot)
            self._mode_swaps.append({
                "frame_idx": int(self.frames_decoded),
                "from_mode": from_m,
                "to_mode": to_m,
                "pause_samples": p_samps,
            })
            f_idx = self.frames_decoded
            self.frames_decoded += 1
            self.mode_counts[0] = self.mode_counts.get(0, 0) + 1
            rgb_160 = self._last_rgb_160 if self._last_rgb_160 is not None else np.zeros((c.height, c.disp_w, 3), dtype=np.uint8)
            rgb_out = (self._last_rgb_480 if self._last_rgb_480 is not None else np.zeros((self.crt.out_h, self.crt.out_w, 3), dtype=np.uint8)) if self._enable_crt else rgb_160
            pcm = self._slice_frame_audio_pcm(n_out_samples=sw_slot)
            self._cur_c = int(vs_c)
            self._expected_fi = 0
            self._trim_rx_history(vs_c)
            out_h, out_w = rgb_out.shape[:2]
            return NBSCVideoFrame(
                rgb_bytes=rgb_out.tobytes(),
                width=int(out_w),
                height=int(out_h),
                frame_index=int(f_idx),
                field_index=int(fi),
                fps=float(self.sr) / float(max(1, sw_slot)),
                speed_ratio=float(self.speed_ratio),
                dropouts_concealed=0,
                decode_ms=0.0,
                capture_ts=time.monotonic(),
                vitc_recovered=False,
                audio_pcm_48k=pcm,
                weave_pattern=int(self.weave_pattern),
                weave_flag=int(self._last_weave_flag),
                movie_v2_meta={
                    "frame_idx": int(f_idx),
                    "field_idx": int(fi),
                    "profile_id": int(self.profile.profile_id),
                    "mode_swap": True,
                    "swap_from": from_m,
                    "swap_to": to_m,
                    "pause_ms": round(float(p_samps) * 1000.0 / float(self.sr), 2),
                    "header_crc_ok": True,
                    "loss_of_lock": False,
                    "field_samples_actual": int(sw_slot),
                    "sample_rate": int(self.sr),
                    "tx_lines_count": 0,
                    "interlace_step": 0,
                    "transport_mode": to_m,
                    "variable_fps": True,
                },
            )

        def _track_hsync_steps(target_len: int) -> None:
            for _ in range(len(tracked), target_len):
                pred = tracked[-1] + self._est_stride
                lo = max(0, int(round(pred)) - half_w)
                hi = min(n_f - 1, int(round(pred)) + half_w + 1)
                if hi > lo:
                    bl = lo + int(np.argmax(corr_h[lo:hi]))
                    if corr_h[bl] >= 0.22 * max(0.5, h_peak):
                        pk = hsync_phase_refine(field_seg, corr_h, bl, np_mod=np)
                        sd = pk - tracked[-1]
                        if 0.85 * nom_str <= sd <= 1.15 * nom_str:
                            self._est_stride = 0.78 * self._est_stride + 0.22 * sd
                        tracked.append(pk)
                    else:
                        tracked.append(pred)
                else:
                    tracked.append(pred)

        interlace_step = int(c.interlace)
        band_tx_mask = (1 << c.grid_rows) - 1
        burst_fi = 0
        f_seq = self.frames_decoded
        if self._is_varlen:
            _track_hsync_steps(min(6, c.lines_per_field) + 1)
            if len(tracked) >= 7:
                tracked = detrended_phase_smooth(tracked, np_mod=np)
            str_pf = (
                max(
                    0.85 * self._est_stride,
                    min(1.15 * self._est_stride, (tracked[-1] - tracked[0]) / float(max(1, len(tracked) - 1))),
                )
                if len(tracked) > 1
                else self._est_stride
            )
            sr_pf = float(c.nom_line) / str_pf
            l0_start = tracked[0] - (c.hs / 2.0) / sr_pf
            hdr_s0 = l0_start - float(self._hdr_samples_eff) / sr_pf
            h_idx = np.clip(
                hdr_s0 + np.arange(self._hdr_samples_eff, dtype=np.float64) / sr_pf,
                0.0,
                float(n_f - 1),
            )
            h_wave = cubic_interp_1d_numpy(field_seg, h_idx)
            hdr_dec, hdr_ok = decode_sketchy_header_wave(
                h_wave, c, extra_hdr_bytes=self._extra_hdr_bytes, np_mod=np
            )
            if hdr_ok and hdr_dec is not None:
                interlace_step = int(hdr_dec.get("interlace_step", 2))
                band_tx_mask = int(hdr_dec.get("band_tx_mask", band_tx_mask))
                burst_fi = int(hdr_dec.get("burst_fi", 0))
                field_p_eff = burst_fi if interlace_step == 3 else fi
                tx_rows = compute_tx_row_list(
                    c.height, c.grid_rows, field_p_eff, interlace_step, band_tx_mask
                )
            else:
                tx_rows = list(range(fi, c.height, c.interlace))
            n_tx = len(tx_rows)
            use_perm = self._get_perm(n_tx)
            _track_hsync_steps(n_tx + 1)
            if len(tracked) >= 7:
                tracked = detrended_phase_smooth(tracked, np_mod=np)
        else:
            _track_hsync_steps(c.lines_per_field + 1)
            if len(tracked) >= 7:
                tracked = detrended_phase_smooth(tracked, np_mod=np)
            str_pf = (
                max(0.85 * self._est_stride, min(1.15 * self._est_stride, tracked[1] - tracked[0]))
                if len(tracked) > 1
                else self._est_stride
            )
            sr_pf = float(c.nom_line) / str_pf
            l0_start = tracked[0] - (c.hs / 2.0) / sr_pf
            hdr_s0 = l0_start - float(c.hdr_samples) / sr_pf
            h_idx = np.clip(
                hdr_s0 + np.arange(c.hdr_samples, dtype=np.float64) / sr_pf,
                0.0,
                float(n_f - 1),
            )
            h_wave = cubic_interp_1d_numpy(field_seg, h_idx)
            hdr_dec, hdr_ok = decode_sketchy_header_wave(h_wave, c, np_mod=np)
            tx_rows = list(range(fi, c.height, c.interlace))
            n_tx = len(tx_rows)
            use_perm = self._perm

        if self._is_varlen:
            self._expected_field_samples = float(
                c.vs_samples + self._hdr_samples_eff + n_tx * c.nom_line + c.hs
            )
            self._last_hdr_ok = bool(hdr_ok)
            self._est_period = self._expected_field_samples / max(0.75, min(1.30, self.speed_ratio))
        self._tx_rows_total += int(n_tx)

        self.crc_checks += 1
        if hdr_ok and hdr_dec is not None:
            self.crc_passes += 1
            self._consec_hdr_fail = 0
            self._need_relock_parity = False
            self._last_bitmap = list(hdr_dec["bitmap"])
            cb_phase = int(hdr_dec["cb_phase"])
            scene_cut = bool(hdr_dec["scene_cut"]) or relock_cut
            frame_mode = int(hdr_dec["frame_mode"])
            weave_flag = int(hdr_dec.get("weave_flag", 0))
            scrub_slot = int(hdr_dec["scrub_slot"])
        else:
            self._consec_hdr_fail += 1
            if relock_cut or self._consec_hdr_fail >= 2:
                self._need_relock_parity = True
            cb_phase = (f_seq // max(1, c.interlace)) & 1
            scene_cut = (f_seq == 0) or relock_cut
            frame_mode = 2 if not scene_cut else 0
            weave_flag = 0 if (scene_cut or self.weave_pattern == MOVIE_V2_WEAVE_PROGRESSIVE) else 1
            scrub_slot = compute_movie_v2_scrub_slot(f_seq, c.scrub_bands, c.interlace)
        self._last_weave_flag = weave_flag
        self.mode_counts[frame_mode] = self.mode_counts.get(frame_mode, 0) + 1

        mv_grid = np.asarray(self._last_bitmap, dtype=np.float64).reshape((c.grid_rows, c.grid_cols))
        mv_bool = mv_grid > 0.5
        if scene_cut:
            self._row_cb_mask.fill(0)
            self._row_has_data.fill(False)
            self._Y_base_tx.fill(0.0)
            self._Y_cb_hr.fill(0.0)
            self._cached_valid_row.fill(False)
            self._row_fresh_age.fill(99)
            self._chroma_valid[:, :] = False
            self._Cb_16.fill(0.5)
            self._Cr_16.fill(0.5)

        tile_h = c.height // c.grid_rows
        tile_warm_48 = np.zeros((c.grid_rows, c.grid_cols), dtype=bool)
        for ty in range(c.grid_rows):
            r0, r1 = ty * tile_h, (ty + 1) * tile_h
            for tx in range(c.grid_cols):
                tile_warm_48[ty, tx] = bool(
                    (not scene_cut)
                    and np.all(self._row_cb_mask[r0:r1, tx] == 3)
                    and np.all(self._row_has_data[r0:r1])
                )
        row_band_frozen_warm = np.zeros(c.height, dtype=bool)
        if self._early_exit and not scene_cut:
            for ty in range(c.grid_rows):
                if (not np.any(mv_bool[ty, :])) and np.all(tile_warm_48[ty, :]):
                    row_band_frozen_warm[ty * tile_h : (ty + 1) * tile_h] = True

        # Pass 1: TBC resample interleaved scanlines
        slot_l_tbc: List[Optional[Any]] = [None] * n_tx
        valid_waves: List[Any] = []
        field_rows = list(tx_rows)

        for slot_t in range(n_tx):
            c0, c1 = tracked[slot_t], tracked[slot_t + 1]
            stride = max(0.80 * self._est_stride, min(1.22 * self._est_stride, c1 - c0))
            sr_t = float(c.nom_line) / stride
            ls = c0 - (c.hs / 2.0) / sr_t
            if ls < 0.0 or ls + stride >= float(n_f - 1):
                continue
            s_idx = ls + self._line_off_np / sr_t
            lt = cubic_interp_1d_numpy(field_seg, s_idx)
            slot_l_tbc[slot_t] = lt
            if not row_band_frozen_warm[field_rows[use_perm[slot_t]]]:
                valid_waves.append(lt)

        if not valid_waves:
            valid_waves = [lt for lt in slot_l_tbc if lt is not None]

        active_n_taps = self._dec_decision.dering_n_taps
        field_taps = (
            estimate_scanline_step_taps(
                valid_waves,
                c.hs,
                c.porch,
                prev_taps=self._ewma_step_taps,
                n_taps=active_n_taps,
            )
            if len(valid_waves) >= 4
            else (self._ewma_step_taps or (0.0,) * active_n_taps)
        )
        if field_taps and field_taps[0] > 0.005:
            self._ewma_step_taps = field_taps

        # Pass 2a: Porch measurement & multi-tap de-ringing
        slot_cleaned: List[Optional[Any]] = [None] * n_tx
        slot_vb: List[float] = [0.0] * n_tx
        slot_vw: List[float] = [0.0] * n_tx
        slot_span: List[float] = [0.0] * n_tx
        slot_drop: List[bool] = [False] * n_tx
        slot_early_skipped: List[bool] = [False] * n_tx

        med_ref_pos_0 = float(np.median(self._span_hist_pos[-30:])) if len(self._span_hist_pos) >= 6 else 1.10
        med_ref_neg_0 = float(np.median(self._span_hist_neg[-30:])) if len(self._span_hist_neg) >= 6 else 1.10

        for slot_t in range(n_tx):
            r_abs = field_rows[use_perm[slot_t]]
            lt = slot_l_tbc[slot_t]
            if lt is None:
                slot_drop[slot_t] = True
                continue
            vb0, vw0 = measure_porch_pair_stdlib(lt, c.hs, c.porch)
            raw_sp = vw0 - vb0
            self._scanlines_total += 1
            med_ref_0 = med_ref_pos_0 if (slot_t % 2 == 0) else med_ref_neg_0

            if (
                self._early_exit
                and row_band_frozen_warm[r_abs]
                and abs(raw_sp) >= max(0.88, c.doc_span_ratio + 0.08) * max(med_ref_0, 0.14)
            ):
                slot_vb[slot_t] = vb0
                slot_vw[slot_t] = vw0
                slot_span[slot_t] = raw_sp
                slot_early_skipped[slot_t] = True
                self._scanlines_skipped += 1
                continue

            taps_use = field_taps[:active_n_taps] if field_taps else None
            if taps_use and taps_use[0] > 0.005 and abs(raw_sp) >= 0.14:
                lc, vb_c, vw_c = dering_scanline_multitap_numpy(
                    lt,
                    c.hs,
                    c.porch,
                    c.act_y,
                    c.act_c,
                    vb0,
                    vw0,
                    taps_use,
                    do_luma=True,
                    do_chroma=True,
                    pal_end_zero=False,
                )
            else:
                lc, vb_c, vw_c = lt, vb0, vw0
            slot_cleaned[slot_t] = lc
            slot_vb[slot_t] = vb_c
            slot_vw[slot_t] = vw_c
            slot_span[slot_t] = vw_c - vb_c

        good_spans_pos = [
            abs(slot_span[t])
            for t in range(0, n_tx, 2)
            if (not slot_early_skipped[t]) and abs(slot_span[t]) >= 0.14
        ]
        good_spans_neg = [
            abs(slot_span[t])
            for t in range(1, n_tx, 2)
            if (not slot_early_skipped[t]) and abs(slot_span[t]) >= 0.14
        ]
        good_spans = good_spans_pos + good_spans_neg
        field_med = (
            float(np.median(good_spans))
            if good_spans
            else (float(np.median(self._span_hist[-60:])) if self._span_hist else 1.10)
        )
        field_med_pos = float(np.median(good_spans_pos)) if good_spans_pos else field_med
        field_med_neg = float(np.median(good_spans_neg)) if good_spans_neg else field_med
        med_ref_pos = (
            float(np.median(self._span_hist_pos[-30:]))
            if len(self._span_hist_pos) >= 6
            else field_med_pos
        )
        med_ref_neg = (
            float(np.median(self._span_hist_neg[-30:]))
            if len(self._span_hist_neg) >= 6
            else field_med_neg
        )

        # Pass 2b: Tightened polarity-aware DOC + +/-1/2 burst-edge guard
        for slot_t in range(n_tx):
            if slot_early_skipped[slot_t]:
                continue
            ref_t = med_ref_pos if (slot_t % 2 == 0) else med_ref_neg
            if abs(slot_span[slot_t]) < c.doc_span_ratio * max(ref_t, 0.14):
                slot_drop[slot_t] = True
        if c.doc_burst_edge_dilate:
            base_drops = list(slot_drop)
            t_i = 0
            n_s = n_tx
            while t_i < n_s:
                if not base_drops[t_i]:
                    t_i += 1
                    continue
                t_j = t_i
                while t_j + 1 < n_s and base_drops[t_j + 1]:
                    t_j += 1
                run_len = t_j - t_i + 1
                rad = 2 if run_len >= 3 else 1
                for off in range(1, rad + 1):
                    for nb in (t_i - off, t_j + off):
                        if 0 <= nb < n_s and not base_drops[nb]:
                            ref_nb = med_ref_pos if (nb % 2 == 0) else med_ref_neg
                            if run_len >= 2 or abs(slot_span[nb]) < c.doc_edge_neighbor_ratio * max(ref_nb, 0.14):
                                slot_drop[nb] = True
                t_i = t_j + 1

        # Hold-and-relock instead of fatal break when field has <25% valid lines
        n_valid_slots = sum(1 for d in slot_drop if not d)
        if n_valid_slots < max(3, int(0.25 * n_tx)):
            chk_p = (self._expected_field_samples / cur_spd) if self._is_varlen else self._est_period
            tail_s = max(0, int(vs_c - self._rx_origin))
            tail_e = min(len(self._rx_buf), tail_s + int(0.90 * chk_p))
            tail_rms = float(np.sqrt(np.mean(self._rx_buf[tail_s:tail_e] ** 2))) if tail_e > tail_s else 0.0
            if self._eof and (tail_rms < 0.18 or (rx_end - vs_c) < int(1.25 * chk_p)):
                return None
            return self._emit_held_field(vs_c, fi, hdr_ok=hdr_ok)

        self._missed_fields = 0

        # Snapshot prior base luma & checkerboard avg BEFORE updating state
        prev_Y_base = self._Y_base_tx.copy()
        prev_Y_cb_avg = 0.5 * (self._Y_cb_hr[:, 0::2] + self._Y_cb_hr[:, 1::2])

        fresh_row = np.zeros(c.height, dtype=bool)
        self._cached_valid_row.fill(False)
        dropped_rows: List[int] = []
        fresh_y80_by_row: Dict[int, Tuple[int, Any]] = {}
        ys0 = c.hs + 2 * c.porch
        ye0 = ys0 + c.act_y
        p_mid = float(c.hs + c.porch)
        u_y = (np.arange(ys0, ye0, dtype=np.float64) - p_mid) / float(c.nom_line)
        u_c = (np.arange(ye0, ye0 + c.act_c, dtype=np.float64) - p_mid) / float(c.nom_line)
        slot_dc_raw = [0.5 * (slot_vb[t] + slot_vw[t]) for t in range(n_tx)]
        chroma_fresh_pol: List[Tuple[int, int, slice, bool, Any]] = []

        for slot_t in range(n_tx):
            r_abs = field_rows[use_perm[slot_t]]
            if slot_drop[slot_t]:
                dropped_rows.append(int(r_abs))
                self._row_cb_mask[r_abs, :] = 0
                continue
            if slot_early_skipped[slot_t] and slot_cleaned[slot_t] is None:
                self._Y_base_tx[r_abs] = self._Y_cb_hr[r_abs, cb_phase::2]
                self._cached_valid_row[r_abs] = True
                continue
            if slot_cleaned[slot_t] is None:
                dropped_rows.append(int(r_abs))
                self._row_cb_mask[r_abs, :] = 0
                continue

            sp_abs = abs(slot_span[slot_t])
            self._span_hist.append(sp_abs)
            if len(self._span_hist) > 120:
                del self._span_hist[:-60]
            if slot_t % 2 == 0:
                self._span_hist_pos.append(sp_abs)
                if len(self._span_hist_pos) > 60:
                    del self._span_hist_pos[:-30]
                ref_t = med_ref_pos
            else:
                self._span_hist_neg.append(sp_abs)
                if len(self._span_hist_neg) > 60:
                    del self._span_hist_neg[:-30]
                ref_t = med_ref_neg
            vb_eff, vw_eff, sp_eff, _ = clamp_scanline_back_porch(
                slot_vb[slot_t], slot_vw[slot_t], ref_t, self._ewma_dc
            )

            # Intra-scanline linear DC droop compensation (removes post-header HPF transient bands)
            slope_dc = 0.0
            if (
                (slot_t + 1 < n_tx)
                and (not slot_drop[slot_t + 1])
                and (slot_l_tbc[slot_t + 1] is not None)
            ):
                slope_dc = slot_dc_raw[slot_t + 1] - slot_dc_raw[slot_t]
            elif (
                (slot_t > 0)
                and (not slot_drop[slot_t - 1])
                and (slot_l_tbc[slot_t - 1] is not None)
            ):
                slope_dc = 0.5 * (slot_dc_raw[slot_t] - slot_dc_raw[slot_t - 1])
            slope_dc = max(-0.18, min(0.18, float(slope_dc)))

            lc = slot_cleaned[slot_t]
            y_seg = lc[ys0:ye0] - (0.75 * slope_dc) * u_y
            y_act = np.clip((y_seg - vb_eff) / sp_eff, 0.0, 1.0)
            y_80 = apply_shadow_floor_toe_numpy(np.interp(self._yx_dec_dst, self._yx_dec_src, y_act), np)

            fresh_y80_by_row[int(r_abs)] = (int(slot_t & 1), y_80)
            fresh_row[r_abs] = True
            self._row_has_data[r_abs] = True

            ty = self._r_grid_map[r_abs]
            for tx in range(c.grid_cols):
                if mv_bool[ty, tx]:
                    self._row_cb_mask[r_abs, tx] = 3
                else:
                    self._row_cb_mask[r_abs, tx] |= 1 << cb_phase

            pol_t = 1.0 if (slot_t % 2 == 0) else -1.0
            c_pol = 1.0 if ((r_abs // 8) % 2 == 1) else -1.0
            c_same_pol = (c_pol * pol_t) > 0.0
            c_act = lc[ye0 : ye0 + c.act_c] - (0.75 * slope_dc) * u_c
            c_s = (
                np.clip((c_act - vb_eff) / sp_eff, 0.0, 1.0)
                if c_same_pol
                else np.clip((vw_eff - c_act) / sp_eff, 0.0, 1.0)
            )
            c_active = c_s[:-1] if c.act_c >= 6 else c_s
            c_8 = np.interp(self._cx_dec_dst, self._cx_dec_src, c_active)

            c_mode = (r_abs // 2) % 4
            if c_mode == 0:
                self._Cb_16[r_abs, : c.cw_half] = c_8
                self._chroma_valid[r_abs, 0] = True
                chroma_fresh_pol.append((int(r_abs), 0, slice(0, c.cw_half), bool(c_same_pol), c_8.copy()))
            elif c_mode == 1:
                self._Cb_16[r_abs, c.cw_half :] = c_8
                self._chroma_valid[r_abs, 1] = True
                chroma_fresh_pol.append((int(r_abs), 1, slice(c.cw_half, 2 * c.cw_half), bool(c_same_pol), c_8.copy()))
            elif c_mode == 2:
                self._Cr_16[r_abs, : c.cw_half] = c_8
                self._chroma_valid[r_abs, 2] = True
                chroma_fresh_pol.append((int(r_abs), 2, slice(0, c.cw_half), bool(c_same_pol), c_8.copy()))
            else:
                self._Cr_16[r_abs, c.cw_half :] = c_8
                self._chroma_valid[r_abs, 3] = True
                chroma_fresh_pol.append((int(r_abs), 3, slice(c.cw_half, 2 * c.cw_half), bool(c_same_pol), c_8.copy()))

        if len(chroma_fresh_pol) >= 4:
            by_vc: Dict[int, Dict[int, Tuple[bool, Any, slice]]] = {}
            for r_a, v_c, sl_c, same_p, vec_c in chroma_fresh_pol:
                by_vc.setdefault(v_c, {})[r_a] = (same_p, vec_c, sl_c)
            c_diffs: List[Any] = []
            for rmap in by_vc.values():
                rs = sorted(rmap.keys())
                for r_a, r_b in zip(rs[:-1], rs[1:]):
                    sa, va, _ = rmap[r_a]
                    sb, vb, _ = rmap[r_b]
                    if sa == sb:
                        continue
                    d_c = (va - vb) if sa else (vb - va)
                    cm = np.abs(d_c) < 0.06
                    if np.any(cm):
                        c_diffs.append(d_c[cm])
            if c_diffs:
                flat_cd = np.concatenate(c_diffs)
                c_bias = float(np.clip(np.median(flat_cd), -0.03, 0.03)) if len(flat_cd) >= 8 else 0.0
                if abs(c_bias) > 1e-6:
                    for r_a, v_c, sl_c, same_p, vec_c in chroma_fresh_pol:
                        adj = (-0.5 * c_bias) if same_p else (0.5 * c_bias)
                        arr_t = self._Cb_16 if v_c < 2 else self._Cr_16
                        arr_t[r_a, sl_c] = np.clip(vec_c + adj, 0.0, 1.0)

        if len(fresh_y80_by_row) >= 2:
            calm_diffs: List[Any] = []
            for r_a, (pol_a, y_a) in fresh_y80_by_row.items():
                nxt = fresh_y80_by_row.get(r_a + c.interlace)
                if nxt is None or nxt[0] == pol_a:
                    continue
                d_ab = (y_a - nxt[1]) if pol_a == 0 else (nxt[1] - y_a)
                calm_m = np.abs(d_ab) < 0.08
                if np.any(calm_m):
                    calm_diffs.append(d_ab[calm_m])
            if calm_diffs:
                flat_diffs = np.concatenate(calm_diffs)
                pol_bias = (
                    float(np.clip(np.median(flat_diffs), -0.04, 0.04))
                    if len(flat_diffs) >= 16
                    else 0.0
                )
            else:
                pol_bias = 0.0
            for r_abs, (pol_bit, y_val) in fresh_y80_by_row.items():
                self._Y_base_tx[r_abs] = (
                    np.clip(y_val - 0.5 * pol_bias, 0.0, 1.0)
                    if pol_bit == 0
                    else np.clip(y_val + 0.5 * pol_bias, 0.0, 1.0)
                )
        else:
            for r_abs, (_pol_bit, y_val) in fresh_y80_by_row.items():
                self._Y_base_tx[r_abs] = y_val

        if self._is_varlen and hdr_ok and (not scene_cut) and interlace_step == 2:
            full_m = (1 << c.grid_rows) - 1
            if band_tx_mask != full_m:
                for r in range(c.height):
                    ty_r = int(self._r_grid_map[r])
                    if (
                        (not ((band_tx_mask >> ty_r) & 1))
                        and self._row_has_data[r]
                        and (not fresh_row[r])
                        and (r not in dropped_rows)
                    ):
                        has_phase = (self._row_cb_mask[r, self._c_grid_tx_map] & (1 << cb_phase)) != 0
                        if np.any(has_phase):
                            self._Y_base_tx[r] = np.where(has_phase, self._Y_cb_hr[r, cb_phase::2], self._Y_base_tx[r])
                            if np.all(has_phase):
                                self._cached_valid_row[r] = True

        if self._early_exit and not scene_cut:
            for r in range(c.height):
                if (not fresh_row[r]) and (not self._cached_valid_row[r]) and (r not in dropped_rows) and row_band_frozen_warm[r]:
                    has_phase = (self._row_cb_mask[r, self._c_grid_tx_map] & (1 << cb_phase)) != 0
                    if np.any(has_phase):
                        self._Y_base_tx[r] = np.where(has_phase, self._Y_cb_hr[r, cb_phase::2], self._Y_base_tx[r])
                        if np.all(has_phase):
                            self._cached_valid_row[r] = True

        self._row_fresh_age += 1
        for r in range(c.height):
            if fresh_row[r]:
                self._row_fresh_age[r] = 0
            elif r in dropped_rows:
                self._row_fresh_age[r] = 99
            elif self._cached_valid_row[r]:
                self._row_fresh_age[r] = min(int(self._row_fresh_age[r]), 1)

        mv_row_cols = mv_grid[self._r_grid_map[:, None], self._c_grid_tx_map[None, :]] > 0.5
        mv_row_hr = mv_grid[self._r_grid_map[:, None], self._c_grid_map[None, :]] > 0.5
        if scene_cut:
            self._cb_age[:] = 99
        for dr_r in dropped_rows:
            self._chroma_valid[dr_r, :] = False

        self._cb_age += 1
        for r in range(c.height):
            if fresh_row[r]:
                y_r = self._Y_base_tx[r]
                mv_c = mv_row_cols[r] | scene_cut
                if scene_cut:
                    self._row_cb_mask[r, :] = 3
                self._Y_cb_hr[r, 0::2] = np.where(mv_c | (cb_phase == 0), y_r, self._Y_cb_hr[r, 0::2])
                self._Y_cb_hr[r, 1::2] = np.where(mv_c | (cb_phase == 1), y_r, self._Y_cb_hr[r, 1::2])
                self._cb_age[r, 0::2] = np.where(mv_c | (cb_phase == 0), 0, self._cb_age[r, 0::2])
                self._cb_age[r, 1::2] = np.where(mv_c | (cb_phase == 1), 0, self._cb_age[r, 1::2])
            elif self._cached_valid_row[r]:
                has_p0 = (self._row_cb_mask[r, self._c_grid_tx_map] & 1) != 0
                has_p1 = (self._row_cb_mask[r, self._c_grid_tx_map] & 2) != 0
                self._cb_age[r, 0::2] = np.where(has_p0, np.minimum(self._cb_age[r, 0::2], 2), self._cb_age[r, 0::2])
                self._cb_age[r, 1::2] = np.where(has_p1, np.minimum(self._cb_age[r, 1::2], 2), self._cb_age[r, 1::2])

        valid_for_spat = fresh_row | self._cached_valid_row
        dropped_set = set(dropped_rows)
        for r in range(c.height):
            if valid_for_spat[r]:
                continue
            was_dropped = r in dropped_set
            pr = next((k for k in range(r - 1, -1, -1) if valid_for_spat[k]), None)
            nr = next((k for k in range(r + 1, c.height) if valid_for_spat[k]), None)
            if pr is not None and nr is not None:
                a = float(r - pr) / float(nr - pr)
                y_spat = (1.0 - a) * self._Y_base_tx[pr] + a * self._Y_base_tx[nr]
            elif pr is not None:
                y_spat = self._Y_base_tx[pr].copy()
            elif nr is not None:
                y_spat = self._Y_base_tx[nr].copy()
            else:
                y_spat = self._Y_base_tx[r].copy()

            if was_dropped:
                mv_eff_row = mv_row_cols[r].copy()
                ty = int(self._r_grid_map[r])
                if (ty % max(1, int(c.scrub_bands))) == scrub_slot and not scene_cut:
                    r_b0, r_b1 = ty * tile_h, (ty + 1) * tile_h
                    b_fresh = fresh_row[r_b0:r_b1]
                    if np.any(b_fresh):
                        tile_w_tx = c.tx_w // c.grid_cols
                        for tx in range(c.grid_cols):
                            c0_t, c1_t = tx * tile_w_tx, (tx + 1) * tile_w_tx
                            mad_t = float(
                                np.mean(
                                    np.abs(
                                        self._Y_base_tx[r_b0:r_b1, c0_t:c1_t][b_fresh]
                                        - prev_Y_base[r_b0:r_b1, c0_t:c1_t][b_fresh]
                                    )
                                )
                            )
                            if mad_t < 0.045:
                                mv_eff_row[c0_t:c1_t] = False
                use_cache = (
                    (~mv_eff_row)
                    & (self._cb_age[r, 0::2] <= 4)
                    & (self._cb_age[r, 1::2] <= 4)
                    & (not scene_cut)
                )
                y_cache_avg = 0.5 * (self._Y_cb_hr[r, 0::2] + self._Y_cb_hr[r, 1::2])
                y_cache_tx = np.where(use_cache, self._Y_cb_hr[r, cb_phase::2], y_cache_avg)
                if (pr is not None) and (nr is not None) and (not scene_cut):
                    age_ok = (self._cb_age[r, 0::2] <= 4) & (self._cb_age[r, 1::2] <= 4)
                    cur_d = self._Y_base_tx[nr] - self._Y_base_tx[pr]
                    prev_d = prev_Y_cb_avg[nr] - prev_Y_cb_avg[pr]
                    edge_mask = (
                        age_ok
                        & (np.abs(cur_d) > 0.12)
                        & (np.abs(prev_d) > 0.12)
                        & ((cur_d * prev_d) > 0.0)
                    )
                    denom_d = np.where(np.abs(prev_d) > 1e-6, prev_d, 1.0)
                    a_edge = np.clip((prev_Y_cb_avg[r] - prev_Y_cb_avg[pr]) / denom_d, 0.0, 1.0)
                    y_spat = np.where(
                        edge_mask,
                        (1.0 - a_edge) * self._Y_base_tx[pr] + a_edge * self._Y_base_tx[nr],
                        y_spat,
                    )
                    nb_motion = 0.5 * (
                        np.abs(self._Y_base_tx[pr] - prev_Y_base[pr])
                        + np.abs(self._Y_base_tx[nr] - prev_Y_base[nr])
                    )
                    w_temp = np.where(age_ok, np.clip((0.065 - nb_motion) / 0.045, 0.0, 1.0), 0.0)
                    w_temp = np.where(use_cache, 1.0, w_temp)
                else:
                    w_temp = use_cache.astype(np.float64)

                y_conc = w_temp * y_cache_tx + (1.0 - w_temp) * y_spat
                self._Y_base_tx[r] = y_conc
                self._Y_cb_hr[r, 0::2] = np.where(
                    use_cache, self._Y_cb_hr[r, 0::2], w_temp * self._Y_cb_hr[r, 0::2] + (1.0 - w_temp) * y_spat
                )
                self._Y_cb_hr[r, 1::2] = np.where(
                    use_cache, self._Y_cb_hr[r, 1::2], w_temp * self._Y_cb_hr[r, 1::2] + (1.0 - w_temp) * y_spat
                )
            else:
                if (
                    (interlace_step == 2)
                    and (not scene_cut)
                    and (int(self._row_fresh_age[r]) <= 2)
                    and (pr is not None)
                    and (nr is not None)
                ):
                    nb_mot = 0.5 * (
                        np.abs(self._Y_base_tx[pr] - prev_Y_base[pr])
                        + np.abs(self._Y_base_tx[nr] - prev_Y_base[nr])
                    )
                    lo_env = np.minimum(self._Y_base_tx[pr], self._Y_base_tx[nr]) - 0.05
                    hi_env = np.maximum(self._Y_base_tx[pr], self._Y_base_tx[nr]) + 0.05
                    y_prev_safe = np.clip(prev_Y_base[r], lo_env, hi_env)
                    comb_ok = np.abs(prev_Y_base[r] - y_spat) < 0.14
                    w_wv = np.where(comb_ok, np.clip((0.045 - nb_mot) / 0.033, 0.0, 1.0), 0.0)
                    self._Y_base_tx[r] = w_wv * y_prev_safe + (1.0 - w_wv) * y_spat
                else:
                    self._Y_base_tx[r] = y_spat

        Y_base_hr = np.empty((c.height, c.disp_w), dtype=np.float64)
        Y_base_hr[:, :-1:2] = self._Y_base_tx
        if c.tx_w >= 4:
            tx = self._Y_base_tx
            mid = np.empty((c.height, c.tx_w - 1), dtype=np.float64)
            mid[:, 1:-1] = np.clip((-tx[:, :-3] + 9.0 * tx[:, 1:-2] + 9.0 * tx[:, 2:-1] - tx[:, 3:]) / 16.0, 0.0, 1.0)
            mid[:, 0] = 0.5 * (tx[:, 0] + tx[:, 1])
            mid[:, -1] = 0.5 * (tx[:, -2] + tx[:, -1])
            Y_base_hr[:, 1:-1:2] = mid
            Y_base_hr[:, -1] = tx[:, -1]
        elif c.tx_w >= 2:
            Y_base_hr[:, 1:-1:2] = 0.5 * (self._Y_base_tx[:, :-1] + self._Y_base_tx[:, 1:])
            Y_base_hr[:, -1] = self._Y_base_tx[:, -1]
        else:
            Y_base_hr[:, 1::2] = self._Y_base_tx

        use_weave = (
            self._dec_decision.enable_refinement
            and (weave_flag == 1)
            and (interlace_step == 2)
            and (self.weave_pattern != MOVIE_V2_WEAVE_PROGRESSIVE)
        )
        if use_weave:
            warm_static = (~mv_row_hr) & (self._cb_age <= 3) & (not scene_cut)
            y_cb_clean = equalize_and_core_frozen_cb_hr(
                np, self._Y_cb_hr, Y_base_hr, warm_static, mv_bool, c.grid_rows, c.grid_cols
            )
            Y_disp = np.where(warm_static, y_cb_clean, Y_base_hr)
        else:
            Y_disp = Y_base_hr
        Y_disp = apply_vertical_scanline_coring(np, Y_disp, thr=0.026, thr_p4=0.022, h_coh=0.016)
        if self._dec_decision.enable_sharpening:
            Y_disp = restore_baseband_mtf_numpy(
                np, self._sp_ndimage, Y_disp, sigma=1.6, h_gain=1.2, v_gain=0.70, noise_thr=0.0005
            )

        cb_grid = self._Cb_16.copy()
        cr_grid = self._Cr_16.copy()
        for half_idx, (c_arr, v_col) in enumerate(((cb_grid, 0), (cb_grid, 1), (cr_grid, 2), (cr_grid, 3))):
            sl = slice(0, c.cw_half) if (half_idx % 2 == 0) else slice(c.cw_half, 2 * c.cw_half)
            v_rows = [r for r in range(c.height) if self._chroma_valid[r, v_col]]
            if not v_rows:
                continue
            if len(v_rows) >= 3:
                combed = c_arr[v_rows, sl].copy()
                for vi, r in enumerate(v_rows):
                    rp = v_rows[max(0, vi - 1)]
                    rn = v_rows[min(len(v_rows) - 1, vi + 1)]
                    combed[vi] = 0.25 * c_arr[rp, sl] + 0.50 * c_arr[r, sl] + 0.25 * c_arr[rn, sl]
                c_arr[v_rows, sl] = combed
            for r in range(c.height):
                if self._chroma_valid[r, v_col]:
                    continue
                pr = next((k for k in reversed(v_rows) if k < r), None)
                nr = next((k for k in v_rows if k > r), None)
                if pr is not None and nr is not None:
                    a = float(r - pr) / float(nr - pr)
                    c_arr[r, sl] = (1.0 - a) * c_arr[pr, sl] + a * c_arr[nr, sl]
                elif pr is not None:
                    c_arr[r, sl] = c_arr[pr, sl]
                elif nr is not None:
                    c_arr[r, sl] = c_arr[nr, sl]

        cb_grid = apply_vertical_scanline_coring(np, cb_grid, thr=0.022, thr_p4=0.022)
        cr_grid = apply_vertical_scanline_coring(np, cr_grid, thr=0.022, thr_p4=0.022)
        cb_grid = smooth_split8_center_seam(np, cb_grid, c.cw_half)
        cr_grid = smooth_split8_center_seam(np, cr_grid, c.cw_half)

        Cb_disp = np.empty((c.height, c.disp_w), dtype=np.float64)
        Cr_disp = np.empty((c.height, c.disp_w), dtype=np.float64)
        for r in range(c.height):
            Cb_disp[r] = np.interp(self._c_xi, self._c_xp, cb_grid[r]) - 0.5
            Cr_disp[r] = np.interp(self._c_xi, self._c_xp, cr_grid[r]) - 0.5
        Cb_disp, Cr_disp = apply_black_level_chroma_coring_numpy(Y_disp, Cb_disp, Cr_disp, np)

        R_f = np.clip(Y_disp + 1.402 * Cr_disp, 0.0, 1.0)
        G_f = np.clip(Y_disp - 0.344136 * Cb_disp - 0.714136 * Cr_disp, 0.0, 1.0)
        B_f = np.clip(Y_disp + 1.772 * Cb_disp, 0.0, 1.0)
        rgb_160 = np.clip(np.round(np.stack([R_f, G_f, B_f], axis=-1) * 255.0), 0.0, 255.0).astype(np.uint8)
        self._last_rgb_160 = rgb_160
        t_dec_end = time.perf_counter()
        dec_ms = (t_dec_end - t_f0) * 1000.0

        rgb_480, crt_stats = self.crt.process_frame(
            rgb_160,
            bitmap_48=self._last_bitmap,
            tile_warm_48=tile_warm_48,
            dropped_rows_120=dropped_rows,
            scene_cut=scene_cut,
            early_exit=self._early_exit,
            enable_chroma_coring=self._enable_chroma_coring,
            enable_sharpening=self._dec_decision.enable_sharpening,
        )
        self._last_rgb_480 = rgb_480
        t_crt_end = time.perf_counter()
        crt_ms = (t_crt_end - t_dec_end) * 1000.0 if self._enable_crt else 0.0
        tot_ms = (t_crt_end - t_f0) * 1000.0

        self.frames_decoded += 1
        cur_mid = int(self.transport_spec.mode_id)
        self._mode_frame_counts[cur_mid] = self._mode_frame_counts.get(cur_mid, 0) + 1
        self.dropouts_concealed += len(dropped_rows)
        self._crt_tiles_total += int(crt_stats["crt_tiles_total"])
        self._crt_tiles_skipped += int(crt_stats["crt_tiles_skipped"])
        self._decode_ms_sum += dec_ms
        self._crt_ms_sum += crt_ms
        self._total_ms_sum += tot_ms
        if not self._is_varlen:
            self.speed_ratio = float(c.field_samples) / max(1.0, self._est_period)

        if self.telemetry is not None:
            ref_i = self._clean_refs_160[min(f_seq, len(self._clean_refs_160) - 1)] if self._clean_refs_160 else None
            tref_i = (
                self._throttle_matched_refs_160[min(f_seq, len(self._throttle_matched_refs_160) - 1)]
                if self._throttle_matched_refs_160
                else None
            )
            dec_st = DecoderFrameState(
                frame_idx=int(f_seq),
                field_idx=int(fi),
                f_start_abs=int(max(0, vs_c - self._vs_len_s // 2)),
                f_end_abs=int(max(0, vs_c - self._vs_len_s // 2 + int(round(self._est_period)))),
                rows_transmitted=tuple(sorted(field_rows)),
                dropped_rows_concealed=tuple(sorted(dropped_rows)),
                header_crc_ok=bool(hdr_ok),
                decoded_grid_mode=int(frame_mode),
                intentional_drops=tuple(self._dec_decision.intentional_drops),
            )
            self.telemetry.record_decoder_frame(
                self._scene,
                self._run_tag,
                dec_st,
                frame_rgb=rgb_160,
                clean_ref_rgb=ref_i,
                throttle_matched_ref_rgb=tref_i,
                speed_comp_factor=self._speed_comp_factor,
            )

        if relock_cut:
            self._aud_pos = (
                float(max(0, int(vs_c) - self._vs_len_s // 2))
                + (0.02 * float(self.sr)) / self.speed_init
            )
        n_exp_samps = int(round(self._expected_field_samples)) if self._is_varlen else None
        pcm = self._slice_frame_audio_pcm(n_out_samples=n_exp_samps)
        eff_fps = (
            float(self.sr) / max(1.0, self._expected_field_samples)
            if self._is_varlen
            else float(c.fps)
        )
        rgb_out = rgb_480 if self._enable_crt else rgb_160
        out_h, out_w = rgb_out.shape[:2]

        meta = {
            "frame_idx": int(f_seq),
            "field_idx": int(fi),
            "profile_id": int(self.profile.profile_id),
            "weave_pattern": int(self.weave_pattern),
            "weave_flag": int(weave_flag),
            "frame_mode": int(frame_mode),
            "scene_cut": bool(scene_cut),
            "header_crc_ok": bool(hdr_ok),
            "loss_of_lock": False,
            "dropped_rows": tuple(sorted(dropped_rows)),
            "grid_cols": int(c.grid_cols),
            "grid_rows": int(c.grid_rows),
            "n_tiles": int(c.n_tiles),
            "bitmap": tuple(int(b) for b in self._last_bitmap),
            "bitmap_48": tuple(int(b) for b in self._last_bitmap),
            "decode_ms": round(dec_ms, 3),
            "crt_ms": round(crt_ms, 3),
            "total_ms": round(tot_ms, 3),
            "throttle_level": int(self._dec_decision.level),
            "intentional_drops": tuple(self._dec_decision.intentional_drops),
            "crt_tiles_skipped": int(crt_stats["crt_tiles_skipped"]),
            "interlace_step": int(interlace_step),
            "band_tx_mask": int(band_tx_mask),
            "tx_lines_count": int(n_tx),
            "field_samples_actual": int(round(self._expected_field_samples)),
            "sample_rate": int(self.sr),
            "transport_mode": int(self.transport_spec.mode_id),
            "variable_fps": bool(self._is_varlen),
        }

        if self.throttle is not None:
            self._dec_decision = self.throttle.observe_frame(tot_ms)

        self._cur_c = int(vs_c)
        self._expected_fi = (fi + 1) % max(1, c.interlace)
        self._trim_rx_history(vs_c)

        return NBSCVideoFrame(
            rgb_bytes=rgb_out.tobytes(),
            width=int(out_w),
            height=int(out_h),
            frame_index=int(f_seq),
            field_index=int(fi),
            fps=float(eff_fps),
            speed_ratio=float(self.speed_ratio),
            dropouts_concealed=len(dropped_rows),
            decode_ms=round(dec_ms + crt_ms, 3),
            capture_ts=time.monotonic(),
            vitc_recovered=False,
            audio_pcm_48k=pcm,
            weave_pattern=int(self.weave_pattern),
            weave_flag=int(weave_flag),
            movie_v2_meta=meta,
        )

    def _process_ready_fields(self) -> List[NBSCVideoFrame]:
        np = self._np
        c = self.cfg
        out: List[NBSCVideoFrame] = []
        rx_end = self._rx_origin + len(self._rx_buf)

        if not self._locked_initial:
            min_init = self._start_abs + int(0.65 * self._est_period) + self._need_payload
            if (not self._eof) and (rx_end < min_init):
                return out
            if rx_end - self._rx_origin < self._need_payload:
                return out
            w0 = max(self._rx_origin + self._vs_len_s // 2, self._start_abs - int(0.05 * self.sr))
            w1 = min(rx_end - self._need_payload, self._start_abs + int(0.65 * self._est_period))
            if w1 <= w0 + 4:
                return out
            met = self._local_vsync_metrics(w0, w1, (0,))
            if met is None:
                return out
            s0_loc, fmap = met
            sc0, env0 = fmap[0]
            obj0 = sc0 * np.clip(env0 / 0.15, 0.0, 1.0)
            c0_vs = s0_loc + int(np.argmax(obj0))
            self._locked_initial = True
            self._v0_abs = max(0, int(c0_vs) - self._vs_len_s // 2)
            self._aud_pos = float(self._v0_abs) + (0.02 * float(self.sr)) / self.speed_init
            self._cur_c = int(c0_vs)
            self._expected_fi = 0
            # Decode Field 0 right away!
            fr0 = self._decode_one_field(c0_vs, 0, relock_cut=False)
            if fr0 is not None:
                out.append(fr0)
            self._relock_pending = False

        # Subsequent fields loop
        while not self.signal_lost:
            rx_end = self._rx_origin + len(self._rx_buf)
            spd_cur = max(0.75, min(1.30, float(self.speed_ratio if self._is_varlen else self.speed_init)))
            cur_per = (float(self._expected_field_samples) / spd_cur) if self._is_varlen else self._est_period
            max_per = (float(self._full_field_samples) / spd_cur) if self._is_varlen else self._est_period
            min_per = (float(self._min_field_samples) / spd_cur) if self._is_varlen else self._est_period
            if self._is_varlen:
                margin_ahead = (
                    int(round(1.65 * max_per + 0.90 * max_per))
                    if self._missed_fields >= 1
                    else int(round(cur_per + 1.18 * max_per))
                )
            else:
                margin_ahead = (
                    int(round(1.65 * self._est_period + self._need_payload))
                    if self._missed_fields >= 1
                    else int(round(1.22 * self._est_period + self._need_payload))
                )
            if (not self._eof) and (rx_end < self._cur_c + margin_ahead):
                break
            if self._eof and (self._cur_c + self._need_payload > rx_end):
                break

            pred = float(self._cur_c) + cur_per
            relock_cut = False
            if self._missed_fields >= 1:
                lo = max(
                    self._rx_origin + self._vs_len_s // 2,
                    self._cur_c + int(0.55 * min_per),
                )
                hi = min(
                    rx_end - self._need_payload,
                    self._cur_c + int(1.65 * max_per),
                )
                if hi <= lo + 4:
                    break
                f_cands = tuple(range(max(1, c.interlace)))
                met = self._local_vsync_metrics(lo, hi, f_cands)
                if met is None:
                    break
                s0_loc, fmap = met
                best_fi = self._expected_fi
                best_idx = int(round(pred))
                best_val = -1.0
                best_sc = 0.0
                best_en = 0.0
                for cand_fi in f_cands:
                    sc_w, env_w = fmap[cand_fi]
                    obj_w = sc_w * np.clip(env_w / 0.15, 0.0, 1.0)
                    bi_loc = int(np.argmax(obj_w))
                    val = float(obj_w[bi_loc])
                    if val > best_val:
                        best_val = val
                        best_fi = cand_fi
                        best_idx = s0_loc + bi_loc
                        best_sc = float(sc_w[bi_loc])
                        best_en = float(env_w[bi_loc])
                if best_sc >= 0.40 and best_en >= 0.08:
                    vs_c = best_idx
                    fi = best_fi
                    relock_cut = True
                else:
                    vs_c = int(round(pred))
                    fi = self._expected_fi
            else:
                if self._need_relock_parity and self._last_hdr_ok:
                    lo = max(
                        self._rx_origin + self._vs_len_s // 2,
                        int(pred - 0.16 * cur_per),
                    )
                    hi = min(rx_end - self._vs_len_s // 2, int(pred + 0.16 * cur_per))
                elif self._need_relock_parity or (self._is_varlen and not self._last_hdr_ok):
                    lo = max(
                        self._rx_origin + self._vs_len_s // 2,
                        self._cur_c + int(0.82 * min_per),
                    )
                    hi = min(rx_end - self._vs_len_s // 2, self._cur_c + int(1.18 * max_per))
                else:
                    lo = 0
                    hi = -1
                if self._need_relock_parity or (self._is_varlen and not self._last_hdr_ok):
                    if hi <= lo + 4 or (self._eof and (lo + self._need_payload > rx_end)):
                        break
                    f_cands = tuple(range(max(1, c.interlace)))
                    met = self._local_vsync_metrics(lo, hi, f_cands)
                    if met is None:
                        break
                    s0_loc, fmap = met
                    best_fi = self._expected_fi
                    best_i = int(round(pred))
                    best_val = -1.0
                    best_sc = 0.0
                    for cand_fi in f_cands:
                        sc_w, env_w = fmap[cand_fi]
                        obj_w = sc_w * np.clip(env_w / 0.15, 0.0, 1.0)
                        bi_loc = int(np.argmax(obj_w))
                        val = float(obj_w[bi_loc])
                        if val > best_val:
                            best_val = val
                            best_fi = cand_fi
                            best_i = s0_loc + bi_loc
                            best_sc = float(sc_w[bi_loc])
                    if best_sc >= 0.35:
                        fi = best_fi
                        vs_c = best_i
                        if best_fi != self._expected_fi or abs(float(vs_c) - pred) > 0.05 * max(max_per, cur_per):
                            relock_cut = True
                    else:
                        fi = self._expected_fi
                        vs_c = int(round(pred))
                else:
                    lo = max(self._cur_c + int(0.85 * cur_per), int(pred - 0.08 * cur_per))
                    hi = min(rx_end - self._vs_len_s // 2, int(pred + 0.08 * cur_per))
                    if hi <= lo + 4 or (self._eof and int(pred) + self._need_payload > rx_end):
                        break
                    fi = self._expected_fi
                    f_cands_l = (fi,) if fi == 0 else (fi, 0)
                    met = self._local_vsync_metrics(lo, hi, f_cands_l)
                    if met is None:
                        break
                    s0_loc, fmap = met
                    sc_w, env_w = fmap[fi]
                    obj_w = sc_w * np.clip(env_w / 0.15, 0.0, 1.0)
                    bi_e = int(np.argmax(obj_w))
                    best_i = s0_loc + bi_e
                    best_val_e = float(obj_w[bi_e])
                    best_sc_e = float(sc_w[bi_e])
                    if fi != 0 and 0 in fmap:
                        sc_0, env_0 = fmap[0]
                        obj_0 = sc_0 * np.clip(env_0 / 0.15, 0.0, 1.0)
                        bi_0 = int(np.argmax(obj_0))
                        if float(sc_0[bi_0]) >= 0.45 and float(obj_0[bi_0]) > 1.15 * best_val_e:
                            best_i = s0_loc + bi_0
                            best_sc_e = float(sc_0[bi_0])
                    if best_sc_e >= 0.35:
                        step = float(best_i - self._cur_c)
                        if self._is_varlen:
                            meas_spd = self._expected_field_samples / max(1.0, step)
                            if 0.85 * self.speed_init <= meas_spd <= 1.15 * self.speed_init:
                                self.speed_ratio = max(
                                    0.75, min(1.30, 0.78 * self.speed_ratio + 0.22 * meas_spd)
                                )
                                self._est_period = self._expected_field_samples / self.speed_ratio
                        elif 0.85 * (float(c.field_samples) / self.speed_init) <= step <= 1.15 * (
                            float(c.field_samples) / self.speed_init
                        ):
                            self._est_period = 0.78 * self._est_period + 0.22 * step
                        vs_c = best_i
                    else:
                        vs_c = int(round(pred))

            if vs_c + self._need_payload > rx_end:
                break

            # Detect clean encoder trailing silence frame at EOF before running field decode
            if self._eof:
                chk_base = min_per if self._is_varlen else self._est_period
                chk_s = max(0, vs_c - self._rx_origin + int(0.15 * chk_base))
                chk_e = min(len(self._rx_buf), vs_c - self._rx_origin + int(0.85 * chk_base))
                if chk_e > chk_s + 32:
                    if float(np.sqrt(np.mean(self._rx_buf[chk_s:chk_e] ** 2))) < 0.16:
                        break

            fr = self._decode_one_field(vs_c, fi, relock_cut=relock_cut)
            if fr is None:
                break
            out.append(fr)
        return out

    def feed(self, mono_samples: Sequence[float]) -> List[NBSCVideoFrame]:
        """Push mono 48 kHz tape samples and emit newly decoded Movie v2 frames."""
        if mono_samples is None or len(mono_samples) == 0:
            return []
        np = self._np
        v_out, a_out = self._fdm_demod.process_np(mono_samples)
        if len(a_out) > 0:
            a_arr = np.asarray(a_out, dtype=np.float64)
            self._aud_buf = np.concatenate([self._aud_buf, a_arr]) if len(self._aud_buf) > 0 else a_arr.copy()
        if len(v_out) > 0:
            eq_blocks = self._vid_ols.push(np.asarray(v_out, dtype=np.float64))
            if eq_blocks:
                blk = np.concatenate(eq_blocks) if len(eq_blocks) > 1 else eq_blocks[0]
                self._rx_buf = np.concatenate([self._rx_buf, blk]) if len(self._rx_buf) > 0 else blk.copy()
        return self._process_ready_fields()

    def mark_eof(self) -> List[NBSCVideoFrame]:
        """Flush buffered FDM/EQ tails and decode remaining complete trailing fields."""
        np = self._np
        self._eof = True
        v_tail, a_tail = self._fdm_demod.flush_np()
        if len(a_tail) > 0:
            a_arr = np.asarray(a_tail, dtype=np.float64)
            self._aud_buf = np.concatenate([self._aud_buf, a_arr]) if len(self._aud_buf) > 0 else a_arr.copy()
        if len(v_tail) > 0:
            eq_blocks = self._vid_ols.push(np.asarray(v_tail, dtype=np.float64))
            if eq_blocks:
                blk = np.concatenate(eq_blocks) if len(eq_blocks) > 1 else eq_blocks[0]
                self._rx_buf = np.concatenate([self._rx_buf, blk]) if len(self._rx_buf) > 0 else blk.copy()
        fl_blocks = self._vid_ols.flush()
        if fl_blocks:
            blk = np.concatenate(fl_blocks) if len(fl_blocks) > 1 else fl_blocks[0]
            self._rx_buf = np.concatenate([self._rx_buf, blk]) if len(self._rx_buf) > 0 else blk.copy()
        return self._process_ready_fields()

    def get_stats(self) -> Dict[str, Any]:
        n_f = max(1, self.frames_decoded)
        crc_pct = 100.0 * float(self.crc_passes) / float(max(1, self.crc_checks))
        return {
            "movie_mode_v2": True,
            "profile_name": self.profile.name,
            "profile_id": int(self.profile.profile_id),
            "sample_rate": int(self.sr),
            "weave_pattern": int(self.weave_pattern),
            "transport_mode": int(self.transport_spec.mode_id),
            "transport_name": self.transport_spec.name,
            "variable_fps": bool(self._is_varlen or bool(self._mode_swaps)),
            "mode_swaps": list(self._mode_swaps),
            "mode_frame_counts": dict(self._mode_frame_counts),
            "tx_rows_total": int(self._tx_rows_total),
            "mean_tx_lines_per_field": round(float(self._tx_rows_total) / float(n_f), 2),
            "frames_decoded": int(self.frames_decoded),
            "dropouts_concealed": int(self.dropouts_concealed),
            "loss_of_lock_fields": int(self.loss_of_lock_fields),
            "header_crc_checks": int(self.crc_checks),
            "header_crc_passes": int(self.crc_passes),
            "header_crc_pass_pct": round(crc_pct, 2),
            "movie_preframe_crc_pass_pct": round(crc_pct, 1),
            "movie_mode_counts": dict(self.mode_counts),
            "mean_decode_ms": round(self._decode_ms_sum / float(n_f), 3),
            "mean_crt_ms": round(self._crt_ms_sum / float(n_f), 3),
            "mean_total_ms": round(self._total_ms_sum / float(n_f), 3),
            "scanline_skip_pct": round(
                100.0 * float(self._scanlines_skipped) / float(max(1, self._scanlines_total)), 2
            ),
            "crt_tile_skip_pct": round(
                100.0 * float(self._crt_tiles_skipped) / float(max(1, self._crt_tiles_total)), 2
            ),
            "throttle": (
                {
                    "budget_ms": self.throttle.cfg.budget_ms,
                    "simulated_slowdown_factor": self.throttle.cfg.simulated_slowdown_factor,
                    "peak_level": self.throttle.peak_level,
                    "shed_events_by_type": dict(self.throttle.shed_events_by_type),
                    "history_len": len(self.throttle.history),
                }
                if self.throttle is not None
                else None
            ),
        }
