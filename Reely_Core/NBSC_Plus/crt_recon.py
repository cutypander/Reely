#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CRT 160x120 -> 480x360 post-processor with low-luma chroma coring and tile early-exit.

Pure stdlib at import time; loads NumPy/SciPy lazily via `_load_nbsc_dsp_backends()`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

from Reely_Core.NBSC_Plus.nbsc_codec import _load_nbsc_dsp_backends


@dataclass
class CRTReconConfig:
    """Tuning parameters for 3x Lanczos CRT reconstruction and dark chroma coring."""

    src_w: int = 160
    src_h: int = 120
    out_scale: int = 3
    grid_cols: int = 8
    grid_rows: int = 6
    halo_src_px: int = 2

    lanczos_a: int = 3

    dark_y_lo: float = 0.06
    dark_y_hi: float = 0.21
    dark_chroma_core_thr: float = 0.075
    dark_chroma_desat_floor: float = 0.15

    usm_sigma: float = 1.05
    usm_amount: float = 0.24
    usm_noise_thr: float = 0.022

    phosphor_taps: Tuple[float, float, float] = (0.0, 1.0, 0.0)
    scanline_depth: float = 0.0


def _lanczos_kernel(np_mod: Any, x: Any, a: int = 3) -> Any:
    ax = np_mod.abs(x)
    out = np_mod.zeros_like(x, dtype=np_mod.float32)
    mask0 = ax < 1e-6
    mask1 = (~mask0) & (ax < float(a))
    out[mask0] = 1.0
    if np_mod.any(mask1):
        xm = np_mod.pi * x[mask1]
        out[mask1] = ((a * np_mod.sin(xm) * np_mod.sin(xm / a)) / (xm * xm)).astype(np_mod.float32)
    return out


def build_lanczos_matrix(in_len: int, out_len: int, a: int = 3) -> Any:
    """Build normalized 1D separable Lanczos resampling matrix `(out_len, in_len)`."""
    np_mod, _, _ = _load_nbsc_dsp_backends()
    scale = float(out_len) / float(in_len)
    src_pos = (np_mod.arange(out_len, dtype=np_mod.float32) + 0.5) / scale - 0.5
    src_idx = np_mod.arange(in_len, dtype=np_mod.float32)[None, :]
    diff = src_pos[:, None] - src_idx
    w = _lanczos_kernel(np_mod, diff, a=a)
    row_sum = np_mod.sum(w, axis=1, keepdims=True)
    row_sum = np_mod.where(np_mod.abs(row_sum) < 1e-8, 1.0, row_sum)
    return (w / row_sum).astype(np_mod.float32)


def apply_low_luma_chroma_coring(
    rgb_in: Any,
    cfg: Optional[CRTReconConfig] = None,
) -> Any:
    """Suppress dark-row high-frequency chroma grain while preserving dark regional colors and UI edges."""
    np_mod, _, sp_ndimage = _load_nbsc_dsp_backends()
    c = cfg or CRTReconConfig()
    arr = np_mod.asarray(rgb_in)
    if arr.dtype == np_mod.uint8:
        rgb = arr.astype(np_mod.float32) / 255.0
    else:
        rgb = np_mod.clip(arr.astype(np_mod.float32), 0.0, 1.0)

    r_ch = rgb[:, :, 0]
    g_ch = rgb[:, :, 1]
    b_ch = rgb[:, :, 2]

    y = 0.299 * r_ch + 0.587 * g_ch + 0.114 * b_ch
    cb = -0.168736 * r_ch - 0.331264 * g_ch + 0.500 * b_ch
    cr = 0.500 * r_ch - 0.418688 * g_ch - 0.081312 * b_ch

    # Preserve coherent regional color (dark indigo shadows, crimson blood) and denoise 3x3 HF chroma speckles
    cb_lp = sp_ndimage.uniform_filter(cb, size=3, mode="nearest")
    cr_lp = sp_ndimage.uniform_filter(cr, size=3, mode="nearest")
    cb_hf = cb - cb_lp
    cr_hf = cr - cr_lp

    denom = max(float(c.dark_y_hi - c.dark_y_lo), 1e-6)
    w_dark = np_mod.clip((c.dark_y_hi - y) / denom, 0.0, 1.0)

    hf_mag = np_mod.hypot(cb_hf, cr_hf)
    thr = max(float(c.dark_chroma_core_thr), 1e-6)
    t_gate = np_mod.clip((thr * 1.45 - hf_mag) / (thr * 0.65), 0.0, 1.0)
    smooth_gate = t_gate * t_gate * (3.0 - 2.0 * t_gate)

    atten = w_dark * smooth_gate * (1.0 - float(c.dark_chroma_desat_floor))
    hf_keep = (1.0 - atten).astype(np_mod.float32)

    lp_mag = np_mod.hypot(cb_lp, cr_lp)
    w_black = np_mod.clip((0.095 - y) / 0.055, 0.0, 1.0)
    g_black = np_mod.where(
        (w_black > 0.0) & (lp_mag < 0.016),
        np_mod.clip((lp_mag - 0.009 * w_black) / 0.007, 0.15, 1.0),
        1.0,
    )

    cb_c = (cb_lp * g_black + cb_hf * hf_keep).astype(np_mod.float32)
    cr_c = (cr_lp * g_black + cr_hf * hf_keep).astype(np_mod.float32)

    r_out = y + 1.402 * cr_c
    g_out = y - 0.344136 * cb_c - 0.714136 * cr_c
    b_out = y + 1.772 * cb_c

    out = np_mod.stack((r_out, g_out, b_out), axis=-1)
    return np_mod.clip(out, 0.0, 1.0).astype(np_mod.float32)


def reconstruct_crt_patch(
    patch_f32: Any,
    *,
    wy: Any,
    wx: Any,
    y_out_offset: int,
    core_h_out: int,
    core_w_out: int,
    halo_out_top: int,
    halo_out_left: int,
    cfg: CRTReconConfig,
    sp_ndimage: Any,
    enable_chroma_coring: bool = True,
    enable_sharpening: bool = True,
) -> Any:
    """Reconstruct a halo-padded source patch into crisp CRT output pixels."""
    np_mod, _, _ = _load_nbsc_dsp_backends()
    arr = np_mod.asarray(patch_f32)
    if enable_chroma_coring:
        src = apply_low_luma_chroma_coring(arr, cfg)
    else:
        src = (
            arr.astype(np_mod.float32) / 255.0
            if arr.dtype == np_mod.uint8
            else np_mod.clip(arr.astype(np_mod.float32), 0.0, 1.0)
        )

    hp, wp, ch = src.shape
    ho = wy.shape[0]
    wo = wx.shape[0]
    tmp = np_mod.matmul(src.transpose(0, 2, 1).reshape(hp * ch, wp), wx.T)
    tmp = tmp.reshape(hp, ch, wo).transpose(1, 2, 0)
    up = np_mod.matmul(tmp.reshape(ch * wo, hp), wy.T)
    up = up.reshape(ch, wo, ho).transpose(2, 1, 0)
    up = np_mod.clip(up, 0.0, 1.0)

    if enable_sharpening and cfg.usm_amount > 0.0:
        y = 0.299 * up[:, :, 0] + 0.587 * up[:, :, 1] + 0.114 * up[:, :, 2]
        yb_h = sp_ndimage.gaussian_filter1d(y, sigma=cfg.usm_sigma, axis=1, mode="nearest")
        detail_h = y - yb_h
        thr_h = min(0.014, float(cfg.usm_noise_thr))
        gated_h = np_mod.sign(detail_h) * np_mod.maximum(0.0, np_mod.abs(detail_h) - thr_h)
        boost = (float(cfg.usm_amount) * gated_h)[:, :, None]
        up = np_mod.clip(up + boost, 0.0, 1.0)

    t0, t1, t2 = cfg.phosphor_taps
    y0 = halo_out_top
    y1 = y0 + core_h_out
    x0 = halo_out_left
    x1 = x0 + core_w_out

    up_y = up[y0:y1, :, :]
    if abs(float(t0)) > 1e-6 or abs(float(t2)) > 1e-6:
        left_pad = up_y[:, max(x0 - 1, 0) : x1 - 1, :]
        if x0 == 0:
            left_pad = np_mod.concatenate([up_y[:, :1, :], left_pad], axis=1)
        right_pad = up_y[:, x0 + 1 : min(x1 + 1, wo), :]
        if x1 == wo:
            right_pad = np_mod.concatenate([right_pad, up_y[:, -1:, :]], axis=1)

        core = (
            float(t0) * left_pad
            + float(t1) * up_y[:, x0:x1, :]
            + float(t2) * right_pad
        )
    else:
        core = float(t1) * up_y[:, x0:x1, :]

    d = float(cfg.scanline_depth)
    if d > 0.0 and cfg.out_scale >= 2:
        ys = np_mod.arange(y_out_offset, y_out_offset + core_h_out, dtype=np_mod.int32)
        phase = ys % cfg.out_scale
        if cfg.out_scale == 3:
            lut = np_mod.array([1.0 + 0.5 * d, 1.0, 1.0 - 0.5 * d], dtype=np_mod.float32)
        else:
            lut = np_mod.where(phase == (cfg.out_scale - 1), 1.0 - 0.5 * d, 1.0 + 0.5 * d).astype(np_mod.float32)
        core = core * lut[phase][:, None, None]

    return np_mod.clip(np_mod.rint(core * 255.0), 0.0, 255.0).astype(np_mod.uint8)


class DownvoltedCRTReconstructor:
    """Stateful CRT upscaling reconstructor (`160x120 -> 480x360`) with halo-padded tile early-exit."""

    def __init__(self, cfg: Optional[CRTReconConfig] = None) -> None:
        self._np, _, self._sp_ndimage = _load_nbsc_dsp_backends()
        self.cfg = cfg or CRTReconConfig()
        c = self.cfg
        self.out_h = c.src_h * c.out_scale
        self.out_w = c.src_w * c.out_scale
        self.tile_h = c.src_h // c.grid_rows
        self.tile_w = c.src_w // c.grid_cols

        self._lanczos_cache: Dict[Tuple[int, int], Any] = {}
        self.canvas_out = self._np.zeros((self.out_h, self.out_w, 3), dtype=self._np.uint8)
        self.tile_rendered = self._np.zeros((c.grid_rows, c.grid_cols), dtype=bool)
        self.tile_last_sharp = self._np.zeros((c.grid_rows, c.grid_cols), dtype=bool)
        self.tile_last_coring = self._np.zeros((c.grid_rows, c.grid_cols), dtype=bool)

    def reset(self) -> None:
        """Reset output canvas and tile cache state (e.g., after a scene cut or seek)."""
        self.canvas_out.fill(0)
        self.tile_rendered.fill(False)
        self.tile_last_sharp.fill(False)
        self.tile_last_coring.fill(False)

    def _get_lanczos(self, in_len: int) -> Any:
        out_len = in_len * self.cfg.out_scale
        key = (in_len, out_len)
        mat = self._lanczos_cache.get(key)
        if mat is None:
            mat = build_lanczos_matrix(in_len, out_len, a=self.cfg.lanczos_a)
            self._lanczos_cache[key] = mat
        return mat

    def process_frame(
        self,
        frame_160: Any,
        bitmap_48: Optional[Any] = None,
        *,
        tile_warm_48: Optional[Any] = None,
        dropped_rows_120: Optional[Sequence[int]] = None,
        scene_cut: bool = False,
        early_exit: bool = True,
        enable_chroma_coring: bool = True,
        enable_sharpening: bool = True,
    ) -> Tuple[Any, Dict[str, Any]]:
        """Reconstruct `frame_160` to `480x360`, skipping clean frozen tiles safely."""
        np_mod = self._np
        c = self.cfg
        scale_s = c.out_scale
        halo = c.halo_src_px

        if dropped_rows_120:
            drop_mask_120 = np_mod.zeros(c.src_h, dtype=bool)
            for r in dropped_rows_120:
                if 0 <= int(r) < c.src_h:
                    drop_mask_120[int(r)] = True
        else:
            drop_mask_120 = None

        tiles_total = c.grid_rows * c.grid_cols
        tiles_computed = 0
        tiles_skipped = 0

        if scene_cut:
            self.tile_rendered.fill(False)

        if bitmap_48 is not None:
            bm = np_mod.asarray(bitmap_48, dtype=bool).reshape(c.grid_rows, c.grid_cols)
        else:
            bm = np_mod.ones((c.grid_rows, c.grid_cols), dtype=bool)

        if tile_warm_48 is not None:
            tw = np_mod.asarray(tile_warm_48, dtype=bool).reshape(c.grid_rows, c.grid_cols)
        else:
            tw = self.tile_rendered

        arr_in = np_mod.asarray(frame_160)
        src_u8 = arr_in if arr_in.dtype == np_mod.uint8 else np_mod.clip(arr_in, 0, 255).astype(np_mod.uint8)

        for ty in range(c.grid_rows):
            sy0 = ty * self.tile_h
            sy1 = sy0 + self.tile_h
            row_dropped = bool(drop_mask_120 is not None and np_mod.any(drop_mask_120[sy0:sy1]))

            for tx in range(c.grid_cols):
                can_skip = (
                    early_exit
                    and not scene_cut
                    and self.tile_rendered[ty, tx]
                    and bool(tw[ty, tx])
                    and not bool(bm[ty, tx])
                    and not row_dropped
                    and (self.tile_last_sharp[ty, tx] == enable_sharpening)
                    and (self.tile_last_coring[ty, tx] == enable_chroma_coring)
                )
                if can_skip:
                    tiles_skipped += 1
                    continue

                sx0 = tx * self.tile_w
                sx1 = sx0 + self.tile_w

                py0 = max(0, sy0 - halo)
                py1 = min(c.src_h, sy1 + halo)
                px0 = max(0, sx0 - halo)
                px1 = min(c.src_w, sx1 + halo)

                patch = src_u8[py0:py1, px0:px1, :]
                wy = self._get_lanczos(py1 - py0)
                wx = self._get_lanczos(px1 - px0)

                recon = reconstruct_crt_patch(
                    patch,
                    wy=wy,
                    wx=wx,
                    y_out_offset=sy0 * scale_s,
                    core_h_out=self.tile_h * scale_s,
                    core_w_out=self.tile_w * scale_s,
                    halo_out_top=(sy0 - py0) * scale_s,
                    halo_out_left=(sx0 - px0) * scale_s,
                    cfg=c,
                    sp_ndimage=self._sp_ndimage,
                    enable_chroma_coring=enable_chroma_coring,
                    enable_sharpening=enable_sharpening,
                )

                self.canvas_out[sy0 * scale_s : sy1 * scale_s, sx0 * scale_s : sx1 * scale_s, :] = recon
                self.tile_rendered[ty, tx] = True
                self.tile_last_sharp[ty, tx] = enable_sharpening
                self.tile_last_coring[ty, tx] = enable_chroma_coring
                tiles_computed += 1

        stats = {
            "crt_tiles_total": tiles_total,
            "crt_tiles_computed": tiles_computed,
            "crt_tiles_skipped": tiles_skipped,
            "crt_skip_pct": round(100.0 * tiles_skipped / max(tiles_total, 1), 2),
        }
        return self.canvas_out.copy(), stats
