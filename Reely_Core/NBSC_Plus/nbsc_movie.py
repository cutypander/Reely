#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nbsc_movie.py - Asymmetric NBSC+ Movie Mode (Lookahead + Focus Bitmaps + Checkerboarding)
==========================================================================================

Strict Isolation:
  - Always opt-in (`movie_mode=False` by default everywhere).
  - Pure-stdlib at import time (`numpy` loaded lazily only inside numerical helpers).

Wire Protocol (inside `NBSCStreamHeader.movie_mode=True`):
  - Channel 1 Pre-Frame Sync Header (`176` samples = `3.67 ms` @ `48 kHz`) placed
    immediately after V-Sync and BEFORE Line 0 H-Sync on every field:
      * Byte 0: Magic `0xA5`
      * Byte 1 (`ctrl`): `[grid_mode(2) | cb_phase(1) | scene_cut(1) | block_75_mode(1) | ch2_detail(1) | freeze_phase(2)]`
      * Bytes 2..N-3: Variable ROI bitmap:
          - `00` (0): Uniform full-frame checkerboard (`0` bitmap bytes -> 4B total, sent 2x inside slot)
          - `01` (1): Coarse `4x3` tile grid (`12`-bit map in 2B -> 6B total)
          - `10` (2): Fine `8x6` tile grid (`48`-bit map in 6B -> 10B total)
          - `11` (3): High-res static freeze / detail frame (`0` bitmap bytes -> 4B total, sent 2x inside slot)
      * Last 2 bytes: `CRC-16-CCITT`
  - Logical output frame width is `2 * width` at transmitted height `height`.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import struct
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

from Reely_Core.NBSC_Plus.nbsc_protocol import (
    apply_black_level_chroma_coring_numpy,
    apply_black_level_chroma_coring_scalar,
)

MOVIE_GRID_UNIFORM: int = 0
MOVIE_GRID_4X3: int = 1
MOVIE_GRID_8X6: int = 2
MOVIE_GRID_FREEZE: int = 3

MOVIE_GRID_NAMES: Dict[int, str] = {
    MOVIE_GRID_UNIFORM: "00:Uniform",
    MOVIE_GRID_4X3: "01:4x3",
    MOVIE_GRID_8X6: "10:8x6",
    MOVIE_GRID_FREEZE: "11:Freeze",
}

MOVIE_PREFRAME_MAGIC: int = 0xA5
MOVIE_PREFRAME_SLOT_SAMPLES: int = 176
MOVIE_PREFRAME_AMP: float = 0.62

MOVIE_RES_ORDER: Tuple[str, ...] = (
    "auto",
    "160x60_anamorphic",
    "128x72_16_9",
    "160x90_16_9",
    "160x120_4_3",
    "128x96_4_3",
    "custom",
)

MOVIE_RES_LABELS: Dict[str, str] = {
    "auto": "Auto (Best Fit for Video)",
    "160x60_anamorphic": "160x60 Anamorphic (→ DAR on Decode, ~12 fps)",
    "128x72_16_9": "128x72 Native 16:9 (~12.4 fps)",
    "160x90_16_9": "160x90 Native 16:9 (~8.5 fps)",
    "160x120_4_3": "160x120 Native 4:3 (~6.4 fps)",
    "128x96_4_3": "128x96 Native 4:3 (~9.4 fps)",
    "custom": "Custom (Freeform Width × Height)",
}


def resolve_movie_resolution(
    movie_res_mode: str,
    src_w: int,
    src_h: int,
    *,
    tape_type: Optional[str] = "type_ii",
    custom_w: Optional[int] = None,
    custom_h: Optional[int] = None,
) -> Tuple[int, int, bool]:
    """
    Pure-stdlib Movie Mode resolution solver.
    Returns `(tx_width, tx_height, is_cinemascope_239)` where `display_width = 2 * tx_width`.
    """
    mode = str(movie_res_mode or "auto").strip().lower()
    if mode not in MOVIE_RES_LABELS:
        mode = "auto"
    tier = str(tape_type or "type_ii").strip().lower()
    src_dar = max(0.5, float(max(1, int(src_w))) / float(max(1, int(src_h))))
    is_scope = bool(src_dar >= 2.15)

    if mode == "160x60_anamorphic":
        return 80, 60, is_scope
    if mode == "128x72_16_9":
        return 64, 72, False
    if mode == "160x90_16_9":
        return 80, 90, False
    if mode == "160x120_4_3":
        return 80, 120, False
    if mode == "128x96_4_3":
        return 64, 96, False
    if mode == "custom":
        w_req = max(32, min(192, int(custom_w) if custom_w else 80))
        h_req = max(24, min(320, int(custom_h) if custom_h else 60))
        return w_req, h_req, is_scope

    # "auto": pick crisp ~12 FPS anamorphic framing matching the deck & source DAR
    if tier in ("type_i", "worn_portable"):
        return (64, 64, False) if src_dar <= 1.15 else (64, 56, is_scope)
    if src_dar <= 1.15:
        return 64, 64, False
    return 80, 60, is_scope


def _crc16_ccitt_local(data: bytes) -> int:
    """Compute CRC-16-CCITT (0x1021, init 0xFFFF) without importing heavy modules."""
    crc = 0xFFFF
    for byte in data:
        crc ^= (byte & 0xFF) << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def _movie_prbs_mask(n_bits: int) -> List[int]:
    """Deterministic LFSR PRBS bit mask so pre-frame packets stay DC-balanced."""
    reg = 0x5B
    out: List[int] = []
    for _ in range(n_bits):
        out.append(reg & 1)
        fb = ((reg >> 6) ^ (reg >> 5)) & 1
        reg = ((reg << 1) | fb) & 0x7F
        if reg == 0:
            reg = 0x5B
    return out


@dataclass
class NBSCMovieConfig:
    """Tunable UX-balanced Movie Mode encoder/decoder thresholds."""

    lookahead_frames: int = 3
    scene_cut_mad_thr: float = 0.19
    scene_cut_hist_thr: float = 0.52
    static_mean_thr: float = 0.011
    static_p95_thr: float = 0.036
    # Brightness-invariant ROI weights (flat white/black walls contribute ~0)
    w_edge: float = 0.58
    w_contrast: float = 0.24
    w_motion: float = 0.42
    roi_score_thr: float = 0.058
    hysteresis_bonus: float = 0.012
    uniform_frac_thr: float = 0.78
    fine_grid_gain_thr: float = 0.16
    motion_blend_thr: float = 0.11
    edge_dir_bias: float = 1.15
    block_75_mode: bool = False


@dataclass(frozen=True)
class NBSCMovieFrameHeader:
    """Pre-frame synchronization & variable ROI bitmap header (transmitted BEFORE scanlines)."""

    grid_mode: int = MOVIE_GRID_UNIFORM
    cb_phase: int = 0
    scene_cut: bool = False
    block_75_mode: bool = False
    ch2_detail: bool = False
    freeze_phase: int = 0
    bitmap_bits: Tuple[int, ...] = ()

    @property
    def grid_shape(self) -> Tuple[int, int]:
        """Return `(cols, rows)` tile grid dimensions (`(4, 3)` or `(8, 6)`)."""
        if int(self.grid_mode) == MOVIE_GRID_4X3:
            return (4, 3)
        if int(self.grid_mode) == MOVIE_GRID_8X6:
            return (8, 6)
        return (1, 1)

    @property
    def roi_fraction(self) -> float:
        gm = int(self.grid_mode)
        if gm in (MOVIE_GRID_UNIFORM, MOVIE_GRID_FREEZE):
            return 1.0
        if not self.bitmap_bits:
            return 0.0
        return float(sum(1 for b in self.bitmap_bits if b)) / float(len(self.bitmap_bits))

    def pack_bytes(self) -> bytes:
        gm = int(self.grid_mode) & 0x03
        ctrl = (
            (gm << 6)
            | ((int(self.cb_phase) & 0x01) << 5)
            | ((1 if self.scene_cut else 0) << 4)
            | ((1 if self.block_75_mode else 0) << 3)
            | ((1 if self.ch2_detail else 0) << 2)
            | (int(self.freeze_phase) & 0x03)
        )
        if gm == MOVIE_GRID_4X3:
            val16 = 0
            for idx in range(min(12, len(self.bitmap_bits))):
                if self.bitmap_bits[idx]:
                    val16 |= 1 << idx
            body = struct.pack("<BBH", MOVIE_PREFRAME_MAGIC, ctrl, val16)
        elif gm == MOVIE_GRID_8X6:
            b_arr = bytearray(6)
            for idx in range(min(48, len(self.bitmap_bits))):
                if self.bitmap_bits[idx]:
                    b_arr[idx >> 3] |= 1 << (idx & 7)
            body = struct.pack("<BB", MOVIE_PREFRAME_MAGIC, ctrl) + bytes(b_arr)
        else:
            body = struct.pack("<BB", MOVIE_PREFRAME_MAGIC, ctrl)
        return body + struct.pack("<H", _crc16_ccitt_local(body))

    @classmethod
    def unpack_bytes(cls, data: bytes) -> Optional["NBSCMovieFrameHeader"]:
        if not data or len(data) < 4 or data[0] != MOVIE_PREFRAME_MAGIC:
            return None
        ctrl = int(data[1])
        gm = (ctrl >> 6) & 0x03
        need_len = 6 if gm == MOVIE_GRID_4X3 else (10 if gm == MOVIE_GRID_8X6 else 4)
        if len(data) < need_len:
            return None
        body = bytes(data[: need_len - 2])
        crc_got = struct.unpack_from("<H", data, need_len - 2)[0]
        if _crc16_ccitt_local(body) != crc_got:
            return None
        bits: Tuple[int, ...] = ()
        if gm == MOVIE_GRID_4X3:
            val16 = struct.unpack_from("<H", body, 2)[0]
            bits = tuple((val16 >> idx) & 1 for idx in range(12))
        elif gm == MOVIE_GRID_8X6:
            bits = tuple((body[2 + (idx >> 3)] >> (idx & 7)) & 1 for idx in range(48))
        return cls(
            grid_mode=gm,
            cb_phase=(ctrl >> 5) & 0x01,
            scene_cut=bool((ctrl >> 4) & 0x01),
            block_75_mode=bool((ctrl >> 3) & 0x01),
            ch2_detail=bool((ctrl >> 2) & 0x01),
            freeze_phase=ctrl & 0x03,
            bitmap_bits=bits,
        )


def encode_movie_preframe_wave(
    hdr: NBSCMovieFrameHeader,
    amp: float = MOVIE_PREFRAME_AMP,
    spb: int = 2,
) -> List[float]:
    """
    Modulate `NBSCMovieFrameHeader` into an exact `176`-sample PRBS-scrambled bipolar
    NRZ waveform (`8` leading zero-guard + symbols at `spb` smp/bit (`2` standard, `3` FDM) + trailing guard).
    Compact 4-byte modes (`00`, `11`) emit two redundant copies inside the slot at `2` smp/bit.
    """
    eff_spb = max(2, min(3, int(spb)))
    pkt = hdr.pack_bytes()
    n_bits = len(pkt) * 8
    raw_bits = [(byte >> (7 - bi)) & 1 for byte in pkt for bi in range(8)]
    mask = _movie_prbs_mask(n_bits)
    scr_bits = [rb ^ mb for rb, mb in zip(raw_bits, mask)]
    a_hi = float(amp)
    a_lo = -a_hi

    out = [0.0] * MOVIE_PREFRAME_SLOT_SAMPLES
    pos = 8
    for b in scr_bits:
        val = a_hi if b else a_lo
        for di in range(eff_spb):
            if pos + di < MOVIE_PREFRAME_SLOT_SAMPLES:
                out[pos + di] = val
        pos += eff_spb

    # Modes 00 and 11 occupy 64 samples at 2 smp/bit; embed an identical backup copy at offset 80
    if len(pkt) == 4 and eff_spb == 2 and 80 + n_bits * 2 <= MOVIE_PREFRAME_SLOT_SAMPLES - 8:
        pos2 = 80
        for b in scr_bits:
            val = a_hi if b else a_lo
            out[pos2] = val
            out[pos2 + 1] = val
            pos2 += 2
    return out


def _demod_preframe_copy(
    wave_seq: Sequence[float],
    start_idx: int,
    pkt_bytes: int,
    spb: int = 2,
    wts: Optional[Tuple[float, float, float]] = None,
) -> Optional[NBSCMovieFrameHeader]:
    eff_spb = max(2, min(3, int(spb)))
    n_bits = pkt_bytes * 8
    need_end = start_idx + n_bits * eff_spb
    if start_idx < 0 or need_end > len(wave_seq):
        return None
    interior = wave_seq[start_idx:need_end]
    inv_spb = 1.0 / float(eff_spb)
    if eff_spb == 3 and wts is not None:
        w0, w1, w2 = wts
        sym_means = [
            w0 * float(interior[3 * k]) + w1 * float(interior[3 * k + 1]) + w2 * float(interior[3 * k + 2])
            for k in range(n_bits)
        ]
    else:
        sym_means = [
            sum(float(interior[eff_spb * k + di]) for di in range(eff_spb)) * inv_spb
            for k in range(n_bits)
        ]
    mask = _movie_prbs_mask(n_bits)
    dc_mean = sum(float(x) for x in interior) / float(max(1, len(interior)))
    for dc in (0.0, dc_mean):
        raw = bytearray(pkt_bytes)
        for byte_i in range(pkt_bytes):
            val = 0
            for bi in range(8):
                k = byte_i * 8 + bi
                bit = (1 if (sym_means[k] - dc) >= 0.0 else 0) ^ mask[k]
                val = (val << 1) | bit
            raw[byte_i] = val
        hdr = NBSCMovieFrameHeader.unpack_bytes(bytes(raw))
        if hdr is not None and len(hdr.pack_bytes()) == pkt_bytes:
            return hdr
    return None


def decode_movie_preframe_wave(wave_seq: Sequence[float]) -> Tuple[Optional[NBSCMovieFrameHeader], bool]:
    """
    Demodulate a `176`-sample pre-frame Movie Mode header slot with automatic length
    and symbol-rate (`2` or `3` smp/bit) detection + CRC-16 verification.
    """
    if not wave_seq or len(wave_seq) < 8 + 64:
        return None, False

    def _scan_seq(seq_vals: Sequence[float], wts: Optional[Tuple[float, float, float]] = None) -> Optional[NBSCMovieFrameHeader]:
        for spb_try in (2, 3):
            for off in (0, -1, 1):
                s0 = 8 + off
                if spb_try == 2 and len(seq_vals) >= s0 + 160:
                    hdr10 = _demod_preframe_copy(seq_vals, s0, 10, spb=2)
                    if hdr10 is not None and hdr10.grid_mode == MOVIE_GRID_8X6:
                        return hdr10
                if len(seq_vals) >= s0 + 48 * spb_try:
                    hdr6 = _demod_preframe_copy(seq_vals, s0, 6, spb=spb_try, wts=wts)
                    if hdr6 is not None and hdr6.grid_mode == MOVIE_GRID_4X3:
                        return hdr6
                if len(seq_vals) >= s0 + 32 * spb_try:
                    hdr4 = _demod_preframe_copy(seq_vals, s0, 4, spb=spb_try, wts=wts)
                    if hdr4 is not None and hdr4.grid_mode in (MOVIE_GRID_UNIFORM, MOVIE_GRID_FREEZE):
                        return hdr4
                if spb_try == 2:
                    s2 = 80 + off
                    if len(seq_vals) >= s2 + 64:
                        hdr4_bak = _demod_preframe_copy(seq_vals, s2, 4, spb=2)
                        if hdr4_bak is not None and hdr4_bak.grid_mode in (MOVIE_GRID_UNIFORM, MOVIE_GRID_FREEZE):
                            return hdr4_bak
        return None

    direct_hdr = _scan_seq(wave_seq)
    if direct_hdr is not None:
        return direct_hdr, True

    # Fallback for heavily AC-coupled / HPF-drooped cassettes: restore low-freq baseline tilt post-guard
    guard_dc = sum(float(x) for x in wave_seq[2:7]) / 5.0
    n_seq = len(wave_seq)
    for alpha in (0.015, 0.020, 0.025):
        for dc0 in (0.0, guard_dc):
            rest = [float(x) for x in wave_seq]
            acc = 0.0
            for i in range(8, n_seq):
                v = float(wave_seq[i]) - dc0
                rest[i] = v + alpha * acc
                acc += v
            for wts in ((0.15, 0.70, 0.15), None):
                h_fb = _scan_seq(rest, wts=wts)
                if h_fb is not None:
                    return h_fb, True
    return None, False


def build_roi_alpha_mask_numpy(
    hdr: Optional[NBSCMovieFrameHeader],
    height_out: int,
    width_out: int,
    np_mod: Any,
) -> Any:
    """
    Expand `hdr` (`00`/`01`/`10`/`11`) into `(height_out, width_out)` float64 `[0, 1]`
    ROI weights with a clean **2-pixel edge fade** wherever ROI tiles meet Base tiles.
    """
    np = np_mod
    H = max(1, int(height_out))
    W = max(1, int(width_out))
    if hdr is None or hdr.grid_mode in (MOVIE_GRID_UNIFORM, MOVIE_GRID_FREEZE):
        return np.ones((H, W), dtype=np.float64)

    cols, rows = hdr.grid_shape
    bits = hdr.bitmap_bits
    if len(bits) < rows * cols:
        return np.ones((H, W), dtype=np.float64)

    grid = np.asarray(bits[: rows * cols], dtype=np.float64).reshape((rows, cols))
    r_map = np.minimum(rows - 1, (np.arange(H, dtype=np.int64) * rows) // H)
    c_map = np.minimum(cols - 1, (np.arange(W, dtype=np.int64) * cols) // W)
    mask = grid[r_map[:, None], c_map[None, :]]

    # Exact 2-pixel tent feathering: 2 separable [0.25, 0.50, 0.25] passes only on boundaries
    for _ in range(2):
        if W >= 3:
            p = np.pad(mask, ((0, 0), (1, 1)), mode="edge")
            mask = 0.25 * p[:, :-2] + 0.50 * p[:, 1:-1] + 0.25 * p[:, 2:]
        if H >= 3:
            p = np.pad(mask, ((1, 1), (0, 0)), mode="edge")
            mask = 0.25 * p[:-2, :] + 0.50 * p[1:-1, :] + 0.25 * p[2:, :]
    return np.clip(mask, 0.0, 1.0)


def build_roi_alpha_mask_stdlib(
    hdr: Optional[NBSCMovieFrameHeader],
    height_out: int,
    width_out: int,
) -> List[List[float]]:
    """Pure-Python equivalent of `build_roi_alpha_mask_numpy` for zero-NumPy fallback."""
    H = max(1, int(height_out))
    W = max(1, int(width_out))
    if hdr is None or hdr.grid_mode in (MOVIE_GRID_UNIFORM, MOVIE_GRID_FREEZE):
        return [[1.0] * W for _ in range(H)]
    cols, rows = hdr.grid_shape
    bits = hdr.bitmap_bits
    if len(bits) < rows * cols:
        return [[1.0] * W for _ in range(H)]
    mask = [
        [float(bits[((y * rows) // H) * cols + ((x * cols) // W)]) for x in range(W)]
        for y in range(H)
    ]
    for _ in range(2):
        if W >= 3:
            horiz = []
            for r in range(H):
                row = mask[r]
                out_r = [0.75 * row[0] + 0.25 * row[1]]
                for c in range(1, W - 1):
                    out_r.append(0.25 * row[c - 1] + 0.50 * row[c] + 0.25 * row[c + 1])
                out_r.append(0.25 * row[-2] + 0.75 * row[-1])
                horiz.append(out_r)
            mask = horiz
        if H >= 3:
            vert = [[0.0] * W for _ in range(H)]
            for r in range(H):
                rp = mask[max(0, r - 1)]
                rc = mask[r]
                rn = mask[min(H - 1, r + 1)]
                dst = vert[r]
                for c in range(W):
                    dst[c] = 0.25 * rp[c] + 0.50 * rc[c] + 0.25 * rn[c]
            mask = vert
    return mask


class NBSCMovieAnalyzer:
    """
    Asymmetric encoder-side 2–3 frame lookahead analyzer, brightness-invariant ROI
    bitmap selector, and diagonal/75%-block checkerboard encoder.
    """

    def __init__(
        self,
        width_tx: int,
        height_tx: int,
        *,
        ch2_detail: bool = False,
        interlace: int = 2,
        config: Optional[NBSCMovieConfig] = None,
        allow_8x6: bool = True,
    ) -> None:
        self.width_tx = max(8, int(width_tx))
        self.height_tx = max(8, int(height_tx))
        self.width_hr = self.width_tx * 2
        self.ch2_detail = bool(ch2_detail)
        self.interlace = max(1, int(interlace))
        self.cfg = config if config is not None else NBSCMovieConfig()
        self.allow_8x6 = bool(allow_8x6)

        self._lookahead: Deque[Tuple[int, Any, Any, Any]] = deque(maxlen=max(2, min(3, int(self.cfg.lookahead_frames))))
        self._prev_y: Optional[Any] = None
        self._prev_roi_8x6: Optional[List[int]] = None
        self._static_run: int = 0
        self._freeze_phase: int = 0

        self.mode_counts: Dict[int, int] = {
            MOVIE_GRID_UNIFORM: 0,
            MOVIE_GRID_4X3: 0,
            MOVIE_GRID_8X6: 0,
            MOVIE_GRID_FREEZE: 0,
        }
        self.scene_cuts: int = 0
        self.roi_frac_sum: float = 0.0
        self.frames_analyzed: int = 0

    @staticmethod
    def _luma_hist16(Y_arr: Any, np_mod: Any) -> Any:
        bins = np_mod.clip((Y_arr * 15.999).astype(np_mod.int64), 0, 15).ravel()
        cnt = np_mod.bincount(bins, minlength=16).astype(np_mod.float64)
        tot = float(cnt.sum())
        return cnt / max(1.0, tot)

    @staticmethod
    def _edge_map(Y_arr: Any, np_mod: Any) -> Any:
        np = np_mod
        H, W = Y_arr.shape
        edge = np.zeros((H, W), dtype=np.float64)
        if W >= 2:
            gx = np.abs(Y_arr[:, 1:] - Y_arr[:, :-1])
            edge[:, 1:] += gx
            edge[:, :-1] += gx
        if H >= 2:
            gy = np.abs(Y_arr[1:, :] - Y_arr[:-1, :])
            edge[1:, :] += gy
            edge[:-1, :] += gy
        return edge * 0.5

    def _score_grid(
        self,
        edge_cur: Any,
        y_cur: Any,
        mot_cur: Any,
        edge_nxt: Optional[Any],
        mot_nxt: Optional[Any],
        rows: int,
        cols: int,
        np_mod: Any,
    ) -> List[float]:
        H, W = y_cur.shape
        cfg = self.cfg
        scores: List[float] = []
        for ty in range(rows):
            y0 = (ty * H) // rows
            y1 = max(y0 + 1, ((ty + 1) * H) // rows)
            for tx in range(cols):
                x0 = (tx * W) // cols
                x1 = max(x0 + 1, ((tx + 1) * W) // cols)
                e_val = float(np_mod.mean(edge_cur[y0:y1, x0:x1]))
                c_val = float(np_mod.std(y_cur[y0:y1, x0:x1]))
                m_val = float(np_mod.mean(mot_cur[y0:y1, x0:x1]))
                sc = cfg.w_edge * e_val + cfg.w_contrast * c_val + cfg.w_motion * m_val
                if edge_nxt is not None and mot_nxt is not None:
                    e_n = float(np_mod.mean(edge_nxt[y0:y1, x0:x1]))
                    m_n = float(np_mod.mean(mot_nxt[y0:y1, x0:x1]))
                    sc_n = cfg.w_edge * e_n + cfg.w_motion * m_n + cfg.w_contrast * c_val
                    sc = 0.78 * sc + 0.22 * sc_n
                scores.append(sc)
        return scores

    def _analyze_cur(
        self,
        f_idx: int,
        cur_y: Any,
        cur_cb: Any,
        cur_cr: Any,
        next_y: Optional[Any],
        np_mod: Any,
    ) -> Dict[str, Any]:
        np = np_mod
        cfg = self.cfg
        H, W_hr = cur_y.shape

        # Scene cut + forward motion detection
        scene_cut = False
        if self._prev_y is None:
            scene_cut = True
            mot_fwd = np.zeros_like(cur_y)
            mean_fwd = 1.0
            p95_fwd = 1.0
        else:
            mot_fwd = np.abs(cur_y - self._prev_y)
            mean_fwd = float(np.mean(mot_fwd))
            p95_fwd = float(np.percentile(mot_fwd, 95))
            hist_l1 = float(np.sum(np.abs(self._luma_hist16(cur_y, np) - self._luma_hist16(self._prev_y, np))))
            if mean_fwd >= cfg.scene_cut_mad_thr or hist_l1 >= cfg.scene_cut_hist_thr:
                scene_cut = True

        if next_y is not None:
            mot_nxt = np.abs(next_y - cur_y)
            mean_nxt = float(np.mean(mot_nxt))
        else:
            mot_nxt = None
            mean_nxt = mean_fwd

        if scene_cut:
            self._static_run = 0
            self._freeze_phase = 0
            self._prev_roi_8x6 = None
            self.scene_cuts += 1
        else:
            is_static_step = (
                mean_fwd <= cfg.static_mean_thr
                and p95_fwd <= cfg.static_p95_thr
                and mean_nxt <= (cfg.static_mean_thr * 1.45)
            )
            self._static_run = (self._static_run + 1) if is_static_step else 0

        edge_cur = self._edge_map(cur_y, np)
        edge_nxt = self._edge_map(next_y, np) if next_y is not None else None
        mot_comb = np.maximum(mot_fwd, mot_nxt) if (mot_nxt is not None and not scene_cut) else mot_fwd

        cb_phase = int((f_idx // self.interlace) & 1)
        freeze_phase = 0
        bitmap_bits: Tuple[int, ...] = ()

        # Choose 2-bit grid mode (`11` freeze vs `00` uniform vs `10` 8x6 vs `01` 4x3)
        if (not scene_cut) and self._static_run >= 2 and float(np.mean(edge_cur)) >= 0.008:
            grid_mode = MOVIE_GRID_FREEZE
            freeze_phase = self._freeze_phase & 0x03
            cb_phase = int((freeze_phase // self.interlace) & 1)
            self._freeze_phase = (self._freeze_phase + 1) & 0x03
        else:
            scores_8x6 = self._score_grid(edge_cur, cur_y, mot_comb, edge_nxt, mot_nxt, 6, 8, np)
            bits_8x6: List[int] = []
            prev_b = self._prev_roi_8x6
            for i, sc in enumerate(scores_8x6):
                thr = cfg.roi_score_thr - (cfg.hysteresis_bonus if (prev_b and prev_b[i]) else 0.0)
                bits_8x6.append(1 if sc >= thr else 0)
            self._prev_roi_8x6 = list(bits_8x6)
            frac_8x6 = float(sum(bits_8x6)) / 48.0

            if frac_8x6 >= cfg.uniform_frac_thr:
                grid_mode = MOVIE_GRID_UNIFORM
            else:
                # Derive matching 4x3 mask (each 4x3 block contains a 2x2 sub-block of 8x6 tiles)
                bits_4x3: List[int] = []
                for gy3 in range(3):
                    for gx4 in range(4):
                        any_on = (
                            bits_8x6[(2 * gy3) * 8 + (2 * gx4)]
                            or bits_8x6[(2 * gy3) * 8 + (2 * gx4 + 1)]
                            or bits_8x6[(2 * gy3 + 1) * 8 + (2 * gx4)]
                            or bits_8x6[(2 * gy3 + 1) * 8 + (2 * gx4 + 1)]
                        )
                        bits_4x3.append(1 if any_on else 0)
                frac_4x3 = float(sum(bits_4x3)) / 12.0
                if self.allow_8x6 and (
                    (frac_4x3 - frac_8x6) >= cfg.fine_grid_gain_thr or (0 < sum(bits_8x6) <= 10)
                ):
                    grid_mode = MOVIE_GRID_8X6
                    bitmap_bits = tuple(bits_8x6)
                else:
                    grid_mode = MOVIE_GRID_4X3
                    bitmap_bits = tuple(bits_4x3)

        hdr = NBSCMovieFrameHeader(
            grid_mode=grid_mode,
            cb_phase=cb_phase,
            scene_cut=scene_cut,
            block_75_mode=bool(self.ch2_detail and self.cfg.block_75_mode),
            ch2_detail=self.ch2_detail,
            freeze_phase=freeze_phase,
            bitmap_bits=bitmap_bits,
        )

        # Build clean area-averaged base (H_tx, W_tx) and 50% diagonal checkerboard (H_tx, W_tx)
        y_pairs = cur_y[:, : self.width_tx * 2].reshape((H, self.width_tx, 2))
        y_base = 0.5 * (y_pairs[:, :, 0] + y_pairs[:, :, 1])
        p_rows = (np.arange(H, dtype=np.int64) + int(hdr.cb_phase)) & 1
        row_idx = np.arange(H, dtype=np.int64)[:, None]
        col_idx = np.arange(self.width_tx, dtype=np.int64)[None, :]
        y_cb0 = y_pairs[row_idx, col_idx, p_rows[:, None]]

        if grid_mode in (MOVIE_GRID_UNIFORM, MOVIE_GRID_FREEZE):
            roi_tx = np.ones((H, self.width_tx), dtype=bool)
        else:
            g_cols, g_rows = hdr.grid_shape
            g_arr = np.asarray(bitmap_bits, dtype=bool).reshape((g_rows, g_cols))
            rm = np.minimum(g_rows - 1, (np.arange(H, dtype=np.int64) * g_rows) // H)
            cm = np.minimum(g_cols - 1, (np.arange(self.width_tx, dtype=np.int64) * g_cols) // self.width_tx)
            roi_tx = g_arr[rm[:, None], cm[None, :]]

        y_ch1 = np.where(roi_tx, y_cb0, y_base)
        y_ch2 = None
        if self.ch2_detail:
            y_cb1 = y_pairs[row_idx, col_idx, 1 - p_rows[:, None]]
            if hdr.block_75_mode:
                even_pairs = (np.arange(H, dtype=np.int64) & 1) == 0
                y_ch2 = np.where(roi_tx & even_pairs[:, None], y_cb1, y_base)
            else:
                y_ch2 = np.where(roi_tx, y_cb1, y_base)

        cb_tx = 0.5 * (cur_cb[:, 0 : self.width_tx * 2 : 2] + cur_cb[:, 1 : self.width_tx * 2 : 2])
        cr_tx = 0.5 * (cur_cr[:, 0 : self.width_tx * 2 : 2] + cur_cr[:, 1 : self.width_tx * 2 : 2])

        self._prev_y = cur_y
        self.mode_counts[grid_mode] = self.mode_counts.get(grid_mode, 0) + 1
        self.roi_frac_sum += hdr.roi_fraction
        self.frames_analyzed += 1

        return {
            "frame_index": f_idx,
            "header": hdr,
            "Y_ch1": y_ch1,
            "Y_ch2": y_ch2,
            "Cb_tx": cb_tx,
            "Cr_tx": cr_tx,
        }

    def push_hr_frame(
        self,
        f_idx: int,
        Y_hr: Any,
        Cb_hr: Any,
        Cr_hr: Any,
        np_mod: Any,
    ) -> Optional[Dict[str, Any]]:
        """Push one `(H_tx, 2*W_tx)` frame into the lookahead queue; emit when next frame arrives."""
        self._lookahead.append((int(f_idx), Y_hr, Cb_hr, Cr_hr))
        if len(self._lookahead) < 2:
            return None
        if len(self._lookahead) == 2 and self.cfg.lookahead_frames >= 3:
            return None
        cur_idx, cur_y, cur_cb, cur_cr = self._lookahead[0]
        next_y = self._lookahead[1][1]
        self._lookahead.popleft()
        return self._analyze_cur(cur_idx, cur_y, cur_cb, cur_cr, next_y, np_mod)

    def flush(self, np_mod: Any) -> List[Dict[str, Any]]:
        """Drain remaining lookahead frames cleanly at EOF."""
        out: List[Dict[str, Any]] = []
        while self._lookahead:
            cur_idx, cur_y, cur_cb, cur_cr = self._lookahead.popleft()
            next_y = self._lookahead[0][1] if self._lookahead else None
            out.append(self._analyze_cur(cur_idx, cur_y, cur_cb, cur_cr, next_y, np_mod))
        return out


class NBSCMovieCompositor:
    """
    Lightweight real-time decoder-side compositor for Movie Mode.

    Reconstructs `(H_tx, 2*W_tx)` frames from Ch 1 (+ optional Ch 2 detail) and
    the pre-frame `NBSCMovieFrameHeader`:
      - Base tiles: anti-aliased linear `2x` upscaling + motion-adaptive deinterlace.
      - ROI tiles: edge-directed 4-neighbor diagonal checkerboard blending (or full
        static pixel weaving on Mode `11` / Ch 2 detail).
      - Tile seams: smooth **2-pixel edge fade** wherever ROI meets Base.
    """

    def __init__(
        self,
        stream_header: Any,
        use_numpy: Optional[bool] = None,
        config: Optional[NBSCMovieConfig] = None,
        restore_dar: bool = True,
    ) -> None:
        self.header = stream_header
        self.geom = stream_header.derived_geometry()
        self.cfg = config if config is not None else NBSCMovieConfig()
        self.restore_dar = bool(restore_dar)
        self.frame_count = 0

        np_mod = None
        if use_numpy is None or use_numpy:
            try:
                import numpy as np
                np_mod = np
            except ImportError:
                np_mod = None
        self._np = np_mod
        self.backend = "numpy" if np_mod is not None else "stdlib"

        H = self.geom.height
        W_tx = self.geom.width
        W_hr = W_tx * 2
        self.width_tx = W_tx
        self.width_hr = W_hr
        self.height = H
        self.output_width = W_hr
        self.output_height = (
            int(stream_header.movie_dar_height(restore_dar=self.restore_dar))
            if hasattr(stream_header, "movie_dar_height")
            else H
        )

        if np_mod is not None:
            self.Y_tx_buf = np_mod.full((H, W_tx), 0.5, dtype=np_mod.float64)
            self.prev_Y_tx = np_mod.full((H, W_tx), 0.5, dtype=np_mod.float64)
            self.stale_delta_tx = np_mod.zeros((H, W_tx), dtype=np_mod.float64)
            self.row_has_data = np_mod.zeros(H, dtype=bool)
            self.has_prev_tx = np_mod.zeros(H, dtype=bool)

            self.Y_cb_grid = np_mod.full((H, W_hr), 0.5, dtype=np_mod.float64)
            self.cb_grid_age = np_mod.full((H, W_hr), 99, dtype=np_mod.int32)
            self.prev_Y_hr = np_mod.full((H, W_hr), 0.5, dtype=np_mod.float64)

            self.Cb_buf = np_mod.full((H, W_tx), 0.5, dtype=np_mod.float64)
            self.Cr_buf = np_mod.full((H, W_tx), 0.5, dtype=np_mod.float64)
        else:
            self.Y_tx_buf = [[0.5] * W_tx for _ in range(H)]
            self.Y_cb_grid = [[0.5] * W_hr for _ in range(H)]
            self.Cb_buf = [[0.5] * W_tx for _ in range(H)]
            self.Cr_buf = [[0.5] * W_tx for _ in range(H)]
            self.row_has_data = [False] * H

    @staticmethod
    def _upsample_base_x2_numpy(Y_tx: Any, np_mod: Any) -> Any:
        np = np_mod
        H, W = Y_tx.shape
        out = np.empty((H, W * 2), dtype=np.float64)
        if W <= 1:
            out[:] = Y_tx[:, :1]
            return out
        yl = np.pad(Y_tx[:, :-1], ((0, 0), (1, 0)), mode="edge")
        yr = np.pad(Y_tx[:, 1:], ((0, 0), (0, 1)), mode="edge")
        out[:, 0::2] = 0.25 * yl + 0.75 * Y_tx
        out[:, 1::2] = 0.75 * Y_tx + 0.25 * yr
        return out

    @staticmethod
    def _upsample_chroma_x2_numpy(C_tx: Any, np_mod: Any) -> Any:
        np = np_mod
        H, W = C_tx.shape
        out = np.empty((H, W * 2), dtype=np.float64)
        if W <= 1:
            out[:] = C_tx[:, :1]
            return out
        out[:, 0::2] = C_tx
        out[:, 1 : W * 2 - 1 : 2] = 0.5 * (C_tx[:, :-1] + C_tx[:, 1:])
        out[:, -1] = C_tx[:, -1]
        return out

    @staticmethod
    def _light_vertical_blend_numpy(
        plane: Any,
        np_mod: Any,
        *,
        base_w: float = 0.16,
        comb_w: float = 0.25,
        mono_w: float = 0.06,
    ) -> Any:
        """
        Automatic directional 3-tap vertical blend pass.
        Cancels 1-pixel alternating scanline/checkerboard oscillations (`comb_w=0.25` -> `[0.25, 0.50, 0.25]`)
        while keeping monotonic horizontal edges sharp (`mono_w=0.06`).
        """
        np = np_mod
        if plane.shape[0] < 3:
            return plane
        up = np.pad(plane[:-1, :], ((1, 0), (0, 0)), mode="edge")
        dn = np.pad(plane[1:, :], ((0, 1), (0, 0)), mode="edge")
        d_up = plane - up
        d_dn = plane - dn
        is_comb = (d_up * d_dn) > 0.0
        osc_mag = np.clip(np.minimum(np.abs(d_up), np.abs(d_dn)) / 0.035, 0.0, 1.0)
        w_comb_eff = base_w + (comb_w - base_w) * osc_mag
        w = np.where(is_comb, w_comb_eff, mono_w)
        return (1.0 - 2.0 * w) * plane + w * (up + dn)

    @staticmethod
    def _vertical_upscale_bicubic_numpy(img_hwc: Any, target_h: int, np_mod: Any) -> Any:
        """Catmull-Rom bicubic vertical interpolation from `(H, W, C)` to `(target_h, W, C)`."""
        np = np_mod
        H = img_hwc.shape[0]
        if target_h <= H or H < 2:
            return img_hwc
        y_pos = (np.arange(target_h, dtype=np.float64) + 0.5) * (float(H) / float(target_h)) - 0.5
        y_pos = np.clip(y_pos, 0.0, float(H - 1))
        i1 = np.floor(y_pos).astype(np.int64)
        t = (y_pos - i1.astype(np.float64))[:, None, None]
        i0 = np.clip(i1 - 1, 0, H - 1)
        i2 = np.clip(i1 + 1, 0, H - 1)
        i3 = np.clip(i1 + 2, 0, H - 1)

        p0 = img_hwc[i0]
        p1 = img_hwc[i1]
        p2 = img_hwc[i2]
        p3 = img_hwc[i3]
        t2 = t * t
        t3 = t2 * t
        return 0.5 * (
            2.0 * p1
            + (-p0 + p2) * t
            + (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3) * t2
            + (-p0 + 3.0 * p1 - 3.0 * p2 + p3) * t3
        )

    @staticmethod
    def _light_vertical_blend_stdlib(
        grid: Sequence[Sequence[float]],
        *,
        base_w: float = 0.16,
        comb_w: float = 0.25,
        mono_w: float = 0.06,
    ) -> List[List[float]]:
        """Pure-stdlib directional 3-tap vertical blend pass."""
        H = len(grid)
        if H < 3:
            return [list(r) for r in grid]
        W = len(grid[0])
        out: List[List[float]] = []
        for r in range(H):
            ru = grid[max(0, r - 1)]
            rc = grid[r]
            rd = grid[min(H - 1, r + 1)]
            row_o = [0.0] * W
            for x in range(W):
                vc = rc[x]
                du = vc - ru[x]
                dd = vc - rd[x]
                if du * dd > 0.0:
                    mag = min(1.0, min(abs(du), abs(dd)) / 0.035)
                    w = base_w + (comb_w - base_w) * mag
                else:
                    w = mono_w
                row_o[x] = (1.0 - 2.0 * w) * vc + w * (ru[x] + rd[x])
            out.append(row_o)
        return out

    @staticmethod
    def _pal_comb_numpy(buf: Any, valid_rows: Sequence[int], np_mod: Any) -> Any:
        """Zero-phase PAL-180° adjacent-line chroma comb over same-component rows (`r-2, r, r+2`)."""
        if len(valid_rows) < 2:
            return buf
        valid_set = set(valid_rows)
        out = buf.copy()
        for r in valid_rows:
            has_p = (r - 2) in valid_set
            has_n = (r + 2) in valid_set
            if has_p and has_n:
                out[r] = 0.25 * buf[r - 2] + 0.50 * buf[r] + 0.25 * buf[r + 2]
            elif has_p:
                out[r] = 0.50 * (buf[r - 2] + buf[r])
            elif has_n:
                out[r] = 0.50 * (buf[r + 2] + buf[r])
        return out

    @staticmethod
    def _pal_comb_stdlib(buf: Sequence[Sequence[float]], valid_rows: Sequence[int]) -> List[List[float]]:
        """Pure-stdlib zero-phase PAL-180° chroma comb."""
        if len(valid_rows) < 2:
            return [list(row) for row in buf]
        valid_set = set(valid_rows)
        out = [list(row) for row in buf]
        for r in valid_rows:
            has_p = (r - 2) in valid_set
            has_n = (r + 2) in valid_set
            if has_p and has_n:
                rp, rc, rn = buf[r - 2], buf[r], buf[r + 2]
                out[r] = [0.25 * rp[i] + 0.50 * rc[i] + 0.25 * rn[i] for i in range(len(rc))]
            elif has_p or has_n:
                nb = buf[r - 2 if has_p else r + 2]
                rc = buf[r]
                out[r] = [0.50 * (nb[i] + rc[i]) for i in range(len(rc))]
        return out

    def push_movie_field_rgb_bytes(
        self,
        ch_records: Sequence[Tuple[int, List[int], Any, Any, Any]],
        movie_hdr: Optional[NBSCMovieFrameHeader] = None,
    ) -> bytes:
        res = self.push_movie_field_u8(ch_records, movie_hdr=movie_hdr)
        return bytes(res) if isinstance(res, (bytes, bytearray)) else res.tobytes()

    def push_movie_field_u8(
        self,
        ch_records: Sequence[Tuple[int, List[int], Any, Any, Any]],
        movie_hdr: Optional[NBSCMovieFrameHeader] = None,
    ) -> Any:
        if self._np is None:
            return self._push_stdlib(ch_records, movie_hdr=movie_hdr)

        np = self._np
        H = self.height
        W_tx = self.width_tx
        W_hr = self.width_hr
        tw = self.geom.tw
        n_tiles = self.geom.n_tiles
        color = bool(self.header.color)
        interlace = max(1, int(self.header.interlace))

        hdr = movie_hdr if movie_hdr is not None else NBSCMovieFrameHeader(grid_mode=MOVIE_GRID_UNIFORM)
        if hdr.scene_cut:
            self.cb_grid_age[:] = 99
            self.stale_delta_tx[:] = 0.0
            self.row_has_data[:] = False
            self.has_prev_tx[:] = False

        fresh_mask = np.zeros(H, dtype=bool)
        fresh_tx = self.Y_tx_buf.copy()
        cur_delta_tx = np.zeros((H, W_tx), dtype=np.float64)

        rec0 = ch_records[0]
        rec1 = ch_records[1] if (hdr.ch2_detail and len(ch_records) >= 2) else None

        # Age stale diagonal samples by +1 field; freeze Mode 11 preserves age cleanly
        self.cb_grid_age = np.minimum(99, self.cb_grid_age + 1)

        _fi, rows_ch, Y_rows0, C_rows0, valid_tile0 = rec0
        for r_local, r_abs in enumerate(rows_ch):
            p_row = (int(r_abs) + int(hdr.cb_phase)) & 1
            for ti in range(n_tiles):
                x0, x1 = ti * tw, (ti + 1) * tw
                v0 = bool(valid_tile0[r_local][ti])
                if v0:
                    seg0 = Y_rows0[r_local][x0:x1]
                    if self.row_has_data[r_abs]:
                        d_s = np.abs(seg0 - self.Y_tx_buf[r_abs, x0:x1])
                        cur_delta_tx[r_abs, x0:x1] = d_s
                        self.stale_delta_tx[r_abs, x0:x1] = d_s
                        self.has_prev_tx[r_abs] = True
                    fresh_tx[r_abs, x0:x1] = seg0
                    # Write exact diagonal checkerboard samples from Channel 1 into HR grid
                    self.Y_cb_grid[r_abs, 2 * x0 + p_row : 2 * x1 : 2] = seg0
                    self.cb_grid_age[r_abs, 2 * x0 + p_row : 2 * x1 : 2] = 0
                    if color:
                        if r_abs % 2 == 0:
                            self.Cb_buf[r_abs, x0:x1] = C_rows0[r_local][x0:x1]
                        else:
                            self.Cr_buf[r_abs, x0:x1] = C_rows0[r_local][x0:x1]
                    fresh_mask[r_abs] = True
                    self.row_has_data[r_abs] = True
                elif self.has_prev_tx[r_abs]:
                    fresh_tx[r_abs, x0:x1] = self.prev_Y_tx[r_abs, x0:x1]

                if rec1 is not None and r_local < len(rec1[1]):
                    Y_rows1, valid_tile1 = rec1[2], rec1[4]
                    if ti < len(valid_tile1[r_local]) and bool(valid_tile1[r_local][ti]):
                        seg1 = Y_rows1[r_local][x0:x1]
                        k_local = r_abs // interlace
                        if (not hdr.block_75_mode) or ((k_local & 1) == 0):
                            self.Y_cb_grid[r_abs, 2 * x0 + (1 - p_row) : 2 * x1 : 2] = seg1
                            self.cb_grid_age[r_abs, 2 * x0 + (1 - p_row) : 2 * x1 : 2] = 0

        # Fill missing initial rows spatially
        for r in range(H):
            if not self.row_has_data[r]:
                pr = next((k for k in range(r - 1, -1, -1) if fresh_mask[k] or self.row_has_data[k]), None)
                nr = next((k for k in range(r + 1, H) if fresh_mask[k] or self.row_has_data[k]), None)
                if pr is not None and nr is not None:
                    wp = float(nr - r) / float(nr - pr)
                    fresh_tx[r] = wp * fresh_tx[pr] + (1.0 - wp) * fresh_tx[nr]
                elif pr is not None:
                    fresh_tx[r] = fresh_tx[pr]
                elif nr is not None:
                    fresh_tx[r] = fresh_tx[nr]

        # Base frame luma reconstruction with motion-adaptive deinterlacing
        Y_base_tx = fresh_tx.copy()
        if interlace > 1 and self.frame_count > 0:
            fresh_idx = np.flatnonzero(fresh_mask)
            if len(fresh_idx) >= 2:
                for r in range(H):
                    if fresh_mask[r]:
                        continue
                    pr = max((k for k in fresh_idx if k < r), default=None)
                    nr = min((k for k in fresh_idx if k > r), default=None)
                    if pr is not None and nr is not None:
                        y_u, y_d = fresh_tx[pr], fresh_tx[nr]
                        alpha = float(r - pr) / float(nr - pr)
                        spat = (1.0 - alpha) * y_u + alpha * y_d
                        yw = fresh_tx[r]
                        comb_exc = np.maximum(0.0, np.maximum(np.minimum(y_u, y_d) - yw, yw - np.maximum(y_u, y_d)))
                        temp_m = np.maximum(np.minimum(cur_delta_tx[pr], cur_delta_tx[nr]), self.stale_delta_tx[r] if self.has_prev_tx[r] else comb_exc)
                        bm = np.clip((temp_m - 0.14) / 0.08, 0.0, 1.0) * np.clip((comb_exc - 0.025) / 0.03, 0.0, 1.0)
                        Y_base_tx[r] = bm * spat + (1.0 - bm) * yw

        Y_base_hr = self._upsample_base_x2_numpy(Y_base_tx, np)

        # Edge-directed 4-neighbor diagonal checkerboard reconstruction (+ Mode 11 freeze persistence)
        Y_roi_hr = self.Y_cb_grid.copy()
        mot_hr = np.repeat(cur_delta_tx, 2, axis=1)
        if interlace > 1:
            mot_pad = np.pad(mot_hr, ((1, 1), (0, 0)), mode="edge")
            mot_hr = np.maximum(mot_hr, np.minimum(mot_pad[:-2, :], mot_pad[2:, :]))

        if hdr.grid_mode == MOVIE_GRID_FREEZE:
            measured_mask = (self.cb_grid_age == 0) | (
                (self.cb_grid_age <= (2 * interlace)) & (mot_hr < 0.045)
            )
        else:
            measured_mask = (self.cb_grid_age == 0) | (
                (self.cb_grid_age <= interlace) & (mot_hr < 0.022)
            )
            if interlace > 1:
                measured_mask = measured_mask | (
                    (~fresh_mask)[:, None] & (self.cb_grid_age == 1) & (mot_hr < 0.08)
                )

        # Pass 1: directional checkerboard interpolation using measured/recent pixels
        if self.frame_count > 0 and W_hr >= 3 and H >= 3:
            hr_L = np.pad(Y_roi_hr[:, :-1], ((0, 0), (1, 0)), mode="edge")
            hr_R = np.pad(Y_roi_hr[:, 1:], ((0, 0), (0, 1)), mode="edge")
            hr_U = np.pad(Y_roi_hr[:-1, :], ((1, 0), (0, 0)), mode="edge")
            hr_D = np.pad(Y_roi_hr[1:, :], ((0, 1), (0, 0)), mode="edge")

            grad_h = np.abs(hr_L - hr_R)
            grad_v = np.abs(hr_U - hr_D)
            avg_h = 0.5 * (hr_L + hr_R)
            avg_v = 0.5 * (hr_U + hr_D)

            vert_trust = np.clip(1.0 - (mot_hr - 0.04) / max(0.02, float(self.cfg.motion_blend_thr)), 0.0, 1.0)
            valid_nbr = (self.cb_grid_age <= interlace) & self.row_has_data[:, None]
            vn_pad = np.pad(valid_nbr, ((1, 1), (0, 0)), mode="edge")
            vert_valid = vn_pad[:-2, :] & vn_pad[2:, :]
            vert_trust *= vert_valid.astype(np.float64)

            denom = grad_h + grad_v + 1e-4
            w_h_edge = (grad_v * float(self.cfg.edge_dir_bias)) / (denom + 0.15 * grad_v)
            w_h = np.clip(w_h_edge + (1.0 - w_h_edge) * (1.0 - vert_trust), 0.25, 1.0)
            interp_cb = w_h * avg_h + (1.0 - w_h) * avg_v
            Y_roi_hr = np.where(measured_mask, Y_roi_hr, interp_cb)
        elif W_hr >= 3 and H >= 3:
            hr_L = np.pad(Y_roi_hr[:, :-1], ((0, 0), (1, 0)), mode="edge")
            hr_R = np.pad(Y_roi_hr[:, 1:], ((0, 0), (0, 1)), mode="edge")
            interp_h = 0.5 * (hr_L + hr_R)
            Y_roi_hr = np.where(measured_mask, Y_roi_hr, interp_h)

        # Fill missing initial/scene-cut rows in Y_roi_hr vertically from fresh rows
        if not np.all(self.row_has_data):
            for r in range(H):
                if not self.row_has_data[r]:
                    pr = next((k for k in range(r - 1, -1, -1) if self.row_has_data[k]), None)
                    nr = next((k for k in range(r + 1, H) if self.row_has_data[k]), None)
                    if pr is not None and nr is not None:
                        wp = float(nr - r) / float(nr - pr)
                        Y_roi_hr[r] = wp * Y_roi_hr[pr] + (1.0 - wp) * Y_roi_hr[nr]
                    elif pr is not None:
                        Y_roi_hr[r] = Y_roi_hr[pr]
                    elif nr is not None:
                        Y_roi_hr[r] = Y_roi_hr[nr]

        # Pass 2: post-Pass-1 neighbor envelope clamp on non-fresh pixels + fast-motion stale blend
        if self.frame_count > 0 and W_hr >= 3 and H >= 3:
            nL = np.pad(Y_roi_hr[:, :-1], ((0, 0), (1, 0)), mode="edge")
            nR = np.pad(Y_roi_hr[:, 1:], ((0, 0), (0, 1)), mode="edge")
            nU = np.pad(Y_roi_hr[:-1, :], ((1, 0), (0, 0)), mode="edge")
            nD = np.pad(Y_roi_hr[1:, :], ((0, 1), (0, 0)), mode="edge")
            has_v = np.pad(self.row_has_data, (1, 1), mode="edge")
            vv2 = (has_v[:-2] & has_v[2:])[:, None]
            lo_lr = np.minimum(nL, nR)
            hi_lr = np.maximum(nL, nR)
            lo_env = np.where(vv2, np.minimum(lo_lr, np.minimum(nU, nD)), lo_lr) - 0.025
            hi_env = np.where(vv2, np.maximum(hi_lr, np.maximum(nU, nD)), hi_lr) + 0.025
            if hdr.grid_mode == MOVIE_GRID_FREEZE:
                stale_cb = (self.cb_grid_age > 0) & (mot_hr >= 0.025)
            else:
                stale_cb = self.cb_grid_age > 0
            Y_roi_hr = np.where(stale_cb, np.clip(Y_roi_hr, lo_env, hi_env), Y_roi_hr)
            if interlace > 1 and hdr.grid_mode != MOVIE_GRID_FREEZE:
                stale_mot = np.clip((mot_hr - 0.09) / 0.08, 0.0, 1.0) * (~fresh_mask)[:, None].astype(np.float64)
                Y_roi_hr = stale_mot * Y_base_hr + (1.0 - stale_mot) * Y_roi_hr

        # Automatic light vertical blend pass on ROI checkerboard plane
        if hdr.grid_mode == MOVIE_GRID_FREEZE:
            Y_roi_hr = self._light_vertical_blend_numpy(Y_roi_hr, np, base_w=0.10, comb_w=0.18, mono_w=0.04)
        else:
            Y_roi_hr = self._light_vertical_blend_numpy(Y_roi_hr, np, base_w=0.16, comb_w=0.25, mono_w=0.06)

        # Blend ROI plane and Base plane with exact 2-pixel feathered edge transition
        alpha_roi = build_roi_alpha_mask_numpy(hdr, H, W_hr, np)
        Y_disp_hr = np.clip(alpha_roi * Y_roi_hr + (1.0 - alpha_roi) * Y_base_hr, 0.0, 1.0)
        if interlace > 1 and hdr.grid_mode != MOVIE_GRID_FREEZE:
            Y_disp_hr = np.clip(
                self._light_vertical_blend_numpy(Y_disp_hr, np, base_w=0.14, comb_w=0.25, mono_w=0.05),
                0.0,
                1.0,
            )

        # Chroma vertical interpolation + PAL-180 comb + 2x horizontal upsampling
        if color:
            even_v = [r for r in range(0, H, 2) if self.row_has_data[r]]
            odd_v = [r for r in range(1, H, 2) if self.row_has_data[r]]
            pal_alt = bool(getattr(self.header, "pal_chroma_alt", False))
            cb_src = self._pal_comb_numpy(self.Cb_buf, even_v, np) if pal_alt else self.Cb_buf
            cr_src = self._pal_comb_numpy(self.Cr_buf, odd_v, np) if pal_alt else self.Cr_buf
            Cb_out = cb_src.copy()
            Cr_out = cr_src.copy()
            for r in range(H):
                if even_v and not (r % 2 == 0 and self.row_has_data[r]):
                    pr = max((k for k in even_v if k <= r), default=None)
                    nr = min((k for k in even_v if k >= r), default=None)
                    if pr is not None and nr is not None and pr != nr:
                        a = float(r - pr) / float(nr - pr)
                        Cb_out[r] = (1.0 - a) * cb_src[pr] + a * cb_src[nr]
                    elif pr is not None:
                        Cb_out[r] = cb_src[pr]
                    elif nr is not None:
                        Cb_out[r] = cb_src[nr]
                if odd_v and not (r % 2 == 1 and self.row_has_data[r]):
                    pr = max((k for k in odd_v if k <= r), default=None)
                    nr = min((k for k in odd_v if k >= r), default=None)
                    if pr is not None and nr is not None and pr != nr:
                        a = float(r - pr) / float(nr - pr)
                        Cr_out[r] = (1.0 - a) * cr_src[pr] + a * cr_src[nr]
                    elif pr is not None:
                        Cr_out[r] = cr_src[pr]
                    elif nr is not None:
                        Cr_out[r] = cr_src[nr]
            Cb_hr = self._upsample_chroma_x2_numpy(Cb_out, np) - 0.5
            Cr_hr = self._upsample_chroma_x2_numpy(Cr_out, np) - 0.5
            Cb_hr, Cr_hr = apply_black_level_chroma_coring_numpy(Y_disp_hr, Cb_hr, Cr_hr, np)
            R = Y_disp_hr + 1.402 * Cr_hr
            G = Y_disp_hr - 0.344136 * Cb_hr - 0.714136 * Cr_hr
            B = Y_disp_hr + 1.772 * Cb_hr
            rgb_f = np.stack([R, G, B], axis=-1)
        else:
            rgb_f = np.stack([Y_disp_hr, Y_disp_hr, Y_disp_hr], axis=-1)

        if self.output_height > H:
            rgb_f = self._vertical_upscale_bicubic_numpy(rgb_f, self.output_height, np)
        rgb_u8 = np.clip(np.round(rgb_f * 255.0), 0, 255).astype(np.uint8)

        self.prev_Y_tx[fresh_mask] = self.Y_tx_buf[fresh_mask]
        self.Y_tx_buf[fresh_mask] = fresh_tx[fresh_mask]
        self.prev_Y_hr[:] = Y_disp_hr
        self.frame_count += 1
        return np.ascontiguousarray(rgb_u8)

    def _push_stdlib(
        self,
        ch_records: Sequence[Tuple[int, List[int], Any, Any, Any]],
        movie_hdr: Optional[NBSCMovieFrameHeader] = None,
    ) -> bytes:
        H = self.height
        W_tx = self.width_tx
        W_hr = self.width_hr
        tw = self.geom.tw
        n_tiles = self.geom.n_tiles
        hdr = movie_hdr if movie_hdr is not None else NBSCMovieFrameHeader(grid_mode=MOVIE_GRID_UNIFORM)
        if hdr.scene_cut:
            self.row_has_data = [False] * H
        _fi, rows_ch, Y_rows0, C_rows0, valid_tile0 = ch_records[0]
        rec1 = ch_records[1] if (hdr.ch2_detail and len(ch_records) >= 2) else None

        for r_local, r_abs in enumerate(rows_ch):
            p_row = (int(r_abs) + int(hdr.cb_phase)) & 1
            for ti in range(n_tiles):
                x0, x1 = ti * tw, (ti + 1) * tw
                if bool(valid_tile0[r_local][ti]):
                    seg = Y_rows0[r_local][x0:x1]
                    for j in range(tw):
                        tx_i = x0 + j
                        v = float(seg[j])
                        self.Y_tx_buf[r_abs][tx_i] = v
                        self.Y_cb_grid[r_abs][2 * tx_i + p_row] = v
                        if rec1 is not None and r_local < len(rec1[1]) and bool(rec1[4][r_local][ti]):
                            self.Y_cb_grid[r_abs][2 * tx_i + (1 - p_row)] = float(rec1[2][r_local][tx_i])
                        else:
                            self.Y_cb_grid[r_abs][2 * tx_i + (1 - p_row)] = v
                    if self.header.color:
                        buf = self.Cb_buf if (r_abs % 2 == 0) else self.Cr_buf
                        c_seg = C_rows0[r_local][x0:x1]
                        for j in range(tw):
                            buf[r_abs][x0 + j] = float(c_seg[j])
                    self.row_has_data[r_abs] = True

        for r in range(H):
            if not self.row_has_data[r]:
                src_r = next((k for k in range(r - 1, -1, -1) if self.row_has_data[k]), None)
                if src_r is None:
                    src_r = next((k for k in range(r + 1, H) if self.row_has_data[k]), None)
                if src_r is not None:
                    self.Y_tx_buf[r] = list(self.Y_tx_buf[src_r])
                    self.Y_cb_grid[r] = list(self.Y_cb_grid[src_r])

        pal_alt = bool(self.header.color and getattr(self.header, "pal_chroma_alt", False))
        even_v_s = [r for r in range(0, H, 2) if self.row_has_data[r]]
        odd_v_s = [r for r in range(1, H, 2) if self.row_has_data[r]]
        cb_src_s = self._pal_comb_stdlib(self.Cb_buf, even_v_s) if pal_alt else self.Cb_buf
        cr_src_s = self._pal_comb_stdlib(self.Cr_buf, odd_v_s) if pal_alt else self.Cr_buf

        cb_grid_blend = self._light_vertical_blend_stdlib(self.Y_cb_grid, base_w=0.14, comb_w=0.25, mono_w=0.05)
        alpha_mask = build_roi_alpha_mask_stdlib(hdr, H, W_hr)
        rows_rgb: List[List[Tuple[int, int, int]]] = []
        for r in range(H):
            y_row_tx = self.Y_tx_buf[r]
            y_row_cb = cb_grid_blend[r]
            a_row = alpha_mask[r]
            cb_v = cb_src_s[r if r % 2 == 0 else max(0, r - 1)]
            cr_v = cr_src_s[r if r % 2 == 1 else min(H - 1, r + 1)]
            row_px: List[Tuple[int, int, int]] = []
            for x in range(W_hr):
                tx_i = min(W_tx - 1, x // 2)
                yb = y_row_tx[tx_i]
                yr = y_row_cb[x]
                yv = a_row[x] * yr + (1.0 - a_row[x]) * yb
                if self.header.color:
                    cb, cr = apply_black_level_chroma_coring_scalar(yv, cb_v[tx_i] - 0.5, cr_v[tx_i] - 0.5)
                    rr = int(max(0.0, min(255.0, round((yv + 1.402 * cr) * 255.0))))
                    gg = int(max(0.0, min(255.0, round((yv - 0.344136 * cb - 0.714136 * cr) * 255.0))))
                    bb = int(max(0.0, min(255.0, round((yv + 1.772 * cb) * 255.0))))
                else:
                    rr = gg = bb = int(max(0.0, min(255.0, round(yv * 255.0))))
                row_px.append((rr, gg, bb))
            rows_rgb.append(row_px)

        out_h = self.output_height if self.output_height > H else H
        out = bytearray(out_h * W_hr * 3)
        pos = 0
        for oy in range(out_h):
            if out_h == H:
                for rr, gg, bb in rows_rgb[oy]:
                    out[pos] = rr
                    out[pos + 1] = gg
                    out[pos + 2] = bb
                    pos += 3
            else:
                sy = max(0.0, min(float(H - 1), (oy + 0.5) * (float(H) / float(out_h)) - 0.5))
                i0 = int(sy)
                i1 = min(H - 1, i0 + 1)
                frac = sy - float(i0)
                inv_f = 1.0 - frac
                r0 = rows_rgb[i0]
                r1 = rows_rgb[i1]
                for x in range(W_hr):
                    c0 = r0[x]
                    c1 = r1[x]
                    out[pos] = int(round(inv_f * c0[0] + frac * c1[0]))
                    out[pos + 1] = int(round(inv_f * c0[1] + frac * c1[1]))
                    out[pos + 2] = int(round(inv_f * c0[2] + frac * c1[2]))
                    pos += 3
        self.frame_count += 1
        return bytes(out)
