#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sid_converter.py - Multi-Stage Filtered Audio -> MIDI -> 3-Voice C64 SID Pipeline
=================================================================================
Architecture:
  1. `HardwareStressMode`: Defines the `[Safe]`, `[Stressful]`, and `[Damaging]`
     conversion and hardware stress profiles governing polyphonic voice multiplexing,
     combined waveforms, Ring-Mod/Hard-Sync cross-modulation, and SID filter abuse.
  2. `SIDAudioPreprocessor` (Stage 2: Frequency Spread Evaluation & Multi-Stage Filtering):
     Evaluates the frequency spread of raw decoded audio (`.flac`, `.wav`, `.mp3`, etc.),
     explicitly discards extreme sub-bass (< 45 Hz) and extreme high-pitch treble
     (> 2093 Hz) outside the physical melodic/harmonic bandwidth of the Commodore 64
     MOS 6581 SID chip using cascaded 4th-order Butterworth High-Pass and Low-Pass
     biquad filters, balances heavy-bass tracks, and estimates track tempo (BPM).
  3. `MIDITranscriber` (Stage 3: Filtered Audio -> Discrete Polyphonic MIDI):
     Maps the band-limited "doable" melodic and harmonic audio into discrete
     polyphonic `MIDINoteEvent` objects using a Hann-windowed semitone filterbank
     (MIDI notes 28–96) with temporal smoothing, harmonic overtone subtraction,
     bass octave locking, and tempo-aware hysteresis. Optionally exports a complete
     Standard MIDI File (`.mid`, SMF Format 1) when "Keep Extracted MIDI" is enabled.
  4. `MIDIToSIDCompiler` (Stage 4: Clean MIDI -> 3-Voice MOS 6581 SID):
     Translates the discrete MIDI note timeline into 50 Hz PAL 3-voice SID register
     frames with RLE frame compression according to the active `HardwareStressMode`
     and compiles a native 6502 PSID v2 `.sid` executable.
  5. `ModernToRetroMusicTranslator`: High-level coordinator driving iterative stage
     progress (`File Parsing -> Filtering -> MIDI Extraction -> SID Generation`).
"""

import array
from dataclasses import dataclass
import math
import os
import shutil
import struct
import subprocess
import wave
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

try:
    import scipy.signal as scipy_signal
except ImportError:
    class _NumpySciPySignalFallback:
        """Pure-NumPy fallback for `scipy.signal` (`lfilter`, `butter`, `sosfiltfilt`)."""

        @staticmethod
        def butter(N: int, Wn: Any, btype: str = "bandpass", fs: float = 48000.0, output: str = "sos") -> Any:
            return ("numpy_butter_sos", int(N), Wn, str(btype).lower(), float(fs))

        @staticmethod
        def sosfiltfilt(sos: Any, x: Any, axis: int = -1) -> Any:
            arr = np.asarray(x, dtype=np.float64)
            if not (isinstance(sos, tuple) and len(sos) == 5 and sos[0] == "numpy_butter_sos"):
                return arr.copy()
            _, order, wn, btype, fs = sos
            n = arr.shape[axis]
            if n < 4:
                return arr.copy()
            freqs = np.fft.rfftfreq(n, d=1.0 / max(1.0, float(fs)))
            f_safe = np.maximum(freqs, 1e-9)
            if btype in ("low", "lowpass"):
                fc = max(1.0, float(wn))
                h2 = 1.0 / (1.0 + (freqs / fc) ** (2 * order))
            elif btype in ("high", "highpass"):
                fc = max(1.0, float(wn))
                h2 = 1.0 / (1.0 + (fc / f_safe) ** (2 * order))
                h2[0] = 0.0
            else:
                f_lo = max(1.0, float(wn[0]))
                f_hi = max(f_lo + 1.0, float(wn[1]))
                h_hp = 1.0 / (1.0 + (f_lo / f_safe) ** (2 * order))
                h_hp[0] = 0.0
                h_lp = 1.0 / (1.0 + (freqs / f_hi) ** (2 * order))
                h2 = h_hp * h_lp
            h_filtfilt = h2 ** 2
            spec = np.fft.rfft(arr, axis=axis)
            shape = [1] * arr.ndim
            shape[axis] = len(h_filtfilt)
            spec *= h_filtfilt.reshape(shape)
            return np.fft.irfft(spec, n=n, axis=axis)

        @staticmethod
        def lfilter(b: Any, a: Any, x: Any, axis: int = -1) -> Any:
            arr = np.asarray(x, dtype=np.float64)
            n = arr.shape[axis]
            if n == 0:
                return arr.copy()
            freqs = np.fft.rfftfreq(n, d=1.0)
            w = 2.0 * math.pi * freqs
            num = np.zeros_like(w, dtype=np.complex128)
            den = np.zeros_like(w, dtype=np.complex128)
            for k, bk in enumerate(b):
                num += float(bk) * np.exp(-1j * w * k)
            for k, ak in enumerate(a):
                den += float(ak) * np.exp(-1j * w * k)
            den = np.where(np.abs(den) < 1e-12, 1e-12, den)
            h = num / den
            spec = np.fft.rfft(arr, axis=axis)
            shape = [1] * arr.ndim
            shape[axis] = len(h)
            spec *= h.reshape(shape)
            return np.fft.irfft(spec, n=n, axis=axis)

    scipy_signal = _NumpySciPySignalFallback()  # type: ignore[assignment]

try:
    import scipy.ndimage as ndimage
except ImportError:
    class _NumpyNdimageFallback:
        """Pure-NumPy 2D sliding median and maximum filters for `sid_converter`."""

        @staticmethod
        def median_filter(arr: np.ndarray, size: Tuple[int, int] = (1, 5)) -> np.ndarray:
            a = np.asarray(arr, dtype=np.float64)
            if a.ndim != 2 or a.size == 0:
                return a.copy()
            kh, kw = max(1, int(size[0])), max(1, int(size[1]))
            ph, pw = kh // 2, kw // 2
            padded = np.pad(a, ((ph, ph), (pw, pw)), mode="edge")
            H, W = a.shape
            views = [
                padded[dy : dy + H, dx : dx + W]
                for dy in range(2 * ph + 1)
                for dx in range(2 * pw + 1)
            ]
            return np.median(np.stack(views, axis=0), axis=0)

        @staticmethod
        def maximum_filter(arr: np.ndarray, size: Tuple[int, int] = (3, 1)) -> np.ndarray:
            a = np.asarray(arr, dtype=np.float64)
            if a.ndim != 2 or a.size == 0:
                return a.copy()
            kh, kw = max(1, int(size[0])), max(1, int(size[1]))
            ph, pw = kh // 2, kw // 2
            padded = np.pad(a, ((ph, ph), (pw, pw)), mode="edge")
            H, W = a.shape
            out = a.copy()
            for dy in range(2 * ph + 1):
                for dx in range(2 * pw + 1):
                    out = np.maximum(out, padded[dy : dy + H, dx : dx + W])
            return out

    ndimage = _NumpyNdimageFallback()  # type: ignore[assignment]

try:
    import librosa
except ImportError:
    class _NumpyLibrosaEffects:
        """Pure-NumPy Harmonic-Percussive Source Separation (Fitzgerald 2010 median STFT masking)."""

        @staticmethod
        def hpss(y: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
            arr = np.asarray(y, dtype=np.float64)
            if arr.size < 256:
                return arr.copy(), np.zeros_like(arr)
            n_fft = 2048 if arr.size >= 4096 else 512
            hop = n_fft // 4
            stft_mat = _NumpyLibrosaFallback.stft(arr, n_fft=n_fft, hop_length=hop)
            mag = np.abs(stft_mat)
            # Horizontal median (time axis = harmonic) vs vertical median (freq axis = percussive)
            h_med = ndimage.median_filter(mag, size=(1, 9))
            p_med = ndimage.median_filter(mag, size=(9, 1))
            h2 = h_med ** 2
            p2 = p_med ** 2
            denom = np.maximum(1e-12, h2 + p2)
            m_h = h2 / denom
            m_p = p2 / denom
            y_h = _NumpyLibrosaFallback.istft(stft_mat * m_h, hop_length=hop, length=len(arr))
            y_p = _NumpyLibrosaFallback.istft(stft_mat * m_p, hop_length=hop, length=len(arr))
            return y_h, y_p

    class _NumpyLibrosaOnset:
        """Pure-NumPy spectral flux onset strength and peak onset detector."""

        @staticmethod
        def onset_strength(
            y: Optional[np.ndarray] = None,
            sr: int = 48000,
            hop_length: int = 512,
            **kwargs: Any,
        ) -> np.ndarray:
            if y is None or len(y) == 0:
                return np.zeros(1, dtype=np.float64)
            n_fft = max(512, min(2048, hop_length * 4))
            S = np.abs(_NumpyLibrosaFallback.stft(np.asarray(y, dtype=np.float64), n_fft=n_fft, hop_length=hop_length))
            log_S = np.log1p(10.0 * S)
            flux = np.maximum(0.0, np.diff(log_S, axis=1, prepend=log_S[:, :1]))
            env = np.mean(flux, axis=0)
            m_val = float(np.max(env)) if env.size else 0.0
            return env / m_val if m_val > 1e-9 else env

        @staticmethod
        def onset_detect(
            y: Optional[np.ndarray] = None,
            sr: int = 48000,
            hop_length: int = 512,
            onset_envelope: Optional[np.ndarray] = None,
            backtrack: bool = False,
            units: str = "frames",
            wait: int = 3,
            delta: float = 0.07,
            **kwargs: Any,
        ) -> np.ndarray:
            env = (
                np.asarray(onset_envelope, dtype=np.float64)
                if onset_envelope is not None
                else _NumpyLibrosaOnset.onset_strength(y=y, sr=sr, hop_length=hop_length)
            )
            if env.size < 3:
                return np.zeros(0, dtype=np.int32)
            thresh = float(np.mean(env)) + float(delta) * max(1e-6, float(np.max(env)))
            cand = np.where((env[1:-1] >= env[:-2]) & (env[1:-1] >= env[2:]) & (env[1:-1] >= thresh))[0] + 1
            kept: List[int] = []
            last_f = -1000
            w_frames = max(1, int(wait))
            for idx in cand:
                fi = int(idx)
                if (fi - last_f) >= w_frames:
                    if backtrack and fi > 1 and env[fi - 1] < env[fi] * 0.65:
                        fi = fi - 1
                    kept.append(fi)
                    last_f = fi
            return np.array(kept, dtype=np.int32)

    class _NumpyLibrosaFallback:
        """Pure-NumPy STFT, iSTFT, Constant-Q Transform (CQT), HPSS, and Onset engine."""

        __version__ = "numpy-native"
        effects = _NumpyLibrosaEffects()
        onset = _NumpyLibrosaOnset()
        _CQT_BASIS_CACHE: Dict[Tuple[int, float, int, int, int], np.ndarray] = {}

        @staticmethod
        def frames_to_time(frames: Any, sr: int = 48000, hop_length: int = 512) -> Any:
            return (np.asarray(frames, dtype=np.float64) * float(hop_length)) / max(1.0, float(sr))

        @staticmethod
        def stft(y: np.ndarray, n_fft: int = 2048, hop_length: int = 512) -> np.ndarray:
            arr = np.asarray(y, dtype=np.float64).ravel()
            n_fft = max(64, int(n_fft))
            hop = max(1, int(hop_length))
            pad = n_fft // 2
            y_pad = np.pad(arr, (pad, pad), mode="reflect" if arr.size > pad else "constant")
            n_frames = max(1, 1 + (len(y_pad) - n_fft) // hop)
            win = np.hanning(n_fft).astype(np.float64)
            shape = (n_frames, n_fft)
            strides = (y_pad.strides[0] * hop, y_pad.strides[0])
            frames = np.lib.stride_tricks.as_strided(y_pad, shape=shape, strides=strides)
            spec = np.fft.rfft(frames * win[None, :], n=n_fft, axis=1)
            return spec.T

        @staticmethod
        def istft(stft_matrix: np.ndarray, hop_length: int = 512, length: Optional[int] = None) -> np.ndarray:
            S = np.asarray(stft_matrix, dtype=np.complex128)
            n_bins, n_frames = S.shape
            n_fft = (n_bins - 1) * 2
            hop = max(1, int(hop_length))
            pad = n_fft // 2
            expected_len = n_fft + hop * (n_frames - 1)
            y_out = np.zeros(expected_len, dtype=np.float64)
            w_sum = np.zeros(expected_len, dtype=np.float64)
            win = np.hanning(n_fft).astype(np.float64)
            win_sq = win * win
            time_frames = np.fft.irfft(S, n=n_fft, axis=0) * win[:, None]
            for fi in range(n_frames):
                i0 = fi * hop
                y_out[i0 : i0 + n_fft] += time_frames[:, fi]
                w_sum[i0 : i0 + n_fft] += win_sq
            y_out /= np.maximum(1e-8, w_sum)
            y_unpad = y_out[pad:]
            if length is not None:
                if len(y_unpad) >= length:
                    return y_unpad[:length]
                return np.pad(y_unpad, (0, length - len(y_unpad)))
            return y_unpad

        @classmethod
        def cqt(
            cls,
            y: np.ndarray,
            sr: int = 48000,
            hop_length: int = 512,
            fmin: float = 32.703,
            n_bins: int = 84,
            bins_per_octave: int = 12,
        ) -> np.ndarray:
            arr = np.asarray(y, dtype=np.float64).ravel()
            n_fft = 4096 if sr >= 24000 else 2048
            stft_mag = np.abs(cls.stft(arr, n_fft=n_fft, hop_length=hop_length))
            cache_key = (int(sr), round(float(fmin), 4), int(n_bins), int(bins_per_octave), n_fft)
            basis = cls._CQT_BASIS_CACHE.get(cache_key)
            if basis is None:
                fft_freqs = np.fft.rfftfreq(n_fft, d=1.0 / float(sr))
                k_idx = np.arange(n_bins, dtype=np.float64)
                cqt_freqs = float(fmin) * (2.0 ** (k_idx / float(bins_per_octave)))
                bw_factor = max(0.015, (2.0 ** (1.0 / float(bins_per_octave)) - 1.0) * 0.65)
                sigmas = np.maximum(float(sr) / float(n_fft) * 0.75, cqt_freqs * bw_factor)
                diff = fft_freqs[None, :] - cqt_freqs[:, None]
                weights = np.exp(-0.5 * (diff / sigmas[:, None]) ** 2)
                row_sums = np.maximum(1e-9, np.sum(weights, axis=1, keepdims=True))
                basis = (weights / row_sums).astype(np.float64)
                cls._CQT_BASIS_CACHE[cache_key] = basis
            return basis @ stft_mag

    librosa = _NumpyLibrosaFallback()  # type: ignore[assignment]

from Reely_Core.Retro_Emu.sid_emulator import RetroGameManager

ProgressCallback = Optional[Callable[[float, str], None]]


# =====================================================================
# GLOBAL DSP DETECTION TOLERANCE TOGGLE (`USE_TOLERANCE`)
# =====================================================================
# Stage 3 runs a DUAL-SWEEP extraction on the HPSS *harmonic* array
# (or raw mixed audio when `omni_mode=True`):
#   * Sweep 1 (Strict, always): 0% pitch-wobble gate, zero-dropout Rule of 5 @ -40 dB.
#     Locks in the loudest, most confident core melodies and subtracts them.
#   * Sweep 2 (Wide Net HDR loop, up to 500 iterations with smart early stopping):
#     Runs on the residual audio, stepping `current_min_db` from `-40.0` dB by `-1.0` dB
#     per loop down to `-80.0` dB, and halting via the dual-condition kill switch
#     (Decay Curve / Noise Trap). `USE_TOLERANCE` selects its profile:
#
# Toggle `USE_TOLERANCE` to switch the Sweep-2 (wide net) extractor
# between the relaxed, dropout/vibrato-tolerant DSP pipeline (`True`) and
# the stricter, more melodically selective DSP pipeline (`False`, in which
# case Sweep 2 reuses the strict Sweep-1 profile):
#
#   * `USE_TOLERANCE = True` (Relaxed / High-Recall Mode):
#       1. Pitch Wobble (Vibrato) Allowance: Widens the 6th-order Butterworth
#          isolation passband to +/- 3.0% (~ +/- 51.2 cents, half a semitone:
#          `f_low = fc * 0.97`, `f_high = fc * 1.03`) and pools +/- 3 CQT
#          micro-bins (+/- 75 cents with 0.82x skirt weighting) plus +/- 1
#          neighbor-semitone wobble envelopes (0.78x) so vibrato or pitch drift
#          is tracked as a single continuous note.
#       2. Frame Drop Tolerance (Soft Confidence Check): Bridges single-frame
#          micro-dropouts (`MAX_DROPOUT_HOPS = 1`) during backward/forward hop
#          tracing without resetting the confidence counter (e.g., 3 active
#          frames + 1 dropout frame + 2 active frames = 6-frame continuous note
#          with 5 active frames), and only marks the single tested `seed_hop`
#          on failed trials so neighboring frames are never prematurely blanked.
#       3. Adaptive Noise Floor: Lowers the global minimum amplitude threshold
#          to -68.0 dBFS (`10^(-68/20) ~= 0.000398` linear amplitude) and uses
#          an 8th-18th percentile adaptive floor so quiet underlying melodies
#          are evaluated by the confidence check rather than rejected by volume.
#
#   * `USE_TOLERANCE = False` (Strict / Melodically Selective Mode):
#       1. Strict Pitch Gate (0% pitch wobble): Uses a tight +/- 30-cent
#          Butterworth bandpass (`fc * 2^(+/-30/1200)`), center-CQT-bin-only
#          pooling with zero neighbor-semitone bleed, and a strict 3-semitone
#          local-maximum requirement (`n_smooth == loc_max`).
#       2. Strict "Rule of 5" Gate: Requires >= 5 strictly uninterrupted
#          consecutive hops (`max_dropout_hops = 0`), blanks `[h_start-1 : h_end+1]`
#          on failed trials, blanks `[fund_idx-1 : fund_idx+2]` in `global_tested_mask`
#          when locking a note, and applies aggressive 88% overtone subtraction.
#       3. Strict Volume Floor: Enforces a 34th-52nd percentile CQT noise floor
#          (minimum `0.010` CQT / `0.0034` RMS) to reject quiet background energy.
USE_TOLERANCE: bool = True

# Optional fixed RNG seed for the stochastic frequency sampler. `None` (default)
# = TRUE stochastic sampling (fresh OS entropy every conversion). Set an int to
# make a run reproducible; the seed actually used is always reported in the
# extraction stats (`random_seed`) so any run can be replayed.
STOCHASTIC_SEED: Optional[int] = None


# =====================================================================
# HARDCODED COMMODORE 64 PAL MOS 6581 SID FREQUENCY LOOKUP TABLE
# =====================================================================
# Clocked at PHI2_PAL = 985,248 Hz with a 24-bit phase accumulator (16,777,216):
#   F_out = (SID_REG * 985248.0) / 16777216.0
# Maps the full 88-key acoustic piano spectrum MIDI 21 (A0, 27.50 Hz) through
# MIDI 108 (C8, 4186.01 Hz) to 16-bit PAL MOS 6581 frequency register words
# ($0000..$FFFF). Note: MIDI 107 (B7) and 108 (C8) saturate at the hardware
# 16-bit ceiling $FFFF (3848.72 Hz); acoustic transcription above $FFFF uses `et_hz`.

SID_PAL_CLOCK_HZ: float = 985248.0
SID_PHASE_ACCUM: float = 16777216.0

C64_SID_REGISTER_LUT: Dict[int, int] = {
    21: 0x01D4, 22: 0x01F0, 23: 0x020E,
    24: 0x022D, 25: 0x024E, 26: 0x0271, 27: 0x0296, 28: 0x02BE, 29: 0x02E8,
    30: 0x0314, 31: 0x0343, 32: 0x0374, 33: 0x03A9, 34: 0x03E1, 35: 0x041C,
    36: 0x045A, 37: 0x049C, 38: 0x04E2, 39: 0x052D, 40: 0x057C, 41: 0x05CF,
    42: 0x0628, 43: 0x0685, 44: 0x06E8, 45: 0x0752, 46: 0x07C1, 47: 0x0837,
    48: 0x08B4, 49: 0x0939, 50: 0x09C5, 51: 0x0A5A, 52: 0x0AF7, 53: 0x0B9E,
    54: 0x0C4F, 55: 0x0D0A, 56: 0x0DD1, 57: 0x0EA3, 58: 0x0F82, 59: 0x106E,
    60: 0x1167, 61: 0x1270, 62: 0x138A, 63: 0x14B3, 64: 0x15EE, 65: 0x173C,
    66: 0x189E, 67: 0x1A15, 68: 0x1BA2, 69: 0x1D45, 70: 0x1F04, 71: 0x20DC,
    72: 0x22CF, 73: 0x24E1, 74: 0x2714, 75: 0x2967, 76: 0x2BDD, 77: 0x2E79,
    78: 0x313C, 79: 0x3429, 80: 0x3744, 81: 0x3A8B, 82: 0x3E08, 83: 0x41B8,
    84: 0x459E, 85: 0x49C2, 86: 0x4E28, 87: 0x52CD, 88: 0x57BA, 89: 0x5CF1,
    90: 0x6278, 91: 0x6853, 92: 0x6E87, 93: 0x7516, 94: 0x7C10, 95: 0x8371,
    96: 0x8B39,
    97: 0x9380, 98: 0x9C45, 99: 0xA590, 100: 0xAF68, 101: 0xB9D6, 102: 0xC4E3,
    103: 0xD099, 104: 0xDD00, 105: 0xEA24, 106: 0xF810, 107: 0xFFFF, 108: 0xFFFF,
}

_NOTE_NAMES: Tuple[str, ...] = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

C64_SID_FREQ_TABLE: Dict[int, Dict[str, Any]] = {
    midi_n: {
        "midi_note": midi_n,
        "note_name": f"{_NOTE_NAMES[midi_n % 12]}{(midi_n // 12) - 1}",
        "sid_reg": reg_val,
        "sid_hz": round((reg_val * SID_PAL_CLOCK_HZ) / SID_PHASE_ACCUM, 4),
        "et_hz": round(440.0 * (2.0 ** ((midi_n - 69.0) / 12.0)), 4),
    }
    for midi_n, reg_val in C64_SID_REGISTER_LUT.items()
}


# =====================================================================
# HARDWARE STRESS SETTINGS ([Safe], [Stressful], [Damaging])
# =====================================================================

class HardwareStressMode:
    """
    Defines the three Hardware Stress modes for MIDI-to-SID conversion and
    MOS 6581 hardware simulation.
    """

    SAFE = "safe"
    STRESSFUL = "stressful"
    DAMAGING = "damaging"

    ALL_MODES = (SAFE, STRESSFUL, DAMAGING)

    PROFILES: Dict[str, Dict[str, Any]] = {
        SAFE: {
            "key": "safe",
            "label": "[Safe]",
            "title": "Safe (Standard 3-Voice Allocation)",
            "max_virtual_voices": 3,
            "arpeggio_multiplex": False,
            "combined_waveforms": False,
            "ring_sync_abuse": False,
            "filter_res_route": 0x23,   # Mild resonance ($20), route V1+V2 ($03)
            "base_cutoff_hi": 0xA8,     # Warm low-pass cutoff
            "base_mode_vol": 0x1F,      # Low-Pass ($10) + Master Vol 15 ($0F)
            "v1_ad": 0x18, "v1_sr": 0xD4,
            "v2_ad": 0x27, "v2_sr": 0xB5,
            "v3_ad": 0x15, "v3_sr": 0xC4,
            "description": (
                "Conservative 1-note-per-voice allocation (3 voices max), clean Pulse/Sawtooth/Triangle "
                "waveforms, gentle low-pass filter resonance ($23), and zero register overdrive."
            ),
        },
        STRESSFUL: {
            "key": "stressful",
            "label": "[Stressful]",
            "title": "Stressful (50 Hz Voice Multiplexing & High-Q Filter Sweeps)",
            "max_virtual_voices": 6,
            "arpeggio_multiplex": True,
            "combined_waveforms": True,
            "ring_sync_abuse": False,
            "filter_res_route": 0xB7,   # High-Q resonance ($B0), route V1+V2+V3 ($07)
            "base_cutoff_hi": 0x88,     # Swept resonant filter center
            "base_mode_vol": 0x1F,      # Low-Pass ($10) + Master Vol 15 ($0F)
            "v1_ad": 0x06, "v1_sr": 0xE3,
            "v2_ad": 0x07, "v2_sr": 0xC4,
            "v3_ad": 0x04, "v3_sr": 0xD3,
            "description": (
                "Fast 50 Hz polyphonic arpeggio multiplexing (up to 6 virtual voices interleaved across "
                "3 SID oscillators), MOS 6581 combined waveforms ($61/$31), and dynamic high-Q ($B7) "
                "resonant filter cutoff tracking."
            ),
        },
        DAMAGING: {
            "key": "damaging",
            "label": "[Damaging]",
            "title": "Damaging (Extreme Multiplexing, Ring/Sync & Self-Oscillating Filter Abuse)",
            "max_virtual_voices": 9,
            "arpeggio_multiplex": True,
            "combined_waveforms": True,
            "ring_sync_abuse": True,
            "filter_res_route": 0xF7,   # Max self-oscillating resonance ($F0), route all voices ($07)
            "base_cutoff_hi": 0x70,     # Aggressive filter sweep base
            "base_mode_vol": 0x3F,      # Multimode LP+BP ($30) + Master Vol 15 ($0F)
            "v1_ad": 0x04, "v1_sr": 0xF2,
            "v2_ad": 0x04, "v2_sr": 0xE2,
            "v3_ad": 0x02, "v3_sr": 0xF1,
            "description": (
                "Maximum hardware abuse: 9-voice 50 Hz multiplexing + crisp drum transients, "
                "3-waveform bit-ANDing ($71), Hard-Sync & Ring-Mod cross-coupling ($15/$23/$47), "
                "self-oscillating filter Q ($F7), multimode LP/BP/HP switching, and $D418 bias overdrive."
            ),
        },
    }

    @classmethod
    def normalize(cls, mode: Optional[str]) -> str:
        if not mode:
            return cls.SAFE
        m = str(mode).strip().lower().strip("[]")
        if m in cls.PROFILES:
            return m
        return cls.SAFE

    @classmethod
    def get_profile(cls, mode: Optional[str]) -> Dict[str, Any]:
        return cls.PROFILES.get(cls.normalize(mode), cls.PROFILES[cls.SAFE])


# =====================================================================
# STAGE 2: AUDIO PRE-PROCESSING & MULTI-STAGE SID BANDWIDTH FILTERING
# =====================================================================

class SIDAudioPreprocessor:
    """
    Multi-Stage Audio Pre-Processing & Frequency Spread Evaluator.
    Evaluates the spectral distribution of raw decoded audio and explicitly
    discards extreme sub-bass (< 27 Hz, below A0) and extreme high-pitch treble
    (> 4250 Hz, above C8) outside the expanded 88-key acoustic spectrum.
    """

    SAMPLE_RATE: int = 48000
    SID_SUB_BASS_CUTOFF_HZ: float = 27.0     # Below A0 (~27.5 Hz): extreme sub-bass / DC rumble
    SID_BASS_MID_SPLIT_HZ: float = 261.6     # Middle C (C4): splits SID Bass vs Melodic/Harmonic Mid
    SID_TREBLE_CUTOFF_HZ: float = 4250.0     # Above C8 (~4186 Hz): extreme high treble / sibilance

    @staticmethod
    def _biquad_coeffs(
        filter_type: str,
        cutoff_hz: float,
        sample_rate: float,
        q: float = 0.70710678,
    ) -> Tuple[float, float, float, float, float]:
        """Compute normalized RBJ 2nd-order IIR biquad coefficients (b0, b1, b2, a1, a2)."""
        nyq = sample_rate * 0.5
        fc = max(10.0, min(nyq * 0.95, float(cutoff_hz)))
        omega = 2.0 * math.pi * fc / sample_rate
        sn = math.sin(omega)
        cs = math.cos(omega)
        alpha = sn / (2.0 * max(0.1, q))

        if filter_type == "highpass":
            b0 = (1.0 + cs) * 0.5
            b1 = -(1.0 + cs)
            b2 = (1.0 + cs) * 0.5
            a0 = 1.0 + alpha
            a1 = -2.0 * cs
            a2 = 1.0 - alpha
        elif filter_type == "lowpass":
            b0 = (1.0 - cs) * 0.5
            b1 = 1.0 - cs
            b2 = (1.0 - cs) * 0.5
            a0 = 1.0 + alpha
            a1 = -2.0 * cs
            a2 = 1.0 - alpha
        elif filter_type == "bandpass":
            b0 = alpha
            b1 = 0.0
            b2 = -alpha
            a0 = 1.0 + alpha
            a1 = -2.0 * cs
            a2 = 1.0 - alpha
        else:
            return 1.0, 0.0, 0.0, 0.0, 0.0

        inv_a0 = 1.0 / a0
        return b0 * inv_a0, b1 * inv_a0, b2 * inv_a0, a1 * inv_a0, a2 * inv_a0

    @staticmethod
    def _sanitize_samples(samples: Any) -> np.ndarray:
        """Convert arbitrary sample sequence to finite float64 NumPy array (replacing NaN/Inf with 0.0)."""
        if samples is None:
            return np.zeros(0, dtype=np.float64)
        try:
            arr = np.asarray(samples, dtype=np.float64).ravel()
        except Exception:
            return np.zeros(0, dtype=np.float64)
        if arr.size == 0:
            return arr
        return np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)

    @classmethod
    def apply_biquad(
        cls,
        samples: List[float],
        filter_type: str,
        cutoff_hz: float,
        sample_rate: float = 16000.0,
        q: float = 0.70710678,
    ) -> List[float]:
        """Apply a 2nd-order Direct Form II Transposed biquad filter (vectorized via C `scipy.signal.lfilter`)."""
        x_arr = cls._sanitize_samples(samples)
        if x_arr.size == 0:
            return []
        safe_sr = max(8000.0, float(sample_rate) if sample_rate and math.isfinite(sample_rate) else 48000.0)
        try:
            b0, b1, b2, a1, a2 = cls._biquad_coeffs(filter_type, cutoff_hz, safe_sr, q)
            y_arr = scipy_signal.lfilter([b0, b1, b2], [1.0, a1, a2], x_arr)
            y_arr = np.nan_to_num(y_arr, nan=0.0, posinf=0.0, neginf=0.0)
            return y_arr.tolist()
        except Exception:
            return x_arr.tolist()

    @classmethod
    def _estimate_tempo_and_density(cls, samples: List[float], sample_rate: int = 48000) -> Tuple[float, str]:
        """
        Estimate track tempo (BPM) and rhythmic density from 20ms frame onset flux
        autocorrelation across lags corresponding to 68..180 BPM.
        """
        x_arr = cls._sanitize_samples(samples)
        safe_sr = max(8000, int(sample_rate) if sample_rate and int(sample_rate) > 0 else 48000)
        frame_len = max(1, int(round(float(safe_sr) / 50.0)))  # 20ms @ sample_rate (50 Hz frame rate)
        n_frames = x_arr.size // frame_len
        if n_frames < 60:
            return 120.0, "moderate"

        frames = x_arr[: n_frames * frame_len].reshape(n_frames, frame_len)
        rms_env = np.sqrt(np.maximum(0.0, np.mean(frames * frames, axis=1)))
        if float(np.max(rms_env)) < 1e-8:
            return 120.0, "moderate"

        onset_flux = np.maximum(0.0, np.diff(rms_env))
        mean_flux = float(np.mean(onset_flux)) if onset_flux.size > 0 else 0.0
        centered = np.maximum(0.0, onset_flux - mean_flux)

        # Lags in 20ms frames: 17 frames (~176 BPM) to 44 frames (~68 BPM)
        best_lag = 25  # 120 BPM default
        best_corr = -1.0
        limit = min(int(centered.size), 1500)
        sub_c = centered[:limit]
        for lag in range(17, 45):
            if lag >= sub_c.size:
                break
            denom = max(1, int(sub_c.size) - lag)
            corr = float(np.dot(sub_c[lag:], sub_c[:-lag])) / float(denom)
            if math.isfinite(corr) and corr > best_corr:
                best_corr = corr
                best_lag = lag

        bpm = round(3000.0 / float(max(1, best_lag)), 1)
        while bpm < 75.0:
            bpm *= 2.0
        while bpm > 175.0:
            bpm *= 0.5

        active_flux_ratio = float(np.sum(onset_flux > mean_flux * 1.4)) / float(max(1, int(onset_flux.size)))
        if bpm >= 132.0 or active_flux_ratio >= 0.24:
            profile = "fast"
        elif bpm <= 96.0 and active_flux_ratio < 0.16:
            profile = "laid_back"
        else:
            profile = "moderate"
        return round(bpm, 1), profile

    @classmethod
    def evaluate_frequency_spread(
        cls,
        samples: List[float],
        sample_rate: int = 16000,
    ) -> Dict[str, Any]:
        """
        Evaluate the spectral energy distribution across 4 bands:
          1. Extreme Sub-Bass (< 45 Hz)       - Discarded (outside physical SID bass floor)
          2. Doable SID Bass (45 - 261.6 Hz)  - Retained for SID Voice 3 / Bass
          3. Doable SID Melodic (261.6 - 2093 Hz) - Retained for SID Voices 1 & 2
          4. Extreme High Treble (> 2093 Hz)  - Discarded (outside tonal SID ceiling)
        """
        safe_sr = max(8000, int(sample_rate) if sample_rate and int(sample_rate) > 0 else 48000)
        x_arr = cls._sanitize_samples(samples)
        max_eval = min(int(x_arr.size), safe_sr * 45)
        eval_slice = x_arr[:max_eval].tolist() if max_eval > 0 else []
        if not eval_slice or float(np.max(np.abs(x_arr[:max_eval]))) < 1e-9:
            return {
                "sub_bass_pct": 0.0,
                "doable_bass_pct": 50.0,
                "doable_melodic_pct": 50.0,
                "extreme_treble_pct": 0.0,
                "doable_total_pct": 100.0,
                "discarded_total_pct": 0.0,
                "bass_heavy": False,
                "treble_heavy": False,
                "estimated_bpm": 120.0,
                "tempo_profile": "moderate",
            }

        sub_band = np.asarray(cls.apply_biquad(eval_slice, "lowpass", cls.SID_SUB_BASS_CUTOFF_HZ, safe_sr, q=0.7071), dtype=np.float64)
        hp_45 = cls.apply_biquad(eval_slice, "highpass", cls.SID_SUB_BASS_CUTOFF_HZ, safe_sr, q=0.7071)
        doable_band = cls.apply_biquad(hp_45, "lowpass", cls.SID_TREBLE_CUTOFF_HZ, safe_sr, q=0.7071)
        bass_band = np.asarray(cls.apply_biquad(doable_band, "lowpass", cls.SID_BASS_MID_SPLIT_HZ, safe_sr, q=0.7071), dtype=np.float64)
        melodic_band = np.asarray(cls.apply_biquad(doable_band, "highpass", cls.SID_BASS_MID_SPLIT_HZ, safe_sr, q=0.7071), dtype=np.float64)
        treble_band = np.asarray(cls.apply_biquad(eval_slice, "highpass", cls.SID_TREBLE_CUTOFF_HZ, safe_sr, q=0.7071), dtype=np.float64)

        e_sub = float(np.sum(sub_band * sub_band))
        e_bass = float(np.sum(bass_band * bass_band))
        e_mel = float(np.sum(melodic_band * melodic_band))
        e_treb = float(np.sum(treble_band * treble_band))
        e_total = max(1e-12, e_sub + e_bass + e_mel + e_treb)
        if not math.isfinite(e_total) or e_total <= 1e-12:
            e_total = 1.0

        sub_pct = (e_sub / e_total) * 100.0
        bass_pct = (e_bass / e_total) * 100.0
        mel_pct = (e_mel / e_total) * 100.0
        treb_pct = (e_treb / e_total) * 100.0
        doable_pct = bass_pct + mel_pct
        discarded_pct = sub_pct + treb_pct

        bpm, tempo_prof = cls._estimate_tempo_and_density(eval_slice, safe_sr)

        return {
            "sub_bass_pct": round(sub_pct, 1),
            "doable_bass_pct": round(bass_pct, 1),
            "doable_melodic_pct": round(mel_pct, 1),
            "extreme_treble_pct": round(treb_pct, 1),
            "doable_total_pct": round(doable_pct, 1),
            "discarded_total_pct": round(discarded_pct, 1),
            "bass_heavy": (sub_pct + bass_pct) > 58.0,
            "treble_heavy": treb_pct > 22.0,
            "estimated_bpm": bpm,
            "tempo_profile": tempo_prof,
        }

    @classmethod
    def preprocess_for_sid(
        cls,
        raw_samples: List[float],
        sample_rate: int = 48000,
        progress_cb: ProgressCallback = None,
        omni_mode: bool = False,
    ) -> Tuple[List[float], List[float], Dict[str, Any], List[str]]:
        """
        Execute the Multi-Stage Audio Pre-Processing & Filtering pipeline:
          - Stage 2a: Evaluate frequency spread across Sub-Bass (<27 Hz), Doable Bass
                      (27-261.6 Hz), Doable Melodic/Harmonic (261.6-4250 Hz), and
                      Extreme Treble (>4250 Hz).
          - Stage 2b: Apply 4th-order Butterworth High-Pass (@ 27 Hz) to discard extreme
                      sub-bass and DC rumble.
          - Stage 2c: Extract high-frequency transient energy and apply 4th-order Butterworth
                      Low-Pass (@ 4250 Hz) to preserve full 88-key piano range (A0-C8).
          - Stage 2d: Apply adaptive bass-to-mid harmonic balancing (skipped when
                      `omni_mode=True` so full raw spectral balance is preserved),
                      digital dynamic range pre-compression (+12 dB boost + brick-wall
                      peak limiter), and soft-knee RMS normalization.
        """
        logs: List[str] = []
        raw_arr = cls._sanitize_samples(raw_samples)
        if raw_arr.size == 0:
            return [], [], {}, ["[!] Empty audio sample buffer passed to preprocessor."]

        safe_sr = max(8000, int(sample_rate) if sample_rate and int(sample_rate) > 0 else 48000)
        frame_len = max(1, int(round(float(safe_sr) / 50.0)))
        n_frames = int(raw_arr.size) // frame_len

        if float(np.max(np.abs(raw_arr))) < 1e-8:
            spread = cls.evaluate_frequency_spread([], sample_rate=safe_sr)
            logs.append("[*] Stage 2 (Pre-Processing): Silent audio buffer detected; safely returning zeroed PCM without NaN/div-zero.")
            if progress_cb:
                progress_cb(0.50, "Stage 2/4: Filtering — Silent buffer handled cleanly.")
            return [0.0] * int(raw_arr.size), [0.0] * max(0, n_frames), spread, logs

        if progress_cb:
            progress_cb(0.28, "Stage 2/4: Filtering — Evaluating frequency spread & tempo...")

        raw_list = raw_arr.tolist()
        spread = cls.evaluate_frequency_spread(raw_list, sample_rate=safe_sr)
        logs.append(
            f"[*] Stage 2a (Frequency Spread Analysis): "
            f"Sub-Bass (<{cls.SID_SUB_BASS_CUTOFF_HZ:.0f}Hz)={spread['sub_bass_pct']:.1f}% [DISCARD] | "
            f"SID Bass ({cls.SID_SUB_BASS_CUTOFF_HZ:.0f}-262Hz)={spread['doable_bass_pct']:.1f}% [KEEP] | "
            f"SID Melodic/Harmonic (262-{cls.SID_TREBLE_CUTOFF_HZ:.0f}Hz)={spread['doable_melodic_pct']:.1f}% [KEEP] | "
            f"Extreme Treble (>{cls.SID_TREBLE_CUTOFF_HZ:.0f}Hz)={spread['extreme_treble_pct']:.1f}% [DISCARD] | "
            f"Tempo~{spread['estimated_bpm']:.0f} BPM ({spread['tempo_profile']})"
        )

        if progress_cb:
            progress_cb(0.35, f"Stage 2/4: Filtering — Discarding extreme sub-bass (< {cls.SID_SUB_BASS_CUTOFF_HZ:.0f} Hz)...")

        # Remove DC offset first (NumPy vectorized)
        dc_clean = (raw_arr - float(np.mean(raw_arr))).tolist()

        # Cascaded 4th-order Butterworth High-Pass Filter @ 27 Hz (Q1=0.541, Q2=1.306)
        hp1 = cls.apply_biquad(dc_clean, "highpass", cls.SID_SUB_BASS_CUTOFF_HZ, safe_sr, q=0.541196)
        hp2 = cls.apply_biquad(hp1, "highpass", cls.SID_SUB_BASS_CUTOFF_HZ, safe_sr, q=1.306563)

        if progress_cb:
            progress_cb(0.42, f"Stage 2/4: Filtering — Discarding extreme high-pitch treble (> {cls.SID_TREBLE_CUTOFF_HZ:.0f} Hz)...")

        # Measure per-frame high-frequency transient energy (> 2200 Hz) cleanly via NumPy
        hf_arr = cls._sanitize_samples(cls.apply_biquad(hp2, "highpass", 2200.0, safe_sr, q=0.7071))
        if n_frames > 0 and hf_arr.size >= n_frames * frame_len:
            hf_frames = hf_arr[: n_frames * frame_len].reshape(n_frames, frame_len)
            transient_env = np.sqrt(np.maximum(0.0, np.mean(hf_frames * hf_frames, axis=1))).tolist()
        else:
            transient_env = []

        # Cascaded 4th-order Butterworth Low-Pass Filter @ 4250 Hz (Q1=0.541, Q2=1.306)
        lp1 = cls.apply_biquad(hp2, "lowpass", cls.SID_TREBLE_CUTOFF_HZ, safe_sr, q=0.541196)
        doable = cls.apply_biquad(lp1, "lowpass", cls.SID_TREBLE_CUTOFF_HZ, safe_sr, q=1.306563)

        if progress_cb:
            progress_cb(0.47, "Stage 2/4: Filtering — Balancing acoustic melodic & harmonic bands...")

        # In standard SID conversion, tame heavy-bass tracks so lead melodies stay audible;
        # in Omni-Transcription mode, preserve the full raw mixed spectral balance.
        if spread.get("bass_heavy") and not omni_mode:
            mid_focused = cls._sanitize_samples(cls.apply_biquad(doable, "highpass", 145.0, safe_sr, q=0.7071))
            doable_arr = cls._sanitize_samples(doable)
            doable = (0.42 * doable_arr + 0.58 * mid_focused).tolist()
            logs.append(
                "[*] Stage 2b (Heavy-Bass Harmonic Balancer): Applied 42%/58% bass-to-mid spectral "
                "re-balancing so heavy basslines do not mask melodic/harmonic voices."
            )

        # Stage 2b-DRC: Digital Pre-Compression (+12 dB boost + brick-wall peak limiter)
        # Compresses loud peaks above threshold, applies heavy +12 dB makeup boost to bring
        # quiet background harmonics forward, and slams a brick-wall limiter at +/- 0.95.
        boost_gain = 10.0 ** (12.0 / 20.0)  # +12.0 dB (~3.981x)
        drc_thresh = 0.18                   # -14.9 dBFS threshold prior to +12 dB boost
        drc_ratio = 8.0                     # Heavy 8:1 dynamic range compression
        brick_ceiling = 0.95                # Hard brick-wall ceiling before RMS normalization

        x_pre = cls._sanitize_samples(doable)
        block_len = max(1, int(round(float(safe_sr) * 0.002)))  # 2 ms envelope blocks
        n_blocks = max(1, (len(x_pre) + block_len - 1) // block_len)
        pad_len = n_blocks * block_len - len(x_pre)
        x_abs = np.abs(x_pre)
        x_padded = np.pad(x_abs, (0, pad_len), mode="constant") if pad_len > 0 else x_abs
        blk_peaks = x_padded.reshape(n_blocks, block_len).max(axis=1)

        att_coeff = math.exp(-float(block_len) / max(1.0, float(safe_sr) * 0.002))
        rel_coeff = math.exp(-float(block_len) / max(1.0, float(safe_sr) * 0.045))
        env_blocks = np.empty(n_blocks, dtype=np.float64)
        env_cur = float(blk_peaks[0]) if n_blocks > 0 else 0.0
        for b_i, pk in enumerate(blk_peaks):
            pk_f = float(pk)
            coeff = att_coeff if pk_f > env_cur else rel_coeff
            env_cur = coeff * env_cur + (1.0 - coeff) * pk_f
            env_blocks[b_i] = env_cur

        env_samples = np.maximum(np.repeat(env_blocks, block_len)[: len(x_pre)], x_abs)
        over_mask = env_samples > drc_thresh
        gain_arr = np.ones_like(env_samples)
        if np.any(over_mask):
            env_over = env_samples[over_mask]
            comp_target = drc_thresh + (env_over - drc_thresh) / drc_ratio
            gain_arr[over_mask] = comp_target / np.maximum(1e-12, env_over)

        boosted_comp = np.nan_to_num((x_pre * gain_arr) * boost_gain, nan=0.0, posinf=brick_ceiling, neginf=-brick_ceiling)
        brick_clipped = int(np.count_nonzero(np.abs(boosted_comp) > brick_ceiling))
        doable_pre_norm = np.clip(boosted_comp, -brick_ceiling, brick_ceiling)
        logs.append(
            f"[*] Stage 2b-DRC (Digital Pre-Compression): {drc_ratio:.0f}:1 DRC above {drc_thresh:.2f}, "
            f"+12.0dB boost ({boost_gain:.2f}x), and brick-wall limiter @ +/-{brick_ceiling:.2f} "
            f"({brick_clipped:,} peaks slammed)."
        )

        # Vectorized frame-adaptive soft-knee RMS normalization with NaN & div-by-zero guards
        global_rms = float(np.sqrt(np.maximum(0.0, np.mean(doable_pre_norm * doable_pre_norm))))
        if not math.isfinite(global_rms) or global_rms < 1e-8:
            normalized_arr = np.zeros_like(doable_pre_norm)
        else:
            target_rms = 0.18
            base_gain = min(4.0, target_rms / max(0.005, global_rms))
            v_arr = doable_pre_norm * base_gain
            normalized_arr = np.where(
                v_arr > 0.95,
                0.95 + 0.05 * np.tanh((v_arr - 0.95) * 4.0),
                np.where(
                    v_arr < -0.95,
                    -0.95 - 0.05 * np.tanh((-v_arr - 0.95) * 4.0),
                    v_arr,
                ),
            )
            normalized_arr = np.nan_to_num(normalized_arr, nan=0.0, posinf=1.0, neginf=-1.0)
        normalized = normalized_arr.tolist()

        logs.append(
            f"[+] Stage 2c (Multi-Stage SID Band-Pass Filter Complete): "
            f"Retained doable C64 SID band ({cls.SID_SUB_BASS_CUTOFF_HZ:.0f} Hz - {cls.SID_TREBLE_CUTOFF_HZ:.0f} Hz, "
            f"{spread['doable_total_pct']:.1f}% energy); discarded {spread['discarded_total_pct']:.1f}% out-of-band energy."
        )

        if progress_cb:
            progress_cb(0.50, "Stage 2/4: Filtering — Doable melodic & harmonic bands isolated.")

        return normalized, transient_env, spread, logs


# =====================================================================
# STAGE 3: FILTERED AUDIO -> DISCRETE MIDI TRANSCRIBER (.MID SMF FORMAT 1)
# =====================================================================

@dataclass
class MIDINoteEvent:
    """Represents a discrete transcribed musical note in 50 Hz PAL frame coordinates."""
    note: int                   # MIDI note number (21..108 matched to C64_SID_FREQ_TABLE, or 36/38/42 for percussion)
    velocity: int               # MIDI velocity (1..127)
    start_frame: int            # Inclusive start frame (20ms units, 50 Hz PAL clock)
    end_frame: int              # Exclusive end frame (20ms units, 50 Hz PAL clock)
    channel: int = 0            # 0=Lead, 1=Harmony, 2=Bass, 9=Percussion
    role: str = "lead"          # 'lead', 'harmony', 'bass', 'percussion'
    layer: int = 1              # Extraction priority layer (1=Primary, 2=Octave Stack / Secondary, 3=Tertiary)
    is_octave_stack: bool = False  # True when confirmed as a distinct simultaneous octave note
    extraction_pass: int = 1    # 1=Initial Extraction Pass, 2=Secondary Residual Sweep
    priority_score: float = 0.0 # Smart Voice Allocation priority score

    @property
    def duration_frames(self) -> int:
        return max(1, self.end_frame - self.start_frame)

    @property
    def duration_sec(self) -> float:
        return self.duration_frames / 50.0

    @property
    def sid_reg(self) -> int:
        entry = C64_SID_FREQ_TABLE.get(self.note)
        if entry is not None:
            return int(entry["sid_reg"])
        et_hz = 440.0 * (2.0 ** ((self.note - 69.0) / 12.0))
        return max(0, min(65535, int(round(et_hz * SID_PHASE_ACCUM / SID_PAL_CLOCK_HZ))))

    @property
    def freq_hz(self) -> float:
        entry = C64_SID_FREQ_TABLE.get(self.note)
        if entry is not None:
            # Notes 107/108 hit the 16-bit $FFFF SID ceiling (3848.72 Hz); use true
            # equal-tempered acoustic Hz for CQT / synthesis comparison accuracy.
            if int(entry["sid_reg"]) >= 0xFFFF:
                return float(entry["et_hz"])
            return float(entry["sid_hz"])
        return 440.0 * (2.0 ** ((self.note - 69.0) / 12.0))


class MIDITranscriber:
    """
    Stage 3 of the conversion pipeline (Stochastic Frequency Sampling & "Rule of 5"
    Confidence-Scored Polyphonic MIDI Transcriber):
      1. Stochastic Frequency Selection:
         Instead of deterministically selecting the highest-amplitude peak in a timeframe,
         randomly samples candidate frequency peaks from the available high-resolution CQT
         audio spectrum (`bins_per_octave=48`, `hop_length=256`, matched to `C64_SID_FREQ_TABLE`).
      2. Total Frequency Isolation:
         Applies a strict semitone Butterworth bandpass filter (`scipy.signal.butter` +
         `sosfiltfilt`, `+/-30 cents` strict or `+/-3%` wide-net around `C64_SID_FREQ_TABLE[note]['sid_hz']`) to isolate
         ONLY that specific frequency band, effectively muting the rest of the track for
         that test instance.
      3. The "Rule of 5" Confidence Threshold (`RULE_OF_5_MIN_HOPS = 5`):
         Tests the isolated frequency band for temporal consistency. A candidate must appear
         and sustain across at least 5 consecutive hops (`>= 5` consecutive time-frames) to
         be confirmed as a valid musical note. Repeats do not count against the resolution
         step-limit; they act strictly as a catalyst to confirm a strong sustained read.
      4. Note Locking and Subtraction:
         Candidates failing the Rule of 5 are discarded and a new peak is randomly sampled.
         Confirmed notes (`>= 5` consecutive hops) log their explicit `onset`, `offset`, and
         `pitch` into the MIDI array, subtract their isolated waveform from the master audio
         array, and repeat on the remaining audio.
      5. Octave Sensing & Harmonic Masking (`2x, 3x, 4x` Harmonics + Octave Stacking):
         - Calculates natural harmonic multiples (`2x`=+12, `3x`=+19, `4x`=+24 semitones)
           plus sub-octave (`-12` semitones) fundamental sensing.
         - Masks/heavily penalizes natural overtones in the audio and candidate arrays unless
           their isolated band amplitude is disproportionately high compared to the fundamental
           note AND passes the Rule of 5.
         - When an octave is confirmed as a distinct simultaneous note, logs both the lower
           and higher octave simultaneously (`is_octave_stack=True`) so they stack cleanly
           across the 3 SID voices.
    """

    SAMPLE_RATE: int = 48000
    FRAME_SAMPLES: int = 960          # 20 ms per PAL frame (50 Hz C64 clock)
    CQT_HOP_LENGTH: int = 768         # 16 ms per hop (62.5 Hz high temporal resolution)
    CQT_BINS_PER_OCTAVE: int = 48     # 4 micro-bins per semitone (25-cent pitch resolution)
    RULE_OF_5_MIN_HOPS: int = 5       # Soft "Rule of 5": >= 5 sustained hops (with 1-frame dropout bridging)
    MAX_DROPOUT_HOPS: int = 1         # Frame Drop Tolerance: bridge single-frame dropouts without resetting confidence
    PITCH_WOBBLE_PCT: float = 0.03    # Pitch Wobble (Vibrato) Allowance: +/- 3.0% (~ +/- 51.2 cents / half-semitone)
    PITCH_WOBBLE_SEMITONES: float = 0.50  # Half-semitone (+/- 50 cents) continuous pitch drift window
    GLOBAL_MIN_AMP_DB: float = -80.0  # Adaptive Noise Floor baseline (-80 dBFS = 0.0001 linear)
    MAX_RECURSIVE_ITERATIONS: int = 500  # Safety loop ceiling for Sweep-2 auto-terminating HDR loop
    DEFAULT_MAX_LOOPS: int = 500         # Default safety limit (smart kill switch stops when exhausted)
    STRICT_BANDPASS_CENTS: float = 30.0   # Sweep 1 (0% wobble) isolation half-width: +/- 30 cents around the SID pitch
    HPSS_DRUM_NOTE: int = 36            # C2: static MIDI note written for every HPSS percussive onset spike
    DEFAULT_LEGATO_GAP_MS: float = 80.0   # Merge same-pitch notes separated by gap <= 80ms (50-100ms)
    DEFAULT_MIN_BLIP_MS: float = 30.0     # Eliminate microscopic blip notes shorter than 30ms
    MULTIPASS_LAYERS: int = 3         # 3-voice SID polyphonic layering target
    MIN_MIDI_NOTE: int = 21           # A0 (27.50 Hz in C64_SID_FREQ_TABLE)
    MAX_MIDI_NOTE: int = 108          # C8 (4186.01 Hz acoustic / $FFFF SID ceiling)

    # Separate caches for strict (+/- 30 cents / 0% wobble, Sweep 1) and
    # pitch-wobble-tolerant (+/- 3.0% / +/- 50 cents, USE_TOLERANCE=True) Butterworth SOS filters
    _STRICT_BANDPASS_SOS_CACHE: Optional[Dict[int, np.ndarray]] = None
    _TOLERANT_BANDPASS_SOS_CACHE: Optional[Dict[int, np.ndarray]] = None

    @staticmethod
    def _note_target_hz(midi_note: int) -> float:
        """
        Return the target acoustic/SID pitch in Hz for `midi_note` (`21..108`),
        using `et_hz` once the 16-bit `$FFFF` PAL register ceiling is reached.
        """
        entry = C64_SID_FREQ_TABLE.get(midi_note)
        if entry is not None:
            if int(entry["sid_reg"]) >= 0xFFFF:
                return float(entry["et_hz"])
            return float(entry["sid_hz"])
        return 440.0 * (2.0 ** ((midi_note - 69.0) / 12.0))

    @classmethod
    def are_frequencies_within_pitch_wobble(
        cls,
        freq_a_hz: float,
        freq_b_hz: float,
        tolerance_pct: Optional[float] = None,
        max_semitones: Optional[float] = None,
        use_tolerance: Optional[bool] = None,
    ) -> bool:
        """
        Pitch Wobble (Vibrato) Allowance:
        Return True if `freq_a_hz` and `freq_b_hz` are within `+/- 3%` (`PITCH_WOBBLE_PCT`)
        or half a semitone (`+/- 0.50` semitones = `+/- 50 cents`), treating slight
        frequency drift or vibrato as the exact same continuous musical note.
        When `USE_TOLERANCE` (`use_tolerance`) is False, uses 0% linear wobble and only
        the strict `STRICT_BANDPASS_CENTS` (30 cents) quantization cell.
        """
        if freq_a_hz <= 0.0 or freq_b_hz <= 0.0:
            return False
        use_tol = USE_TOLERANCE if use_tolerance is None else bool(use_tolerance)
        if use_tol:
            tol_pct = float(cls.PITCH_WOBBLE_PCT if tolerance_pct is None else tolerance_pct)
            tol_semi = float(cls.PITCH_WOBBLE_SEMITONES if max_semitones is None else max_semitones)
        else:
            # 0% pitch wobble: no linear tolerance, only the strict quantization cell
            tol_pct = float(0.0 if tolerance_pct is None else tolerance_pct)
            tol_semi = float(cls.STRICT_BANDPASS_CENTS / 100.0 if max_semitones is None else max_semitones)

        # DSP Math:
        #   1. Linear fractional frequency deviation:
        #        delta_f_rel = |f_a - f_b| / min(f_a, f_b) <= tol_pct (0.03 = +/- 3.0%)
        #   2. Logarithmic pitch-space deviation in equal-tempered semitones (12-TET):
        #        delta_semitones = 12 * |log2(f_a / f_b)| <= tol_semi (0.50 semitones = 50 cents)
        #      Note that 2^(0.50 / 12) - 1 ~= 0.0293 (2.93%), so +/- 3% and +/- 0.50 semitones
        #      define the exact half-semitone vibrato capture cone around each SID oscillator pitch.
        rel_diff = abs(freq_a_hz - freq_b_hz) / max(1e-9, min(freq_a_hz, freq_b_hz))
        semi_diff = abs(12.0 * math.log2(freq_a_hz / freq_b_hz))
        return (rel_diff <= tol_pct) or (semi_diff <= tol_semi)

    @classmethod
    def trace_note_with_dropout_tolerance(
        cls,
        rms_hops: np.ndarray,
        cqt_hops: np.ndarray,
        seed_rel: int,
        sustain_rms_floor: float,
        sustain_cqt_floor: float,
        avail_mask: Optional[np.ndarray] = None,
        onset_rel_set: Optional[set] = None,
        min_sustained_hops: int = 5,
        max_dropout_hops: Optional[int] = None,
        use_tolerance: Optional[bool] = None,
    ) -> Tuple[bool, int, int, int, int]:
        """
        Frame Drop Tolerance (Soft Confidence Check):
        Traces a candidate note backward and forward from `seed_rel` across `rms_hops`
        and pitch-wobble-tolerant `cqt_hops`, bridging micro-dropouts of up to
        `max_dropout_hops` (default 1 frame when `USE_TOLERANCE=True`, or 0 frames when
        `USE_TOLERANCE=False`) without resetting the confidence counter.
        For example, if a frequency holds for 3 frames, disappears for 1 frame, and
        resumes for 2 frames, the 1-frame gap is bridged into a continuous 6-frame span
        with 5 active frames and confirmed as a valid musical note.

        Returns `(passed_confidence, h_start_rel, h_end_rel, active_hops_count, bridged_dropouts_count)`.
        """
        n_win = min(len(rms_hops), len(cqt_hops))
        if n_win < 1 or seed_rel < 0 or seed_rel >= n_win:
            return False, seed_rel, seed_rel, 0, 0

        use_tol = USE_TOLERANCE if use_tolerance is None else bool(use_tolerance)
        if max_dropout_hops is None:
            effective_max_dropouts = int(cls.MAX_DROPOUT_HOPS) if use_tol else 0
        else:
            effective_max_dropouts = max(0, int(max_dropout_hops))

        if avail_mask is not None and len(avail_mask) >= n_win:
            can_use = avail_mask[:n_win] > 0.0
        else:
            can_use = np.ones(n_win, dtype=bool)

        if not can_use[seed_rel]:
            return False, seed_rel, seed_rel, 0, 0

        bridged_dropouts = 0
        r_start = seed_rel

        # ------------------------------------------------------------------
        # 1. Backward Temporal Scan (Seed Hop -> Onset `r_start`)
        #    Walks backward in 16ms CQT hops (h = seed_rel - 1, seed_rel - 2, ...)
        #    while isolated band RMS `E_rms[h] >= theta_rms` and pitch-wobble CQT
        #    magnitude `M_cqt[h] >= theta_cqt`.
        #    * Re-articulation boundary check: if `r_start` lands on a detected
        #      spectral-flux onset (`onset_rel_set`) at least 3 hops prior to seed
        #      and energy before the onset drops below 42% of onset energy
        #      (`E_rms[h] < 0.42 * E_rms[r_start]`), stop at the note attack.
        #    * Micro-dropout lookahead (`effective_max_dropouts >= 1`): if frame
        #      `prev_r` dips below threshold due to momentary phase cancellation
        #      or vibrato zero-crossing, look back `gap in [1..effective_max_dropouts]`
        #      frames. If frame `resume_r = prev_r - gap` is >= 88% of the sustain
        #      floors, bridge the dropout without resetting the sustain trace.
        # ------------------------------------------------------------------
        while r_start > 0:
            prev_r = r_start - 1
            if not can_use[prev_r]:
                break
            r_val = float(rms_hops[prev_r])
            c_val = float(cqt_hops[prev_r])
            if r_val >= sustain_rms_floor and c_val >= sustain_cqt_floor:
                if (
                    onset_rel_set is not None
                    and r_start in onset_rel_set
                    and (seed_rel - r_start) >= 3
                    and r_val < float(rms_hops[r_start]) * 0.42
                ):
                    break
                r_start = prev_r
            elif effective_max_dropouts > 0:
                # Check if this is a micro-dropout (1..effective_max_dropouts frames) that resumes before the gap
                bridged_back = False
                for gap in range(1, effective_max_dropouts + 1):
                    resume_r = prev_r - gap
                    if resume_r < 0:
                        break
                    if not np.all(can_use[resume_r : prev_r + 1]):
                        break
                    if (
                        float(rms_hops[resume_r]) >= sustain_rms_floor * 0.88
                        and float(cqt_hops[resume_r]) >= sustain_cqt_floor * 0.88
                    ):
                        r_start = resume_r
                        bridged_dropouts += gap
                        bridged_back = True
                        break
                if not bridged_back:
                    break
            else:
                break

        # ------------------------------------------------------------------
        # 2. Forward Temporal Scan (Seed Hop -> Offset `r_end`)
        #    Tracks natural exponential instrument decay by relaxing the forward
        #    sustain threshold relative to the running peak RMS `peak_rms`:
        #      theta_rms_fwd = max(0.82 * theta_rms, min(theta_rms, 0.16 * peak_rms))
        #      theta_cqt_fwd = 0.85 * theta_cqt
        #    When `effective_max_dropouts > 0` (`USE_TOLERANCE=True`), bridges
        #    forward micro-dropouts of `gap` frames if energy resumes at >= 90%
        #    of `(theta_rms_fwd, theta_cqt_fwd)` at `cur_r + gap`.
        # ------------------------------------------------------------------
        r_end = seed_rel + 1
        peak_rms = max(float(rms_hops[seed_rel]), sustain_rms_floor)
        while r_end < n_win:
            cur_r = r_end
            if not can_use[cur_r]:
                break
            r_val = float(rms_hops[cur_r])
            c_val = float(cqt_hops[cur_r])
            fwd_rms_floor = (
                max(sustain_rms_floor * 0.82, min(sustain_rms_floor, peak_rms * 0.16))
                if use_tol
                else max(sustain_rms_floor, peak_rms * 0.22)
            )
            fwd_cqt_floor = sustain_cqt_floor * (0.85 if use_tol else 1.0)

            if r_val >= fwd_rms_floor and c_val >= fwd_cqt_floor:
                if r_val > peak_rms:
                    peak_rms = r_val
                if (
                    onset_rel_set is not None
                    and cur_r in onset_rel_set
                    and (cur_r - r_start) >= min_sustained_hops
                    and r_val < peak_rms * 0.42
                ):
                    break
                r_end = cur_r + 1
            elif effective_max_dropouts > 0:
                # Check if this is a micro-dropout (1..effective_max_dropouts frames) that resumes after the gap
                bridged_fwd = False
                for gap in range(1, effective_max_dropouts + 1):
                    resume_r = cur_r + gap
                    if resume_r >= n_win:
                        break
                    if not np.all(can_use[cur_r : resume_r + 1]):
                        break
                    if (
                        float(rms_hops[resume_r]) >= fwd_rms_floor * 0.90
                        and float(cqt_hops[resume_r]) >= fwd_cqt_floor * 0.90
                    ):
                        if float(rms_hops[resume_r]) > peak_rms:
                            peak_rms = float(rms_hops[resume_r])
                        r_end = resume_r + 1
                        bridged_dropouts += gap
                        bridged_fwd = True
                        break
                if not bridged_fwd:
                    break
            else:
                break

        span_hops = r_end - r_start
        if span_hops <= 0:
            return False, r_start, r_end, 0, bridged_dropouts

        # ------------------------------------------------------------------
        # 3. Confidence Evaluation (Soft vs. Strict "Rule of 5" Gate)
        #    Count active frames `N_active` in `[r_start : r_end]` where both the
        #    bandpass RMS and CQT envelopes exceed the sustain gate:
        #      N_active = sum_{h=r_start}^{r_end - 1} I(E_rms[h] >= 0.82*theta_rms AND M_cqt[h] >= 0.85*theta_cqt)
        #    * When `USE_TOLERANCE=True`: passes if `N_active >= 5` (e.g. 3 active +
        #      1 dropout + 2 active = 5 active hops across a 6-hop span) OR if
        #      `span_hops >= 5` with at most `effective_max_dropouts` dropout frames.
        #    * When `USE_TOLERANCE=False`: `effective_max_dropouts == 0`, requiring
        #      `span_hops >= 5` strictly uninterrupted active hops.
        # ------------------------------------------------------------------
        rms_gate_mult = 0.82 if use_tol else 0.98
        cqt_gate_mult = 0.85 if use_tol else 0.98
        active_rms_mask = rms_hops[r_start:r_end] >= (sustain_rms_floor * rms_gate_mult)
        active_cqt_mask = cqt_hops[r_start:r_end] >= (sustain_cqt_floor * cqt_gate_mult)
        active_hops_count = int(np.sum(active_rms_mask & active_cqt_mask))
        if active_hops_count == 0 and span_hops >= 1:
            active_hops_count = 1

        if use_tol and effective_max_dropouts > 0:
            passed = (active_hops_count >= min_sustained_hops) or (
                span_hops >= min_sustained_hops
                and active_hops_count >= max(3, min_sustained_hops - effective_max_dropouts)
            )
        else:
            passed = (span_hops >= min_sustained_hops) and (active_hops_count >= min_sustained_hops)
        return passed, r_start, r_end, active_hops_count, bridged_dropouts

    @classmethod
    def _get_strict_bandpass_sos_table(cls, use_tolerance: Optional[bool] = None) -> Dict[int, np.ndarray]:
        """
        Precompute zero-phase Butterworth bandpass Second-Order Sections (SOS) filters
        around each hardcoded `C64_SID_FREQ_TABLE` pitch for Total Frequency Isolation:
          - When `USE_TOLERANCE = True`: uses Pitch Wobble (Vibrato) Allowance
            (`+/- 3.0%` or `+/- 0.50` semitones = `+/- 50 cents`:
            `f_low = fc * min(0.97, 2^(-0.50/12))`, `f_high = fc * max(1.03, 2^(+0.50/12))`).
          - When `USE_TOLERANCE = False`: uses the tighter 0%-wobble
            `+/- STRICT_BANDPASS_CENTS` (30 cents) passband
            (`f_low = fc * 2^(-30/1200)`, `f_high = fc * 2^(+30/1200)`).
        """
        use_tol = USE_TOLERANCE if use_tolerance is None else bool(use_tolerance)
        if use_tol and cls._TOLERANT_BANDPASS_SOS_CACHE is not None:
            return cls._TOLERANT_BANDPASS_SOS_CACHE
        if (not use_tol) and cls._STRICT_BANDPASS_SOS_CACHE is not None:
            return cls._STRICT_BANDPASS_SOS_CACHE

        sr = float(cls.SAMPLE_RATE)
        nyq_limit = sr * 0.465
        if use_tol:
            # Tolerant passband: union of +/- 3.0% linear wobble and +/- 0.50 semitones (+/- 50 cents)
            ratio_low = min(1.0 - cls.PITCH_WOBBLE_PCT, 2.0 ** (-cls.PITCH_WOBBLE_SEMITONES / 12.0))
            ratio_high = max(1.0 + cls.PITCH_WOBBLE_PCT, 2.0 ** (cls.PITCH_WOBBLE_SEMITONES / 12.0))
        else:
            # Strict passband (0% pitch wobble): +/- STRICT_BANDPASS_CENTS (30 cents, ~ +/- 1.7%).
            # This is only the quantization cell of the note itself, NOT a vibrato window.
            strict_ratio = 2.0 ** (cls.STRICT_BANDPASS_CENTS / 1200.0)
            ratio_low = 1.0 / strict_ratio
            ratio_high = strict_ratio

        # DSP Math:
        #   A 3rd-order digital Butterworth bandpass design (`N = 3`) produces 3 biquad
        #   Second-Order Sections (6 poles). When applied forward-and-backward via
        #   `scipy.signal.sosfiltfilt`, the effective transfer function is squared:
        #     |H_eff(j*omega)|^2 = |H_butter(j*omega)|^4 = 1 / (1 + ((omega^2 - omega_0^2) / (B * omega))^(2*N))^2
        #   yielding a zero-phase 12th-order (6th-order per cutoff edge, -36 dB/octave)
        #   brick-wall semitone isolator with zero group-delay phase distortion.
        table: Dict[int, np.ndarray] = {}
        for midi_n in range(cls.MIN_MIDI_NOTE, cls.MAX_MIDI_NOTE + 1):
            fc = cls._note_target_hz(midi_n)
            f_low = max(20.0, fc * ratio_low)
            f_high = min(nyq_limit, max(f_low * 1.02, fc * ratio_high))
            table[midi_n] = scipy_signal.butter(
                3, [f_low, f_high], btype="bandpass", fs=sr, output="sos"
            )
        if use_tol:
            cls._TOLERANT_BANDPASS_SOS_CACHE = table
        else:
            cls._STRICT_BANDPASS_SOS_CACHE = table
        return table

    @classmethod
    def _isolate_frequency_band_hops(
        cls,
        y_audio: np.ndarray,
        midi_note: int,
        hop_start: int,
        hop_end: int,
        hop_length: int,
        use_tolerance: Optional[bool] = None,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """
        Total Frequency Isolation:
        Apply the semitone Butterworth bandpass filter for `midi_note` to `y_audio` over
        `[hop_start : hop_end]`, muting all other frequencies in the track, and return
        `(hop_rms_envelope, isolated_waveform)`.
        """
        s0 = max(0, int(hop_start) * hop_length)
        s1 = min(len(y_audio), int(hop_end) * hop_length)
        n_hops = max(0, (s1 - s0) // hop_length)
        if n_hops < 2 or (s1 - s0) < hop_length * 2:
            return np.zeros(max(1, hop_end - hop_start), dtype=np.float64), np.zeros(0, dtype=np.float64)

        sos_table = cls._get_strict_bandpass_sos_table(use_tolerance=use_tolerance)
        sos = sos_table.get(midi_note)
        if sos is None:
            return np.zeros(max(1, hop_end - hop_start), dtype=np.float64), np.zeros(0, dtype=np.float64)
        seg = np.nan_to_num(y_audio[s0 : s0 + n_hops * hop_length], nan=0.0, posinf=0.0, neginf=0.0)
        if len(seg) <= 24:
            return np.zeros(max(1, hop_end - hop_start), dtype=np.float64), np.zeros(0, dtype=np.float64)
        try:
            # Zero-phase forward-backward IIR filtering preserves exact onset/offset sample phase
            isolated = scipy_signal.sosfiltfilt(sos, seg)
            isolated = np.nan_to_num(isolated, nan=0.0, posinf=0.0, neginf=0.0)
            hop_frames = isolated.reshape(n_hops, hop_length)
            hop_rms = np.sqrt(np.maximum(0.0, np.mean(hop_frames * hop_frames, axis=1)))
            return hop_rms, isolated
        except Exception:
            return np.zeros(max(1, hop_end - hop_start), dtype=np.float64), np.zeros(0, dtype=np.float64)

    @staticmethod
    def _subtract_isolated_band_from_audio(
        y_audio: np.ndarray,
        isolated_wave: np.ndarray,
        start_sample: int,
        scale: float = 1.0,
    ) -> None:
        """
        Subtract an isolated frequency band waveform `isolated_wave` from `y_audio`
        starting at `start_sample` with a smooth 64-sample raised-cosine boundary taper.
        """
        s0 = max(0, int(start_sample))
        s1 = min(len(y_audio), s0 + len(isolated_wave))
        n_sub = s1 - s0
        if n_sub <= 0:
            return
        sub_seg = isolated_wave[:n_sub].copy() * float(scale)
        # Apply a 64-sample (4ms @ 16kHz) Hann half-window taper at both boundaries:
        #   w[n] = 0.5 * (1 - cos(pi * n / L_fade)),  n in [0 .. L_fade - 1]
        # Since `isolated_wave` was filtered with zero-phase `sosfiltfilt`, its phase
        # aligns sample-for-sample with `y_audio[s0:s1]`, so time-domain subtraction
        # cancels the locked note's energy without introducing click transients.
        fade = min(64, n_sub // 4)
        if fade > 4:
            win = 0.5 * (1.0 - np.cos(np.pi * np.arange(fade, dtype=np.float64) / float(fade)))
            sub_seg[:fade] *= win
            sub_seg[-fade:] *= win[::-1]
        y_audio[s0:s1] -= sub_seg

    @classmethod
    def warm_up_caches(cls) -> None:
        """Pre-warm strict and tolerant Butterworth SOS filter caches during background boot."""
        cls._get_strict_bandpass_sos_table(use_tolerance=False)
        cls._get_strict_bandpass_sos_table(use_tolerance=True)

    @staticmethod
    def midi_note_to_name(note: int) -> str:
        safe_n = max(0, min(127, int(note)))
        entry = C64_SID_FREQ_TABLE.get(safe_n)
        if entry is not None:
            return str(entry.get("note_name", f"{_NOTE_NAMES[safe_n % 12]}{(safe_n // 12) - 1}"))
        octave = (safe_n // 12) - 1
        return f"{_NOTE_NAMES[safe_n % 12]}{octave}"

    @classmethod
    def _fallback_sid_entry(cls, midi_note: int) -> Dict[str, Any]:
        safe_n = max(0, min(127, int(midi_note)))
        et_hz = 440.0 * (2.0 ** ((safe_n - 69.0) / 12.0))
        reg = max(0, min(0xFFFF, int(round(et_hz * SID_PHASE_ACCUM / SID_PAL_CLOCK_HZ))))
        return {
            "midi_note": safe_n,
            "note_name": cls.midi_note_to_name(safe_n),
            "sid_reg": reg,
            "sid_hz": round((reg * SID_PAL_CLOCK_HZ) / SID_PHASE_ACCUM, 4),
            "et_hz": round(et_hz, 4),
        }

    @classmethod
    def match_freq_to_sid_table(cls, freq_hz: float) -> Tuple[int, int, float, float]:
        """
        Match an arbitrary frequency in Hz to the closest entry in the hardcoded
        `C64_SID_FREQ_TABLE` (`MIDI 21..108`), returning:
          `(midi_note, sid_reg, sid_hz, cents_deviation)`
        """
        if (not math.isfinite(freq_hz)) or freq_hz <= 0.0:
            entry = C64_SID_FREQ_TABLE.get(cls.MIN_MIDI_NOTE) or cls._fallback_sid_entry(cls.MIN_MIDI_NOTE)
            return cls.MIN_MIDI_NOTE, int(entry.get("sid_reg", 0x01D4)), float(entry.get("sid_hz", 27.5)), 0.0

        best_note = cls.MIN_MIDI_NOTE
        best_cents = 1e9
        for midi_n in range(cls.MIN_MIDI_NOTE, cls.MAX_MIDI_NOTE + 1):
            shz = max(1e-6, cls._note_target_hz(midi_n))
            cents = abs(1200.0 * math.log2(freq_hz / shz))
            if cents < best_cents:
                best_cents = cents
                best_note = midi_n
        entry = C64_SID_FREQ_TABLE.get(best_note) or cls._fallback_sid_entry(best_note)
        return best_note, int(entry.get("sid_reg", 0)), float(entry.get("sid_hz", cls._note_target_hz(best_note))), best_cents

    @classmethod
    def decode_audio_mono(
        cls,
        input_audio_path: str,
        max_duration_sec: float = 120.0,
        progress_cb: ProgressCallback = None,
    ) -> Tuple[bool, List[float], str]:
        """
        Stage 1 (File Parsing): Decode modern audio file (`.flac`, `.wav`, `.mp3`, etc.)
        to normalized [-1.0, 1.0] mono PCM samples at `cls.SAMPLE_RATE` Hz.
        """
        if not input_audio_path or not os.path.isfile(input_audio_path):
            return False, [], f"Audio file not found: '{input_audio_path}'."
        if progress_cb:
            progress_cb(0.06, f"Stage 1/4: File Parsing — Opening '{os.path.basename(input_audio_path)}'...")

        target_sr = cls.SAMPLE_RATE
        safe_max_dur = max(0.1, float(max_duration_sec) if math.isfinite(max_duration_sec) else 120.0)
        if shutil.which("ffmpeg") is not None:
            if progress_cb:
                progress_cb(0.12, f"Stage 1/4: File Parsing — Decoding audio stream via FFmpeg @ {target_sr // 1000} kHz...")
            cmd = [
                "ffmpeg", "-v", "error", "-nostdin",
                "-i", input_audio_path,
                "-t", f"{safe_max_dur:.1f}",
                "-ac", "1", "-ar", str(target_sr),
                "-f", "s16le", "pipe:1",
            ]
            try:
                res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=60)
                if res.returncode == 0 and len(res.stdout) >= 640:
                    n_bytes = (len(res.stdout) // 2) * 2
                    arr_i16 = np.frombuffer(res.stdout[:n_bytes], dtype="<i2")
                    samples = np.nan_to_num(arr_i16.astype(np.float64) / 32768.0, nan=0.0, posinf=1.0, neginf=-1.0).tolist()
                    dur = len(samples) / float(target_sr)
                    if progress_cb:
                        progress_cb(0.24, f"Stage 1/4: File Parsing — Decoded {dur:.1f}s ({len(samples):,} samples).")
                    return True, samples, f"Decoded {dur:.1f}s via FFmpeg @ {target_sr} Hz mono."
            except Exception:
                pass

        try:
            with wave.open(input_audio_path, "rb") as wf:
                sr = max(1, int(wf.getframerate() or 48000))
                nch = max(1, int(wf.getnchannels()))
                sw = wf.getsampwidth()
                max_frames = int(min(wf.getnframes(), sr * safe_max_dur))
                raw = wf.readframes(max_frames)
            if sw == 2 and len(raw) >= 2 * nch:
                n_bytes = (len(raw) // (2 * nch)) * (2 * nch)
                arr_i16 = np.frombuffer(raw[:n_bytes], dtype="<i2").astype(np.float64) / 32768.0
                mono_np = arr_i16[::nch] if nch > 1 else arr_i16
                if sr == target_sr or mono_np.size == 0:
                    samples = np.nan_to_num(mono_np, nan=0.0, posinf=1.0, neginf=-1.0).tolist()
                else:
                    out_len = max(1, int(len(mono_np) * target_sr / float(sr)))
                    idx = np.linspace(0.0, float(len(mono_np) - 1), num=out_len)
                    samples = np.nan_to_num(np.interp(idx, np.arange(len(mono_np), dtype=np.float64), mono_np), nan=0.0).tolist()
                dur = len(samples) / float(target_sr)
                if progress_cb:
                    progress_cb(0.24, f"Stage 1/4: File Parsing — Decoded {dur:.1f}s via native WAV parser.")
                return True, samples, f"Decoded {dur:.1f}s via native WAV reader @ {target_sr} Hz."
        except Exception as e:
            return False, [], f"Failed to decode audio '{input_audio_path}': {e}"

        return False, [], f"Unable to decode '{input_audio_path}'."

    @classmethod
    def _probe_audio_channel_count(cls, input_audio_path: str) -> Optional[int]:
        """Inspect native stream channel count via wave header or `ffprobe` when available."""
        ext = os.path.splitext(input_audio_path)[1].lower()
        if ext == ".wav":
            try:
                with wave.open(input_audio_path, "rb") as wf:
                    return int(wf.getnchannels())
            except Exception:
                pass
        if shutil.which("ffprobe") is not None:
            try:
                res = subprocess.run(
                    [
                        "ffprobe", "-v", "error", "-select_streams", "a:0",
                        "-show_entries", "stream=channels",
                        "-of", "default=nokey=1:noprint_wrappers=1",
                        input_audio_path,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=10,
                )
                txt = res.stdout.decode("utf-8", errors="ignore").strip().splitlines()
                if res.returncode == 0 and txt:
                    ch = int(txt[0].strip())
                    if ch >= 1:
                        return ch
            except Exception:
                pass
        return None

    @classmethod
    def decode_audio_stereo(
        cls,
        input_audio_path: str,
        max_duration_sec: float = 120.0,
        progress_cb: ProgressCallback = None,
    ) -> Tuple[bool, List[float], List[float], str]:
        """
        Stage 1 (File Parsing): Decode modern audio (`.flac`, `.wav`, `.mp3`, etc.)
        at `cls.SAMPLE_RATE` Hz into normalized [-1.0, 1.0] PCM buffers.
        Returns `(ok, left_samples, right_samples, status_msg)` where `right_samples`
        is populated for stereo (`>= 2` channels) and empty `[]` for mono sources.
        """
        if not input_audio_path or not os.path.isfile(input_audio_path):
            return False, [], [], f"Audio file not found: '{input_audio_path}'."
        if progress_cb:
            progress_cb(0.06, f"Stage 1/4: File Parsing — Opening '{os.path.basename(input_audio_path)}'...")

        target_sr = cls.SAMPLE_RATE
        safe_max_dur = max(0.1, float(max_duration_sec) if math.isfinite(max_duration_sec) else 120.0)
        src_channels = cls._probe_audio_channel_count(input_audio_path)

        if shutil.which("ffmpeg") is not None:
            if progress_cb:
                progress_cb(
                    0.12,
                    f"Stage 1/4: File Parsing — Decoding audio stream via FFmpeg @ {target_sr // 1000} kHz...",
                )
            req_ch = "1" if src_channels == 1 else "2"
            cmd = [
                "ffmpeg", "-v", "error", "-nostdin",
                "-i", input_audio_path,
                "-t", f"{safe_max_dur:.1f}",
                "-ac", req_ch, "-ar", str(target_sr),
                "-f", "s16le", "pipe:1",
            ]
            try:
                res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=60)
                if res.returncode == 0 and len(res.stdout) >= 640:
                    if req_ch == "1":
                        n_bytes = (len(res.stdout) // 2) * 2
                        arr_i16 = np.frombuffer(res.stdout[:n_bytes], dtype="<i2")
                        left = np.nan_to_num(arr_i16.astype(np.float64) / 32768.0, nan=0.0, posinf=1.0, neginf=-1.0).tolist()
                        dur = len(left) / float(target_sr)
                        if progress_cb:
                            progress_cb(0.24, f"Stage 1/4: File Parsing — Decoded {dur:.1f}s ({len(left):,} mono samples).")
                        return True, left, [], f"Decoded {dur:.1f}s via FFmpeg @ {target_sr} Hz mono."

                    n_bytes = (len(res.stdout) // 4) * 4
                    arr_i16 = np.frombuffer(res.stdout[:n_bytes], dtype="<i2")
                    l_i16 = arr_i16[0::2]
                    r_i16 = arr_i16[1::2]
                    is_mono_dup = src_channels is None and len(l_i16) > 0 and bool(np.max(np.abs(l_i16.astype(np.int32) - r_i16.astype(np.int32))) <= 1)
                    left = np.nan_to_num(l_i16.astype(np.float64) / 32768.0, nan=0.0, posinf=1.0, neginf=-1.0).tolist()
                    dur = len(left) / float(target_sr)
                    if is_mono_dup:
                        if progress_cb:
                            progress_cb(0.24, f"Stage 1/4: File Parsing — Decoded {dur:.1f}s ({len(left):,} mono samples).")
                        return True, left, [], f"Decoded {dur:.1f}s via FFmpeg @ {target_sr} Hz mono."
                    right = np.nan_to_num(r_i16.astype(np.float64) / 32768.0, nan=0.0, posinf=1.0, neginf=-1.0).tolist()
                    if progress_cb:
                        progress_cb(0.24, f"Stage 1/4: File Parsing — Decoded {dur:.1f}s stereo ({len(left):,} L/R pairs).")
                    return True, left, right, f"Decoded {dur:.1f}s via FFmpeg @ {target_sr} Hz stereo (independent L/R)."
            except Exception:
                pass

        try:
            with wave.open(input_audio_path, "rb") as wf:
                sr = wf.getframerate() or 48000
                nch = max(1, wf.getnchannels())
                sw = wf.getsampwidth()
                max_frames = int(min(wf.getnframes(), sr * max_duration_sec))
                raw = wf.readframes(max_frames)
            if sw == 2:
                n_bytes = (len(raw) // (2 * nch)) * (2 * nch)
                arr_i16 = np.frombuffer(raw[:n_bytes], dtype="<i2").astype(np.float64) / 32768.0

                def _resample_np(ch_arr: np.ndarray) -> List[float]:
                    if sr == target_sr or len(ch_arr) == 0:
                        return ch_arr.tolist()
                    out_len = max(1, int(len(ch_arr) * target_sr / float(sr)))
                    idx = np.linspace(0.0, float(len(ch_arr) - 1), num=out_len)
                    return np.interp(idx, np.arange(len(ch_arr), dtype=np.float64), ch_arr).tolist()

                left = _resample_np(arr_i16[0::nch])
                dur = len(left) / float(target_sr)
                if nch >= 2:
                    right = _resample_np(arr_i16[1::nch])
                    if progress_cb:
                        progress_cb(0.24, f"Stage 1/4: File Parsing — Decoded {dur:.1f}s stereo via native WAV parser.")
                    return True, left, right, f"Decoded {dur:.1f}s via native WAV reader @ {target_sr} Hz stereo ({nch}ch L/R)."
                if progress_cb:
                    progress_cb(0.24, f"Stage 1/4: File Parsing — Decoded {dur:.1f}s via native WAV parser.")
                return True, left, [], f"Decoded {dur:.1f}s via native WAV reader @ {target_sr} Hz mono."
        except Exception as e:
            return False, [], [], f"Failed to decode audio '{input_audio_path}': {e}"

        return False, [], [], f"Unable to decode '{input_audio_path}'."

    @classmethod
    def merge_stereo_midi_events(
        cls,
        left_events: List[MIDINoteEvent],
        right_events: List[MIDINoteEvent],
        total_pal_frames: int = 15000,
    ) -> List[MIDINoteEvent]:
        """
        Mathematically merge independently extracted Left and Right `MIDINoteEvent` arrays
        into a single chronologically sorted polyphonic master timeline (interval-union on
        overlapping same-pitch L/R notes and <=1-frame coincident stereo drum hits; all
        distinct polyphonic notes, harmonies, vocals, and stereo echoes are preserved).
        """
        max_f = max(1, int(total_pal_frames))
        by_pitch: Dict[int, List[MIDINoteEvent]] = {}
        perc_list: List[MIDINoteEvent] = []

        for src in (left_events, right_events):
            for ev in src:
                copy_ev = MIDINoteEvent(
                    note=ev.note,
                    velocity=ev.velocity,
                    start_frame=max(0, int(ev.start_frame)),
                    end_frame=min(max_f, max(int(ev.start_frame) + 1, int(ev.end_frame))),
                    channel=ev.channel,
                    role=ev.role,
                    layer=ev.layer,
                    is_octave_stack=ev.is_octave_stack,
                    extraction_pass=ev.extraction_pass,
                    priority_score=ev.priority_score,
                )
                if copy_ev.role == "percussion":
                    perc_list.append(copy_ev)
                else:
                    by_pitch.setdefault(copy_ev.note, []).append(copy_ev)

        merged_pitched: List[MIDINoteEvent] = []
        for _midi_n, plist in by_pitch.items():
            plist.sort(key=lambda e: (e.start_frame, e.end_frame, -e.velocity))
            acc: List[MIDINoteEvent] = []
            for ev in plist:
                if acc and ev.start_frame < acc[-1].end_frame:
                    prev = acc[-1]
                    prev.end_frame = max(prev.end_frame, ev.end_frame)
                    prev.velocity = min(127, max(prev.velocity, ev.velocity))
                    prev.layer = min(prev.layer, ev.layer)
                    prev.extraction_pass = min(prev.extraction_pass, ev.extraction_pass)
                    prev.is_octave_stack = prev.is_octave_stack or ev.is_octave_stack
                    prev.priority_score = max(prev.priority_score, ev.priority_score)
                else:
                    acc.append(ev)
            merged_pitched.extend(acc)

        merged_perc: List[MIDINoteEvent] = []
        perc_list.sort(key=lambda e: (e.start_frame, -e.velocity))
        for pev in perc_list:
            if merged_perc and (pev.start_frame - merged_perc[-1].start_frame) <= 1:
                prev_p = merged_perc[-1]
                prev_p.velocity = min(127, max(prev_p.velocity, pev.velocity))
                prev_p.end_frame = max(prev_p.end_frame, pev.end_frame)
            else:
                merged_perc.append(pev)

        master = merged_pitched + merged_perc
        master.sort(
            key=lambda e: (
                e.start_frame,
                e.end_frame,
                0 if e.role != "percussion" else 1,
                e.channel,
                -e.velocity,
                e.note,
            )
        )
        return master

    @classmethod
    def extract_stereo_audio_to_midi_events(
        cls,
        input_audio_path: str,
        max_duration_sec: float = 120.0,
        max_polyphony: int = 6,
        progress_cb: ProgressCallback = None,
        legato_gap_ms: float = DEFAULT_LEGATO_GAP_MS,
        min_blip_ms: float = DEFAULT_MIN_BLIP_MS,
        max_iterations: int = DEFAULT_MAX_LOOPS,
        intermediate_midi_dir: Optional[str] = None,
        use_tolerance: Optional[bool] = None,
        random_seed: Optional[int] = None,
        omni_mode: bool = False,
    ) -> Tuple[bool, List[MIDINoteEvent], int, Dict[str, Any], Dict[str, Any], List[str], str]:
        """
        Shared Stages 1-3 stereo/mono ingest pipeline returning full UN-CULLED polyphonic
        `MIDINoteEvent` objects:
          - For stereo audio, Left and Right channels are processed completely
            independently through `SIDAudioPreprocessor.preprocess_for_sid` and
            `MIDITranscriber.extract_midi_events_from_samples` (`cull_to_3_voices=False`),
            then mathematically merged via `merge_stereo_midi_events`.
          - For mono audio, the single channel is processed cleanly (`cull_to_3_voices=False`).
        """
        ok, left_samples, right_samples, dec_msg = cls.decode_audio_stereo(
            input_audio_path, max_duration_sec=max_duration_sec, progress_cb=progress_cb
        )
        if not ok or not left_samples:
            return False, [], 0, {"error": dec_msg}, {}, [], dec_msg

        is_stereo = bool(right_samples)

        def _scaled_cb(ch_tag: str, lo: float, hi: float) -> ProgressCallback:
            if progress_cb is None:
                return None

            def _inner(frac: float, msg: str) -> None:
                mapped = lo + max(0.0, min(1.0, (float(frac) - 0.25) / 0.55)) * (hi - lo)
                progress_cb(max(0.0, min(0.99, mapped)), f"{ch_tag} {msg}")

            return _inner

        if not is_stereo:
            filt, tenv, spread_info, filter_logs = SIDAudioPreprocessor.preprocess_for_sid(
                left_samples, sample_rate=cls.SAMPLE_RATE, progress_cb=progress_cb, omni_mode=omni_mode
            )
            events, total_frames, stats = cls.extract_midi_events_from_samples(
                filt,
                max_polyphony=max(3, int(max_polyphony)),
                transient_env=tenv,
                tempo_profile=spread_info.get("tempo_profile", "moderate"),
                progress_cb=progress_cb,
                run_preprocess_if_needed=False,
                legato_gap_ms=legato_gap_ms,
                min_blip_ms=min_blip_ms,
                max_iterations=max_iterations,
                intermediate_midi_dir=intermediate_midi_dir,
                use_tolerance=use_tolerance,
                random_seed=random_seed,
                omni_mode=omni_mode,
                cull_to_3_voices=False,
            )
            stats["stereo_mode"] = False
            stats["left_note_count"] = len(events)
            stats["right_note_count"] = 0
            return True, events, total_frames, stats, spread_info, filter_logs, dec_msg

        # Stereo mode: Left and Right channels run completely independently
        cb_l = _scaled_cb("[L]", 0.25, 0.52)
        cb_r = _scaled_cb("[R]", 0.52, 0.79)
        inter_l = os.path.join(intermediate_midi_dir, "left") if intermediate_midi_dir else None
        inter_r = os.path.join(intermediate_midi_dir, "right") if intermediate_midi_dir else None

        filt_l, tenv_l, spread_l, flogs_l = SIDAudioPreprocessor.preprocess_for_sid(
            left_samples, sample_rate=cls.SAMPLE_RATE, progress_cb=cb_l, omni_mode=omni_mode
        )
        evs_l, frames_l, stats_l = cls.extract_midi_events_from_samples(
            filt_l,
            max_polyphony=max(3, int(max_polyphony)),
            transient_env=tenv_l,
            tempo_profile=spread_l.get("tempo_profile", "moderate"),
            progress_cb=cb_l,
            run_preprocess_if_needed=False,
            legato_gap_ms=legato_gap_ms,
            min_blip_ms=min_blip_ms,
            max_iterations=max_iterations,
            intermediate_midi_dir=inter_l,
            use_tolerance=use_tolerance,
            random_seed=random_seed,
            omni_mode=omni_mode,
            cull_to_3_voices=False,
        )

        filt_r, tenv_r, spread_r, flogs_r = SIDAudioPreprocessor.preprocess_for_sid(
            right_samples, sample_rate=cls.SAMPLE_RATE, progress_cb=cb_r, omni_mode=omni_mode
        )
        evs_r, frames_r, stats_r = cls.extract_midi_events_from_samples(
            filt_r,
            max_polyphony=max(3, int(max_polyphony)),
            transient_env=tenv_r,
            tempo_profile=spread_r.get("tempo_profile", "moderate"),
            progress_cb=cb_r,
            run_preprocess_if_needed=False,
            legato_gap_ms=legato_gap_ms,
            min_blip_ms=min_blip_ms,
            max_iterations=max_iterations,
            intermediate_midi_dir=inter_r,
            use_tolerance=use_tolerance,
            random_seed=random_seed,
            omni_mode=omni_mode,
            cull_to_3_voices=False,
        )

        total_frames = max(frames_l, frames_r)
        if total_frames < 1:
            return False, [], 0, {"total_frames": 0, "note_count": 0}, spread_l, flogs_l + flogs_r, dec_msg

        merged_events = cls.merge_stereo_midi_events(evs_l, evs_r, total_pal_frames=total_frames)
        filter_logs = [f"[L] {ln}" for ln in flogs_l] + [f"[R] {ln}" for ln in flogs_r]
        iter_logs = (
            [f"[L] {ln.strip()}" for ln in stats_l.get("iteration_logs", [])]
            + [f"[R] {ln.strip()}" for ln in stats_r.get("iteration_logs", [])]
            + [
                f"[+] Stereo Timeline Merge: Left={len(evs_l)} + Right={len(evs_r)} "
                f"-> {len(merged_events)} chronologically sorted un-culled notes."
            ]
        )
        pitched_merged = [e for e in merged_events if e.role != "percussion"]
        avg_note_ms = float(np.mean([e.duration_frames * 20.0 for e in pitched_merged])) if pitched_merged else 0.0

        combined_stats: Dict[str, Any] = {
            **stats_l,
            "stereo_mode": True,
            "left_note_count": len(evs_l),
            "right_note_count": len(evs_r),
            "left_iterations": stats_l.get("recursive_iterations", 0),
            "right_iterations": stats_r.get("recursive_iterations", 0),
            "left_stop_reason": stats_l.get("sweep2_stop_reason", "done"),
            "right_stop_reason": stats_r.get("sweep2_stop_reason", "done"),
            "total_frames": total_frames,
            "duration_sec": total_frames / 50.0,
            "note_count": len(merged_events),
            "hpss_percussive_onsets": stats_l.get("hpss_percussive_onsets", 0) + stats_r.get("hpss_percussive_onsets", 0),
            "strict_sweep_notes": stats_l.get("strict_sweep_notes", 0) + stats_r.get("strict_sweep_notes", 0),
            "wide_net_notes": stats_l.get("wide_net_notes", 0) + stats_r.get("wide_net_notes", 0),
            "hdr_min_db_start": -40.0,
            "hdr_min_db_end": min(stats_l.get("hdr_min_db_end", -40.0), stats_r.get("hdr_min_db_end", -40.0)),
            "recursive_iterations": max(stats_l.get("recursive_iterations", 0), stats_r.get("recursive_iterations", 0)),
            "gained_history": {
                "L": stats_l.get("gained_history", []),
                "R": stats_r.get("gained_history", []),
            },
            "sweep2_stop_reason": (
                f"L:{stats_l.get('sweep2_stop_reason', 'done')}, R:{stats_r.get('sweep2_stop_reason', 'done')}"
            ),
            "residual_energy_ratio": min(
                float(stats_l.get("residual_energy_ratio", 1.0)),
                float(stats_r.get("residual_energy_ratio", 1.0)),
            ),
            "cumulative_raw_notes": stats_l.get("cumulative_raw_notes", 0) + stats_r.get("cumulative_raw_notes", 0),
            "combined_before_cull": len(merged_events),
            "culled_notes_dropped": 0,
            "merged_legato_gaps": stats_l.get("merged_legato_gaps", 0) + stats_r.get("merged_legato_gaps", 0),
            "legato_merged_notes": stats_l.get("legato_merged_notes", 0) + stats_r.get("legato_merged_notes", 0),
            "eliminated_blips": stats_l.get("eliminated_blips", 0) + stats_r.get("eliminated_blips", 0),
            "blip_notes_removed": stats_l.get("blip_notes_removed", 0) + stats_r.get("blip_notes_removed", 0),
            "bridged_dropout_frames": stats_l.get("bridged_dropout_frames", 0) + stats_r.get("bridged_dropout_frames", 0),
            "stacked_octaves": stats_l.get("stacked_octaves", 0) + stats_r.get("stacked_octaves", 0),
            "lead_notes": sum(1 for e in merged_events if e.role == "lead"),
            "harmony_notes": sum(1 for e in merged_events if e.role == "harmony"),
            "bass_notes": sum(1 for e in merged_events if e.role == "bass"),
            "percussion_notes": sum(1 for e in merged_events if e.role == "percussion"),
            "avg_note_duration_ms": round(avg_note_ms, 1),
            "iteration_logs": iter_logs,
        }
        return True, merged_events, total_frames, combined_stats, spread_l, filter_logs, dec_msg

    @classmethod
    def synthesize_midi_comparison_waveform(
        cls,
        events: List[MIDINoteEvent],
        total_pal_frames: int,
        sample_rate: int = 16000,
    ) -> np.ndarray:
        """
        Step 2 — Synthesis Comparison (The Reality Check):
        Programmatically generate a dummy synthesized waveform of the extracted MIDI
        notes using basic sine + band-limited square waves matching the extracted
        pitches (`C64_SID_FREQ_TABLE[note]['sid_hz']`), onsets (`start_frame`), and
        offsets (`end_frame`).
        """
        frame_samples = cls.FRAME_SAMPLES
        total_samples = max(frame_samples, int(total_pal_frames) * frame_samples)
        y_synth = np.zeros(total_samples, dtype=np.float64)
        sr_f = float(sample_rate)
        nyq_hz = min(float(SIDAudioPreprocessor.SID_TREBLE_CUTOFF_HZ), sr_f * 0.45)

        for ev in events:
            if ev.role == "percussion":
                continue
            s0 = max(0, int(ev.start_frame) * frame_samples)
            s1 = min(total_samples, int(ev.end_frame) * frame_samples)
            n_len = s1 - s0
            if n_len < 32:
                continue

            f0 = float(ev.freq_hz)
            if f0 <= 0.0:
                continue

            # DSP Math (Fourier Series of a Hybrid Sine + Band-Limited Square Wave):
            #   An ideal square wave has odd Fourier harmonics `sum_{k=1,3,5,...} (1/k) * sin(2*pi*k*f0*t)`.
            #   To match both fundamental-heavy instruments and overtone-rich instruments in
            #   the CQT/STFT domain without aliasing above `nyq_hz` (2093 Hz SID ceiling), we
            #   synthesize a weighted fundamental + truncated odd-harmonic series (k = 1, 3, 5):
            #     s(t) = 0.72 * sin(phi(t)) + (0.28 / 3) * sin(3 * phi(t)) + (0.28 / 5) * sin(5 * phi(t))
            #   where `phi(t) = 2 * pi * f0 * t`.
            t = np.arange(n_len, dtype=np.float64) / sr_f
            phase = 2.0 * math.pi * f0 * t
            tone = 0.72 * np.sin(phase)
            if (3.0 * f0) <= nyq_hz:
                tone += (0.28 / 3.0) * np.sin(3.0 * phase)
            if (5.0 * f0) <= nyq_hz:
                tone += (0.28 / 5.0) * np.sin(5.0 * phase)

            # Smooth raised-cosine attack/release envelope at note onset & offset
            # to suppress spectral splatter (sidelobes) in the synthesized CQT/STFT
            fade = min(96, n_len // 4)
            if fade > 4:
                win = 0.5 * (1.0 - np.cos(np.pi * np.arange(fade, dtype=np.float64) / float(fade)))
                tone[:fade] *= win
                tone[-fade:] *= win[::-1]

            amp = (max(20, min(127, int(ev.velocity))) / 127.0) * 0.25
            y_synth[s0:s1] += amp * tone

        return y_synth

    @classmethod
    def apply_legato_smoothing(
        cls,
        events: List[MIDINoteEvent],
        legato_gap_ms: float = 80.0,
        min_blip_ms: float = 30.0,
        total_pal_frames: int = 15000,
        enforce_3_voice_cap: bool = False,
    ) -> Tuple[List[MIDINoteEvent], Dict[str, int]]:
        """
        Legato Note Smoothing (Fixing Fragmented Notes):
          1. Same-Pitch Gap Merging:
             If two notes of the exact same pitch (`note`) are separated by a gap of
             `<= legato_gap_ms` (default 80ms, tweakable in GUI settings across 0-300ms),
             merge them into a single, continuous, sustained note.
          2. Microscopic Blip Elimination:
             Eliminate any microscopic "blip" notes shorter than `min_blip_ms`
             (default 30ms, tweakable in GUI settings) as false-positive transient noise.
        """
        max_f = max(1, min(int(total_pal_frames), 15000))
        if not events:
            return [], {
                "merged_legato_gaps": 0,
                "legato_merged_notes": 0,
                "eliminated_blips": 0,
                "blip_notes_removed": 0,
            }

        # DSP Math (50 Hz PAL Frame Quantization):
        #   Each PAL video frame spans `T_pal = 1000 ms / 50 Hz = 20.0 ms` (320 samples @ 16 kHz).
        #   Converting millisecond smoothing parameters to discrete PAL frame counts:
        #     G_max = round(legato_gap_ms / 20.0)   (e.g., 80 ms -> 4 PAL frames)
        #     D_min = ceil(min_blip_ms / 20.0)      (e.g., 30 ms -> 2 PAL frames = 40 ms)
        max_gap_frames = max(0, int(round(max(0.0, float(legato_gap_ms)) / 20.0)))
        min_blip_frames = max(1, int(math.ceil(max(0.0, float(min_blip_ms)) / 20.0)))

        by_pitch: Dict[int, List[MIDINoteEvent]] = {}
        perc_events: List[MIDINoteEvent] = []
        for ev in events:
            if ev.role == "percussion":
                perc_events.append(ev)
            else:
                by_pitch.setdefault(ev.note, []).append(ev)

        # Optional frame occupancy map when enforcing strict 3-voice cap during post-cull gap bridging
        frame_occ = np.zeros(max_f, dtype=np.int32)
        if enforce_3_voice_cap:
            for p_list in by_pitch.values():
                for ev in p_list:
                    s = max(0, ev.start_frame)
                    e = min(max_f, ev.end_frame)
                    if e > s:
                        frame_occ[s:e] += 1

        merged_gaps_count = 0
        eliminated_blips_count = 0
        smoothed_pitched: List[MIDINoteEvent] = []

        for _midi_n, p_list in by_pitch.items():
            p_list.sort(key=lambda e: (e.start_frame, e.extraction_pass, e.layer, -e.end_frame))
            merged: List[MIDINoteEvent] = []
            for ev in p_list:
                s_cur = max(0, ev.start_frame)
                e_cur = min(max_f, ev.end_frame)
                if e_cur <= s_cur:
                    continue
                if merged:
                    prev = merged[-1]
                    # Temporal gap in PAL frames between consecutive notes of identical MIDI pitch:
                    #   gap_frames = start(ev_i) - end(ev_{i-1})
                    #   If gap_frames <= G_max (including overlapping/adjacent intervals where gap_frames <= 0),
                    #   coalesce into `[start(ev_{i-1}), max(end(ev_{i-1}), end(ev_i))]`.
                    gap_frames = s_cur - prev.end_frame
                    if gap_frames <= max_gap_frames:
                        can_bridge = True
                        if enforce_3_voice_cap and gap_frames > 0:
                            gap_slice = frame_occ[prev.end_frame : s_cur]
                            if len(gap_slice) > 0 and int(np.max(gap_slice)) >= 3:
                                can_bridge = False
                        if can_bridge:
                            if enforce_3_voice_cap and gap_frames > 0:
                                frame_occ[prev.end_frame : s_cur] += 1
                            if gap_frames > 0:
                                merged_gaps_count += 1
                            prev.end_frame = max(prev.end_frame, e_cur)
                            prev.velocity = max(prev.velocity, ev.velocity)
                            prev.layer = min(prev.layer, ev.layer)
                            prev.extraction_pass = min(prev.extraction_pass, ev.extraction_pass)
                            prev.is_octave_stack = prev.is_octave_stack or ev.is_octave_stack
                            prev.priority_score = max(prev.priority_score, ev.priority_score)
                            continue
                merged.append(
                    MIDINoteEvent(
                        note=ev.note,
                        velocity=ev.velocity,
                        start_frame=s_cur,
                        end_frame=e_cur,
                        channel=ev.channel,
                        role=ev.role,
                        layer=ev.layer,
                        is_octave_stack=ev.is_octave_stack,
                        extraction_pass=ev.extraction_pass,
                        priority_score=ev.priority_score,
                    )
                )

            # Filter out microscopic blip notes shorter than min_blip_ms (D_min frames)
            for m_ev in merged:
                if m_ev.duration_frames < min_blip_frames:
                    eliminated_blips_count += 1
                    if enforce_3_voice_cap:
                        frame_occ[m_ev.start_frame : m_ev.end_frame] = np.maximum(
                            0, frame_occ[m_ev.start_frame : m_ev.end_frame] - 1
                        )
                else:
                    smoothed_pitched.append(m_ev)

        # Keep percussion events only when voice slots are available
        kept_perc: List[MIDINoteEvent] = []
        for pev in perc_events:
            kept_perc.append(pev)   # HPSS drum hits are never culled by the pitched 3-voice cap

        out_events = smoothed_pitched + kept_perc
        out_events.sort(
            key=lambda e: (
                e.start_frame,
                0 if e.role != "percussion" else 1,
                -e.priority_score,
                e.layer,
                -e.note,
            )
        )
        return out_events, {
            "merged_legato_gaps": merged_gaps_count,
            "legato_merged_notes": merged_gaps_count,
            "eliminated_blips": eliminated_blips_count,
            "blip_notes_removed": eliminated_blips_count,
        }

    @classmethod
    def compute_closed_loop_residual(
        cls,
        y_orig: np.ndarray,
        cqt_orig_mag: np.ndarray,
        initial_events: List[MIDINoteEvent],
        total_pal_frames: int,
        d_orig: Optional[np.ndarray] = None,
        y_subtracted_base: Optional[np.ndarray] = None,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, Dict[str, float]]:
        """
        Steps 2 & 3 — Synthesis Comparison & Residual Calculation:
          1. Synthesize a dummy sine/square waveform `y_synth` from `initial_events`
             (the cumulative master MIDI array) matching extracted pitches, onsets, and offsets.
          2. Compute the synthesized MIDI CQT spectrogram `cqt_synth_mag` and STFT
             spectrogram `S_synth_mag`.
          3. Least-squares calibrate the synthesized spectrogram gain against the
             original FLAC spectrogram and mathematically subtract:
               `cqt_residual_mag = np.maximum(0.0, cqt_orig_mag - alpha_cqt * cqt_synth_mag)`
               `S_res_mag = np.maximum(0.0, |D_orig| - alpha_stft * |D_synth|)`
          4. Reconstruct the time-domain `y_residual` audio array via inverse STFT
             blended with the bandpass-subtracted residual waveform so `y_residual`
             contains exclusively the missing notes, melodies, and harmonics.
        """
        sr = cls.SAMPLE_RATE
        hop_length = cls.CQT_HOP_LENGTH
        bins_per_octave = cls.CQT_BINS_PER_OCTAVE
        min_midi = cls.MIN_MIDI_NOTE
        max_midi = cls.MAX_MIDI_NOTE
        num_notes = max_midi - min_midi + 1
        n_cqt_bins = num_notes * (bins_per_octave // 12)
        fmin_hz = cls._note_target_hz(min_midi)

        y_orig_clean = np.nan_to_num(np.asarray(y_orig, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
        if y_orig_clean.size == 0 or cqt_orig_mag is None or cqt_orig_mag.size == 0:
            empty_res = np.zeros_like(y_orig_clean)
            empty_cqt = np.zeros((n_cqt_bins, 1), dtype=np.float64)
            return empty_res, empty_cqt, empty_cqt, {
                "synth_rms": 0.0,
                "residual_rms": 0.0,
                "cqt_alpha": 1.0,
                "residual_energy_ratio": 1.0,
            }
        cqt_orig_clean = np.nan_to_num(np.asarray(cqt_orig_mag, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)

        try:
            y_synth = cls.synthesize_midi_comparison_waveform(
                events=initial_events or [],
                total_pal_frames=total_pal_frames,
                sample_rate=sr,
            )
            y_synth = np.nan_to_num(y_synth, nan=0.0, posinf=0.0, neginf=0.0)
        except Exception:
            y_synth = np.zeros_like(y_orig_clean)

        if len(y_synth) > len(y_orig_clean):
            y_synth = y_synth[: len(y_orig_clean)]
        elif len(y_synth) < len(y_orig_clean):
            y_synth = np.pad(y_synth, (0, len(y_orig_clean) - len(y_synth)))

        # Compute synthesized MIDI CQT spectrogram (matching original FLAC CQT grid)
        try:
            cqt_synth_mag = np.abs(
                librosa.cqt(
                    y=y_synth,
                    sr=sr,
                    hop_length=hop_length,
                    fmin=fmin_hz,
                    n_bins=n_cqt_bins,
                    bins_per_octave=bins_per_octave,
                )
            )
            cqt_synth_mag = np.nan_to_num(cqt_synth_mag, nan=0.0, posinf=0.0, neginf=0.0)
        except Exception:
            cqt_synth_mag = np.zeros_like(cqt_orig_clean)

        nh = max(1, min(cqt_orig_clean.shape[1], cqt_synth_mag.shape[1]))
        cqt_orig_trim = cqt_orig_clean[:, :nh]
        cqt_synth_trim = cqt_synth_mag[:, :nh]

        denom_cqt = float(np.sum(cqt_synth_trim * cqt_synth_trim))
        alpha_cqt = (
            float(np.sum(cqt_orig_trim * cqt_synth_trim)) / denom_cqt
            if (math.isfinite(denom_cqt) and denom_cqt > 1e-9)
            else 1.0
        )
        if not math.isfinite(alpha_cqt):
            alpha_cqt = 1.0
        alpha_cqt = max(0.35, min(4.5, alpha_cqt * 1.15))
        cqt_residual_mag = np.maximum(0.0, cqt_orig_trim - alpha_cqt * cqt_synth_trim)

        # STFT spectrogram subtraction & phase-preserving Wiener-style iSTFT reconstruction
        try:
            if d_orig is not None:
                n_fft = max(1024, (int(d_orig.shape[0]) - 1) * 2)
                d_orig_safe = np.nan_to_num(d_orig, nan=0.0, posinf=0.0, neginf=0.0)
            else:
                n_fft = 2048 if sr >= 32000 else 1024
                d_orig_safe = np.nan_to_num(librosa.stft(y_orig_clean, n_fft=n_fft, hop_length=hop_length), nan=0.0)
            d_synth = np.nan_to_num(librosa.stft(y_synth, n_fft=n_fft, hop_length=hop_length), nan=0.0)
            s_orig_mag = np.abs(d_orig_safe)
            s_synth_mag = np.abs(d_synth)
            denom_stft = float(np.sum(s_synth_mag * s_synth_mag))
            alpha_stft = (
                float(np.sum(s_orig_mag * s_synth_mag)) / denom_stft
                if (math.isfinite(denom_stft) and denom_stft > 1e-9)
                else 1.0
            )
            if not math.isfinite(alpha_stft):
                alpha_stft = 1.0
            alpha_stft = max(0.35, min(4.5, alpha_stft * 1.15))
            s_res_mag = np.maximum(0.0, s_orig_mag - alpha_stft * s_synth_mag)
            d_res = s_res_mag * np.exp(1j * np.angle(d_orig_safe))
            y_istft_res = np.nan_to_num(
                librosa.istft(d_res, hop_length=hop_length, length=len(y_orig_clean)).astype(np.float64),
                nan=0.0,
                posinf=0.0,
                neginf=0.0,
            )
        except Exception:
            y_istft_res = y_orig_clean.copy()

        if y_subtracted_base is not None and len(y_subtracted_base) == len(y_istft_res):
            y_sub_safe = np.nan_to_num(np.asarray(y_subtracted_base, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
            rms_istft = float(np.sqrt(np.maximum(0.0, np.mean(y_istft_res * y_istft_res))))
            rms_sub = float(np.sqrt(np.maximum(0.0, np.mean(y_sub_safe * y_sub_safe))))
            y_blend = 0.55 * y_istft_res + 0.45 * y_sub_safe
            rms_blend = float(np.sqrt(np.maximum(0.0, np.mean(y_blend * y_blend))))
            target_rms = min(rms_istft, rms_sub, rms_blend)
            if math.isfinite(rms_blend) and rms_blend > 1e-9 and rms_blend > target_rms:
                y_residual = y_blend * (target_rms / rms_blend)
            else:
                y_residual = y_blend
        else:
            y_residual = y_istft_res

        y_residual = np.nan_to_num(y_residual, nan=0.0, posinf=0.0, neginf=0.0)
        orig_cqt_energy = float(np.sum(cqt_orig_trim))
        res_cqt_energy = float(np.sum(cqt_residual_mag))
        synth_rms_v = float(np.sqrt(np.maximum(0.0, np.mean(y_synth * y_synth))))
        res_rms_v = float(np.sqrt(np.maximum(0.0, np.mean(y_residual * y_residual))))
        residual_metrics = {
            "synth_rms": round(synth_rms_v if math.isfinite(synth_rms_v) else 0.0, 4),
            "residual_rms": round(res_rms_v if math.isfinite(res_rms_v) else 0.0, 4),
            "cqt_alpha": round(alpha_cqt, 3),
            "residual_energy_ratio": round(res_cqt_energy / max(1e-9, orig_cqt_energy), 3),
        }
        return y_residual, cqt_residual_mag, cqt_synth_trim, residual_metrics

    @classmethod
    def smart_voice_allocation_and_cull(
        cls,
        events: List[MIDINoteEvent],
        total_pal_frames: int,
        max_voices: int = 3,
        legato_gap_ms: float = 80.0,
        min_blip_ms: float = 30.0,
    ) -> Tuple[List[MIDINoteEvent], Dict[str, int]]:
        """
        Step 5 — Smart Voice Allocation & Legato Note Smoothing:
          1. Pre-Smooth Same-Pitch Fragments:
             Run `apply_legato_smoothing` (`legato_gap_ms`, `min_blip_ms`) to merge
             same-pitch notes separated by `< legato_gap_ms` into continuous sustained
             notes and remove microscopic blips (`< min_blip_ms`).
          2. Compute a Smart Voice Priority Score for every event, prioritizing:
               - Continuous, sustained melodies (`role == 'lead'`, long duration,
                 melodic continuity with neighboring notes)
               - Prominent basslines (`role == 'bass'`, high velocity & sustain)
               - Confirmed simultaneous octave stacks (`is_octave_stack=True`) and
                 sustained inner harmonies (`role == 'harmony'`)
               - Short percussive transients (`role == 'percussion'`) strictly last.
          3. Sort the combined array by priority and cull every 50 Hz PAL frame down
             to the strict 3-voice limit (`max_voices = 3`) with sticky voice-hold
             hysteresis so active sustained notes are not chopped by brief competitors.
          4. Post-Cull Legato Smoothing:
             Run a final `apply_legato_smoothing` pass (`enforce_3_voice_cap=True`)
             to heal any gap `<= legato_gap_ms` and eliminate any blip `< min_blip_ms`.
        """
        max_f = max(1, min(int(total_pal_frames), 15000))
        if not events:
            return [], {
                "combined_before_cull": 0,
                "culled_notes_kept": 0,
                "culled_notes_dropped": 0,
                "merged_legato_gaps": 0,
                "legato_merged_notes": 0,
                "eliminated_blips": 0,
                "blip_notes_removed": 0,
            }

        # 1. Pre-cull Legato Note Smoothing (merge same-pitch notes separated by <= legato_gap_ms)
        pre_smoothed, pre_legato_stats = cls.apply_legato_smoothing(
            events=events,
            legato_gap_ms=legato_gap_ms,
            min_blip_ms=min_blip_ms,
            total_pal_frames=max_f,
            enforce_3_voice_cap=False,
        )

        merged_pitched = [ev for ev in pre_smoothed if ev.role != "percussion"]
        perc_list = [ev for ev in pre_smoothed if ev.role == "percussion"]

        # 2. Compute melodic/bassline phrase continuity & Smart Voice Priority Score
        #    Formula for pitched events:
        #      P(ev) = min(75.0, 2.6 * D_frames)            [Sustained duration reward]
        #            + 20.0 * (vel / 127.0)                 [Dynamic prominence]
        #            + R_role                               [Lead=34, Bass=32+8*(v/127), Harmony=18]
        #            + 18.0 * I_phrase_continuity           [<=80ms gap & <=7 semitones to neighbor]
        #            + 22.0 * I_octave_stack                [Confirmed 2x/4x octave harmonic stack]
        #            + max(1.0, 7.0 - 0.4 * pass_idx)       [Earlier residual pass tie-breaker]
        by_role: Dict[str, List[MIDINoteEvent]] = {"lead": [], "bass": [], "harmony": []}
        for ev in merged_pitched:
            by_role.setdefault(ev.role, []).append(ev)
        for r_list in by_role.values():
            r_list.sort(key=lambda e: (e.start_frame, -e.duration_frames))

        continuity_bonus_ids: set = set()
        for role_name in ("lead", "bass"):
            r_events = by_role.get(role_name, [])
            for i, ev in enumerate(r_events):
                for j in range(max(0, i - 3), min(len(r_events), i + 4)):
                    if i == j:
                        continue
                    other = r_events[j]
                    gap = min(abs(ev.start_frame - other.end_frame), abs(other.start_frame - ev.end_frame))
                    if gap <= 4 and abs(ev.note - other.note) <= 7:
                        continuity_bonus_ids.add(id(ev))
                        break

        for ev in merged_pitched:
            sustain_score = min(75.0, float(ev.duration_frames) * 2.6)
            vel_score = (float(ev.velocity) / 127.0) * 20.0
            if ev.role == "lead":
                role_score = 34.0
            elif ev.role == "bass":
                role_score = 32.0 + (float(ev.velocity) / 127.0) * 8.0
            else:
                role_score = 18.0
            cont_score = 18.0 if id(ev) in continuity_bonus_ids else 0.0
            oct_score = 22.0 if ev.is_octave_stack else 0.0
            pass_score = max(1.0, 7.0 - float(ev.extraction_pass) * 0.4)
            ev.priority_score = round(
                sustain_score + vel_score + role_score + cont_score + oct_score + pass_score,
                3,
            )

        for pev in perc_list:
            # Short percussive transients are strictly prioritized below all sustained melodic/bass notes
            pev.priority_score = round(-100.0 + (float(pev.velocity) / 127.0) * 10.0, 3)

        combined_all = merged_pitched + perc_list
        combined_before_count = len(combined_all)

        # Sort combined array: highest priority (sustained melodies & prominent basslines) first
        combined_all.sort(
            key=lambda e: (
                0 if e.role != "percussion" else 1,
                -e.priority_score,
                -e.duration_frames,
                e.start_frame,
                -e.note,
            )
        )

        # 3. Cull frame-by-frame down to the strict 3-voice limit (`max_voices = 3`)
        #    with +35.0 sticky voice-hold hysteresis so sustaining notes hold their oscillator smoothly
        strict_limit = max(1, min(3, int(max_voices)))
        frame_pitched: List[List[MIDINoteEvent]] = [[] for _ in range(max_f)]
        frame_perc: List[List[MIDINoteEvent]] = [[] for _ in range(max_f)]

        for ev in combined_all:
            s = max(0, ev.start_frame)
            e = min(max_f, ev.end_frame)
            if e <= s:
                continue
            if ev.role == "percussion":
                frame_perc[s].append(ev)
            else:
                for f_idx in range(s, e):
                    frame_pitched[f_idx].append(ev)

        surviving_frames_by_id: Dict[int, List[int]] = {}
        event_by_id: Dict[int, MIDINoteEvent] = {id(ev): ev for ev in combined_all}
        prev_selected_ids: set = set()

        for f_idx in range(max_f):
            active_p = frame_pitched[f_idx]
            selected_f: List[MIDINoteEvent] = []
            seen_notes: set = set()

            if active_p:
                # Apply +35.0 sticky voice-hold hysteresis to notes that were already sustaining
                # in frame `f_idx - 1` so melodies and basslines do not get chopped mid-phrase
                ranked_p = sorted(
                    active_p,
                    key=lambda ev: -(ev.priority_score + (35.0 if id(ev) in prev_selected_ids else 0.0)),
                )

                # Step A: Protect the highest-priority prominent bassline (if any active)
                for ev in ranked_p:
                    if ev.role == "bass" and ev.note not in seen_notes:
                        selected_f.append(ev)
                        seen_notes.add(ev.note)
                        break

                # Step B: Protect the highest-priority continuous sustained melody (if any active)
                if len(selected_f) < strict_limit:
                    for ev in ranked_p:
                        if ev.role == "lead" and ev.note not in seen_notes:
                            selected_f.append(ev)
                            seen_notes.add(ev.note)
                            break

                # Step C: Fill remaining voice slot(s) up to strict_limit (3 voices)
                for ev in ranked_p:
                    if len(selected_f) >= strict_limit:
                        break
                    if ev.note not in seen_notes:
                        selected_f.append(ev)
                        seen_notes.add(ev.note)

            prev_selected_ids = {id(ev) for ev in selected_f}

            # Step D: HPSS drum hits are ALWAYS preserved. They do not consume a pitched-voice
            # slot in the cull; the SID compiler lets the noise channel briefly take over
            # voice 3 for the single trigger frame (classic SID tracker drum behaviour).
            if frame_perc[f_idx]:
                selected_f.append(frame_perc[f_idx][0])

            for win_ev in selected_f:
                surviving_frames_by_id.setdefault(id(win_ev), []).append(f_idx)

        # 4. Reconstruct contiguous culled MIDINoteEvent intervals from surviving frames
        min_blip_frames = max(2, int(math.ceil(max(0.0, float(min_blip_ms)) / 20.0)))
        culled_events: List[MIDINoteEvent] = []
        dropped_short_fragments = 0

        for ev_id, f_list in surviving_frames_by_id.items():
            if not f_list:
                continue
            orig_ev = event_by_id[ev_id]
            if orig_ev.role == "percussion":
                f0 = f_list[0]
                culled_events.append(
                    MIDINoteEvent(
                        note=orig_ev.note,
                        velocity=orig_ev.velocity,
                        start_frame=f0,
                        end_frame=min(max_f, f0 + 1),
                        channel=orig_ev.channel,
                        role="percussion",
                        layer=orig_ev.layer,
                        is_octave_stack=False,
                        extraction_pass=orig_ev.extraction_pass,
                        priority_score=orig_ev.priority_score,
                    )
                )
                continue

            seg_start = f_list[0]
            seg_prev = f_list[0]
            spans: List[Tuple[int, int]] = []
            for f_cur in f_list[1:]:
                if f_cur == seg_prev + 1:
                    seg_prev = f_cur
                else:
                    spans.append((seg_start, seg_prev + 1))
                    seg_start = f_cur
                    seg_prev = f_cur
            spans.append((seg_start, seg_prev + 1))

            for st_f, end_f in spans:
                if (end_f - st_f) < max(4, min_blip_frames):
                    dropped_short_fragments += 1
                    continue
                culled_events.append(
                    MIDINoteEvent(
                        note=orig_ev.note,
                        velocity=orig_ev.velocity,
                        start_frame=st_f,
                        end_frame=end_f,
                        channel=orig_ev.channel,
                        role=orig_ev.role,
                        layer=orig_ev.layer,
                        is_octave_stack=orig_ev.is_octave_stack,
                        extraction_pass=orig_ev.extraction_pass,
                        priority_score=orig_ev.priority_score,
                    )
                )

        # 5. Final Post-Cull Legato Note Smoothing pass (respecting strict 3-voice cap)
        final_events, post_legato_stats = cls.apply_legato_smoothing(
            events=culled_events,
            legato_gap_ms=legato_gap_ms,
            min_blip_ms=min_blip_ms,
            total_pal_frames=max_f,
            enforce_3_voice_cap=True,
        )

        total_merged = pre_legato_stats["merged_legato_gaps"] + post_legato_stats["merged_legato_gaps"]
        total_blips = (
            pre_legato_stats["eliminated_blips"]
            + post_legato_stats["eliminated_blips"]
            + dropped_short_fragments
        )
        cull_stats = {
            "combined_before_cull": combined_before_count,
            "culled_notes_kept": len(final_events),
            "culled_notes_dropped": max(0, combined_before_count - len(final_events)),
            "merged_legato_gaps": total_merged,
            "legato_merged_notes": total_merged,
            "eliminated_blips": total_blips,
            "blip_notes_removed": total_blips,
        }
        return final_events, cull_stats

    @classmethod
    def extract_midi_events_from_samples(
        cls,
        samples: List[float],
        max_polyphony: int = 6,
        transient_env: Optional[List[float]] = None,
        tempo_profile: str = "moderate",
        progress_cb: ProgressCallback = None,
        run_preprocess_if_needed: bool = True,
        legato_gap_ms: float = 80.0,
        min_blip_ms: float = 30.0,
        max_iterations: int = 500,
        intermediate_midi_dir: Optional[str] = None,
        use_tolerance: Optional[bool] = None,
        random_seed: Optional[int] = None,
        omni_mode: bool = False,
        cull_to_3_voices: bool = False,
    ) -> Tuple[List[MIDINoteEvent], int, Dict[str, Any]]:
        """
        Stage 3 — HPSS Drum Bypass (or Omni-Transcription) + Dual-Sweep Stochastic
        Extraction with Dynamic HDR Decibel Stepping + Smart Early-Stopping Sweep 2
        & Legato Note Smoothing:
          0. HPSS Drum Bypass (`omni_mode=False`, default):
                `librosa.effects.hpss` splits the filtered audio into a harmonic and a
                percussive array. The percussive array is NEVER pitch-tracked:
                `librosa.onset.onset_detect` finds its volume spikes and each spike is
                written as one static MIDI note (`HPSS_DRUM_NOTE` = C2) on the
                percussion/noise channel. ONLY the harmonic array is fed to CQT.
             Omni-Transcription Mode (`omni_mode=True`):
                Bypasses `librosa.effects.hpss` and `perc_onset_frames` completely; sets
                `y_orig = y_mix.copy()` so 100% of raw mixed audio (vocals + drums) is
                fed into the CQT pitch-tracker and no static C2 drum notes are emitted.
          0b. Dual Sweep:
                - Sweep 1 (Strict, -40 dB): stochastic extraction with 0% pitch-wobble
                  and zero-dropout Rule of 5; locks in loud core leads and subtracts them.
                - Sweep 2 (Wide Net, HDR -40.0 dB stepping -1.0 dB/loop -> -80.0 dB):
                  recursive loop on residual audio running up to 500 iterations with a
                  dual-condition smart kill switch (`gained_history`):
                    * Condition A (Decay Curve): after Iteration 5, break if `new_gained`
                      drops below 15% of `running_avg = total_notes_gained / iteration`.
                    * Condition B (Noise Trap): if `max - min` variance of the last 4
                      loops is <= 3 AND the 4-loop moving average is > 10, break.
          1. The Recursive "While" Loop (Sweep 2, up to 500 iterations):
               - Extract notes (`_run_stochastic_sweep` with `min_amp_db=current_min_db`)
                 -> Append newly discovered notes to `master_midi_events` -> Synthesize
                 cumulative MIDI waveform -> Subtract synthesized spectrogram from
                 original spectrogram -> Check Condition A & Condition B kill switches.
               - Log (and optionally save) the intermediate MIDI state of each iteration
                 so cumulative growth can be verified.
          2. Legato Note Smoothing (Fixing Fragmented Notes):
               - Merge two notes of the exact same pitch separated by a gap of
                 `<= legato_gap_ms` (default 80ms, tweakable in GUI settings).
               - Eliminate microscopic "blip" notes shorter than `min_blip_ms`
                 (default 30ms, tweakable in GUI settings).
          3. Smart Voice Allocation:
               - Sort the combined master MIDI array by Smart Voice Priority
                 (continuous sustained melodies & prominent basslines over short
                 percussive transients) and cull down to the strict 3-voice limit.
          4. `USE_TOLERANCE` Toggle Support (Sweep 2 profile only; Sweep 1 is always strict):
               - When `use_tolerance` is `None`, reads the top-level `USE_TOLERANCE`
                 boolean flag (`True` = Pitch Wobble + Frame Drop Tolerance + Adaptive
                 Noise Floor; `False` = Sweep 2 reuses the strict pitch gate +
                 0-dropout Rule of 5).
          5. True stochastic sampling: candidates are drawn with `Generator.choice`
             (the `np.random.choice` equivalent) among valid spectral peaks, weighted by
             compressed magnitude. There is NO `argmax` anywhere in the selector.
             `random_seed=None` (default, also `STOCHASTIC_SEED`) uses fresh OS entropy;
             the seed actually used is returned in `stats['random_seed']`.
          NOTE: `max_iterations` is retained in the signature for API compatibility;
          Sweep 2 is governed by the 500-iteration safety cap and the Condition A/B
          smart early-stopping kill switch. `transient_env` is kept for API compatibility.
        """
        wide_net_tol = USE_TOLERANCE if use_tolerance is None else bool(use_tolerance)
        omni_active = bool(omni_mode)

        if run_preprocess_if_needed and transient_env is None:
            samples, transient_env, spread_info, _ = SIDAudioPreprocessor.preprocess_for_sid(
                samples, sample_rate=cls.SAMPLE_RATE, progress_cb=progress_cb, omni_mode=omni_active
            )
            tempo_profile = spread_info.get("tempo_profile", tempo_profile)

        sr = cls.SAMPLE_RATE
        pal_frame_len = cls.FRAME_SAMPLES
        total_pal_frames = min(len(samples) // pal_frame_len, 15000)
        if total_pal_frames < 1:
            return [], 0, {"total_frames": 0, "note_count": 0}

        max_samples = total_pal_frames * pal_frame_len
        y_mix = np.nan_to_num(
            np.asarray(samples[:max_samples], dtype=np.float64),
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        ).copy()

        # =====================================================================
        # OMNI-TRANSCRIPTION BYPASS OR HPSS DRUM BYPASS
        # =====================================================================
        hop_length = cls.CQT_HOP_LENGTH
        perc_events: List[MIDINoteEvent] = []
        perc_onset_total = 0

        if omni_active or float(np.sqrt(np.maximum(0.0, np.mean(y_mix * y_mix)))) < 1e-6:
            # Omni-Transcription or completely silent buffer: bypass HPSS separation
            if omni_active and progress_cb:
                progress_cb(0.51, "Stage 3/4: MIDI Extraction — Omni-Transcription active (full raw mix -> CQT)...")
            hpss_ok = False
            y_harm = y_mix.copy()
            y_perc = np.zeros_like(y_mix)
            y_orig = y_mix.copy()
        else:
            if progress_cb:
                progress_cb(0.51, "Stage 3/4: MIDI Extraction — HPSS: separating harmonic & percussive arrays...")
            hpss_ok = True
            try:
                y_harm, y_perc = librosa.effects.hpss(y_mix)
                y_harm = np.nan_to_num(np.asarray(y_harm, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
                y_perc = np.nan_to_num(np.asarray(y_perc, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
            except Exception:
                hpss_ok = False
                y_harm = y_mix.copy()
                y_perc = np.zeros_like(y_mix)
            if len(y_harm) != len(y_mix):
                y_harm = np.pad(y_harm, (0, max(0, len(y_mix) - len(y_harm))))[: len(y_mix)]
            if len(y_perc) != len(y_mix):
                y_perc = np.pad(y_perc, (0, max(0, len(y_mix) - len(y_perc))))[: len(y_mix)]

            y_orig = y_harm.copy()

            if float(np.sqrt(np.maximum(0.0, np.mean(y_perc * y_perc)))) > 1e-6:
                try:
                    perc_env = np.nan_to_num(
                        librosa.onset.onset_strength(y=y_perc, sr=sr, hop_length=hop_length),
                        nan=0.0,
                        posinf=0.0,
                        neginf=0.0,
                    )
                    perc_onset_frames = librosa.onset.onset_detect(
                        y=y_perc,
                        sr=sr,
                        hop_length=hop_length,
                        onset_envelope=perc_env,
                        backtrack=False,
                        units="frames",
                        wait=3,
                        delta=0.07,
                    )
                except Exception:
                    perc_env = np.zeros(1, dtype=np.float64)
                    perc_onset_frames = np.zeros(0, dtype=np.int32)
                perc_onset_total = int(len(perc_onset_frames))
                perc_env_max = max(float(np.max(perc_env)) if len(perc_env) else 0.0, 1e-9)
                last_perc_pal = -100
                for o_fr in perc_onset_frames:
                    o_fr = int(o_fr)
                    t_sec = float(librosa.frames_to_time(o_fr, sr=sr, hop_length=hop_length))
                    pal_f = int(round(t_sec * 50.0))          # 16 ms CQT hop -> 20 ms PAL frame
                    if pal_f < 0 or pal_f >= total_pal_frames:
                        continue
                    if (pal_f - last_perc_pal) < 4:           # >= 80 ms between drum hits
                        continue
                    strength = float(perc_env[o_fr]) / perc_env_max if 0 <= o_fr < len(perc_env) else 0.5
                    vel = max(50, min(127, int(round(50.0 + 77.0 * min(1.0, max(0.0, strength))))))
                    perc_events.append(
                        MIDINoteEvent(
                            note=cls.HPSS_DRUM_NOTE,          # static C2 for every spike
                            velocity=vel,
                            start_frame=pal_f,
                            end_frame=min(total_pal_frames, pal_f + 1),
                            channel=9,
                            role="percussion",
                            layer=4,
                            is_octave_stack=False,
                            extraction_pass=0,
                        )
                    )
                    last_perc_pal = pal_f

        initial_rms = float(np.sqrt(np.maximum(0.0, np.mean(y_orig * y_orig)))) if len(y_orig) > 0 else 0.0
        if not math.isfinite(initial_rms):
            initial_rms = 0.0
        skip_pitch = initial_rms < 1e-4   # silent signal -> no pitch tracking (drums may remain)

        bins_per_octave = cls.CQT_BINS_PER_OCTAVE
        bins_per_semitone = bins_per_octave // 12  # 4 micro-bins per semitone (25 cents/bin)
        rule_of_5_hops = cls.RULE_OF_5_MIN_HOPS    # 5 consecutive hops (~80ms)
        min_midi = cls.MIN_MIDI_NOTE
        max_midi = cls.MAX_MIDI_NOTE
        num_notes = max_midi - min_midi + 1
        n_cqt_bins = num_notes * bins_per_semitone
        fmin_hz = cls._note_target_hz(min_midi)

        # Precompute semitone Butterworth bandpass filters & vectorized CQT micro-bin indices
        cls._get_strict_bandpass_sos_table(use_tolerance=False)   # Sweep 1: +/- 30 cents (0% wobble)
        cls._get_strict_bandpass_sos_table(use_tolerance=True)    # Sweep 2: +/- 3% wide net
        sid_bin_centers: Dict[int, int] = {}
        eq_weights = np.ones((num_notes, 1), dtype=np.float64)
        for idx_n, midi_n in enumerate(range(min_midi, max_midi + 1)):
            shz = cls._note_target_hz(midi_n)
            b_float = bins_per_octave * math.log2(max(1.0, shz / fmin_hz))
            sid_bin_centers[midi_n] = max(0, min(n_cqt_bins - 1, int(round(b_float))))
            eq_weights[idx_n, 0] = min(1.70, max(0.82, (shz / 180.0) ** 0.24))
        center_bins_arr = np.array([sid_bin_centers[m] for m in range(min_midi, max_midi + 1)], dtype=np.int32)

        if skip_pitch:
            n_hops_est = max(1, (len(y_orig) + hop_length - 1) // hop_length)
            cqt_orig_mag = np.zeros((n_cqt_bins, n_hops_est), dtype=np.float64)
            stft_n_fft = 2048 if sr >= 32000 else 1024
            d_orig_stft = np.zeros((stft_n_fft // 2 + 1, n_hops_est), dtype=np.complex128)
            onset_hops_set: set = set()
            tuning_offset_cents = 0.0
        else:
            if progress_cb:
                progress_cb(
                    0.52,
                    f"Stage 3/4: MIDI Extraction — Computing High-Res CQT (A0-C8, {bins_per_octave} bins/oct) & STFT...",
                )
            try:
                cqt_orig_mag = np.abs(
                    librosa.cqt(
                        y=y_orig,
                        sr=sr,
                        hop_length=hop_length,
                        fmin=fmin_hz,
                        n_bins=n_cqt_bins,
                        bins_per_octave=bins_per_octave,
                    )
                )
                cqt_orig_mag = np.nan_to_num(cqt_orig_mag, nan=0.0, posinf=0.0, neginf=0.0)
            except Exception:
                n_hops_est = max(1, (len(y_orig) + hop_length - 1) // hop_length)
                cqt_orig_mag = np.zeros((n_cqt_bins, n_hops_est), dtype=np.float64)
                skip_pitch = True

            stft_n_fft = 2048 if sr >= 32000 else 1024
            try:
                d_orig_stft = np.nan_to_num(
                    librosa.stft(y_orig, n_fft=stft_n_fft, hop_length=hop_length),
                    nan=0.0,
                )
            except Exception:
                d_orig_stft = np.zeros((stft_n_fft // 2 + 1, max(1, cqt_orig_mag.shape[1])), dtype=np.complex128)

            try:
                onset_env = np.nan_to_num(
                    librosa.onset.onset_strength(y=y_orig, sr=sr, hop_length=hop_length, fmin=fmin_hz, n_mels=128),
                    nan=0.0,
                    posinf=0.0,
                    neginf=0.0,
                )
                detected_onset_arr = librosa.onset.onset_detect(
                    y=y_orig,
                    sr=sr,
                    hop_length=hop_length,
                    onset_envelope=onset_env,
                    backtrack=True,
                    units="frames",
                    wait=4,
                    delta=0.06,
                )
                onset_hops_set = set(int(x) for x in detected_onset_arr.tolist())
            except Exception:
                onset_hops_set = set()

            # Lightweight parabolic concert-pitch calibration telemetry (cents vs A4=440 Hz)
            tuning_offset_cents = 0.0
            try:
                if cqt_orig_mag.size > 0 and cqt_orig_mag.shape[0] >= 3:
                    bin_energy = np.mean(cqt_orig_mag, axis=1)
                    valid_c = center_bins_arr[(center_bins_arr >= 1) & (center_bins_arr < n_cqt_bins - 1)]
                    if valid_c.size > 0:
                        e_m = bin_energy[valid_c - 1]
                        e_0 = bin_energy[valid_c]
                        e_p = bin_energy[valid_c + 1]
                        strong = e_0 > max(1e-6, float(np.percentile(e_0, 75)))
                        if np.any(strong):
                            denom_q = (e_m[strong] - 2.0 * e_0[strong] + e_p[strong])
                            mask_q = np.abs(denom_q) > 1e-12
                            if np.any(mask_q):
                                shifts = 0.5 * (e_m[strong][mask_q] - e_p[strong][mask_q]) / denom_q[mask_q]
                                shifts = np.clip(shifts, -0.5, 0.5)
                                tuning_offset_cents = round(float(np.median(shifts)) * (100.0 / bins_per_semitone), 2)
            except Exception:
                tuning_offset_cents = 0.0

        n_hops = cqt_orig_mag.shape[1] if cqt_orig_mag.ndim == 2 and cqt_orig_mag.shape[1] > 0 else 1
        if cqt_orig_mag.ndim != 2 or cqt_orig_mag.shape[0] < n_cqt_bins or cqt_orig_mag.shape[1] < rule_of_5_hops:
            skip_pitch = True   # too short or invalid CQT -> skip pitch tracking cleanly

        global_min_amp = 10.0 ** (cls.GLOBAL_MIN_AMP_DB / 20.0)

        def _cqt_to_candidate_weights(
            cqt_matrix: np.ndarray,
            floor_percentile: float = 16.0,
            use_tol: bool = True,
            min_amp_db: Optional[float] = None,
        ) -> Tuple[np.ndarray, np.ndarray, float]:
            if cqt_matrix is None or cqt_matrix.ndim != 2 or cqt_matrix.shape[0] < n_cqt_bins or cqt_matrix.shape[1] == 0:
                nh_safe = max(1, cqt_matrix.shape[1]) if (cqt_matrix is not None and cqt_matrix.ndim == 2 and cqt_matrix.shape[1] > 0) else 1
                z = np.zeros((num_notes, nh_safe), dtype=np.float64)
                return z, z, 10.0 ** (float(cls.GLOBAL_MIN_AMP_DB if min_amp_db is None else min_amp_db) / 20.0)

            cqt_safe = np.nan_to_num(np.asarray(cqt_matrix, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
            if use_tol:
                cqt_pad = np.pad(cqt_safe, ((3, 3), (0, 0)), mode="constant")
                shifted = center_bins_arr + 3
                n_mag = cqt_pad[shifted, :].copy()
                for offset, scale_w in ((-2, 1.0), (-1, 1.0), (1, 1.0), (2, 1.0), (-3, 0.82), (3, 0.82)):
                    n_mag = np.maximum(n_mag, cqt_pad[shifted + offset, :] * scale_w)
            else:
                n_mag = cqt_safe[center_bins_arr, :].copy()

            n_mag *= eq_weights
            n_smooth = ndimage.median_filter(n_mag, size=(1, 5))
            loc_max = ndimage.maximum_filter(n_smooth, size=(3, 1))

            active_db = float(cls.GLOBAL_MIN_AMP_DB if min_amp_db is None else min_amp_db)
            sweep_min_amp = 10.0 ** (active_db / 20.0)

            if use_tol:
                active_v = n_smooth[n_smooth > sweep_min_amp * 0.5]
                n_floor = (
                    max(sweep_min_amp, min(0.0022, float(np.percentile(active_v, floor_percentile)) * 0.28))
                    if len(active_v) > 0
                    else sweep_min_amp
                )
                elig_mask = (n_smooth >= loc_max * 0.92) & (n_smooth >= n_floor)
                compressed_mag = np.maximum(0.0, n_smooth - n_floor * 0.75) ** 0.34
            else:
                active_v = n_smooth[n_smooth > max(1e-5, sweep_min_amp * 0.5)]
                n_floor = (
                    max(sweep_min_amp, float(np.percentile(active_v, floor_percentile)))
                    if len(active_v) > 0
                    else sweep_min_amp
                )
                elig_mask = (n_smooth == loc_max) & (n_smooth >= n_floor)
                compressed_mag = np.maximum(0.0, n_smooth - n_floor * 0.85) ** 0.58

            weights = np.nan_to_num(np.where(elig_mask, compressed_mag, 0.0), nan=0.0, posinf=0.0, neginf=0.0)
            return n_smooth, weights, n_floor

        # TRUE stochastic sampling: unless a seed is pinned (arg or module `STOCHASTIC_SEED`),
        # draw fresh OS entropy so every conversion explores different candidate peaks.
        # The seed used is reported in the stats so any run can be replayed exactly.
        if random_seed is not None:
            rng_seed = int(random_seed) & 0x7FFFFFFF
        elif STOCHASTIC_SEED is not None:
            rng_seed = int(STOCHASTIC_SEED) & 0x7FFFFFFF
        else:
            rng_seed = int(np.random.SeedSequence().entropy) & 0x7FFFFFFF
        rng = np.random.default_rng(rng_seed)
        global_tested_mask = np.ones((num_notes, n_hops), dtype=np.float64)
        global_hop_polyphony = np.zeros(n_hops, dtype=np.int32)

        discarded_rule5_count = 0
        bridged_dropout_frames_count = 0
        masked_overtones_count = 0
        stacked_octaves_count = 0
        stochastic_trials_run = 0
        pass_layer_counts: Dict[int, int] = {1: 0, 2: 0, 3: 0}

        def _run_stochastic_sweep(
            y_sweep: np.ndarray,
            cqt_sweep_mag: np.ndarray,
            pass_id: int,
            target_notes: int,
            max_trials: int,
            use_tol: bool,
            min_amp_db: Optional[float] = None,
        ) -> List[MIDINoteEvent]:
            nonlocal discarded_rule5_count, bridged_dropout_frames_count, masked_overtones_count, stacked_octaves_count, stochastic_trials_run

            # Per-sweep profile: `use_tol=False` -> Sweep 1 (strict, 0% wobble, 0 dropout);
            # `use_tol=True` -> Sweep 2 (wide net, +/- 3% wobble, 1-frame dropout allowance)
            effective_poly = (
                max(5, min(8, int(max_polyphony) + 2))
                if use_tol
                else max(4, min(6, int(max_polyphony)))
            )

            active_min_db = float(cls.GLOBAL_MIN_AMP_DB if min_amp_db is None else min_amp_db)
            sweep_min_amp = 10.0 ** (active_min_db / 20.0)

            if use_tol:
                floor_pct = max(8.0, 18.0 - (pass_id - 1) * 1.2)
            else:
                floor_pct = max(34.0, 52.0 - (pass_id - 1) * 4.5)

            note_mag_smooth, cand_weights, noise_floor = _cqt_to_candidate_weights(
                cqt_sweep_mag, floor_percentile=floor_pct, use_tol=use_tol, min_amp_db=active_min_db
            )
            local_tested = global_tested_mask.copy()
            sweep_events: List[MIDINoteEvent] = []
            sweep_rms = max(0.0025, float(np.sqrt(np.mean(y_sweep * y_sweep))))
            consec_fail = 0

            def _lock_note(
                m_note: int,
                h_on: int,
                h_off: int,
                mean_band_rms: float,
                is_oct_stack: bool = False,
            ) -> bool:
                t_on_sec = float(librosa.frames_to_time(h_on, sr=sr, hop_length=hop_length))
                t_off_sec = float(librosa.frames_to_time(h_off, sr=sr, hop_length=hop_length))
                pal_start = max(0, min(total_pal_frames - 1, int(round(t_on_sec * 50.0))))
                pal_end = max(pal_start + 1, min(total_pal_frames, int(round(t_off_sec * 50.0))))
                if (pal_end - pal_start) < 4:
                    pal_end = min(total_pal_frames, pal_start + 4)
                if (pal_end - pal_start) < 4:
                    return False

                role, ch = cls._classify_note_role(m_note)
                layer_num = max(1, min(3, int(np.max(global_hop_polyphony[h_on:h_off])) + 1))
                norm_v = min(1.0, mean_band_rms / max(0.004, sweep_rms * 0.45))
                vel = max(38, min(127, int(round(38.0 + norm_v * 86.0))))

                sweep_events.append(
                    MIDINoteEvent(
                        note=m_note,
                        velocity=vel,
                        start_frame=pal_start,
                        end_frame=pal_end,
                        channel=ch,
                        role=role,
                        layer=layer_num,
                        is_octave_stack=is_oct_stack,
                        extraction_pass=pass_id,
                    )
                )
                pass_layer_counts[layer_num] = pass_layer_counts.get(layer_num, 0) + 1
                return True

            for _trial in range(max_trials):
                stochastic_trials_run += 1
                if len(sweep_events) >= target_notes:
                    break

                if cqt_sweep_mag is None or cqt_sweep_mag.size == 0 or y_sweep is None or y_sweep.size == 0:
                    break
                avail_hops = (global_hop_polyphony < effective_poly).astype(np.float64)
                active_weights = np.nan_to_num(
                    cand_weights * local_tested * avail_hops[None, :],
                    nan=0.0,
                    posinf=0.0,
                    neginf=0.0,
                )
                flat_w = active_weights.ravel()
                peak_idx = np.flatnonzero(flat_w > 1e-12)
                if peak_idx.size == 0:
                    break
                cand_vals = flat_w[peak_idx]
                total_w = float(np.sum(cand_vals))
                if (not math.isfinite(total_w)) or total_w <= 1e-12:
                    break

                # --------------------------------------------------------------
                # 1. Stochastic Frequency Selection
                #    Normalize the weights of the VALID peaks into a discrete PMF
                #    with explicit finite / sum-to-1 sanitization before `rng.choice`.
                # --------------------------------------------------------------
                probs = cand_vals / total_w
                probs = np.nan_to_num(np.maximum(0.0, probs), nan=0.0, posinf=0.0, neginf=0.0)
                p_sum = float(np.sum(probs))
                if (not math.isfinite(p_sum)) or p_sum <= 1e-12:
                    break
                probs = probs / p_sum
                try:
                    choice_flat = int(peak_idx[int(rng.choice(peak_idx.size, p=probs))])
                except Exception:
                    choice_flat = int(peak_idx[int(np.argmax(probs))])
                idx_n = choice_flat // n_hops
                seed_hop = choice_flat % n_hops
                midi_n = min_midi + idx_n

                # --------------------------------------------------------------
                # 2. Total Frequency Isolation
                #    Isolate `midi_n` over `[win_h0 : win_h1]` using the 6th-order
                #    zero-phase Butterworth bandpass filter (`+/- 3%` / `+/- 50 cents`
                #    for the wide-net sweep, or `+/- 30 cents` for the strict 0%-wobble sweep).
                # --------------------------------------------------------------
                win_h0 = max(0, seed_hop - 44)
                win_h1 = min(n_hops, seed_hop + 88)
                rms_hops, iso_wave = cls._isolate_frequency_band_hops(
                    y_sweep, midi_n, win_h0, win_h1, hop_length, use_tolerance=use_tol
                )
                rel_seed = seed_hop - win_h0
                if rel_seed < 0 or rel_seed >= len(rms_hops):
                    local_tested[idx_n, seed_hop] = 0.0
                    continue

                # Construct CQT envelope slice across `[win_h0 : win_h1]`:
                # When `USE_TOLERANCE=True`, include `0.78x` neighbor-semitone wobble bleed
                # (`idx_n +/- 1`) so vibrato or pitch bends up to +/- 0.5 semitones do not cause
                # false CQT dropouts during sustain tracing.
                cqt_wobble_hops = note_mag_smooth[idx_n, win_h0 : win_h0 + len(rms_hops)].copy()
                if use_tol:
                    if idx_n > 0:
                        cqt_wobble_hops = np.maximum(
                            cqt_wobble_hops,
                            note_mag_smooth[idx_n - 1, win_h0 : win_h0 + len(rms_hops)] * 0.78,
                        )
                    if idx_n + 1 < num_notes:
                        cqt_wobble_hops = np.maximum(
                            cqt_wobble_hops,
                            note_mag_smooth[idx_n + 1, win_h0 : win_h0 + len(rms_hops)] * 0.78,
                        )

                seed_rms = float(rms_hops[rel_seed])
                seed_cqt = float(cqt_wobble_hops[rel_seed])
                # --------------------------------------------------------------
                # 3. HDR Dynamic Noise Floor vs. Strict Volume Gate
                #    Uses the iteration's `sweep_min_amp = 10^(min_amp_db / 20)` so early
                #    iterations (-40 dB) lock loud leads first and deeper iterations (-80 dB)
                #    sweep quiet harmonies.
                if use_tol:
                    min_rms_gate = max(sweep_min_amp * 0.85, min(0.0011, noise_floor * 0.16))
                    sustain_rms_floor = max(min_rms_gate, seed_rms * 0.18)
                    sustain_cqt_floor = max(noise_floor * 0.42, seed_cqt * 0.16)
                else:
                    min_rms_gate = max(sweep_min_amp * 0.34, sweep_rms * 0.055)
                    sustain_rms_floor = max(min_rms_gate, seed_rms * 0.28)
                    sustain_cqt_floor = max(noise_floor * 0.68, seed_cqt * 0.26)

                avail_win = (
                    (global_hop_polyphony[win_h0 : win_h0 + len(rms_hops)] < effective_poly)
                    & (local_tested[idx_n, win_h0 : win_h0 + len(rms_hops)] > 0.0)
                ).astype(np.float64)
                onset_rel_set = {
                    oh - win_h0
                    for oh in onset_hops_set
                    if win_h0 <= oh < (win_h0 + len(rms_hops))
                }

                # --------------------------------------------------------------
                # 4. Confidence Check (Soft Rule of 5 with Frame Drop Tolerance
                #    when `USE_TOLERANCE=True`, or Strict 0-dropout Rule of 5
                #    when `USE_TOLERANCE=False`)
                # --------------------------------------------------------------
                passed_conf, r_start, r_end, _active_hops, bridged_drops = cls.trace_note_with_dropout_tolerance(
                    rms_hops=rms_hops,
                    cqt_hops=cqt_wobble_hops,
                    seed_rel=rel_seed,
                    sustain_rms_floor=sustain_rms_floor,
                    sustain_cqt_floor=sustain_cqt_floor,
                    avail_mask=avail_win,
                    onset_rel_set=onset_rel_set,
                    min_sustained_hops=rule_of_5_hops,
                    max_dropout_hops=(cls.MAX_DROPOUT_HOPS if use_tol else 0),
                    use_tolerance=use_tol,
                )

                if not passed_conf:
                    discarded_rule5_count += 1
                    consec_fail += 1
                    if use_tol:
                        # Tolerant mode: only mark the single tested seed hop so neighboring
                        # frames of a valid note are NEVER prematurely blanked
                        local_tested[idx_n, seed_hop] = 0.0
                    else:
                        # Strict mode: blank `[h_start - 1 : h_end + 1]` in `local_tested`
                        h_s_fail = win_h0 + r_start
                        h_e_fail = win_h0 + r_end
                        local_tested[idx_n, max(0, h_s_fail - 1) : min(n_hops, h_e_fail + 1)] = 0.0
                    if _trial >= 80 and consec_fail >= max(180, target_notes * 2):
                        break
                    continue

                bridged_dropout_frames_count += bridged_drops
                h_start = win_h0 + r_start
                h_end = win_h0 + r_end

                seg_rel_start = (h_start - win_h0) * hop_length
                seg_rel_end = (h_end - win_h0) * hop_length
                fund_note = midi_n
                fund_idx = idx_n
                fund_iso = iso_wave[seg_rel_start:seg_rel_end]
                fund_rms_slice = rms_hops[h_start - win_h0 : h_end - win_h0]
                fund_mean_rms = float(np.mean(fund_rms_slice)) if len(fund_rms_slice) > 0 else seed_rms

                # Sub-octave fundamental sensing (-12 semitones = f0 / 2)
                min_sub_hops = (rule_of_5_hops - cls.MAX_DROPOUT_HOPS) if use_tol else rule_of_5_hops
                if (midi_n - 12) >= min_midi:
                    sub_note = midi_n - 12
                    sub_idx = sub_note - min_midi
                    if np.mean(local_tested[sub_idx, h_start:h_end]) > (0.35 if use_tol else 0.50):
                        sub_rms_hops, sub_iso = cls._isolate_frequency_band_hops(
                            y_sweep, sub_note, h_start, h_end, hop_length, use_tolerance=use_tol
                        )
                        if len(sub_rms_hops) >= min_sub_hops:
                            sub_mean_rms = float(np.mean(sub_rms_hops))
                            sub_valid_hops = int(np.sum(sub_rms_hops >= max(min_rms_gate, sub_mean_rms * 0.34)))
                            if sub_valid_hops >= min_sub_hops and sub_mean_rms >= fund_mean_rms * (0.45 if use_tol else 0.48):
                                fund_note = sub_note
                                fund_idx = sub_idx
                                fund_iso = sub_iso
                                fund_mean_rms = sub_mean_rms

                # --------------------------------------------------------------
                # 5. Note Locking and Subtraction
                #    * `USE_TOLERANCE = True`: Only masks the exact `fund_idx` in
                #      `global_tested_mask` so adjacent semitones (e.g. vibrato or
                #      chromatic passing tones in later residual passes) remain open.
                #    * `USE_TOLERANCE = False`: Blanks `[fund_idx - 1 .. fund_idx + 1]`
                #      across both `local_tested` and `global_tested_mask`.
                # --------------------------------------------------------------
                if not _lock_note(
                    m_note=fund_note,
                    h_on=h_start,
                    h_off=h_end,
                    mean_band_rms=fund_mean_rms,
                    is_oct_stack=False,
                ):
                    local_tested[fund_idx, seed_hop] = 0.0
                    continue

                consec_fail = 0
                global_hop_polyphony[h_start:h_end] += 1
                # Mask the locked note out of the candidate array (in addition to the waveform
                # subtraction below) so the very next draw is forced to find a NEW note
                if use_tol:
                    global_tested_mask[fund_idx, h_start:h_end] = 0.0
                    for nb in range(max(0, fund_idx - 1), min(num_notes, fund_idx + 2)):
                        local_tested[nb, h_start:h_end] = 0.0
                        cand_weights[nb, h_start:h_end] = 0.0
                else:
                    for nb in range(max(0, fund_idx - 1), min(num_notes, fund_idx + 2)):
                        local_tested[nb, h_start:h_end] = 0.0
                        cand_weights[nb, h_start:h_end] = 0.0
                        global_tested_mask[nb, h_start:h_end] = 0.0

                cls._subtract_isolated_band_from_audio(
                    y_audio=y_sweep,
                    isolated_wave=fund_iso,
                    start_sample=h_start * hop_length,
                    scale=1.0,
                )

                # --------------------------------------------------------------
                # 6. Octave Sensing & Harmonic Overtone Masking
                #    Harmonic multiples of fundamental `f_0` in 12-TET semitones:
                #      2 * f_0 -> 12 * log2(2) = +12.00 semitones (Octave)
                #      3 * f_0 -> 12 * log2(3) = +19.02 semitones (Octave + Fifth)
                #      4 * f_0 -> 12 * log2(4) = +24.00 semitones (Double Octave)
                # --------------------------------------------------------------
                for harm_mult, semi_offset, distinct_amp_ratio in (
                    (2, 12, 0.82 if use_tol else 0.88),
                    (3, 19, 0.92 if use_tol else 0.95),
                    (4, 24, 0.75 if use_tol else 0.82),
                ):
                    harm_note = fund_note + semi_offset
                    if harm_note > max_midi:
                        continue
                    harm_idx = harm_note - min_midi
                    harm_rms_hops, harm_iso = cls._isolate_frequency_band_hops(
                        y_sweep, harm_note, h_start, h_end, hop_length, use_tolerance=use_tol
                    )
                    harm_mean_rms = float(np.mean(harm_rms_hops)) if len(harm_rms_hops) > 0 else 0.0
                    harm_sustained_hops = (
                        int(np.sum(harm_rms_hops >= max(min_rms_gate, harm_mean_rms * 0.36)))
                        if len(harm_rms_hops) > 0
                        else 0
                    )

                    if (
                        harm_mult in (2, 4)
                        and harm_sustained_hops >= min_sub_hops
                        and harm_mean_rms > (fund_mean_rms * distinct_amp_ratio)
                        and np.all(global_hop_polyphony[h_start:h_end] < effective_poly)
                    ):
                        if _lock_note(
                            m_note=harm_note,
                            h_on=h_start,
                            h_off=h_end,
                            mean_band_rms=harm_mean_rms,
                            is_oct_stack=True,
                        ):
                            stacked_octaves_count += 1
                            consec_fail = 0
                            global_hop_polyphony[h_start:h_end] += 1
                            local_tested[harm_idx, h_start:h_end] = 0.0
                            global_tested_mask[harm_idx, h_start:h_end] = 0.0
                            cls._subtract_isolated_band_from_audio(
                                y_audio=y_sweep,
                                isolated_wave=harm_iso,
                                start_sample=h_start * hop_length,
                                scale=1.0,
                            )
                    else:
                        masked_overtones_count += 1
                        if use_tol:
                            # Tolerant mode: softly attenuate only the exact harmonic bin (0.25x)
                            # in the current sweep without permanently blanking `global_tested_mask`
                            local_tested[harm_idx, h_start:h_end] *= 0.25
                            cand_weights[harm_idx, h_start:h_end] *= 0.25
                            cls._subtract_isolated_band_from_audio(
                                y_audio=y_sweep,
                                isolated_wave=harm_iso,
                                start_sample=h_start * hop_length,
                                scale=0.55,
                            )
                        else:
                            # Strict mode: aggressively zero overtone neighborhood and subtract 88%
                            for nb_h in range(max(0, harm_idx - 1), min(num_notes, harm_idx + 2)):
                                local_tested[nb_h, h_start:h_end] = 0.0
                                global_tested_mask[nb_h, h_start:h_end] *= 0.06
                                cand_weights[nb_h, h_start:h_end] *= 0.06
                            cls._subtract_isolated_band_from_audio(
                                y_audio=y_sweep,
                                isolated_wave=harm_iso,
                                start_sample=h_start * hop_length,
                                scale=0.88,
                            )

            return sweep_events

        # =====================================================================
        # DUAL-SWEEP EXTRACTION ON THE HPSS HARMONIC ARRAY (OR RAW MIX IN OMNI MODE)
        #   Sweep 1 (Strict, 0% wobble)   -> lock loud core melodies (-40 dB), subtract them
        #   Sweep 2 (Wide Net HDR loop)   -> up to 500 loops (-40 -> -80 dB @ -1 dB/loop)
        #                                    with smart early stopping (Decay Curve & Noise Trap)
        # =====================================================================
        max_loop_iters = cls.MAX_RECURSIVE_ITERATIONS  # 500 safety limit; smart kill switch governs exit
        master_midi_events: List[MIDINoteEvent] = []
        current_residual_audio = y_orig.copy()
        current_residual_cqt = cqt_orig_mag.copy()

        current_residual_rms = initial_rms
        current_energy_ratio = 1.0
        last_min_db = -40.0
        gained_history: List[int] = []
        stop_reason = "silent_or_short_input" if skip_pitch else "completed"

        iteration_history: List[Dict[str, Any]] = []
        iteration_logs: List[str] = []
        rms_progression: List[float] = [round(initial_rms, 4)]

        def _synthesize_and_subtract() -> None:
            """Synthesize cumulative MIDI -> subtract its spectrogram from the original -> residual."""
            nonlocal current_residual_audio, current_residual_cqt, current_residual_rms, current_energy_ratio
            try:
                if master_midi_events:
                    current_residual_audio, current_residual_cqt, _cqt_synth, res_metrics = cls.compute_closed_loop_residual(
                        y_orig=y_orig,
                        cqt_orig_mag=cqt_orig_mag,
                        initial_events=master_midi_events,
                        total_pal_frames=total_pal_frames,
                        d_orig=d_orig_stft,
                        y_subtracted_base=current_residual_audio,
                    )
                    current_residual_rms = float(res_metrics.get("residual_rms", 0.0))
                    current_energy_ratio = float(res_metrics.get("residual_energy_ratio", 1.0))
                else:
                    current_residual_rms = float(np.sqrt(np.maximum(0.0, np.mean(current_residual_audio * current_residual_audio))))
            except Exception:
                current_residual_rms = float(np.sqrt(np.maximum(0.0, np.mean(current_residual_audio * current_residual_audio)))) if len(current_residual_audio) > 0 else 0.0
            if not math.isfinite(current_residual_rms):
                current_residual_rms = 0.0
            if not math.isfinite(current_energy_ratio):
                current_energy_ratio = 1.0
            rms_progression.append(round(current_residual_rms, 4))

        def _record_state(
            sweep_name: str,
            label: str,
            iter_idx: int,
            new_gained: int,
            mid_name: str,
            min_amp_db_val: float,
        ) -> None:
            """Log/save the cumulative MIDI state after a sweep or loop iteration."""
            iter_smoothed, _ = cls.apply_legato_smoothing(
                events=master_midi_events,
                legato_gap_ms=legato_gap_ms,
                min_blip_ms=min_blip_ms,
                total_pal_frames=total_pal_frames,
            )
            iteration_history.append({
                "iteration": iter_idx,
                "sweep": sweep_name,
                "min_amp_db": round(float(min_amp_db_val), 1),
                "new_notes_gained": new_gained,
                "cumulative_raw_notes": len(master_midi_events),
                "cumulative_smoothed_notes": len(iter_smoothed),
                "residual_rms": round(current_residual_rms, 4),
                "residual_energy_ratio": round(current_energy_ratio, 3),
            })
            iteration_logs.append(
                f"  [{label} @ {min_amp_db_val:5.1f}dB] +{new_gained:3d} new notes -> "
                f"Cumulative Master MIDI = {len(master_midi_events):3d} raw ({len(iter_smoothed):3d} legato-smoothed) | "
                f"Residual RMS = {current_residual_rms:.4f} (Harmonic Energy = {current_energy_ratio * 100.0:4.1f}%)"
            )
            if intermediate_midi_dir:
                os.makedirs(intermediate_midi_dir, exist_ok=True)
                cls.write_midi_file(
                    iter_smoothed,
                    os.path.join(intermediate_midi_dir, mid_name),
                    title=f"{label} Cumulative MIDI",
                )

        # ---------------------------------------------------------------------
        # SWEEP 1 (STRICT): 0% pitch wobble, zero-dropout Rule of 5, center-bin CQT only.
        # Locks in the loudest (-40 dB), most confident core melodies and subtracts them.
        # ---------------------------------------------------------------------
        strict_sweep_notes = 0
        if not skip_pitch:
            if progress_cb:
                progress_cb(
                    0.54,
                    "Stage 3/4: MIDI Extraction — Sweep 1/2 (Strict, 0% wobble @ -40 dB): locking core melodies...",
                )
            s1_target = max(8, int((n_hops * 0.36) / 5.0))
            s1_notes = _run_stochastic_sweep(
                y_sweep=current_residual_audio,
                cqt_sweep_mag=current_residual_cqt,
                pass_id=1,
                target_notes=s1_target,
                max_trials=max(240, s1_target * 9),
                use_tol=False,
                min_amp_db=-40.0,
            )
            strict_sweep_notes = len(s1_notes)
            master_midi_events.extend(s1_notes)
            if strict_sweep_notes > 0:
                _synthesize_and_subtract()
            else:
                rms_progression.append(round(current_residual_rms, 4))
            _record_state("strict", "Sweep 1 Strict 0%", 0, strict_sweep_notes, "iter_00_strict_sweep.mid", -40.0)
            if current_energy_ratio <= 0.10:
                stop_reason = "confidence_90_achieved"
                iteration_logs.append(
                    f"  [Success: 90% Confidence Target] Sweep 1 achieved residual_energy_ratio="
                    f"{current_energy_ratio:.3f} <= 0.10 ({(1.0 - current_energy_ratio) * 100.0:.1f}% energy captured) -> complete."
                )

        # ---------------------------------------------------------------------
        # SWEEP 2 (WIDE NET, 90% CONFIDENCE + CMA GUARDRAIL HDR LOOP):
        #   Runs while residual_energy_ratio > 0.10 (targeting 90% extraction confidence)
        #   up to 500 loops without hard reliance on `max_iterations`.
        #   Starts `current_min_db` at `-40.0` on Iteration 1 and subtracts `1.0` dB
        #   each loop down to a floor of `-80.0` dB, passing `current_min_db` directly
        #   into `_run_stochastic_sweep`.
        #   Safety Breakers (`gained_history`):
        #     * Condition A (CMA Safety Breaker): running_avg = total_notes / iteration;
        #       if iteration > 5 and new_gained < 0.15 * running_avg, break.
        #     * Condition B (Noise Trap): if len(gained_history) >= 4 and
        #       (max(last_4) - min(last_4)) <= 3 and (sum(last_4) / 4.0) > 10, break.
        # ---------------------------------------------------------------------
        iteration = 0
        while not skip_pitch and current_energy_ratio > 0.10 and iteration < max_loop_iters:
            iteration += 1
            current_min_db = max(-80.0, -40.0 - float(iteration - 1) * 1.0)
            last_min_db = current_min_db

            iter_target = max(8, int((n_hops * max(0.18, 0.36 * (0.90 ** (iteration - 1)))) / 5.0))
            iter_trials = max(240, iter_target * (11 if wide_net_tol else 9))

            if progress_cb:
                prog_val = 0.56 + 0.20 * min(1.0, iteration / 41.0)
                progress_cb(
                    prog_val,
                    f"Stage 3/4: MIDI Extraction — Sweep 2/2 (Wide Net, HDR {current_min_db:.1f} dB) "
                    f"Loop {iteration}/{max_loop_iters} "
                    f"(Cumulative MIDI={len(master_midi_events)} notes, Residual={current_energy_ratio * 100.0:.1f}%)...",
                )

            # A. Extract notes from residual audio & spectrogram using dynamic `current_min_db`
            new_iter_notes = _run_stochastic_sweep(
                y_sweep=current_residual_audio,
                cqt_sweep_mag=current_residual_cqt,
                pass_id=iteration + 1,
                target_notes=iter_target,
                max_trials=iter_trials,
                use_tol=wide_net_tol,
                min_amp_db=current_min_db,
            )
            new_gained = len(new_iter_notes)
            gained_history.append(new_gained)

            # B. Append newly discovered notes to the master MIDI array
            master_midi_events.extend(new_iter_notes)

            # C. Synthesize cumulative MIDI -> Subtract from original -> Calculate residual energy
            if new_gained > 0:
                _synthesize_and_subtract()
            else:
                rms_progression.append(round(current_residual_rms, 4))
            _record_state(
                "wide_net",
                f"Sweep 2 Iter {iteration:03d}/{max_loop_iters:03d}",
                iteration,
                new_gained,
                f"iter_{iteration:03d}_cumulative.mid",
                current_min_db,
            )

            # D. 90% Confidence Target (`residual_energy_ratio <= 0.10`)
            if current_energy_ratio <= 0.10:
                stop_reason = "confidence_90_achieved"
                iteration_logs.append(
                    f"  [Success: 90% Confidence Target] Iter {iteration}: residual_energy_ratio="
                    f"{current_energy_ratio:.3f} <= 0.10 ({(1.0 - current_energy_ratio) * 100.0:.1f}% energy captured) -> complete."
                )
                break

            # E. Cumulative Moving Average (CMA) Safety Breaker & Noise Trap (`gained_history`)
            total_notes_gained = sum(gained_history)
            running_avg = total_notes_gained / float(iteration)

            # Condition A (CMA Safety Breaker / Decay Curve)
            if iteration > 5 and float(new_gained) < (running_avg * 0.15):
                stop_reason = "condition_a_decay_curve"
                iteration_logs.append(
                    f"  [Kill Switch: Condition A (CMA Breaker)] Iter {iteration}: +{new_gained} < 15% of "
                    f"CMA ({running_avg:.2f}) -> track exhausted."
                )
                break

            # Condition B (Noise Trap)
            if len(gained_history) >= 4:
                last_4 = gained_history[-4:]
                last_4_var = max(last_4) - min(last_4)
                moving_avg = sum(last_4) / 4.0
                if last_4_var <= 3 and moving_avg > 10.0:
                    stop_reason = "condition_b_noise_trap"
                    iteration_logs.append(
                        f"  [Kill Switch: Condition B (Noise Trap)] Iter {iteration}: last_4={last_4} "
                        f"(max-min={last_4_var} <= 3, moving_avg={moving_avg:.1f} > 10) -> stuck in noise trap."
                    )
                    break

            # Floor safety exit if HDR already reached -80.0 dB and gained 0 notes across 5 consecutive floor passes
            if iteration > 45 and current_min_db <= -80.0 and sum(gained_history[-5:]) == 0:
                stop_reason = "floor_exhausted"
                break
        else:
            if iteration >= max_loop_iters:
                stop_reason = "safety_cap_500"

        # =====================================================================
        # 2 & 3. LEGATO NOTE SMOOTHING (UN-CULLED BY DEFAULT; CULL ONLY FOR SID)
        # =====================================================================
        if progress_cb:
            mode_tag = "3-voice culling" if cull_to_3_voices else "un-culled polyphonic timeline"
            progress_cb(
                0.77,
                f"Stage 3/4: MIDI Extraction — Legato smoothing (gap<={legato_gap_ms:.0f}ms, blip<{min_blip_ms:.0f}ms) -> {mode_tag}...",
            )
        combined_raw_events = master_midi_events + perc_events
        if cull_to_3_voices:
            all_extracted_events, cull_stats = cls.smart_voice_allocation_and_cull(
                events=combined_raw_events,
                total_pal_frames=total_pal_frames,
                max_voices=3,
                legato_gap_ms=legato_gap_ms,
                min_blip_ms=min_blip_ms,
            )
        else:
            all_extracted_events, legato_stats = cls.apply_legato_smoothing(
                events=combined_raw_events,
                legato_gap_ms=legato_gap_ms,
                min_blip_ms=min_blip_ms,
                total_pal_frames=total_pal_frames,
                enforce_3_voice_cap=False,
            )
            cull_stats = {
                "combined_before_cull": len(combined_raw_events),
                "culled_notes_kept": len(all_extracted_events),
                "culled_notes_dropped": 0,
                "merged_legato_gaps": legato_stats["merged_legato_gaps"],
                "legato_merged_notes": legato_stats["merged_legato_gaps"],
                "eliminated_blips": legato_stats["eliminated_blips"],
                "blip_notes_removed": legato_stats["eliminated_blips"],
            }

        pitched_events = [e for e in all_extracted_events if e.role != "percussion"]
        avg_note_ms = (
            float(np.mean([e.duration_frames * 20.0 for e in pitched_events]))
            if pitched_events
            else 0.0
        )

        initial_iter_notes = iteration_history[0]["new_notes_gained"] if iteration_history else 0
        residual_loop_notes = max(0, len(master_midi_events) - initial_iter_notes)

        stats: Dict[str, Any] = {
            "total_frames": total_pal_frames,
            "duration_sec": total_pal_frames / 50.0,
            "note_count": len(all_extracted_events),
            "use_tolerance": wide_net_tol,
            "omni_mode": omni_active,
            "random_seed": rng_seed,
            "hpss_enabled": hpss_ok,
            "hpss_percussive_onsets": perc_onset_total,
            "hpss_drum_note": cls.HPSS_DRUM_NOTE,
            "strict_sweep_notes": strict_sweep_notes,
            "wide_net_notes": max(0, len(master_midi_events) - strict_sweep_notes),
            "hdr_min_db_start": -40.0,
            "hdr_min_db_end": round(float(last_min_db), 1),
            "gained_history": gained_history,
            "sweep2_stop_reason": stop_reason,
            "recursive_iterations": iteration,
            "max_iterations_limit": max_loop_iters,
            "initial_pass_notes": initial_iter_notes,
            "residual_recovered_notes": residual_loop_notes,
            "cumulative_raw_notes": len(master_midi_events),
            "combined_before_cull": cull_stats["combined_before_cull"],
            "culled_notes_dropped": cull_stats["culled_notes_dropped"],
            "merged_legato_gaps": cull_stats["merged_legato_gaps"],
            "legato_merged_notes": cull_stats["merged_legato_gaps"],
            "eliminated_blips": cull_stats["eliminated_blips"],
            "blip_notes_removed": cull_stats["eliminated_blips"],
            "legato_gap_ms": round(float(legato_gap_ms), 1),
            "min_blip_ms": round(float(min_blip_ms), 1),
            "cull_to_3_voices": bool(cull_to_3_voices),
            "tuning_offset_cents": tuning_offset_cents,
            "a4_tuning_hz": round(440.0 * (2.0 ** (tuning_offset_cents / 1200.0)), 2),
            "lead_notes": sum(1 for e in all_extracted_events if e.role == "lead"),
            "harmony_notes": sum(1 for e in all_extracted_events if e.role == "harmony"),
            "bass_notes": sum(1 for e in all_extracted_events if e.role == "bass"),
            "percussion_notes": sum(1 for e in all_extracted_events if e.role == "percussion"),
            "pass_1_notes": pass_layer_counts.get(1, 0),
            "pass_2_notes": pass_layer_counts.get(2, 0),
            "pass_3_notes": pass_layer_counts.get(3, 0),
            "stochastic_trials": stochastic_trials_run,
            "discarded_rule_of_5": discarded_rule5_count,
            "bridged_dropout_frames": bridged_dropout_frames_count,
            "pitch_wobble_pct": cls.PITCH_WOBBLE_PCT if wide_net_tol else 0.0,
            "adaptive_noise_floor_db": round(float(last_min_db), 1),
            "masked_overtones": masked_overtones_count,
            "stacked_octaves": stacked_octaves_count,
            "avg_note_duration_ms": round(avg_note_ms, 1),
            "cqt_bins_per_octave": bins_per_octave,
            "cqt_hop_length": hop_length,
            "rule_of_5_min_hops": rule_of_5_hops,
            "residual_rms_progression": rms_progression,
            "residual_energy_ratio": round(current_energy_ratio, 3),
            "iteration_history": iteration_history,
            "iteration_logs": iteration_logs,
        }
        if progress_cb:
            scope_lbl = "legato 3-voice notes" if cull_to_3_voices else "un-culled polyphonic notes"
            progress_cb(
                0.79,
                f"Stage 3/4: MIDI Extraction — {iteration} recursive iterations -> {stats['note_count']} {scope_lbl} "
                f"(MergedGaps={cull_stats['merged_legato_gaps']}, avg={stats['avg_note_duration_ms']:.0f}ms).",
            )
        return all_extracted_events, total_pal_frames, stats

    @staticmethod
    def _classify_note_role(midi_note: int) -> Tuple[str, int]:
        if midi_note < 52:       # Below E3 (~165 Hz) -> Bass (Channel 2)
            return "bass", 2
        if midi_note < 64:       # E3..D#4 -> Harmony / Mid (Channel 1)
            return "harmony", 1
        return "lead", 0         # E4 and above -> Lead Melody (Channel 0)

    @staticmethod
    def _encode_vlq(val: int) -> bytes:
        """Encode a non-negative integer as a Standard MIDI File Variable-Length Quantity."""
        val = max(0, int(val))
        out = [val & 0x7F]
        val >>= 7
        while val > 0:
            out.append((val & 0x7F) | 0x80)
            val >>= 7
        out.reverse()
        return bytes(out)

    @staticmethod
    def _decode_vlq(data: bytes, idx: int) -> Tuple[int, int]:
        """Decode a Standard MIDI File Variable-Length Quantity starting at `idx`."""
        val = 0
        while idx < len(data):
            b = data[idx]
            idx += 1
            val = (val << 7) | (b & 0x7F)
            if not (b & 0x80):
                break
        return val, idx

    @classmethod
    def write_midi_file(
        cls,
        events: List[MIDINoteEvent],
        output_mid_path: str,
        title: str = "C64 SID Transcription",
    ) -> int:
        """
        Write discrete `MIDINoteEvent` objects into a Standard MIDI File (`.mid`,
        SMF Format 1) with 5 tracks (Tempo/Meta, Lead, Harmony, Bass, Percussion).
        """
        tpqn = 500
        ticks_per_frame = 20  # 20ms at 120 BPM (500,000 us / 500 ticks = 1ms/tick)

        t0 = bytearray()
        title_b = title.encode("ascii", errors="replace")[:64]
        t0.extend(b"\x00\xFF\x03" + cls._encode_vlq(len(title_b)) + title_b)
        t0.extend(b"\x00\xFF\x51\x03\x07\xA1\x20")
        t0.extend(b"\x00\xFF\x2F\x00")

        track_defs = [
            ("Lead Voice 1", 0, 80, [e for e in events if e.role == "lead"]),
            ("Harmony Voice 2", 1, 81, [e for e in events if e.role == "harmony"]),
            ("Bass Voice 3", 2, 38, [e for e in events if e.role == "bass"]),
            ("Percussion Noise", 9, 0, [e for e in events if e.role == "percussion"]),
        ]

        chunks: List[bytes] = [b"MTrk" + struct.pack(">I", len(t0)) + bytes(t0)]

        for tr_name, ch, program, tr_events in track_defs:
            trk = bytearray()
            name_b = tr_name.encode("ascii")
            trk.extend(b"\x00\xFF\x03" + cls._encode_vlq(len(name_b)) + name_b)
            if ch != 9:
                trk.extend(bytes([0x00, 0xC0 | (ch & 0x0F), program & 0x7F]))

            midi_msgs: List[Tuple[int, int, int, int, int]] = []
            for ev in tr_events:
                on_tick = max(0, ev.start_frame * ticks_per_frame)
                off_tick = max(on_tick + ticks_per_frame, ev.end_frame * ticks_per_frame)
                midi_msgs.append((on_tick, 1, 0x90 | (ch & 0x0F), ev.note & 0x7F, max(1, min(127, ev.velocity))))
                midi_msgs.append((off_tick, 0, 0x80 | (ch & 0x0F), ev.note & 0x7F, 0))

            midi_msgs.sort(key=lambda m: (m[0], m[1], m[3]))
            last_tick = 0
            for tick, _ord, status, note, vel in midi_msgs:
                delta = max(0, tick - last_tick)
                last_tick = tick
                trk.extend(cls._encode_vlq(delta))
                trk.extend(bytes([status, note, vel]))

            trk.extend(b"\x00\xFF\x2F\x00")
            chunks.append(b"MTrk" + struct.pack(">I", len(trk)) + bytes(trk))

        header = b"MThd" + struct.pack(">IHHH", 6, 1, len(chunks), tpqn)
        midi_bytes = header + b"".join(chunks)

        try:
            os.makedirs(os.path.dirname(os.path.abspath(output_mid_path)), exist_ok=True)
            with open(output_mid_path, "wb") as f:
                f.write(midi_bytes)
            return len(midi_bytes)
        except OSError:
            return 0

    @classmethod
    def read_midi_file(cls, midi_path: str, max_duration_sec: float = 120.0) -> Tuple[bool, List[MIDINoteEvent], int, str]:
        """
        Parse an existing Standard MIDI File (`.mid` / `.midi`, Format 0 or 1)
        into discrete 50 Hz PAL `MIDINoteEvent` objects, filtering out notes outside
        the doable C64 SID range (`30..96`).
        """
        if not os.path.isfile(midi_path):
            return False, [], 0, f"MIDI file not found: {midi_path}"

        with open(midi_path, "rb") as f:
            raw = f.read()

        if len(raw) < 14 or raw[:4] != b"MThd":
            return False, [], 0, f"Invalid MIDI header in '{midi_path}'."

        hdr_len, _fmt, _ntrks, division = struct.unpack(">IHHH", raw[4:14])
        tpqn = max(1, division & 0x7FFF)
        tempo_us = 500000
        pos = 8 + hdr_len

        raw_note_events: List[Tuple[int, int, int, int, int]] = []

        while pos + 8 <= len(raw):
            chunk_id = raw[pos : pos + 4]
            chunk_len = struct.unpack(">I", raw[pos + 4 : pos + 8])[0]
            pos += 8
            chunk_end = min(len(raw), pos + chunk_len)
            if chunk_id != b"MTrk":
                pos = chunk_end
                continue

            idx = pos
            abs_tick = 0
            running_status = 0
            active_notes: Dict[Tuple[int, int], Tuple[int, int]] = {}

            while idx < chunk_end:
                delta, idx = cls._decode_vlq(raw, idx)
                abs_tick += delta
                if idx >= chunk_end:
                    break
                b = raw[idx]
                if b == 0xFF:
                    idx += 1
                    if idx >= chunk_end:
                        break
                    meta_type = raw[idx]
                    idx += 1
                    m_len, idx = cls._decode_vlq(raw, idx)
                    if meta_type == 0x51 and m_len == 3 and idx + 3 <= chunk_end:
                        tempo_us = (raw[idx] << 16) | (raw[idx + 1] << 8) | raw[idx + 2]
                    idx += m_len
                    continue
                if b in (0xF0, 0xF7):
                    idx += 1
                    s_len, idx = cls._decode_vlq(raw, idx)
                    idx += s_len
                    continue

                if b & 0x80:
                    running_status = b
                    idx += 1

                cmd = running_status & 0xF0
                ch = running_status & 0x0F

                if cmd in (0x80, 0x90):
                    if idx + 2 > chunk_end:
                        break
                    note = raw[idx] & 0x7F
                    vel = raw[idx + 1] & 0x7F
                    idx += 2
                    key = (ch, note)
                    if cmd == 0x90 and vel > 0:
                        active_notes[key] = (abs_tick, vel)
                    else:
                        if key in active_notes:
                            st_tick, st_vel = active_notes.pop(key)
                            raw_note_events.append((st_tick, max(st_tick + 1, abs_tick), note, st_vel, ch))
                elif cmd in (0xA0, 0xB0, 0xE0):
                    idx += 2
                elif cmd in (0xC0, 0xD0):
                    idx += 1
                else:
                    idx += 1

            for (ch, note), (st_tick, st_vel) in active_notes.items():
                raw_note_events.append((st_tick, st_tick + tpqn // 2, note, st_vel, ch))

            pos = chunk_end

        if not raw_note_events:
            return False, [], 0, "No playable MIDI note events found in file."

        us_per_tick = tempo_us / float(tpqn)
        max_allowed_frames = min(15000, max(50, int(max_duration_sec * 50)))
        events: List[MIDINoteEvent] = []
        max_frame_seen = 1

        for st_tick, end_tick, note, vel, ch in raw_note_events:
            if ch != 9 and (note < cls.MIN_MIDI_NOTE or note > cls.MAX_MIDI_NOTE):
                continue
            st_f = int(round((st_tick * us_per_tick) / 20000.0))
            end_f = max(st_f + 1, int(round((end_tick * us_per_tick) / 20000.0)))
            if st_f >= max_allowed_frames:
                continue
            end_f = min(max_allowed_frames, end_f)
            max_frame_seen = max(max_frame_seen, end_f)
            if ch == 9:
                role = "percussion"
            else:
                role, _ = cls._classify_note_role(note)
            events.append(
                MIDINoteEvent(
                    note=note,
                    velocity=vel,
                    start_frame=st_f,
                    end_frame=end_f,
                    channel=ch,
                    role=role,
                )
            )

        events.sort(key=lambda e: (e.start_frame, -e.note))
        return True, events, max_frame_seen, f"Parsed {len(events)} discrete MIDI notes ({max_frame_seen / 50.0:.1f}s)."


# =====================================================================
# STAGE 4: CLEAN MIDI -> 3-VOICE MOS 6581 SID COMPILER
# =====================================================================

class MIDIToSIDCompiler:
    """
    Stage 4 of the conversion pipeline:
    Translates discrete `MIDINoteEvent` timelines into 3-voice Commodore 64
    MOS 6581 SID register instructions at 50 Hz PAL frame rate, governed by
    `HardwareStressMode` (`safe`, `stressful`, `damaging`), with 12-byte
    run-length frame compression so full-length tracks fit cleanly inside
    standard C64 RAM (`$1000..$CF00`).
    """

    @staticmethod
    def hz_to_sid_reg(freq_hz: float) -> int:
        if freq_hz <= 0.0:
            return 0
        val = int(round(freq_hz * SID_PHASE_ACCUM / SID_PAL_CLOCK_HZ))
        return max(0, min(65535, val))

    @staticmethod
    def note_to_sid_reg(midi_note: int) -> int:
        """Look up the exact 16-bit PAL MOS 6581 register word from `C64_SID_FREQ_TABLE`."""
        entry = C64_SID_FREQ_TABLE.get(midi_note)
        if entry is not None:
            return int(entry["sid_reg"])
        et_hz = 440.0 * (2.0 ** ((midi_note - 69.0) / 12.0))
        return max(0, min(65535, int(round(et_hz * SID_PHASE_ACCUM / SID_PAL_CLOCK_HZ))))

    @classmethod
    def compile_midi_to_sid(
        cls,
        events: List[MIDINoteEvent],
        total_frames: int,
        output_sid_path: str,
        stress_mode: str = HardwareStressMode.SAFE,
        title: str = "MIDI-SID Translation",
        author: str = "Cassette SID Pipeline",
        progress_cb: ProgressCallback = None,
        legato_gap_ms: float = MIDITranscriber.DEFAULT_LEGATO_GAP_MS,
        min_blip_ms: float = MIDITranscriber.DEFAULT_MIN_BLIP_MS,
    ) -> Tuple[bool, Dict[str, Any], List[str]]:
        """
        Compile discrete `MIDINoteEvent` objects into a 124-byte header PSID v2
        `.sid` file with native 6502 `INIT` and RLE-streaming `PLAY` routines.
        Uses sticky oscillator locks across `[start_frame, end_frame)` and legato
        ADSR gate continuity so sustained polyphonic layers hold their assigned SID
        voices without mid-note voice-swapping jitter or disconnected key-press gaps.
        """
        logs: List[str] = []
        stress_key = HardwareStressMode.normalize(stress_mode)
        profile = HardwareStressMode.get_profile(stress_key)

        if progress_cb:
            progress_cb(0.82, f"Stage 4/4: SID Generation — Smart Voice Allocation & 3-Voice SID compilation {profile['label']}...")

        max_frames = max(1, min(total_frames, 15000))
        # Ensure combined notes are sorted by Smart Voice Priority (continuous sustained melodies
        # and prominent basslines prioritized over short percussive transients), smoothed via
        # Legato Note Smoothing, and culled to 3 voices
        if events and any(getattr(e, "priority_score", 0.0) == 0.0 for e in events):
            events, _ = MIDITranscriber.smart_voice_allocation_and_cull(
                events=events,
                total_pal_frames=max_frames,
                max_voices=3,
                legato_gap_ms=legato_gap_ms,
                min_blip_ms=min_blip_ms,
            )

        frame_buckets: List[List[MIDINoteEvent]] = [[] for _ in range(max_frames)]
        for ev in events:
            s = max(0, ev.start_frame)
            e = min(max_frames, ev.end_frame)
            for f_idx in range(s, e):
                frame_buckets[f_idx].append(ev)

        raw_11b_frames: List[bytes] = []
        active_frames = 0
        percussion_frames = 0
        multiplexed_frames = 0
        sample_notes_log: List[str] = []

        # Sticky oscillator locks for Voices 1, 2, 3 so sustained notes hold their voice
        locked_voices: List[Optional[MIDINoteEvent]] = [None, None, None]

        for f_idx in range(max_frames):
            active = frame_buckets[f_idx]
            pitched = [ev for ev in active if ev.role != "percussion"]
            perc = [ev for ev in active if ev.role == "percussion" and f_idx == ev.start_frame]

            # Sort active pitched notes by Smart Voice Priority (sustained melodies & prominent
            # basslines first), simultaneous octave-stack pairs, layer, velocity & pitch
            pitched.sort(
                key=lambda e: (
                    -getattr(e, "priority_score", 0.0),
                    0 if getattr(e, "is_octave_stack", False) else 1,
                    e.layer,
                    -e.velocity,
                    -e.note,
                )
            )
            unique_pitched: List[MIDINoteEvent] = []
            seen_pitches: set = set()
            for ev in pitched:
                if ev.note not in seen_pitches:
                    seen_pitches.add(ev.note)
                    unique_pitched.append(ev)

            # Strict 3-voice hardware limit per frame
            cand = unique_pitched[:3]

            # Release any sticky voice locks whose sustained note has ended
            for v_slot in range(3):
                lk = locked_voices[v_slot]
                if lk is not None and (f_idx >= lk.end_frame or lk not in cand):
                    locked_voices[v_slot] = None

            v1_ev: Optional[MIDINoteEvent] = None
            v2_ev: Optional[MIDINoteEvent] = None
            v3_ev: Optional[MIDINoteEvent] = None

            # Preserve existing sticky sustained notes on their assigned oscillators first
            v1_ev, v2_ev, v3_ev = locked_voices[0], locked_voices[1], locked_voices[2]
            used_notes = {ev.note for ev in (v1_ev, v2_ev, v3_ev) if ev is not None}
            rem = [ev for ev in cand if ev.note not in used_notes]

            # Prefer role-matched oscillator slots for newly starting sustained notes
            for ev in list(rem):
                if ev.role == "bass" and v3_ev is None:
                    v3_ev = ev
                    rem.remove(ev)
                elif ev.role == "lead" and v1_ev is None:
                    v1_ev = ev
                    rem.remove(ev)
                elif ev.role == "harmony" and v2_ev is None:
                    v2_ev = ev
                    rem.remove(ev)

            # Assign any remaining simultaneous polyphonic layer notes to open oscillator slots
            if v1_ev is None and rem:
                v1_ev = rem.pop(0)
            if v2_ev is None and rem:
                v2_ev = rem.pop(0)
            if v3_ev is None and rem:
                v3_ev = rem.pop(0)

            locked_voices = [v1_ev, v2_ev, v3_ev]

            v1_hz = v1_ev.freq_hz if v1_ev else 0.0
            v2_hz = v2_ev.freq_hz if v2_ev else 0.0
            v3_hz = v3_ev.freq_hz if v3_ev else 0.0

            r1 = v1_ev.sid_reg if v1_ev else 0
            r2 = v2_ev.sid_reg if v2_ev else 0
            r3 = v3_ev.sid_reg if v3_ev else 0

            # Legato ADSR gate continuity: keep gate=1 across sustained notes and legato
            # pitch transitions; only release for 1 frame on end_frame - 1 when the exact
            # same pitch is re-articulated on the very next PAL frame.
            def _calc_legato_gate(v_ev: Optional[MIDINoteEvent]) -> int:
                if v_ev is None:
                    return 0
                if v_ev.duration_frames >= 3 and f_idx == v_ev.end_frame - 1 and (f_idx + 1) < max_frames:
                    if any(ne.note == v_ev.note and ne.start_frame == f_idx + 1 for ne in frame_buckets[f_idx + 1]):
                        return 0
                return 1

            v1_gate = _calc_legato_gate(v1_ev)
            v2_gate = _calc_legato_gate(v2_ev)
            v3_gate = _calc_legato_gate(v3_ev)

            fc_hi = int(profile["base_cutoff_hi"])
            mode_vol = int(profile["base_mode_vol"])

            if stress_key == HardwareStressMode.SAFE:
                v1_ctrl = (0x40 | v1_gate) if v1_ev else 0x40  # Clean Pulse lead / Pass 1
                v2_ctrl = (0x20 | v2_gate) if v2_ev else 0x20  # Clean Sawtooth harmony / Pass 2
                # Prioritize sustained basslines/melodies over short percussive transients
                if perc:
                    v3_hz = 660.0 if perc[0].note <= 38 else 1180.0
                    r3 = cls.hz_to_sid_reg(v3_hz)
                    v3_ctrl = 0x81
                else:
                    v3_ctrl = (0x20 | v3_gate) if v3_ev else 0x20
                if v1_ev is not None:
                    fc_hi = max(0x68, min(0xD8, int(0x74 + (v1_ev.note - 48) * 1.5)))

            elif stress_key == HardwareStressMode.STRESSFUL:
                v1_wave = 0x60 if (f_idx & 2) else 0x40
                v2_wave = 0x30 if (f_idx & 1) else 0x20
                v1_ctrl = (v1_wave | v1_gate) if v1_ev else 0x40
                v2_ctrl = (v2_wave | v2_gate) if v2_ev else 0x20
                if perc:
                    v3_hz = 740.0 if perc[0].note <= 38 else 1420.0
                    r3 = cls.hz_to_sid_reg(v3_hz)
                    v3_ctrl = 0x81
                else:
                    v3_ctrl = (0x20 | v3_gate) if v3_ev else 0x20
                lfo = int(26.0 * math.sin(f_idx * 0.20))
                lead_track = int((v1_ev.note - 40) * 2.0) if v1_ev else 32
                fc_hi = max(0x30, min(0xEC, 0x5C + lead_track + lfo))

            else:  # HardwareStressMode.DAMAGING
                if v1_ev is not None:
                    v1_base = 0x70 if (f_idx % 3 == 0) else (0x46 if (f_idx % 3 == 1) else 0x62)
                    v1_ctrl = v1_base | v1_gate
                    v1_hz *= 1.0 + 0.006 * math.sin(f_idx * 1.0)
                    r1 = cls.hz_to_sid_reg(v1_hz)
                else:
                    v1_ctrl = 0x40

                if v2_ev is not None:
                    v2_base = 0x14 if (f_idx & 1) else 0x32
                    v2_ctrl = v2_base | v2_gate
                else:
                    v2_ctrl = 0x20

                if perc:
                    v3_hz = 880.0 if perc[0].note <= 38 else 1640.0
                    r3 = cls.hz_to_sid_reg(v3_hz)
                    v3_ctrl = 0x81
                else:
                    v3_ctrl = (0x22 | v3_gate) if v3_ev else 0x20

                sweep = int(52.0 * math.sin(f_idx * 0.35))
                fc_hi = max(0x20, min(0xF8, 0x78 + sweep))
                filt_modes = (0x10, 0x30, 0x50, 0x70)
                f_mode = filt_modes[(f_idx // 4) % len(filt_modes)]
                vol_nib = 0x0F if (f_idx & 1) else 0x0D
                mode_vol = f_mode | vol_nib

            if v1_ctrl == 0xFF:
                v1_ctrl = 0x71

            r1 = max(0, min(0xFFFF, int(r1)))
            r2 = max(0, min(0xFFFF, int(r2)))
            r3 = max(0, min(0xFFFF, int(r3)))

            frame_rec = bytes([
                r1 & 0xFF, (r1 >> 8) & 0xFF, v1_ctrl & 0xFF,
                r2 & 0xFF, (r2 >> 8) & 0xFF, v2_ctrl & 0xFF,
                r3 & 0xFF, (r3 >> 8) & 0xFF, v3_ctrl & 0xFF,
                fc_hi & 0xFF,
                mode_vol & 0xFF,
            ])
            raw_11b_frames.append(frame_rec)

            if (v1_ctrl & 1) or (v2_ctrl & 1) or (v3_ctrl & 1):
                active_frames += 1
            if v3_ctrl & 0x80:
                percussion_frames += 1

            if f_idx in (0, 25, 75, 150) or (f_idx == max_frames // 2):
                n1_str = MIDITranscriber.midi_note_to_name(v1_ev.note) if v1_ev else "---"
                n2_str = MIDITranscriber.midi_note_to_name(v2_ev.note) if v2_ev else "---"
                n3_str = "DRM" if (v3_ctrl & 0x80) else (MIDITranscriber.midi_note_to_name(v3_ev.note) if v3_ev else "---")
                sample_notes_log.append(
                    f"  [Frame {f_idx:4d} ({f_idx * 0.02:5.2f}s)] "
                    f"V1={n1_str:3s}({v1_hz:6.1f}Hz/${v1_ctrl:02X}) | "
                    f"V2={n2_str:3s}({v2_hz:6.1f}Hz/${v2_ctrl:02X}) | "
                    f"V3={n3_str:3s}({v3_hz:6.1f}Hz/${v3_ctrl:02X}) | "
                    f"FC=${fc_hi:02X} ModeVol=${mode_vol:02X}"
                )

        if progress_cb:
            progress_cb(0.89, "Stage 4/4: SID Generation — Assembling 6502 RLE PSID v2 binary...")

        # Pack consecutive identical 11-byte PAL frames into 12-byte RLE entries:
        # [0..10] 11 SID bytes | [11] extra hold frames (0 = 1 frame total, 255 = 256 frames total)
        # Keep table strictly below $CF00 (max 4,040 entries = 48,480 bytes) so $D000-$FFFF I/O & KERNAL are untouched
        max_rle_entries = 4040
        frame_bytes = bytearray()
        rle_entries = 0
        idx = 0
        n_raw = len(raw_11b_frames)
        frames_covered = 0

        while idx < n_raw and rle_entries < max_rle_entries:
            cur = raw_11b_frames[idx]
            extra_hold = 0
            while (idx + 1 + extra_hold) < n_raw and extra_hold < 255 and raw_11b_frames[idx + 1 + extra_hold] == cur:
                extra_hold += 1
            frame_bytes.extend(cur)
            frame_bytes.append(extra_hold & 0xFF)
            rle_entries += 1
            idx += 1 + extra_hold
            frames_covered += 1 + extra_hold

        # Append 12-byte end-of-song sentinel entry (V1_Ctrl == 0xFF triggers loop reset in 6502 PLAY routine)
        frame_bytes.extend([0x00, 0x00, 0xFF, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xA0, 0x1F, 0x00])

        load_addr = 0x1000
        init_addr = 0x1000
        init_len = 76
        play_len = 109
        play_addr = load_addr + init_len
        data_addr = play_addr + play_len
        data_lo = data_addr & 0xFF
        data_hi = (data_addr >> 8) & 0xFF

        init_code = bytes([
            # Initialize zero-page table pointer $FC/$FD -> data_addr (8 B)
            0xA9, data_lo, 0x85, 0xFC,
            0xA9, data_hi, 0x85, 0xFD,
            # Initialize RLE hold counter $FE = 0 (4 B)
            0xA9, 0x00, 0x85, 0xFE,
            # Set SID Filter Resonance/Routing ($D417), Cutoff ($D416), Mode/Vol ($D418) (15 B)
            0xA9, int(profile["filter_res_route"]) & 0xFF, 0x8D, 0x17, 0xD4,
            0xA9, int(profile["base_cutoff_hi"]) & 0xFF, 0x8D, 0x16, 0xD4,
            0xA9, int(profile["base_mode_vol"]) & 0xFF, 0x8D, 0x18, 0xD4,
            # Set Pulse Widths: V1 = $0800 (50% square), V2 = $0600 (18 B)
            0xA9, 0x00, 0x8D, 0x02, 0xD4, 0x8D, 0x09, 0xD4,
            0xA9, 0x08, 0x8D, 0x03, 0xD4,
            0xA9, 0x06, 0x8D, 0x0A, 0xD4,
            # Set Voice 1 ADSR ($D405/$D406) (10 B)
            0xA9, int(profile["v1_ad"]) & 0xFF, 0x8D, 0x05, 0xD4,
            0xA9, int(profile["v1_sr"]) & 0xFF, 0x8D, 0x06, 0xD4,
            # Set Voice 2 ADSR ($D40C/$D40D) (10 B)
            0xA9, int(profile["v2_ad"]) & 0xFF, 0x8D, 0x0C, 0xD4,
            0xA9, int(profile["v2_sr"]) & 0xFF, 0x8D, 0x0D, 0xD4,
            # Set Voice 3 ADSR ($D413/$D414) + RTS (11 B)
            0xA9, int(profile["v3_ad"]) & 0xFF, 0x8D, 0x13, 0xD4,
            0xA9, int(profile["v3_sr"]) & 0xFF, 0x8D, 0x14, 0xD4,
            0x60,
        ])
        assert len(init_code) == init_len

        play_code = bytes([
            # If RLE hold counter $FE > 0, decrement and return (7 B)
            0xA5, 0xFE,              # LDA $FE
            0xF0, 0x03,              # BEQ +3
            0xC6, 0xFE,              # DEC $FE
            0x60,                    # RTS
            # Check sentinel byte at ($FC),Y where Y=2 (V1_Ctrl) (8 B)
            0xA0, 0x02,              # LDY #$02
            0xB1, 0xFC,              # LDA ($FC),Y
            0xC9, 0xFF,              # CMP #$FF
            0xD0, 0x08,              # BNE +8 (skip pointer reset)
            # Reset pointer $FC/$FD -> data_addr (8 B)
            0xA9, data_lo, 0x85, 0xFC,
            0xA9, data_hi, 0x85, 0xFD,
            # Stream 11 SID bytes into $D400..$D418 + 1 hold byte into $FE (72 B)
            0xA0, 0x00,              # LDY #$00
            0xB1, 0xFC, 0x8D, 0x00, 0xD4, 0xC8,  # [0] V1 Freq Lo -> $D400
            0xB1, 0xFC, 0x8D, 0x01, 0xD4, 0xC8,  # [1] V1 Freq Hi -> $D401
            0xB1, 0xFC, 0x8D, 0x04, 0xD4, 0xC8,  # [2] V1 Control -> $D404
            0xB1, 0xFC, 0x8D, 0x07, 0xD4, 0xC8,  # [3] V2 Freq Lo -> $D407
            0xB1, 0xFC, 0x8D, 0x08, 0xD4, 0xC8,  # [4] V2 Freq Hi -> $D408
            0xB1, 0xFC, 0x8D, 0x0B, 0xD4, 0xC8,  # [5] V2 Control -> $D40B
            0xB1, 0xFC, 0x8D, 0x0E, 0xD4, 0xC8,  # [6] V3 Freq Lo -> $D40E
            0xB1, 0xFC, 0x8D, 0x0F, 0xD4, 0xC8,  # [7] V3 Freq Hi -> $D40F
            0xB1, 0xFC, 0x8D, 0x12, 0xD4, 0xC8,  # [8] V3 Control -> $D412
            0xB1, 0xFC, 0x8D, 0x16, 0xD4, 0xC8,  # [9] Filter Cutoff Hi -> $D416
            0xB1, 0xFC, 0x8D, 0x18, 0xD4, 0xC8,  # [10] Filter Mode/Vol -> $D418
            0xB1, 0xFC, 0x85, 0xFE,              # [11] Extra hold frames -> $FE
            # Advance $FC/$FD by 12 ($0C) bytes + RTS (14 B)
            0x18,                    # CLC
            0xA5, 0xFC,              # LDA $FC
            0x69, 0x0C,              # ADC #$0C
            0x85, 0xFC,              # STA $FC
            0xA5, 0xFD,              # LDA $FD
            0x69, 0x00,              # ADC #$00
            0x85, 0xFD,              # STA $FD
            0x60,                    # RTS
        ])
        assert len(play_code) == play_len

        title_b = title.encode("ascii", errors="replace")[:31].ljust(32, b"\x00")
        author_b = f"{author} [{stress_key.upper()}]".encode("ascii", errors="replace")[:31].ljust(32, b"\x00")
        released_b = b"2026 MIDI-SID Pipeline".ljust(32, b"\x00")

        psid_header = (
            b"PSID"
            + struct.pack(">HHHHHHHI", 2, 0x007C, 0x0000, init_addr, play_addr, 1, 1, 0)
            + title_b
            + author_b
            + released_b
            + struct.pack(">HBBH", 0x0014, 0, 0, 0)
        )
        assert len(psid_header) == 0x7C

        c64_load_prefix = struct.pack("<H", load_addr)
        sid_binary = psid_header + c64_load_prefix + init_code + play_code + bytes(frame_bytes)
        ram_end = min(0xFFFF, data_addr + len(frame_bytes))
        c64_ram_safe = ram_end <= 0xCFFF
        c64_ram_free = max(0, 0xD000 - ram_end)

        try:
            os.makedirs(os.path.dirname(os.path.abspath(output_sid_path)), exist_ok=True)
            with open(output_sid_path, "wb") as f:
                f.write(sid_binary)
        except OSError as e:
            err_msg = f"[!] Failed to write SID file '{output_sid_path}': {e}"
            logs.append(err_msg)
            return False, {"error": err_msg}, logs

        duration_translated = frames_covered / 50.0
        logs.append(
            f"[+] Stage 4 (MIDI -> 3-Voice SID) [{profile['label']}]: Compiled {frames_covered} PAL frames "
            f"({duration_translated:.1f}s) into {rle_entries} RLE state packets, {active_frames} voiced frames, "
            f"{multiplexed_frames} multiplexed frames, {percussion_frames} crisp drum ticks."
        )
        logs.extend(sample_notes_log)
        logs.append(
            f"[+] Wrote Native 6502 PSID v2 File: {output_sid_path} ({len(sid_binary):,} bytes | "
            f"Load=${load_addr:04X}-${ram_end:04X}, Init=${init_addr:04X}, Play=${play_addr:04X} | "
            f"C64 RAM Safe={c64_ram_safe}, FreeBelowIO={c64_ram_free:,} B)"
        )

        info = {
            "output_sid": output_sid_path,
            "stress_mode": stress_key,
            "stress_label": profile["label"],
            "pal_frames": frames_covered,
            "rle_entries": rle_entries,
            "active_frames": active_frames,
            "multiplexed_frames": multiplexed_frames,
            "percussion_frames": percussion_frames,
            "duration_sec": duration_translated,
            "sid_size_bytes": len(sid_binary),
            "load_addr": f"${load_addr:04X}",
            "init_addr": f"${init_addr:04X}",
            "play_addr": f"${play_addr:04X}",
            "c64_ram_end": f"${ram_end:04X}",
            "c64_ram_safe": c64_ram_safe,
            "c64_ram_free_bytes": c64_ram_free,
        }
        return True, info, logs

    @classmethod
    def compile_sid_to_c64_prg(
        cls,
        sid_path: str,
        output_prg_path: Optional[str] = None,
    ) -> Tuple[bool, Dict[str, Any], List[str]]:
        """
        Retro Hardware Deployment Helper:
        Packages a PSID v2 `.sid` file (with memory payload `$0850..$CFFF`) into a
        standalone Commodore 64 executable `.prg` binary (`$0801` BASIC `2026 SYS 2061`
        + 50 Hz PAL CIA1 Timer A `$0314/$0315` IRQ wrapper) ready for SD2IEC,
        Kung Fu Flash, Ultimate 1541-II+, cassette tape archiving, or VICE.
        """
        logs: List[str] = []
        if not sid_path or not os.path.isfile(sid_path):
            msg = f"[!] SID source file not found: '{sid_path}'"
            return False, {"error": msg}, [msg]

        try:
            with open(sid_path, "rb") as f:
                raw = f.read()
        except OSError as e:
            msg = f"[!] Failed to read SID file '{sid_path}': {e}"
            return False, {"error": msg}, [msg]

        if len(raw) < 0x7C or raw[:4] != b"PSID":
            msg = f"[!] '{os.path.basename(sid_path)}' is not a valid PSID v2 binary."
            return False, {"error": msg}, [msg]

        data_offset = int.from_bytes(raw[6:8], "big")
        load_addr = int.from_bytes(raw[8:10], "big")
        init_addr = int.from_bytes(raw[10:12], "big")
        play_addr = int.from_bytes(raw[12:14], "big")
        if load_addr == 0 and len(raw) >= data_offset + 2:
            load_addr = int.from_bytes(raw[data_offset : data_offset + 2], "little")
            payload = raw[data_offset + 2 :]
        else:
            payload = raw[data_offset:]

        if load_addr < 0x0880 or (load_addr + len(payload)) > 0xD000:
            msg = (
                f"[!] SID load range ${load_addr:04X}-${load_addr + len(payload):04X} overlaps C64 "
                f"BASIC bootstrap ($0801-$087F) or I/O ($D000+)."
            )
            return False, {"error": msg}, [msg]

        # Build $0801 BASIC stub: `2026 SYS 2061` (12 bytes -> boot entry $080D)
        basic_stub = bytes([
            0x0B, 0x08,              # Pointer to next BASIC line ($080B)
            0xEA, 0x07,              # Line number 2026 ($07EA)
            0x9E,                    # BASIC token SYS
            0x32, 0x30, 0x36, 0x31,  # ASCII "2061"
            0x00,                    # End of BASIC line
            0x00, 0x00,              # End of BASIC program
        ])
        boot_addr = 0x080D

        boot_tail = bytearray([
            0x78,                                                    # SEI
            0xA9, 0x0B, 0x8D, 0x20, 0xD0,                            # LDA #$0B ; STA $D020 (dark border)
            0xA9, 0x00, 0x8D, 0x21, 0xD0,                            # LDA #$00 ; STA $D021 (black bg)
            0xA9, 0x00, 0x20, init_addr & 0xFF, (init_addr >> 8) & 0xFF,  # LDA #$00 ; JSR init_addr
            0xA9, 0x00, 0x8D, 0x14, 0x03,                            # LDA #<irq ; STA $0314 (patched below)
            0xA9, 0x00, 0x8D, 0x15, 0x03,                            # LDA #>irq ; STA $0315 (patched below)
            0xA9, 0x7F, 0x8D, 0x0D, 0xDC, 0xAD, 0x0D, 0xDC,          # Disable/ack pending CIA1 IRQs
            0xA9, 0x27, 0x8D, 0x04, 0xDC,                            # CIA1 Timer A Lo = $27 (PAL 50 Hz)
            0xA9, 0x4C, 0x8D, 0x05, 0xDC,                            # CIA1 Timer A Hi = $4C
            0xA9, 0x81, 0x8D, 0x0D, 0xDC,                            # Enable Timer A IRQ
            0xA9, 0x11, 0x8D, 0x0E, 0xDC,                            # Start Timer A continuous
            0x58,                                                    # CLI
        ])
        spin_actual = boot_addr + len(boot_tail)
        boot_tail.extend([0x4C, spin_actual & 0xFF, (spin_actual >> 8) & 0xFF])  # JMP spin_actual
        irq_actual = boot_addr + len(boot_tail)
        # Patch $0314/$0315 vector bytes inside boot_tail with exact irq_actual
        boot_tail[17] = irq_actual & 0xFF
        boot_tail[22] = (irq_actual >> 8) & 0xFF

        irq_code = bytes([
            0x20, play_addr & 0xFF, (play_addr >> 8) & 0xFF,  # JSR play_addr
            0xAD, 0x0D, 0xDC,                                 # LDA $DC0D (ACK CIA1 IRQ)
            0x4C, 0x31, 0xEA,                                 # JMP $EA31 (KERNAL exit / RTS in emu)
        ])

        header_seg = basic_stub + bytes(boot_tail) + irq_code
        end_stub_addr = 0x0801 + len(header_seg)
        if end_stub_addr > load_addr:
            msg = f"[!] PRG bootstrap (${end_stub_addr:04X}) exceeds SID load address ${load_addr:04X}."
            return False, {"error": msg}, [msg]

        gap_pad = b"\x00" * (load_addr - end_stub_addr)
        prg_bytes = struct.pack("<H", 0x0801) + header_seg + gap_pad + payload

        if not output_prg_path:
            output_prg_path = os.path.splitext(sid_path)[0] + "_c64.prg"
        try:
            os.makedirs(os.path.dirname(os.path.abspath(output_prg_path)), exist_ok=True)
            with open(output_prg_path, "wb") as f:
                f.write(prg_bytes)
        except OSError as e:
            msg = f"[!] Failed to write PRG file '{output_prg_path}': {e}"
            return False, {"error": msg}, [msg]

        ram_end = load_addr + len(payload)
        logs.append(
            f"[+] Exported Standalone C64 Executable PRG: {output_prg_path} ({len(prg_bytes):,} bytes | "
            f"BASIC '2026 SYS 2061' -> IRQ=${irq_actual:04X} -> RAM $0801-${ram_end:04X})"
        )
        return True, {
            "output_prg": output_prg_path,
            "prg_size_bytes": len(prg_bytes),
            "load_addr": "$0801",
            "sys_entry": 2061,
            "irq_addr": f"${irq_actual:04X}",
            "init_addr": f"${init_addr:04X}",
            "play_addr": f"${play_addr:04X}",
            "ram_end": f"${ram_end:04X}",
        }, logs


# =====================================================================
# HIGH-LEVEL 4-STAGE MODERN AUDIO -> FILTER -> MIDI -> SID TRANSLATOR
# =====================================================================

class ModernToRetroMusicTranslator:
    """
    Primary creative engine implementing the 4-stage pipeline:
      1. File Parsing
      2. Multi-Stage SID Bandwidth Filtering (27 Hz - 4250 Hz, A0-C8)
      3. Polyphonic MIDI Extraction (HPSS or Omni-Transcription, HDR -40->-80 dB)
      4. 3-Voice MOS 6581 SID Generation & Preview Synthesis
    """

    SUPPORTED_AUDIO_EXTS = (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".opus", ".mp4", ".mid", ".midi")

    @classmethod
    def discover_modern_audio_files(cls, root_dir: str, to_convert_dir: str, export_dir: str) -> List[str]:
        """Discover candidate modern audio and MIDI files for SID translation."""
        found: List[str] = []
        seen: set = set()
        formatted_music_dir = os.path.join(root_dir, "Formatted", "Music")
        convert_music_dir = os.path.join(to_convert_dir, "Music") if to_convert_dir else ""
        export_music_dir = os.path.join(export_dir, "Music") if export_dir else ""
        for folder in (
            convert_music_dir,
            to_convert_dir,
            formatted_music_dir,
            root_dir,
            export_music_dir,
            export_dir,
        ):
            if not folder or not os.path.isdir(folder):
                continue
            for name in sorted(os.listdir(folder)):
                if name.startswith("."):
                    continue
                full = os.path.join(folder, name)
                if not os.path.isfile(full):
                    continue
                low = name.lower()
                if low.endswith(("_sid6581_render.wav", "_sid6581_preview.wav", "_sid6581_play.wav", "_sid6581.wav")):
                    continue
                if low.endswith(cls.SUPPORTED_AUDIO_EXTS):
                    real = os.path.realpath(full)
                    if real not in seen:
                        seen.add(real)
                        found.append(full)
        return found

    @classmethod
    def extract_audio_to_midi(
        cls,
        input_audio_path: str,
        output_midi_path: str,
        max_duration_sec: float = 120.0,
        max_polyphony: int = 6,
        progress_cb: ProgressCallback = None,
        legato_gap_ms: float = MIDITranscriber.DEFAULT_LEGATO_GAP_MS,
        min_blip_ms: float = MIDITranscriber.DEFAULT_MIN_BLIP_MS,
        max_iterations: int = MIDITranscriber.DEFAULT_MAX_LOOPS,
        save_intermediate_midi: bool = False,
        use_tolerance: Optional[bool] = None,
        omni_mode: bool = False,
    ) -> Tuple[bool, Dict[str, Any], List[str]]:
        """
        Execute Stages 1-3 standalone: Parse stereo/mono audio, apply DRC (+12 dB
        boost + brick-wall limiter) and multi-stage bandwidth filtering (27 Hz - 4250 Hz,
        A0-C8) independently to Left/Right channels, extract un-culled polyphonic MIDI
        notes via Dual-Sweep HDR residual looping targeting 90% confidence with CMA
        safety breaker, merge L/R timelines chronologically, and save a Standard MIDI
        File (`.mid`, SMF Format 1). Set `omni_mode=True` for Voice-to-MIDI / raw mix.
        """
        logs: List[str] = []
        if not input_audio_path or not os.path.isfile(input_audio_path):
            msg = f"[!] Source audio file not found: {input_audio_path}"
            return False, {"error": msg}, [msg]

        title = os.path.splitext(os.path.basename(input_audio_path))[0][:31]
        try:
            inter_dir = (
                os.path.join(
                    os.path.dirname(os.path.abspath(output_midi_path)),
                    f"{os.path.splitext(os.path.basename(output_midi_path))[0]}_iterations",
                )
                if save_intermediate_midi
                else None
            )
            ok, midi_events, total_frames, m_stats, spread_info, filter_logs, dec_msg = (
                MIDITranscriber.extract_stereo_audio_to_midi_events(
                    input_audio_path=input_audio_path,
                    max_duration_sec=max_duration_sec,
                    max_polyphony=max(3, max_polyphony),
                    progress_cb=progress_cb,
                    legato_gap_ms=legato_gap_ms,
                    min_blip_ms=min_blip_ms,
                    max_iterations=max_iterations,
                    intermediate_midi_dir=inter_dir,
                    use_tolerance=use_tolerance,
                    omni_mode=omni_mode,
                )
            )
            logs.append(f"[*] Stage 1 (File Parsing): {dec_msg}")
            logs.extend(filter_logs)
            if not ok:
                return False, {"error": dec_msg}, logs

            for iter_line in m_stats.get("iteration_logs", []):
                logs.append(f"  {iter_line}")
            midi_size = MIDITranscriber.write_midi_file(midi_events, output_midi_path, title=title)
        except Exception as exc:
            msg = f"[!] Audio-to-MIDI extraction error: {exc}"
            logs.append(msg)
            return False, {"error": msg}, logs

        tol_active = bool(m_stats.get("use_tolerance", USE_TOLERANCE))
        omni_label = "Omni(RawMix)" if omni_mode else f"HPSS(Drums={m_stats.get('hpss_percussive_onsets', 0)})"
        stereo_label = (
            f"Stereo(L={m_stats.get('left_note_count', 0)},R={m_stats.get('right_note_count', 0)})"
            if m_stats.get("stereo_mode")
            else "Mono"
        )
        logs.append(
            f"[+] Stage 3 ({stereo_label} | {omni_label} + Dual-Sweep HDR Analysis-by-Synthesis + Legato Smoothing "
            f"[Sweep1(Strict)={m_stats.get('strict_sweep_notes', 0)}, "
            f"Sweep2(WideNet,USE_TOLERANCE={tol_active}) Loops={m_stats.get('recursive_iterations', 1)}/{MIDITranscriber.MAX_RECURSIVE_ITERATIONS} ({m_stats.get('sweep2_stop_reason', 'done')}), "
            f"PitchWobble={'+/-3%' if tol_active else 'Strict'}, DropoutBridge={'1f' if tol_active else '0f'}, "
            f"HDRFloor={m_stats.get('hdr_min_db_start', -40.0):.0f}->{m_stats.get('hdr_min_db_end', -80.0):.0f}dB, "
            f"LegatoGap={legato_gap_ms:.0f}ms, MinBlip={min_blip_ms:.0f}ms]): "
            f"Un-culled polyphonic export={len(midi_events)} notes "
            f"(Pass1={m_stats.get('initial_pass_notes', 0)}, ResidualRecovered={m_stats.get('residual_recovered_notes', 0)}, "
            f"BridgedDropouts={m_stats.get('bridged_dropout_frames', 0)}, LegatoMerged={m_stats.get('legato_merged_notes', 0)}, "
            f"BlipsRemoved={m_stats.get('blip_notes_removed', 0)}, "
            f"StackedOctaves={m_stats.get('stacked_octaves', 0)} | Avg Duration={m_stats.get('avg_note_duration_ms', 0.0):.0f}ms | "
            f"Lead={m_stats.get('lead_notes', 0)}, Harmony={m_stats.get('harmony_notes', 0)}, "
            f"Bass={m_stats.get('bass_notes', 0)}, Percussion={m_stats.get('percussion_notes', 0)}) -> "
            f"{output_midi_path} ({midi_size:,} bytes)"
        )
        if progress_cb:
            progress_cb(1.0, f"Complete (100%) — Saved Un-Culled MIDI: {os.path.basename(output_midi_path)}")

        info = {
            "source_audio": input_audio_path,
            "output_midi": output_midi_path,
            "midi_path": output_midi_path,
            "midi_size_bytes": midi_size,
            "midi_notes": len(midi_events),
            "midi_note_count": len(midi_events),
            "stereo_mode": bool(m_stats.get("stereo_mode", False)),
            "left_note_count": m_stats.get("left_note_count", len(midi_events)),
            "right_note_count": m_stats.get("right_note_count", 0),
            "use_tolerance": tol_active,
            "omni_mode": bool(omni_mode),
            "max_loops": int(MIDITranscriber.MAX_RECURSIVE_ITERATIONS),
            "sweep2_stop_reason": m_stats.get("sweep2_stop_reason", "done"),
            "gained_history": m_stats.get("gained_history", []),
            "hpss_percussive_onsets": m_stats.get("hpss_percussive_onsets", 0),
            "strict_sweep_notes": m_stats.get("strict_sweep_notes", 0),
            "wide_net_notes": m_stats.get("wide_net_notes", 0),
            "hdr_min_db_start": m_stats.get("hdr_min_db_start", -40.0),
            "hdr_min_db_end": m_stats.get("hdr_min_db_end", -80.0),
            "recursive_iterations": m_stats.get("recursive_iterations", 1),
            "residual_energy_ratio": m_stats.get("residual_energy_ratio", 1.0),
            "iteration_history": m_stats.get("iteration_history", []),
            "iteration_logs": m_stats.get("iteration_logs", []),
            "bridged_dropout_frames": m_stats.get("bridged_dropout_frames", 0),
            "pitch_wobble_pct": m_stats.get("pitch_wobble_pct", MIDITranscriber.PITCH_WOBBLE_PCT),
            "adaptive_noise_floor_db": m_stats.get("adaptive_noise_floor_db", MIDITranscriber.GLOBAL_MIN_AMP_DB),
            "legato_merged_notes": m_stats.get("legato_merged_notes", 0),
            "blip_notes_removed": m_stats.get("blip_notes_removed", 0),
            "legato_gap_ms": legato_gap_ms,
            "min_blip_ms": min_blip_ms,
            "a4_tuning_hz": m_stats.get("a4_tuning_hz", 440.0),
            "tuning_offset_cents": m_stats.get("tuning_offset_cents", 0.0),
            "frequency_spread": spread_info,
            "pal_frames": total_frames,
            "duration_sec": total_frames / 50.0,
        }
        return True, info, logs

    @classmethod
    def translate_audio_to_sid(
        cls,
        input_audio_path: str,
        output_sid_path: str,
        title: Optional[str] = None,
        author: str = "Reely SID Translator",
        max_duration_sec: float = 120.0,
        synthesize_preview_wav: bool = True,
        preview_duration_sec: Optional[float] = None,
        stress_mode: str = HardwareStressMode.SAFE,
        output_midi_path: Optional[str] = None,
        keep_midi: bool = True,
        progress_cb: ProgressCallback = None,
        legato_gap_ms: float = MIDITranscriber.DEFAULT_LEGATO_GAP_MS,
        min_blip_ms: float = MIDITranscriber.DEFAULT_MIN_BLIP_MS,
        max_iterations: int = MIDITranscriber.DEFAULT_MAX_LOOPS,
        save_intermediate_midi: bool = False,
        use_tolerance: Optional[bool] = None,
        omni_mode: bool = False,
    ) -> Tuple[bool, Dict[str, Any], List[str]]:
        """
        Execute the 4-Stage Conversion Pipeline with live progress updates:
          - Stage 1 (File Parsing): Decode `.flac`/`.wav`/`.mp3` audio stream.
          - Stage 2 (Filtering): Evaluate frequency spread and apply multi-stage
            High-Pass (27 Hz) and Low-Pass (4250 Hz) filtering covering A0-C8.
          - Stage 3 (MIDI Extraction): Extract discrete polyphonic MIDI notes via
            Dual-Sweep (Strict + Wide Net HDR) Analysis-by-Synthesis residual looping
            (up to 500 HDR loops with smart early stopping) and Legato Note Smoothing, saving `.mid`
            alongside `.sid` when `keep_midi=True`. Set `omni_mode=True` to bypass HPSS
            and pitch-track raw vocals + drums directly in CQT.
          - Stage 4 (SID Generation): Compile 3-voice MOS 6581 SID instructions
            into a playable PSID v2 `.sid` file and synthesize preview audio.
        """
        logs: List[str] = []
        if not input_audio_path or not os.path.isfile(input_audio_path):
            msg = f"[!] Source audio/MIDI file not found: {input_audio_path}"
            return False, {"error": msg}, [msg]

        stress_key = HardwareStressMode.normalize(stress_mode)
        profile = HardwareStressMode.get_profile(stress_key)
        logs.append(f"[*] Hardware Stress Mode: {profile['title']} - {profile['description']}")

        if not title:
            title = os.path.splitext(os.path.basename(input_audio_path))[0][:31]

        ext = os.path.splitext(input_audio_path)[1].lower()
        sid_stem = os.path.splitext(output_sid_path)[0]
        if not output_midi_path:
            output_midi_path = f"{sid_stem}.mid"

        spread_info: Dict[str, Any] = {}
        m_stats: Dict[str, Any] = {}
        try:
            # --- STAGES 1, 2 & 3: File Parsing -> Filtering -> MIDI Extraction ---
            if ext in (".mid", ".midi"):
                if progress_cb:
                    progress_cb(0.15, "Stage 1/4: File Parsing — Reading Standard MIDI File...")
                ok, midi_events, total_frames, msg = MIDITranscriber.read_midi_file(
                    input_audio_path, max_duration_sec=max_duration_sec
                )
                logs.append(f"[+] Stage 1-3 (Direct MIDI Ingest & SID Bandwidth Filter): {msg}")
                if not ok or not midi_events:
                    return False, {"error": msg}, logs
                sid_events, cull_stats = MIDITranscriber.smart_voice_allocation_and_cull(
                    events=midi_events,
                    total_pal_frames=max(1, total_frames),
                    max_voices=3,
                    legato_gap_ms=legato_gap_ms,
                    min_blip_ms=min_blip_ms,
                )
                m_stats = {
                    "stereo_mode": False,
                    "use_tolerance": USE_TOLERANCE if use_tolerance is None else bool(use_tolerance),
                    "omni_mode": bool(omni_mode),
                    "recursive_iterations": 1,
                    "iteration_history": [],
                    "iteration_logs": [],
                    "legato_merged_notes": cull_stats.get("legato_merged_notes", 0),
                    "blip_notes_removed": cull_stats.get("blip_notes_removed", 0),
                    "culled_notes_dropped": cull_stats.get("culled_notes_dropped", 0),
                    "sid_culled_note_count": len(sid_events),
                }
                if keep_midi and os.path.abspath(input_audio_path) != os.path.abspath(output_midi_path):
                    os.makedirs(os.path.dirname(os.path.abspath(output_midi_path)), exist_ok=True)
                    shutil.copyfile(input_audio_path, output_midi_path)
                    midi_size = os.path.getsize(output_midi_path)
                else:
                    output_midi_path = input_audio_path
                    midi_size = os.path.getsize(input_audio_path)
            else:
                inter_dir = (
                    os.path.join(
                        os.path.dirname(os.path.abspath(output_midi_path)),
                        f"{os.path.splitext(os.path.basename(output_midi_path))[0]}_iterations",
                    )
                    if save_intermediate_midi
                    else None
                )
                ok, midi_events, total_frames, m_stats, spread_info, filter_logs, dec_msg = (
                    MIDITranscriber.extract_stereo_audio_to_midi_events(
                        input_audio_path=input_audio_path,
                        max_duration_sec=max_duration_sec,
                        max_polyphony=max(3, int(profile["max_virtual_voices"])),
                        progress_cb=progress_cb,
                        legato_gap_ms=legato_gap_ms,
                        min_blip_ms=min_blip_ms,
                        max_iterations=max_iterations,
                        intermediate_midi_dir=inter_dir,
                        use_tolerance=use_tolerance,
                        omni_mode=omni_mode,
                    )
                )
                logs.append(f"[*] Stage 1 (File Parsing): {dec_msg}")
                logs.extend(filter_logs)
                if not ok:
                    return False, {"error": dec_msg}, logs
                if total_frames < 1:
                    msg = "[!] Audio file is too short (< 20ms) for 50 Hz frame transcription."
                    return False, {"error": msg}, [msg]

                for iter_line in m_stats.get("iteration_logs", []):
                    logs.append(f"  {iter_line}")

                tol_active = bool(m_stats.get("use_tolerance", USE_TOLERANCE))
                omni_label = "Omni(RawMix)" if omni_mode else f"HPSS(Drums={m_stats.get('hpss_percussive_onsets', 0)})"
                stereo_label = (
                    f"Stereo(L={m_stats.get('left_note_count', 0)},R={m_stats.get('right_note_count', 0)})"
                    if m_stats.get("stereo_mode")
                    else "Mono"
                )
                if keep_midi:
                    # Export the FULL un-culled polyphonic timeline (vocals, drums, and stereo layers)
                    midi_size = MIDITranscriber.write_midi_file(midi_events, output_midi_path, title=title)
                else:
                    midi_size = 0
                    if os.path.isfile(output_midi_path):
                        try:
                            os.remove(output_midi_path)
                        except OSError:
                            pass

                # Apply strict 3-voice Commodore 64 culling ONLY to the subset passed to MIDIToSIDCompiler
                sid_events, cull_stats = MIDITranscriber.smart_voice_allocation_and_cull(
                    events=midi_events,
                    total_pal_frames=total_frames,
                    max_voices=3,
                    legato_gap_ms=legato_gap_ms,
                    min_blip_ms=min_blip_ms,
                )
                m_stats["sid_culled_note_count"] = len(sid_events)
                m_stats["culled_notes_dropped"] = cull_stats.get("culled_notes_dropped", 0)

                keep_tag = f"Keep MIDI=ON -> {output_midi_path} ({midi_size:,} bytes)" if keep_midi else "Keep MIDI=OFF"
                logs.append(
                    f"[+] Stage 3 ({stereo_label} | {omni_label} + Dual-Sweep HDR Analysis-by-Synthesis + Legato Smoothing "
                    f"[Sweep1(Strict)={m_stats.get('strict_sweep_notes', 0)}, "
                    f"Sweep2(WideNet,USE_TOLERANCE={tol_active}) Loops={m_stats.get('recursive_iterations', 1)}/{MIDITranscriber.MAX_RECURSIVE_ITERATIONS} ({m_stats.get('sweep2_stop_reason', 'done')}), "
                    f"PitchWobble={'+/-3%' if tol_active else 'Strict'}, DropoutBridge={'1f' if tol_active else '0f'}, "
                    f"HDRFloor={m_stats.get('hdr_min_db_start', -40.0):.0f}->{m_stats.get('hdr_min_db_end', -80.0):.0f}dB, "
                    f"LegatoGap={legato_gap_ms:.0f}ms, MinBlip={min_blip_ms:.0f}ms, {keep_tag}]): "
                    f"Extracted {len(midi_events)} un-culled polyphonic notes -> Culled {len(sid_events)} notes for 3-voice SID "
                    f"(Pass1={m_stats.get('initial_pass_notes', 0)}, ResidualRecovered={m_stats.get('residual_recovered_notes', 0)}, "
                    f"BridgedDropouts={m_stats.get('bridged_dropout_frames', 0)}, LegatoMerged={cull_stats.get('legato_merged_notes', 0)}, "
                    f"BlipsRemoved={cull_stats.get('blip_notes_removed', 0)}, DroppedForSID={cull_stats.get('culled_notes_dropped', 0)}, "
                    f"StackedOctaves={m_stats.get('stacked_octaves', 0)} | Avg Duration={m_stats.get('avg_note_duration_ms', 0.0):.0f}ms | "
                    f"Lead={m_stats.get('lead_notes', 0)}, Harmony={m_stats.get('harmony_notes', 0)}, "
                    f"Bass={m_stats.get('bass_notes', 0)}, Percussion={m_stats.get('percussion_notes', 0)})."
                )

            # --- STAGE 4: Culled 3-Voice Subset -> MOS 6581 SID Parameters & PSID v2 Binary ---
            comp_ok, comp_info, comp_logs = MIDIToSIDCompiler.compile_midi_to_sid(
                events=sid_events,
                total_frames=total_frames,
                output_sid_path=output_sid_path,
                stress_mode=stress_key,
                title=title,
                author=author,
                progress_cb=progress_cb,
                legato_gap_ms=legato_gap_ms,
                min_blip_ms=min_blip_ms,
            )
            logs.extend(comp_logs)
            if not comp_ok:
                return False, comp_info, logs

            preview_wav_path = ""
            if synthesize_preview_wav:
                if progress_cb:
                    progress_cb(0.94, "Stage 4/4: SID Generation — Synthesizing 48 kHz MOS 6581 audio preview...")
                preview_wav_path = f"{sid_stem}_sid6581_render.wav"
                render_dur = (
                    preview_duration_sec
                    if (preview_duration_sec is not None and preview_duration_sec > 0)
                    else comp_info["duration_sec"]
                )
                synth_ok, synth_logs = RetroGameManager.synthesize_c64_sid_audio(
                    file_path=output_sid_path,
                    output_wav_path=preview_wav_path,
                    duration_sec=render_dur,
                    sample_rate=48000,
                    stress_mode=stress_key,
                )
                if synth_ok:
                    logs.append(
                        f"[+] Synthesized playable MOS 6581 SID audio preview [{profile['label']}]: {preview_wav_path}"
                    )
                else:
                    logs.extend(synth_logs)
        except Exception as exc:
            msg = f"[!] SID translation pipeline failed: {exc}"
            logs.append(msg)
            return False, {"error": msg}, logs

        if progress_cb:
            progress_cb(
                1.0,
                f"Complete (100%) — Generated {os.path.basename(output_sid_path)} {profile['label']}",
            )

        info = {
            "source_audio": input_audio_path,
            "output_midi": output_midi_path if keep_midi else "",
            "midi_path": output_midi_path if keep_midi else "",
            "keep_midi": keep_midi,
            "midi_size_bytes": midi_size,
            "midi_notes": len(midi_events),
            "midi_note_count": len(midi_events),
            "sid_culled_note_count": m_stats.get("sid_culled_note_count", len(sid_events)),
            "culled_notes_dropped": m_stats.get("culled_notes_dropped", 0),
            "stereo_mode": bool(m_stats.get("stereo_mode", False)),
            "left_note_count": m_stats.get("left_note_count", len(midi_events)),
            "right_note_count": m_stats.get("right_note_count", 0),
            "use_tolerance": bool(m_stats.get("use_tolerance", USE_TOLERANCE)),
            "omni_mode": bool(omni_mode),
            "max_loops": int(MIDITranscriber.MAX_RECURSIVE_ITERATIONS),
            "sweep2_stop_reason": m_stats.get("sweep2_stop_reason", "done"),
            "residual_energy_ratio": m_stats.get("residual_energy_ratio", 1.0),
            "gained_history": m_stats.get("gained_history", []),
            "hpss_percussive_onsets": m_stats.get("hpss_percussive_onsets", 0),
            "strict_sweep_notes": m_stats.get("strict_sweep_notes", 0),
            "wide_net_notes": m_stats.get("wide_net_notes", 0),
            "hdr_min_db_start": m_stats.get("hdr_min_db_start", -40.0),
            "hdr_min_db_end": m_stats.get("hdr_min_db_end", -80.0),
            "recursive_iterations": m_stats.get("recursive_iterations", 1),
            "iteration_history": m_stats.get("iteration_history", []),
            "iteration_logs": m_stats.get("iteration_logs", []),
            "bridged_dropout_frames": m_stats.get("bridged_dropout_frames", 0),
            "pitch_wobble_pct": m_stats.get("pitch_wobble_pct", MIDITranscriber.PITCH_WOBBLE_PCT),
            "adaptive_noise_floor_db": m_stats.get("adaptive_noise_floor_db", MIDITranscriber.GLOBAL_MIN_AMP_DB),
            "legato_merged_notes": m_stats.get("legato_merged_notes", 0),
            "blip_notes_removed": m_stats.get("blip_notes_removed", 0),
            "legato_gap_ms": legato_gap_ms,
            "min_blip_ms": min_blip_ms,
            "a4_tuning_hz": m_stats.get("a4_tuning_hz", 440.0),
            "tuning_offset_cents": m_stats.get("tuning_offset_cents", 0.0),
            "frequency_spread": spread_info,
            "output_sid": output_sid_path,
            "preview_wav": preview_wav_path,
            "title": title,
            "author": author,
            "stress_mode": stress_key,
            "stress_label": profile["label"],
            "pal_frames": comp_info.get("pal_frames", total_frames),
            "rle_entries": comp_info.get("rle_entries", 0),
            "active_frames": comp_info.get("active_frames", 0),
            "multiplexed_frames": comp_info.get("multiplexed_frames", 0),
            "percussion_frames": comp_info.get("percussion_frames", 0),
            "duration_sec": comp_info.get("duration_sec", total_frames / 50.0),
            "sid_size_bytes": comp_info.get("sid_size_bytes", 0),
            "load_addr": comp_info.get("load_addr", 0x1000),
            "init_addr": comp_info.get("init_addr", 0x1000),
            "play_addr": comp_info.get("play_addr", 0x1003),
            "c64_ram_end": comp_info.get("c64_ram_end", 0x1000),
            "c64_ram_safe": comp_info.get("c64_ram_safe", True),
            "c64_ram_free_bytes": comp_info.get("c64_ram_free_bytes", 0),
        }
        return True, info, logs
