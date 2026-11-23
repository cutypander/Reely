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
    _try_import_numpy,
    cubic_interp_1d_numpy,
    cubic_interp_1d_stdlib,
    decode_vbi_audio_field_waves,
    demodulate_vbi_dpsk_packet,
    detrended_phase_smooth,
    float_samples_to_pcm16_48k_bytes,
    goertzel_power,
    hsync_phase_refine,
    pal_chroma_same_as_luma,
    parabolic_peak,
    resolve_buffer_target_ms,
    rotate_rgb24_ccw90_bytes,
)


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

        pks = _find_local_peaks(corr_scores, height=0.35, distance=max(10, int(round(140 * ov))))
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
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.pilot_hz = float(pilot_hz)
        self.verify_timeout_sec = max(1.8, float(verify_timeout_sec))
        self.max_samples = int(round(self.verify_timeout_sec * self.sample_rate))
        self.compensation = compensation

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
            if found:
                self.speed_hint = max(0.45, min(2.35, sp_est))
                self._pilot_detected = True
                self._pilot_refined = True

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
                speed_deltas=(0.0, -0.012, 0.012, -0.025, 0.025),
            )
            if hdr is None and not self._pilot_detected:
                win_off = max(0, len(self._buf) - int(2.4 * self.sample_rate))
                hdr, end_s, spd = _scan_fsk_packets(
                    self._buf[win_off:],
                    self.sample_rate,
                    VITC_BAUD,
                    speed_hint=self.speed_hint,
                    decimate_2x=True,
                    np_mod=self._np,
                    speed_deltas=(0.0, -0.025, 0.025, -0.012, 0.012, -0.038, 0.038, -0.05, 0.05, -0.062, 0.062, -0.075, 0.075),
                )
                if hdr is not None:
                    end_s += win_off
                    vitc = True
        else:
            full_deltas = (0.0, -0.012, 0.012, -0.025, 0.025, -0.038, 0.038, -0.05, 0.05, -0.062, 0.062, -0.075, 0.075)
            hdr, end_s, spd = _scan_fsk_packets(
                self._buf,
                self.sample_rate,
                LEADER_BAUD,
                speed_hint=self.speed_hint,
                decimate_2x=True,
                np_mod=self._np,
                speed_deltas=full_deltas,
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
    ) -> None:
        self.fps = max(0.25, float(fps))
        self.frame_ms = 1000.0 / self.fps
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
                min(28, int(math.ceil(max(self.target_ms * 2.0, 900.0) / max(10.0, self.frame_ms)))),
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
                    min(28, int(math.ceil(max(self.target_ms * 2.0, 900.0) / max(10.0, self.frame_ms)))),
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

    def push_frame(self, frame: NBSCVideoFrame) -> None:
        with self._lock:
            if len(self._q) >= self.max_frames:
                self._q.popleft()
                self.frames_dropped += 1
            self._q.append(frame)
            self.frames_pushed += 1

            buf_ms = len(self._q) * self.frame_ms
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

            buf_ms = len(self._q) * self.frame_ms
            if self._state == "BUFFERING":
                if len(self._q) >= self.min_start_frames and (buf_ms >= self.target_ms or self._eof):
                    self._state = "DRAINING" if self._eof else "PLAYING"
                    self._next_due_ts = now
                else:
                    return None
            elif self._state == "REBUFFERING":
                resume_ms = min(self.target_ms, max(self.frame_ms, 0.5 * self.target_ms))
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

            dt_base = 1.0 / self.fps
            if self._live_realtime and not self._eof:
                high_water = max(self.min_start_frames + 3, int(self.max_frames * 0.75))
                while len(self._q) > high_water:
                    self._q.popleft()
                    self.frames_dropped += 1
                buf_ms = len(self._q) * self.frame_ms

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
                "buffer_ms": round(len(self._q) * self.frame_ms, 1),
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

        comp = compensation if (compensation is not None and getattr(compensation, "active", False)) else None
        self.vs_search_frac = float(comp.vsync_search_frac()) if (comp is not None and hasattr(comp, "vsync_search_frac")) else 0.11
        self.hs_search_frac = float(comp.hsync_search_frac()) if (comp is not None and hasattr(comp, "hsync_search_frac")) else 0.14
        self.vs_lock_thresh = float(comp.vsync_lock_thresh()) if (comp is not None and hasattr(comp, "vsync_lock_thresh")) else 0.44
        self.doc_span_ratio = float(comp.doc_span_ratio()) if (comp is not None and hasattr(comp, "doc_span_ratio")) else 0.38
        self.porch_blend = float(comp.porch_smooth_blend()) if (comp is not None and hasattr(comp, "porch_smooth_blend")) else 0.0
        cal_sil_rms = float(getattr(comp, "silence_floor_rms", 0.0) or 0.0) if comp is not None else 0.0
        self.rms_floor = max(0.015, cal_sil_rms * 2.2)
        self._ewma_v_blk: List[Optional[float]] = [None, None]
        self._ewma_v_wht: List[Optional[float]] = [None, None]

        spd_safe = max(0.45, min(2.35, self.speed_init))
        self.vs_len_s = max(32, int(round(header.vs_samples / spd_safe)))
        self.field_slot_span = (
            max(geom.nom_payload_span, int(round(float(self.sr) / max(0.25, header.fps))))
            if header.has_audio
            else geom.nom_payload_span
        )
        self.est_period = (self.field_slot_span + geom.vitc_gap) / spd_safe
        self.est_stride = geom.nom_line / spd_safe
        self.min_rem = int(0.86 * self.field_slot_span / spd_safe)
        if header.is_vbi_audio or header.has_vbi_data:
            self.field_need = int(1.03 * geom.nom_payload_span / spd_safe)
        elif header.is_split_audio:
            self.field_need = max(
                int(0.90 * geom.nom_payload_span / spd_safe),
                int(1.01 * self.field_slot_span / spd_safe),
            )
        else:
            self.field_need = int(0.88 * geom.nom_payload_span / spd_safe)
        self.max_freewheel = (4 if comp is not None else 3) if header.fps >= 10.0 else 2

        self._buf: List[float] = []
        self._origin_abs: int = 0
        self._eof: bool = False

        self._locked_vsync: bool = False
        self._signal_lost: bool = False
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
        self.sync_p = [-0.92] * (header.hs_samples // 2) + [0.92] * (header.hs_samples - header.hs_samples // 2)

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

        chosen: Optional[Tuple[int, int]] = None
        if self.prefer_field0:
            s0_near_rel = min(len(scores[0]), (self.start_abs + max(int(0.06 * self.sr), self.vs_len_s * 3)) - search_0_lo)
            s0_wide_rel = min(len(scores[0]), (self.start_abs + int(0.35 * self.sr)) - search_0_lo)
            for s0_hi_rel in (s0_near_rel, s0_wide_rel):
                if s0_hi_rel <= 8:
                    continue
                f0_sub = scores[0][:s0_hi_rel]
                for min_h in (0.45, 0.36):
                    masked_env0 = [
                        f0_sub[i] * rms_crop[i]
                        if (f0_sub[i] >= min_h and float(rms_crop[i]) >= self.rms_floor)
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
            for min_h in (0.50, 0.40):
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
                if self._eof:
                    self._signal_lost = True
                return False

        self._locked_vsync = True
        self._consecutive_locks = 1
        self._last_was_freewheel = False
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
        if hi_clamped <= lo:
            self._signal_lost = True
            return False

        scores, vmax, vbest, rms_crop = self._score_vsync_slice_with_rms(lo, hi_clamped)
        if not vmax:
            self._signal_lost = True
            return False

        interlace = max(1, self.header.interlace)
        expected_fi = (self._last_fi + 1) % interlace
        tight_frac = (
            min(self.vs_search_frac, 0.05)
            if (self._freewheel_count == 0 and self._consecutive_locks >= 2)
            else self.vs_search_frac
        )
        rel_lo_t = max(0, int(pred - tight_frac * self.est_period) - lo)
        rel_hi_t = min(len(vmax), int(pred + tight_frac * self.est_period) - lo)

        chosen_rel: Optional[int] = None
        chosen_fi = expected_fi
        use_prior = self._freewheel_count == 0 and self._consecutive_locks >= 2

        def _pick_rel(
            sc_seq: Sequence[float],
            r_lo: int,
            r_hi: int,
            thresh: float,
            use_inner_gate: bool = False,
        ) -> Optional[int]:
            """Pick the best thresholded V-Sync peak via 2-stage local-peak PLL."""
            best_env_i: Optional[int] = None
            max_env_t = -1.0
            for i in range(r_lo, r_hi):
                if sc_seq[i] < thresh or rms_crop[i] < self.rms_floor:
                    continue
                ev = sc_seq[i] * rms_crop[i]
                if ev > max_env_t:
                    max_env_t = ev
                    best_env_i = i
            if best_env_i is None:
                return None
            if use_inner_gate and max_env_t > 0.0:
                inner_r = max(5, int(round(0.06 * float(self.vs_len_s))))
                inner_thresh = max(thresh + 0.16, 0.60)
                pred_rel = int(round(pred)) - lo
                in_lo = max(r_lo + 3, pred_rel - inner_r)
                in_hi = min(r_hi - 3, pred_rel + inner_r + 1)
                min_env_req = 0.86 * max_env_t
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
            self.est_period = 0.78 * self.est_period + 0.22 * float(local_c - self._last_vs_c)
            self._pending_vs = (local_c, chosen_fi)
            return True

        pred_rel = max(0, min(len(rms_crop) - 1, int(round(pred)) - lo))
        r_lo = max(0, pred_rel - self.vs_len_s)
        r_hi = min(len(rms_crop), pred_rel + self.vs_len_s + 1)
        local_rms = max(rms_crop[r_lo:r_hi]) if r_hi > r_lo else rms_crop[pred_rel]
        if local_rms < self.rms_floor:
            self._signal_lost = True
            return False

        self._freewheel_count += 1
        self._consecutive_locks = 0
        self._last_was_freewheel = True
        if self._freewheel_count > self.max_freewheel:
            self._signal_lost = True
            return False

        cand_c = int(round(pred))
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
        field_start_abs = vs_c + (self.vs_len_s // 2)
        span_max = max(g.nom_payload_span, self.field_slot_span)
        spd_safe = max(0.45, min(2.35, self.speed_init))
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
        slice_lo = max(self._origin_abs, field_start_abs - max(hs_eff + 8, comb_pad_l + 8))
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
            p0_rel = max(range(hs_lo, hs_hi), key=lambda i: corr_list[i])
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
            p0_rel = max(range(hs_lo, hs_hi), key=lambda i: corr_list[i])
        tracked: List[float] = [hsync_phase_refine(rx_slice, corr_list, p0_rel)]

        ref_end = min(len(corr_list), hs_lo + int(g.sub_per_field_ch * self.est_stride))
        ref_seg = corr_list[hs_lo:ref_end] if ref_end > hs_lo else corr_list
        ref_sorted = sorted(ref_seg)
        p92_idx = min(len(ref_sorted) - 1, max(0, int(0.92 * (len(ref_sorted) - 1))))
        h_peak_ref = max(float(corr_list[p0_rel]), float(ref_sorted[p92_idx]) if ref_sorted else 0.5)
        h_thresh = 0.22 * max(h_peak_ref, 0.5)
        nom_stride = g.nom_line / self.speed_init
        nom_stride_lim_lo = (0.90 if hs < 2 * porch else 0.80) * nom_stride
        nom_stride_lim_hi = (1.12 if hs < 2 * porch else 1.25) * nom_stride
        half_win = max(3, min(int(self.hs_search_frac * self.est_stride), max(4, int(round(0.65 * hs_eff)))))

        for _k in range(1, g.sub_per_field_ch + 1):
            pred = tracked[-1] + self.est_stride
            lo = max(0, int(round(pred)) - half_win)
            hi = min(len(corr_list) - 1, int(round(pred)) + half_win + 1)
            if hi > lo:
                bl = max(range(lo, hi), key=lambda i: corr_list[i])
                if corr_list[bl] >= h_thresh:
                    pk = hsync_phase_refine(rx_slice, corr_list, bl)
                    step_d = pk - tracked[-1]
                    if nom_stride_lim_lo <= step_d <= nom_stride_lim_hi:
                        self.est_stride = 0.78 * self.est_stride + 0.22 * step_d
                    tracked.append(pk)
                else:
                    tracked.append(pred)
            else:
                tracked.append(pred)
        if len(tracked) >= 7:
            tracked = detrended_phase_smooth(tracked)

        pal_alt = bool(self.header.pal_chroma_alt)
        all_field_rows = list(range(fi, g.height, interlace))
        rows_ch = all_field_rows if channels == 1 else all_field_rows[self.ch_idx :: channels]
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
        wy_list = _spp_weights(spp_y)
        wc_list = _spp_weights(spp_c)

        if self._np is not None:
            np = self._np
            rx_np = np.asarray(rx_slice, dtype=np.float64)
            idx_np = np.arange(rx_len, dtype=np.float64)
            line_offsets = np.arange(nom_line, dtype=np.float64)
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

        for r_local in range(n_r):
            r_abs = rows_ch[r_local]
            for ti in range(n_tiles):
                sub_i = r_local * n_tiles + ti
                c_pal_neg = pal_alt and pal_chroma_same_as_luma(r_abs, ti, sub_i)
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
                    l_tbc = cubic_interp_1d_numpy(rx_np, sample_idx)
                    v_blk_raw = float(np.median(l_tbc[i_b0:i_b1]))
                    v_wht_raw = float(np.median(l_tbc[i_w0:i_w1]))
                    span_raw = v_wht_raw - v_blk_raw
                    med_span = float(np.median(self.span_hist[-48:])) if len(self.span_hist) >= 6 else abs(span_raw)
                    if abs(span_raw) < self.doc_span_ratio * max(med_span, 0.14):
                        valid_tile[r_local][ti] = False
                        continue
                    self.span_hist.append(abs(span_raw))
                    pol_i = 0 if span_raw >= 0.0 else 1
                    v_blk, v_wht = v_blk_raw, v_wht_raw
                    eb = self._ewma_v_blk[pol_i]
                    ew = self._ewma_v_wht[pol_i]
                    if self.porch_blend > 0.0 and eb is not None and ew is not None:
                        cand_blk = (1.0 - self.porch_blend) * v_blk_raw + self.porch_blend * eb
                        cand_wht = (1.0 - self.porch_blend) * v_wht_raw + self.porch_blend * ew
                        if abs(cand_wht - cand_blk) >= 0.14:
                            v_blk, v_wht = cand_blk, cand_wht
                    if self.porch_blend > 0.0:
                        self._ewma_v_blk[pol_i] = v_blk_raw if eb is None else (0.70 * eb + 0.30 * v_blk_raw)
                        self._ewma_v_wht[pol_i] = v_wht_raw if ew is None else (0.70 * ew + 0.30 * v_wht_raw)
                    span = v_wht - v_blk
                    local_speeds.append(s_rate)

                    x0, x1 = ti * tw, (ti + 1) * tw
                    y_s = np.clip((l_tbc[act_y_s:act_y_e] - v_blk) / span, 0.0, 1.0)
                    if spp_y >= 3 and len(y_s) >= tw * spp_y:
                        y_m = y_s[: tw * spp_y].reshape((tw, spp_y))
                        y_px = y_m @ wy_np
                        if tw >= 4:
                            y_px[0] = 0.25 * y_m[0, -1] + 0.75 * y_px[1]
                            y_px[-1] = 0.35 * y_m[-1, 0] + 0.65 * y_px[-2]
                        Y_out[r_local, x0:x1] = y_px
                    else:
                        y_px = y_s[yc].copy()
                        if spp_y == 1 and tw >= 4:
                            y_px[0] = 0.50 * y_px[0] + 0.50 * y_px[1]
                            y_px[-1] = 0.50 * y_px[-1] + 0.50 * y_px[-2]
                        Y_out[r_local, x0:x1] = y_px
                    if color and act_c > 0:
                        c_act_np = l_tbc[act_y_e:nom_line]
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
                                c_px[0] = c_px[1]
                                c_px[-2] = c_px[-3]
                                c_px[-1] = c_px[-3]
                            elif cw >= 4:
                                c_px[0] = c_px[1]
                                c_px[-1] = c_px[-2]
                        C_out[r_local, x0:x1] = np.interp(c_x, c_xp, c_px)
                else:
                    inv_r = 1.0 / s_rate
                    s_pos_list = [line_start + li * inv_r for li in range(nom_line)]
                    l_tbc = cubic_interp_1d_stdlib(rx_slice, s_pos_list)
                    v_blk_raw = _median_small(l_tbc[i_b0:i_b1])
                    v_wht_raw = _median_small(l_tbc[i_w0:i_w1])
                    span_raw = v_wht_raw - v_blk_raw
                    med_span = _median_small(self.span_hist[-48:]) if len(self.span_hist) >= 6 else abs(span_raw)
                    if abs(span_raw) < self.doc_span_ratio * max(med_span, 0.14):
                        valid_tile[r_local][ti] = False
                        continue
                    self.span_hist.append(abs(span_raw))
                    if len(self.span_hist) > 96:
                        del self.span_hist[:-48]
                    pol_i = 0 if span_raw >= 0.0 else 1
                    v_blk, v_wht = v_blk_raw, v_wht_raw
                    eb = self._ewma_v_blk[pol_i]
                    ew = self._ewma_v_wht[pol_i]
                    if self.porch_blend > 0.0 and eb is not None and ew is not None:
                        cand_blk = (1.0 - self.porch_blend) * v_blk_raw + self.porch_blend * eb
                        cand_wht = (1.0 - self.porch_blend) * v_wht_raw + self.porch_blend * ew
                        if abs(cand_wht - cand_blk) >= 0.14:
                            v_blk, v_wht = cand_blk, cand_wht
                    if self.porch_blend > 0.0:
                        self._ewma_v_blk[pol_i] = v_blk_raw if eb is None else (0.70 * eb + 0.30 * v_blk_raw)
                        self._ewma_v_wht[pol_i] = v_wht_raw if ew is None else (0.70 * ew + 0.30 * v_wht_raw)
                    span = v_wht - v_blk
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
                        if spp_y == 1 and tw >= 4:
                            y_row_dst[x0] = 0.50 * y_row_dst[x0] + 0.50 * y_row_dst[x0 + 1]
                            y_row_dst[x0 + tw - 1] = 0.50 * y_row_dst[x0 + tw - 1] + 0.50 * y_row_dst[x0 + tw - 2]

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
                                c_coarse[0] = c_coarse[1]
                                c_coarse[cw - 2] = c_coarse[cw - 3]
                                c_coarse[cw - 1] = c_coarse[cw - 3]
                            elif cw >= 4:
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
            if self._bad_field_streak >= 3 or (self._last_was_freewheel and self._freewheel_count >= 2):
                self._signal_lost = True
            return None
        self._bad_field_streak = 0
        self._h_peak_hist.append(float(h_peak_ref))
        if len(self._h_peak_hist) > 48:
            del self._h_peak_hist[:-24]

        drops = n_total - n_valid
        avg_spd = (sum(local_speeds) / len(local_speeds)) if local_speeds else self.speed_init
        self.speed_ratios.append(avg_spd)
        if len(self.speed_ratios) > 64:
            del self.speed_ratios[:-32]
        f_spd_safe = max(0.45, min(2.35, avg_spd))
        f_start_abs = max(0, int(vs_c) - (self.vs_len_s // 2))
        f_end_abs = int(f_start_abs + round(self.field_slot_span / f_spd_safe))
        vbi_wave: Optional[List[float]] = None
        vbi_samps = (
            g.vbi_audio_samples_per_ch
            if self.header.is_vbi_audio
            else (g.vbi_data_samples_per_ch if (self.header.has_vbi_data and self.ch_idx == 0) else 0)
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
    ) -> None:
        self.header = header
        self.geom = header.derived_geometry(sample_rate=sample_rate)
        self.sample_rate = int(sample_rate)
        self.active_channels = max(1, min(int(header.channels), int(input_channels)))
        self.vitc_recovered = bool(vitc_recovered)
        self.compensation = compensation

        self._np = _try_import_numpy()
        self.compositor = NBSCFrameCompositor(header, use_numpy=(self._np is not None))
        self.backend = self.compositor.backend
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
            )
            for ch_i in range(self.active_channels)
        ]
        self._ch_queues: List[deque] = [deque(maxlen=64) for _ in range(self.active_channels)]
        self._split_r_buf: List[float] = []
        self._split_r_origin: int = 0
        self._split_r_cursor: Optional[int] = None
        self._vbi_prev_tail: float = 0.0
        self._aud_sample_accum: float = 0.0
        self.vbi_data_packets: List[bytes] = []
        self.vbi_data_crc_checks: int = 0
        self.vbi_data_crc_passes: int = 0
        self.frames_decoded = 0
        self.dropouts_concealed = 0
        self.speed_ratio = float(speed_init)

    def feed_channels(self, ch_floats: Sequence[Sequence[float]]) -> List[NBSCVideoFrame]:
        t0 = time.monotonic()
        if self.header.is_split_audio and len(ch_floats) >= 2:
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
        if self.header.is_split_audio and self._split_r_cursor is None and self.trackers:
            drop_r = self.trackers[0]._origin_abs - self._split_r_origin
            if drop_r > 4096:
                drop_n = min(len(self._split_r_buf), drop_r)
                del self._split_r_buf[:drop_n]
                self._split_r_origin += drop_n
        return self._drain_matched_fields(t0)

    def mark_eof(self) -> List[NBSCVideoFrame]:
        t0 = time.monotonic()
        for ch_i in range(self.active_channels):
            self.trackers[ch_i].mark_eof()
            for rec in self.trackers[ch_i].pop_ready_fields():
                self._ch_queues[ch_i].append(rec)
        return self._drain_matched_fields(t0)

    @property
    def signal_lost(self) -> bool:
        return all(t._signal_lost for t in self.trackers)

    def _drain_matched_fields(self, batch_t0: float) -> List[NBSCVideoFrame]:
        out: List[NBSCVideoFrame] = []
        while all(self._ch_queues[c] for c in range(self.active_channels)):
            t_fr0 = time.monotonic()
            popped = [self._ch_queues[c].popleft() for c in range(self.active_channels)]
            comp_recs = [(r[0], r[1], r[2], r[3], r[4]) for r in popped]
            drops = sum(r[5] for r in popped)
            avg_spd = sum(r[6] for r in popped) / float(len(popped))
            rgb_bytes = self.compositor.push_field_rgb_bytes(comp_recs)
            out_w = self.geom.width
            out_h = self.geom.height
            if self.header.is_rotated_vertical:
                rgb_bytes, out_w, out_h = rotate_rgb24_ccw90_bytes(rgb_bytes, out_w, out_h)

            audio_pcm = b""
            exact_n = float(self.sample_rate) / max(0.25, self.header.fps) + self._aud_sample_accum
            target_n = max(1, int(round(exact_n)))
            self._aud_sample_accum = exact_n - float(target_n)

            if self.header.is_split_audio and (self._split_r_buf or self._split_r_origin > 0):
                f_start_abs, f_end_abs = popped[0][7], popped[0][8]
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
                    audio_pcm = float_samples_to_pcm16_48k_bytes(
                        seg, self.sample_rate, target_n, gain=2.4
                    )
            elif self.header.is_vbi_audio:
                v_waves = [r[9] for r in popped if r[9]]
                if len(v_waves) == self.active_channels:
                    blk_f, _crc_ok = decode_vbi_audio_field_waves(
                        v_waves,
                        self.header.audio_code,
                        max(16, self.geom.vbi_audio_block_samples),
                        prev_tail=self._vbi_prev_tail,
                    )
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
                fps=self.header.fps,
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
    def decode_wav_to_rgb_frames(
        cls,
        wav_path: str,
        compensation: Optional[Any] = None,
    ) -> Tuple[NBSCStreamHeader, List[bytes], Dict[str, Any]]:
        """
        Pure-stdlib capable full WAV -> RGB24 frames decoder using the streaming
        verifier & TBC pipeline (used as Python 3.15 no-NumPy fallback too).
        """
        with wave.open(wav_path, "rb") as wf:
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if sw != 2 or not raw:
            raise RuntimeError("Invalid PCM16 WAV input for NBSC decoder.")

        arr = array.array("h")
        arr.frombytes(raw)
        if sys.byteorder != "little":
            arr.byteswap()
        inv = 1.0 / 32768.0
        if n_ch == 1:
            ch_lists = [[v * inv for v in arr]]
        else:
            ch_lists = [
                [arr[i] * inv for i in range(c, len(arr) - (n_ch - 1 - c), n_ch)]
                for c in range(n_ch)
            ]

        comp_active = bool(compensation is not None and getattr(compensation, "active", False))
        comp_speed_hint = float(getattr(compensation, "speed_ratio", 1.0) or 1.0) if comp_active else 1.0
        np_mod = _try_import_numpy()

        if sr != SAMPLE_RATE:
            ch_lists = [_resample_linear(ch, sr, SAMPLE_RATE, np_mod=np_mod) for ch in ch_lists]
            sr = SAMPLE_RATE

        if comp_active and np_mod is not None:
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
                ch_lists = [
                    apply_eq_curve_numpy(ch, sr, de_pts, hpf_hz=hpf_cut).tolist()
                    for ch in ch_lists
                ]

        verifier = NBSCStreamVerifier(
            sample_rate=sr,
            pilot_hz=PILOT_HZ,
            verify_timeout_sec=7.5,
            compensation=compensation,
        )
        decoder: Optional[NBSCStreamDecoder] = None
        frames_rgb: List[bytes] = []
        audio_chunks: List[bytes] = []
        speed_hist: List[float] = []

        step = 2048
        total = len(ch_lists[0])
        pos = 0
        if total > int(6.0 * sr):
            onset = _locate_delayed_pilot_onset(
                ch_lists[0], sr, max_scan_sec=30.0, speed_hint=comp_speed_hint
            )
            if onset is not None and onset > int(1.5 * sr):
                pos = max(0, onset - int(0.45 * sr))
        pos_init = pos
        while pos < total:
            end = min(total, pos + step)
            chunk = [ch[pos:end] for ch in ch_lists]
            pos = end
            if decoder is None:
                st = verifier.feed(chunk[0])
                if st == "VERIFIED" and verifier.header is not None:
                    hdr = verifier.header
                    decoder = cls(
                        header=hdr,
                        speed_init=verifier.speed_ratio,
                        start_abs=0,
                        vitc_recovered=verifier.vitc_recovered,
                        input_channels=len(ch_lists),
                        sample_rate=sr,
                        compensation=compensation,
                    )
                    tail_pos = min(total, pos_init + verifier.data_start_sample)
                    pos = tail_pos
                elif st == "REJECTED":
                    raise RuntimeError(verifier.reject_reason or "Failed to verify NBSC header.")
            else:
                for fr in decoder.feed_channels(chunk):
                    frames_rgb.append(fr.rgb_bytes)
                    if fr.audio_pcm_48k:
                        audio_chunks.append(fr.audio_pcm_48k)
                    speed_hist.append(fr.speed_ratio)

        if decoder is None:
            st = verifier.finish_eof()
            if st == "VERIFIED" and verifier.header is not None:
                decoder = cls(
                    header=verifier.header,
                    speed_init=verifier.speed_ratio,
                    start_abs=0,
                    vitc_recovered=verifier.vitc_recovered,
                    input_channels=len(ch_lists),
                    sample_rate=sr,
                    compensation=compensation,
                )
                tail = [ch[pos_init + verifier.data_start_sample :] for ch in ch_lists]
                if tail and tail[0]:
                    for fr in decoder.feed_channels(tail):
                        frames_rgb.append(fr.rgb_bytes)
                        if fr.audio_pcm_48k:
                            audio_chunks.append(fr.audio_pcm_48k)
                        speed_hist.append(fr.speed_ratio)
            else:
                raise RuntimeError("No verified NBSC v2 N2 packet found in WAV.")

        for fr in decoder.mark_eof():
            frames_rgb.append(fr.rgb_bytes)
            if fr.audio_pcm_48k:
                audio_chunks.append(fr.audio_pcm_48k)
            speed_hist.append(fr.speed_ratio)

        if not frames_rgb:
            raise RuntimeError("NBSC v2 header decoded, but no active video fields were recovered.")

        avg_spd = (sum(speed_hist) / len(speed_hist)) if speed_hist else decoder.speed_ratio
        vbi_crc_pct = (
            round(100.0 * float(decoder.vbi_data_crc_passes) / float(decoder.vbi_data_crc_checks), 1)
            if decoder.vbi_data_crc_checks > 0
            else 0.0
        )
        return decoder.header, frames_rgb, {
            "dropouts_concealed": decoder.dropouts_concealed,
            "avg_speed_ratio": round(avg_spd, 4),
            "vitc_recovered": decoder.vitc_recovered,
            "backend": decoder.backend,
            "calibrated": bool(compensation and getattr(compensation, "active", False)),
            "audio_pcm_48k": b"".join(audio_chunks),
            "vbi_data_packets": list(decoder.vbi_data_packets),
            "vbi_crc_pass_pct": vbi_crc_pct,
        }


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
        self._audio_player: Optional[Any] = None

        self._np = _try_import_numpy()
        self.backend = "numpy" if self._np is not None else "stdlib"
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
            sample_rate=SAMPLE_RATE,
            pilot_hz=self.pilot_hz,
            verify_timeout_sec=self.verify_timeout_sec,
            compensation=self.compensation,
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
            if sr != SAMPLE_RATE:
                ch_floats = [_resample_linear(c, sr, SAMPLE_RATE, np_mod=self._np) for c in ch_floats]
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
        if sr != SAMPLE_RATE:
            ch_floats = [_resample_linear(c, sr, SAMPLE_RATE, np_mod=self._np) for c in ch_floats]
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

    def set_muted(self, muted: bool) -> None:
        m = bool(muted)
        with self._lock:
            self._muted = m
            player = self._audio_player
        if player is not None:
            try:
                player.set_muted(m)
            except Exception:
                pass

    def set_audio_output_enabled(self, enabled: bool) -> None:
        en = bool(enabled)
        with self._lock:
            self._enable_audio_output = en
        if not en:
            self._stop_audio_player()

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
            if fr is not None and fr.audio_pcm_48k and self._enable_audio_output and not self._paused:
                if self._audio_player is None:
                    try:
                        from Reely_Core.audio.audio_hw import LivePCMPlayer
                        self._audio_player = LivePCMPlayer(
                            sample_rate=SAMPLE_RATE,
                            channels=1,
                            initial_volume=self._volume,
                            initial_muted=self._muted,
                        )
                    except Exception:
                        self._audio_player = None
                player_to_push = self._audio_player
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
        with self._lock:
            buf = self._buffer
            if buf is None:
                return
            for fr in frames:
                buf.push_frame(fr)
                if self._avg_decode_ms <= 0.0:
                    self._avg_decode_ms = fr.decode_ms
                else:
                    self._avg_decode_ms = 0.8 * self._avg_decode_ms + 0.2 * fr.decode_ms
                self._speed_ratio = fr.speed_ratio

    def _worker_loop(self) -> None:
        verifier_hist_ch: List[List[float]] = []
        hist_base_sample: int = 0
        max_hist_samples: int = max(SAMPLE_RATE * 6, int((self.verify_timeout_sec + 2.5) * SAMPLE_RATE))
        self._emit_event("verifying")
        try:
            while not self._abort_evt.is_set():
                try:
                    kind, payload = self._pcm_q.get(timeout=0.10)
                except queue.Empty:
                    continue

                if kind == "abort":
                    break

                if kind == "eof":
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
                ch_floats: List[List[float]] = payload
                chunk_len = len(ch_floats[0])
                with self._lock:
                    dec = self._decoder

                if dec is None:
                    while len(verifier_hist_ch) < len(ch_floats):
                        verifier_hist_ch.append([])
                    for ci, ch_vals in enumerate(ch_floats):
                        verifier_hist_ch[ci].extend(ch_vals)
                    if verifier_hist_ch and len(verifier_hist_ch[0]) > max_hist_samples:
                        trim_n = len(verifier_hist_ch[0]) - max_hist_samples
                        for ci in range(len(verifier_hist_ch)):
                            del verifier_hist_ch[ci][:trim_n]
                        hist_base_sample += trim_n
                    self._total_samples_fed += chunk_len

                    st = self._verifier.feed(ch_floats[0])
                    if st == "VERIFIED" and self._verifier.header is not None:
                        self._activate_verified_stream(verifier_hist_ch, hist_base_sample=hist_base_sample)
                        verifier_hist_ch.clear()
                    elif st == "REJECTED":
                        with self._lock:
                            self._state = "REJECTED"
                            self._verified = False
                            self._status_text = self._verifier.reject_reason
                        verifier_hist_ch.clear()
                        self._emit_event("rejected", reason=self._status_text)
                        break
                else:
                    new_frames = dec.feed_channels(ch_floats)
                    self._push_decoded_frames(new_frames)
                    if dec.signal_lost and self._state not in ("SIGNAL_LOST", "ABORTED", "COMPLETE"):
                        with self._lock:
                            self._state = "SIGNAL_LOST"
                            self._status_text = "Video sync lost -- awaiting next leader/VITC."
                        self._emit_event("signal_lost")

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
        start_abs = max(0, int(self._verifier.data_start_sample) - int(hist_base_sample))
        total_avail = len(verifier_hist_ch[0]) if verifier_hist_ch else 0
        # If N2 packet terminated slightly after `data_start_sample` shouldn't go past total, but if
        # copy_rem > 0 put `data_start_sample` in the future, start_abs stays relative to verifier history end.
        tail_offset = max(0, start_abs - total_avail)
        tail_chs = [ch[min(len(ch), start_abs) :] for ch in verifier_hist_ch] if verifier_hist_ch else [[]]

        dec = NBSCStreamDecoder(
            header=hdr,
            speed_init=self._verifier.speed_ratio,
            start_abs=tail_offset,
            vitc_recovered=self._verifier.vitc_recovered,
            input_channels=max(1, len(verifier_hist_ch)),
            sample_rate=SAMPLE_RATE,
            compensation=self.compensation,
        )
        buf = NBSCPlaybackBuffer(
            fps=hdr.fps,
            width=hdr.display_width,
            height=hdr.display_height,
            buffer_mode=self.buffer_mode,
            compensation=self.compensation,
            live_realtime=self._live_realtime,
            max_frames=self._max_frames_override,
        )
        buf.set_paused(self._paused)

        cal_active = bool(self.compensation and getattr(self.compensation, "active", False))
        with self._lock:
            self._header = hdr
            self._decoder = dec
            self._buffer = buf
            self._verified = True
            self._state = "BUFFERING"
            self._speed_ratio = self._verifier.speed_ratio
            cal_tag = " [CAL]" if cal_active else ""
            self._status_text = f"VERIFIED {hdr.summary_label()}{cal_tag} -- buffering sync ({buf.target_ms:.0f} ms)..."

        self._emit_event(
            "verified",
            header=hdr,
            summary=hdr.summary_label(),
            vitc_recovered=self._verifier.vitc_recovered,
            speed_ratio=round(self._verifier.speed_ratio, 4),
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
