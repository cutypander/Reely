#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nbsc_live.py - Real-Time Verified NBSC Video Receiver, Streaming TBC & Sync Buffer
=================================================================================
Provides:
  1. `NBSCStreamVerifier`:
     Incremental pilot + FSK `N2` Hamming(7,4)/CRC-16 leader & mid-tape VITC
     verifier. Rejects false 1500 Hz carriers, noise, or non-NBSC retro tapes
     before allowing playback or UI auto-navigation.
  2. `NBSCPlaybackBuffer`:
     Thread-safe bounded jitter & sync ring buffer with preset latencies
     (`auto`, `low_03`, `balanced_06`, `deck_12`, `heavy_20`), adaptive PLL
     cadence tracking, underrun `REBUFFERING`, pause/hold, and clean EOF drain.
  3. `NBSCStreamDecoder`:
     Incremental windowed V-Sync / bipolar H-Sync TBC field decoder with O(N)
     prefix-sum matched filters in BOTH lazy NumPy mode AND pure-Python stdlib
     fallback (supporting Python 3.15 GTK 4 systems without NumPy/SciPy).
  4. `NBSCLiveSession` & `NBSCWavLiveFeeder`:
     Detached worker lifecycle connecting live capture or WAV test streams to
     GUI viewports without blocking UI main threads or leaking memory/threads.
"""

import array
from collections import deque
from dataclasses import dataclass
import math
import os
import queue
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
import wave

from Reely_Core.NBSC_Plus.nbsc_protocol import (
    FIELD_SYNC_HZ,
    FSK_F0_HZ,
    FSK_F1_HZ,
    LEADER_BAUD,
    LIVE_BUFFER_KEYS,
    PILOT_HZ,
    SAMPLE_RATE,
    SYNC_PREAMBLE_BITS,
    VBI_DATA_PAYLOAD_BYTES,
    VITC_BAUD,
    NBSCFrameCompositor,
    NBSCGeometry,
    NBSCLiveTelemetry,
    NBSCStreamHeader,
    NBSCVideoFrame,
    NBSCVisionDecoderTracker,
    NBSCVisionMetadata,
    _try_import_numpy,
    apply_shadow_floor_toe_numpy,
    apply_shadow_floor_toe_scalar,
    clamp_scanline_back_porch,
    cubic_interp_1d_numpy,
    cubic_interp_1d_stdlib,
    decode_vbi_audio_field_waves,
    decode_vbi_audio_field_waves_ex,
    decode_vision_vbi_wave,
    demodulate_vbi_dpsk_packet,
    dering_scanline_multitap_numpy,
    dering_scanline_multitap_stdlib,
    dering_scanline_seams_numpy,
    dering_scanline_seams_stdlib,
    detrended_phase_smooth,
    estimate_intraline_droop_step,
    estimate_porch_step_ring_coeffs,
    estimate_scanline_step_taps,
    extract_vision_from_vbi_data_payload,
    float_samples_to_pcm16_48k_bytes,
    goertzel_power,
    hsync_phase_refine,
    measure_porch_pair_stdlib,
    pal_chroma_same_as_luma,
    parabolic_peak,
    resolve_buffer_target_ms,
    rotate_rgb24_ccw90_bytes,
)
from Reely_Core.NBSC_Plus.nbsc_movie import (
    NBSCMovieCompositor,
    NBSCMovieFrameHeader,
    decode_movie_preframe_wave,
)


def _raised_cosine_bp_mask_np(freqs: Any, f_lo: float, f_hi: float, tw: float, np_mod: Any) -> Any:
    """Smooth raised-cosine bandpass mask on RFFT frequency grid."""
    m = np_mod.where((freqs >= f_lo) & (freqs <= f_hi), 1.0, 0.0)
    if tw > 0.0 and f_lo > 0.0:
        r_lo = (freqs >= (f_lo - tw)) & (freqs < f_lo)
        m = np_mod.where(r_lo, 0.5 * (1.0 - np_mod.cos(math.pi * (freqs - (f_lo - tw)) / tw)), m)
    if tw > 0.0:
        r_hi = (freqs > f_hi) & (freqs <= (f_hi + tw))
        m = np_mod.where(r_hi, 0.5 * (1.0 + np_mod.cos(math.pi * (freqs - f_hi) / tw)), m)
    return m


def _make_biquad_lpf(fc: float, sr: int) -> Tuple[float, float, float, float, float]:
    fc_c = max(40.0, min(0.44 * float(sr), float(fc)))
    k = math.tan(math.pi * fc_c / float(sr))
    k2 = k * k
    norm = 1.0 / (1.0 + math.sqrt(2.0) * k + k2)
    b0 = k2 * norm
    b1 = 2.0 * b0
    b2 = b0
    a1 = 2.0 * (k2 - 1.0) * norm
    a2 = (1.0 - math.sqrt(2.0) * k + k2) * norm
    return b0, b1, b2, a1, a2


def _make_biquad_notch(f0: float, q: float, sr: int) -> Tuple[float, float, float, float, float]:
    w0 = 2.0 * math.pi * max(40.0, min(0.46 * float(sr), float(f0))) / float(sr)
    alpha = math.sin(w0) / (2.0 * max(1.0, float(q)))
    cosw = math.cos(w0)
    norm = 1.0 / (1.0 + alpha)
    b0 = norm
    b1 = -2.0 * cosw * norm
    b2 = norm
    a1 = -2.0 * cosw * norm
    a2 = (1.0 - alpha) * norm
    return b0, b1, b2, a1, a2


class _MovieFDMDemodStream:
    """
    Bounded O(1)-memory Pilot-Canceled Hilbert USB FDM demodulator (NumPy FFT overlap-save
    with pure-stdlib biquad fallback). Emits exact zero-delay `(video_out, audio_out)` pairs.
    """

    def __init__(
        self,
        *,
        pilot_hz: float,
        audio_lp_hz: float,
        speed_hint: float = 1.0,
        sr: int = SAMPLE_RATE,
        np_mod: Optional[Any] = None,
        block_size: int = 4096,
        pad: int = 512,
    ) -> None:
        self._np = np_mod
        self.sr = int(sr)
        self.pilot_hz = float(pilot_hz)
        self.audio_lp_hz = float(audio_lp_hz)
        self.speed_hint = max(0.75, min(1.30, float(speed_hint or 1.0)))
        self.block_size = int(block_size)
        self.pad = int(pad)
        self.fft_n = 8192

        self._f_p = self.pilot_hz * self.speed_hint
        self._f_aud = min(self.audio_lp_hz * self.speed_hint, self._f_p - 110.0)
        nyq_cap = min(22600.0, 0.95 * 0.5 * float(self.sr))
        self._f_vhi = min(nyq_cap, 20500.0 * self.speed_hint)

        if self._np is not None:
            np = self._np
            freqs = np.fft.rfftfreq(self.fft_n, d=1.0 / float(self.sr))
            self._h_pil = _raised_cosine_bp_mask_np(freqs, self._f_p - 42.0, self._f_p + 42.0, 22.0, np)
            self._h_aud = _raised_cosine_bp_mask_np(freqs, 80.0, self._f_aud, 40.0, np)
            f_vlo = self._f_p + 70.0 * self.speed_hint
            h_vlo = np.where(freqs >= f_vlo, 1.0, 0.0)
            r_vlo = (freqs >= (f_vlo - 28.0)) & (freqs < f_vlo)
            h_vlo = np.where(r_vlo, 0.5 * (1.0 - np.cos(math.pi * (freqs - (f_vlo - 28.0)) / 28.0)), h_vlo)
            h_vhi = np.where(
                freqs <= (self._f_vhi - 1800.0),
                1.0,
                np.where(
                    freqs > self._f_vhi,
                    0.0,
                    0.5 * (1.0 + np.cos(math.pi * (freqs - (self._f_vhi - 1800.0)) / 1800.0)),
                ),
            )
            self._h_vhp = h_vlo * h_vhi
            h_hilb = np.zeros(len(freqs), dtype=np.float64)
            h_hilb[0] = 1.0
            h_hilb[1:-1] = 2.0
            h_hilb[-1] = 1.0
            self._h_pil_hilb = self._h_pil * h_hilb
            self._h_vhp_hilb = self._h_vhp * h_hilb
            self._h_nopil = 1.0 - self._h_pil
            self._tail = np.zeros(self.pad, dtype=np.float64)
            self._q: deque = deque()
            self._q_len: int = 0
        else:
            self._aud_bq = _make_biquad_lpf(self._f_aud, self.sr)
            self._vid_notch = _make_biquad_notch(self._f_p, 8.0, self.sr)
            self._vid_bq = _make_biquad_lpf(min(10000.0, self._f_vhi - self._f_p), self.sr)
            self._aud_st = [0.0, 0.0, 0.0, 0.0]
            self._notch_st = [0.0, 0.0, 0.0, 0.0]
            self._vid_st = [0.0, 0.0, 0.0, 0.0]
            self._lo_idx = 0

    def _run_np_window_arr(self, win: Any, core_n: int) -> Tuple[Any, Any]:
        np = self._np
        L = len(win)
        X = np.fft.rfft(win, n=self.fft_n)

        Z_p = np.zeros(self.fft_n, dtype=np.complex128)
        Z_p[: len(X)] = X * self._h_pil_hilb
        z_p = np.fft.ifft(Z_p, n=self.fft_n)[:L]
        carrier_conj = np.conj(z_p) / np.maximum(1e-6, np.abs(z_p))

        X_nopil = X * self._h_nopil
        a_full = np.fft.irfft(X_nopil * self._h_aud, n=self.fft_n)[:L] * 2.8
        a_core = a_full[self.pad : self.pad + core_n]
        abs_a = np.abs(a_core)
        over = abs_a > 0.85
        if np.any(over):
            a_core = np.where(over, np.sign(a_core) * (0.85 + 0.12 * np.tanh((abs_a - 0.85) / 0.12)), a_core)

        Z_v = np.zeros(self.fft_n, dtype=np.complex128)
        Z_v[: len(X)] = X_nopil * self._h_vhp_hilb
        z_v = np.fft.ifft(Z_v, n=self.fft_n)[:L]
        sl = slice(self.pad, self.pad + core_n)
        v_core = np.real(z_v[sl] * carrier_conj[sl]) / 0.36
        return v_core, a_core

    def _run_np_window(self, win: Any, core_n: int) -> Tuple[List[float], List[float]]:
        v_core, a_core = self._run_np_window_arr(win, core_n)
        return v_core.tolist(), a_core.tolist()

    def process_np(self, chunk: Any) -> Tuple[Any, Any]:
        """Zero-copy NumPy chunk processing returning `(video_arr, audio_arr)`."""
        if self._np is None:
            v_l, a_l = self.process(chunk)
            return v_l, a_l
        np = self._np
        if chunk is None or len(chunk) == 0:
            empty = np.empty(0, dtype=np.float64)
            return empty, empty
        arr = np.asarray(chunk, dtype=np.float64).ravel()
        self._q.append(arr)
        self._q_len += len(arr)

        need = self.block_size + 2 * self.pad
        if len(self._tail) + self._q_len < need:
            empty = np.empty(0, dtype=np.float64)
            return empty, empty

        all_in = np.concatenate([self._tail, *list(self._q)])
        self._q.clear()
        self._q_len = 0

        v_parts: List[Any] = []
        a_parts: List[Any] = []
        pos = 0
        n_all = len(all_in)
        while n_all - pos >= need:
            win = all_in[pos : pos + need]
            vc, ac = self._run_np_window_arr(win, self.block_size)
            v_parts.append(vc)
            a_parts.append(ac)
            pos += self.block_size
        self._tail = all_in[pos:].copy()
        v_cat = np.concatenate(v_parts) if len(v_parts) > 1 else v_parts[0]
        a_cat = np.concatenate(a_parts) if len(a_parts) > 1 else a_parts[0]
        return v_cat, a_cat

    def flush_np(self) -> Tuple[Any, Any]:
        """Zero-copy NumPy flush returning `(video_arr, audio_arr)`."""
        if self._np is None:
            return self.flush()
        np = self._np
        all_in = np.concatenate([self._tail, *list(self._q)]) if self._q else self._tail
        self._q.clear()
        self._q_len = 0
        rem = len(all_in) - self.pad
        self._tail = np.zeros(self.pad, dtype=np.float64)
        if rem <= 0:
            empty = np.empty(0, dtype=np.float64)
            return empty, empty
        buf = np.concatenate([all_in, np.zeros(self.pad, dtype=np.float64)])
        v_parts: List[Any] = []
        a_parts: List[Any] = []
        pos = 0
        while rem > 0:
            take = min(rem, self.block_size)
            vc, ac = self._run_np_window_arr(buf[pos : pos + take + 2 * self.pad], take)
            v_parts.append(vc)
            a_parts.append(ac)
            pos += take
            rem -= take
        v_cat = np.concatenate(v_parts) if len(v_parts) > 1 else v_parts[0]
        a_cat = np.concatenate(a_parts) if len(a_parts) > 1 else a_parts[0]
        return v_cat, a_cat

    @staticmethod
    def _biquad_step(x: float, coeff: Tuple[float, float, float, float, float], st: List[float]) -> float:
        b0, b1, b2, a1, a2 = coeff
        y = b0 * x + b1 * st[0] + b2 * st[1] - a1 * st[2] - a2 * st[3]
        st[1] = st[0]
        st[0] = x
        st[3] = st[2]
        st[2] = y
        return y

    def process(self, chunk: Sequence[float]) -> Tuple[List[float], List[float]]:
        if chunk is None or len(chunk) == 0:
            return [], []
        if self._np is None:
            v_out: List[float] = []
            a_out: List[float] = []
            w_p = 2.0 * math.pi * self._f_p / float(self.sr)
            inv_scale = 2.0 / 0.36
            idx = self._lo_idx
            for x in chunk:
                xf = float(x)
                x_np = self._biquad_step(xf, self._vid_notch, self._notch_st)
                av = self._biquad_step(x_np, self._aud_bq, self._aud_st) * 2.8
                if av > 0.96:
                    av = 0.96
                elif av < -0.96:
                    av = -0.96
                vv = self._biquad_step(x_np * math.cos(w_p * float(idx)) * inv_scale, self._vid_bq, self._vid_st)
                a_out.append(av)
                v_out.append(vv)
                idx += 1
            self._lo_idx = idx
            return v_out, a_out

        np = self._np
        arr = np.asarray(chunk, dtype=np.float64).ravel()
        self._q.append(arr)
        self._q_len += len(arr)

        need = self.block_size + 2 * self.pad
        if len(self._tail) + self._q_len < need:
            return [], []

        all_in = np.concatenate([self._tail, *list(self._q)])
        self._q.clear()
        self._q_len = 0

        v_parts: List[float] = []
        a_parts: List[float] = []
        pos = 0
        n_all = len(all_in)
        while n_all - pos >= need:
            win = all_in[pos : pos + need]
            vc, ac = self._run_np_window(win, self.block_size)
            v_parts.extend(vc)
            a_parts.extend(ac)
            pos += self.block_size
        self._tail = all_in[pos:].copy()
        return v_parts, a_parts

    def flush(self) -> Tuple[List[float], List[float]]:
        if self._np is None:
            return [], []
        np = self._np
        all_in = np.concatenate([self._tail, *list(self._q)]) if self._q else self._tail
        self._q.clear()
        self._q_len = 0
        rem = len(all_in) - self.pad
        self._tail = np.zeros(self.pad, dtype=np.float64)
        if rem <= 0:
            return [], []
        buf = np.concatenate([all_in, np.zeros(self.pad, dtype=np.float64)])
        v_parts: List[float] = []
        a_parts: List[float] = []
        pos = 0
        while rem > 0:
            take = min(rem, self.block_size)
            vc, ac = self._run_np_window(buf[pos : pos + take + 2 * self.pad], take)
            v_parts.extend(vc)
            a_parts.extend(ac)
            pos += take
            rem -= take
        return v_parts, a_parts


# ---------------------------------------------------------------------
# Fast O(N) DSP Primitives (NumPy + Pure-Stdlib)
# ---------------------------------------------------------------------

def _resample_linear(samples: Sequence[float], src_sr: int, dst_sr: int, np_mod: Optional[Any] = None) -> List[float]:
    if src_sr == dst_sr or len(samples) < 2:
        return list(samples)
    out_len = max(1, int(round(len(samples) * float(dst_sr) / float(src_sr))))
    if np_mod is not None:
        arr = np_mod.asarray(samples, dtype=np_mod.float64)
        idx = np_mod.linspace(0.0, float(len(arr) - 1), out_len)
        return np_mod.interp(idx, np_mod.arange(len(arr), dtype=np_mod.float64), arr).tolist()
    n_in = len(samples)
    step = float(n_in - 1) / float(max(1, out_len - 1))
    out: List[float] = [0.0] * out_len
    for i in range(out_len):
        pos = i * step
        i0 = int(pos)
        i1 = i0 + 1 if i0 + 1 < n_in else i0
        frac = pos - i0
        out[i] = samples[i0] * (1.0 - frac) + samples[i1] * frac
    return out


def _sliding_tone_envelope(
    samples: Any,
    sr: int,
    freq_hz: float,
    win_len: int,
    rms_arr: Optional[Any] = None,
    np_mod: Optional[Any] = None,
) -> Any:
    """
    Compute O(N) normalized matched tone envelope `abs(mean(x * e^{-jw t})) / rms`
    aligned cleanly to window center (`same` convention).
    """
    n = len(samples)
    w = max(4, int(win_len))
    left_k = w - 1 - ((w - 1) // 2)
    right_k = ((w - 1) // 2) + 1
    inv_w = 1.0 / float(w)

    if np_mod is not None:
        arr = np_mod.asarray(samples, dtype=np_mod.float64)
        t = np_mod.arange(n, dtype=np_mod.float64) / float(sr)
        mix = arr * np_mod.exp(-1j * 2.0 * math.pi * float(freq_hz) * t)
        cs_m = np_mod.empty(n + 1, dtype=np_mod.complex128)
        cs_m[0] = 0.0
        np_mod.cumsum(mix, out=cs_m[1:])
        idx = np_mod.arange(n)
        a = np_mod.maximum(0, idx - left_k)
        b = np_mod.minimum(n, idx + right_k)
        env = np_mod.abs((cs_m[b] - cs_m[a]) * inv_w)
        if rms_arr is None:
            return env
        return env / rms_arr

    # Pure-Python O(N) oscillator recurrence + prefix sums
    omega = 2.0 * math.pi * float(freq_hz) / float(sr)
    dc = math.cos(omega)
    ds = -math.sin(omega)
    c = 1.0
    s = 0.0
    pre_re = [0.0] * (n + 1)
    pre_im = [0.0] * (n + 1)
    acc_re = 0.0
    acc_im = 0.0
    for idx_k, x in enumerate(samples):
        acc_re += x * c
        acc_im += x * s
        pre_re[idx_k + 1] = acc_re
        pre_im[idx_k + 1] = acc_im
        c_next = c * dc - s * ds
        s_next = c * ds + s * dc
        if (idx_k & 127) == 127:
            inv_mag = 1.5 - 0.5 * (c_next * c_next + s_next * s_next)
            c = c_next * inv_mag
            s = s_next * inv_mag
        else:
            c, s = c_next, s_next

    out = [0.0] * n
    if rms_arr is None:
        for i in range(n):
            a = i - left_k if i > left_k else 0
            b = i + right_k if i + right_k < n else n
            mr = (pre_re[b] - pre_re[a]) * inv_w
            mi = (pre_im[b] - pre_im[a]) * inv_w
            out[i] = math.hypot(mr, mi)
    else:
        for i in range(n):
            a = i - left_k if i > left_k else 0
            b = i + right_k if i + right_k < n else n
            mr = (pre_re[b] - pre_re[a]) * inv_w
            mi = (pre_im[b] - pre_im[a]) * inv_w
            out[i] = math.hypot(mr, mi) / rms_arr[i]
    return out


def _sliding_rms(samples: Any, win_len: int, np_mod: Optional[Any] = None) -> Any:
    """Compute centered window RMS clamped to >= 0.004 in O(N)."""
    n = len(samples)
    w = max(4, int(win_len))
    left_k = w - 1 - ((w - 1) // 2)
    right_k = ((w - 1) // 2) + 1
    inv_w = 1.0 / float(w)

    if np_mod is not None:
        arr = np_mod.asarray(samples, dtype=np_mod.float64)
        cs = np_mod.empty(n + 1, dtype=np_mod.float64)
        cs[0] = 0.0
        np_mod.cumsum(arr * arr, out=cs[1:])
        idx = np_mod.arange(n)
        a = np_mod.maximum(0, idx - left_k)
        b = np_mod.minimum(n, idx + right_k)
        msq = np_mod.maximum(1e-5, (cs[b] - cs[a]) * inv_w)
        return np_mod.maximum(0.004, np_mod.sqrt(msq))

    pre = [0.0] * (n + 1)
    acc = 0.0
    for i, x in enumerate(samples):
        acc += x * x
        pre[i + 1] = acc
    out = [0.004] * n
    sqrt = math.sqrt
    for i in range(n):
        a = i - left_k if i > left_k else 0
        b = i + right_k if i + right_k < n else n
        msq = (pre[b] - pre[a]) * inv_w
        if msq > 1.6e-5:
            out[i] = sqrt(msq)
    return out


def _sliding_rms_forward(samples: Any, win_len: int, np_mod: Optional[Any] = None) -> Any:
    """
    Compute one-sided forward-guarded window RMS `max(centered_rms, forward_half_rms)`
    clamped to `>= 0.004` in O(N), keeping `[vs_start .. vs_c]` bounded inside `[vs_start .. vs_end]`
    while preserving Cauchy-Schwarz `<= 1.0` at EOF silence transitions.
    """
    rms_c = _sliding_rms(samples, win_len, np_mod=np_mod)
    n = len(samples)
    h = max(16, int(win_len) // 2)
    if np_mod is not None:
        arr = np_mod.asarray(samples, dtype=np_mod.float64)
        cs = np_mod.empty(n + 1, dtype=np_mod.float64)
        cs[0] = 0.0
        np_mod.cumsum(arr * arr, out=cs[1:])
        idx = np_mod.arange(n, dtype=np_mod.int64)
        b = np_mod.minimum(n, idx + h)
        cnt = np_mod.maximum(1, b - idx).astype(np_mod.float64)
        msq = np_mod.maximum(1e-5, (cs[b] - cs[idx]) / cnt)
        rms_f = np_mod.maximum(0.004, np_mod.sqrt(msq))
        return np_mod.maximum(rms_c, rms_f)

    pre = [0.0] * (n + 1)
    acc = 0.0
    for i, x in enumerate(samples):
        acc += x * x
        pre[i + 1] = acc
    out = list(rms_c)
    sqrt = math.sqrt
    for i in range(n):
        b = i + h if i + h < n else n
        cnt = b - i if b > i else 1
        msq = (pre[b] - pre[i]) / float(cnt)
        if msq > 1.6e-5:
            rf = sqrt(msq)
            if rf > out[i]:
                out[i] = rf
    return out


def _bipolar_step_correlate(samples: Any, hs: int, np_mod: Optional[Any] = None) -> Any:
    """
    O(N) prefix-sum correlation against bipolar H-Sync `[-0.92]*(hs//2) + [+0.92]*(hs - hs//2)`
    matching `np.correlate(samples, sync_p, mode='same')`.
    """
    n = len(samples)
    h2 = hs // 2
    right_half = hs - h2
    # np.correlate(..., mode='same') shifts negative half left of center by `right_half`
    if np_mod is not None:
        arr = np_mod.asarray(samples, dtype=np_mod.float64)
        sync_p = np_mod.concatenate([np_mod.full(h2, -0.92), np_mod.full(right_half, 0.92)])
        if n <= 12000:
            return np_mod.correlate(arr, sync_p, mode="same")
        cs = np_mod.empty(n + 1, dtype=np_mod.float64)
        cs[0] = 0.0
        np_mod.cumsum(arr, out=cs[1:])
        idx = np_mod.arange(n)
        l_idx = np_mod.maximum(0, idx - (hs - 1 - ((hs - 1) // 2)))
        m_idx = np_mod.clip(l_idx + h2, 0, n)
        r_idx = np_mod.minimum(n, m_idx + right_half)
        neg = cs[m_idx] - cs[l_idx]
        pos = cs[r_idx] - cs[m_idx]
        return 0.92 * (pos - neg)

    pre = [0.0] * (n + 1)
    acc = 0.0
    for i, x in enumerate(samples):
        acc += x
        pre[i + 1] = acc
    out = [0.0] * n
    left_shift = hs - 1 - ((hs - 1) // 2)
    for i in range(n):
        la = i - left_shift
        a = la if la > 0 else 0
        m = la + h2
        if m < 0:
            m = 0
        elif m > n:
            m = n
        b = la + hs
        if b < 0:
            b = 0
        elif b > n:
            b = n
        out[i] = 0.92 * ((pre[b] - pre[m]) - (pre[m] - pre[a]))
    return out


def _find_local_peaks(arr: Sequence[float], height: float, distance: int) -> List[int]:
    """Greedy prominence/distance peak finder matching SciPy `find_peaks(..., height, distance)`."""
    n = len(arr)
    if n < 3:
        return []
    cands: List[Tuple[float, int]] = []
    for i in range(1, n - 1):
        v = float(arr[i])
        if v >= height and v >= float(arr[i - 1]) and v >= float(arr[i + 1]):
            cands.append((v, i))
    if not cands:
        return []
    cands.sort(key=lambda item: item[0], reverse=True)
    min_d = max(1, int(distance))
    chosen: List[int] = []
    for _val, idx in cands:
        if all(abs(idx - kept) >= min_d for kept in chosen):
            chosen.append(idx)
    chosen.sort()
    return chosen


def _median_small(vals: Sequence[float]) -> float:
    s = sorted(vals)
    m = len(s)
    if m == 0:
        return 0.0
    mid = m // 2
    if m % 2 == 1:
        return float(s[mid])
    return 0.5 * (float(s[mid - 1]) + float(s[mid]))


def _estimate_pilot_speed(mono: Sequence[float], sr: int, speed_hint: float = 1.0) -> Tuple[float, bool]:
    """
    Fast pure-stdlib/coarse-to-fine Goertzel pilot estimator around 1500 Hz (0.45x–2.30x).
    Decimates to >=12 kHz so Nyquist covers >= 6 kHz; returns `(speed_ratio, pilot_found)`.
    """
    scan_len = min(len(mono), int(4.0 * sr))
    decim = max(1, min(sr // 12000, sr // 12000) if sr >= 24000 else 1)
    sr_eff = sr // decim
    if sr_eff < 12000:
        decim = 1
        sr_eff = sr
    sub = mono[:scan_len:decim]
    w = max(64, int(round(0.06 * sr_eff)))
    step = max(32, int(round(0.04 * sr_eff)))
    if len(sub) < w:
        return 1.0, False

    inv_w = 1.0 / float(w)

    def _scan_grid(coarse_f: Tuple[float, ...], thresh: float) -> Tuple[float, bool]:
        meas: List[float] = []
        pos = 0
        while pos + w <= len(sub):
            raw_seg = sub[pos : pos + w]
            mean_v = sum(raw_seg) * inv_w
            seg = [x - mean_v for x in raw_seg]
            e_tot = sum(x * x for x in seg) * w * 0.5 + 1e-12
            if e_tot >= 1e-4 * w:
                vals = [goertzel_power(seg, sr_eff, f) for f in coarse_f]
                bi = max(range(len(vals)), key=lambda i: vals[i])
                if vals[bi] > thresh * e_tot:
                    fc = coarse_f[bi]
                    p_m = math.sqrt(goertzel_power(seg, sr_eff, fc - 10.0))
                    p_0 = math.sqrt(vals[bi])
                    p_p = math.sqrt(goertzel_power(seg, sr_eff, fc + 10.0))
                    den = p_m - 2.0 * p_0 + p_p
                    d = max(-0.5, min(0.5, 0.5 * (p_m - p_p) / den)) if abs(den) > 1e-12 else 0.0
                    meas.append(fc + d * 10.0)
            pos += step
        if len(meas) >= 3:
            meas.sort()
            return meas[len(meas) // 2] / PILOT_HZ, True
        return 1.0, False

    hint = float(speed_hint or 1.0)
    if abs(hint - 1.0) > 0.015:
        exp_hz = PILOT_HZ * max(0.45, min(2.35, hint))
        lo_h = max(650.0, exp_hz * 0.85)
        hi_h = min(3500.0, exp_hz * 1.15)
        n_h = max(8, int(round((hi_h - lo_h) / 18.0)) + 1)
        step_h = (hi_h - lo_h) / float(max(1, n_h - 1))
        sp_h, ok_h = _scan_grid(tuple(lo_h + k * step_h for k in range(n_h)), 0.24)
        if ok_h:
            return sp_h, True

    std_grid = tuple(1280.0 + 16.0 * k for k in range(28))
    sp_std, ok_std = _scan_grid(std_grid, 0.24)
    if ok_std:
        return sp_std, True

    wide_grid = tuple(675.0 + 28.0 * k for k in range(100))
    return _scan_grid(wide_grid, 0.38)


def _locate_delayed_pilot_onset(
    mono: Sequence[float],
    sr: int,
    max_scan_sec: float = 30.0,
    speed_hint: float = 1.0,
) -> Optional[int]:
    """Locate a delayed ~1500 Hz pilot onset (0.45x–2.35x) inside long pre-roll WAVs (pure stdlib)."""
    scan_len = min(len(mono), int(max_scan_sec * sr))
    decim = max(1, sr // 12000)
    sub = mono[:scan_len:decim]
    sr_eff = sr // decim
    w = max(64, int(round(0.06 * sr_eff)))
    hop = max(64, int(round(0.20 * sr_eff)))
    if len(sub) < w:
        return None
    inv_w = 1.0 / float(w)
    hint = max(0.45, min(2.35, float(speed_hint or 1.0)))
    base_freqs = (1380.0, 1440.0, 1500.0, 1560.0, 1620.0)
    freqs = tuple(f * hint for f in base_freqs) if abs(hint - 1.0) > 0.015 else base_freqs
    pos = 0
    hits = 0
    first_hit_sub = 0
    while pos + w <= len(sub):
        raw_seg = sub[pos : pos + w]
        mv = sum(raw_seg) * inv_w
        seg = [x - mv for x in raw_seg]
        e_tot = sum(x * x for x in seg) * w * 0.5 + 1e-12
        if e_tot >= 1e-4 * w:
            pk = max(goertzel_power(seg, sr_eff, f) for f in freqs)
            if pk > 0.24 * e_tot:
                if hits == 0:
                    first_hit_sub = pos
                hits += 1
                if hits >= 2:
                    return first_hit_sub * decim
            else:
                hits = 0
        else:
            hits = 0
        pos += hop
    return None


def _scan_fsk_packets(
    mono: Any,
    sr: int,
    baud: int,
    speed_hint: float = 1.0,
    max_scan_samples: Optional[int] = None,
    decimate_2x: bool = True,
    np_mod: Optional[Any] = None,
    speed_deltas: Optional[Sequence[float]] = None,
    preamble_height: float = 0.35,
) -> Tuple[Optional[NBSCStreamHeader], int, float]:
    """
    Scan `mono` for `N2` Hamming(7,4)+CRC-16 FSK packet(s).
    Works identically with NumPy OR pure Python stdlib.
    Returns `(header_or_None, end_sample_of_last_packet_at_sr, refined_speed_ratio)`.
    """
    sub_full = mono if max_scan_samples is None else mono[: min(len(mono), max_scan_samples)]
    if len(sub_full) < int(0.35 * sr):
        return None, 0, speed_hint

    factor = 2 if (decimate_2x and sr >= 32000) else 1
    sub = sub_full[::factor]
    sr_eff = sr // factor

    sync_24 = [1 if int(b) else -1 for b in f"{0xAA:08b}{0xEB:08b}{0x90:08b}"]
    deltas = (
        tuple(speed_deltas)
        if speed_deltas is not None
        else (0.0, -0.012, 0.012, -0.025, 0.025, -0.038, 0.038, -0.05, 0.05, -0.062, 0.062)
    )
    speed_candidates: List[float] = []
    for delta in deltas:
        sc = round(max(0.45, min(2.35, float(speed_hint) * (1.0 + delta))), 4)
        if sc not in speed_candidates:
            speed_candidates.append(sc)
    if abs(speed_hint - 1.0) > 0.015 and 1.0 not in speed_candidates:
        speed_candidates.append(1.0)

    n_sub = len(sub)
    for s_try in speed_candidates:
        f0_s = FSK_F0_HZ * s_try
        f1_s = FSK_F1_HZ * s_try
        w_t = max(8, int(round((sr_eff / float(baud)) / s_try)))

        e0 = _sliding_tone_envelope(sub, sr_eff, f0_s, w_t, np_mod=np_mod)
        e1 = _sliding_tone_envelope(sub, sr_eff, f1_s, w_t, np_mod=np_mod)

        if np_mod is not None:
            soft_list = ((e1 - e0) / (e1 + e0 + 1e-6)).tolist()
        else:
            soft_list = [(a1 - a0) / (a1 + a0 + 1e-6) for a0, a1 in zip(e0, e1)]

        spb = (float(sr_eff) / float(baud)) / s_try
        step_ov = max(1, int(round(spb / 4.0)))
        soft_ds = soft_list[::step_ov]
        if len(soft_ds) < 40:
            continue
        ov = spb / float(step_ov)

        lags = [int(round(bi * ov)) for bi in range(24)]
        max_i = len(soft_ds) - lags[-1] - int(round(205 * ov)) - 1
        if max_i <= 1:
            continue

        inv_24 = 1.0 / 24.0
        corr_scores = [0.0] * max_i
        for bi, pol in enumerate(sync_24):
            lg = lags[bi]
            if pol > 0:
                for i in range(max_i):
                    corr_scores[i] += soft_ds[lg + i]
            else:
                for i in range(max_i):
                    corr_scores[i] -= soft_ds[lg + i]
        for i in range(max_i):
            corr_scores[i] *= inv_24

        pks = _find_local_peaks(
            corr_scores,
            height=float(preamble_height),
            distance=max(10, int(round(140 * ov))),
        )
        if not pks:
            continue

        bit_arrays: List[List[float]] = []
        end_positions: List[int] = []
        per_copy_samps = int(round((len(SYNC_PREAMBLE_BITS) + 196) * (float(sr) / float(baud)) / s_try + (0.03 * sr) / s_try))
        guard_samps = int(round((0.05 if baud == LEADER_BAUD else 0.02) * sr / s_try))

        for p_ds in pks[:6]:
            p_abs = float(p_ds * step_ov)
            data_start = p_abs + 24.0 * spb
            pay_bits = [0] * 196
            pay_soft = [0.0] * 196
            phase_off = 0.0
            for bi in range(196):
                idx_c = int(round(data_start + bi * spb + phase_off))
                if 0 <= idx_c < n_sub:
                    sv = float(soft_list[idx_c])
                    pay_soft[bi] = sv
                    pay_bits[bi] = 1 if sv >= 0.0 else 0
                    if bi > 0 and pay_bits[bi] != pay_bits[bi - 1]:
                        lo_b = max(1, int(round(data_start + (bi - 0.8) * spb + phase_off)))
                        hi_b = min(n_sub - 1, int(round(data_start + (bi - 0.2) * spb + phase_off)))
                        if hi_b > lo_b:
                            best_z = lo_b
                            best_abs = abs(soft_list[lo_b])
                            for zi in range(lo_b + 1, hi_b):
                                av = abs(soft_list[zi])
                                if av < best_abs:
                                    best_abs = av
                                    best_z = zi
                            err = best_z - (data_start + (bi - 0.5) * spb + phase_off)
                            lim = 0.08 * spb
                            corr_p = 0.25 * err
                            if corr_p < -lim:
                                corr_p = -lim
                            elif corr_p > lim:
                                corr_p = lim
                            phase_off += corr_p
            end_samps = int(round((data_start + 195.5 * spb + phase_off) * factor))
            end_positions.append(end_samps)
            bit_arrays.append(pay_soft)
            hdr = NBSCStreamHeader.unpack_bits(pay_bits)
            if hdr is not None:
                effective_end = end_samps + int(hdr.copy_rem) * per_copy_samps + guard_samps
                return hdr, effective_end, s_try

        if len(bit_arrays) >= 2:
            voted_bits = [
                1 if sum(arr[bi] for arr in bit_arrays) >= 0.0 else 0
                for bi in range(196)
            ]
            hdr = NBSCStreamHeader.unpack_bits(voted_bits)
            if hdr is not None:
                effective_end = end_positions[-1] + int(hdr.copy_rem) * per_copy_samps + guard_samps
                return hdr, effective_end, s_try

    return None, 0, speed_hint


# ---------------------------------------------------------------------
# 1. Stream Verifier (Gates Live Video Playback & GUI Auto-Open)
# ---------------------------------------------------------------------

class NBSCStreamVerifier:
    """
    Verifies an incoming ~1500 Hz locked carrier by attempting to demodulate a
    CRC-16 + Hamming(7,4)-validated `N2` packet (300-baud leader or 600-baud VITC).

    States: `"VERIFYING"` -> `"VERIFIED"` or `"REJECTED"`.
    """

    def __init__(
        self,
        sample_rate: int = SAMPLE_RATE,
        pilot_hz: float = PILOT_HZ,
        verify_timeout_sec: float = 7.5,
        compensation: Optional[Any] = None,
        looseness: float = 0.0,
        tolerance: Optional["DecoderTolerance"] = None,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.pilot_hz = float(pilot_hz)
        self.verify_timeout_sec = max(1.8, float(verify_timeout_sec))
        self.max_samples = int(round(self.verify_timeout_sec * self.sample_rate))
        self.compensation = compensation
        self.looseness = max(0.0, min(1.0, float(looseness)))
        self.tolerance: "DecoderTolerance" = (
            tolerance
            if tolerance is not None
            else resolve_decoder_tolerance(compensation=compensation, lock_mode="hard", looseness=self.looseness)
        )

        comp_active = bool(compensation is not None and getattr(compensation, "active", False))
        min_p, max_p = (675.0, 3450.0) if comp_active else (1280.0, 1720.0)
        hint = (self.pilot_hz / PILOT_HZ) if (min_p <= self.pilot_hz <= max_p) else 1.0
        if (
            comp_active
            and abs(self.pilot_hz - PILOT_HZ) < 1e-6
        ):
            hint = float(getattr(compensation, "speed_ratio", 1.0) or 1.0)
        self.speed_hint = max(0.45, min(2.35, hint))

        self._np = _try_import_numpy()
        self.state = "VERIFYING"
        self.header: Optional[NBSCStreamHeader] = None
        self.speed_ratio: float = self.speed_hint
        self.data_start_sample: int = 0
        self.vitc_recovered: bool = False
        self.reject_reason: str = ""

        self._buf: List[float] = []
        self._last_scan_len: int = 0
        self._scan_step_samples: int = int(0.42 * self.sample_rate)
        self._min_probe_samples: int = int(1.30 * self.sample_rate)
        self._pilot_refined: bool = False
        self._pilot_reestimated: bool = False
        self._pilot_detected: bool = False

    def feed(self, mono_samples: Sequence[float]) -> str:
        """Append normalized mono floats (`48 kHz`) and return verifier state."""
        if self.state != "VERIFYING":
            return self.state
        if not mono_samples:
            return self.state

        self._buf.extend(mono_samples)
        n_buf = len(self._buf)

        if n_buf >= self._min_probe_samples and (n_buf - self._last_scan_len) >= self._scan_step_samples:
            self._run_probe(final=False)

        if self.state == "VERIFYING" and n_buf >= self.max_samples:
            self._run_probe(final=True)
            if self.state == "VERIFYING":
                self.state = "REJECTED"
                self.reject_reason = (
                    f"No valid N2 CRC-16 header found within {self.verify_timeout_sec:.1f}s "
                    f"(pilot={self.pilot_hz:.0f} Hz)."
                )
        return self.state

    def finish_eof(self) -> str:
        """Called when carrier ends before timeout; runs one final check or rejects."""
        if self.state == "VERIFYING":
            self._run_probe(final=True)
            if self.state == "VERIFYING":
                self.state = "REJECTED"
                self.reject_reason = "Carrier ended before a valid N2 header could be verified."
        return self.state

    def trailing_samples_from_start(self) -> List[float]:
        """Return any buffered samples already past `data_start_sample` after verification."""
        if self.data_start_sample < len(self._buf):
            return self._buf[max(0, self.data_start_sample) :]
        return []

    def _run_probe(self, final: bool = False) -> None:
        self._last_scan_len = len(self._buf)
        if not self._pilot_refined and (len(self._buf) >= int(0.85 * self.sample_rate) or final):
            sp_est, found = _estimate_pilot_speed(self._buf, self.sample_rate, speed_hint=self.speed_hint)
            self._pilot_refined = True
            if found:
                self.speed_hint = max(0.45, min(2.35, sp_est))
                self._pilot_detected = True

        # Re-estimate once past pinch-roller / AGC startup transient if header isn't locked yet
        if (
            not self._pilot_reestimated
            and (len(self._buf) >= int(2.0 * self.sample_rate) or final)
        ):
            skip_s = min(
                int(0.35 * self.sample_rate),
                max(0, len(self._buf) - int(0.85 * self.sample_rate)),
            )
            sp_re, found_re = _estimate_pilot_speed(
                self._buf[skip_s:], self.sample_rate, speed_hint=self.speed_hint
            )
            self._pilot_reestimated = True
            if found_re:
                self.speed_hint = max(0.45, min(2.35, sp_re))
                self._pilot_detected = True

        tol = self.tolerance
        live_deltas = tol.live_speed_deltas
        fsk_h = float(tol.fsk_preamble_height)
        base_wide_deltas = (
            0.0, -0.012, 0.012, -0.025, 0.025, -0.038, 0.038,
            -0.05, 0.05, -0.062, 0.062, -0.075, 0.075,
        )
        full_deltas_list: List[float] = list(live_deltas)
        for d in base_wide_deltas:
            if d not in full_deltas_list:
                full_deltas_list.append(d)
        full_deltas = tuple(full_deltas_list)

        hdr: Optional[NBSCStreamHeader] = None
        end_s = 0
        spd = self.speed_hint
        vitc = False

        if not final:
            hdr, end_s, spd = _scan_fsk_packets(
                self._buf,
                self.sample_rate,
                LEADER_BAUD,
                speed_hint=self.speed_hint,
                decimate_2x=True,
                np_mod=self._np,
                speed_deltas=live_deltas,
                preamble_height=fsk_h,
            )
            if hdr is None and (not self._pilot_detected or len(self._buf) >= int(2.2 * self.sample_rate)):
                win_off = max(0, len(self._buf) - int(2.4 * self.sample_rate))
                hdr, end_s, spd = _scan_fsk_packets(
                    self._buf[win_off:],
                    self.sample_rate,
                    VITC_BAUD,
                    speed_hint=self.speed_hint,
                    decimate_2x=True,
                    np_mod=self._np,
                    speed_deltas=full_deltas,
                    preamble_height=fsk_h,
                )
                if hdr is not None:
                    end_s += win_off
                    vitc = True
        else:
            hdr, end_s, spd = _scan_fsk_packets(
                self._buf,
                self.sample_rate,
                LEADER_BAUD,
                speed_hint=self.speed_hint,
                decimate_2x=True,
                np_mod=self._np,
                speed_deltas=full_deltas,
                preamble_height=fsk_h,
            )
            if hdr is None:
                win_off = max(0, len(self._buf) - int(3.0 * self.sample_rate))
                hdr, end_s, spd = _scan_fsk_packets(
                    self._buf[win_off:],
                    self.sample_rate,
                    VITC_BAUD,
                    speed_hint=self.speed_hint,
                    decimate_2x=True,
                    np_mod=self._np,
                    speed_deltas=full_deltas,
                    preamble_height=fsk_h,
                )
                if hdr is not None:
                    end_s += win_off
                    vitc = True

        if hdr is not None:
            self.header = hdr
            self.data_start_sample = max(0, int(end_s))
            self.speed_ratio = float(spd)
            self.vitc_recovered = vitc
            self.state = "VERIFIED"


# ---------------------------------------------------------------------
# 2. Thread-Safe Adaptive Jitter & Sync Ring Buffer
# ---------------------------------------------------------------------

class NBSCPlaybackBuffer:
    """
    Bounded thread-safe frame ring buffer that decouples bursty audio demodulation
    from steady UI frame display, absorbs capstan wow/jitter, and handles underruns
    with automatic `REBUFFERING` and clean `DRAINING` -> `COMPLETE` on EOF.
    """

    def __init__(
        self,
        fps: float,
        width: int,
        height: int,
        buffer_mode: str = "auto",
        compensation: Optional[Any] = None,
        live_realtime: bool = False,
        max_frames: Optional[int] = None,
        variable_fps: bool = False,
    ) -> None:
        self.fps = max(0.25, float(fps))
        self.frame_ms = 1000.0 / self.fps
        self.variable_fps = bool(variable_fps)
        self._cap_frame_ms = min(self.frame_ms, 1000.0 / 30.0) if self.variable_fps else self.frame_ms
        self.width = int(width)
        self.height = int(height)
        self.buffer_mode = buffer_mode if buffer_mode in LIVE_BUFFER_KEYS else "auto"
        self.compensation = compensation
        self.calibrated = bool(compensation is not None and getattr(compensation, "active", False))
        self.wow_flutter_pct = (
            float(getattr(compensation, "wow_flutter_pct", 0.0) or 0.0)
            if self.calibrated
            else 0.0
        )
        self._live_realtime = bool(live_realtime)
        self._max_frames_pinned = max_frames is not None

        self.target_ms, self.min_start_frames = resolve_buffer_target_ms(
            self.buffer_mode, self.fps, wow_flutter_pct=self.wow_flutter_pct
        )

        if max_frames is not None:
            self.max_frames = max(4, int(max_frames))
        elif self._live_realtime:
            self.max_frames = max(
                6,
                min(28, int(math.ceil(max(self.target_ms * 2.0, 900.0) / max(10.0, self._cap_frame_ms)))),
            )
        else:
            frame_bytes = max(1, self.width * self.height * 3)
            max_bytes = 8 * 1024 * 1024
            self.max_frames = min(120, max(12, max_bytes // frame_bytes))

        self._lock = threading.Lock()
        self._q: "deque[NBSCVideoFrame]" = deque()
        self._state = "BUFFERING"
        self._eof = False
        self._paused = False
        self._next_due_ts: Optional[float] = None

        self.frames_pushed = 0
        self.frames_displayed = 0
        self.frames_dropped = 0
        self.rebuffer_count = 0

    def set_buffer_mode(self, buffer_mode: str) -> None:
        key = buffer_mode if buffer_mode in LIVE_BUFFER_KEYS else "auto"
        with self._lock:
            self.buffer_mode = key
            self.target_ms, self.min_start_frames = resolve_buffer_target_ms(
                key, self.fps, wow_flutter_pct=self.wow_flutter_pct
            )
            if self._live_realtime and not self._max_frames_pinned:
                self.max_frames = max(
                    6,
                    min(28, int(math.ceil(max(self.target_ms * 2.0, 900.0) / max(10.0, self._cap_frame_ms)))),
                )

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)
            if not self._paused:
                self._next_due_ts = None

    def mark_eof(self) -> None:
        with self._lock:
            self._eof = True
            if self._q and self._state in ("BUFFERING", "REBUFFERING", "PLAYING"):
                self._state = "DRAINING"
            elif not self._q and self._state in ("BUFFERING", "REBUFFERING", "PLAYING"):
                self._state = "COMPLETE"

    def _frame_duration_ms(self, frame: NBSCVideoFrame) -> float:
        if self.variable_fps:
            f_fps = float(getattr(frame, "fps", 0.0) or 0.0)
            if f_fps > 0.25:
                return 1000.0 / f_fps
        return self.frame_ms

    def _queued_ms_locked(self) -> float:
        if not self.variable_fps:
            return len(self._q) * self.frame_ms
        return sum(self._frame_duration_ms(f) for f in self._q)

    def push_frame(self, frame: NBSCVideoFrame) -> None:
        with self._lock:
            if len(self._q) >= self.max_frames:
                self._q.popleft()
                self.frames_dropped += 1
            self._q.append(frame)
            self.frames_pushed += 1

            buf_ms = self._queued_ms_locked()
            if self._state == "BUFFERING":
                if len(self._q) >= self.min_start_frames and (buf_ms >= self.target_ms or self._eof):
                    self._state = "DRAINING" if self._eof else "PLAYING"
                    self._next_due_ts = None
            elif self._state == "REBUFFERING":
                resume_ms = min(self.target_ms, max(self.frame_ms, 0.5 * self.target_ms))
                if (len(self._q) >= 1 and buf_ms >= resume_ms) or self._eof:
                    self._state = "DRAINING" if self._eof else "PLAYING"
                    self._next_due_ts = None

    def poll_display_frame(self, now_ts: Optional[float] = None) -> Optional[NBSCVideoFrame]:
        now = time.monotonic() if now_ts is None else float(now_ts)
        with self._lock:
            if self._paused:
                return None

            buf_ms = self._queued_ms_locked()
            if self._state == "BUFFERING":
                if len(self._q) >= self.min_start_frames and (buf_ms >= self.target_ms or self._eof):
                    self._state = "DRAINING" if self._eof else "PLAYING"
                    self._next_due_ts = now
                else:
                    return None
            elif self._state == "REBUFFERING":
                resume_ms = min(self.target_ms, max(self._cap_frame_ms, 0.5 * self.target_ms))
                if (len(self._q) >= 1 and buf_ms >= resume_ms) or self._eof:
                    self._state = "DRAINING" if self._eof else "PLAYING"
                    self._next_due_ts = now
                else:
                    return None

            if self._state not in ("PLAYING", "DRAINING"):
                return None

            if not self._q:
                if self._eof:
                    self._state = "COMPLETE"
                else:
                    self._state = "REBUFFERING"
                    self.rebuffer_count += 1
                self._next_due_ts = None
                return None

            if self._next_due_ts is None:
                self._next_due_ts = now

            if now < self._next_due_ts:
                return None

            if self._live_realtime and not self._eof:
                high_water = max(self.min_start_frames + 3, int(self.max_frames * 0.75))
                while len(self._q) > high_water:
                    self._q.popleft()
                    self.frames_dropped += 1
                buf_ms = self._queued_ms_locked()

            dt_base = self._frame_duration_ms(self._q[0]) / 1000.0
            if not self._eof and self.target_ms > 0.0:
                err_s = (buf_ms - self.target_ms) / 1000.0
                trim = max(-0.06, min(0.06, 0.12 * err_s))
                dt_paced = dt_base * (1.0 - trim)
            else:
                dt_paced = dt_base

            frame = self._q.popleft()
            self.frames_displayed += 1
            if self._live_realtime:
                self._next_due_ts = max(now, self._next_due_ts + dt_paced)
            else:
                self._next_due_ts = max(now - dt_base, self._next_due_ts + dt_paced)
            return frame

    def snapshot_stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "state": self._state,
                "paused": self._paused,
                "buffer_mode": self.buffer_mode,
                "queued_frames": len(self._q),
                "max_frames": self.max_frames,
                "buffer_ms": round(self._queued_ms_locked(), 1),
                "target_buffer_ms": round(self.target_ms, 1),
                "frames_pushed": self.frames_pushed,
                "frames_displayed": self.frames_displayed,
                "frames_dropped": self.frames_dropped,
                "rebuffer_count": self.rebuffer_count,
                "calibrated": self.calibrated,
            }


# ---------------------------------------------------------------------
# 3. Incremental Windowed TBC Field Decoder (Dual NumPy / Stdlib)
# ---------------------------------------------------------------------

def _spp_weights(spp: int) -> List[float]:
    """Symmetric non-uniform oversampling weights preserving pulse edges while cutting noise."""
    n = max(1, int(spp))
    if n == 1:
        return [1.0]
    if n == 2:
        return [0.4, 0.6]
    if n == 3:
        return [0.25, 0.50, 0.25]
    mid = (n - 1) * 0.5
    raw = [max(0.25, 1.0 - 0.5 * abs(j - mid) / max(0.5, mid)) for j in range(n)]
    inv = 1.0 / max(1e-9, sum(raw))
    return [w * inv for w in raw]


def _normalize_lock_mode(mode: Optional[str]) -> str:
    low = str(mode or "hard").strip().lower()
    if low in ("soft", "force", "hard"):
        return low
    return "hard"


@dataclass(frozen=True)
class DecoderTolerance:
    """Computed decoder acquisition and tracking tolerances derived from calibration + looseness."""

    looseness: float
    effective_looseness: float
    lock_mode: str
    vs_lock_thresh: float
    vs_search_frac: float
    hs_search_frac: float
    doc_span_ratio: float
    rms_floor: float
    h_thresh_ratio: float
    fsk_preamble_height: float
    max_freewheel: int
    max_freewheel_bonus: int
    live_speed_deltas: Tuple[float, ...]


def resolve_decoder_tolerance(
    compensation: Optional[Any] = None,
    lock_mode: str = "hard",
    looseness: float = 0.0,
    fps: float = 10.0,
) -> DecoderTolerance:
    """Resolve monotonically interpolated tolerances from active deck calibration, lock mode & looseness."""
    u_loose = max(0.0, min(1.0, float(looseness)))
    mode = _normalize_lock_mode(lock_mode)
    if mode == "force":
        eff = 1.0
    elif mode == "soft":
        eff = max(u_loose, 0.45)
    else:
        eff = u_loose

    comp = compensation if (compensation is not None and getattr(compensation, "active", False)) else None
    wow = max(0.0, float(getattr(comp, "wow_flutter_pct", 0.0) or 0.0)) if comp is not None else 0.0
    base_vs_search = (
        float(comp.vsync_search_frac())
        if (comp is not None and hasattr(comp, "vsync_search_frac"))
        else min(0.20, 0.11 + 0.02 * wow)
    )
    base_hs_search = (
        float(comp.hsync_search_frac())
        if (comp is not None and hasattr(comp, "hsync_search_frac"))
        else min(0.22, 0.14 + 0.02 * wow)
    )
    base_vs_thresh = (
        float(comp.vsync_lock_thresh())
        if (comp is not None and hasattr(comp, "vsync_lock_thresh"))
        else 0.44
    )
    base_doc_span = (
        float(comp.doc_span_ratio())
        if (comp is not None and hasattr(comp, "doc_span_ratio"))
        else 0.38
    )
    cal_sil_rms = float(getattr(comp, "silence_floor_rms", 0.0) or 0.0) if comp is not None else 0.0
    base_rms_floor = max(0.015, cal_sil_rms * 2.2)
    base_fw = (4 if comp is not None else 3) if float(fps) >= 10.0 else 2

    vs_lock_thresh = round(base_vs_thresh + (min(base_vs_thresh, 0.28) - base_vs_thresh) * eff, 4)
    vs_search_frac = round(base_vs_search + (max(base_vs_search, 0.24) - base_vs_search) * eff, 4)
    hs_search_frac = round(base_hs_search + (max(base_hs_search, 0.26) - base_hs_search) * eff, 4)
    doc_span_ratio = round(base_doc_span + (min(base_doc_span, 0.18) - base_doc_span) * eff, 4)
    rms_floor = base_rms_floor + (max(0.005, 0.45 * base_rms_floor) - base_rms_floor) * eff
    h_thresh_ratio = round(0.22 + (0.14 - 0.22) * eff, 4)
    fsk_preamble_height = round(0.35 + (0.24 - 0.35) * eff, 4)
    fw_bonus = int(round(4.0 * eff))
    max_freewheel = base_fw + fw_bonus

    max_delta = 0.025 + (0.100 - 0.025) * eff
    deltas: List[float] = [0.0]
    step_k = 1
    while True:
        d = round(step_k * 0.0125, 4)
        if d > max_delta + 1e-6:
            break
        deltas.append(-d)
        deltas.append(d)
        step_k += 1

    return DecoderTolerance(
        looseness=u_loose,
        effective_looseness=round(eff, 4),
        lock_mode=mode,
        vs_lock_thresh=vs_lock_thresh,
        vs_search_frac=vs_search_frac,
        hs_search_frac=hs_search_frac,
        doc_span_ratio=doc_span_ratio,
        rms_floor=rms_floor,
        h_thresh_ratio=h_thresh_ratio,
        fsk_preamble_height=fsk_preamble_height,
        max_freewheel=max_freewheel,
        max_freewheel_bonus=fw_bonus,
        live_speed_deltas=tuple(deltas),
    )


class _LiveCalibrationEQ:
    """
    Low-latency stateful per-channel overlap-save EQ filter (`core=2048, halo=512`)
    applying `compensation.de_emphasis_db` and `hpf_cutoff_hz` cleanly in live mode,
    with exact EOF flush and pure pass-through when inactive or NumPy-free.
    """

    def __init__(
        self,
        compensation: Optional[Any],
        sample_rate: int = SAMPLE_RATE,
        np_mod: Optional[Any] = None,
        core: int = 2048,
        halo: int = 512,
    ) -> None:
        self.sample_rate = max(8000, int(sample_rate))
        self._np = np_mod
        self.core = max(256, int(core))
        self.halo = max(64, int(halo))
        self.de_pts: Tuple[Tuple[float, float], ...] = ()
        self.hpf_cut: float = 0.0
        self.eq_scale: float = 1.0
        self.active: bool = False
        self._apply_eq_fn: Optional[Any] = None
        self._in_bufs: List[List[float]] = []

        comp_active = bool(compensation is not None and getattr(compensation, "active", False))
        if not comp_active or self._np is None:
            return

        raw_de = getattr(compensation, "de_emphasis_db", None)
        hpf_cut = float(getattr(compensation, "hpf_cutoff_hz", 0.0) or 0.0)
        if isinstance(raw_de, dict):
            de_pts = tuple(sorted((float(k), float(v)) for k, v in raw_de.items()))
        elif raw_de:
            de_pts = tuple((float(p[0]), float(p[1])) for p in raw_de)
        else:
            de_pts = ()
        has_de = any(abs(v) > 0.25 for _f, v in de_pts)
        if not (has_de or hpf_cut > 36.0):
            return

        try:
            from Reely_Core.audio.deck_calibration import apply_eq_curve_numpy

            max_pos_db = max((float(v) for _f, v in de_pts if float(v) > 0.0), default=0.0)
            self.de_pts = de_pts
            self.hpf_cut = hpf_cut
            self.eq_scale = min(1.0, 0.90 / (10.0 ** (max_pos_db / 20.0)))
            self._apply_eq_fn = apply_eq_curve_numpy
            self.active = True
        except Exception:
            self.active = False

    def _run_eq_window(self, arr_slice: Sequence[float]) -> List[float]:
        np = self._np
        sig_arr = np.asarray(arr_slice, dtype=np.float64)
        out = (
            self._apply_eq_fn(
                sig_arr,
                self.sample_rate,
                self.de_pts,
                hpf_hz=self.hpf_cut,
                normalize_peak=False,
            )
            * self.eq_scale
        )
        return out.tolist()

    def process_channels(self, ch_floats: Sequence[Sequence[float]]) -> List[List[float]]:
        if not ch_floats:
            return []
        if not self.active or self._apply_eq_fn is None or self._np is None:
            return [list(c) for c in ch_floats]

        while len(self._in_bufs) < len(ch_floats):
            self._in_bufs.append([0.0] * self.halo)

        out_chs: List[List[float]] = [[] for _ in range(len(ch_floats))]
        min_ready = 2 * self.halo + 1
        for ci, ch_vals in enumerate(ch_floats):
            buf = self._in_bufs[ci]
            if ch_vals:
                buf.extend(ch_vals)
            while len(buf) >= min_ready:
                n_out = min(self.core, len(buf) - 2 * self.halo)
                win_len = 2 * self.halo + n_out
                filt = self._run_eq_window(buf[:win_len])
                out_chs[ci].extend(filt[self.halo : self.halo + n_out])
                del buf[:n_out]
        return out_chs

    def flush(self) -> List[List[float]]:
        if not self.active or self._apply_eq_fn is None or self._np is None or not self._in_bufs:
            return []
        any_rem = any(len(buf) > self.halo for buf in self._in_bufs)
        if not any_rem:
            return []
        out_chs: List[List[float]] = [[] for _ in range(len(self._in_bufs))]
        for ci, buf in enumerate(self._in_bufs):
            rem = len(buf) - self.halo
            if rem > 0:
                padded = buf + [0.0] * self.halo
                filt = self._run_eq_window(padded)
                out_chs[ci].extend(filt[self.halo : self.halo + rem])
            buf[:] = [0.0] * self.halo
        return out_chs


def default_fallback_nbsc_header(
    width: int = 160,
    height: int = 120,
    fps: float = 8.5,
    channels: int = 1,
    color: bool = True,
    movie_mode: bool = False,
    hs_samples: int = 10,
    porch_samples: int = 6,
    vs_samples: Optional[int] = None,
) -> NBSCStreamHeader:
    """Build a sane fallback `NBSCStreamHeader` for sync-only Soft Lock or unverified Force Monitor."""
    w = max(32, min(384, int(width)))
    h = max(24, min(320, int(height)))
    f = max(0.5, min(60.0, float(fps)))
    ch = 2 if int(channels) >= 2 else 1
    interlace = 1 if f <= 4.0 else 2
    vs_eff = int(vs_samples) if vs_samples is not None else (192 if f < 10.0 else 96)
    return NBSCStreamHeader(
        width=w,
        height=h,
        fps=f,
        interlace=interlace,
        channels=ch,
        color=bool(color),
        chroma_div=4,
        embed_vitc=bool(f <= 4.0),
        spp_y=1,
        spp_c=1,
        hs_samples=max(4, int(hs_samples)),
        porch_samples=max(2, int(porch_samples)),
        vs_samples=max(32, vs_eff),
        n_tiles=1,
        movie_mode=bool(movie_mode),
    )


class _NBSCChannelTracker:
    """Tracks V-Sync -> H-Sync -> TBC MAC scanlines across one streaming channel."""

    def __init__(
        self,
        header: NBSCStreamHeader,
        geom: NBSCGeometry,
        speed_init: float,
        start_abs: int,
        ch_idx: int,
        prefer_field0: bool,
        sr: int = SAMPLE_RATE,
        np_mod: Optional[Any] = None,
        compensation: Optional[Any] = None,
        tbc_tier: str = "tier2_frac_phase",
        allow_continuous_freewheel: bool = False,
        tolerance: Optional[DecoderTolerance] = None,
    ) -> None:
        self.header = header
        self.geom = geom
        self.speed_init = float(speed_init)
        self.start_abs = max(0, int(start_abs))
        self.ch_idx = int(ch_idx)
        self.prefer_field0 = bool(prefer_field0)
        self.sr = int(sr)
        self._np = np_mod
        self.compensation = compensation
        self.use_tier2: bool = str(tbc_tier or "tier2_frac_phase") != "tier1_baseline"

        comp = compensation if (compensation is not None and getattr(compensation, "active", False)) else None
        self.vs_search_frac = float(comp.vsync_search_frac()) if (comp is not None and hasattr(comp, "vsync_search_frac")) else 0.11
        self.hs_search_frac = float(comp.hsync_search_frac()) if (comp is not None and hasattr(comp, "hsync_search_frac")) else 0.14
        self.vs_lock_thresh = float(comp.vsync_lock_thresh()) if (comp is not None and hasattr(comp, "vsync_lock_thresh")) else 0.44
        self.doc_span_ratio = float(comp.doc_span_ratio()) if (comp is not None and hasattr(comp, "doc_span_ratio")) else 0.38
        self.porch_blend = float(comp.porch_smooth_blend()) if (comp is not None and hasattr(comp, "porch_smooth_blend")) else 0.0
        cal_sil_rms = float(getattr(comp, "silence_floor_rms", 0.0) or 0.0) if comp is not None else 0.0
        self.rms_floor = max(0.015, cal_sil_rms * 2.2)
        self.h_thresh_ratio: float = 0.22
        self._ewma_dc: List[Optional[float]] = [None, None]
        self._ewma_v_blk: List[Optional[float]] = [None, None]
        self._ewma_v_wht: List[Optional[float]] = [None, None]

        spd_safe = max(0.45, min(2.35, self.speed_init))
        self._speed_anchor: float = spd_safe
        self.vs_len_s = max(32, int(round(header.vs_samples / spd_safe)))
        self.field_slot_span = header.exact_field_slot_samples(sample_rate=self.sr)
        self.est_period = (self.field_slot_span + geom.vitc_gap) / spd_safe
        self.est_stride = geom.nom_line / spd_safe
        self.min_rem = int(0.86 * self.field_slot_span / spd_safe)
        if header.is_vbi_audio or header.has_vbi_data or (header.vision_vbi and not header.is_split_audio):
            self.field_need = int(1.03 * geom.nom_payload_span / spd_safe)
        elif header.is_split_audio:
            need_frac = 1.03 if header.vision_vbi else 0.90
            self.field_need = max(
                int(need_frac * geom.nom_payload_span / spd_safe),
                int(1.01 * self.field_slot_span / spd_safe),
            )
        else:
            self.field_need = int(1.01 * geom.nom_payload_span / spd_safe)
        self._base_max_freewheel: int = (4 if comp is not None else 3) if header.fps >= 10.0 else 2
        self.max_freewheel = self._base_max_freewheel

        self._buf: List[float] = []
        self._origin_abs: int = 0
        self._eof: bool = False

        self._locked_vsync: bool = False
        self._signal_lost: bool = False
        self.allow_continuous_freewheel: bool = bool(allow_continuous_freewheel)
        self.last_field_had_sync: bool = False
        self._pending_vs: Optional[Tuple[int, int]] = None
        self._last_vs_c: int = 0
        self._last_fi: int = 0
        self._freewheel_count: int = 0
        self._consecutive_locks: int = 0
        self._last_was_freewheel: bool = False
        self._bad_field_streak: int = 0
        self._h_peak_hist: List[float] = []

        self.span_hist: List[float] = []
        self.speed_ratios: List[float] = []
        self._ewma_ring_k: List[Optional[float]] = [None, None, None]
        self._ewma_step_taps: Optional[Tuple[float, ...]] = None
        self.sync_p = [-0.92] * (header.hs_samples // 2) + [0.92] * (header.hs_samples - header.hs_samples // 2)
        if tolerance is not None:
            self.apply_tolerance(tolerance)

    def apply_tolerance(self, tol: DecoderTolerance) -> None:
        self.vs_search_frac = float(tol.vs_search_frac)
        self.hs_search_frac = float(tol.hs_search_frac)
        self.vs_lock_thresh = float(tol.vs_lock_thresh)
        self.doc_span_ratio = float(tol.doc_span_ratio)
        self.rms_floor = float(tol.rms_floor)
        self.h_thresh_ratio = float(tol.h_thresh_ratio)
        self.max_freewheel = max(1, int(self._base_max_freewheel) + int(tol.max_freewheel_bonus))

    def set_allow_continuous_freewheel(self, enabled: bool) -> None:
        self.allow_continuous_freewheel = bool(enabled)
        if self.allow_continuous_freewheel and not self._eof:
            self._signal_lost = False

    def reanchor(self, start_abs: int, speed_init: float) -> None:
        """Reset phase/V-Sync acquisition to a new stream start offset without recreating the decoder."""
        spd_safe = max(0.45, min(2.35, float(speed_init)))
        self.speed_init = spd_safe
        self._speed_anchor = spd_safe
        self.start_abs = max(0, int(start_abs))
        self.vs_len_s = max(32, int(round(self.header.vs_samples / spd_safe)))
        self.est_period = (self.field_slot_span + self.geom.vitc_gap) / spd_safe
        self.est_stride = self.geom.nom_line / spd_safe
        self.min_rem = int(0.86 * self.field_slot_span / spd_safe)
        if self.header.is_vbi_audio or self.header.has_vbi_data or (self.header.vision_vbi and not self.header.is_split_audio):
            self.field_need = int(1.03 * self.geom.nom_payload_span / spd_safe)
        elif self.header.is_split_audio:
            need_frac = 1.03 if self.header.vision_vbi else 0.90
            self.field_need = max(
                int(need_frac * self.geom.nom_payload_span / spd_safe),
                int(1.01 * self.field_slot_span / spd_safe),
            )
        else:
            self.field_need = int(1.01 * self.geom.nom_payload_span / spd_safe)

        self._buf.clear()
        self._origin_abs = 0
        self._locked_vsync = False
        self._signal_lost = False
        self.last_field_had_sync = False
        self._pending_vs = None
        self._last_vs_c = 0
        self._last_fi = 0
        self._freewheel_count = 0
        self._consecutive_locks = 0
        self._last_was_freewheel = False
        self._bad_field_streak = 0
        self._h_peak_hist.clear()
        self.span_hist.clear()
        self.speed_ratios.clear()
        self._ewma_dc = [None, None]
        self._ewma_v_blk = [None, None]
        self._ewma_v_wht = [None, None]
        self._ewma_ring_k = [None, None, None]

    def feed(self, samples: Sequence[float]) -> None:
        if not samples or self._signal_lost:
            return
        self._buf.extend(samples)
        # Drop pre-leader prefix early before lock
        if not self._locked_vsync:
            keep_from = max(0, self.start_abs - int(0.05 * self.sr))
            self._compact_before(keep_from)

    def mark_eof(self) -> None:
        self._eof = True

    def _compact_before(self, abs_idx: int) -> None:
        drop = min(len(self._buf), abs_idx - self._origin_abs)
        if drop > 4096:
            del self._buf[:drop]
            self._origin_abs += drop

    def _score_vsync_slice_with_rms(
        self, abs_lo: int, abs_hi: int
    ) -> Tuple[List[List[float]], List[float], List[int], List[float]]:
        """Compute `vs_scores[fi]`, `vmax`, `vbest`, and `rms_crop` over `[abs_lo .. abs_hi)`."""
        pad = self.vs_len_s
        n_buf_end = self._origin_abs + len(self._buf)
        win_lo = max(self._origin_abs, abs_lo - pad)
        win_hi = min(n_buf_end, abs_hi + pad)
        rel_s = win_lo - self._origin_abs
        rel_e = win_hi - self._origin_abs
        seg = self._buf[rel_s:rel_e]

        rms = _sliding_rms(seg, self.vs_len_s, np_mod=self._np)
        scores_all: List[Any] = []
        n_fi = max(1, self.header.interlace)
        for fi in range(n_fi):
            f_tone = FIELD_SYNC_HZ[fi] * self.speed_init
            sc = _sliding_tone_envelope(seg, self.sr, f_tone, self.vs_len_s, rms_arr=rms, np_mod=self._np)
            scores_all.append(sc)

        sub_lo = max(0, abs_lo - win_lo)
        sub_hi = max(sub_lo, abs_hi - win_lo)
        if self._np is not None:
            np = self._np
            cropped = [sc[sub_lo:sub_hi] for sc in scores_all]
            mat = np.stack(cropped, axis=0)
            rms_crop = rms[sub_lo:sub_hi].tolist()
            return [c.tolist() for c in cropped], np.max(mat, axis=0).tolist(), np.argmax(mat, axis=0).tolist(), rms_crop

        cropped_py = [sc[sub_lo:sub_hi] for sc in scores_all]
        rms_crop_py = list(rms[sub_lo:sub_hi])
        m_len = sub_hi - sub_lo
        vmax = [0.0] * m_len
        vbest = [0] * m_len
        for idx_i in range(m_len):
            best_v = -1.0
            best_f = 0
            for fi in range(n_fi):
                val = cropped_py[fi][idx_i]
                if val > best_v:
                    best_v = val
                    best_f = fi
            vmax[idx_i] = best_v
            vbest[idx_i] = best_f
        return cropped_py, vmax, vbest, rms_crop_py

    def _score_vsync_slice(self, abs_lo: int, abs_hi: int) -> Tuple[List[List[float]], Any, Any]:
        """Compute `vs_scores[fi]` over global slice `[abs_lo .. abs_hi)` with window padding."""
        scores, vmax, vbest, _rms_crop = self._score_vsync_slice_with_rms(abs_lo, abs_hi)
        return scores, vmax, vbest

    def _try_acquire_first_vsync(self) -> bool:
        buf_end = self._origin_abs + len(self._buf)
        search_0_lo = max(self._origin_abs + self.vs_len_s // 2, self.start_abs - int(0.015 * self.sr))
        search_0_hi = self.start_abs + int(max(0.65, self.est_period / self.sr * 1.45) * self.sr)
        if not self._eof and buf_end < search_0_hi + self.vs_len_s // 2:
            return False
        search_0_hi = min(buf_end - self.vs_len_s // 2, search_0_hi)
        if search_0_hi <= search_0_lo + 8:
            if self._eof:
                self._signal_lost = True
            return False

        scores, vmax, vbest, rms_crop = self._score_vsync_slice_with_rms(search_0_lo, search_0_hi)
        dist = max(20, int(0.5 * self.est_period))
        thr_hi = min(0.56, float(self.vs_lock_thresh) + 0.06)
        thr_mid = float(self.vs_lock_thresh)
        thr_wide = min(0.60, float(self.vs_lock_thresh) + 0.10)
        thr_fb = max(0.24, float(self.vs_lock_thresh) - 0.04)

        chosen: Optional[Tuple[int, int]] = None
        if self.prefer_field0:
            near_span = min(
                max(int(0.04 * self.sr), self.vs_len_s * 3),
                max(self.vs_len_s * 2, int(0.35 * self.est_period)),
            )
            s0_near_rel = min(len(scores[0]), (self.start_abs + near_span) - search_0_lo)
            s0_wide_rel = min(len(scores[0]), (self.start_abs + int(0.35 * self.sr)) - search_0_lo)
            for s0_hi_rel, thrs in ((s0_near_rel, (thr_hi, thr_mid)), (s0_wide_rel, (thr_wide,))):
                if s0_hi_rel <= 8:
                    continue
                f0_sub = scores[0][:s0_hi_rel]
                for min_h in thrs:
                    masked_env0 = [
                        f0_sub[i] * rms_crop[i]
                        if (
                            vbest[i] == 0
                            and f0_sub[i] >= min_h
                            and float(rms_crop[i]) >= self.rms_floor
                        )
                        else 0.0
                        for i in range(s0_hi_rel)
                    ]
                    valid_pks = _find_local_peaks(masked_env0, height=1e-6, distance=dist)
                    if valid_pks:
                        chosen = (search_0_lo + valid_pks[0], 0)
                        break
                if chosen is not None:
                    break

        if chosen is None:
            for min_h in (thr_hi, thr_fb):
                masked_env_w = [
                    vmax[i] * rms_crop[i]
                    if (vmax[i] >= min_h and float(rms_crop[i]) >= self.rms_floor)
                    else 0.0
                    for i in range(len(vmax))
                ]
                pks = _find_local_peaks(masked_env_w, height=1e-6, distance=dist)
                if pks:
                    c0 = search_0_lo + pks[0]
                    chosen = (c0, int(vbest[pks[0]]))
                    break
            if chosen is None:
                if self.allow_continuous_freewheel and not self._eof:
                    anchor = max(self._origin_abs + (self.vs_len_s // 2), self.start_abs)
                    self._locked_vsync = True
                    self._freewheel_count = 1
                    self._consecutive_locks = 0
                    self._last_was_freewheel = True
                    self.last_field_had_sync = False
                    self._pending_vs = (anchor, 0)
                    return True
                if self._eof:
                    self._signal_lost = True
                return False

        self._locked_vsync = True
        self._consecutive_locks = 1
        self._last_was_freewheel = False
        self.last_field_had_sync = True
        self._pending_vs = chosen
        return True

    def _try_locate_next_vsync(self) -> bool:
        if self._signal_lost:
            return False
        buf_end = self._origin_abs + len(self._buf)
        pred = self._last_vs_c + self.est_period
        lo = max(
            self._origin_abs,
            self._last_vs_c + self.min_rem,
            int(pred - self.vs_search_frac * self.est_period),
        )
        hi = int(pred + self.vs_search_frac * self.est_period)

        # Wait until full search window + padding is available (unless EOF)
        if not self._eof and buf_end < hi + self.vs_len_s:
            return False

        hi_clamped = min(buf_end - 1, hi)
        expected_fi_early = (self._last_fi + 1) % max(1, self.header.interlace)
        if hi_clamped <= lo:
            if self.allow_continuous_freewheel and not self._eof:
                self._freewheel_count = min(self._freewheel_count + 1, 10000)
                self._consecutive_locks = 0
                self._last_was_freewheel = True
                self.last_field_had_sync = False
                self._pending_vs = (int(round(pred)), expected_fi_early)
                return True
            self._signal_lost = True
            return False

        scores, vmax, vbest, rms_crop = self._score_vsync_slice_with_rms(lo, hi_clamped)
        if not vmax:
            if self.allow_continuous_freewheel and not self._eof:
                self._freewheel_count = min(self._freewheel_count + 1, 10000)
                self._consecutive_locks = 0
                self._last_was_freewheel = True
                self.last_field_had_sync = False
                self._pending_vs = (int(round(pred)), expected_fi_early)
                return True
            self._signal_lost = True
            return False

        interlace = max(1, self.header.interlace)
        expected_fi = (self._last_fi + 1) % interlace
        tight_frac = (
            min(self.vs_search_frac, 0.05)
            if (self._freewheel_count == 0 and self._consecutive_locks >= 1)
            else self.vs_search_frac
        )
        rel_lo_t = max(0, int(pred - tight_frac * self.est_period) - lo)
        rel_hi_t = min(len(vmax), int(pred + tight_frac * self.est_period) - lo)

        chosen_rel: Optional[int] = None
        chosen_fi = expected_fi
        use_prior = self._freewheel_count == 0 and self._consecutive_locks >= 1

        def _pick_rel(
            sc_seq: Sequence[float],
            r_lo: int,
            r_hi: int,
            thresh: float,
            use_inner_gate: bool = False,
        ) -> Optional[int]:
            """Pick the best thresholded V-Sync peak via 2-stage local-peak PLL."""
            best_env_i: Optional[int] = None
            best_comb_outer = -1.0
            max_env_t = -1.0
            pred_rel = int(round(pred)) - lo
            for i in range(r_lo, r_hi):
                if sc_seq[i] < thresh or rms_crop[i] < self.rms_floor:
                    continue
                ev = sc_seq[i] * rms_crop[i]
                if ev > max_env_t:
                    max_env_t = ev
                prox = (1.0 / (1.0 + 0.005 * float(abs(i - pred_rel)))) if use_inner_gate else 1.0
                comb_o = sc_seq[i] * ev * prox
                if comb_o > best_comb_outer:
                    best_comb_outer = comb_o
                    best_env_i = i
            if best_env_i is None:
                return None
            if use_inner_gate and max_env_t > 0.0:
                inner_r = max(6, int(round(0.08 * float(self.vs_len_s))))
                inner_thresh = max(thresh + 0.08, 0.52)
                in_lo = max(r_lo + 3, pred_rel - inner_r)
                in_hi = min(r_hi - 3, pred_rel + inner_r + 1)
                max_env_in = 0.0
                for i in range(in_lo, in_hi):
                    if sc_seq[i] >= thresh and rms_crop[i] >= self.rms_floor:
                        ev_i = sc_seq[i] * rms_crop[i]
                        if ev_i > max_env_in:
                            max_env_in = ev_i
                min_env_req = 0.86 * max_env_in
                best_in_i: Optional[int] = None
                best_in_sc = -1.0
                for i in range(in_lo, in_hi):
                    if sc_seq[i] < inner_thresh or rms_crop[i] < self.rms_floor:
                        continue
                    ev = sc_seq[i] * rms_crop[i]
                    if ev < min_env_req:
                        continue
                    if (
                        ev >= sc_seq[i - 1] * rms_crop[i - 1]
                        and ev >= sc_seq[i + 1] * rms_crop[i + 1]
                        and ev >= sc_seq[i - 3] * rms_crop[i - 3]
                        and ev >= sc_seq[i + 3] * rms_crop[i + 3]
                    ):
                        comb_sc = sc_seq[i] * ev
                        if comb_sc > best_in_sc:
                            best_in_sc = comb_sc
                            best_in_i = i
                if best_in_i is not None:
                    return best_in_i
            return best_env_i

        if interlace > 1:
            exp_scores = scores[expected_fi]
            if rel_hi_t > rel_lo_t:
                exp_rel = _pick_rel(exp_scores, rel_lo_t, rel_hi_t, self.vs_lock_thresh, use_inner_gate=use_prior)
                if exp_rel is not None:
                    chosen_rel, chosen_fi = exp_rel, expected_fi
            if chosen_rel is None:
                exp_rel_w = _pick_rel(exp_scores, 0, len(exp_scores), self.vs_lock_thresh)
                if exp_rel_w is not None:
                    chosen_rel, chosen_fi = exp_rel_w, expected_fi
            if chosen_rel is None:
                alt_thresh = max(self.vs_lock_thresh + 0.14, 0.68)
                alt_rel = _pick_rel(vmax, 0, len(vmax), alt_thresh)
                if alt_rel is not None:
                    chosen_rel, chosen_fi = alt_rel, int(vbest[alt_rel])
        else:
            if rel_hi_t > rel_lo_t:
                t_rel = _pick_rel(vmax, rel_lo_t, rel_hi_t, self.vs_lock_thresh, use_inner_gate=use_prior)
                if t_rel is not None:
                    chosen_rel, chosen_fi = t_rel, int(vbest[t_rel])
            if chosen_rel is None:
                w_rel = _pick_rel(vmax, 0, len(vmax), self.vs_lock_thresh)
                if w_rel is not None:
                    chosen_rel, chosen_fi = w_rel, int(vbest[w_rel])

        if chosen_rel is not None:
            local_c = lo + chosen_rel
            self._freewheel_count = 0
            self._consecutive_locks += 1
            self._last_was_freewheel = False
            self.last_field_had_sync = True
            self.est_period = 0.78 * self.est_period + 0.22 * float(local_c - self._last_vs_c)
            self._pending_vs = (local_c, chosen_fi)
            return True

        pred_rel = max(0, min(len(rms_crop) - 1, int(round(pred)) - lo))
        r_lo = max(0, pred_rel - self.vs_len_s)
        r_hi = min(len(rms_crop), pred_rel + self.vs_len_s + 1)
        local_rms = max(rms_crop[r_lo:r_hi]) if r_hi > r_lo else rms_crop[pred_rel]
        if local_rms < self.rms_floor:
            if self.allow_continuous_freewheel and not self._eof:
                self._freewheel_count = min(self._freewheel_count + 1, 10000)
                self._consecutive_locks = 0
                self._last_was_freewheel = True
                self.last_field_had_sync = False
                self._pending_vs = (int(round(pred)), expected_fi)
                return True
            self._signal_lost = True
            return False

        self._freewheel_count += 1
        self._consecutive_locks = 0
        self._last_was_freewheel = True
        self.last_field_had_sync = False
        if self._freewheel_count > self.max_freewheel:
            if self.allow_continuous_freewheel and not self._eof:
                self._freewheel_count = min(self._freewheel_count, 10000)
                self._pending_vs = (int(round(pred)), expected_fi)
                return True
            self._signal_lost = True
            return False

        cand_c = int(round(pred))
        if self._eof and buf_end < cand_c + self.field_need:
            self._signal_lost = True
            return False
        self._pending_vs = (cand_c, expected_fi)
        return True

    def _decode_one_field(
        self, vs_c: int, fi: int
    ) -> Optional[Tuple[int, List[int], Any, Any, Any, int, float, int, int, Optional[List[float]]]]:
        g = self.geom
        hs = self.header.hs_samples
        porch = self.header.porch_samples
        spp_y = self.header.spp_y
        spp_c = self.header.spp_c
        color = self.header.color
        interlace = self.header.interlace
        channels = self.header.channels

        buf_end = self._origin_abs + len(self._buf)
        spd_safe = max(0.45, min(2.35, self.speed_init))
        pre_samps_eff = int(round(float(g.movie_preframe_samples) / spd_safe)) if self.header.movie_mode else 0
        field_start_abs = vs_c + (self.vs_len_s // 2) + pre_samps_eff
        span_max = max(g.nom_payload_span, self.field_slot_span)
        nom_stride_base = g.nom_line / spd_safe
        comp_act_s = bool(self.compensation is not None and getattr(self.compensation, "active", False))
        self.est_stride = max(
            (0.82 if comp_act_s else 0.90) * nom_stride_base,
            min((1.18 if comp_act_s else 1.10) * nom_stride_base, self.est_stride),
        )
        hs_eff = max(6, int(round(hs / spd_safe)))
        comb_pad_l = max(
            hs_eff,
            min(int(0.20 * self.est_stride), int(round(0.16 * self.vs_len_s))),
        )
        comb_pad_r = max(
            int(round(1.6 * hs / self.speed_init)),
            min(
                int(round((hs + 1.5 * porch) / self.speed_init)),
                int(round(0.18 * self.vs_len_s)),
                int(0.20 * self.est_stride),
            ),
        )
        slice_lo = max(
            self._origin_abs,
            min(
                field_start_abs - max(hs_eff + 8, comb_pad_l + 8),
                vs_c - 8 if self.header.movie_mode else field_start_abs,
            ),
        )
        slice_hi = min(
            buf_end,
            vs_c + int((1.15 + self.vs_search_frac) * span_max / spd_safe) + 2 * hs_eff,
        )
        if slice_hi - slice_lo < hs_eff + 16:
            return None

        rx_slice = self._buf[slice_lo - self._origin_abs : slice_hi - self._origin_abs]
        corr_h = _bipolar_step_correlate(rx_slice, hs_eff, np_mod=self._np)
        corr_list = corr_h.tolist() if hasattr(corr_h, "tolist") else corr_h

        hs_lo = max(0, min(field_start_abs - int(0.8 * hs_eff), field_start_abs - comb_pad_l) - slice_lo)
        hs_hi = min(len(corr_list) - 1, max(field_start_abs + int(2.2 * hs / self.speed_init), field_start_abs + comb_pad_r) - slice_lo)
        if hs_hi <= hs_lo + 4:
            return None

        if g.sub_per_field_ch >= 4:
            c_lo = max(0, (field_start_abs - comb_pad_l) - slice_lo)
            c_hi = min(len(corr_list) - 1, (field_start_abs + comb_pad_r) - slice_lo)
            p0_rel = (
                hs_lo + int(self._np.argmax(corr_h[hs_lo:hs_hi]))
                if self._np is not None
                else max(range(hs_lo, hs_hi), key=lambda i: corr_list[i])
            )
            best_comb = -1e18
            n_comb = min(12, g.sub_per_field_ch)
            for cand in range(c_lo, c_hi + 1):
                sc_c = 0.0
                for m_i in range(0, n_comb, 2):
                    idx_c = int(round(cand + m_i * self.est_stride))
                    if idx_c >= len(corr_list):
                        break
                    sc_c += float(corr_list[idx_c])
                if sc_c > best_comb:
                    best_comb = sc_c
                    p0_rel = cand
        else:
            p0_rel = (
                hs_lo + int(self._np.argmax(corr_h[hs_lo:hs_hi]))
                if self._np is not None
                else max(range(hs_lo, hs_hi), key=lambda i: corr_list[i])
            )
        tracked: List[float] = [
            hsync_phase_refine(rx_slice, corr_list, p0_rel, np_mod=self._np)
            if self.use_tier2
            else parabolic_peak(corr_list, p0_rel)
        ]

        ref_end = min(len(corr_list), hs_lo + int(g.sub_per_field_ch * self.est_stride))
        ref_seg = corr_list[hs_lo:ref_end] if ref_end > hs_lo else corr_list
        ref_sorted = sorted(ref_seg)
        p92_idx = min(len(ref_sorted) - 1, max(0, int(0.92 * (len(ref_sorted) - 1))))
        h_peak_ref = max(float(corr_list[p0_rel]), float(ref_sorted[p92_idx]) if ref_sorted else 0.5)
        h_thresh = float(self.h_thresh_ratio) * max(h_peak_ref, 0.5)
        nom_stride = g.nom_line / self.speed_init
        nom_stride_lim_lo = (0.90 if hs < 2 * porch else 0.80) * nom_stride
        nom_stride_lim_hi = (1.12 if hs < 2 * porch else 1.25) * nom_stride
        half_win = max(3, min(int(self.hs_search_frac * self.est_stride), max(4, int(round(0.65 * hs_eff)))))

        for _k in range(1, g.sub_per_field_ch + 1):
            pred = tracked[-1] + self.est_stride
            lo = max(0, int(round(pred)) - half_win)
            hi = min(len(corr_list) - 1, int(round(pred)) + half_win + 1)
            if hi > lo:
                bl = (
                    lo + int(self._np.argmax(corr_h[lo:hi]))
                    if self._np is not None
                    else max(range(lo, hi), key=lambda i: corr_list[i])
                )
                if corr_list[bl] >= h_thresh:
                    pk = (
                        hsync_phase_refine(rx_slice, corr_list, bl, np_mod=self._np)
                        if self.use_tier2
                        else parabolic_peak(corr_list, bl)
                    )
                    step_d = pk - tracked[-1]
                    if nom_stride_lim_lo <= step_d <= nom_stride_lim_hi:
                        self.est_stride = 0.78 * self.est_stride + 0.22 * step_d
                    tracked.append(pk)
                else:
                    tracked.append(pred)
            else:
                tracked.append(pred)
        if self.use_tier2 and len(tracked) >= 7:
            tracked = detrended_phase_smooth(tracked, np_mod=self._np)

        pal_alt = bool(self.header.pal_chroma_alt)
        all_field_rows = list(range(fi, g.height, interlace))
        rows_ch = all_field_rows if (channels == 1 or self.header.movie_mode) else all_field_rows[self.ch_idx :: channels]
        n_r = len(rows_ch)
        tw = g.tw
        cw = g.cw
        W = g.width
        n_tiles = g.n_tiles
        nom_line = g.nom_line
        act_y = g.act_y
        act_c = g.act_c

        rx_len = len(rx_slice)
        i_b0, i_b1 = hs + 1, hs + porch - 1
        i_w0, i_w1 = hs + porch + 1, hs + 2 * porch - 1
        act_y_s = hs + 2 * porch
        act_y_e = act_y_s + act_y

        local_speeds: List[float] = []
        valid_tile: List[List[bool]] = [[True] * n_tiles for _ in range(n_r)]
        comp_active = bool(self.compensation is not None and getattr(self.compensation, "active", False))
        clean_pal_sharp = bool(pal_alt and not comp_active)
        wy_list = _spp_weights(spp_y)
        wc_list = _spp_weights(spp_c)

        if self._np is not None:
            np = self._np
            rx_np = np.asarray(rx_slice, dtype=np.float64)
            idx_np = np.arange(rx_len, dtype=np.float64)
            line_offsets = np.arange(nom_line, dtype=np.float64)
            porch2_offsets = np.arange(2 * porch, dtype=np.float64)
            droop_ramp_np = (line_offsets - float(hs + porch)) / float(max(1, nom_line))
            yc = (np.arange(tw) * spp_y + spp_y // 2).astype(int)
            cc = (np.arange(cw) * spp_c + spp_c // 2).astype(int)
            wy_np = np.asarray(wy_list, dtype=np.float64)
            wc_np = np.asarray(wc_list, dtype=np.float64)
            c_xp = np.arange(cw, dtype=np.float64)
            c_x = np.linspace(0.0, float(cw - 1), tw)
            Y_out = np.zeros((n_r, W), dtype=np.float64)
            C_out = np.full((n_r, W), 0.5, dtype=np.float64)
        else:
            Y_out = [[0.0] * W for _ in range(n_r)]
            C_out = [[0.5] * W for _ in range(n_r)]
            c_step = float(cw - 1) / float(max(1, tw - 1))
            inv_nom_line = 1.0 / float(max(1, nom_line))
            porch_mid_f = float(hs + porch)

        self._ewma_dc[0] = None
        self._ewma_dc[1] = None

        # Pass 1: TBC resample all valid tiles in the field so alternating-polarity lines
        # can self-calibrate multi-tap seam de-ringing across the field batch.
        tile_entries: List[Tuple[int, int, int, float, float, float, Any]] = []
        for r_local in range(n_r):
            r_abs = rows_ch[r_local]
            for ti in range(n_tiles):
                sub_i = r_local * n_tiles + ti
                if sub_i + 1 >= len(tracked):
                    valid_tile[r_local][ti] = False
                    continue
                c0, c1 = tracked[sub_i], tracked[sub_i + 1]
                stride_nom = nom_line / spd_safe
                stride = max(max(8.0, stride_nom * 0.78), min(stride_nom * 1.25, c1 - c0))
                s_rate = nom_line / stride
                line_start = c0 - (hs / 2.0) / s_rate
                if line_start < 0 or line_start + stride >= rx_len - 1:
                    valid_tile[r_local][ti] = False
                    continue

                if self._np is not None:
                    sample_idx = line_start + line_offsets / s_rate
                    l_tbc_i: Any = (
                        cubic_interp_1d_numpy(rx_np, sample_idx)
                        if self.use_tier2
                        else np.interp(sample_idx, idx_np, rx_np)
                    )
                else:
                    inv_r = 1.0 / s_rate
                    s_pos_list = [line_start + li * inv_r for li in range(nom_line)]
                    if self.use_tier2:
                        l_tbc_i = cubic_interp_1d_stdlib(rx_slice, s_pos_list)
                    else:
                        max_rx_i = rx_len - 1
                        l_buf = [0.0] * nom_line
                        for li_k, sp_v in enumerate(s_pos_list):
                            i0 = 0 if sp_v <= 0.0 else (max_rx_i if int(sp_v) >= max_rx_i else int(sp_v))
                            i1 = i0 + 1 if i0 < max_rx_i else max_rx_i
                            fr_v = 0.0 if sp_v <= 0.0 else (0.0 if i0 >= max_rx_i else sp_v - float(i0))
                            l_buf[li_k] = rx_slice[i0] * (1.0 - fr_v) + rx_slice[i1] * fr_v
                        l_tbc_i = l_buf
                tile_entries.append((r_local, ti, r_abs, s_rate, c0, c1, l_tbc_i))

        can_multitap = bool(porch >= 3 and (spp_y <= 2 or (color and spp_c <= 2)))
        if can_multitap and len(tile_entries) >= 2:
            field_taps = estimate_scanline_step_taps(
                [ent[6] for ent in tile_entries],
                hs,
                porch,
                prev_taps=self._ewma_step_taps,
                n_taps=5,
            )
            if field_taps and field_taps[0] > 0.005:
                self._ewma_step_taps = field_taps
        else:
            field_taps = None

        use_multitap = bool(can_multitap and field_taps is not None and len(field_taps) >= 2 and field_taps[0] > 0.005)
        do_luma_dr = bool(spp_y <= 2 and act_y >= 6 and use_multitap)
        do_chroma_dr = bool(color and spp_c <= 2 and act_c >= 6 and act_y >= 6 and use_multitap)

        # Pass 2a: Pre-clean seams & compute polarity-unbiased (v_blk, v_wht) per valid entry
        prepared_entries: List[Tuple[int, int, int, float, float, float, Any, float, float, bool, bool]] = []
        for r_local, ti, r_abs, s_rate, c0, c1, l_tbc_i in tile_entries:
            v_blk_init, v_wht_init = measure_porch_pair_stdlib(l_tbc_i, hs, porch, comp_active=comp_active)
            if use_multitap:
                if self._np is not None:
                    l_pre, v_blk_raw, v_wht_raw = dering_scanline_multitap_numpy(
                        l_tbc_i, hs, porch, act_y, act_c if color else 0,
                        v_blk_init, v_wht_init, field_taps,
                        do_luma=do_luma_dr, do_chroma=do_chroma_dr, pal_end_zero=pal_alt,
                    )
                else:
                    l_pre, v_blk_raw, v_wht_raw = dering_scanline_multitap_stdlib(
                        l_tbc_i, hs, porch, act_y, act_c if color else 0,
                        v_blk_init, v_wht_init, field_taps,
                        do_luma=do_luma_dr, do_chroma=do_chroma_dr, pal_end_zero=pal_alt,
                    )
                dr_y_flag, dr_c_flag = do_luma_dr, do_chroma_dr
            else:
                l_pre, v_blk_raw, v_wht_raw = l_tbc_i, v_blk_init, v_wht_init
                dr_y_flag, dr_c_flag = False, False
            prepared_entries.append((r_local, ti, r_abs, s_rate, c0, c1, l_pre, v_blk_raw, v_wht_raw, dr_y_flag, dr_c_flag))

        n_prep = len(prepared_entries)
        for p_idx_e, (r_local, ti, r_abs, s_rate, c0, c1, l_pre, v_blk_raw, v_wht_raw, dr_y_flag, dr_c_flag) in enumerate(prepared_entries):
            sub_i = r_local * n_tiles + ti
            c_pal_neg = pal_alt and pal_chroma_same_as_luma(r_abs, ti, sub_i)
            span_raw = v_wht_raw - v_blk_raw

            if self._np is not None:
                med_span = float(np.median(self.span_hist[-48:])) if len(self.span_hist) >= 6 else abs(span_raw)
                if abs(span_raw) < self.doc_span_ratio * max(med_span, 0.14):
                    valid_tile[r_local][ti] = False
                    continue
                self.span_hist.append(abs(span_raw))
                if len(self.span_hist) > 96:
                    del self.span_hist[:-48]
                v_blk, v_wht, span, dc_cur = clamp_scanline_back_porch(
                    v_blk_raw,
                    v_wht_raw,
                    med_span,
                    self._ewma_dc,
                    porch_blend=self.porch_blend,
                    ewma_blk=self._ewma_v_blk,
                    ewma_wht=self._ewma_v_wht,
                )
                d_dc_y = 0.0
                used_adj = False
                if p_idx_e + 1 < n_prep:
                    nr_l, nti, _nra, _nsr, _nc0, _nc1, _nlp, nvb, nvw, _dy, _dc = prepared_entries[p_idx_e + 1]
                    if (nr_l * n_tiles + nti) == (sub_i + 1) and abs(nvw - nvb) >= self.doc_span_ratio * max(med_span, 0.14):
                        d_dc_y = estimate_intraline_droop_step(
                            dc_cur, span, nvb, nvw, med_span, dc_prev=self._ewma_dc[1]
                        )
                        used_adj = True
                if not used_adj and not use_multitap:
                    next_p_start = c1 + (hs / 2.0) / s_rate
                    if next_p_start >= 0.0 and next_p_start + (2.0 * porch) / s_rate < rx_len - 1:
                        p_idx = next_p_start + porch2_offsets / s_rate
                        p_next = cubic_interp_1d_numpy(rx_np, p_idx) if self.use_tier2 else np.interp(p_idx, idx_np, rx_np)
                        vb_n, vw_n = measure_porch_pair_stdlib(p_next, 0, porch, comp_active=comp_active)
                        d_dc_y = estimate_intraline_droop_step(
                            dc_cur, span, vb_n, vw_n, med_span, dc_prev=self._ewma_dc[1]
                        )
                local_speeds.append(s_rate)
                if not use_multitap:
                    k0_r, k1_r, k3_r = estimate_porch_step_ring_coeffs(
                        l_pre, hs, porch, v_blk, v_wht, ewma_k=self._ewma_ring_k
                    )
                    dr_y_flag = bool(spp_y <= 2 and act_y >= 6 and (k0_r > 0.005 or abs(k1_r) > 0.005))
                    dr_c_flag = bool(color and spp_c <= 2 and act_c >= 6 and act_y >= 6 and (k0_r > 0.005 or abs(k1_r) > 0.005))
                    l_work = dering_scanline_seams_numpy(
                        l_pre, hs, porch, act_y, act_c if color else 0, v_blk, v_wht, k0_r, k1_r, k3_r,
                        do_luma=dr_y_flag, do_chroma=dr_c_flag,
                    )
                else:
                    l_work = l_pre

                x0, x1 = ti * tw, (ti + 1) * tw
                y_act_sl = l_work[act_y_s:act_y_e]
                if d_dc_y != 0.0:
                    y_act_sl = y_act_sl - d_dc_y * droop_ramp_np[act_y_s:act_y_e]
                y_s = np.clip((y_act_sl - v_blk) / span, 0.0, 1.0)
                if spp_y >= 3 and len(y_s) >= tw * spp_y:
                    y_m = y_s[: tw * spp_y].reshape((tw, spp_y))
                    y_px = y_m @ wy_np
                    if tw >= 4:
                        y_px[0] = 0.25 * y_m[0, -1] + 0.75 * y_px[1]
                        y_px[-1] = 0.35 * y_m[-1, 0] + 0.65 * y_px[-2]
                    Y_out[r_local, x0:x1] = apply_shadow_floor_toe_numpy(y_px, np)
                else:
                    y_px = y_s[yc].copy()
                    if spp_y == 1 and tw >= 4 and not dr_y_flag:
                        if clean_pal_sharp:
                            w0 = 0.72 if abs(float(y_px[1]) - float(y_px[2])) < 0.10 else 0.15
                            w1 = 0.72 if abs(float(y_px[-2]) - float(y_px[-3])) < 0.10 else 0.15
                            y_px[0] = (1.0 - w0) * y_px[0] + w0 * y_px[1]
                            y_px[-1] = (1.0 - w1) * y_px[-1] + w1 * y_px[-2]
                        else:
                            y_px[0] = 0.50 * y_px[0] + 0.50 * y_px[1]
                            y_px[-1] = 0.50 * y_px[-1] + 0.50 * y_px[-2]
                    Y_out[r_local, x0:x1] = apply_shadow_floor_toe_numpy(y_px, np)
                if color and act_c > 0:
                    c_act_np = l_work[act_y_e:nom_line]
                    if d_dc_y != 0.0:
                        c_act_np = c_act_np - d_dc_y * droop_ramp_np[act_y_e:nom_line]
                    c_s = (
                        np.clip((c_act_np - v_blk) / span, 0.0, 1.0)
                        if c_pal_neg
                        else np.clip((v_wht - c_act_np) / span, 0.0, 1.0)
                    )
                    if spp_c >= 3 and len(c_s) >= cw * spp_c:
                        c_m = c_s[: cw * spp_c].reshape((cw, spp_c))
                        c_px = c_m @ wc_np
                        if cw >= 4:
                            c_px[0] = 0.25 * c_m[0, -1] + 0.75 * c_px[1]
                            c_px[-1] = 0.25 * c_m[-1, 0] + 0.75 * c_px[-2]
                    else:
                        if spp_c == 2 and len(c_s) >= cw * 2:
                            c_px = 0.5 * (c_s[: cw * 2 : 2] + c_s[1 : cw * 2 : 2])
                        else:
                            c_px = c_s[cc].copy()
                        if cw >= 6:
                            if not dr_c_flag:
                                c_px[0] = c_px[1]
                            c_px[-2] = c_px[-3]
                            c_px[-1] = c_px[-3]
                        elif cw >= 4:
                            if not dr_c_flag:
                                c_px[0] = c_px[1]
                            c_px[-1] = c_px[-2]
                    C_out[r_local, x0:x1] = np.interp(c_x, c_xp, c_px)
            else:
                med_span = _median_small(self.span_hist[-48:]) if len(self.span_hist) >= 6 else abs(span_raw)
                if abs(span_raw) < self.doc_span_ratio * max(med_span, 0.14):
                    valid_tile[r_local][ti] = False
                    continue
                self.span_hist.append(abs(span_raw))
                if len(self.span_hist) > 96:
                    del self.span_hist[:-48]
                v_blk, v_wht, span, dc_cur = clamp_scanline_back_porch(
                    v_blk_raw,
                    v_wht_raw,
                    med_span,
                    self._ewma_dc,
                    porch_blend=self.porch_blend,
                    ewma_blk=self._ewma_v_blk,
                    ewma_wht=self._ewma_v_wht,
                )
                d_dc_s = 0.0
                used_adj_s = False
                inv_r = 1.0 / s_rate
                if p_idx_e + 1 < n_prep:
                    nr_l, nti, _nra, _nsr, _nc0, _nc1, _nlp, nvb, nvw, _dy, _dc = prepared_entries[p_idx_e + 1]
                    if (nr_l * n_tiles + nti) == (sub_i + 1) and abs(nvw - nvb) >= self.doc_span_ratio * max(med_span, 0.14):
                        d_dc_s = estimate_intraline_droop_step(
                            dc_cur, span, nvb, nvw, med_span, dc_prev=self._ewma_dc[1]
                        )
                        used_adj_s = True
                if not used_adj_s and not use_multitap:
                    next_p_start = c1 + (hs / 2.0) * inv_r
                    if next_p_start >= 0.0 and next_p_start + (2.0 * porch) * inv_r < rx_len - 1:
                        p_pos = [next_p_start + pi * inv_r for pi in range(2 * porch)]
                        p_next = cubic_interp_1d_stdlib(rx_slice, p_pos)
                        vb_n, vw_n = measure_porch_pair_stdlib(p_next, 0, porch, comp_active=comp_active)
                        d_dc_s = estimate_intraline_droop_step(
                            dc_cur, span, vb_n, vw_n, med_span, dc_prev=self._ewma_dc[1]
                        )
                if not use_multitap:
                    k0_s, k1_s, k3_s = estimate_porch_step_ring_coeffs(
                        l_pre, hs, porch, v_blk, v_wht, ewma_k=self._ewma_ring_k
                    )
                    dr_y_flag = bool(spp_y <= 2 and act_y >= 6 and (k0_s > 0.005 or abs(k1_s) > 0.005))
                    dr_c_flag = bool(color and spp_c <= 2 and act_c >= 6 and act_y >= 6 and (k0_s > 0.005 or abs(k1_s) > 0.005))
                    l_tbc = dering_scanline_seams_stdlib(
                        l_pre, hs, porch, act_y, act_c if color else 0, v_blk, v_wht, k0_s, k1_s, k3_s,
                        do_luma=dr_y_flag, do_chroma=dr_c_flag,
                    )
                else:
                    l_tbc = l_pre if d_dc_s == 0.0 else list(l_pre)
                if d_dc_s != 0.0:
                    end_droop = nom_line if (color and act_c > 0) else act_y_e
                    for li_k in range(act_y_s, min(len(l_tbc), end_droop)):
                        l_tbc[li_k] -= d_dc_s * ((float(li_k) - porch_mid_f) * inv_nom_line)
                local_speeds.append(s_rate)

                inv_span = 1.0 / span
                x0 = ti * tw
                y_row_dst = Y_out[r_local]
                if spp_y >= 3:
                    for px in range(tw):
                        base_p = act_y_s + px * spp_y
                        acc = 0.0
                        for j in range(spp_y):
                            sj = (l_tbc[base_p + j] - v_blk) * inv_span
                            acc += (0.0 if sj < 0.0 else (1.0 if sj > 1.0 else sj)) * wy_list[j]
                        y_row_dst[x0 + px] = acc
                    if tw >= 4:
                        s0_end = (l_tbc[act_y_s + spp_y - 1] - v_blk) * inv_span
                        s0_end = 0.0 if s0_end < 0.0 else (1.0 if s0_end > 1.0 else s0_end)
                        y_row_dst[x0] = 0.25 * s0_end + 0.75 * y_row_dst[x0 + 1]
                        s1_beg = (l_tbc[act_y_s + (tw - 1) * spp_y] - v_blk) * inv_span
                        s1_beg = 0.0 if s1_beg < 0.0 else (1.0 if s1_beg > 1.0 else s1_beg)
                        y_row_dst[x0 + tw - 1] = 0.35 * s1_beg + 0.65 * y_row_dst[x0 + tw - 2]
                else:
                    y_off = act_y_s + (spp_y // 2)
                    for px in range(tw):
                        yv = (l_tbc[y_off + px * spp_y] - v_blk) * inv_span
                        y_row_dst[x0 + px] = 0.0 if yv < 0.0 else (1.0 if yv > 1.0 else yv)
                    if spp_y == 1 and tw >= 4 and not dr_y_flag:
                        if clean_pal_sharp:
                            w0 = 0.72 if abs(y_row_dst[x0 + 1] - y_row_dst[x0 + 2]) < 0.10 else 0.15
                            w1 = 0.72 if abs(y_row_dst[x0 + tw - 2] - y_row_dst[x0 + tw - 3]) < 0.10 else 0.15
                            y_row_dst[x0] = (1.0 - w0) * y_row_dst[x0] + w0 * y_row_dst[x0 + 1]
                            y_row_dst[x0 + tw - 1] = (1.0 - w1) * y_row_dst[x0 + tw - 1] + w1 * y_row_dst[x0 + tw - 2]
                        else:
                            y_row_dst[x0] = 0.50 * y_row_dst[x0] + 0.50 * y_row_dst[x0 + 1]
                            y_row_dst[x0 + tw - 1] = 0.50 * y_row_dst[x0 + tw - 1] + 0.50 * y_row_dst[x0 + tw - 2]
                for px in range(tw):
                    y_row_dst[x0 + px] = apply_shadow_floor_toe_scalar(y_row_dst[x0 + px])

                if color and act_c > 0:
                    c_row_dst = C_out[r_local]
                    c_coarse = [0.0] * cw
                    if spp_c >= 3:
                        for cx in range(cw):
                            base_c = act_y_e + cx * spp_c
                            acc_c = 0.0
                            for j in range(spp_c):
                                sc = (
                                    ((l_tbc[base_c + j] - v_blk) * inv_span)
                                    if c_pal_neg
                                    else ((v_wht - l_tbc[base_c + j]) * inv_span)
                                )
                                acc_c += (0.0 if sc < 0.0 else (1.0 if sc > 1.0 else sc)) * wc_list[j]
                            c_coarse[cx] = acc_c
                        if cw >= 4:
                            c0_end = (
                                ((l_tbc[act_y_e + spp_c - 1] - v_blk) * inv_span)
                                if c_pal_neg
                                else ((v_wht - l_tbc[act_y_e + spp_c - 1]) * inv_span)
                            )
                            c0_end = 0.0 if c0_end < 0.0 else (1.0 if c0_end > 1.0 else c0_end)
                            c_coarse[0] = 0.25 * c0_end + 0.75 * c_coarse[1]
                            c1_beg = (
                                ((l_tbc[act_y_e + (cw - 1) * spp_c] - v_blk) * inv_span)
                                if c_pal_neg
                                else ((v_wht - l_tbc[act_y_e + (cw - 1) * spp_c]) * inv_span)
                            )
                            c1_beg = 0.0 if c1_beg < 0.0 else (1.0 if c1_beg > 1.0 else c1_beg)
                            c_coarse[cw - 1] = 0.25 * c1_beg + 0.75 * c_coarse[cw - 2]
                    else:
                        if spp_c == 2:
                            for cx in range(cw):
                                b_c = act_y_e + cx * 2
                                v0 = ((l_tbc[b_c] - v_blk) * inv_span) if c_pal_neg else ((v_wht - l_tbc[b_c]) * inv_span)
                                v1 = ((l_tbc[b_c + 1] - v_blk) * inv_span) if c_pal_neg else ((v_wht - l_tbc[b_c + 1]) * inv_span)
                                c0 = 0.0 if v0 < 0.0 else (1.0 if v0 > 1.0 else v0)
                                c1 = 0.0 if v1 < 0.0 else (1.0 if v1 > 1.0 else v1)
                                c_coarse[cx] = 0.5 * (c0 + c1)
                        else:
                            c_off = act_y_e + (spp_c // 2)
                            for cx in range(cw):
                                cv = (
                                    ((l_tbc[c_off + cx * spp_c] - v_blk) * inv_span)
                                    if c_pal_neg
                                    else ((v_wht - l_tbc[c_off + cx * spp_c]) * inv_span)
                                )
                                c_coarse[cx] = 0.0 if cv < 0.0 else (1.0 if cv > 1.0 else cv)
                        if cw >= 6:
                            if not dr_c_flag:
                                c_coarse[0] = c_coarse[1]
                            c_coarse[cw - 2] = c_coarse[cw - 3]
                            c_coarse[cw - 1] = c_coarse[cw - 3]
                        elif cw >= 4:
                            if not dr_c_flag:
                                c_coarse[0] = c_coarse[1]
                            c_coarse[cw - 1] = c_coarse[cw - 2]
                    for px in range(tw):
                        cp = px * c_step
                        ci0 = int(cp)
                        ci1 = ci0 + 1 if ci0 + 1 < cw else ci0
                        cf = cp - ci0
                        c_row_dst[x0 + px] = c_coarse[ci0] * (1.0 - cf) + c_coarse[ci1] * cf

        n_valid = sum(1 for row in valid_tile for v in row if v)
        n_total = max(1, n_r * n_tiles)
        valid_ratio = n_valid / float(n_total)
        med_h = _median_small(self._h_peak_hist[-24:]) if len(self._h_peak_hist) >= 3 else 0.0
        is_dead = (valid_ratio < 0.25) or (med_h > 0.5 and h_peak_ref < 0.15 * med_h and valid_ratio < 0.45)
        if is_dead:
            self._bad_field_streak += 1
            if self.allow_continuous_freewheel and not self._eof:
                self._bad_field_streak = min(self._bad_field_streak, 10000)
                self.last_field_had_sync = False
                # Leave valid_tile as False so NBSCFrameCompositor holds/conceals prior good pixels instead of black flashes
            else:
                if self._bad_field_streak >= 3 or (self._last_was_freewheel and self._freewheel_count >= 2):
                    self._signal_lost = True
                return None
        else:
            self._bad_field_streak = 0
            self._h_peak_hist.append(float(h_peak_ref))
            if len(self._h_peak_hist) > 48:
                del self._h_peak_hist[:-24]

        drops = n_total - n_valid
        avg_spd = (sum(local_speeds) / len(local_speeds)) if local_speeds else self.speed_init
        if (not is_dead) and local_speeds and valid_ratio >= 0.50:
            min_spd = max(0.45, 0.85 * self._speed_anchor)
            max_spd = min(2.35, 1.15 * self._speed_anchor)
            self.speed_init = max(min_spd, min(max_spd, 0.95 * self.speed_init + 0.05 * float(avg_spd)))
            self.vs_len_s = max(32, int(round(self.header.vs_samples / self.speed_init)))
            self.min_rem = int(0.86 * self.field_slot_span / self.speed_init)
        self.speed_ratios.append(avg_spd)
        if len(self.speed_ratios) > 64:
            del self.speed_ratios[:-32]
        f_spd_safe = max(0.45, min(2.35, avg_spd))
        f_start_abs = max(0, int(vs_c) - (self.vs_len_s // 2))
        f_end_abs = int(f_start_abs + round(self.field_slot_span / f_spd_safe))
        vbi_wave: Optional[List[float]] = None
        if self.header.movie_mode and self.ch_idx == 0 and g.movie_preframe_samples > 0 and tracked:
            c0_pf = tracked[0]
            c1_pf = tracked[1] if len(tracked) > 1 else (c0_pf + nom_stride)
            str_pf = max(max(8.0, nom_stride * 0.78), min(nom_stride * 1.25, c1_pf - c0_pf))
            sr_pf = nom_line / str_pf
            pre_end = c0_pf - (hs / 2.0) / sr_pf
            pre_start = pre_end - float(g.movie_preframe_samples) / sr_pf
            if self._np is not None:
                np = self._np
                s_idx = np.clip(
                    pre_start + np.arange(g.movie_preframe_samples, dtype=np.float64) / sr_pf,
                    0.0,
                    float(max(0, rx_len - 1)),
                )
                vbi_wave = cubic_interp_1d_numpy(rx_np, s_idx).tolist()
            else:
                inv_pf = 1.0 / sr_pf
                s_pos = [
                    max(0.0, min(float(max(0, rx_len - 1)), pre_start + vi * inv_pf))
                    for vi in range(g.movie_preframe_samples)
                ]
                vbi_wave = cubic_interp_1d_stdlib(rx_slice, s_pos)
        else:
            vbi_samps = (
                g.vbi_audio_samples_per_ch
                if self.header.is_vbi_audio
                else (
                    g.vbi_data_samples_per_ch
                    if (self.header.has_vbi_data and self.ch_idx == 0)
                    else (g.vbi_vision_samples_per_ch if (self.header.vision_vbi and self.ch_idx == 0) else 0)
                )
            )
            if vbi_samps > 0 and tracked:
                vbi_start = tracked[-1] + (hs / 2.0) / f_spd_safe
                if self._np is not None:
                    np = self._np
                    s_idx = np.clip(
                        vbi_start + np.arange(vbi_samps, dtype=np.float64) / f_spd_safe,
                        0.0,
                        float(max(0, rx_len - 1)),
                    )
                    vbi_wave = cubic_interp_1d_numpy(rx_np, s_idx).tolist()
                else:
                    inv_spd = 1.0 / f_spd_safe
                    s_pos = [vbi_start + vi * inv_spd for vi in range(vbi_samps)]
                    vbi_wave = cubic_interp_1d_stdlib(rx_slice, s_pos)
        return fi, rows_ch, Y_out, C_out, valid_tile, drops, avg_spd, f_start_abs, f_end_abs, vbi_wave

    def pop_ready_fields(
        self,
    ) -> List[Tuple[int, List[int], Any, Any, Any, int, float, int, int, Optional[List[float]]]]:
        out: List[Tuple[int, List[int], Any, Any, Any, int, float, int, int, Optional[List[float]]]] = []
        if self._signal_lost:
            return out

        while True:
            if not self._locked_vsync:
                if not self._try_acquire_first_vsync():
                    break

            if self._pending_vs is None:
                if not self._try_locate_next_vsync():
                    break

            vs_c, fi = self._pending_vs
            buf_end = self._origin_abs + len(self._buf)
            min_end = vs_c + self.field_need
            if not self._eof and buf_end < min_end:
                break
            if self._eof and buf_end < vs_c + (self.vs_len_s // 2) + self.geom.nom_line * 2:
                self._signal_lost = True
                break

            decoded = self._decode_one_field(vs_c, fi)
            self._last_vs_c = vs_c
            self._last_fi = fi
            self._pending_vs = None
            keep_margin = max(
                int(0.04 * self.sr),
                int((self.vs_search_frac + 0.02) * self.est_period) + 2 * self.vs_len_s,
            )
            compact_to = min(
                vs_c + self.field_need - int(0.04 * self.sr),
                int(vs_c + self.est_period) - keep_margin,
            )
            self._compact_before(max(self._origin_abs, compact_to))

            if decoded is not None:
                out.append(decoded)
            elif self._eof or self._signal_lost:
                break

        return out


class _NBSCNoV2HeaderError(RuntimeError):
    """Raised when a WAV contains no verified NBSC v2 N2 FSK header or VITC packet."""


class _ChunkedWavChannelStream:
    """
    Bounded O(1)-memory PCM16 WAV channel reader with optional stateful linear
    resampling to `SAMPLE_RATE` and optional zero-phase overlap-save pre-filtering.
    Never loads the entire WAV into RAM.
    """

    _OLS_CORE: int = 131072
    _OLS_HALO: int = 16384

    def __init__(
        self,
        wav_path: str,
        *,
        pre_filter_fn: Optional[Callable[[Any, int], Any]] = None,
        np_mod: Optional[Any] = None,
        target_sr: Optional[int] = None,
    ) -> None:
        self._wf = wave.open(wav_path, "rb")
        try:
            self.n_ch: int = self._wf.getnchannels()
            sw: int = self._wf.getsampwidth()
            self.sr_in: int = self._wf.getframerate()
            self.n_wav_frames: int = self._wf.getnframes()
            if sw != 2 or self.n_ch < 1 or self.sr_in <= 0 or self.n_wav_frames <= 0:
                raise RuntimeError("Invalid PCM16 WAV input for NBSC decoder.")
            probe = self._wf.readframes(min(64, self.n_wav_frames))
            if not probe:
                raise RuntimeError("Invalid PCM16 WAV input for NBSC decoder.")
            self._wf.setpos(0)
        except Exception:
            self._wf.close()
            raise

        self.sr: int = int(target_sr) if (target_sr is not None and int(target_sr) > 0) else SAMPLE_RATE
        self.total_est_48k: int = max(1, int(round(self.n_wav_frames * float(self.sr) / float(self.sr_in))))
        self._np = np_mod
        self._pre_filter_fn = pre_filter_fn if (pre_filter_fn is not None and np_mod is not None) else None

        # Resampler state (used only when sr_in != SAMPLE_RATE)
        self._rs_pos: float = 0.0
        self._rs_buf: List[List[float]] = [[] for _ in range(self.n_ch)]
        self._rs_eof: bool = False

        # Overlap-save state (used only when _pre_filter_fn is not None)
        self._ols_left: List[List[float]] = [[] for _ in range(self.n_ch)]
        self._ols_pending: List[List[float]] = [[] for _ in range(self.n_ch)]
        self._out_q: List[List[float]] = [[] for _ in range(self.n_ch)]
        self._ols_eof: bool = False
        self.seek_48k(0)

    def close(self) -> None:
        if getattr(self, "_wf", None) is not None:
            try:
                self._wf.close()
            except Exception:
                pass
            self._wf = None  # type: ignore[assignment]

    def __enter__(self) -> "_ChunkedWavChannelStream":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _decode_pcm16_bytes(self, raw: bytes) -> List[List[float]]:
        if not raw:
            return [[] for _ in range(self.n_ch)]
        if self._np is not None:
            np = self._np
            s = np.frombuffer(raw, dtype="<i2").astype(np.float64) * (1.0 / 32768.0)
            if self.n_ch == 1:
                return [s.tolist()]
            n_f = len(s) // self.n_ch
            s2 = s[: n_f * self.n_ch].reshape((n_f, self.n_ch))
            return [s2[:, c].tolist() for c in range(self.n_ch)]
        arr = array.array("h")
        arr.frombytes(raw)
        if sys.byteorder != "little":
            arr.byteswap()
        inv = 1.0 / 32768.0
        if self.n_ch == 1:
            return [[v * inv for v in arr]]
        n_ch = self.n_ch
        return [
            [arr[i] * inv for i in range(c, len(arr) - (n_ch - 1 - c), n_ch)]
            for c in range(n_ch)
        ]

    def _seek_raw_48k(self, pos_48k: int) -> None:
        p = max(0, int(pos_48k))
        if self.sr_in == self.sr:
            self._wf.setpos(min(self.n_wav_frames, p))
        else:
            src_f = float(p) * float(self.sr_in) / float(self.sr)
            src_i = min(self.n_wav_frames, max(0, int(src_f)))
            self._wf.setpos(src_i)
            self._rs_pos = src_f - float(src_i)
            self._rs_buf = [[] for _ in range(self.n_ch)]
            self._rs_eof = False

    def _read_raw_48k_chunk(self, n_48k: int) -> List[List[float]]:
        want = max(1, int(n_48k))
        if self.sr_in == self.sr:
            raw = self._wf.readframes(want)
            return self._decode_pcm16_bytes(raw)

        step = float(self.sr_in) / float(self.sr)
        need_in = int(self._rs_pos + float(want) * step) + 4
        while len(self._rs_buf[0]) < need_in and not self._rs_eof:
            rd = max(4096, need_in - len(self._rs_buf[0]))
            raw = self._wf.readframes(rd)
            if not raw:
                self._rs_eof = True
                break
            dec = self._decode_pcm16_bytes(raw)
            if not dec[0]:
                self._rs_eof = True
                break
            for c in range(self.n_ch):
                self._rs_buf[c].extend(dec[c])

        avail_in = len(self._rs_buf[0])
        if avail_in == 0:
            return [[] for _ in range(self.n_ch)]
        max_in_idx = avail_in - 1
        if self._rs_pos > float(max_in_idx) and self._rs_eof:
            return [[] for _ in range(self.n_ch)]

        out_ch: List[List[float]] = [[] for _ in range(self.n_ch)]
        pos = self._rs_pos
        for _k in range(want):
            i0 = int(pos)
            if i0 >= max_in_idx:
                if not self._rs_eof:
                    break
                if pos > float(max_in_idx) + 1e-9:
                    break
                for c in range(self.n_ch):
                    out_ch[c].append(self._rs_buf[c][max_in_idx])
                pos += step
                break
            fr = pos - float(i0)
            i1 = i0 + 1
            for c in range(self.n_ch):
                b = self._rs_buf[c]
                out_ch[c].append(b[i0] * (1.0 - fr) + b[i1] * fr)
            pos += step

        self._rs_pos = pos
        drop = max(0, min(avail_in - 1, int(self._rs_pos) - 1))
        if drop >= 2048:
            for c in range(self.n_ch):
                del self._rs_buf[c][:drop]
            self._rs_pos -= float(drop)
        return out_ch

    def _read_raw_up_to(self, n_48k: int) -> List[List[float]]:
        acc: List[List[float]] = [[] for _ in range(self.n_ch)]
        while len(acc[0]) < n_48k:
            part = self._read_raw_48k_chunk(min(32768, n_48k - len(acc[0])))
            if not part[0]:
                break
            for c in range(self.n_ch):
                acc[c].extend(part[c])
        return acc

    def seek_48k(self, pos_48k: int) -> None:
        p = max(0, int(pos_48k))
        self._out_q = [[] for _ in range(self.n_ch)]
        self._ols_eof = False
        if self._pre_filter_fn is None:
            self._seek_raw_48k(p)
            return

        halo = self._OLS_HALO
        raw_start = max(0, p - halo)
        self._seek_raw_48k(raw_start)
        left_avail = p - raw_start
        init_ch = self._read_raw_up_to(left_avail + halo)
        if len(init_ch[0]) <= left_avail:
            self._ols_left = [[] for _ in range(self.n_ch)]
            self._ols_pending = [[] for _ in range(self.n_ch)]
            self._ols_eof = True
            return
        for c in range(self.n_ch):
            lp = init_ch[c][:left_avail]
            pad_val = init_ch[c][0]
            if len(lp) < halo:
                lp = [pad_val] * (halo - len(lp)) + lp
            self._ols_left[c] = lp[-halo:]
            self._ols_pending[c] = init_ch[c][left_avail:]

    def _fill_ols_block(self) -> None:
        if self._ols_eof or self._pre_filter_fn is None or self._np is None:
            self._ols_eof = True
            return
        np = self._np
        core = self._OLS_CORE
        halo = self._OLS_HALO
        need_more = (core + halo) - len(self._ols_pending[0])
        if need_more > 0:
            extra = self._read_raw_up_to(need_more)
            for c in range(self.n_ch):
                self._ols_pending[c].extend(extra[c])
        n_pend = len(self._ols_pending[0])
        if n_pend == 0:
            self._ols_eof = True
            return
        if n_pend <= core:
            n_core = n_pend
            for c in range(self.n_ch):
                r_pad = [self._ols_pending[c][-1]] * halo
                win = np.asarray(self._ols_left[c] + self._ols_pending[c] + r_pad, dtype=np.float64)
                y = np.asarray(self._pre_filter_fn(win, self.sr), dtype=np.float64)
                self._out_q[c].extend(y[halo : halo + n_core].tolist())
                self._ols_pending[c] = []
            self._ols_eof = True
        else:
            n_core = core
            for c in range(self.n_ch):
                seg = self._ols_pending[c][: n_core + halo]
                if len(seg) < n_core + halo:
                    seg = seg + [seg[-1]] * ((n_core + halo) - len(seg))
                win = np.asarray(self._ols_left[c] + seg, dtype=np.float64)
                y = np.asarray(self._pre_filter_fn(win, self.sr), dtype=np.float64)
                self._out_q[c].extend(y[halo : halo + n_core].tolist())
                self._ols_left[c] = self._ols_pending[c][n_core - halo : n_core]
                self._ols_pending[c] = self._ols_pending[c][n_core:]

    def read_chunk(self, n_48k: int = 8192) -> List[List[float]]:
        want = max(1, int(n_48k))
        if self._pre_filter_fn is None:
            return self._read_raw_48k_chunk(want)
        while len(self._out_q[0]) < want and not self._ols_eof:
            self._fill_ols_block()
        if not self._out_q[0]:
            return [[] for _ in range(self.n_ch)]
        take = min(want, len(self._out_q[0]))
        out: List[List[float]] = []
        for c in range(self.n_ch):
            out.append(self._out_q[c][:take])
            del self._out_q[c][:take]
        return out


class NBSCStreamDecoder:
    """
    Stateful streaming multi-channel NBSC v2 decoder bridging verified audio
    chunks to `NBSCFrameCompositor` -> `NBSCVideoFrame`.
    """

    def __init__(
        self,
        header: NBSCStreamHeader,
        speed_init: float,
        start_abs: int,
        vitc_recovered: bool,
        input_channels: int = 1,
        sample_rate: int = SAMPLE_RATE,
        compensation: Optional[Any] = None,
        tbc_tier: str = "tier2_frac_phase",
        skip_live_split_audio: bool = False,
        movie_restore_dar: bool = True,
        live_mode: bool = False,
        enable_crt_v2: bool = True,
        v2_throttle_cfg: Optional[Any] = None,
        v2_telemetry: Optional[Any] = None,
        v2_scene: str = "",
        v2_run_tag: str = "",
        v2_clean_refs_160: Optional[Sequence[Any]] = None,
        v2_throttle_matched_refs_160: Optional[Sequence[Any]] = None,
        lock_mode: str = "hard",
        allow_continuous_freewheel: Optional[bool] = None,
        looseness: float = 0.0,
    ) -> None:
        self.header = header
        self.geom = header.derived_geometry(sample_rate=sample_rate)
        self.sample_rate = int(sample_rate)
        self.active_channels = max(1, min(int(header.channels), int(input_channels)))
        self.vitc_recovered = bool(vitc_recovered)
        self.compensation = compensation
        self.tbc_tier = str(tbc_tier or "tier2_frac_phase")
        self._skip_live_split_audio = bool(skip_live_split_audio)
        self.movie_restore_dar = bool(movie_restore_dar)
        self.lock_mode = _normalize_lock_mode(lock_mode)
        self.looseness = max(0.0, min(1.0, float(looseness)))
        self.tolerance = resolve_decoder_tolerance(
            compensation=compensation,
            lock_mode=self.lock_mode,
            looseness=self.looseness,
            fps=header.fps,
        )
        self._enable_crt_v2 = bool(enable_crt_v2)
        eff_freewheel = (
            (self.lock_mode in ("soft", "force"))
            if allow_continuous_freewheel is None
            else bool(allow_continuous_freewheel)
        )
        eff_crt_v2 = False if self.lock_mode == "force" else self._enable_crt_v2

        self._np = _try_import_numpy()
        self.is_movie_mode = bool(getattr(header, "movie_mode", False))
        self.is_movie_fdm = bool(getattr(header, "is_movie_fdm", False))
        self.is_movie_mode_v2 = bool(getattr(header, "is_movie_mode_v2", False))
        self._v2_decoder: Optional[Any] = None
        if self.is_movie_mode_v2:
            from Reely_Core.NBSC_Plus.nbsc_movie_v2 import (
                AutoThrottleConfig,
                NBSCMovieV2StreamDecoder,
            )
            from Reely_Core.NBSC_Plus.tape_profiles import get_tape_profile_by_id

            prof = get_tape_profile_by_id(header.movie_v2_profile_id)
            eff_throttle = (
                v2_throttle_cfg
                if v2_throttle_cfg is not None
                else (AutoThrottleConfig(budget_ms=prof.native_budget_ms) if live_mode else None)
            )
            if getattr(header, "movie_v2_is_stereo", False):
                from Reely_Core.NBSC_Plus.nbsc_movie_v2_stereo import NBSCMovieV2StereoStreamDecoder

                self._v2_decoder = NBSCMovieV2StereoStreamDecoder(
                    header=header,
                    speed_init=speed_init,
                    start_abs=start_abs,
                    sample_rate=self.sample_rate,
                    enable_crt=bool(eff_crt_v2),
                    throttle_cfg=eff_throttle,
                    telemetry=v2_telemetry,
                    scene=v2_scene,
                    run_tag=v2_run_tag,
                    clean_refs_160=v2_clean_refs_160,
                    throttle_matched_refs_160=v2_throttle_matched_refs_160,
                    allow_continuous_freewheel=eff_freewheel,
                )
            else:
                self._v2_decoder = NBSCMovieV2StreamDecoder(
                    header=header,
                    speed_init=speed_init,
                    start_abs=start_abs,
                    sample_rate=self.sample_rate,
                    enable_crt=bool(eff_crt_v2),
                    throttle_cfg=eff_throttle,
                    telemetry=v2_telemetry,
                    scene=v2_scene,
                    run_tag=v2_run_tag,
                    clean_refs_160=v2_clean_refs_160,
                    throttle_matched_refs_160=v2_throttle_matched_refs_160,
                    allow_continuous_freewheel=eff_freewheel,
                )
            self.compositor: Any = None
            self.backend = "movie_v2_numpy"
            self._fdm_demod: Optional[_MovieFDMDemodStream] = None
            self._fdm_fadein_done: bool = False
            self.trackers = []
            self._ch_queues: List[deque] = []
            self._split_r_buf: List[float] = []
            self._split_r_origin: int = 0
            self._split_r_cursor: Optional[int] = None
            self._split_r_hp_prev_x: float = 0.0
            self._split_r_hp_prev_y: float = 0.0
            self._split_r_rms_hist: List[float] = []
            self._split_r_pk_abs: float = 0.0
            self._split_r_gate_prev: float = 1.0
            self.first_split_a0: Optional[int] = None
            self.last_split_a1: int = 0
            self._vbi_prev_tail: float = 0.0
            self._aud_sample_accum: float = 0.0
            self.vbi_data_packets: List[bytes] = []
            self.vbi_data_crc_checks: int = 0
            self.vbi_data_crc_passes: int = 0
            self.vision_tracker = NBSCVisionDecoderTracker(enabled=False, color=True)
            self.vision_packets: List[Tuple[int, int, int]] = []
            self._last_movie_hdr: Optional[NBSCMovieFrameHeader] = None
            self.movie_preframe_crc_checks: int = 0
            self.movie_preframe_crc_passes: int = 0
            self.movie_mode_counts: Dict[int, int] = {0: 0, 1: 0, 2: 0, 3: 0}
            self.frames_decoded = 0
            self.dropouts_concealed = 0
            self.speed_ratio = float(speed_init)
            return
        if self.is_movie_mode:
            self.compositor: Any = NBSCMovieCompositor(
                header, use_numpy=(self._np is not None), restore_dar=self.movie_restore_dar
            )
        else:
            self.compositor = NBSCFrameCompositor(header, use_numpy=(self._np is not None))
        self.backend = self.compositor.backend
        if self.is_movie_fdm:
            fdm_p = header.movie_fdm_params
            self._fdm_demod: Optional[_MovieFDMDemodStream] = _MovieFDMDemodStream(
                pilot_hz=float(fdm_p["pilot_hz"]),
                audio_lp_hz=float(fdm_p["audio_lp_hz"]),
                speed_hint=float(speed_init),
                sr=self.sample_rate,
                np_mod=self._np,
            )
        else:
            self._fdm_demod = None
        self._fdm_fadein_done: bool = False
        self.trackers = [
            _NBSCChannelTracker(
                header=header,
                geom=self.geom,
                speed_init=speed_init,
                start_abs=start_abs,
                ch_idx=ch_i,
                prefer_field0=(not vitc_recovered),
                sr=self.sample_rate,
                np_mod=self._np,
                compensation=compensation,
                tbc_tier=self.tbc_tier,
                allow_continuous_freewheel=eff_freewheel,
                tolerance=self.tolerance,
            )
            for ch_i in range(self.active_channels)
        ]
        self._ch_queues: List[deque] = [deque(maxlen=64) for _ in range(self.active_channels)]
        self._split_r_buf: List[float] = []
        self._split_r_origin: int = 0
        self._split_r_cursor: Optional[int] = None
        self._split_r_hp_prev_x: float = 0.0
        self._split_r_hp_prev_y: float = 0.0
        self._split_r_rms_hist: List[float] = []
        self._split_r_pk_abs: float = 0.0
        self._split_r_gate_prev: float = 1.0
        self.first_split_a0: Optional[int] = None
        self.last_split_a1: int = 0
        self._vbi_prev_tail: float = 0.0
        self._aud_sample_accum: float = 0.0
        self.vbi_data_packets: List[bytes] = []
        self.vbi_data_crc_checks: int = 0
        self.vbi_data_crc_passes: int = 0
        self.vision_tracker = NBSCVisionDecoderTracker(
            enabled=bool(header.vision_vbi and not self.is_movie_mode),
            color=bool(header.color),
        )
        self.vision_packets: List[Tuple[int, int, int]] = []
        self._last_movie_hdr: Optional[NBSCMovieFrameHeader] = None
        self.movie_preframe_crc_checks: int = 0
        self.movie_preframe_crc_passes: int = 0
        self.movie_mode_counts: Dict[int, int] = {0: 0, 1: 0, 2: 0, 3: 0}
        self.frames_decoded = 0
        self.dropouts_concealed = 0
        self.speed_ratio = float(speed_init)

    def _trim_prelock_split_r(self) -> None:
        if self._split_r_cursor is None and self.trackers and not self._ch_queues[0]:
            drop_r = self.trackers[0]._origin_abs - self._split_r_origin - 4096
            if drop_r > 4096:
                drop_n = min(len(self._split_r_buf), drop_r)
                del self._split_r_buf[:drop_n]
                self._split_r_origin += drop_n

    def _sync_v2_stats(self) -> None:
        dec = self._v2_decoder
        if dec is None:
            return
        self.frames_decoded = int(dec.frames_decoded)
        self.dropouts_concealed = int(dec.dropouts_concealed)
        self.speed_ratio = float(dec.speed_ratio)
        self.movie_preframe_crc_checks = int(dec.crc_checks)
        self.movie_preframe_crc_passes = int(dec.crc_passes)
        self.movie_mode_counts = dict(dec.mode_counts)

    def set_v2_crt_enabled(self, enabled: bool) -> None:
        self._enable_crt_v2 = bool(enabled)
        if self._v2_decoder is not None:
            self._v2_decoder.set_crt_enabled(False if self.lock_mode == "force" else self._enable_crt_v2)

    def _apply_tolerance_to_children(self) -> None:
        self.tolerance = resolve_decoder_tolerance(
            compensation=self.compensation,
            lock_mode=self.lock_mode,
            looseness=self.looseness,
            fps=self.header.fps,
        )
        if self._v2_decoder is not None and hasattr(self._v2_decoder, "apply_tolerance"):
            self._v2_decoder.apply_tolerance(self.tolerance)
        for t in self.trackers:
            t.apply_tolerance(self.tolerance)

    def set_looseness(self, looseness: float) -> None:
        """Adjust decoder looseness (`0.0 .. 1.0`) in-place without clearing buffers."""
        self.looseness = max(0.0, min(1.0, float(looseness)))
        self._apply_tolerance_to_children()

    def set_lock_mode(self, mode: str) -> None:
        """Switch decoder lock mode (`hard` | `soft` | `force`) in-place preserving buffers & compositor."""
        norm = _normalize_lock_mode(mode)
        self.lock_mode = norm
        freewheel = norm in ("soft", "force")
        if self._v2_decoder is not None:
            if hasattr(self._v2_decoder, "set_allow_continuous_freewheel"):
                self._v2_decoder.set_allow_continuous_freewheel(freewheel)
            self._v2_decoder.set_crt_enabled(False if norm == "force" else self._enable_crt_v2)
        else:
            for t in self.trackers:
                t.set_allow_continuous_freewheel(freewheel)
        self._apply_tolerance_to_children()

    @property
    def has_sync_lock(self) -> bool:
        """True if active tracker(s) locked real V-Sync on the most recent field."""
        if self._v2_decoder is not None:
            return bool(getattr(self._v2_decoder, "has_sync_lock", False))
        return any(
            t._locked_vsync
            and t.last_field_had_sync
            and (not t._last_was_freewheel)
            and (not t._signal_lost)
            for t in self.trackers
        )

    def reanchor_trackers(
        self,
        start_abs: int,
        speed_init: float,
        tail_chs: Optional[Sequence[Sequence[float]]] = None,
    ) -> List[NBSCVideoFrame]:
        """Re-anchor all channel trackers cleanly past a newly recovered N2 leader while preserving compositor."""
        for t in self.trackers:
            t.reanchor(start_abs=start_abs, speed_init=speed_init)
        for q in self._ch_queues:
            q.clear()
        if tail_chs and tail_chs[0]:
            return self.feed_channels(tail_chs)
        return []

    def feed_channels(self, ch_floats: Sequence[Sequence[float]]) -> List[NBSCVideoFrame]:
        t0 = time.monotonic()
        if self.is_movie_mode_v2 and self._v2_decoder is not None:
            if getattr(self._v2_decoder, "is_stereo", False):
                ch_l = ch_floats[0] if ch_floats else ()
                ch_r = ch_floats[1] if len(ch_floats) >= 2 else ch_l
                frames = self._v2_decoder.feed_stereo(ch_l, ch_r)
            else:
                frames = self._v2_decoder.feed(ch_floats[0] if ch_floats else ())
            self._sync_v2_stats()
            return frames
        if self.is_movie_fdm and self._fdm_demod is not None:
            v_out, a_out = self._fdm_demod.process(ch_floats[0])
            if a_out:
                self._split_r_buf.extend(a_out)
            if v_out:
                self.trackers[0].feed(v_out)
                for rec in self.trackers[0].pop_ready_fields():
                    self._ch_queues[0].append(rec)
            frames = self._drain_matched_fields(t0)
            self._trim_prelock_split_r()
            return frames

        if self.header.is_split_audio and not self._skip_live_split_audio and len(ch_floats) >= 2:
            r_chunk = ch_floats[1]
            l_len = len(ch_floats[0])
            if len(r_chunk) < l_len:
                r_chunk = list(r_chunk) + [0.0] * (l_len - len(r_chunk))
            self._split_r_buf.extend(r_chunk[:l_len])
        for ch_i in range(self.active_channels):
            src = ch_floats[ch_i] if ch_i < len(ch_floats) else ch_floats[0]
            self.trackers[ch_i].feed(src)
            for rec in self.trackers[ch_i].pop_ready_fields():
                self._ch_queues[ch_i].append(rec)
        frames = self._drain_matched_fields(t0)
        if self.header.is_split_audio and not self._skip_live_split_audio:
            self._trim_prelock_split_r()
        return frames

    def mark_eof(self) -> List[NBSCVideoFrame]:
        t0 = time.monotonic()
        if self.is_movie_mode_v2 and self._v2_decoder is not None:
            frames = self._v2_decoder.mark_eof()
            self._sync_v2_stats()
            return frames
        if self.is_movie_fdm and self._fdm_demod is not None:
            v_tail, a_tail = self._fdm_demod.flush()
            if a_tail:
                self._split_r_buf.extend(a_tail)
            if v_tail:
                self.trackers[0].feed(v_tail)
                for rec in self.trackers[0].pop_ready_fields():
                    self._ch_queues[0].append(rec)
        for ch_i in range(self.active_channels):
            self.trackers[ch_i].mark_eof()
            for rec in self.trackers[ch_i].pop_ready_fields():
                self._ch_queues[ch_i].append(rec)
        return self._drain_matched_fields(t0)

    @property
    def signal_lost(self) -> bool:
        if self.is_movie_mode_v2 and self._v2_decoder is not None:
            return bool(self._v2_decoder.signal_lost)
        return all(t._signal_lost for t in self.trackers)

    def _synthesize_dead_channel_field(
        self, ch_idx: int, ref_rec: Tuple[int, List[int], Any, Any, Any, int, float, int, int, Optional[List[float]]]
    ) -> Tuple[int, List[int], Any, Any, Any, int, float, int, int, Optional[List[float]]]:
        """Build an all-dropout concealed field record when one stereo channel drops out early."""
        fi = int(ref_rec[0])
        all_rows = list(range(fi, self.geom.height, max(1, self.header.interlace)))
        rows_ch = all_rows if (self.active_channels == 1 or self.is_movie_mode) else all_rows[ch_idx :: self.active_channels]
        n_r = len(rows_ch)
        w = self.geom.width
        n_tiles = self.geom.n_tiles
        if self._np is not None:
            np = self._np
            y_z = np.zeros((n_r, w), dtype=np.float64)
            c_z = np.full((n_r, w), 0.5, dtype=np.float64)
        else:
            y_z = [[0.0] * w for _ in range(n_r)]
            c_z = [[0.5] * w for _ in range(n_r)]
        vt = [[False] * n_tiles for _ in range(n_r)]
        vbi_z = [0.0] * len(ref_rec[9]) if ref_rec[9] is not None else None
        return fi, rows_ch, y_z, c_z, vt, n_r * n_tiles, float(ref_rec[6]), int(ref_rec[7]), int(ref_rec[8]), vbi_z

    def _drain_matched_fields(self, batch_t0: float) -> List[NBSCVideoFrame]:
        out: List[NBSCVideoFrame] = []
        while True:
            if not all(self._ch_queues[c] for c in range(self.active_channels)):
                if self.active_channels > 1 and not self.signal_lost:
                    live_c = next((c for c in range(self.active_channels) if self._ch_queues[c]), None)
                    can_fill = live_c is not None and all(
                        (bool(self._ch_queues[c]) or self.trackers[c]._signal_lost)
                        for c in range(self.active_channels)
                    )
                    if can_fill and live_c is not None:
                        ref_head = self._ch_queues[live_c][0]
                        for c in range(self.active_channels):
                            if not self._ch_queues[c] and self.trackers[c]._signal_lost:
                                self._ch_queues[c].append(self._synthesize_dead_channel_field(c, ref_head))
                    else:
                        break
                else:
                    break
            t_fr0 = time.monotonic()
            popped = [self._ch_queues[c].popleft() for c in range(self.active_channels)]
            drops = sum(r[5] for r in popped)
            avg_spd = sum(r[6] for r in popped) / float(len(popped))

            audio_pcm = b""
            pb_fps = self.header.exact_playback_fps(self.sample_rate) if self.header.has_audio else max(0.25, self.header.fps)
            slot_exact_f = float(self.sample_rate) / pb_fps
            exact_n = slot_exact_f + self._aud_sample_accum
            target_n = max(1, int(round(exact_n)))
            self._aud_sample_accum = exact_n - float(target_n)

            rx_vision_meta: Optional[NBSCVisionMetadata] = None
            rx_vision_ok: bool = False

            if self.is_movie_fdm:
                f_start_abs, f_end_abs = popped[0][7], popped[0][8]
                if self.first_split_a0 is None:
                    self.first_split_a0 = max(0, int(f_start_abs))
                self.last_split_a1 = max(self.last_split_a1, int(f_end_abs))
                if self._split_r_buf or self._split_r_origin > 0:
                    a0 = f_start_abs if self._split_r_cursor is None else self._split_r_cursor
                    a1 = max(a0 + 16, f_end_abs)
                    rel0 = max(0, a0 - self._split_r_origin)
                    rel1 = max(rel0, min(len(self._split_r_buf), a1 - self._split_r_origin))
                    seg = self._split_r_buf[rel0:rel1]
                    self._split_r_cursor = a1
                    keep_from = a1 - 4096
                    if keep_from > self._split_r_origin + 4096:
                        drop_n = min(len(self._split_r_buf), keep_from - self._split_r_origin)
                        del self._split_r_buf[:drop_n]
                        self._split_r_origin += drop_n
                    if seg:
                        alpha_hp = 1.0 / (1.0 + 2.0 * math.pi * 40.0 / float(self.sample_rate))
                        px = self._split_r_hp_prev_x
                        py = self._split_r_hp_prev_y
                        seg_hp = [0.0] * len(seg)
                        for idx_s, xv in enumerate(seg):
                            xf = float(xv)
                            yv = alpha_hp * (py + xf - px)
                            px = xf
                            py = yv
                            seg_hp[idx_s] = yv
                        self._split_r_hp_prev_x = px
                        self._split_r_hp_prev_y = py
                        if not self._fdm_fadein_done:
                            fade_n = min(len(seg_hp), int(round(0.010 * float(self.sample_rate))))
                            denom_f = float(max(1, fade_n - 1))
                            for fi_s in range(fade_n):
                                seg_hp[fi_s] *= 0.5 * (1.0 - math.cos(math.pi * float(fi_s) / denom_f))
                            self._fdm_fadein_done = True
                        audio_pcm = float_samples_to_pcm16_48k_bytes(
                            seg_hp, self.sample_rate, target_n, gain=1.0
                        )
            elif self.header.is_split_audio:
                f_start_abs, f_end_abs = popped[0][7], popped[0][8]
                if self.first_split_a0 is None:
                    self.first_split_a0 = max(0, int(f_start_abs))
                self.last_split_a1 = max(self.last_split_a1, int(f_end_abs))
                if not self._skip_live_split_audio and (self._split_r_buf or self._split_r_origin > 0):
                    a0 = f_start_abs if self._split_r_cursor is None else self._split_r_cursor
                    a1 = max(a0 + 16, f_end_abs)
                    rel0 = max(0, a0 - self._split_r_origin)
                    rel1 = max(rel0, min(len(self._split_r_buf), a1 - self._split_r_origin))
                    seg = self._split_r_buf[rel0:rel1]
                    self._split_r_cursor = a1
                    keep_from = a1 - 4096
                    if keep_from > self._split_r_origin + 4096:
                        drop_n = min(len(self._split_r_buf), keep_from - self._split_r_origin)
                        del self._split_r_buf[:drop_n]
                        self._split_r_origin += drop_n
                    if seg:
                        alpha_hp = 1.0 / (1.0 + 2.0 * math.pi * 40.0 / float(self.sample_rate))
                        px = self._split_r_hp_prev_x
                        py = self._split_r_hp_prev_y
                        seg_hp: List[float] = [0.0] * len(seg)
                        sq_acc = 0.0
                        pk_seg = 0.0
                        for idx_s, xv in enumerate(seg):
                            xf = float(xv)
                            yv = alpha_hp * (py + xf - px)
                            px = xf
                            py = yv
                            seg_hp[idx_s] = yv
                            sq_acc += yv * yv
                            ay = abs(yv)
                            if ay > pk_seg:
                                pk_seg = ay
                        self._split_r_hp_prev_x = px
                        self._split_r_hp_prev_y = py
                        rms_seg = math.sqrt(sq_acc / float(len(seg_hp)))
                        self._split_r_rms_hist.append(rms_seg)
                        if len(self._split_r_rms_hist) > 48:
                            del self._split_r_rms_hist[:-48]
                        self._split_r_pk_abs = max(pk_seg, 0.9992 * self._split_r_pk_abs)
                        base_gain = min(2.4, 0.82 / max(self._split_r_pk_abs, 0.22))
                        if len(self._split_r_rms_hist) >= 6:
                            h_sorted = sorted(self._split_r_rms_hist)
                            floor_est = h_sorted[int(0.15 * (len(h_sorted) - 1))]
                        else:
                            floor_est = 0.0
                        gate_thr = min(0.042, max(0.0008, 1.30 * floor_est))
                        target_gate = 1.0 if rms_seg >= gate_thr else max(0.05, (rms_seg / gate_thr) ** 3.0)
                        g0 = self._split_r_gate_prev
                        self._split_r_gate_prev = target_gate
                        if abs(g0 - 1.0) > 1e-4 or abs(target_gate - 1.0) > 1e-4:
                            inv_n = 1.0 / float(max(1, len(seg_hp) - 1))
                            dg = target_gate - g0
                            seg_hp = [seg_hp[k] * (g0 + dg * float(k) * inv_n) for k in range(len(seg_hp))]
                        audio_pcm = float_samples_to_pcm16_48k_bytes(
                            seg_hp, self.sample_rate, target_n, gain=base_gain
                        )
                if (not self.is_movie_mode) and self.header.vision_vbi and popped[0][9]:
                    rx_vision_meta, rx_vision_ok = decode_vision_vbi_wave(popped[0][9])
            elif self.header.is_vbi_audio:
                v_waves = [r[9] for r in popped if r[9]]
                if len(v_waves) == self.active_channels:
                    blk_f, crc_a, v_meta_a = decode_vbi_audio_field_waves_ex(
                        v_waves,
                        self.header.audio_code,
                        max(16, self.geom.vbi_audio_block_samples),
                        prev_tail=self._vbi_prev_tail,
                        expect_vision=bool(self.header.vision_vbi),
                    )
                    if self.header.vision_vbi:
                        rx_vision_meta = v_meta_a
                        rx_vision_ok = bool(crc_a and v_meta_a is not None)
                    if blk_f:
                        self._vbi_prev_tail = float(blk_f[-1])
                        audio_pcm = float_samples_to_pcm16_48k_bytes(
                            blk_f, self.header.vbi_audio_sr_hz, target_n, gain=1.0
                        )
            elif self.header.has_vbi_data and popped[0][9]:
                pkt_bytes, crc_ok, _ph_rms = demodulate_vbi_dpsk_packet(
                    popped[0][9],
                    VBI_DATA_PAYLOAD_BYTES,
                    mode=self.header.vbi_mod_mode,
                    sr=self.sample_rate,
                    speed_hint=1.0,
                )
                self.vbi_data_crc_checks += 1
                if crc_ok and pkt_bytes is not None:
                    self.vbi_data_crc_passes += 1
                    self.vbi_data_packets.append(pkt_bytes)
                    if self.header.vision_vbi:
                        rx_vision_meta = extract_vision_from_vbi_data_payload(pkt_bytes)
                        rx_vision_ok = rx_vision_meta is not None
            elif self.header.vision_vbi and popped[0][9]:
                rx_vision_meta, rx_vision_ok = decode_vision_vbi_wave(popped[0][9])

            if self.is_movie_mode:
                m_hdr: Optional[NBSCMovieFrameHeader] = None
                m_ok = False
                if popped[0][9]:
                    self.movie_preframe_crc_checks += 1
                    m_hdr, m_ok = decode_movie_preframe_wave(popped[0][9])
                    if m_ok and m_hdr is not None:
                        self.movie_preframe_crc_passes += 1
                        self._last_movie_hdr = m_hdr
                if m_hdr is None:
                    prev_m = self._last_movie_hdr
                    m_hdr = NBSCMovieFrameHeader(
                        grid_mode=prev_m.grid_mode if prev_m is not None else 0,
                        cb_phase=((prev_m.cb_phase ^ 1) if prev_m is not None else (self.frames_decoded & 1)),
                        scene_cut=False,
                        block_75_mode=prev_m.block_75_mode if prev_m is not None else False,
                        ch2_detail=(self.active_channels >= 2) if prev_m is None else prev_m.ch2_detail,
                        freeze_phase=0,
                        bitmap_bits=prev_m.bitmap_bits if prev_m is not None else (),
                    )
                self.movie_mode_counts[int(m_hdr.grid_mode)] = self.movie_mode_counts.get(int(m_hdr.grid_mode), 0) + 1
                comp_recs = [(r[0], r[1], r[2], r[3], r[4]) for r in popped]
                rgb_bytes = self.compositor.push_movie_field_rgb_bytes(comp_recs, movie_hdr=m_hdr)
                out_w = self.geom.width * 2
                out_h = self.header.movie_dar_height(restore_dar=self.movie_restore_dar)
            else:
                if self.vision_tracker.enabled:
                    act_vision = self.vision_tracker.update(rx_vision_meta, rx_vision_ok)
                    if rx_vision_ok and rx_vision_meta is not None and len(self.vision_packets) < 256:
                        self.vision_packets.append(
                            (rx_vision_meta.luma_compand, rx_vision_meta.chroma_bias, rx_vision_meta.region_hint)
                        )
                    comp_recs = []
                    for r in popped:
                        yd, cd = self.vision_tracker.decompand_field_rows(
                            r[2], r[3], r[1], self.geom.height, act_vision, np_mod=self._np
                        )
                        comp_recs.append((r[0], r[1], yd, cd, r[4]))
                else:
                    comp_recs = [(r[0], r[1], r[2], r[3], r[4]) for r in popped]

                rgb_bytes = self.compositor.push_field_rgb_bytes(comp_recs)
                out_w = self.geom.width
                out_h = self.geom.height
            if self.header.is_rotated_vertical:
                rgb_bytes, out_w, out_h = rotate_rgb24_ccw90_bytes(rgb_bytes, out_w, out_h)

            dec_ms = (time.monotonic() - t_fr0) * 1000.0
            # Include tracker batch amortisation on first emitted frame
            if not out:
                dec_ms += (t_fr0 - batch_t0) * 1000.0

            self.dropouts_concealed += drops
            self.speed_ratio = avg_spd
            frame = NBSCVideoFrame(
                rgb_bytes=rgb_bytes,
                width=out_w,
                height=out_h,
                frame_index=self.frames_decoded,
                field_index=popped[0][0],
                fps=self.header.exact_playback_fps(self.sample_rate) if self.header.has_audio else self.header.fps,
                speed_ratio=round(avg_spd, 4),
                dropouts_concealed=drops,
                decode_ms=round(dec_ms, 2),
                capture_ts=time.monotonic(),
                vitc_recovered=self.vitc_recovered,
                audio_pcm_48k=audio_pcm,
            )
            self.frames_decoded += 1
            out.append(frame)
        return out

    @classmethod
    def stream_decode_wav(
        cls,
        wav_path: str,
        on_frame: Callable[[NBSCVideoFrame], None],
        *,
        compensation: Optional[Any] = None,
        pre_filter_fn: Optional[Callable[[Any, int], Any]] = None,
        tbc_tier: str = "tier2_frac_phase",
        skip_live_split_audio: bool = False,
        movie_restore_dar: bool = True,
        enable_crt_v2: bool = True,
        v2_throttle_cfg: Optional[Any] = None,
        v2_telemetry: Optional[Any] = None,
        v2_scene: str = "",
        v2_run_tag: str = "",
        v2_clean_refs_160: Optional[Sequence[Any]] = None,
        v2_throttle_matched_refs_160: Optional[Sequence[Any]] = None,
        lock_mode: str = "hard",
        looseness: float = 0.0,
    ) -> Tuple[NBSCStreamHeader, Dict[str, Any]]:
        """
        Bounded O(1)-memory streaming WAV -> `NBSCVideoFrame` decoder.
        Reads `wav_path` in small PCM16 chunks, verifies the `N2` leader or mid-tape
        VITC packet, and invokes `on_frame(frame)` incrementally without buffering
        full-file audio or RGB frames in RAM.
        """
        comp_active = bool(compensation is not None and getattr(compensation, "active", False))
        comp_speed_hint = float(getattr(compensation, "speed_ratio", 1.0) or 1.0) if comp_active else 1.0
        np_mod = _try_import_numpy()

        eff_pre_filter = pre_filter_fn
        if eff_pre_filter is None and comp_active and np_mod is not None:
            raw_de = getattr(compensation, "de_emphasis_db", None)
            hpf_cut = float(getattr(compensation, "hpf_cutoff_hz", 0.0) or 0.0)
            if isinstance(raw_de, dict):
                de_pts = tuple(sorted((float(k), float(v)) for k, v in raw_de.items()))
            elif raw_de:
                de_pts = tuple((float(p[0]), float(p[1])) for p in raw_de)
            else:
                de_pts = ()
            has_de = any(abs(v) > 0.25 for _f, v in de_pts)
            if has_de or hpf_cut > 36.0:
                from Reely_Core.audio.deck_calibration import apply_eq_curve_numpy

                max_pos_db = max((float(v) for _f, v in de_pts if float(v) > 0.0), default=0.0)
                eq_scale = min(1.0, 0.90 / (10.0 ** (max_pos_db / 20.0)))

                def _cal_eq_fn(sig_arr: Any, sr_val: int) -> Any:
                    return apply_eq_curve_numpy(
                        sig_arr, sr_val, de_pts, hpf_hz=hpf_cut, normalize_peak=False
                    ) * eq_scale

                eff_pre_filter = _cal_eq_fn

        with wave.open(wav_path, "rb") as _wf_peek:
            _wav_in_sr = int(_wf_peek.getframerate())
        _probe_target_sr = 44100 if _wav_in_sr == 44100 else SAMPLE_RATE

        stream = _ChunkedWavChannelStream(
            wav_path, pre_filter_fn=eff_pre_filter, np_mod=np_mod, target_sr=_probe_target_sr
        )
        try:
            sr = stream.sr
            total_est = stream.total_est_48k
            pos_init = 0

            # 1. Bounded O(1) delayed pilot onset scan (<= 30s decimated to 12 kHz -> < 3 MB)
            if total_est > int(6.0 * sr):
                decim = max(1, sr // 12000)
                max_scan = min(total_est, int(30.0 * sr))
                sub_pilot: List[float] = []
                read_so_far = 0
                rem_mod = 0
                while read_so_far < max_scan:
                    ch_blk = stream.read_chunk(min(16384, max_scan - read_so_far))
                    if not ch_blk[0]:
                        break
                    c0 = ch_blk[0]
                    sub_pilot.extend(c0[rem_mod::decim])
                    rem_mod = (rem_mod - len(c0)) % decim
                    read_so_far += len(c0)
                if sub_pilot:
                    # Reuse exact Goertzel onset detector on decimated buffer directly
                    onset_12k = _locate_delayed_pilot_onset(
                        sub_pilot, sr // decim, max_scan_sec=30.0, speed_hint=comp_speed_hint
                    )
                    if onset_12k is not None:
                        onset_48k = onset_12k * decim
                        if onset_48k > int(1.5 * sr):
                            pos_init = max(0, onset_48k - int(0.45 * sr))
                del sub_pilot

            # 2. Incremental header / VITC verification
            stream.seek_48k(pos_init)
            verifier = NBSCStreamVerifier(
                sample_rate=sr,
                pilot_hz=PILOT_HZ,
                verify_timeout_sec=8.5,
                compensation=compensation,
                looseness=looseness,
            )
            verified_hdr: Optional[NBSCStreamHeader] = None
            verified_speed: float = comp_speed_hint
            verified_vitc: bool = False
            data_start_global: int = pos_init
            reached_eof_in_verify = False

            while True:
                ch_v = stream.read_chunk(2048)
                if not ch_v[0]:
                    reached_eof_in_verify = True
                    st_eof = verifier.finish_eof()
                    if st_eof == "VERIFIED" and verifier.header is not None:
                        verified_hdr = verifier.header
                        verified_speed = verifier.speed_ratio
                        verified_vitc = verifier.vitc_recovered
                        data_start_global = pos_init + verifier.data_start_sample
                    break
                st = verifier.feed(ch_v[0])
                if st == "VERIFIED" and verifier.header is not None:
                    verified_hdr = verifier.header
                    verified_speed = verifier.speed_ratio
                    verified_vitc = verifier.vitc_recovered
                    data_start_global = pos_init + verifier.data_start_sample
                    break
                if st == "REJECTED":
                    break

            # 3. Sliding-window mid-tape VITC / leader fallback if spliced past 8.5s
            if verified_hdr is None and not reached_eof_in_verify:
                scan_pos = max(pos_init, pos_init + int(6.5 * sr))
                max_vitc_pos = min(total_est, pos_init + int(60.0 * sr))
                win_len = int(4.0 * sr)
                hop_len = int(2.5 * sr)
                stream.seek_48k(scan_pos)
                win_buf: List[float] = []
                win_base = scan_pos
                full_deltas = (
                    0.0, -0.012, 0.012, -0.025, 0.025, -0.038, 0.038, -0.05, 0.05, -0.062, 0.062, -0.075, 0.075
                )
                while win_base < max_vitc_pos:
                    while len(win_buf) < win_len:
                        part_w = stream.read_chunk(min(8192, win_len - len(win_buf)))
                        if not part_w[0]:
                            break
                        win_buf.extend(part_w[0])
                    if len(win_buf) < int(0.45 * sr):
                        break
                    for baud_try in (VITC_BAUD, LEADER_BAUD):
                        h_try, end_rel, spd_try = _scan_fsk_packets(
                            win_buf,
                            sr,
                            baud_try,
                            speed_hint=verifier.speed_hint,
                            decimate_2x=True,
                            np_mod=np_mod,
                            speed_deltas=full_deltas,
                        )
                        if h_try is not None:
                            verified_hdr = h_try
                            verified_speed = spd_try
                            verified_vitc = True
                            data_start_global = win_base + max(0, int(end_rel))
                            break
                    if verified_hdr is not None or len(win_buf) < win_len:
                        break
                    del win_buf[:hop_len]
                    win_base += hop_len
                del win_buf

            if verified_hdr is None:
                raise _NBSCNoV2HeaderError(
                    verifier.reject_reason or "No verified NBSC v2 N2 packet found in WAV."
                )

            # Switch to 48 kHz only if a 44.1 kHz input is a standard 48 kHz cassette recording
            if sr != SAMPLE_RATE and not getattr(verified_hdr, "is_movie_v2_cd_audio", False):
                old_sr = sr
                stream.close()
                stream = _ChunkedWavChannelStream(
                    wav_path, pre_filter_fn=eff_pre_filter, np_mod=np_mod, target_sr=SAMPLE_RATE
                )
                sr = stream.sr
                total_est = stream.total_est_48k
                data_start_global = int(round(float(data_start_global) * float(sr) / float(old_sr)))

            # 4. Stream-decode video fields from `data_start_global` (with 15 ms pre-roll) in bounded chunks
            del verifier
            pre_roll = min(data_start_global, int(0.015 * sr))
            stream.seek_48k(data_start_global - pre_roll)
            decoder = cls(
                header=verified_hdr,
                speed_init=verified_speed,
                start_abs=pre_roll,
                vitc_recovered=verified_vitc,
                input_channels=stream.n_ch,
                sample_rate=sr,
                compensation=compensation,
                tbc_tier=tbc_tier,
                skip_live_split_audio=skip_live_split_audio,
                movie_restore_dar=movie_restore_dar,
                live_mode=False,
                enable_crt_v2=bool(enable_crt_v2),
                v2_throttle_cfg=v2_throttle_cfg,
                v2_telemetry=v2_telemetry,
                v2_scene=v2_scene,
                v2_run_tag=v2_run_tag,
                v2_clean_refs_160=v2_clean_refs_160,
                v2_throttle_matched_refs_160=v2_throttle_matched_refs_160,
                lock_mode=lock_mode,
                looseness=looseness,
            )
            speed_sum = 0.0
            speed_cnt = 0

            while not decoder.signal_lost:
                chunk = stream.read_chunk(8192)
                if not chunk[0]:
                    break
                for fr in decoder.feed_channels(chunk):
                    speed_sum += fr.speed_ratio
                    speed_cnt += 1
                    on_frame(fr)

            for fr in decoder.mark_eof():
                speed_sum += fr.speed_ratio
                speed_cnt += 1
                on_frame(fr)

            n_wav_ch = stream.n_ch
            n_wav_sr = stream.sr_in
            n_wav_total_48k = stream.total_est_48k
            dec_sr = int(sr)
        finally:
            stream.close()

        if decoder.frames_decoded <= 0:
            raise RuntimeError("NBSC v2 header decoded, but no active video fields were recovered.")

        avg_spd = (speed_sum / float(speed_cnt)) if speed_cnt > 0 else decoder.speed_ratio
        vbi_crc_pct = (
            round(100.0 * float(decoder.vbi_data_crc_passes) / float(decoder.vbi_data_crc_checks), 1)
            if decoder.vbi_data_crc_checks > 0
            else 0.0
        )
        split_a0_global = (
            (data_start_global + decoder.first_split_a0)
            if decoder.first_split_a0 is not None
            else data_start_global
        )
        split_a1_global = (
            min(n_wav_total_48k, data_start_global + decoder.last_split_a1)
            if decoder.last_split_a1 > 0
            else 0
        )
        vision_crc_pct = (
            round(
                100.0 * float(decoder.vision_tracker.packets_verified) / float(decoder.vision_tracker.packets_checked),
                1,
            )
            if decoder.vision_tracker.packets_checked > 0
            else 0.0
        )
        movie_crc_pct = (
            round(
                100.0 * float(decoder.movie_preframe_crc_passes) / float(decoder.movie_preframe_crc_checks),
                1,
            )
            if decoder.movie_preframe_crc_checks > 0
            else 0.0
        )
        v2_stats = (
            decoder._v2_decoder.get_stats()
            if (decoder.is_movie_mode_v2 and decoder._v2_decoder is not None)
            else {}
        )
        out_stats: Dict[str, Any] = {
            "frames_decoded": decoder.frames_decoded,
            "dropouts_concealed": decoder.dropouts_concealed,
            "avg_speed_ratio": round(avg_spd, 4),
            "vitc_recovered": decoder.vitc_recovered,
            "backend": decoder.backend,
            "calibrated": comp_active,
            "vbi_data_packets": list(decoder.vbi_data_packets),
            "vbi_crc_pass_pct": vbi_crc_pct,
            "vision_vbi": bool(decoder.header.vision_vbi),
            "vision_packets_verified": int(decoder.vision_tracker.packets_verified),
            "vision_crc_pass_pct": vision_crc_pct,
            "vision_packets_sample": list(decoder.vision_packets),
            "movie_mode": bool(decoder.is_movie_mode),
            "movie_mode_v2": bool(decoder.is_movie_mode_v2),
            "movie_preframe_crc_pass_pct": movie_crc_pct,
            "movie_mode_counts": dict(decoder.movie_mode_counts),
            "data_start_48k": data_start_global,
            "split_a0_48k": split_a0_global,
            "split_a1_48k": split_a1_global,
            "wav_channels": n_wav_ch,
            "wav_sr_in": n_wav_sr,
            "sample_rate": dec_sr,
            "wav_total_48k": n_wav_total_48k,
        }
        if v2_stats:
            out_stats.update(v2_stats)
        return decoder.header, out_stats

    @classmethod
    def decode_wav_to_rgb_frames(
        cls,
        wav_path: str,
        compensation: Optional[Any] = None,
    ) -> Tuple[NBSCStreamHeader, List[bytes], Dict[str, Any]]:
        """
        Pure-stdlib capable WAV -> RGB24 frames decoder built on `stream_decode_wav`
        (used by short-clip tests and Python 3.15 no-NumPy environments).
        """
        frames_rgb: List[bytes] = []
        audio_chunks: List[bytes] = []

        def _collect(fr: NBSCVideoFrame) -> None:
            frames_rgb.append(fr.rgb_bytes)
            if fr.audio_pcm_48k:
                audio_chunks.append(fr.audio_pcm_48k)

        hdr, stats = cls.stream_decode_wav(
            wav_path,
            _collect,
            compensation=compensation,
        )
        stats["audio_pcm_48k"] = b"".join(audio_chunks)
        return hdr, frames_rgb, stats


# ---------------------------------------------------------------------
# 4. Detached Live Streaming Session & Real-Time WAV Feeder
# ---------------------------------------------------------------------

class NBSCLiveSession:
    """
    Detached worker session transforming live PCM16 audio into buffered,
    jitter-paced `NBSCVideoFrame`s after strict cryptographic/FEC `N2` verification.
    """

    def __init__(
        self,
        session_id: int = 1,
        source_label: str = "Live Cassette Input",
        pilot_hz: float = PILOT_HZ,
        buffer_mode: str = "auto",
        event_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        verify_timeout_sec: float = 7.5,
        compensation: Optional[Any] = None,
        live_realtime: bool = False,
        max_pcm_chunks: Optional[int] = None,
        max_frames: Optional[int] = None,
        enable_audio_output: bool = False,
        initial_volume: float = 0.80,
        initial_muted: bool = False,
        movie_restore_dar: bool = True,
        sample_rate: int = SAMPLE_RATE,
        lock_mode: str = "hard",
        fallback_header: Optional[NBSCStreamHeader] = None,
        looseness: float = 0.0,
        auto_stepdown: bool = True,
    ) -> None:
        self.session_id = int(session_id)
        self.source_label = str(source_label)
        self.pilot_hz = float(pilot_hz)
        self.buffer_mode = buffer_mode if buffer_mode in LIVE_BUFFER_KEYS else "auto"
        self.event_callback = event_callback
        self.verify_timeout_sec = float(verify_timeout_sec)
        self.compensation = compensation
        self._live_realtime = bool(live_realtime)
        self._max_frames_override = max_frames
        self._enable_audio_output = bool(enable_audio_output)
        self._volume = max(0.0, min(1.0, float(initial_volume)))
        self._muted = bool(initial_muted)
        self._movie_restore_dar = bool(movie_restore_dar)
        self.sample_rate = max(8000, int(sample_rate))
        self._v2_crt_enabled: bool = True
        self._audio_player: Optional[Any] = None
        self._lock_mode: str = _normalize_lock_mode(lock_mode)
        self._looseness: float = max(0.0, min(1.0, float(looseness)))
        self._auto_stepdown: bool = bool(auto_stepdown)
        self._force_sync_streak: int = 0
        self._fallback_header: Optional[NBSCStreamHeader] = fallback_header
        self._last_verified_header: Optional[NBSCStreamHeader] = None
        self._has_sync_lock: bool = False
        self._last_force_emit_ts: float = 0.0
        self._sniff_buf: List[float] = []
        self._sniff_since_probe: int = 0

        self._np = _try_import_numpy()
        self.backend = "numpy" if self._np is not None else "stdlib"
        self._tolerance: DecoderTolerance = resolve_decoder_tolerance(
            compensation=self.compensation,
            lock_mode=self._lock_mode,
            looseness=self._looseness,
        )
        self._live_eq = _LiveCalibrationEQ(
            compensation=self.compensation,
            sample_rate=self.sample_rate,
            np_mod=self._np,
        )
        self._lock = threading.RLock()
        q_max = max(4, int(max_pcm_chunks)) if max_pcm_chunks is not None else (24 if self._live_realtime else 2048)
        self._pcm_q: "queue.Queue[Tuple[str, Any]]" = queue.Queue(maxsize=q_max)
        self._dropped_pcm_chunks: int = 0
        self._abort_evt = threading.Event()
        self._done_evt = threading.Event()
        self._eof_sent = False

        self._state = "VERIFYING"
        self._verified = False
        self._paused = False
        self._status_text = f"Verifying {self.pilot_hz:.0f} Hz carrier for NBSC N2 packet..."
        self._verifier = NBSCStreamVerifier(
            sample_rate=self.sample_rate,
            pilot_hz=self.pilot_hz,
            verify_timeout_sec=self.verify_timeout_sec,
            compensation=self.compensation,
            looseness=self._looseness,
            tolerance=self._tolerance,
        )
        self._decoder: Optional[NBSCStreamDecoder] = None
        self._buffer: Optional[NBSCPlaybackBuffer] = None
        self._header: Optional[NBSCStreamHeader] = None
        self._avg_decode_ms: float = 0.0
        self._speed_ratio: float = self._verifier.speed_hint
        self._total_samples_fed: int = 0

        self._worker = threading.Thread(
            target=self._worker_loop,
            daemon=True,
            name=f"NBSCStreamWorker-{self.session_id}",
        )
        self._worker.start()

    def _emit_event(self, kind: str, **extra: Any) -> None:
        if self.event_callback is None:
            return
        payload = {
            "kind": kind,
            "session_id": self.session_id,
            "session": self,
            "state": self._state,
            "verified": self._verified,
            "pilot_hz": self.pilot_hz,
            "source_label": self.source_label,
            **extra,
        }
        try:
            self.event_callback(payload)
        except Exception:
            pass

    def feed_pcm(self, samples: Any, channels: int = 1, sample_rate: int = SAMPLE_RATE) -> None:
        """Non-blocking PCM16/float audio chunk ingestion from capture or WAV feeder."""
        if self._abort_evt.is_set() or self._eof_sent:
            return
        n_ch = max(1, int(channels))
        sr = max(8000, int(sample_rate))

        if isinstance(samples, (bytes, bytearray, memoryview)):
            arr = array.array("h")
            arr.frombytes(samples)
            if sys.byteorder != "little":
                arr.byteswap()
            raw_seq: Sequence[float] = arr
            is_int16 = True
        elif isinstance(samples, array.array) and samples.typecode == "h":
            raw_seq = samples
            is_int16 = True
        elif hasattr(samples, "ndim"):
            arr_np = samples
            if getattr(arr_np, "dtype", None) is not None and arr_np.dtype.kind in ("i", "u"):
                arr_np = arr_np.astype(self._np.float64) / 32768.0
            ch_floats = (
                [arr_np.tolist()]
                if arr_np.ndim == 1
                else [arr_np[:, c].tolist() for c in range(arr_np.shape[1])]
            )
            if sr != self.sample_rate:
                ch_floats = [_resample_linear(c, sr, self.sample_rate, np_mod=self._np) for c in ch_floats]
            self._enqueue_chunk(("pcm", ch_floats))
            return
        else:
            raw_seq = samples
            is_int16 = bool(raw_seq and isinstance(raw_seq[0], int))

        inv = (1.0 / 32768.0) if is_int16 else 1.0
        if n_ch == 1:
            ch_floats = [[v * inv for v in raw_seq]]
        else:
            ch_floats = [
                [raw_seq[i] * inv for i in range(c, len(raw_seq) - (n_ch - 1 - c), n_ch)]
                for c in range(n_ch)
            ]
        if sr != self.sample_rate:
            ch_floats = [_resample_linear(c, sr, self.sample_rate, np_mod=self._np) for c in ch_floats]
        if ch_floats and ch_floats[0]:
            self._enqueue_chunk(("pcm", ch_floats))

    def _enqueue_chunk(self, item: Tuple[str, Any]) -> None:
        while not self._abort_evt.is_set():
            try:
                self._pcm_q.put_nowait(item)
                return
            except queue.Full:
                try:
                    # Drop oldest queued PCM item rather than blocking capture thread
                    old = self._pcm_q.get_nowait()
                    if old[0] == "eof":
                        self._pcm_q.put_nowait(old)
                        return
                    self._dropped_pcm_chunks += 1
                except queue.Empty:
                    return

    def mark_eof(self) -> None:
        with self._lock:
            if self._eof_sent or self._abort_evt.is_set():
                return
            self._eof_sent = True
        self._enqueue_chunk(("eof", None))

    def _stop_audio_player(self) -> None:
        with self._lock:
            player = self._audio_player
            self._audio_player = None
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass

    def set_volume(self, volume: float) -> None:
        v = max(0.0, min(1.0, float(volume)))
        with self._lock:
            self._volume = v
            player = self._audio_player
        if player is not None:
            try:
                player.set_volume(v)
            except Exception:
                pass

    @property
    def verified(self) -> bool:
        return bool(self._verified)

    @property
    def lock_mode(self) -> str:
        with self._lock:
            return self._lock_mode

    @property
    def has_sync_lock(self) -> bool:
        with self._lock:
            return bool(self._has_sync_lock)

    def set_looseness(self, looseness: float) -> None:
        """Adjust live decoder looseness (`0.0 .. 1.0`) in-place."""
        u = max(0.0, min(1.0, float(looseness)))
        with self._lock:
            self._looseness = u
            fps_v = float(self._header.fps) if self._header is not None else 10.0
            self._tolerance = resolve_decoder_tolerance(
                compensation=self.compensation,
                lock_mode=self._lock_mode,
                looseness=self._looseness,
                fps=fps_v,
            )
            self._verifier.looseness = u
            self._verifier.tolerance = self._tolerance
            dec = self._decoder
        if dec is not None:
            dec.set_looseness(u)

    def set_lock_mode(self, mode: str) -> None:
        """Switch lock mode (`hard` | `soft` | `force`) in-place without clearing decoder buffers."""
        norm = _normalize_lock_mode(mode)
        need_enqueue = False
        prev = "hard"
        with self._lock:
            prev = self._lock_mode
            self._lock_mode = norm
            self._force_sync_streak = 0
            fps_v = float(self._header.fps) if self._header is not None else 10.0
            self._tolerance = resolve_decoder_tolerance(
                compensation=self.compensation,
                lock_mode=norm,
                looseness=self._looseness,
                fps=fps_v,
            )
            self._verifier.tolerance = self._tolerance
            dec = self._decoder
            player = self._audio_player
            if dec is not None:
                dec.set_lock_mode(norm)
            elif norm in ("soft", "force"):
                need_enqueue = True
            self._status_text = {
                "hard": f"Hard Lock active ({self.pilot_hz:.0f} Hz verified)",
                "soft": "Soft Lock (sync-only freewheel)",
                "force": "Force Monitor (squelch off / raw CRT decode)",
            }.get(norm, self._status_text)
        if player is not None:
            try:
                player.set_muted(True if norm == "force" else self._muted)
            except Exception:
                pass
        if need_enqueue:
            self._enqueue_chunk(("activate_fallback", norm))
        if norm != prev:
            self._emit_event("lock_mode_changed", lock_mode=norm, prev_lock_mode=prev, recovered=False)

    def set_muted(self, muted: bool) -> None:
        m = bool(muted)
        with self._lock:
            self._muted = m
            eff_mute = True if self._lock_mode == "force" else m
            player = self._audio_player
        if player is not None:
            try:
                player.set_muted(eff_mute)
            except Exception:
                pass

    def set_audio_output_enabled(self, enabled: bool) -> None:
        en = bool(enabled)
        with self._lock:
            self._enable_audio_output = en
        if not en:
            self._stop_audio_player()

    def set_v2_crt_enabled(self, enabled: bool) -> None:
        en = bool(enabled)
        with self._lock:
            self._v2_crt_enabled = en
            dec = self._decoder
        if dec is not None:
            dec.set_v2_crt_enabled(en)

    def abort(self) -> None:
        self._abort_evt.set()
        self._stop_audio_player()
        with self._lock:
            self._state = "ABORTED"
            self._status_text = "Live NBSC session aborted / reset."
        while True:
            try:
                self._pcm_q.get_nowait()
            except queue.Empty:
                break
        try:
            self._pcm_q.put_nowait(("abort", None))
        except queue.Full:
            pass
        self._emit_event("ended", reason="aborted")

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)
            if self._buffer is not None:
                self._buffer.set_paused(self._paused)
            player = self._audio_player
        if paused and player is not None:
            try:
                player.flush_pause()
            except Exception:
                pass

    def set_buffer_mode(self, buffer_mode: str) -> None:
        key = buffer_mode if buffer_mode in LIVE_BUFFER_KEYS else "auto"
        with self._lock:
            self.buffer_mode = key
            if self._buffer is not None:
                self._buffer.set_buffer_mode(key)

    def poll_display_frame(self, now_ts: Optional[float] = None) -> Optional[NBSCVideoFrame]:
        with self._lock:
            buf = self._buffer
        if buf is None:
            return None
        fr = buf.poll_display_frame(now_ts=now_ts)
        b_stats = buf.snapshot_stats()
        player_to_push: Optional[Any] = None
        stop_audio = False
        with self._lock:
            if self._state not in ("ABORTED", "REJECTED"):
                b_st = b_stats["state"]
                if b_st == "COMPLETE" and self._eof_sent:
                    self._state = "COMPLETE"
                    self._status_text = f"Stream complete ({buf.frames_displayed} frame(s) displayed)."
                    if fr is None:
                        stop_audio = True
                elif b_st in ("BUFFERING", "PLAYING", "REBUFFERING", "DRAINING"):
                    self._state = b_st
            force_muted = self._lock_mode == "force"
            if fr is not None and fr.audio_pcm_48k and self._enable_audio_output and not self._paused and not force_muted:
                if self._audio_player is None:
                    try:
                        from Reely_Core.audio.audio_hw import LivePCMPlayer
                        self._audio_player = LivePCMPlayer(
                            sample_rate=self.sample_rate,
                            channels=1,
                            initial_volume=self._volume,
                            initial_muted=self._muted,
                        )
                    except Exception:
                        self._audio_player = None
                player_to_push = self._audio_player
            elif force_muted and self._audio_player is not None:
                try:
                    self._audio_player.set_muted(True)
                except Exception:
                    pass
        if player_to_push is not None and fr is not None and fr.audio_pcm_48k:
            try:
                player_to_push.push_pcm16(fr.audio_pcm_48k)
            except Exception:
                pass
        if stop_audio:
            self._stop_audio_player()
        return fr

    def get_telemetry(self) -> NBSCLiveTelemetry:
        with self._lock:
            hdr = self._header
            dec = self._decoder
            buf = self._buffer
            b_stats = buf.snapshot_stats() if buf is not None else {}
            state_out = self._state
            if b_stats and state_out not in ("ABORTED", "REJECTED", "VERIFYING", "COMPLETE"):
                state_out = b_stats.get("state", state_out)
            return NBSCLiveTelemetry(
                session_id=self.session_id,
                state=state_out,
                verified=self._verified,
                source_label=self.source_label,
                backend=dec.backend if dec is not None else self.backend,
                width=hdr.display_width if hdr is not None else 0,
                height=hdr.display_height if hdr is not None else 0,
                fps=hdr.fps if hdr is not None else 0.0,
                interlace=hdr.interlace if hdr is not None else 1,
                channels=hdr.channels if hdr is not None else 1,
                buffer_mode=self.buffer_mode,
                buffer_ms=float(b_stats.get("buffer_ms", 0.0)),
                target_buffer_ms=float(b_stats.get("target_buffer_ms", 0.0)),
                queued_frames=int(b_stats.get("queued_frames", 0)),
                max_frames=int(b_stats.get("max_frames", 90)),
                frames_decoded=dec.frames_decoded if dec is not None else 0,
                frames_displayed=int(b_stats.get("frames_displayed", 0)),
                frames_dropped=int(b_stats.get("frames_dropped", 0)) + int(self._dropped_pcm_chunks),
                rebuffer_count=int(b_stats.get("rebuffer_count", 0)),
                dropouts_concealed=dec.dropouts_concealed if dec is not None else 0,
                avg_decode_ms=round(self._avg_decode_ms, 2),
                speed_ratio=round(dec.speed_ratio if dec is not None else self._speed_ratio, 4),
                pilot_hz=round(self.pilot_hz, 1),
                vitc_recovered=bool(dec.vitc_recovered if dec is not None else False),
                paused=self._paused,
                aspect_flag=hdr.aspect_flag if hdr is not None else 0,
                aspect_label=hdr.aspect_label if hdr is not None else "4:3",
                auto_rotated_vertical=bool(hdr.is_rotated_vertical if hdr is not None else False),
                has_audio=bool(hdr.has_audio if hdr is not None else False),
                audio_label=hdr.audio_label if hdr is not None else "None",
                pal_chroma_alt=bool(hdr.pal_chroma_alt if hdr is not None else False),
                vbi_mod_label=hdr.vbi_mod_label if hdr is not None else "FSK 0.6k",
                status_text=self._status_text,
            )

    def wait_finished(self, timeout: float = 15.0) -> bool:
        return self._done_evt.wait(timeout=max(0.0, float(timeout)))

    def _push_decoded_frames(self, frames: List[NBSCVideoFrame]) -> None:
        if not frames:
            return
        with self._lock:
            buf = self._buffer
            if buf is None:
                return
            is_force = self._lock_mode == "force"
            if is_force:
                b_state = buf.snapshot_stats().get("state", "BUFFERING")
                now_m = time.monotonic()
                # Once playback aperture is open in Force Monitor, cap raw snow pushes to ~10 FPS
                if b_state != "BUFFERING":
                    if (now_m - self._last_force_emit_ts) < 0.095:
                        return
                    frames = [frames[-1]]
                self._last_force_emit_ts = now_m
            for fr in frames:
                buf.push_frame(fr)
                if self._avg_decode_ms <= 0.0:
                    self._avg_decode_ms = fr.decode_ms
                else:
                    self._avg_decode_ms = 0.8 * self._avg_decode_ms + 0.2 * fr.decode_ms
                self._speed_ratio = fr.speed_ratio

    @staticmethod
    def _header_geometry_matches(a: NBSCStreamHeader, b: NBSCStreamHeader) -> bool:
        return (
            int(a.width) == int(b.width)
            and int(a.height) == int(b.height)
            and int(a.interlace) == int(b.interlace)
            and int(a.channels) == int(b.channels)
            and bool(getattr(a, "movie_mode", False)) == bool(getattr(b, "movie_mode", False))
            and bool(getattr(a, "is_movie_mode_v2", False)) == bool(getattr(b, "is_movie_mode_v2", False))
            and int(getattr(a, "movie_v2_transport_mode", 0)) == int(getattr(b, "movie_v2_transport_mode", 0))
            and int(getattr(a, "aspect_flag", 0)) == int(getattr(b, "aspect_flag", 0))
        )

    def _sniff_for_n2_recovery(self, sniff_samples: Sequence[float]) -> Optional[Tuple[NBSCStreamHeader, int, float]]:
        if len(sniff_samples) < int(0.45 * self.sample_rate):
            return None
        sp_est, found = _estimate_pilot_speed(sniff_samples, self.sample_rate, speed_hint=self._verifier.speed_hint)
        hint = max(0.45, min(2.35, sp_est)) if found else self._verifier.speed_hint
        with self._lock:
            tol = self._tolerance
        deltas = tol.live_speed_deltas
        fsk_h = float(tol.fsk_preamble_height)
        for baud in (VITC_BAUD, LEADER_BAUD):
            hdr, end_s, spd = _scan_fsk_packets(
                sniff_samples,
                self.sample_rate,
                baud,
                speed_hint=hint,
                decimate_2x=True,
                np_mod=self._np,
                speed_deltas=deltas,
                preamble_height=fsk_h,
            )
            if hdr is not None:
                return (hdr, int(end_s), float(spd))
        return None

    def _worker_loop(self) -> None:
        verifier_hist_ch: List[List[float]] = []
        sniff_hist_ch: List[List[float]] = []
        hist_base_sample: int = 0
        max_hist_samples: int = max(self.sample_rate * 6, int((self.verify_timeout_sec + 2.5) * self.sample_rate))
        max_sniff_samples: int = int(2.4 * self.sample_rate)
        sniff_probe_interval: int = int(0.85 * self.sample_rate)

        def _process_eq_pcm(eq_chs: List[List[float]]) -> bool:
            nonlocal verifier_hist_ch, hist_base_sample
            if not eq_chs or not eq_chs[0]:
                return False
            chunk_len = len(eq_chs[0])
            with self._lock:
                dec = self._decoder
                cur_mode = self._lock_mode

            if dec is None:
                while len(verifier_hist_ch) < len(eq_chs):
                    verifier_hist_ch.append([])
                for ci, ch_vals in enumerate(eq_chs):
                    verifier_hist_ch[ci].extend(ch_vals)
                if verifier_hist_ch and len(verifier_hist_ch[0]) > max_hist_samples:
                    trim_n = len(verifier_hist_ch[0]) - max_hist_samples
                    for ci in range(len(verifier_hist_ch)):
                        del verifier_hist_ch[ci][:trim_n]
                    hist_base_sample += trim_n
                self._total_samples_fed += chunk_len

                st = self._verifier.feed(eq_chs[0])
                if st == "VERIFIED" and self._verifier.header is not None:
                    self._activate_verified_stream(verifier_hist_ch, hist_base_sample=hist_base_sample)
                    verifier_hist_ch.clear()
                elif st == "REJECTED":
                    if cur_mode in ("soft", "force"):
                        fb_hdr = self._last_verified_header or self._fallback_header or default_fallback_nbsc_header()
                        self._activate_stream(
                            fb_hdr,
                            speed_init=self._verifier.speed_hint,
                            start_abs=0,
                            vitc_recovered=False,
                            verifier_hist_ch=verifier_hist_ch,
                            hist_base_sample=hist_base_sample,
                            verified=False,
                        )
                        verifier_hist_ch.clear()
                    else:
                        with self._lock:
                            self._state = "REJECTED"
                            self._verified = False
                            self._status_text = self._verifier.reject_reason
                        verifier_hist_ch.clear()
                        self._emit_event("rejected", reason=self._status_text)
                        return True
                return False

            new_frames = dec.feed_channels(eq_chs)
            self._push_decoded_frames(new_frames)
            promote_soft_from_force = False
            with self._lock:
                self._has_sync_lock = bool(dec.has_sync_lock)
                cur_mode = self._lock_mode
                if cur_mode == "force" and self._auto_stepdown and self._verified:
                    if dec.has_sync_lock:
                        self._force_sync_streak += 1
                    else:
                        self._force_sync_streak = 0
                    if self._force_sync_streak >= 3:
                        self._force_sync_streak = 0
                        self._lock_mode = "soft"
                        fps_v = float(self._header.fps) if self._header is not None else 10.0
                        self._tolerance = resolve_decoder_tolerance(
                            compensation=self.compensation,
                            lock_mode="soft",
                            looseness=self._looseness,
                            fps=fps_v,
                        )
                        self._verifier.tolerance = self._tolerance
                        dec.set_lock_mode("soft")
                        self._status_text = "Soft Lock restored (sync recovered from Force Monitor)"
                        player_f = self._audio_player
                        promote_soft_from_force = True
                    else:
                        player_f = None
                else:
                    self._force_sync_streak = 0
                    player_f = None

            if promote_soft_from_force:
                if player_f is not None:
                    try:
                        player_f.set_muted(self._muted)
                    except Exception:
                        pass
                self._emit_event(
                    "lock_mode_changed",
                    lock_mode="soft",
                    prev_lock_mode="force",
                    recovered=True,
                    auto_stepdown=True,
                )
                cur_mode = "soft"

            if cur_mode in ("soft", "force") and eq_chs and eq_chs[0]:
                self._sniff_buf.extend(eq_chs[0])
                if len(self._sniff_buf) > max_sniff_samples:
                    del self._sniff_buf[: len(self._sniff_buf) - max_sniff_samples]
                while len(sniff_hist_ch) < len(eq_chs):
                    sniff_hist_ch.append([])
                for ci, ch_vals in enumerate(eq_chs):
                    sniff_hist_ch[ci].extend(ch_vals)
                    if len(sniff_hist_ch[ci]) > max_sniff_samples:
                        del sniff_hist_ch[ci][: len(sniff_hist_ch[ci]) - max_sniff_samples]
                self._sniff_since_probe += chunk_len
                if self._sniff_since_probe >= sniff_probe_interval:
                    self._sniff_since_probe = 0
                    rec = self._sniff_for_n2_recovery(self._sniff_buf)
                    if rec is not None:
                        r_hdr, r_end, r_spd = rec
                        prev_mode = cur_mode
                        total_avail = len(self._sniff_buf)
                        if r_end <= total_avail:
                            pre_roll = min(r_end, int(0.015 * self.sample_rate))
                            slice_from = r_end - pre_roll
                            tail_offset = pre_roll
                            tail_chs: List[List[float]] = [ch[slice_from:] for ch in sniff_hist_ch]
                        else:
                            tail_offset = max(0, r_end - total_avail)
                            tail_chs = []
                        need_reanchor = (not dec.has_sync_lock) or (r_end > total_avail)
                        need_rebuild = (not self._header_geometry_matches(dec.header, r_hdr)) or (
                            dec.is_movie_mode_v2 and need_reanchor
                        )

                        self._verifier.header = r_hdr
                        self._verifier.speed_ratio = r_spd
                        self._verifier.speed_hint = r_spd
                        self._verifier.vitc_recovered = True
                        with self._lock:
                            self._last_verified_header = r_hdr
                            self._header = r_hdr
                            self._verified = True
                            self._speed_ratio = r_spd
                            self._lock_mode = "hard"
                            self._force_sync_streak = 0
                            self._tolerance = resolve_decoder_tolerance(
                                compensation=self.compensation,
                                lock_mode="hard",
                                looseness=self._looseness,
                                fps=r_hdr.fps,
                            )
                            self._verifier.tolerance = self._tolerance
                            player = self._audio_player
                            if not need_rebuild:
                                dec.set_lock_mode("hard")
                                self._status_text = f"VERIFIED RECOVERY {r_hdr.summary_label()}"
                        if need_rebuild:
                            self._activate_stream(
                                r_hdr,
                                speed_init=r_spd,
                                start_abs=r_end,
                                vitc_recovered=True,
                                verifier_hist_ch=[list(ch) for ch in sniff_hist_ch],
                                hist_base_sample=0,
                                verified=True,
                                input_channels_hint=max(1, len(eq_chs)),
                            )
                        elif need_reanchor:
                            re_frames = dec.reanchor_trackers(
                                start_abs=tail_offset,
                                speed_init=r_spd,
                                tail_chs=tail_chs,
                            )
                            self._push_decoded_frames(re_frames)
                        if player is not None:
                            try:
                                player.set_muted(self._muted)
                            except Exception:
                                pass
                        self._sniff_buf.clear()
                        sniff_hist_ch.clear()
                        self._emit_event(
                            "verified",
                            header=r_hdr,
                            summary=r_hdr.summary_label(),
                            vitc_recovered=True,
                            speed_ratio=round(r_spd, 4),
                            calibrated=bool(self.compensation and getattr(self.compensation, "active", False)),
                        )
                        if prev_mode != "hard":
                            self._emit_event(
                                "lock_mode_changed",
                                lock_mode="hard",
                                prev_lock_mode=prev_mode,
                                recovered=True,
                            )
                        cur_mode = "hard"

            if cur_mode == "hard" and dec.signal_lost and self._state not in ("SIGNAL_LOST", "ABORTED", "COMPLETE"):
                if self._auto_stepdown:
                    with self._lock:
                        self._lock_mode = "soft"
                        self._force_sync_streak = 0
                        fps_v = float(self._header.fps) if self._header is not None else 10.0
                        self._tolerance = resolve_decoder_tolerance(
                            compensation=self.compensation,
                            lock_mode="soft",
                            looseness=self._looseness,
                            fps=fps_v,
                        )
                        self._verifier.tolerance = self._tolerance
                        dec.set_lock_mode("soft")
                        self._status_text = "Auto step-down -> Soft Lock (freewheel across dropout)"
                    self._emit_event(
                        "lock_mode_changed",
                        lock_mode="soft",
                        prev_lock_mode="hard",
                        recovered=False,
                        auto_stepdown=True,
                    )
                else:
                    with self._lock:
                        self._state = "SIGNAL_LOST"
                        self._status_text = "Video sync lost -- awaiting next leader/VITC."
                    self._emit_event("signal_lost")
            return False

        init_mode = self.lock_mode
        if init_mode in ("soft", "force"):
            fb_hdr = self._last_verified_header or self._fallback_header or default_fallback_nbsc_header()
            self._activate_stream(
                fb_hdr,
                speed_init=self._verifier.speed_hint,
                start_abs=0,
                vitc_recovered=False,
                verifier_hist_ch=[],
                hist_base_sample=0,
                verified=False,
            )
        else:
            self._emit_event("verifying")
        try:
            while not self._abort_evt.is_set():
                try:
                    kind, payload = self._pcm_q.get(timeout=0.10)
                except queue.Empty:
                    continue

                if kind == "abort":
                    break

                if kind == "activate_fallback":
                    with self._lock:
                        dec = self._decoder
                        cur_mode = self._lock_mode
                    if dec is None and cur_mode in ("soft", "force"):
                        fb_hdr = self._last_verified_header or self._fallback_header or default_fallback_nbsc_header()
                        self._activate_stream(
                            fb_hdr,
                            speed_init=self._verifier.speed_hint,
                            start_abs=0,
                            vitc_recovered=False,
                            verifier_hist_ch=verifier_hist_ch,
                            hist_base_sample=hist_base_sample,
                            verified=False,
                        )
                        verifier_hist_ch.clear()
                    continue

                if kind == "eof":
                    eq_tail = self._live_eq.flush()
                    if eq_tail and eq_tail[0]:
                        if _process_eq_pcm(eq_tail):
                            break
                    with self._lock:
                        dec = self._decoder
                    if dec is None:
                        st = self._verifier.finish_eof()
                        if st == "VERIFIED" and self._verifier.header is not None:
                            self._activate_verified_stream(verifier_hist_ch, hist_base_sample=hist_base_sample)
                            dec = self._decoder
                        else:
                            with self._lock:
                                self._state = "REJECTED"
                                self._verified = False
                                self._status_text = self._verifier.reject_reason or "Rejected non-NBSC carrier."
                            self._emit_event("rejected", reason=self._status_text)
                            break
                    if dec is not None:
                        eof_frames = dec.mark_eof()
                        self._push_decoded_frames(eof_frames)
                        with self._lock:
                            if self._buffer is not None:
                                self._buffer.mark_eof()
                            self._state = "DRAINING" if (self._buffer and self._buffer.snapshot_stats()["queued_frames"] > 0) else "COMPLETE"
                            self._status_text = (
                                f"Carrier ended -- draining buffer ({dec.frames_decoded} frame(s) decoded)."
                            )
                        self._emit_event("ended", reason="eof")
                    break

                # kind == "pcm"
                eq_chs = self._live_eq.process_channels(payload)
                if _process_eq_pcm(eq_chs):
                    break

        except Exception as exc:
            with self._lock:
                self._state = "ABORTED"
                self._status_text = f"Live NBSC worker error: {exc}"
            self._emit_event("error", reason=str(exc))
        finally:
            self._done_evt.set()

    def _activate_verified_stream(
        self,
        verifier_hist_ch: List[List[float]],
        hist_base_sample: int = 0,
    ) -> None:
        hdr = self._verifier.header
        if hdr is None:
            return
        self._activate_stream(
            hdr,
            speed_init=self._verifier.speed_ratio,
            start_abs=self._verifier.data_start_sample,
            vitc_recovered=self._verifier.vitc_recovered,
            verifier_hist_ch=verifier_hist_ch,
            hist_base_sample=hist_base_sample,
            verified=True,
        )

    def _activate_stream(
        self,
        hdr: NBSCStreamHeader,
        *,
        speed_init: float,
        start_abs: int,
        vitc_recovered: bool,
        verifier_hist_ch: List[List[float]],
        hist_base_sample: int = 0,
        verified: bool = True,
        input_channels_hint: Optional[int] = None,
    ) -> None:
        eff_start = max(0, int(start_abs) - int(hist_base_sample))
        total_avail = len(verifier_hist_ch[0]) if verifier_hist_ch else 0
        if verifier_hist_ch and eff_start <= total_avail:
            pre_roll = min(eff_start, int(0.015 * self.sample_rate))
            slice_from = eff_start - pre_roll
            tail_offset = pre_roll
            tail_chs = [ch[slice_from:] for ch in verifier_hist_ch]
        else:
            tail_offset = max(0, eff_start - total_avail)
            tail_chs = [ch[min(len(ch), eff_start) :] for ch in verifier_hist_ch] if verifier_hist_ch else [[]]

        eff_in_ch = max(1, int(input_channels_hint) if input_channels_hint is not None else len(verifier_hist_ch))
        dec = NBSCStreamDecoder(
            header=hdr,
            speed_init=speed_init,
            start_abs=tail_offset,
            vitc_recovered=vitc_recovered,
            input_channels=eff_in_ch,
            sample_rate=self.sample_rate,
            compensation=self.compensation,
            movie_restore_dar=self._movie_restore_dar,
            live_mode=True,
            enable_crt_v2=self._v2_crt_enabled,
            lock_mode=self.lock_mode,
            looseness=self._looseness,
        )
        disp_w, disp_h = hdr.display_size(movie_restore_dar=self._movie_restore_dar)
        buf = NBSCPlaybackBuffer(
            fps=hdr.exact_playback_fps(self.sample_rate) if hdr.has_audio else hdr.fps,
            width=disp_w,
            height=disp_h,
            buffer_mode=self.buffer_mode,
            compensation=self.compensation,
            live_realtime=self._live_realtime,
            max_frames=self._max_frames_override,
            variable_fps=bool(getattr(hdr, "movie_v2_is_variable_fps", False)),
        )
        buf.set_paused(self._paused)

        cal_active = bool(self.compensation and getattr(self.compensation, "active", False))
        with self._lock:
            self._header = hdr
            self._decoder = dec
            self._buffer = buf
            self._verified = bool(verified)
            if verified:
                self._last_verified_header = hdr
            self._state = "BUFFERING"
            self._speed_ratio = float(speed_init)
            cal_tag = " [CAL]" if cal_active else ""
            if verified:
                self._status_text = f"VERIFIED {hdr.summary_label()}{cal_tag} -- buffering sync ({buf.target_ms:.0f} ms)..."
            else:
                mode_tag = "FORCE MON" if self._lock_mode == "force" else "SOFT LOCK"
                self._status_text = f"{mode_tag} {hdr.summary_label()}{cal_tag} -- continuous sync monitor..."

        if verified:
            self._emit_event(
                "verified",
                header=hdr,
                summary=hdr.summary_label(),
                vitc_recovered=vitc_recovered,
                speed_ratio=round(float(speed_init), 4),
                calibrated=cal_active,
            )
        if tail_chs and tail_chs[0]:
            initial_frames = dec.feed_channels(tail_chs)
            self._push_decoded_frames(initial_frames)


class NBSCWavLiveFeeder:
    """
    Streams an existing NBSC WAV file chunk-by-chunk at real-time pace into either
    an `NBSCLiveSession` directly OR an `AutoDecodeSquelchDaemon(capture_mode="manual_feed")`.
    Applies `CassetteTapeSimulator` in memory when `sim_profile != "clean"` and NumPy/SciPy
    are available.
    """

    def __init__(
        self,
        wav_path: str,
        sim_profile: str = "clean",
        realtime_pace: float = 1.0,
        chunk_samples: int = 1024,
    ) -> None:
        self.wav_path = wav_path
        self.sim_profile = sim_profile
        self.realtime_pace = max(0.0, float(realtime_pace))
        self.chunk_samples = max(512, int(chunk_samples))
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start_into_session(self, session: NBSCLiveSession) -> None:
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._run_session_feed,
            args=(session,),
            daemon=True,
            name="NBSCWavLiveFeeder",
        )
        self._thread.start()

    def start_into_dcd(
        self,
        daemon: Any,
        lead_silence_sec: float = 0.25,
        trail_silence_sec: float = 2.0,
    ) -> None:
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._run_dcd_feed,
            args=(daemon, lead_silence_sec, trail_silence_sec),
            daemon=True,
            name="NBSCWavDCDFeeder",
        )
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        self._stop_evt.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout)

    def _load_pcm(self) -> Tuple[Any, int, int, bool]:
        """Return `(data, n_ch, sr, is_numpy)` normalized PCM16/float."""
        with wave.open(self.wav_path, "rb") as wf:
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if sw != 2 or not raw:
            raise RuntimeError(f"Unsupported WAV format: {self.wav_path}")

        np_mod = _try_import_numpy()
        if self.sim_profile != "clean" and np_mod is not None:
            try:
                from Reely_Core.NBSC_Plus.nbsc_codec import CassetteTapeSimulator
                arr = np_mod.frombuffer(raw, dtype="<i2").astype(np_mod.float64) / 32768.0
                if n_ch > 1:
                    arr = arr.reshape((-1, n_ch))
                sim = CassetteTapeSimulator.simulate_array(arr, sr=sr, profile=self.sim_profile, seed=42)
                pcm = np_mod.clip(np_mod.round(sim * 32767.0), -32767, 32767).astype("<i2")
                return pcm, n_ch, sr, True
            except ImportError:
                pass

        arr_h = array.array("h")
        arr_h.frombytes(raw)
        if sys.byteorder != "little":
            arr_h.byteswap()
        return arr_h, n_ch, sr, False

    def _iter_clean_chunks(self) -> Iterator[Tuple[bytes, int, int, int]]:
        """Yield raw PCM16 chunks `(raw_bytes, n_ch, sr, n_frames)` directly from disk."""
        with wave.open(self.wav_path, "rb") as wf:
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            if sw != 2:
                raise RuntimeError(f"Unsupported WAV sample width ({sw}): {self.wav_path}")
            bps = max(1, n_ch * 2)
            while not self._stop_evt.is_set():
                raw = wf.readframes(self.chunk_samples)
                if not raw:
                    break
                yield raw, n_ch, sr, len(raw) // bps

    def _pace_wait(
        self,
        t0: float,
        emitted_samples: int,
        sr: int,
        session: Optional[NBSCLiveSession] = None,
    ) -> float:
        """
        Pace emission strictly against a `time.monotonic()` cumulative clock matching
        `emitted_samples / sr`. Handles live pause/resume and re-anchors after stalls
        so fast disk reads never burst-flood the decoder.
        """
        if session is not None:
            was_paused = False
            while session.is_paused and not self._stop_evt.is_set() and not session._abort_evt.is_set():
                was_paused = True
                self._stop_evt.wait(timeout=0.025)
            if was_paused and self.realtime_pace > 0.0:
                t0 = time.monotonic() - (emitted_samples / float(sr)) / self.realtime_pace

        if self.realtime_pace <= 0.0:
            return t0

        target_ts = t0 + (emitted_samples / float(sr)) / self.realtime_pace
        now = time.monotonic()
        lag = now - target_ts
        if lag > 0.15:
            # Stall detected: re-anchor monotonic clock rather than bursting catch-up chunks
            return now - (emitted_samples / float(sr)) / self.realtime_pace

        while not self._stop_evt.is_set():
            if session is not None and (session._abort_evt.is_set() or session.is_paused):
                return t0
            rem = target_ts - time.monotonic()
            if rem <= 0.0:
                break
            if self._stop_evt.wait(timeout=min(0.05, rem)):
                break
        return t0

    def _run_session_feed(self, session: NBSCLiveSession) -> None:
        try:
            t0 = time.monotonic()
            emitted_samples = 0
            if self.sim_profile == "clean":
                for raw_sl, n_ch, sr, n_frames in self._iter_clean_chunks():
                    if self._stop_evt.is_set() or session._abort_evt.is_set():
                        break
                    t0 = self._pace_wait(t0, emitted_samples, sr, session=session)
                    if self._stop_evt.is_set() or session._abort_evt.is_set():
                        break
                    session.feed_pcm(raw_sl, channels=n_ch, sample_rate=sr)
                    emitted_samples += n_frames
                    t0 = self._pace_wait(t0, emitted_samples, sr, session=session)
            else:
                data, n_ch, sr, is_np = self._load_pcm()
                total_frames = len(data) if is_np else (len(data) // n_ch)
                pos = 0
                t0 = time.monotonic()
                while pos < total_frames and not self._stop_evt.is_set() and not session._abort_evt.is_set():
                    t0 = self._pace_wait(t0, emitted_samples, sr, session=session)
                    if self._stop_evt.is_set() or session._abort_evt.is_set():
                        break
                    end = min(total_frames, pos + self.chunk_samples)
                    sl = data[pos:end] if is_np else data[pos * n_ch : end * n_ch]
                    session.feed_pcm(sl, channels=n_ch, sample_rate=sr)
                    n_frames = end - pos
                    pos = end
                    emitted_samples += n_frames
                    t0 = self._pace_wait(t0, emitted_samples, sr, session=session)
            if not self._stop_evt.is_set() and not session._abort_evt.is_set():
                session.mark_eof()
        except Exception:
            if not self._stop_evt.is_set():
                session.mark_eof()

    def _run_dcd_feed(self, daemon: Any, lead_silence_sec: float, trail_silence_sec: float) -> None:
        try:
            if self.sim_profile == "clean":
                with wave.open(self.wav_path, "rb") as wf_meta:
                    n_ch_m = wf_meta.getnchannels()
                    sr_m = wf_meta.getframerate()
                feed_ch = 2 if n_ch_m >= 2 else 1
                emitted_samples = 0
                t0 = time.monotonic()
                lead_rem = int(lead_silence_sec * sr_m)
                z_blk = array.array("h", [0] * (self.chunk_samples * feed_ch))
                while lead_rem > 0 and not self._stop_evt.is_set():
                    if hasattr(daemon, "is_running") and not daemon.is_running():
                        return
                    take = min(self.chunk_samples, lead_rem)
                    daemon.feed_pcm_samples(z_blk[: take * feed_ch], channels=feed_ch)
                    lead_rem -= take
                    emitted_samples += take
                    t0 = self._pace_wait(t0, emitted_samples, sr_m, session=None)
                for raw_sl, n_ch, sr, n_frames in self._iter_clean_chunks():
                    if self._stop_evt.is_set() or (hasattr(daemon, "is_running") and not daemon.is_running()):
                        return
                    arr_c = array.array("h")
                    arr_c.frombytes(raw_sl)
                    if sys.byteorder != "little":
                        arr_c.byteswap()
                    if n_ch != feed_ch:
                        sub_c = array.array("h")
                        for i in range(0, len(arr_c) - n_ch + 1, n_ch):
                            sub_c.append(arr_c[i])
                            if feed_ch == 2:
                                sub_c.append(arr_c[i + 1])
                        arr_c = sub_c
                    daemon.feed_pcm_samples(arr_c, channels=feed_ch)
                    emitted_samples += n_frames
                    t0 = self._pace_wait(t0, emitted_samples, sr, session=None)
                trail_rem = int(trail_silence_sec * sr_m)
                while trail_rem > 0 and not self._stop_evt.is_set():
                    if hasattr(daemon, "is_running") and not daemon.is_running():
                        return
                    take = min(self.chunk_samples, trail_rem)
                    daemon.feed_pcm_samples(z_blk[: take * feed_ch], channels=feed_ch)
                    trail_rem -= take
                    emitted_samples += take
                    t0 = self._pace_wait(t0, emitted_samples, sr_m, session=None)
                return

            data, n_ch, sr, is_np = self._load_pcm()
            feed_ch = 2 if n_ch >= 2 else 1
            if is_np:
                if feed_ch == 2 and data.ndim > 1 and data.shape[1] >= 2:
                    pcm_h = array.array("h", data[:, :2].reshape(-1).tolist())
                elif data.ndim > 1:
                    pcm_h = array.array("h", data[:, 0].tolist())
                    feed_ch = 1
                else:
                    pcm_h = array.array("h", data.tolist())
                    feed_ch = 1
            elif n_ch == feed_ch:
                pcm_h = data
            else:
                pcm_h = array.array("h")
                for i in range(0, len(data) - n_ch + 1, n_ch):
                    pcm_h.append(data[i])
                    if feed_ch == 2:
                        pcm_h.append(data[i + 1])

            stream = (
                array.array("h", [0] * (int(lead_silence_sec * sr) * feed_ch))
                + pcm_h
                + array.array("h", [0] * (int(trail_silence_sec * sr) * feed_ch))
            )
            total_frames = len(stream) // feed_ch
            pos = 0
            emitted_samples = 0
            t0 = time.monotonic()
            while pos < total_frames and not self._stop_evt.is_set():
                if hasattr(daemon, "is_running") and not daemon.is_running():
                    break
                end = min(total_frames, pos + self.chunk_samples)
                daemon.feed_pcm_samples(stream[pos * feed_ch : end * feed_ch], channels=feed_ch)
                n_frames = end - pos
                pos = end
                emitted_samples += n_frames
                t0 = self._pace_wait(t0, emitted_samples, sr, session=None)
        except Exception:
            pass
