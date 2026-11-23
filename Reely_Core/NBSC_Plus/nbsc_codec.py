#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nbsc_codec.py - NBSC v2 ("NTSC By Sound" Cassette) Analog-Hybrid Video Codec
                & Physical Cassette Deck Transport Simulator
=============================================================================
Provides:
  1. `CassetteTapeSimulator`:
     Simulates physical cassette playback through decks such as the Sharp R10
     and aged/worn Type-I ferric cassettes:
       - Linear capstan speed drift (-3.2% .. +2.0%)
       - Sinusoidal capstan wow (~1.6-2.1 Hz) & motor/roller flutter (~20-28 Hz)
       - Dual-track L/R magnetic head azimuth time skew
       - Nonlinear soft magnetic tape hysteresis saturation
       - 4th-order Butterworth AC-coupling + high-frequency rolloff bandpass
       - Calibrated broadband + low-mid weighted tape hiss SNR
       - Tapered magnetic oxide dropouts (3-14 ms)
  2. `NBSCVideoCodec`:
     Hybrid Binary-FEC + Tiled Polarity-Alternating Component MAC Analog Video
     engineered strictly within the Sharp R10 passband (30 Hz - 12,000 Hz):
       - Binary Control Plane: 1500 Hz speed-calibration pilot + 300-baud
         Hamming(7,4) FEC + CRC-16 header (repeated 3x) & 600-baud mid-tape
         VITC recovery packets so chopped/spliced leaders still decode.
       - Analog Video Plane: Sub-line H-Sync + Black/White Reference Porches
         + Polarity-Alternating Y (and opposite-polarity line-alternating BT.601
         Cb/Cr) tiled to <=160px chunks to defeat <35 Hz AC-coupling droop.
       - Real-Time & Stereo Modes: 15 FPS Mono (3:1 interlace), 30 FPS Mono (6:1
         interlace), and 30 FPS Stereo L+R Dual-Track (3:1 interlace) with
         closed-loop sub-sample Timebase Correction (TBC), spatial/temporal
         Dropout Concealment (DOC), and motion-adaptive deinterlacing.
       - Full Legacy NBSC v1 FM+QAM fallback decoder.

All DSP heavy imports (`numpy`, `scipy`) are loaded lazily inside `_ensure_deps()`
so CLI/GUI launch stays instantaneous.
"""

import math
import os
import re
import shutil
import subprocess
import tempfile
import wave
from typing import Any, Dict, List, Optional, Sequence, Tuple

from Reely_Core.NBSC_Plus.nbsc_protocol import (
    ASPECT_9_16_ROTATED,
    AUDIO_CODE_NONE,
    AUDIO_CODE_SPLIT_ANALOG,
    AUDIO_CODE_VBI_DATA_PACKET,
    BURST_AMP,
    BURST_SAMPLES,
    CHROMA_AMP,
    CHROMA_HZ,
    FIELD_SYNC_HZ,
    FSK_F0_HZ,
    FSK_F1_HZ,
    HSYNC_HZ,
    HSYNC_SAMPLES,
    LEADER_BAUD,
    LUMA_AMP,
    LUMA_DF_HZ,
    LUMA_F0_HZ,
    NBSC_PRESETS_DICT,
    NBSCFrameCompositor,
    NBSCLiveTelemetry,
    NBSCPreset,
    NBSCStreamHeader,
    NBSCVideoFrame,
    PACKET_MAGIC,
    PILOT_HZ,
    SAMPLE_RATE,
    SYNC_PREAMBLE_BITS,
    VBI_DATA_PAYLOAD_BYTES,
    VBI_KEY_TO_AUDIO_CODE,
    VBI_MOD_DBPSK,
    VBI_MOD_DQPSK,
    VBI_MOD_FSK,
    VBI_MOD_KEY_TO_CODE,
    VBI_MOD_META,
    VITC_BAUD,
    VS_LEN_TABLE,
    VSYNC_HZ,
    VSYNC_SAMPLES,
    classify_aspect_flag,
    crc16_ccitt,
    cubic_interp_1d_numpy,
    decode_fsk_bits_stdlib,
    decode_vbi_audio_field_waves,
    demodulate_vbi_dpsk_packet,
    detrended_phase_smooth,
    encode_vbi_audio_field_waves,
    float_samples_to_pcm16_48k_bytes,
    goertzel_power,
    hamming74_decode_7bits,
    hamming74_encode_nibble,
    hsync_phase_refine,
    is_nbsc_wav as _proto_is_nbsc_wav,
    modulate_vbi_dpsk_packet,
    pal_chroma_polarity,
    pal_chroma_same_as_luma,
    parabolic_peak,
    select_vbi_digital_mode,
    solve_realtime_nbsc_fps,
)


class _NumpySignalCompat:
    """Pure-NumPy fallback for `scipy.signal` functions used by NBSC when SciPy is absent."""

    @staticmethod
    def butter(N: int, Wn: Any, btype: str = "lowpass", fs: float = 48000.0, output: str = "sos") -> Any:
        return ("numpy_butter_sos", int(N), Wn, str(btype).lower(), float(fs))

    @staticmethod
    def sosfiltfilt(sos: Any, x: Any, axis: int = -1) -> Any:
        import numpy as np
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
        # Apply zero-phase squared transfer function (forward-backward equivalent)
        h_filtfilt = h2 ** 2
        spec = np.fft.rfft(arr, axis=axis)
        shape = [1] * arr.ndim
        shape[axis] = len(h_filtfilt)
        spec *= h_filtfilt.reshape(shape)
        return np.fft.irfft(spec, n=n, axis=axis)

    @staticmethod
    def lfilter(b: Sequence[float], a: Sequence[float], x: Any, axis: int = -1) -> Any:
        import numpy as np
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

    @staticmethod
    def find_peaks(x: Any, height: Optional[float] = None, distance: Optional[int] = None) -> Tuple[Any, Dict[str, Any]]:
        import numpy as np
        arr = np.asarray(x, dtype=np.float64).ravel()
        if arr.size < 3:
            return np.zeros(0, dtype=np.int64), {}
        cand = np.where((arr[1:-1] >= arr[:-2]) & (arr[1:-1] >= arr[2:]))[0] + 1
        if height is not None:
            cand = cand[arr[cand] >= float(height)]
        if distance is not None and int(distance) > 1 and cand.size > 1:
            dist = int(distance)
            order = cand[np.argsort(arr[cand])[::-1]]
            kept: List[int] = []
            for idx in order:
                i_val = int(idx)
                if all(abs(i_val - k) >= dist for k in kept):
                    kept.append(i_val)
            cand = np.array(sorted(kept), dtype=np.int64)
        return cand, {"peak_heights": arr[cand] if cand.size else np.zeros(0, dtype=np.float64)}

    @staticmethod
    def resample(x: Any, num: int, axis: int = 0) -> Any:
        import numpy as np
        arr = np.asarray(x, dtype=np.float64)
        n = arr.shape[axis]
        if n == num or num <= 0:
            return arr.copy()
        spec = np.fft.rfft(arr, axis=axis)
        new_bins = num // 2 + 1
        out_shape = list(spec.shape)
        out_shape[axis] = new_bins
        new_spec = np.zeros(out_shape, dtype=np.complex128)
        copy_bins = min(spec.shape[axis], new_bins)
        slc = [slice(None)] * arr.ndim
        slc[axis] = slice(0, copy_bins)
        new_spec[tuple(slc)] = spec[tuple(slc)]
        return np.fft.irfft(new_spec, n=num, axis=axis) * (float(num) / float(n))

    @staticmethod
    def hilbert(x: Any) -> Any:
        import numpy as np
        arr = np.asarray(x, dtype=np.float64)
        n = len(arr)
        if n == 0:
            return arr.astype(np.complex128)
        Xf = np.fft.fft(arr)
        h = np.zeros(n, dtype=np.float64)
        if n % 2 == 0:
            h[0] = h[n // 2] = 1.0
            h[1 : n // 2] = 2.0
        else:
            h[0] = 1.0
            h[1 : (n + 1) // 2] = 2.0
        return np.fft.ifft(Xf * h)


class _NumpyNdimageCompat:
    """Pure-NumPy fallback for `scipy.ndimage` functions used by NBSC when SciPy is absent."""

    @staticmethod
    def gaussian_filter1d(x: Any, sigma: float, axis: int = -1) -> Any:
        import numpy as np
        arr = np.asarray(x, dtype=np.float64)
        sig = max(1e-4, float(sigma))
        rad = max(1, int(math.ceil(3.0 * sig)))
        k_idx = np.arange(-rad, rad + 1, dtype=np.float64)
        kern = np.exp(-0.5 * (k_idx / sig) ** 2)
        kern /= float(np.sum(kern))
        if arr.ndim == 1:
            pad = np.pad(arr, (rad, rad), mode="edge")
            return np.convolve(pad, kern, mode="valid")
        return np.apply_along_axis(
            lambda row: np.convolve(np.pad(row, (rad, rad), mode="edge"), kern, mode="valid"),
            axis,
            arr,
        )


def _load_nbsc_dsp_backends():
    import numpy as np
    try:
        from scipy import signal as sp_signal
        from scipy import ndimage as sp_ndimage
    except ImportError:
        sp_signal = _NumpySignalCompat
        sp_ndimage = _NumpyNdimageCompat
    return np, sp_signal, sp_ndimage


class CassetteTapeSimulator:
    """
    Physical analog cassette deck & magnetic tape degradation simulator.
    Models the Sharp R10 (`30 Hz - 12 kHz`) and worn/aged Type-I tape physics.
    """

    PROFILES: Dict[str, Dict[str, float]] = {
        "clean": {
            "speed_err": 0.0,
            "wow_depth": 0.0,
            "wow_hz": 1.6,
            "flutter_depth": 0.0,
            "flutter_hz": 20.0,
            "snr_db": 90.0,
            "hp_hz": 0.0,
            "lp_hz": 0.0,
            "saturation": 0.0,
            "dropouts_per_10s": 0.0,
            "stereo_skew_samples": 0.0,
        },
        "sharp_r10_fresh": {
            "speed_err": 0.008,
            "wow_depth": 0.002,
            "wow_hz": 1.6,
            "flutter_depth": 0.0008,
            "flutter_hz": 20.0,
            "snr_db": 44.0,
            "hp_hz": 32.0,
            "lp_hz": 11600.0,
            "saturation": 1.08,
            "dropouts_per_10s": 0.0,
            "stereo_skew_samples": 1.5,
        },
        "aged_type1_tape": {
            "speed_err": 0.020,
            "wow_depth": 0.005,
            "wow_hz": 1.8,
            "flutter_depth": 0.0020,
            "flutter_hz": 24.0,
            "snr_db": 34.0,
            "hp_hz": 38.0,
            "lp_hz": 10800.0,
            "saturation": 1.18,
            "dropouts_per_10s": 6.0,
            "stereo_skew_samples": 3.0,
        },
        "torture_worn_deck": {
            "speed_err": -0.032,
            "wow_depth": 0.008,
            "wow_hz": 2.1,
            "flutter_depth": 0.0032,
            "flutter_hz": 28.0,
            "snr_db": 28.0,
            "hp_hz": 45.0,
            "lp_hz": 9800.0,
            "saturation": 1.30,
            "dropouts_per_10s": 12.0,
            "stereo_skew_samples": 4.5,
        },
        "sony_tcm37v_worn": {
            "speed_err": -0.042,
            "wow_depth": 0.011,
            "wow_hz": 1.7,
            "flutter_depth": 0.0045,
            "flutter_hz": 26.0,
            "snr_db": 23.0,
            "hp_hz": 90.0,
            "lp_hz": 6800.0,
            "saturation": 1.40,
            "dropouts_per_10s": 15.0,
            "stereo_skew_samples": 5.0,
        },
        "sony_tcm37v_extreme": {
            "speed_err": -0.052,
            "wow_depth": 0.014,
            "wow_hz": 1.9,
            "flutter_depth": 0.0055,
            "flutter_hz": 29.0,
            "snr_db": 20.5,
            "hp_hz": 110.0,
            "lp_hz": 5500.0,
            "saturation": 1.48,
            "dropouts_per_10s": 18.0,
            "stereo_skew_samples": 6.0,
        },
        "fresh_ferric": {
            "speed_err": 0.008,
            "wow_depth": 0.002,
            "wow_hz": 1.6,
            "flutter_depth": 0.0008,
            "flutter_hz": 20.0,
            "snr_db": 44.0,
            "hp_hz": 32.0,
            "lp_hz": 11600.0,
            "saturation": 1.08,
            "dropouts_per_10s": 0.0,
            "stereo_skew_samples": 1.5,
        },
        "aged_ferric": {
            "speed_err": 0.020,
            "wow_depth": 0.005,
            "wow_hz": 1.8,
            "flutter_depth": 0.0020,
            "flutter_hz": 24.0,
            "snr_db": 34.0,
            "hp_hz": 38.0,
            "lp_hz": 10800.0,
            "saturation": 1.18,
            "dropouts_per_10s": 6.0,
            "stereo_skew_samples": 3.0,
        },
        "worn_portable": {
            "speed_err": -0.042,
            "wow_depth": 0.011,
            "wow_hz": 1.7,
            "flutter_depth": 0.0045,
            "flutter_hz": 26.0,
            "snr_db": 23.0,
            "hp_hz": 90.0,
            "lp_hz": 6800.0,
            "saturation": 1.40,
            "dropouts_per_10s": 15.0,
            "stereo_skew_samples": 5.0,
        },
        "extreme_wear": {
            "speed_err": -0.052,
            "wow_depth": 0.014,
            "wow_hz": 1.9,
            "flutter_depth": 0.0055,
            "flutter_hz": 29.0,
            "snr_db": 20.5,
            "hp_hz": 110.0,
            "lp_hz": 5500.0,
            "saturation": 1.48,
            "dropouts_per_10s": 18.0,
            "stereo_skew_samples": 6.0,
        },
        "diy_fast_1_5x": {
            "speed_err": 0.50,
            "wow_depth": 0.004,
            "wow_hz": 2.4,
            "flutter_depth": 0.0018,
            "flutter_hz": 30.0,
            "snr_db": 36.0,
            "hp_hz": 45.0,
            "lp_hz": 12200.0,
            "saturation": 1.15,
            "dropouts_per_10s": 2.0,
            "stereo_skew_samples": 2.0,
        },
    }

    @staticmethod
    def _ensure_deps():
        np, sp_signal, _ = _load_nbsc_dsp_backends()
        return np, sp_signal

    @classmethod
    def simulate_array(
        cls,
        audio: Any,
        sr: int = 48000,
        profile: str = "aged_type1_tape",
        seed: int = 42,
        **overrides: float,
    ) -> Any:
        """Apply physical cassette transport, head bandpass, saturation, hiss, and dropouts."""
        np, sp_signal = cls._ensure_deps()
        p_key = profile if profile in cls.PROFILES else "aged_type1_tape"
        cfg = dict(cls.PROFILES[p_key])
        cfg.update(overrides)

        x = np.asarray(audio, dtype=np.float64)
        if p_key == "clean" and not overrides:
            return x.copy()

        is_1d = x.ndim == 1
        if is_1d:
            x2 = x[:, None]
        else:
            x2 = x

        n, n_ch = x2.shape
        if n < 32:
            return x.copy()

        rng = np.random.default_rng(seed)
        min_rate = max(
            0.45,
            1.0
            + min(0.0, float(cfg["speed_err"]))
            - abs(float(cfg["wow_depth"]))
            - abs(float(cfg["flutter_depth"]))
            - 0.01,
        )
        out_n_max = max(n, int(math.ceil(n / min_rate)) + 32)
        t = np.arange(out_n_max, dtype=np.float64) / float(sr)
        rate = (
            1.0
            + float(cfg["speed_err"])
            + float(cfg["wow_depth"]) * np.sin(2.0 * math.pi * float(cfg["wow_hz"]) * t + 0.41)
            + float(cfg["flutter_depth"]) * np.sin(2.0 * math.pi * float(cfg["flutter_hz"]) * t + 1.13)
        )
        rate = np.clip(rate, 0.45, 2.35)
        src_pos = np.cumsum(rate)
        valid_len = int(np.searchsorted(src_pos, n - 1))
        if valid_len < 16:
            valid_len = min(n, len(src_pos))
            src_pos = np.clip(src_pos[:valid_len], 0.0, float(n - 1))
        else:
            src_pos = src_pos[:valid_len]

        idx_all = np.arange(n, dtype=np.float64)
        y = np.empty((len(src_pos), n_ch), dtype=np.float64)
        skew = float(cfg.get("stereo_skew_samples", 0.0))
        for ch in range(n_ch):
            pos_ch = src_pos if ch == 0 else np.clip(src_pos + skew * ch, 0.0, float(n - 1))
            y[:, ch] = np.interp(pos_ch, idx_all, x2[:, ch])

        # Soft magnetic tape saturation
        sat = float(cfg["saturation"])
        if sat > 0.01:
            norm_sat = math.tanh(sat)
            y = np.tanh(y * sat) / max(norm_sat, 1e-6)

        # Sharp R10 / ferric deck passband rolloff
        hp = float(cfg["hp_hz"])
        lp = float(cfg["lp_hz"])
        nyq = 0.48 * float(sr)
        if hp > 1.0 and lp > hp + 100.0:
            sos = sp_signal.butter(4, [hp, min(lp, nyq)], btype="bandpass", fs=sr, output="sos")
            y = sp_signal.sosfiltfilt(sos, y, axis=0)
        elif lp > 100.0:
            sos = sp_signal.butter(4, min(lp, nyq), btype="lowpass", fs=sr, output="sos")
            y = sp_signal.sosfiltfilt(sos, y, axis=0)
        elif hp > 1.0:
            sos = sp_signal.butter(4, hp, btype="highpass", fs=sr, output="sos")
            y = sp_signal.sosfiltfilt(sos, y, axis=0)

        # Calibrated broadband + low-mid weighted tape hiss
        snr_db = float(cfg["snr_db"])
        if snr_db < 80.0:
            sig_rms = np.sqrt(np.mean(y * y, axis=0)) + 1e-9
            noise_rms = sig_rms * (10.0 ** (-snr_db / 20.0))
            white = rng.normal(0.0, 1.0, size=y.shape)
            pink_b = [0.65, 0.35]
            pink_a = [1.0, -0.55]
            colored = sp_signal.lfilter(pink_b, pink_a, white, axis=0)
            c_rms = np.sqrt(np.mean(colored * colored, axis=0)) + 1e-9
            y = y + (colored / c_rms) * noise_rms[None, :]

        # Tapered magnetic oxide dropouts (3 - 14 ms)
        d_rate = float(cfg["dropouts_per_10s"])
        if d_rate > 0.0 and len(y) > int(0.35 * sr):
            n_drops = max(1, int(round(d_rate * (len(y) / float(sr)) / 10.0)))
            safe_start = min(len(y) // 4, int(0.08 * sr))
            safe_end = max(safe_start + 128, len(y) - int(0.08 * sr))
            for _ in range(n_drops):
                dlen = int(rng.integers(max(8, int(0.003 * sr)), max(16, int(0.014 * sr))))
                if safe_end - safe_start <= dlen + 64:
                    continue
                pos = int(rng.integers(safe_start, safe_end - dlen))
                depth = float(rng.uniform(0.08, 0.18))
                env = np.full(dlen, depth, dtype=np.float64)
                fade = min(48, dlen // 4)
                if fade > 0:
                    env[:fade] = np.linspace(1.0, depth, fade)
                    env[-fade:] = np.linspace(depth, 1.0, fade)
                y[pos : pos + dlen, :] *= env[:, None]

        return y[:, 0] if is_1d else y

    @classmethod
    def simulate_wav(
        cls,
        input_wav: str,
        output_wav: str,
        profile: str = "aged_type1_tape",
        seed: int = 42,
        **overrides: float,
    ) -> Dict[str, Any]:
        """Run `simulate_array` across a PCM16 mono or stereo WAV file."""
        np, _ = cls._ensure_deps()
        with wave.open(input_wav, "rb") as wf:
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if sw != 2 or not raw:
            raise RuntimeError(f"Unsupported WAV format for simulation: {input_wav}")

        arr = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
        if n_ch > 1:
            arr = arr.reshape((-1, n_ch))

        sim = cls.simulate_array(arr, sr=sr, profile=profile, seed=seed, **overrides)
        peak = float(np.max(np.abs(sim)))
        if peak > 0.96:
            sim = sim * (0.94 / peak)

        pcm_i16 = np.clip(np.round(sim * 32767.0), -32767, 32767).astype("<i2")
        os.makedirs(os.path.dirname(os.path.abspath(output_wav)), exist_ok=True)
        with wave.open(output_wav, "wb") as wf:
            wf.setnchannels(n_ch)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm_i16.tobytes())

        mono_check = sim if sim.ndim == 1 else sim[:, 0]
        freqs = np.fft.rfftfreq(len(mono_check), d=1.0 / float(sr))
        pwr = np.abs(np.fft.rfft(mono_check)) ** 2
        inband = 100.0 * float(np.sum(pwr[(freqs >= 30.0) & (freqs <= 12000.0)])) / (float(np.sum(pwr)) + 1e-12)

        return {
            "ok": True,
            "wav_path": output_wav,
            "profile": profile,
            "channels": n_ch,
            "sample_rate": sr,
            "duration_sec": round(len(mono_check) / float(sr), 2),
            "r10_inband_pct": round(inband, 2),
        }


class NBSCVideoCodec:
    """
    NBSC v2 ("NTSC By Sound" Cassette) Analog-Hybrid Video Transcoder.
    Supports both v2 (Hamming(7,4) FEC + Tiled Polarity-Alternating MAC + TBC + DOC)
    and legacy v1 (FM Luminance + 9000 Hz QAM Chroma) decoding.
    """

    SAMPLE_RATE: int = SAMPLE_RATE
    PILOT_HZ: float = PILOT_HZ
    FSK_F0_HZ: float = FSK_F0_HZ
    FSK_F1_HZ: float = FSK_F1_HZ
    LEADER_BAUD: int = LEADER_BAUD
    VITC_BAUD: int = VITC_BAUD
    PACKET_MAGIC: bytes = PACKET_MAGIC
    SYNC_PREAMBLE_BITS: Tuple[int, ...] = SYNC_PREAMBLE_BITS
    FIELD_SYNC_HZ: Tuple[float, ...] = FIELD_SYNC_HZ
    VS_LEN_TABLE: Tuple[int, ...] = VS_LEN_TABLE

    # Legacy v1 constants kept for backward-compatible v1 decoding
    VSYNC_HZ: float = VSYNC_HZ
    HSYNC_HZ: float = HSYNC_HZ
    CHROMA_HZ: float = CHROMA_HZ
    LUMA_F0_HZ: float = LUMA_F0_HZ
    LUMA_DF_HZ: float = LUMA_DF_HZ
    VSYNC_SAMPLES: int = VSYNC_SAMPLES
    HSYNC_SAMPLES: int = HSYNC_SAMPLES
    BURST_SAMPLES: int = BURST_SAMPLES
    BURST_AMP: float = BURST_AMP
    CHROMA_AMP: float = CHROMA_AMP
    LUMA_AMP: float = LUMA_AMP

    PRESETS: Dict[str, Dict[str, Any]] = NBSC_PRESETS_DICT

    @classmethod
    def _ensure_deps(cls):
        return _load_nbsc_dsp_backends()

    @staticmethod
    def _goertzel(samples: Sequence[float], sr: int, freq: float) -> float:
        return goertzel_power(samples, sr, freq)

    @staticmethod
    def _parabolic_peak(arr: Sequence[float], idx: int) -> float:
        return parabolic_peak(arr, idx)

    # -----------------------------------------------------------------
    # Binary Control Plane Delegates (CRC-16, Hamming(7,4), Header)
    # -----------------------------------------------------------------

    @staticmethod
    def _crc16_ccitt(data: bytes) -> int:
        return crc16_ccitt(data)

    @staticmethod
    def _hamming74_encode_nibble(n: int) -> List[int]:
        return hamming74_encode_nibble(n)

    @staticmethod
    def _hamming74_decode_7bits(cw: Sequence[int]) -> int:
        return hamming74_decode_7bits(cw)

    @classmethod
    def _pack_header_bits(cls, meta: Dict[str, Any], copy_rem: int = 0) -> List[int]:
        return NBSCStreamHeader.from_dict(meta).pack_bits(copy_rem=copy_rem)

    @classmethod
    def _unpack_header_bits(cls, payload_bits: Sequence[int]) -> Optional[Dict[str, Any]]:
        hdr = NBSCStreamHeader.unpack_bits(payload_bits)
        return hdr.to_dict() if hdr is not None else None

    @classmethod
    def _modulate_fsk_bits(cls, np_mod: Any, bits: Sequence[int], baud: int, sr: int = 48000, amp: float = 0.72) -> Any:
        spb = float(sr) / float(baud)
        f_list = []
        cursor = 0.0
        for b in bits:
            nxt = cursor + spb
            n_s = int(round(nxt)) - int(round(cursor))
            cursor = nxt
            f_list.append(np_mod.full(max(1, n_s), cls.FSK_F1_HZ if b else cls.FSK_F0_HZ, dtype=np_mod.float64))
        freq_arr = np_mod.concatenate(f_list)
        phase = np_mod.cumsum((2.0 * math.pi / float(sr)) * freq_arr)
        wave_arr = amp * np_mod.sin(phase)
        if len(wave_arr) > 16:
            wave_arr[:8] *= np_mod.linspace(0.2, 1.0, 8)
            wave_arr[-8:] *= np_mod.linspace(1.0, 0.2, 8)
        return wave_arr

    @classmethod
    def _detect_opening_pilot_speed(
        cls,
        mono: Any,
        sr: int,
        speed_hint: float = 1.0,
    ) -> Tuple[float, int]:
        """Return `(speed_ratio, pilot_end_sample)` from the opening ~1500 Hz tone (0.45x–2.30x)."""
        np, _, _ = cls._ensure_deps()
        win = max(512, int(0.08 * sr))
        step = max(256, int(0.04 * sr))
        max_scan = min(len(mono), int(30.0 * sr))
        hann = np.hanning(win)
        fft_bins = np.fft.rfftfreq(win, d=1.0 / float(sr))
        # Measure in-band carrier concentration within 350..6000 Hz so low-frequency
        # motor hum (e.g. ~136 Hz) cannot dilute the pilot ratio.
        inband_idx = np.flatnonzero((fft_bins >= 350.0) & (fft_bins <= 6000.0))

        def _scan_band(f_lo: float, f_hi: float, min_ratio: float) -> Tuple[float, int]:
            b_idx = np.flatnonzero((fft_bins >= f_lo - 20.0) & (fft_bins <= f_hi + 20.0))
            if len(b_idx) == 0:
                return 1.0, 0
            freqs_measured: List[float] = []
            last_pilot_end = 0
            misses_after_hit = 0
            pos = 0
            while pos + win <= max_scan:
                seg = mono[pos : pos + win]
                seg = seg - float(np.mean(seg))
                e_tot = float(np.sum(seg * seg))
                if e_tot > 1e-4 * win:
                    spec = np.abs(np.fft.rfft(seg * hann))
                    sub = spec[b_idx]
                    peak_k = int(b_idx[int(np.argmax(sub))])
                    f_peak = cls._parabolic_peak(spec, peak_k) * (float(sr) / float(win))
                    e_band = float(np.sum(spec[inband_idx] ** 2)) + 1e-12
                    p_k0 = max(0, peak_k - 2)
                    p_k1 = min(len(spec), peak_k + 3)
                    p_pilot = float(np.sum(spec[p_k0:p_k1] ** 2)) / e_band
                    if f_lo <= f_peak <= f_hi and p_pilot > min_ratio:
                        freqs_measured.append(f_peak)
                        last_pilot_end = pos + win
                        misses_after_hit = 0
                    elif len(freqs_measured) >= 3:
                        misses_after_hit += 1
                        if misses_after_hit >= 5:
                            break
                elif len(freqs_measured) >= 3:
                    misses_after_hit += 1
                    if misses_after_hit >= 5:
                        break
                pos += step
            if len(freqs_measured) >= 3:
                med_f = float(np.median(freqs_measured))
                return med_f / cls.PILOT_HZ, last_pilot_end
            return 1.0, 0

        hint = float(speed_hint or 1.0)
        if abs(hint - 1.0) > 0.015:
            exp_hz = cls.PILOT_HZ * max(0.45, min(2.30, hint))
            sp_h, end_h = _scan_band(max(650.0, exp_hz * 0.85), min(3500.0, exp_hz * 1.15), 0.24)
            if end_h > 0:
                return sp_h, end_h

        sp_std, end_std = _scan_band(1320.0, 1680.0, 0.24)
        if end_std > 0:
            return sp_std, end_std

        sp_wide, end_wide = _scan_band(675.0, 3450.0, 0.38)
        if end_wide > 0:
            return sp_wide, end_wide
        return 1.0, 0

    @classmethod
    def _decode_fsk_packets(
        cls,
        mono: Any,
        sr: int,
        baud: int,
        speed_hint: float = 1.0,
        max_scan_samples: Optional[int] = None,
    ) -> Tuple[Optional[Dict[str, Any]], int, float]:
        """
        Scan audio for `N2` Hamming(7,4)+CRC-16 FSK packet(s).
        Returns `(decoded_meta_or_None, end_sample_of_last_packet, refined_speed_ratio)`.
        """
        np, sp_signal, _ = cls._ensure_deps()
        sub = mono if max_scan_samples is None else mono[:min(len(mono), max_scan_samples)]
        if len(sub) < int(0.35 * sr):
            return None, 0, speed_hint

        # Sync pattern 0xEB, 0x90 (16 bits) + optional leading 0xAA clock pattern (8+ bits)
        sync_16 = np.array([1 if int(b) else -1 for b in f"{0xEB:08b}{0x90:08b}"], dtype=np.float64)
        sync_24 = np.array([1 if int(b) else -1 for b in f"{0xAA:08b}{0xEB:08b}{0x90:08b}"], dtype=np.float64)

        t = np.arange(len(sub), dtype=np.float64) / float(sr)
        base_win = max(16, int(round(sr / float(baud))))
        kern = np.ones(base_win, dtype=np.float64) / float(base_win)

        # Build speed candidate grid around speed_hint (handles 0.45x-2.30x speeds & +/-8% drift)
        speed_candidates: List[float] = []
        for delta in (0.0, -0.012, 0.012, -0.025, 0.025, -0.038, 0.038, -0.052, 0.052, -0.066, 0.066, -0.080, 0.080):
            sc = round(max(0.45, min(2.35, float(speed_hint) * (1.0 + delta))), 4)
            if sc not in speed_candidates:
                speed_candidates.append(sc)
        if abs(speed_hint - 1.0) > 0.015 and 1.0 not in speed_candidates:
            speed_candidates.append(1.0)

        for s_try in speed_candidates:
            # Rescale bandpass center to match speed-shifted carrier
            f0_s = cls.FSK_F0_HZ * s_try
            f1_s = cls.FSK_F1_HZ * s_try
            w_t = max(16, int(round((sr / float(baud)) / s_try)))
            k_t = np.ones(w_t, dtype=np.float64) / float(w_t)

            e0 = np.abs(np.convolve(sub * np.exp(-1j * 2.0 * math.pi * f0_s * t), k_t, mode="same"))
            e1 = np.abs(np.convolve(sub * np.exp(-1j * 2.0 * math.pi * f1_s * t), k_t, mode="same"))
            soft = (e1 - e0) / (e1 + e0 + 1e-6)

            spb = (float(sr) / float(baud)) / s_try
            # Sample at 4x oversampled phases so sync threshold is robust
            step_ov = max(1, int(round(spb / 4.0)))
            soft_ds = soft[::step_ov]
            if len(soft_ds) < 40:
                continue
            ov = spb / float(step_ov)

            # Evaluate 24-bit sync pattern (0xAA 0xEB 0x90) at integer oversampled steps
            lags = np.round(np.arange(len(sync_24)) * ov).astype(int)
            max_i = len(soft_ds) - int(lags[-1]) - int(round(205 * ov)) - 1
            if max_i <= 1:
                continue

            corr_scores = np.zeros(max_i, dtype=np.float64)
            for b_i, pol in enumerate(sync_24):
                corr_scores += pol * soft_ds[lags[b_i] : lags[b_i] + max_i]
            corr_scores /= float(len(sync_24))

            pks, _ = sp_signal.find_peaks(corr_scores, height=0.35, distance=max(10, int(round(140 * ov))))
            if len(pks) == 0:
                continue

            # Extract candidate 196-bit payloads for every peak
            bit_arrays: List[np.ndarray] = []
            end_positions: List[int] = []
            for p_ds in pks[:6]:
                p_abs = float(p_ds * step_ov)
                # Transition-assisted fine refinement of payload bit sampling
                data_start = p_abs + 24.0 * spb
                # Refine local phase from the trailing edge of sync_24 transitions inside [-6..0] bits before data_start
                pay_bits = np.empty(196, dtype=np.int32)
                pay_soft = np.empty(196, dtype=np.float64)
                phase_off = 0.0
                for bi in range(196):
                    pos_s = data_start + bi * spb + phase_off
                    idx_c = int(round(pos_s))
                    if 0 <= idx_c < len(soft):
                        sv = float(soft[idx_c])
                        pay_soft[bi] = sv
                        pay_bits[bi] = 1 if sv >= 0.0 else 0
                        # Track zero-crossing boundary at `(bi - 0.5) * spb` when bit polarity flips
                        if bi > 0 and pay_bits[bi] != pay_bits[bi - 1]:
                            bnd = data_start + (bi - 0.5) * spb + phase_off
                            lo_b = max(1, int(round(bnd - 0.30 * spb)))
                            hi_b = min(len(soft) - 1, int(round(bnd + 0.30 * spb)))
                            if hi_b > lo_b:
                                seg_b = soft[lo_b:hi_b]
                                z_idx = lo_b + int(np.argmin(np.abs(seg_b)))
                                err = z_idx - bnd
                                phase_off += max(-0.08 * spb, min(0.08 * spb, 0.25 * err))
                    else:
                        pay_soft[bi] = 0.0
                        pay_bits[bi] = 0
                end_positions.append(int(round(data_start + (195.5 * spb) + phase_off)))
                bit_arrays.append(pay_soft)
                decoded = cls._unpack_header_bits(pay_bits.tolist())
                if decoded is not None:
                    copy_rem = int(decoded.get("copy_rem", 0))
                    per_copy_samps = int(round((len(cls.SYNC_PREAMBLE_BITS) + 196) * (float(sr) / float(baud)) / s_try + (0.03 * sr) / s_try))
                    guard_samps = int(round((0.05 if baud == cls.LEADER_BAUD else 0.02) * sr / s_try))
                    effective_end = end_positions[-1] + copy_rem * per_copy_samps + guard_samps
                    return decoded, effective_end, s_try

            # Multi-copy majority vote across soft reliabilities when individual copies had multiple errors
            if len(bit_arrays) >= 2:
                voted_soft = np.sum(bit_arrays, axis=0)
                voted_bits = [1 if v >= 0.0 else 0 for v in voted_soft]
                decoded = cls._unpack_header_bits(voted_bits)
                if decoded is not None:
                    copy_rem = int(decoded.get("copy_rem", 0))
                    per_copy_samps = int(round((len(cls.SYNC_PREAMBLE_BITS) + 196) * (float(sr) / float(baud)) / s_try + (0.03 * sr) / s_try))
                    guard_samps = int(round((0.05 if baud == cls.LEADER_BAUD else 0.02) * sr / s_try))
                    effective_end = end_positions[-1] + copy_rem * per_copy_samps + guard_samps
                    return decoded, effective_end, s_try

        return None, 0, speed_hint

    # -----------------------------------------------------------------
    # Pure-Stdlib NBSC Detector (`is_nbsc_wav`, Zero Heavy Imports)
    # -----------------------------------------------------------------

    @classmethod
    def _decode_fsk_bits_stdlib(cls, mono: List[float], sr: int, baud: int) -> bool:
        """Pure-Python lightweight scanner checking for a valid 'N2' CRC-16 FSK packet."""
        return decode_fsk_bits_stdlib(mono, sr, baud) is not None

    @classmethod
    def is_nbsc_wav(cls, wav_path: str) -> bool:
        """
        Lightweight stdlib WAV signature check (zero NumPy/SciPy import overhead).
        Detects BOTH NBSC v2 (1500 Hz pure-sine pilot + 1200/2400 Hz FSK or CRC-16 N2 packet)
        and legacy NBSC v1 (1500 Hz pilot + preset tag / 950 Hz V-Sync).
        """
        return _proto_is_nbsc_wav(wav_path)

    # -----------------------------------------------------------------
    # Media Probing, Orientation-Preserving Geometry & Frame Loading
    # -----------------------------------------------------------------

    @classmethod
    def probe_media_geometry(cls, media_path: str) -> Dict[str, Any]:
        """Probe resolution, aspect, stream type (still vs video), and rotation using ffprobe."""
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            return {"width": 320, "height": 240, "fps": 2.0, "is_still": False}
        cmd = [
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,duration,nb_frames:stream_tags=rotate",
            "-of", "default=noprint_wrappers=1:nokey=0",
            media_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        info: Dict[str, Any] = {"width": 320, "height": 240, "fps": 25.0, "is_still": False, "codec": ""}
        nb_frames = "N/A"
        dur_s = None
        rot = 0
        for line in res.stdout.splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if k == "codec_name":
                info["codec"] = v.lower()
            elif k == "width" and v.isdigit():
                info["width"] = int(v)
            elif k == "height" and v.isdigit():
                info["height"] = int(v)
            elif k == "nb_frames":
                nb_frames = v
            elif k == "duration":
                try:
                    dur_s = float(v)
                    info["duration"] = dur_s
                except ValueError:
                    pass
            elif k == "r_frame_rate" and "/" in v:
                num, den = v.split("/", 1)
                if den.isdigit() and int(den) > 0:
                    info["fps"] = float(num) / float(den)
            elif k == "rotate":
                try:
                    rot = int(float(v))
                except ValueError:
                    pass
        if abs(rot) in (90, 270):
            info["width"], info["height"] = info["height"], info["width"]

        still_codecs = ("mjpeg", "png", "webp", "bmp", "tiff", "gif", "ppm")
        if info["codec"] in still_codecs and (nb_frames in ("N/A", "1", "0") or (dur_s is not None and dur_s <= 0.1)):
            info["is_still"] = True
        return info

    @classmethod
    def compute_aspect_geometry(
        cls,
        src_w: int,
        src_h: int,
        preset_cfg: Dict[str, Any],
        max_tile_px: int = 160,
    ) -> Tuple[int, int, int]:
        """
        Compute aspect-preserving `(width, height, n_tiles)` aligned for tiling,
        chroma decimation (`chroma_div`), and interlacing (`interlace`).
        Enforces real-time field budget for 15 FPS / 30 FPS presets.
        """
        src_w = max(16, int(src_w))
        src_h = max(16, int(src_h))
        aspect = float(src_w) / float(src_h)
        target_px = int(preset_cfg["target_pixels"])
        interlace = int(preset_cfg["interlace"])
        chroma_div = int(preset_cfg["chroma_div"])
        channels = int(preset_cfg["channels"])
        fps = float(preset_cfg["fps"])
        spp_y = int(preset_cfg["spp_y"])
        spp_c = int(preset_cfg["spp_c"])
        hs = int(preset_cfg["hs_samples"])
        porch = int(preset_cfg["porch_samples"])
        vs = int(preset_cfg["vs_samples"])
        tile_cap = max(32, int(max_tile_px))

        is_rt = fps >= 10.0 and not bool(preset_cfg.get("allow_slow_time", False))
        # Real-time ceiling per audio field (allow up to 1.08x so no preset exceeds ~1.08x real-time)
        max_field_samps = int(round(1.08 * float(cls.SAMPLE_RATE) / fps)) if is_rt else 10_000_000

        scale = 1.0
        best_dims = (64, 48, 1)
        for _ in range(12):
            cur_target = max(768.0, float(target_px) * scale)
            raw_h = math.sqrt(cur_target / max(0.25, aspect))
            raw_w = raw_h * aspect
            n_tiles = max(1, min(8, int(math.ceil(raw_w / float(tile_cap)))))
            w_step = max(4, n_tiles * chroma_div * 2)
            h_step = max(2, interlace * channels * 2) if channels > 1 else max(2, interlace * 2)

            w_q = max(w_step, min(384, int(round(raw_w / w_step)) * w_step))
            h_q = max(h_step, min(320, int(round(raw_h / h_step)) * h_step))
            # Preserve orientation inequality if clearly portrait or landscape
            if src_w > src_h and w_q < h_q:
                w_q = max(w_q, h_q)
                w_q = int(math.ceil(w_q / float(w_step))) * w_step
            elif src_h > src_w and h_q < w_q:
                h_q = max(h_q, w_q)
                h_q = int(math.ceil(h_q / float(h_step))) * h_step

            n_tiles = max(1, min(8, int(math.ceil(w_q / float(tile_cap)))))
            while (w_q % n_tiles) != 0 and n_tiles > 1:
                n_tiles -= 1
            tw = max(8, w_q // n_tiles)
            cw = max(2, tw // chroma_div)
            nom_line = hs + 2 * porch + tw * spp_y + cw * spp_c
            lines_per_field_ch = max(1, (h_q // interlace) // channels)
            field_samps = vs + lines_per_field_ch * nom_line + hs
            best_dims = (w_q, h_q, n_tiles)
            if not is_rt or field_samps <= max_field_samps:
                return best_dims
            scale *= 0.85

        return best_dims

    @classmethod
    def detect_black_bar_crop(
        cls,
        media_path: str,
        *,
        probe: Optional[Dict[str, Any]] = None,
        limit: int = 24,
        round_to: int = 2,
    ) -> Optional[Dict[str, Any]]:
        """
        Run FFmpeg `cropdetect` over a short preview of `media_path` and return
        the active interior crop rectangle `{w, h, x, y, filter}` if meaningful
        letterbox or pillarbox black bars are found (otherwise `None`).
        """
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return None
        pr = probe if probe is not None else cls.probe_media_geometry(media_path)
        src_w = max(16, int(pr.get("width", 320)))
        src_h = max(16, int(pr.get("height", 240)))
        is_still = bool(pr.get("is_still", False))

        vf_cd = f"cropdetect=limit={int(limit)}:round={int(round_to)}:reset=0"
        if is_still:
            cmd = [ffmpeg, "-v", "info", "-i", media_path, "-vframes", "1", "-vf", vf_cd, "-f", "null", "-"]
        else:
            cmd = [ffmpeg, "-v", "info", "-t", "4.0", "-i", media_path, "-vf", vf_cd, "-f", "null", "-"]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except Exception:
            return None

        matches = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", res.stderr or "")
        if not matches:
            return None

        valid: List[Tuple[int, int, int, int]] = []
        for cw_s, ch_s, cx_s, cy_s in matches:
            cw, ch, cx, cy = int(cw_s), int(ch_s), int(cx_s), int(cy_s)
            if 16 <= cw <= src_w and 16 <= ch <= src_h and cx >= 0 and cy >= 0:
                valid.append((cw, ch, cx, cy))
        if not valid:
            return None

        # Take the union bounding box across valid frames so slight fade/edge motion isn't clipped
        x0 = min(cx for _w, _h, cx, _y in valid)
        y0 = min(cy for _w, _h, _x, cy in valid)
        x1 = max(cx + cw for cw, _h, cx, _y in valid)
        y1 = max(cy + ch for _w, ch, _x, cy in valid)
        cw = max(16, min(src_w - x0, x1 - x0))
        ch = max(16, min(src_h - y0, y1 - y0))
        if round_to > 1:
            cw = max(16, (cw // round_to) * round_to)
            ch = max(16, (ch // round_to) * round_to)

        trims_bars = (cw <= src_w - 4) or (ch <= src_h - 4)
        enough_area = (cw * ch) >= int(0.35 * src_w * src_h)
        if trims_bars and enough_area:
            return {
                "w": cw,
                "h": ch,
                "x": x0,
                "y": y0,
                "src_w": src_w,
                "src_h": src_h,
                "filter": f"crop={cw}:{ch}:{x0}:{y0}",
            }

        if not is_still:
            dur = float(pr.get("duration", 0.0) or 0.0)
            if dur <= 0.0:
                dur = 10.0
            ui_crop = cls._detect_static_ui_border_crop(
                media_path, src_w, src_h, dur, round_to=round_to, ffmpeg=ffmpeg
            )
            if ui_crop is not None:
                return ui_crop
        return None

    @classmethod
    def _detect_static_ui_border_crop(
        cls,
        media_path: str,
        src_w: int,
        src_h: int,
        dur_sec: float,
        *,
        round_to: int = 2,
        ffmpeg: str = "ffmpeg",
    ) -> Optional[Dict[str, Any]]:
        """
        Detect non-black static borders (e.g. YouTube UI title bars, colored/patterned
        pillarbox sidebars) by measuring per-pixel temporal motion across preview frames.
        Leaves static slideshows or low-motion content untouched.
        """
        try:
            np, _, _ = cls._ensure_deps()
        except Exception:
            return None
        tw = 180
        th = max(32, int(round(src_h * tw / float(max(1, src_w)))) & ~1)
        win_dur = max(1.5, min(20.0, float(dur_sec)))
        fps_s = 12.0 / win_dur
        try:
            res = subprocess.run(
                [
                    ffmpeg, "-v", "error", "-t", f"{win_dur:.2f}", "-i", media_path,
                    "-vf", f"fps={fps_s:.3f},scale={tw}:{th}", "-vframes", "14",
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
                ],
                capture_output=True,
                timeout=20,
            )
        except Exception:
            return None
        raw = res.stdout or b""
        frame_bytes = tw * th * 3
        nf = len(raw) // frame_bytes
        if nf < 5:
            return None
        arr = np.frombuffer(raw[: nf * frame_bytes], dtype=np.uint8).reshape((nf, th, tw, 3)).astype(np.float64) / 255.0
        tstd = np.max(np.std(arr, axis=0), axis=-1)
        int_motion = float(np.median(tstd[th // 4 : (3 * th) // 4, tw // 4 : (3 * tw) // 4]))
        if int_motion < 0.04:
            return None

        row_frozen = np.mean(tstd < 0.018, axis=1)
        top = 0
        while top < th // 3 and row_frozen[top] >= 0.90:
            top += 1
        bot = th - 1
        while bot > (2 * th) // 3 and row_frozen[bot] >= 0.90:
            bot -= 1
        if top < int(0.05 * th):
            top = 0
        if (th - 1 - bot) < int(0.05 * th):
            bot = th - 1

        tstd_v = tstd[top : bot + 1, :]
        col_frozen = np.mean(tstd_v < 0.018, axis=0)
        left = 0
        while left < tw // 3 and col_frozen[left] >= 0.90:
            left += 1
        right = tw - 1
        while right > (2 * tw) // 3 and col_frozen[right] >= 0.90:
            right -= 1
        if left < int(0.05 * tw):
            left = 0
        if (tw - 1 - right) < int(0.05 * tw):
            right = tw - 1

        r_step = max(2, int(round_to))
        x0 = max(0, (int(round(left * src_w / float(tw))) // r_step) * r_step)
        y0 = max(0, (int(round(top * src_h / float(th))) // r_step) * r_step)
        x1 = min(src_w, ((int(round((right + 1) * src_w / float(tw))) + r_step - 1) // r_step) * r_step)
        y1 = min(src_h, ((int(round((bot + 1) * src_h / float(th))) + r_step - 1) // r_step) * r_step)
        cw = ((x1 - x0) // r_step) * r_step
        ch = ((y1 - y0) // r_step) * r_step
        cw = max(16, min(src_w - x0, cw))
        ch = max(16, min(src_h - y0, ch))
        if cw < 16 or ch < 16:
            return None
        trims_bars = (cw <= src_w - 8) or (ch <= src_h - 8)
        enough_area = (cw * ch) >= int(0.35 * src_w * src_h)
        if not (trims_bars and enough_area):
            return None
        return {
            "w": cw,
            "h": ch,
            "x": x0,
            "y": y0,
            "src_w": src_w,
            "src_h": src_h,
            "filter": f"crop={cw}:{ch}:{x0}:{y0}",
        }

    @classmethod
    def _load_media_rgb_frames(
        cls,
        media_path: str,
        width: int,
        height: int,
        fps: float,
        is_still: bool,
        still_frames: int,
        max_duration_sec: Optional[float] = None,
        crop_filter: Optional[str] = None,
        rotate_cw90: bool = False,
    ) -> Any:
        np, _, _ = cls._ensure_deps()
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg is required for NBSC media loading.")

        vf_parts: List[str] = []
        if not is_still:
            vf_parts.append(f"fps={fps:.3f}")
        if crop_filter:
            vf_parts.append(crop_filter)
        if rotate_cw90:
            vf_parts.append("transpose=1")
        vf_parts.append(f"scale={width}:{height}:flags=lanczos")
        vf_parts.append("format=rgb24")
        vf = ",".join(vf_parts)

        if is_still:
            cmd = [ffmpeg, "-y", "-v", "error", "-i", media_path, "-vframes", "1", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        else:
            cmd = [ffmpeg, "-y", "-v", "error"]
            if max_duration_sec is not None and float(max_duration_sec) > 0.0:
                cmd.extend(["-t", f"{max(0.25, float(max_duration_sec)):.2f}"])
            cmd.extend([
                "-i", media_path,
                "-vf", vf,
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
            ])
        res = subprocess.run(cmd, capture_output=True, timeout=600)
        if res.returncode != 0 or not res.stdout:
            raise RuntimeError(f"ffmpeg failed decoding '{media_path}': {res.stderr.decode(errors='replace')}")

        frame_bytes = width * height * 3
        n_frames = len(res.stdout) // frame_bytes
        if n_frames <= 0:
            raise RuntimeError(f"No RGB frames decoded from '{media_path}'.")

        frames = np.frombuffer(res.stdout[: n_frames * frame_bytes], dtype=np.uint8).reshape(
            (n_frames, height, width, 3)
        ).astype(np.float64) / 255.0
        if is_still and n_frames == 1 and still_frames > 1:
            frames = np.repeat(frames, still_frames, axis=0)
        return frames

    @classmethod
    def _load_media_audio_mono(
        cls,
        media_path: str,
        *,
        sr: int = 48000,
        max_duration_sec: Optional[float] = None,
    ) -> Optional[Any]:
        """Extract mono `sr`-Hz float64 audio from `media_path`, or None if no audio track exists."""
        np, _, _ = cls._ensure_deps()
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return None
        cmd = [ffmpeg, "-y", "-v", "error"]
        if max_duration_sec is not None and float(max_duration_sec) > 0.0:
            cmd.extend(["-t", f"{max(0.25, float(max_duration_sec)):.2f}"])
        cmd.extend([
            "-i", media_path,
            "-vn", "-ac", "1", "-ar", str(int(sr)),
            "-f", "s16le", "-",
        ])
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=600)
        except Exception:
            return None
        if res.returncode != 0 or not res.stdout:
            return None
        usable = len(res.stdout) - (len(res.stdout) % 2)
        if usable < int(0.05 * sr) * 2:
            return None
        return np.frombuffer(res.stdout[:usable], dtype="<i2").astype(np.float64) / 32768.0

    # -----------------------------------------------------------------
    # NBSC v2 Encoder
    # -----------------------------------------------------------------

    @classmethod
    def modulate_vbi_packet(
        cls,
        payload: bytes,
        mode: str = "dqpsk",
        sr: int = SAMPLE_RATE,
        amp: float = 0.72,
    ) -> List[float]:
        """Modulate a digital VBI payload packet (`dqpsk`, `dbpsk`, or `fsk`)."""
        m_code = VBI_MOD_KEY_TO_CODE.get(str(mode or "fsk").strip().lower(), VBI_MOD_FSK)
        return modulate_vbi_dpsk_packet(payload, mode=m_code, sr=sr, amp=amp)

    @classmethod
    def demodulate_vbi_packet(
        cls,
        rx: Sequence[float],
        expected_payload_len: int = VBI_DATA_PAYLOAD_BYTES,
        mode: str = "dqpsk",
        sr: int = SAMPLE_RATE,
        speed_hint: float = 1.0,
    ) -> Tuple[Optional[bytes], bool, float]:
        """Demodulate a digital VBI payload packet (`dqpsk`, `dbpsk`, or `fsk`)."""
        m_code = VBI_MOD_KEY_TO_CODE.get(str(mode or "fsk").strip().lower(), VBI_MOD_FSK)
        return demodulate_vbi_dpsk_packet(rx, expected_payload_len, mode=m_code, sr=sr, speed_hint=speed_hint)

    @classmethod
    def encode_video_to_nbsc_wav(
        cls,
        video_path: str,
        output_wav_path: str,
        preset: str = "r10_standard",
        color: bool = True,
        max_duration_sec: Optional[float] = None,
        still_frames: Optional[int] = None,
        encoding_mode: str = "hifi",
        tape_type: Optional[str] = None,
        audio_mode: str = "vbi_video_first",
        hs_samples_override: Optional[int] = None,
        porch_samples_override: Optional[int] = None,
        vbi_audio_key: str = "none",
        audio_cap_db: float = -10.0,
        override_empirical_limits: bool = False,
        auto_crop_black_bars: bool = False,
        auto_rotate_vertical: bool = True,
        pal_chroma_alt: Optional[bool] = None,
        vbi_mod_mode: Optional[str] = None,
        vbi_data_packets: Optional[Sequence[bytes]] = None,
        compensation: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Encode any video or still image into an NBSC v2 hybrid binary-FEC +
        tiled polarity-alternating component MAC WAV (`hifi` or `worn_deck`).
        """
        np, sp_signal, sp_ndimage = cls._ensure_deps()
        p_key = preset if preset in cls.PRESETS else "r10_standard"
        cfg = dict(cls.PRESETS[p_key])
        enc_mode = "worn_deck" if encoding_mode == "worn_deck" else "hifi"

        norm_tape_tier: Optional[str] = None
        if tape_type is not None:
            from Reely_Core.core.empirical_limits import (
                evaluate_encode_config,
                get_tier_limits,
                normalize_tape_tier,
            )

            norm_tape_tier = normalize_tape_tier(tape_type)
            tier = get_tier_limits(norm_tape_tier)
            eval_res = evaluate_encode_config(
                preset=cfg,
                tape_type=norm_tape_tier,
                audio_mode=audio_mode,
                hs_samples=hs_samples_override,
                porch_samples=porch_samples_override,
                vbi_audio_key=vbi_audio_key,
                audio_cap_db=audio_cap_db,
                override_limits=bool(override_empirical_limits),
            )
            if not eval_res["allowed"] and not override_empirical_limits:
                raise ValueError("; ".join(eval_res["violations"]))
        else:
            tier = None
        if audio_mode == "channel_split_music_first":
            cfg["channels"] = 1

        if enc_mode == "worn_deck":
            cfg["spp_y"] = max(3, int(cfg["spp_y"])) if tier is None else max(int(cfg["spp_y"]), 2 if norm_tape_tier == "worn_portable" else int(cfg["spp_y"]))
            cfg["spp_c"] = max(3, int(cfg["spp_c"])) if tier is None else max(int(cfg["spp_c"]), 2 if norm_tape_tier == "worn_portable" else int(cfg["spp_c"]))
            if hs_samples_override is None:
                cfg["hs_samples"] = min(30, int(cfg["hs_samples"]) + 6)
            if porch_samples_override is None:
                cfg["porch_samples"] = min(14, int(cfg["porch_samples"]) + 4)
            cfg["vs_samples"] = 192 if float(cfg["fps"]) < 10.0 else 128
            max_tile_px = 64
        else:
            max_tile_px = 64 if norm_tape_tier == "worn_portable" else 160

        if hs_samples_override is not None:
            hs_val = max(4, min(30, int(hs_samples_override)))
            hs_val = hs_val if (hs_val % 2 == 0) else min(30, hs_val + 1)
            cfg["hs_samples"] = hs_val
        if porch_samples_override is not None:
            cfg["porch_samples"] = max(2, min(15, int(porch_samples_override)))

        if tier is not None and not override_empirical_limits:
            cfg["hs_samples"] = max(int(cfg["hs_samples"]), int(tier.min_hs_samples))
            if int(cfg["hs_samples"]) % 2 != 0:
                cfg["hs_samples"] = min(30, int(cfg["hs_samples"]) + 1)
            cfg["porch_samples"] = max(int(cfg["porch_samples"]), int(tier.min_porch_samples))
            cfg["vs_samples"] = max(int(cfg["vs_samples"]), int(tier.min_vs_samples))
            if int(cfg["vs_samples"]) not in VS_LEN_TABLE:
                cfg["vs_samples"] = next((v for v in VS_LEN_TABLE if v >= int(cfg["vs_samples"])), 192)

        probe = cls.probe_media_geometry(video_path)
        eff_w = max(16, int(probe["width"]))
        eff_h = max(16, int(probe["height"]))
        crop_info = cls.detect_black_bar_crop(video_path, probe=probe) if auto_crop_black_bars else None
        if crop_info is not None:
            eff_w = int(crop_info["w"])
            eff_h = int(crop_info["h"])

        rotated_vertical = bool(auto_rotate_vertical and eff_h > eff_w)
        if rotated_vertical:
            enc_src_w, enc_src_h = eff_h, eff_w
            aspect_flag = ASPECT_9_16_ROTATED
        else:
            enc_src_w, enc_src_h = eff_w, eff_h
            aspect_flag = classify_aspect_flag(eff_w, eff_h, rotated_cw90=False)

        width, height, n_tiles = cls.compute_aspect_geometry(
            enc_src_w, enc_src_h, cfg, max_tile_px=max_tile_px
        )
        fps = float(cfg["fps"])
        interlace = int(cfg["interlace"])
        spp_y = int(cfg["spp_y"])
        spp_c = int(cfg["spp_c"])
        chroma_div = int(cfg["chroma_div"])
        channels = int(cfg["channels"])
        embed_vitc = bool(cfg["embed_vitc"]) and (fps <= 4.0)
        hs = int(cfg["hs_samples"])
        porch = int(cfg["porch_samples"])
        vs_samples = int(cfg["vs_samples"])
        sr = cls.SAMPLE_RATE

        # Load source audio track if Channel-Split or VBI Digital Audio is selected on non-still video
        eff_max_dur: Optional[float] = (
            float(max_duration_sec) if (max_duration_sec is not None and float(max_duration_sec) > 0.0) else None
        )
        src_audio = None
        audio_code = AUDIO_CODE_NONE
        wants_split = audio_mode == "channel_split_music_first"
        wants_vbi = (not wants_split) and (vbi_audio_key in VBI_KEY_TO_AUDIO_CODE)
        if (not bool(probe["is_still"])) and (wants_split or wants_vbi):
            src_audio = cls._load_media_audio_mono(
                video_path, sr=sr, max_duration_sec=eff_max_dur
            )
            if src_audio is not None and len(src_audio) > 0:
                audio_code = (
                    AUDIO_CODE_SPLIT_ANALOG
                    if wants_split
                    else VBI_KEY_TO_AUDIO_CODE[vbi_audio_key]
                )
        if vbi_data_packets and audio_code == AUDIO_CODE_NONE:
            audio_code = AUDIO_CODE_VBI_DATA_PACKET
            embed_vitc = False

        if pal_chroma_alt is None:
            pal_alt = bool(
                color
                and enc_mode != "worn_deck"
                and norm_tape_tier != "worn_portable"
                and (norm_tape_tier in ("type_i", "type_ii", "type_iv") or p_key.startswith("nbsc_plus_"))
            )
        else:
            pal_alt = bool(color and pal_chroma_alt)

        if vbi_mod_mode is not None:
            vbi_mod_code = VBI_MOD_KEY_TO_CODE.get(str(vbi_mod_mode).strip().lower(), VBI_MOD_FSK)
            if norm_tape_tier == "worn_portable" and vbi_mod_code == VBI_MOD_DQPSK and not override_empirical_limits:
                raise ValueError(
                    "90° DQPSK VBI exceeds the Worn Portable (TCM-37V) scrape-jitter cliff; select DBPSK/FSK or enable Settings override."
                )
        else:
            vbi_mod_code = select_vbi_digital_mode(norm_tape_tier, enc_mode, preset_key=p_key)

        tw = width // n_tiles
        cw = max(2, tw // chroma_div)
        act_y_s = tw * spp_y
        act_c_s = (cw * spp_c) if color else 0
        nom_line_s = hs + 2 * porch + act_y_s + act_c_s
        lines_per_field_ch = max(1, (height // interlace) // channels)
        sub_per_field_ch = lines_per_field_ch * n_tiles
        base_field_samps = vs_samples + sub_per_field_ch * nom_line_s + hs

        # Lock effective FPS <= real-time tape capacity when embedding synchronized A/V audio
        realtime_feasible = True
        need_rt = audio_code != AUDIO_CODE_NONE and audio_code != AUDIO_CODE_VBI_DATA_PACKET
        if need_rt:
            embed_vitc = False
            fps, _rt_geom, _rt_slot, realtime_feasible = solve_realtime_nbsc_fps(
                fps,
                sr=sr,
                width=width,
                height=height,
                interlace=interlace,
                channels=channels,
                color=bool(color),
                chroma_div=chroma_div,
                spp_y=spp_y,
                spp_c=spp_c,
                hs_samples=hs,
                porch_samples=porch,
                vs_samples=vs_samples,
                n_tiles=n_tiles,
                aspect_flag=aspect_flag,
                audio_code=audio_code,
                pal_chroma_alt=pal_alt,
                vbi_mod_mode=vbi_mod_code,
                embed_vitc=False,
                allow_slow_time=bool(cfg.get("allow_slow_time", True)),
            )
            if not realtime_feasible:
                print(
                    f"[!] NBSC+ note: {vbi_audio_key} on {channels}ch exceeds 48 kHz real-time "
                    f"budget; encoding slow-time archival at {fps:.2f} FPS (use Stereo or adpcm_4k for 1:1 real-time)."
                )
        fps = max(0.25, round(float(fps), 2))

        n_still_rep = still_frames if still_frames is not None else (2 if interlace == 1 else max(6, interlace * 2))
        frames = cls._load_media_rgb_frames(
            video_path,
            width=width,
            height=height,
            fps=fps,
            is_still=bool(probe["is_still"]),
            still_frames=n_still_rep,
            max_duration_sec=eff_max_dur,
            crop_filter=crop_info["filter"] if crop_info is not None else None,
            rotate_cw90=rotated_vertical,
        )
        n_frames = int(len(frames))

        hdr_meta = {
            "color": bool(color),
            "channels": channels,
            "interlace": interlace,
            "chroma_div": chroma_div,
            "embed_vitc": embed_vitc,
            "width": width,
            "height": height,
            "fps": fps,
            "spp_y": spp_y,
            "spp_c": spp_c,
            "hs_samples": hs,
            "porch_samples": porch,
            "vs_samples": vs_samples,
            "n_tiles": n_tiles,
            "aspect_flag": aspect_flag,
            "audio_code": audio_code,
            "pal_chroma_alt": pal_alt,
            "vbi_mod_mode": vbi_mod_code,
        }
        hdr_obj = NBSCStreamHeader.from_dict(hdr_meta)
        geom = hdr_obj.derived_geometry(sr)
        field_slot_samps = (
            max(geom.nom_payload_span, int(round(float(sr) / fps)))
            if hdr_obj.has_audio
            else 0
        )

        vbi_audio_arr = None
        vbi_blk = geom.vbi_audio_block_samples
        if hdr_obj.is_vbi_audio and src_audio is not None and vbi_blk > 0:
            vbi_sr = float(hdr_obj.vbi_audio_sr_hz)
            target_src_n = max(16, int(round((float(n_frames) / fps) * float(sr))))
            aud_win = src_audio[:target_src_n]
            if len(aud_win) < target_src_n:
                aud_win = np.pad(aud_win, (0, target_src_n - len(aud_win)))
            sos_aa = sp_signal.butter(4, min(0.44 * vbi_sr, 0.44 * float(sr)), btype="lowpass", fs=sr, output="sos")
            aud_filt = sp_signal.sosfiltfilt(sos_aa, aud_win)
            total_vbi_s = n_frames * vbi_blk
            vbi_audio_arr = np.interp(
                np.linspace(0.0, float(len(aud_filt) - 1), total_vbi_s),
                np.arange(len(aud_filt), dtype=np.float64),
                aud_filt,
            )

        is_worn_pilot = enc_mode == "worn_deck" or norm_tape_tier == "worn_portable"
        n_leader_copies = 4 if enc_mode == "worn_deck" else 3
        gap_sec = 0.04 if enc_mode == "worn_deck" else 0.03
        pilot_dur_sec = 2.75 if is_worn_pilot else 0.60
        pilot_amp = 0.88 if is_worn_pilot else 0.72

        # Build opening leader: 0.10s guard + pilot (1500Hz; 2.75s@-1.1dBFS on worn deck) + N x 300-baud FSK packets
        t_pil = np.arange(int(pilot_dur_sec * sr), dtype=np.float64) / float(sr)
        pil_wave = pilot_amp * np.sin(2.0 * math.pi * cls.PILOT_HZ * t_pil)
        edge = int(0.01 * sr)
        pil_wave[:edge] *= np.linspace(0.0, 1.0, edge)
        pil_wave[-edge:] *= np.linspace(1.0, 0.2, edge)

        fsk_gap = np.zeros(int(gap_sec * sr), dtype=np.float64)
        leader_parts: List[Any] = [np.zeros(int(0.10 * sr), dtype=np.float64), pil_wave]
        pkt_bits_c0 = cls._pack_header_bits(hdr_meta, copy_rem=0)
        for c_rem in range(n_leader_copies - 1, -1, -1):
            pkt_bits = pkt_bits_c0 if c_rem == 0 else cls._pack_header_bits(hdr_meta, copy_rem=c_rem)
            leader_parts.append(fsk_gap)
            leader_parts.append(cls._modulate_fsk_bits(np, pkt_bits, cls.LEADER_BAUD, sr=sr, amp=0.72))
        leader_parts.append(np.zeros(int(0.05 * sr), dtype=np.float64))
        leader_wave = np.concatenate(leader_parts)
        vitc_wave = (
            np.concatenate([np.zeros(int(0.02 * sr)), cls._modulate_fsk_bits(np, pkt_bits_c0, cls.VITC_BAUD, sr=sr, amp=0.72), np.zeros(int(0.02 * sr))])
            if embed_vitc
            else None
        )

        # Precompute V-Sync pulses & Bipolar H-Sync
        t_vs = np.arange(vs_samples, dtype=np.float64) / float(sr)
        win_vs = np.ones(vs_samples, dtype=np.float64)
        if vs_samples > 16:
            win_vs[:8] = np.linspace(0.2, 1.0, 8)
            win_vs[-8:] = np.linspace(1.0, 0.2, 8)
        vs_waves = [
            0.78 * np.sin(2.0 * math.pi * cls.FIELD_SYNC_HZ[fi] * t_vs) * win_vs
            for fi in range(max(1, interlace))
        ]
        sync_p = np.concatenate([np.full(hs // 2, -0.92), np.full(hs - (hs // 2), +0.92)])

        br = porch
        wr = porch

        ch_segs: List[List[Any]] = [[leader_wave] for _ in range(channels)]
        total_fields = 0

        for f_idx in range(n_frames):
            fr = frames[f_idx]
            R, G, B = fr[:, :, 0], fr[:, :, 1], fr[:, :, 2]
            Y_img = np.clip(0.299 * R + 0.587 * G + 0.114 * B, 0.0, 1.0)
            Cb_img = np.clip(-0.168736 * R - 0.331264 * G + 0.5 * B + 0.5, 0.0, 1.0)
            Cr_img = np.clip(0.5 * R - 0.418688 * G - 0.081312 * B + 0.5, 0.0, 1.0)

            fi = f_idx % interlace
            field_rows = list(range(fi, height, interlace))
            vbi_waves_ch: Optional[List[List[float]]] = None
            if vbi_audio_arr is not None:
                blk_slice = vbi_audio_arr[f_idx * vbi_blk : (f_idx + 1) * vbi_blk]
                vbi_waves_ch = encode_vbi_audio_field_waves(blk_slice.tolist(), audio_code, channels, amp=0.62)

            vbi_data_wave_arr = None
            if hdr_obj.has_vbi_data and vbi_data_packets:
                pkt_raw = bytes(vbi_data_packets[f_idx % len(vbi_data_packets)])[:VBI_DATA_PAYLOAD_BYTES].ljust(
                    VBI_DATA_PAYLOAD_BYTES, b"\x00"
                )
                vbi_data_wave_arr = np.asarray(
                    modulate_vbi_dpsk_packet(pkt_raw, mode=vbi_mod_code, sr=sr, amp=0.72),
                    dtype=np.float64,
                )

            for ch in range(channels):
                if vitc_wave is not None and f_idx > 0:
                    ch_segs[ch].append(vitc_wave)
                ch_segs[ch].append(vs_waves[fi])
                rows_ch = field_rows if channels == 1 else field_rows[ch::channels]
                sub_idx = 0
                for r in rows_ch:
                    for ti in range(n_tiles):
                        pol = 1.0 if (sub_idx % 2 == 0) else -1.0
                        # Standard MAC: chroma opposite to luma. PAL-180: shared alternating rule.
                        c_phys = pal_chroma_polarity(r, ti) if pal_alt else -pol
                        x0, x1 = ti * tw, (ti + 1) * tw
                        y_up = sp_ndimage.gaussian_filter1d(np.repeat(Y_img[r, x0:x1], spp_y), sigma=0.45)
                        parts = [
                            sync_p,
                            np.full(br, pol * -0.55),
                            np.full(wr, pol * +0.55),
                            pol * (y_up * 1.10 - 0.55),
                        ]
                        if color:
                            c_src = Cb_img[r, x0:x1] if (r % 2 == 0) else Cr_img[r, x0:x1]
                            c_ds = c_src.reshape(cw, tw // cw).mean(axis=1)
                            c_up = sp_ndimage.gaussian_filter1d(np.repeat(c_ds, spp_c), sigma=0.45)
                            parts.append(c_phys * (c_up * 1.10 - 0.55))
                        ch_segs[ch].append(np.concatenate(parts))
                        sub_idx += 1
                # Trailing dummy H-Sync closes final sub-line interval
                ch_segs[ch].append(sync_p)
                field_written = base_field_samps
                if vbi_waves_ch is not None and ch < len(vbi_waves_ch) and vbi_waves_ch[ch]:
                    v_arr = np.asarray(vbi_waves_ch[ch], dtype=np.float64)
                    ch_segs[ch].append(v_arr)
                    field_written += len(v_arr)
                elif vbi_data_wave_arr is not None:
                    if ch == 0:
                        ch_segs[ch].append(vbi_data_wave_arr)
                    else:
                        ch_segs[ch].append(np.zeros(len(vbi_data_wave_arr), dtype=np.float64))
                    field_written += len(vbi_data_wave_arr)
                if field_slot_samps > field_written:
                    ch_segs[ch].append(np.zeros(field_slot_samps - field_written, dtype=np.float64))
            total_fields += 1

        tail_guard = max(int(0.15 * sr), geom.vbi_data_samples_per_ch + int(0.05 * sr))
        for ch in range(channels):
            ch_segs[ch].append(np.zeros(tail_guard, dtype=np.float64))

        # Concatenate and pad channels to exact same length for mono or stereo
        ch_arrays = [np.concatenate(s) for s in ch_segs]
        max_len = max(len(a) for a in ch_arrays)
        sos_bp = sp_signal.butter(4, [35.0, 11700.0], btype="bandpass", fs=sr, output="sos")

        pre_pts: Tuple[Tuple[float, float], ...] = ()
        if compensation is not None and getattr(compensation, "active", False):
            raw_pre = getattr(compensation, "pre_emphasis_db", None)
            if isinstance(raw_pre, dict):
                cand_pre = tuple(sorted((float(k), float(v)) for k, v in raw_pre.items()))
            elif raw_pre:
                cand_pre = tuple((float(p[0]), float(p[1])) for p in raw_pre)
            else:
                cand_pre = ()
            if any(abs(v) > 0.25 for _f, v in cand_pre):
                pre_pts = cand_pre

        apply_eq_fn = None
        if pre_pts:
            from Reely_Core.audio.deck_calibration import apply_eq_curve_numpy
            apply_eq_fn = apply_eq_curve_numpy

        out_cols = []
        for a in ch_arrays:
            if len(a) < max_len:
                a = np.pad(a, (0, max_len - len(a)))
            bp = sp_signal.sosfiltfilt(sos_bp, a)
            if apply_eq_fn is not None and pre_pts:
                bp = apply_eq_fn(bp, sr, pre_pts)
            # Compress brief Butterworth Gibbs overshoots above 0.90 so sync-edge
            # ringing doesn't attenuate the whole track (especially worn -1.1 dBFS pilot).
            abs_bp = np.abs(bp)
            over = abs_bp > 0.90
            if np.any(over):
                bp = np.where(over, np.sign(bp) * (0.90 + 0.02 * np.tanh((abs_bp - 0.90) / 0.15)), bp)
            out_cols.append(bp)

        # Final peak guard (no-op once Gibbs spikes are soft-limited under 0.92)
        vid_peak = max((float(np.max(np.abs(col))) for col in out_cols), default=0.0)
        if vid_peak > 0.92:
            scale_v = 0.90 / vid_peak
            out_cols = [col * scale_v for col in out_cols]

        if audio_code == AUDIO_CODE_SPLIT_ANALOG and src_audio is not None:
            wav_channels = 2
            lead_n = len(leader_wave)
            active_n = max(0, max_len - lead_n - tail_guard)
            aud_seg = src_audio[:active_n]
            if len(aud_seg) < active_n:
                aud_seg = np.pad(aud_seg, (0, active_n - len(aud_seg)))
            if active_n >= 16:
                sos_aud = sp_signal.butter(4, [35.0, 12000.0], btype="bandpass", fs=sr, output="sos")
                aud_bp = sp_signal.sosfiltfilt(sos_aud, aud_seg)
                pk_a = float(np.max(np.abs(aud_bp))) + 1e-9
                cap_lin = 10.0 ** (min(-1.0, float(audio_cap_db)) / 20.0)
                aud_scaled = aud_bp * min(3.5 * cap_lin, cap_lin / pk_a)
            else:
                aud_scaled = aud_seg
            track_r = np.concatenate([
                np.zeros(lead_n, dtype=np.float64),
                aud_scaled,
                np.zeros(max(0, max_len - lead_n - len(aud_scaled)), dtype=np.float64),
            ])[:max_len]
            audio_out = np.stack([out_cols[0], track_r], axis=-1)
        else:
            wav_channels = channels
            audio_out = out_cols[0] if channels == 1 else np.stack(out_cols, axis=-1)

        # Inband energy measurement on active video track
        mono_p = audio_out if wav_channels == 1 else audio_out[:, 0]
        freqs = np.fft.rfftfreq(len(mono_p), d=1.0 / float(sr))
        pwr = np.abs(np.fft.rfft(mono_p)) ** 2
        r10_pct = 100.0 * float(np.sum(pwr[(freqs >= 30.0) & (freqs <= 12000.0)])) / (float(np.sum(pwr)) + 1e-12)

        pcm_i16 = np.clip(np.round(audio_out * 32767.0), -32767, 32767).astype("<i2")
        os.makedirs(os.path.dirname(os.path.abspath(output_wav_path)), exist_ok=True)
        with wave.open(output_wav_path, "wb") as wf:
            wf.setnchannels(wav_channels)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm_i16.tobytes())

        total_dur = max_len / float(sr)
        active_dur = max(0.05, (max_len - len(leader_wave) - tail_guard) / float(sr))
        rt_ratio = active_dur / max(0.01, float(n_frames) / fps)
        return {
            "ok": True,
            "version": 2,
            "wav_path": output_wav_path,
            "preset": p_key,
            "preset_label": cfg["label"],
            "width": width,
            "height": height,
            "display_width": height if rotated_vertical else width,
            "display_height": width if rotated_vertical else height,
            "aspect_flag": aspect_flag,
            "rotated_vertical": rotated_vertical,
            "auto_cropped": bool(crop_info is not None),
            "crop_rect": crop_info,
            "fps": fps,
            "color": bool(color),
            "interlace": interlace,
            "channels": channels,
            "wav_channels": wav_channels,
            "n_tiles": n_tiles,
            "embed_vitc": embed_vitc,
            "encoding_mode": enc_mode,
            "tape_type": norm_tape_tier,
            "audio_mode": audio_mode,
            "audio_code": audio_code,
            "has_audio": bool(hdr_obj.has_audio),
            "audio_label": hdr_obj.audio_label,
            "vbi_audio_key": vbi_audio_key,
            "pal_chroma_alt": pal_alt,
            "vbi_mod_mode": vbi_mod_code,
            "vbi_mod_label": hdr_obj.vbi_mod_label,
            "has_vbi_data": bool(hdr_obj.has_vbi_data),
            "audio_cap_db": float(audio_cap_db),
            "hs_samples": hs,
            "porch_samples": porch,
            "override_empirical_limits": bool(override_empirical_limits),
            "frames_encoded": n_frames,
            "realtime_feasible": bool(realtime_feasible),
            "field_slot_samples": int(field_slot_samps),
            "leader_duration_sec": round(len(leader_wave) / float(sr), 2),
            "active_duration_sec": round(active_dur, 2),
            "duration_sec": round(total_dur, 2),
            "realtime_ratio": round(rt_ratio, 3),
            "r10_inband_pct": round(r10_pct, 2),
        }

    # -----------------------------------------------------------------
    # NBSC v2 Decoder (TBC + Spatial/Temporal DOC + Motion Deinterlace)
    # -----------------------------------------------------------------

    @classmethod
    def _decode_channel_fields(
        cls,
        rx: Any,
        sr: int,
        meta: Dict[str, Any],
        speed_init: float,
        start_sample: int,
        ch_idx: int,
        prefer_field0: bool = True,
        compensation: Optional[Any] = None,
        vbi_chunks_out: Optional[List[Any]] = None,
        field_bounds_out: Optional[List[Tuple[int, int]]] = None,
        tbc_tier: str = "tier2_frac_phase",
        vbi_data_out: Optional[List[Tuple[Optional[bytes], bool, float]]] = None,
    ) -> Tuple[List[Tuple[int, List[int], Any, Any, Any]], int, float]:
        """
        Locate V-Syncs and decode all fields in one audio channel using closed-loop
        sub-sample TBC and dropout tracking (with optional non-destructive calibration).
        """
        np, sp_signal, _ = cls._ensure_deps()
        use_tier2 = (str(tbc_tier or "tier2_frac_phase") != "tier1_baseline")
        comp_active = bool(compensation is not None and getattr(compensation, "active", False))
        vs_win_frac = compensation.vsync_search_frac() if comp_active else 0.11
        vs_thresh = compensation.vsync_lock_thresh() if comp_active else 0.44
        hs_win_frac = compensation.hsync_search_frac() if comp_active else 0.14
        doc_ratio = compensation.doc_span_ratio() if comp_active else 0.38
        span_blend = compensation.porch_smooth_blend() if comp_active else 0.0
        W = int(meta["width"])
        H = int(meta["height"])
        interlace = int(meta["interlace"])
        channels = int(meta["channels"])
        color = bool(meta["color"])
        n_tiles = int(meta["n_tiles"])
        spp_y = int(meta["spp_y"])
        spp_c = int(meta["spp_c"])
        chroma_div = int(meta["chroma_div"])
        hs = int(meta["hs_samples"])
        porch = int(meta["porch_samples"])
        vs_samples = int(meta["vs_samples"])
        embed_vitc = bool(meta["embed_vitc"])

        tw = W // n_tiles
        cw = max(2, tw // chroma_div)
        act_y = tw * spp_y
        act_c = (cw * spp_c) if color else 0
        nom_line = hs + 2 * porch + act_y + act_c
        lines_per_field_ch = max(1, (H // interlace) // channels)
        sub_per_field_ch = lines_per_field_ch * n_tiles

        hs_eff = max(6, int(round(hs / max(0.45, min(2.35, speed_init)))))
        sync_p = np.concatenate([np.full(hs_eff // 2, -0.92), np.full(hs_eff - (hs_eff // 2), +0.92)])
        corr_h = np.correlate(rx, sync_p, mode="same")

        # Precompute V-Sync matched normalized envelopes for field tones 0..interlace-1
        t_all = np.arange(len(rx), dtype=np.float64) / float(sr)
        vs_len_s = max(32, int(round(vs_samples / speed_init)))
        kern_vs = np.ones(vs_len_s, dtype=np.float64) / float(vs_len_s)
        rms_vs = np.sqrt(np.maximum(1e-5, np.convolve(rx * rx, kern_vs, mode="same")))
        rms_vs = np.maximum(0.004, rms_vs)
        vs_scores = []
        vs_envs = []
        for fi in range(max(1, interlace)):
            f_tone = cls.FIELD_SYNC_HZ[fi] * speed_init
            mix = rx * np.exp(-1j * 2.0 * math.pi * f_tone * t_all)
            env = np.abs(np.convolve(mix, kern_vs, mode="same"))
            vs_envs.append(env)
            vs_scores.append(env / rms_vs)
        vs_max = np.max(vs_scores, axis=0)
        vs_env_max = np.max(vs_envs, axis=0)
        vs_best_fi = np.argmax(vs_scores, axis=0)

        hdr_obj = NBSCStreamHeader.from_dict(meta)
        geom_obj = hdr_obj.derived_geometry(sr)
        pal_alt = bool(hdr_obj.pal_chroma_alt)
        rx_idx_grid = np.arange(len(rx), dtype=np.float64)
        vbi_samps = int(geom_obj.vbi_audio_samples_per_ch)
        vbi_data_samps = int(geom_obj.vbi_data_samples_per_ch)
        nom_payload_span = vs_samples + sub_per_field_ch * nom_line + hs + vbi_samps + vbi_data_samps
        fps_m = max(0.25, float(meta.get("fps", 15.0)))
        field_slot_span = max(nom_payload_span, int(round(float(sr) / fps_m))) if hdr_obj.has_audio else nom_payload_span
        vitc_gap = int(round((228.0 / float(cls.VITC_BAUD) + 0.04) * sr)) if embed_vitc else 0
        est_period = (field_slot_span + vitc_gap) / speed_init

        # Find first field V-Sync near or after `start_sample`
        cal_sil_rms = float(getattr(compensation, "silence_floor_rms", 0.0) or 0.0) if comp_active else 0.0
        rms_floor = max(0.015, cal_sil_rms * 2.2)

        search_0_lo = max(vs_len_s // 2, start_sample - int(0.015 * sr))
        search_0_hi = min(len(vs_max) - vs_len_s // 2, start_sample + int(max(0.65, est_period / sr * 1.45) * sr))
        if search_0_hi <= search_0_lo:
            return [], 0, speed_init

        vs_centers: List[Tuple[int, int, bool]] = []
        if prefer_field0:
            s0_near_hi = min(len(vs_scores[0]) - vs_len_s // 2, start_sample + max(int(0.06 * sr), vs_len_s * 3))
            s0_wide_hi = min(len(vs_scores[0]) - vs_len_s // 2, start_sample + int(0.35 * sr))
            for s0_hi in (s0_near_hi, s0_wide_hi):
                if s0_hi <= search_0_lo:
                    continue
                for min_h in (0.45, 0.36):
                    mask0 = (vs_scores[0][search_0_lo:s0_hi] >= min_h) & (rms_vs[search_0_lo:s0_hi] >= rms_floor)
                    masked_env0 = np.where(mask0, vs_envs[0][search_0_lo:s0_hi], 0.0)
                    f0_pks, _ = sp_signal.find_peaks(
                        masked_env0,
                        height=1e-6,
                        distance=max(20, int(0.5 * est_period)),
                    )
                    if len(f0_pks) > 0:
                        vs_centers.append((search_0_lo + int(f0_pks[0]), 0, False))
                        break
                if vs_centers:
                    break

        if not vs_centers:
            # Mid-tape VITC or fallback: rank thresholded candidates by matched-filter envelope
            for min_h in (0.50, 0.40):
                mask_w = (vs_max[search_0_lo:search_0_hi] >= min_h) & (rms_vs[search_0_lo:search_0_hi] >= rms_floor)
                masked_env_w = np.where(mask_w, vs_env_max[search_0_lo:search_0_hi], 0.0)
                first_pks, _ = sp_signal.find_peaks(
                    masked_env_w,
                    height=1e-6,
                    distance=max(20, int(0.5 * est_period)),
                )
                if len(first_pks) > 0:
                    cur_c = search_0_lo + int(first_pks[0])
                    vs_centers.append((cur_c, int(vs_best_fi[cur_c]), False))
                    break
            if not vs_centers:
                return [], 0, speed_init

        cur_c = vs_centers[0][0]

        def _pick_vsync(
            sc_arr: Any,
            env_arr: Any,
            lo_i: int,
            hi_i: int,
            thresh: float,
            inner_pred: Optional[float] = None,
        ) -> Optional[int]:
            """Pick the best thresholded V-Sync peak via 2-stage local-peak PLL."""
            if hi_i <= lo_i:
                return None
            mask = (sc_arr[lo_i:hi_i] >= thresh) & (rms_vs[lo_i:hi_i] >= rms_floor)
            if not np.any(mask):
                return None
            if inner_pred is not None:
                inner_r = max(5, int(round(0.06 * float(vs_len_s))))
                inner_thresh = max(thresh + 0.16, 0.60)
                max_env_t = float(np.max(np.where(mask, env_arr[lo_i:hi_i], 0.0)))
                lo_in = max(lo_i + 3, int(round(inner_pred)) - inner_r)
                hi_in = min(hi_i - 3, int(round(inner_pred)) + inner_r + 1)
                if hi_in > lo_in and max_env_t > 0.0:
                    ev_s = env_arr[lo_in:hi_in]
                    is_pk = (
                        (ev_s >= env_arr[lo_in - 1 : hi_in - 1])
                        & (ev_s >= env_arr[lo_in + 1 : hi_in + 1])
                        & (ev_s >= env_arr[lo_in - 3 : hi_in - 3])
                        & (ev_s >= env_arr[lo_in + 3 : hi_in + 3])
                    )
                    m_in = (
                        is_pk
                        & (sc_arr[lo_in:hi_in] >= inner_thresh)
                        & (rms_vs[lo_in:hi_in] >= rms_floor)
                        & (ev_s >= 0.86 * max_env_t)
                    )
                    if np.any(m_in):
                        return lo_in + int(np.argmax(np.where(m_in, sc_arr[lo_in:hi_in] * ev_s, -1.0)))
            return lo_i + int(np.argmax(np.where(mask, env_arr[lo_i:hi_i], -1.0)))

        # Track subsequent V-Syncs closed-loop with expected-parity preference & EOF squelch
        min_rem = int(0.86 * field_slot_span / speed_init)
        field_need = int(0.88 * nom_payload_span / speed_init)
        max_freewheel = 4 if comp_active else 3
        freewheel_count = 0
        consecutive_locks = 1
        while cur_c + field_need < len(vs_max):
            pred = cur_c + est_period
            prev_fi = vs_centers[-1][1]
            expected_fi = (prev_fi + 1) % max(1, interlace)
            lo_wide = max(cur_c + min_rem, int(pred - vs_win_frac * est_period))
            hi_wide = min(len(vs_max) - 1, int(pred + vs_win_frac * est_period))
            if hi_wide <= lo_wide:
                break

            use_tight_prior = freewheel_count == 0 and consecutive_locks >= 2
            tight_frac = min(vs_win_frac, 0.05) if use_tight_prior else vs_win_frac
            lo_t = max(lo_wide, int(pred - tight_frac * est_period))
            hi_t = min(hi_wide, int(pred + tight_frac * est_period))
            prior_pos = float(pred) if use_tight_prior else None

            chosen_i: Optional[int] = None
            chosen_fi = expected_fi
            if interlace > 1:
                chosen_i = _pick_vsync(vs_scores[expected_fi], vs_envs[expected_fi], lo_t, hi_t, vs_thresh, prior_pos)
                if chosen_i is not None:
                    chosen_fi = expected_fi
                if chosen_i is None:
                    chosen_i = _pick_vsync(vs_scores[expected_fi], vs_envs[expected_fi], lo_wide, hi_wide, vs_thresh)
                    if chosen_i is not None:
                        chosen_fi = expected_fi
                if chosen_i is None:
                    alt_thresh = max(vs_thresh + 0.14, 0.68)
                    chosen_i = _pick_vsync(vs_max, vs_env_max, lo_wide, hi_wide, alt_thresh)
                    if chosen_i is not None:
                        chosen_fi = int(vs_best_fi[chosen_i])
            else:
                chosen_i = _pick_vsync(vs_max, vs_env_max, lo_t, hi_t, vs_thresh, prior_pos)
                if chosen_i is not None:
                    chosen_fi = int(vs_best_fi[chosen_i])
                if chosen_i is None:
                    chosen_i = _pick_vsync(vs_max, vs_env_max, lo_wide, hi_wide, vs_thresh)
                    if chosen_i is not None:
                        chosen_fi = int(vs_best_fi[chosen_i])

            if chosen_i is not None:
                if chosen_i + field_need > len(rx):
                    break
                est_period = 0.78 * est_period + 0.22 * (chosen_i - cur_c)
                cur_c = chosen_i
                freewheel_count = 0
                consecutive_locks += 1
                vs_centers.append((cur_c, chosen_fi, False))
            else:
                p_i = max(0, min(len(rms_vs) - 1, int(round(pred))))
                r_lo = max(0, p_i - vs_len_s)
                r_hi = min(len(rms_vs), p_i + vs_len_s + 1)
                local_rms = float(np.max(rms_vs[r_lo:r_hi])) if r_hi > r_lo else float(rms_vs[p_i])
                if local_rms < rms_floor:
                    break
                freewheel_count += 1
                consecutive_locks = 0
                if freewheel_count > max_freewheel:
                    break
                cand_c = int(round(pred))
                if cand_c + field_need <= len(rx):
                    cur_c = cand_c
                    vs_centers.append((cur_c, expected_fi, True))
                else:
                    break

        while len(vs_centers) > 1 and vs_centers[-1][2]:
            vs_centers.pop()

        records = []
        field_quality: List[Tuple[bool, bool]] = []
        h_peak_hist: List[float] = []
        bad_streak = 0
        span_hist: List[float] = []
        rms_hist: List[float] = []
        speed_ratios: List[float] = []
        est_stride = nom_line / speed_init
        local_dropouts = 0

        for f_seq, (vs_c, detected_fi, is_fw) in enumerate(vs_centers):
            # Enforce sequential field parity mod interlace after initial lock if coherent
            fi = detected_fi
            if f_seq > 0 and interlace > 1:
                expected_fi = (vs_centers[f_seq - 1][1] + 1) % interlace
                if detected_fi != expected_fi and (vs_scores[expected_fi][vs_c] >= vs_thresh or vs_max[vs_c] < 0.72):
                    fi = expected_fi

            field_start_est = vs_c + (vs_len_s // 2)
            # Find first H-Sync near field_start_est + 0.5*hs (multi-line comb resists porch false-locks).
            # Stay clear of active video vertical bars (>= hs + 2*porch) and line-1 aliases.
            comb_pad_l = max(
                hs_eff,
                min(int(0.20 * est_stride), int(round(0.16 * vs_len_s))),
            )
            comb_pad_r = max(
                int(round(1.6 * hs / speed_init)),
                min(
                    int(round((hs + 1.5 * porch) / speed_init)),
                    int(round(0.18 * vs_len_s)),
                    int(0.20 * est_stride),
                ),
            )
            hs_search_lo = max(0, min(field_start_est - int(0.8 * hs_eff), field_start_est - comb_pad_l))
            hs_search_hi = min(len(corr_h) - 1, max(field_start_est + int(2.2 * hs / speed_init), field_start_est + comb_pad_r))
            if hs_search_hi <= hs_search_lo + 4:
                continue
            if sub_per_field_ch >= 4:
                c_lo = max(0, field_start_est - comb_pad_l)
                c_hi = min(len(corr_h) - 1, field_start_est + comb_pad_r)
                best_p0 = hs_search_lo + int(np.argmax(corr_h[hs_search_lo:hs_search_hi]))
                best_comb = -1e18
                n_comb = min(12, sub_per_field_ch)
                for cand in range(c_lo, c_hi + 1):
                    sc_c = 0.0
                    for m_i in range(0, n_comb, 2):
                        idx_c = int(round(cand + m_i * est_stride))
                        if idx_c >= len(corr_h):
                            break
                        sc_c += float(corr_h[idx_c])
                    if sc_c > best_comb:
                        best_comb = sc_c
                        best_p0 = cand
                p0_idx = best_p0
            else:
                p0_idx = hs_search_lo + int(np.argmax(corr_h[hs_search_lo:hs_search_hi]))
            tracked: List[float] = [
                hsync_phase_refine(rx, corr_h, p0_idx, np_mod=np)
                if use_tier2
                else cls._parabolic_peak(corr_h, p0_idx)
            ]

            h_peak_ref = max(float(corr_h[p0_idx]), float(np.percentile(corr_h[hs_search_lo : min(len(corr_h), hs_search_lo + int(sub_per_field_ch * est_stride))], 92)))
            # Cap per-line H-Sync half-window <= 0.65*hs_eff so worn decks cannot jump onto br->wr edge
            half_win = max(3, min(int(hs_win_frac * est_stride), max(4, int(round(0.65 * hs_eff)))))
            nom_stride = nom_line / speed_init
            step_lo_frac = 0.90 if hs < 2 * porch else 0.80
            step_hi_frac = 1.12 if hs < 2 * porch else 1.25
            for _k in range(1, sub_per_field_ch + 1):
                pred = tracked[-1] + est_stride
                lo = max(0, int(round(pred)) - half_win)
                hi = min(len(corr_h) - 1, int(round(pred)) + half_win + 1)
                if hi > lo:
                    bl = lo + int(np.argmax(corr_h[lo:hi]))
                    if corr_h[bl] >= 0.22 * max(h_peak_ref, 0.5):
                        pk = (
                            hsync_phase_refine(rx, corr_h, bl, np_mod=np)
                            if use_tier2
                            else cls._parabolic_peak(corr_h, bl)
                        )
                        step_d = pk - tracked[-1]
                        if step_lo_frac * nom_stride <= step_d <= step_hi_frac * nom_stride:
                            est_stride = 0.78 * est_stride + 0.22 * step_d
                        tracked.append(pk)
                    else:
                        tracked.append(pred)
                else:
                    tracked.append(pred)
            if use_tier2 and len(tracked) >= 7:
                tracked = detrended_phase_smooth(tracked, np_mod=np)

            all_field_rows = list(range(fi, H, interlace))
            rows_ch = all_field_rows if channels == 1 else all_field_rows[ch_idx::channels]
            n_r = len(rows_ch)
            Y_out = np.zeros((n_r, W), dtype=np.float64)
            C_out = np.full((n_r, W), 0.5, dtype=np.float64)
            valid_row = np.ones(n_r, dtype=bool)
            valid_tile = np.ones((n_r, n_tiles), dtype=bool)

            for r_local in range(n_r):
                r_abs = rows_ch[r_local]
                for ti in range(n_tiles):
                    sub_i = r_local * n_tiles + ti
                    c_pal_neg = pal_alt and pal_chroma_same_as_luma(r_abs, ti, sub_i)
                    if sub_i + 1 >= len(tracked):
                        valid_tile[r_local, ti] = False
                        continue
                    c0, c1 = tracked[sub_i], tracked[sub_i + 1]
                    stride_nom = nom_line / max(0.45, min(2.35, speed_init))
                    stride = max(max(8.0, stride_nom * 0.78), min(stride_nom * 1.25, c1 - c0))
                    s_rate = nom_line / stride
                    speed_ratios.append(s_rate)
                    line_start = c0 - (hs / 2.0) / s_rate
                    if line_start < 0 or line_start + stride >= len(rx) - 1:
                        valid_tile[r_local, ti] = False
                        continue
                    sample_idx = line_start + np.arange(nom_line, dtype=np.float64) / s_rate
                    l_tbc = (
                        cubic_interp_1d_numpy(rx, sample_idx)
                        if use_tier2
                        else np.interp(sample_idx, rx_idx_grid, rx)
                    )

                    i_b0, i_b1 = hs + 1, hs + porch - 1
                    i_w0, i_w1 = hs + porch + 1, hs + 2 * porch - 1
                    v_blk = float(np.median(l_tbc[i_b0:i_b1]))
                    v_wht = float(np.median(l_tbc[i_w0:i_w1]))
                    span = v_wht - v_blk
                    act_slice = l_tbc[hs + 2 * porch :]
                    act_rms = float(np.sqrt(np.mean(act_slice * act_slice)))

                    med_span = float(np.median(span_hist[-48:])) if len(span_hist) >= 6 else abs(span)
                    is_dropout = abs(span) < doc_ratio * max(med_span, 0.14)
                    if is_dropout:
                        valid_tile[r_local, ti] = False
                        continue

                    span_hist.append(abs(span))
                    rms_hist.append(act_rms)
                    if span_blend > 0.0 and len(span_hist) >= 6:
                        signed_med = med_span if span >= 0.0 else -med_span
                        span_eff = (1.0 - span_blend) * span + span_blend * signed_med
                    else:
                        span_eff = span

                    x0, x1 = ti * tw, (ti + 1) * tw
                    y_act = l_tbc[hs + 2 * porch : hs + 2 * porch + act_y]
                    y_s = np.clip((y_act - v_blk) / span_eff, 0.0, 1.0)
                    if spp_y == 3:
                        y_m = y_s[: tw * 3].reshape((tw, 3))
                        y_px = 0.25 * y_m[:, 0] + 0.50 * y_m[:, 1] + 0.25 * y_m[:, 2]
                        if tw >= 4:
                            y_px[0] = 0.25 * y_m[0, 2] + 0.75 * y_px[1]
                            y_px[-1] = 0.35 * y_m[-1, 0] + 0.65 * y_px[-2]
                        Y_out[r_local, x0:x1] = y_px
                    elif spp_y > 3:
                        y_m = y_s[: tw * spp_y].reshape((tw, spp_y))
                        y_px = y_m[:, 1:-1].mean(axis=1)
                        if tw >= 4:
                            y_px[0] = 0.25 * y_m[0, -1] + 0.75 * y_px[1]
                            y_px[-1] = 0.35 * y_m[-1, 0] + 0.65 * y_px[-2]
                        Y_out[r_local, x0:x1] = y_px
                    else:
                        yc = (np.arange(tw) * spp_y + spp_y // 2).astype(int)
                        y_px = y_s[yc].copy()
                        if spp_y == 1 and tw >= 4:
                            y_px[0] = 0.50 * y_px[0] + 0.50 * y_px[1]
                            y_px[-1] = 0.50 * y_px[-1] + 0.50 * y_px[-2]
                        Y_out[r_local, x0:x1] = y_px

                    if color and act_c > 0:
                        c_act = l_tbc[hs + 2 * porch + act_y : nom_line]
                        # Opposite polarity on chroma normally; PAL-180 flips polarity on odd component pairs
                        if c_pal_neg:
                            c_s = np.clip((c_act - v_blk) / span_eff, 0.0, 1.0)
                        else:
                            c_s = np.clip((v_wht - c_act) / span_eff, 0.0, 1.0)
                        if spp_c == 3:
                            c_m = c_s[: cw * 3].reshape((cw, 3))
                            c_px = 0.25 * c_m[:, 0] + 0.50 * c_m[:, 1] + 0.25 * c_m[:, 2]
                            if cw >= 4:
                                c_px[0] = 0.25 * c_m[0, 2] + 0.75 * c_px[1]
                                c_px[-1] = 0.25 * c_m[-1, 0] + 0.75 * c_px[-2]
                        elif spp_c > 3:
                            c_m = c_s[: cw * spp_c].reshape((cw, spp_c))
                            c_px = c_m[:, 1:-1].mean(axis=1)
                            if cw >= 4:
                                c_px[0] = 0.25 * c_m[0, -1] + 0.75 * c_px[1]
                                c_px[-1] = 0.25 * c_m[-1, 0] + 0.75 * c_px[-2]
                        else:
                            if spp_c == 2 and len(c_s) >= cw * 2:
                                c_px = 0.5 * (c_s[: cw * 2 : 2] + c_s[1 : cw * 2 : 2])
                            else:
                                cc = (np.arange(cw) * spp_c + spp_c // 2).astype(int)
                                c_px = c_s[cc].copy()
                            if cw >= 6:
                                # Protect tile seam & 3-sample H-Sync Butterworth ringing on right edge
                                c_px[0] = c_px[1]
                                c_px[-2] = c_px[-3]
                                c_px[-1] = c_px[-3]
                            elif cw >= 4:
                                c_px[0] = c_px[1]
                                c_px[-1] = c_px[-2]
                        c_full = np.interp(np.linspace(0.0, cw - 1, tw), np.arange(cw), c_px)
                        C_out[r_local, x0:x1] = c_full

            # Mark whole row valid only if tiles decoded (spatial DOC inside field handles remaining tiles)
            valid_ratio = float(np.mean(valid_tile))
            med_h = float(np.median(h_peak_hist[-24:])) if len(h_peak_hist) >= 3 else 0.0
            is_dead = (valid_ratio < 0.25) or (med_h > 0.5 and h_peak_ref < 0.15 * med_h and valid_ratio < 0.45)
            if not is_dead:
                h_peak_hist.append(h_peak_ref)
                bad_streak = 0
            else:
                bad_streak += 1

            if f_seq == len(vs_centers) - 1 and is_dead:
                continue
            if bad_streak >= 3 and len(records) >= 2:
                break

            field_drops = int(valid_tile.size - np.count_nonzero(valid_tile))
            local_dropouts += field_drops
            for r_local in range(n_r):
                if not np.all(valid_tile[r_local]):
                    valid_row[r_local] = bool(np.any(valid_tile[r_local]))

            records.append((fi, rows_ch, Y_out, C_out, valid_tile))
            field_quality.append((is_fw, is_dead))
            f_spd = float(np.mean(speed_ratios[-max(1, n_r * n_tiles):])) if speed_ratios else speed_init
            f_spd_safe = max(0.45, min(2.35, f_spd))
            if field_bounds_out is not None:
                f_start = max(0, int(vs_c) - (vs_len_s // 2))
                f_end = int(f_start + round(field_slot_span / f_spd_safe))
                field_bounds_out.append((f_start, f_end))
            if vbi_chunks_out is not None and hdr_obj.is_vbi_audio and vbi_samps > 0 and tracked:
                vbi_start = tracked[-1] + (hs / 2.0) / f_spd_safe
                s_idx = vbi_start + np.arange(vbi_samps, dtype=np.float64) / f_spd_safe
                v_seg = np.interp(np.clip(s_idx, 0.0, float(max(0, len(rx) - 1))), rx_idx_grid, rx)
                vbi_chunks_out.append(v_seg.tolist())
            elif vbi_data_out is not None and ch_idx == 0 and hdr_obj.has_vbi_data and vbi_data_samps > 0 and tracked:
                vbi_start = tracked[-1] + (hs / 2.0) / f_spd_safe
                s_idx = np.clip(vbi_start + np.arange(vbi_data_samps, dtype=np.float64) / f_spd_safe, 0.0, float(max(0, len(rx) - 1)))
                v_seg = cubic_interp_1d_numpy(rx, s_idx) if use_tier2 else np.interp(s_idx, rx_idx_grid, rx)
                vbi_data_out.append(
                    demodulate_vbi_dpsk_packet(
                        v_seg.tolist(),
                        VBI_DATA_PAYLOAD_BYTES,
                        mode=hdr_obj.vbi_mod_mode,
                        sr=sr,
                        speed_hint=1.0,
                    )
                )

        while len(records) > 1 and field_quality and field_quality[-1][1]:
            records.pop()
            field_quality.pop()
            if field_bounds_out is not None and len(field_bounds_out) > len(records):
                field_bounds_out.pop()
            if vbi_chunks_out is not None and len(vbi_chunks_out) > len(records):
                vbi_chunks_out.pop()
            if vbi_data_out is not None and ch_idx == 0 and len(vbi_data_out) > len(records):
                vbi_data_out.pop()

        avg_spd = float(np.mean(speed_ratios)) if speed_ratios else speed_init
        return records, local_dropouts, avg_spd

    @staticmethod
    def _write_rgb_mp4(
        ffmpeg: str,
        raw_video: bytes,
        width: int,
        height: int,
        fps: float,
        crf: int,
        output_mp4_path: str,
        audio_wav_path: Optional[str] = None,
    ) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(output_mp4_path)), exist_ok=True)
        if audio_wav_path and os.path.isfile(audio_wav_path):
            out_cmd = [
                ffmpeg, "-y", "-v", "error",
                "-f", "rawvideo", "-pix_fmt", "rgb24",
                "-s", f"{width}x{height}",
                "-r", f"{fps:.3f}",
                "-i", "-",
                "-i", audio_wav_path,
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-preset", "fast", "-crf", str(int(crf)),
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                "-shortest",
                "-movflags", "+faststart",
                output_mp4_path,
            ]
        else:
            out_cmd = [
                ffmpeg, "-y", "-v", "error",
                "-f", "rawvideo", "-pix_fmt", "rgb24",
                "-s", f"{width}x{height}",
                "-r", f"{fps:.3f}",
                "-i", "-",
                "-c:v", "libx264", "-preset", "fast", "-crf", str(int(crf)),
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                output_mp4_path,
            ]
        enc = subprocess.run(out_cmd, input=raw_video, capture_output=True, timeout=60)
        if enc.returncode != 0 or not os.path.isfile(output_mp4_path):
            raise RuntimeError(f"ffmpeg failed writing decoded NBSC MP4: {enc.stderr.decode(errors='replace')}")

    @classmethod
    def _apply_demuffle_eq(cls, sig: Any, sr: int) -> Any:
        """Apply gentle 160 Hz hum-cut + high-shelf lift for muffled/warm cassette decks."""
        np, sp_signal, _ = cls._ensure_deps()
        arr = np.asarray(sig, dtype=np.float64)
        if len(arr) < 32:
            return arr
        sos_hp = sp_signal.butter(2, 160.0, btype="highpass", fs=sr, output="sos")
        x_hp = sp_signal.sosfiltfilt(sos_hp, arr)
        sos_hs = sp_signal.butter(1, 2200.0, btype="highpass", fs=sr, output="sos")
        y_eq = x_hp + 1.2 * sp_signal.sosfiltfilt(sos_hs, x_hp)
        pk = float(np.max(np.abs(y_eq)))
        return (y_eq * (0.90 / pk)) if pk > 0.92 else y_eq

    @classmethod
    def decode_nbsc_wav_to_mp4(
        cls,
        wav_path: str,
        output_mp4_path: str,
        compensation: Optional[Any] = None,
        tbc_tier: str = "tier2_frac_phase",
        demuffle_eq: bool = False,
    ) -> Dict[str, Any]:
        """
        Demodulate an NBSC v2 (or legacy NBSC v1) WAV back into a playable MP4.
        Auto-detects framing from the Hamming(7,4)+CRC-16 leader or mid-tape VITC,
        and falls back cleanly to pure-stdlib decoding when NumPy/SciPy are absent.
        """
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg is required to write decoded NBSC video.")

        try:
            np, sp_signal, _ = cls._ensure_deps()
        except ImportError:
            from Reely_Core.NBSC_Plus.nbsc_live import NBSCStreamDecoder
            hdr, frames_rgb, stats = NBSCStreamDecoder.decode_wav_to_rgb_frames(
                wav_path, compensation=compensation
            )
            disp_w = hdr.display_width
            disp_h = hdr.display_height
            out_w = disp_w if disp_w % 2 == 0 else disp_w - 1
            out_h = disp_h if disp_h % 2 == 0 else disp_h - 1
            if (out_w, out_h) != (disp_w, disp_h):
                row_stride = disp_w * 3
                out_stride = out_w * 3
                raw_video = b"".join(
                    b"".join(fr[r * row_stride : r * row_stride + out_stride] for r in range(out_h))
                    for fr in frames_rgb
                )
            else:
                raw_video = b"".join(frames_rgb)
            aud_pcm = stats.get("audio_pcm_48k", b"")
            tmp_aud = None
            try:
                if aud_pcm:
                    fd, tmp_aud = tempfile.mkstemp(prefix="nbsc_dec_aud_", suffix=".wav")
                    os.close(fd)
                    with wave.open(tmp_aud, "wb") as awf:
                        awf.setnchannels(1)
                        awf.setsampwidth(2)
                        awf.setframerate(cls.SAMPLE_RATE)
                        awf.writeframes(aud_pcm)
                cls._write_rgb_mp4(ffmpeg, raw_video, out_w, out_h, hdr.fps, 16, output_mp4_path, audio_wav_path=tmp_aud)
            finally:
                if tmp_aud and os.path.isfile(tmp_aud):
                    try:
                        os.remove(tmp_aud)
                    except OSError:
                        pass
            return {
                "ok": True,
                "version": 2,
                "mp4_path": output_mp4_path,
                "preset": "nbsc_v2",
                "preset_label": f"NBSC v2 ({out_w}x{out_h} @ {hdr.fps:g} FPS, {hdr.interlace}:1 Int)",
                "width": out_w,
                "height": out_h,
                "fps": hdr.fps,
                "color": hdr.color,
                "interlace": hdr.interlace,
                "channels": hdr.channels,
                "aspect_flag": hdr.aspect_flag,
                "aspect_label": hdr.aspect_label,
                "auto_rotated_upright": hdr.is_rotated_vertical,
                "has_audio": bool(aud_pcm),
                "audio_label": hdr.audio_label,
                "tbc_tier": "tier2_frac_phase",
                "pal_chroma_alt": hdr.pal_chroma_alt,
                "vbi_mod_mode": hdr.vbi_mod_mode,
                "vbi_mod_label": hdr.vbi_mod_label,
                "vbi_data_packets": stats.get("vbi_data_packets", []),
                "vbi_crc_pass_pct": float(stats.get("vbi_crc_pass_pct", 0.0)),
                "frames_decoded": len(frames_rgb),
                "dropouts_concealed": int(stats.get("dropouts_concealed", 0)),
                "avg_speed_ratio": float(stats.get("avg_speed_ratio", 1.0)),
                "vitc_recovered": bool(stats.get("vitc_recovered", False)),
                "calibrated": bool(compensation and getattr(compensation, "active", False)),
            }

        with wave.open(wav_path, "rb") as wf:
            n_ch_wav = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if sw != 2 or not raw:
            raise RuntimeError("Invalid PCM16 WAV input for NBSC decoder.")

        samples = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
        if n_ch_wav == 1:
            ch_list = [samples]
        else:
            reshaped = samples.reshape((-1, n_ch_wav))
            ch_list = [reshaped[:, i] for i in range(n_ch_wav)]

        if sr != cls.SAMPLE_RATE:
            _, sp_signal, _ = cls._ensure_deps()
            new_len = max(1, int(round(len(ch_list[0]) * cls.SAMPLE_RATE / float(sr))))
            ch_list = [sp_signal.resample(c, new_len) for c in ch_list]
            sr = cls.SAMPLE_RATE

        comp_active = bool(compensation is not None and getattr(compensation, "active", False))
        comp_speed_hint = float(getattr(compensation, "speed_ratio", 1.0) or 1.0) if comp_active else 1.0
        ch_work_list = list(ch_list)
        if comp_active:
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
                ch_work_list = [
                    apply_eq_curve_numpy(c, sr, de_pts, hpf_hz=hpf_cut)
                    for c in ch_work_list
                ]
        if demuffle_eq:
            ch_work_list = [cls._apply_demuffle_eq(c, sr) for c in ch_work_list]

        # 1. Measure pilot speed on channel 0 & decode Hamming-FEC leader/VITC packet
        ch0_work = ch_work_list[0]
        speed_0, pilot_end = cls._detect_opening_pilot_speed(ch0_work, sr, speed_hint=comp_speed_hint)
        if pilot_end == 0 and comp_active:
            speed_0 = comp_speed_hint
        if pilot_end > 0:
            fsk_lo = max(0, pilot_end - int(0.6 * sr))
            fsk_hi = min(len(ch0_work), pilot_end + int(6.5 * sr))
            meta, pkt_rel, speed_ref = cls._decode_fsk_packets(
                ch0_work[fsk_lo:fsk_hi], cls.SAMPLE_RATE if sr == cls.SAMPLE_RATE else sr, cls.LEADER_BAUD, speed_hint=speed_0
            )
            pkt_end = (fsk_lo + pkt_rel) if meta is not None else 0
        else:
            meta, pkt_end, speed_ref = cls._decode_fsk_packets(
                ch0_work, sr, cls.LEADER_BAUD, speed_hint=speed_0, max_scan_samples=min(len(ch0_work), int(8.5 * sr))
            )
        vitc_recovered = False
        if meta is None:
            meta, pkt_end, speed_ref = cls._decode_fsk_packets(
                ch0_work, sr, cls.VITC_BAUD, speed_hint=speed_0, max_scan_samples=None
            )
            if meta is None:
                meta, pkt_end, speed_ref = cls._decode_fsk_packets(
                    ch0_work, sr, cls.LEADER_BAUD, speed_hint=speed_0, max_scan_samples=None
                )
            if meta is not None:
                vitc_recovered = True

        if meta is None:
            mono_v1 = ch_list[0] if len(ch_list) == 1 else np.mean(ch_list, axis=0)
            return cls._decode_legacy_v1_nbsc(mono_v1, sr, output_mp4_path)

        vitc_recovered = vitc_recovered or (pilot_end == 0)
        W = int(meta["width"])
        H = int(meta["height"])
        fps = float(meta["fps"])
        color = bool(meta["color"])
        interlace = int(meta["interlace"])
        channels = min(int(meta["channels"]), len(ch_list))

        hdr_obj = NBSCStreamHeader.from_dict(meta)
        geom_obj = hdr_obj.derived_geometry(sr)

        # Decode fields independently for each channel (immune to L/R azimuth skew)
        per_ch_records = []
        per_ch_vbi: List[List[Any]] = [[] for _ in range(channels)]
        vbi_data_res: List[Tuple[Optional[bytes], bool, float]] = []
        ch0_bounds: List[Tuple[int, int]] = []
        total_dropouts = 0
        speed_ests = []
        for ch_i in range(channels):
            ch_sig = ch_work_list[ch_i]
            if ch_i == 0:
                sp_c, st_c = speed_ref, max(pilot_end, pkt_end)
            else:
                sp_c0, pil_e_c = cls._detect_opening_pilot_speed(ch_sig, sr, speed_hint=comp_speed_hint)
                if pil_e_c == 0 and compensation is not None and getattr(compensation, "active", False):
                    sp_c0 = float(getattr(compensation, "speed_ratio", 1.0) or 1.0)
                if pil_e_c > 0:
                    c_lo = max(0, pil_e_c - int(0.6 * sr))
                    c_hi = min(len(ch_sig), pil_e_c + int(6.5 * sr))
                    _m_c, pkt_e_rel, sp_c = cls._decode_fsk_packets(
                        ch_sig[c_lo:c_hi], sr, cls.LEADER_BAUD, speed_hint=sp_c0
                    )
                    pkt_e_c = (c_lo + pkt_e_rel) if _m_c is not None else 0
                else:
                    _m_c, pkt_e_c, sp_c = cls._decode_fsk_packets(
                        ch_sig, sr, cls.LEADER_BAUD, speed_hint=sp_c0, max_scan_samples=min(len(ch_sig), int(8.5 * sr))
                    )
                st_c = max(pil_e_c, pkt_e_c, pkt_end)
            recs, drops_c, spd_c = cls._decode_channel_fields(
                ch_sig,
                sr,
                meta,
                sp_c,
                st_c,
                ch_i,
                prefer_field0=(not vitc_recovered),
                compensation=compensation,
                vbi_chunks_out=per_ch_vbi[ch_i] if hdr_obj.is_vbi_audio else None,
                field_bounds_out=ch0_bounds if (ch_i == 0 and hdr_obj.is_split_audio) else None,
                tbc_tier=tbc_tier,
                vbi_data_out=vbi_data_res if (ch_i == 0 and hdr_obj.has_vbi_data) else None,
            )
            per_ch_records.append(recs)
            total_dropouts += drops_c
            speed_ests.append(spd_c)

        if not per_ch_records or not per_ch_records[0]:
            raise RuntimeError("NBSC v2 header decoded, but no active video fields were recovered.")

        # Reconstruct full frames via shared `NBSCFrameCompositor`
        n_fields = min(len(recs) for recs in per_ch_records)
        compositor = NBSCFrameCompositor(hdr_obj, use_numpy=True)
        decoded_rgb_frames: List[Any] = [
            compositor.push_field_u8([per_ch_records[ch_i][f_k] for ch_i in range(channels)])
            for f_k in range(n_fields)
        ]

        if hdr_obj.is_rotated_vertical:
            decoded_rgb_frames = [np.ascontiguousarray(np.rot90(fr, k=1)) for fr in decoded_rgb_frames]
            W, H = H, W

        out_w = W if W % 2 == 0 else W - 1
        out_h = H if H % 2 == 0 else H - 1
        if (out_w, out_h) != (W, H):
            decoded_rgb_frames = [fr[:out_h, :out_w] for fr in decoded_rgb_frames]
        raw_video = b"".join(fr.tobytes() for fr in decoded_rgb_frames)

        audio_pcm_bytes = b""
        target_aud_samples = max(1, int(round((float(len(decoded_rgb_frames)) / max(0.25, fps)) * float(sr))))
        if hdr_obj.is_split_audio and len(ch_list) >= 2:
            avg_spd_val = float(np.mean(speed_ests)) if speed_ests else speed_ref
            if ch0_bounds:
                a0 = max(0, int(ch0_bounds[0][0]))
                last_bi = min(len(ch0_bounds) - 1, len(decoded_rgb_frames) - 1)
                a1 = min(len(ch_list[1]), int(ch0_bounds[last_bi][1]))
            else:
                a0 = max(0, max(pilot_end, pkt_end))
                a1 = min(len(ch_list[1]), a0 + int(round(target_aud_samples / max(0.80, avg_spd_val))))
            if a1 > a0 + 32:
                seg_r = np.asarray(ch_list[1][a0:a1], dtype=np.float64)
                sos_hp = sp_signal.butter(2, 35.0, btype="highpass", fs=sr, output="sos")
                seg_r = sp_signal.sosfiltfilt(sos_hp, seg_r)
                pk_r = float(np.max(np.abs(seg_r))) + 1e-9
                gain_r = min(3.2, 0.82 / pk_r)
                audio_pcm_bytes = float_samples_to_pcm16_48k_bytes(
                    seg_r.tolist(), sr, target_aud_samples, gain=gain_r
                )
        elif hdr_obj.is_vbi_audio and per_ch_vbi and per_ch_vbi[0]:
            n_vbi = min(n_fields, min(len(v) for v in per_ch_vbi))
            dec_vbi: List[float] = []
            prev_tail = 0.0
            blk_sz = max(16, int(geom_obj.vbi_audio_block_samples))
            for f_k in range(n_vbi):
                v_waves = [per_ch_vbi[ch_i][f_k] for ch_i in range(channels)]
                blk_f, _crc_ok = decode_vbi_audio_field_waves(
                    v_waves, hdr_obj.audio_code, blk_sz, prev_tail=prev_tail
                )
                dec_vbi.extend(blk_f)
                prev_tail = float(blk_f[-1]) if blk_f else 0.0
            if dec_vbi:
                audio_pcm_bytes = float_samples_to_pcm16_48k_bytes(
                    dec_vbi, hdr_obj.vbi_audio_sr_hz, target_aud_samples, gain=1.0
                )

        tmp_aud_wav = None
        try:
            if audio_pcm_bytes:
                fd, tmp_aud_wav = tempfile.mkstemp(prefix="nbsc_mp4_aud_", suffix=".wav")
                os.close(fd)
                with wave.open(tmp_aud_wav, "wb") as awf:
                    awf.setnchannels(1)
                    awf.setsampwidth(2)
                    awf.setframerate(sr)
                    awf.writeframes(audio_pcm_bytes)
            cls._write_rgb_mp4(ffmpeg, raw_video, out_w, out_h, fps, 16, output_mp4_path, audio_wav_path=tmp_aud_wav)
        finally:
            if tmp_aud_wav and os.path.isfile(tmp_aud_wav):
                try:
                    os.remove(tmp_aud_wav)
                except OSError:
                    pass

        vbi_ok_pkts = [p for p, ok, _ in vbi_data_res if ok and p is not None]
        vbi_crc_pct = (
            round(100.0 * float(sum(1 for _p, ok, _ph in vbi_data_res if ok)) / float(len(vbi_data_res)), 1)
            if vbi_data_res
            else 0.0
        )
        return {
            "ok": True,
            "version": 2,
            "mp4_path": output_mp4_path,
            "preset": "nbsc_v2",
            "preset_label": f"NBSC v2 ({out_w}x{out_h} @ {fps:g} FPS, {interlace}:1 Int)",
            "width": out_w,
            "height": out_h,
            "fps": fps,
            "color": color,
            "interlace": interlace,
            "channels": channels,
            "aspect_flag": hdr_obj.aspect_flag,
            "aspect_label": hdr_obj.aspect_label,
            "auto_rotated_upright": hdr_obj.is_rotated_vertical,
            "has_audio": bool(audio_pcm_bytes),
            "audio_label": hdr_obj.audio_label,
            "tbc_tier": tbc_tier,
            "pal_chroma_alt": hdr_obj.pal_chroma_alt,
            "vbi_mod_mode": hdr_obj.vbi_mod_mode,
            "vbi_mod_label": hdr_obj.vbi_mod_label,
            "vbi_data_packets": vbi_ok_pkts,
            "vbi_crc_pass_pct": vbi_crc_pct,
            "frames_decoded": len(decoded_rgb_frames),
            "dropouts_concealed": total_dropouts,
            "avg_speed_ratio": round(float(np.mean(speed_ests)) if speed_ests else 1.0, 4),
            "vitc_recovered": vitc_recovered,
            "calibrated": bool(compensation and getattr(compensation, "active", False)),
        }

    # -----------------------------------------------------------------
    # Legacy NBSC v1 FM + QAM Decoder (Backward Compatibility)
    # -----------------------------------------------------------------

    @classmethod
    def _decode_legacy_v1_nbsc(
        cls,
        samples: Any,
        sr: int,
        output_mp4_path: str,
    ) -> Dict[str, Any]:
        np, sp_signal, _ = cls._ensure_deps()
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg is required to write decoded NBSC video.")

        v1_dims = {
            "r10_fast": (64, 48, 2.0, 2000.0),
            "r10_standard": (96, 72, 2.0, 2200.0),
            "r10_hifi": (128, 96, 1.5, 2500.0),
        }
        p_key = "r10_standard"
        is_color = True
        head_s = samples[: min(len(samples), int(1.6 * sr))]
        if len(head_s) > int(0.45 * sr):
            win = int(0.08 * sr)
            step = int(0.02 * sr)
            best_tag_e = 0.0
            for pos in range(0, len(head_s) - win, step):
                seg = head_s[pos : pos + win]
                tot = float(np.sum(seg * seg)) * len(seg) * 0.5 + 1e-9
                for pk, (_w, _h, _fps, thz) in v1_dims.items():
                    e_tag = cls._goertzel(seg, sr, thz)
                    if e_tag > 0.35 * tot and e_tag > best_tag_e:
                        best_tag_e = e_tag
                        p_key = pk
            col_e18 = 0.0
            col_e13 = 0.0
            for pos in range(int(0.20 * sr), max(int(0.22 * sr), len(head_s) - win), step):
                seg = head_s[pos : pos + win]
                col_e18 = max(col_e18, cls._goertzel(seg, sr, 1800.0))
                col_e13 = max(col_e13, cls._goertzel(seg, sr, 1300.0))
            if col_e13 > 2.2 * max(col_e18, 1e-9):
                is_color = False

        width, height, fps, _ = v1_dims[p_key]
        spp = 3
        active_samples = width * spp
        line_stride = cls.HSYNC_SAMPLES + cls.BURST_SAMPLES + active_samples

        t_all = np.arange(len(samples), dtype=np.float64) / float(sr)
        mix_vs = samples * np.exp(-1j * 2.0 * math.pi * cls.VSYNC_HZ * t_all)
        kern_vs = np.ones(cls.VSYNC_SAMPLES, dtype=np.float64) / float(cls.VSYNC_SAMPLES)
        env_vs = np.abs(np.convolve(mix_vs, kern_vs, mode="same"))
        rms_vs = np.sqrt(np.maximum(1e-9, np.convolve(samples * samples, kern_vs, mode="same")))
        vs_score = env_vs / rms_vs

        min_frame_gap = int(0.65 * height * line_stride)
        vsync_peaks: List[int] = []
        idx = cls.VSYNC_SAMPLES // 2
        n_samp = len(samples)
        while idx < n_samp - cls.VSYNC_SAMPLES // 2:
            if vs_score[idx] > 0.42:
                search_end = min(n_samp - 1, idx + cls.VSYNC_SAMPLES)
                best_i = idx + int(np.argmax(vs_score[idx:search_end]))
                vsync_peaks.append(best_i)
                idx = best_i + min_frame_gap
            else:
                idx += 32

        sos_lum = sp_signal.butter(4, [1600.0, 7000.0], btype="bandpass", fs=sr, output="sos")
        lum_sig = sp_signal.sosfiltfilt(sos_lum, samples)
        analytic_lum = sp_signal.hilbert(lum_sig)
        phase_lum = np.unwrap(np.angle(analytic_lum))
        inst_freq = np.empty(len(samples), dtype=np.float64)
        inst_freq[:-1] = np.diff(phase_lum) * (sr / (2.0 * math.pi))
        inst_freq[-1] = inst_freq[-2] if len(inst_freq) > 1 else cls.LUMA_F0_HZ

        sos_chr = sp_signal.butter(4, [7400.0, 11000.0], btype="bandpass", fs=sr, output="sos")
        chr_sig = sp_signal.sosfiltfilt(sos_chr, samples)
        chr_mix = 2.0 * chr_sig * np.exp(-1j * 2.0 * math.pi * cls.CHROMA_HZ * t_all)
        sos_iq_lp = sp_signal.butter(4, 1500.0, btype="lowpass", fs=sr, output="sos")
        chr_iq = sp_signal.sosfiltfilt(sos_iq_lp, chr_mix)

        mix_hs = samples * np.exp(-1j * 2.0 * math.pi * cls.HSYNC_HZ * t_all)
        kern_hs = np.ones(cls.HSYNC_SAMPLES, dtype=np.float64) / float(cls.HSYNC_SAMPLES)
        env_hs = np.abs(np.convolve(mix_hs, kern_hs, mode="same"))

        decoded_rgb_frames: List[Any] = []
        hdr_offset = cls.HSYNC_SAMPLES + cls.BURST_SAMPLES

        for f_idx, vs_center in enumerate(vsync_peaks):
            frame_start = vs_center + (cls.VSYNC_SAMPLES // 2)
            if frame_start + height * line_stride > n_samp + hdr_offset:
                if f_idx < len(vsync_peaks) - 1:
                    continue
                if frame_start + (height // 2) * line_stride > n_samp:
                    continue

            rgb_frame = np.zeros((height, width, 3), dtype=np.uint8)
            for row in range(height):
                est_line = frame_start + row * line_stride
                hs_center_est = est_line + (cls.HSYNC_SAMPLES // 2)
                w_lo = max(0, hs_center_est - 12)
                w_hi = min(n_samp - 1, hs_center_est + 13)
                if w_hi > w_lo:
                    best_hs = w_lo + int(np.argmax(env_hs[w_lo:w_hi]))
                    line_start = best_hs - (cls.HSYNC_SAMPLES // 2)
                else:
                    line_start = est_line

                burst_s = line_start + cls.HSYNC_SAMPLES + 8
                burst_e = line_start + hdr_offset - 8
                act_s = line_start + hdr_offset
                act_e = act_s + active_samples
                if act_e > n_samp or act_s < 0:
                    continue

                f_slice = inst_freq[act_s:act_e]
                y_raw = np.clip((f_slice - cls.LUMA_F0_HZ) / cls.LUMA_DF_HZ, 0.0, 1.0)
                y_px = y_raw.reshape((width, spp))[:, 1:-1].mean(axis=1)

                if is_color and burst_e > burst_s:
                    ref_vec = complex(np.mean(chr_iq[burst_s:burst_e]))
                    ref_mag = abs(ref_vec)
                    if ref_mag > 0.02:
                        iq_line = chr_iq[act_s:act_e] * (np.conj(ref_vec) / ref_mag) * (cls.BURST_AMP / max(ref_mag, 1e-4))
                        iq_scaled = iq_line / cls.CHROMA_AMP
                        I_px = np.real(iq_scaled).reshape((width, spp))[:, 1:-1].mean(axis=1)
                        Q_px = (-np.imag(iq_scaled)).reshape((width, spp))[:, 1:-1].mean(axis=1)
                    else:
                        I_px = np.zeros(width, dtype=np.float64)
                        Q_px = np.zeros(width, dtype=np.float64)
                else:
                    I_px = np.zeros(width, dtype=np.float64)
                    Q_px = np.zeros(width, dtype=np.float64)

                R_row = np.clip(y_px + 0.956 * I_px + 0.621 * Q_px, 0.0, 1.0)
                G_row = np.clip(y_px - 0.272 * I_px - 0.647 * Q_px, 0.0, 1.0)
                B_row = np.clip(y_px - 1.106 * I_px + 1.703 * Q_px, 0.0, 1.0)
                rgb_frame[row, :, 0] = np.round(R_row * 255.0).astype(np.uint8)
                rgb_frame[row, :, 1] = np.round(G_row * 255.0).astype(np.uint8)
                rgb_frame[row, :, 2] = np.round(B_row * 255.0).astype(np.uint8)

            decoded_rgb_frames.append(rgb_frame)

        if not decoded_rgb_frames:
            raise RuntimeError("No NBSC v1 V-Sync frames could be locked inside WAV.")

        raw_video = b"".join(fr.tobytes() for fr in decoded_rgb_frames)
        cls._write_rgb_mp4(ffmpeg, raw_video, width, height, fps, 18, output_mp4_path)

        return {
            "ok": True,
            "version": 1,
            "mp4_path": output_mp4_path,
            "preset": p_key,
            "preset_label": f"Legacy NBSC v1 ({width}x{height})",
            "width": width,
            "height": height,
            "fps": fps,
            "color": bool(is_color),
            "interlace": 1,
            "channels": 1,
            "frames_decoded": len(decoded_rgb_frames),
            "dropouts_concealed": 0,
            "avg_speed_ratio": 1.0,
            "vitc_recovered": False,
        }


_LAZY_LIVE_EXPORTS = (
    "NBSCLiveSession",
    "NBSCPlaybackBuffer",
    "NBSCStreamDecoder",
    "NBSCStreamVerifier",
    "NBSCWavLiveFeeder",
)


def __getattr__(name: str) -> Any:
    if name in _LAZY_LIVE_EXPORTS:
        import Reely_Core.NBSC_Plus.nbsc_live as _nl
        val = getattr(_nl, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
