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
from collections import deque
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from Reely_Core.NBSC_Plus.nbsc_movie import (
    NBSCMovieAnalyzer,
    NBSCMovieConfig,
    encode_movie_preframe_wave,
    resolve_movie_resolution,
)
from Reely_Core.NBSC_Plus.nbsc_protocol import (
    ASPECT_9_16_ROTATED,
    AUDIO_CODE_MOVIE_FDM,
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
    MOVIE_AUDIO_CODE_META,
    MOVIE_AUDIO_DEFAULT,
    MOVIE_AUDIO_KEY_TO_CODE,
    MOVIE_PREFRAME_SAMPLES,
    NBSC_PRESETS_DICT,
    NBSCFrameCompositor,
    NBSCLiveTelemetry,
    NBSCPreset,
    NBSCStreamHeader,
    NBSCVideoFrame,
    NBSCVisionDecoderTracker,
    NBSCVisionEncoderTracker,
    NBSCVisionMetadata,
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
    normalize_movie_audio_mode,
    VBI_MOD_META,
    VISION_VBI_SAMPLES,
    VITC_BAUD,
    VS_LEN_TABLE,
    VSYNC_HZ,
    VSYNC_SAMPLES,
    align_freeform_nbsc_dims,
    apply_shadow_floor_toe_numpy,
    clamp_scanline_back_porch,
    classify_aspect_flag,
    crc16_ccitt,
    cubic_interp_1d_numpy,
    decode_fsk_bits_stdlib,
    decode_vbi_audio_field_waves,
    decode_vbi_audio_field_waves_ex,
    decode_vision_vbi_wave,
    demodulate_vbi_dpsk_packet,
    dering_scanline_multitap_numpy,
    dering_scanline_seams_numpy,
    detrended_phase_smooth,
    embed_vision_in_vbi_data_payload,
    encode_vbi_audio_field_waves,
    encode_vision_vbi_wave,
    estimate_intraline_droop_step,
    estimate_porch_step_ring_coeffs,
    estimate_scanline_step_taps,
    extract_vision_from_vbi_data_payload,
    float_samples_to_pcm16_48k_bytes,
    goertzel_power,
    hamming74_decode_7bits,
    hamming74_encode_nibble,
    hsync_phase_refine,
    is_nbsc_wav as _proto_is_nbsc_wav,
    measure_porch_pair_stdlib,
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
        """
        Run `simulate_array` across a PCM16 mono or stereo WAV file.
        Uses bounded chunked simulation on long WAVs (>30s) so multi-minute / 90-minute
        tapes stay strictly O(1) in RAM (<50 MB), while keeping short (<30s) test WAVs
        100% bit-identical to single-array `simulate_array`.
        """
        np, _ = cls._ensure_deps()
        with wave.open(input_wav, "rb") as wf:
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            n_total = wf.getnframes()
            if sw != 2 or n_total <= 0:
                raise RuntimeError(f"Unsupported WAV format for simulation: {input_wav}")

            if n_total <= 30 * sr:
                raw = wf.readframes(n_total)
                arr = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
                if n_ch > 1:
                    arr = arr.reshape((-1, n_ch))
                sim = cls.simulate_array(arr, sr=sr, profile=profile, seed=seed, **overrides)
                peak = float(np.max(np.abs(sim)))
                if peak > 0.96:
                    sim = sim * (0.94 / peak)
                pcm_i16 = np.clip(np.round(sim * 32767.0), -32767, 32767).astype("<i2")
                os.makedirs(os.path.dirname(os.path.abspath(output_wav)), exist_ok=True)
                with wave.open(output_wav, "wb") as owf:
                    owf.setnchannels(n_ch)
                    owf.setsampwidth(2)
                    owf.setframerate(sr)
                    owf.writeframes(pcm_i16.tobytes())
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

            # Streaming O(1) path for long WAVs (>30s)
            abs_in = os.path.abspath(input_wav)
            abs_out = os.path.abspath(output_wav)
            os.makedirs(os.path.dirname(abs_out), exist_ok=True)
            tmp_fd, tmp_out = tempfile.mkstemp(prefix="nbsc_sim_", suffix=".wav", dir=os.path.dirname(abs_out))
            os.close(tmp_fd)
            chunk_frames = 4 * sr  # 4s chunks (~1.5 MB float64, keeps FFT transient <35 MB)
            halo = 4096
            out_samples = 0
            inb_sum = 0.0
            tot_sum = 0.0
            blk_idx = 0
            carry = np.zeros((0, n_ch), dtype=np.float64)
            try:
                with wave.open(tmp_out, "wb") as owf:
                    owf.setnchannels(n_ch)
                    owf.setsampwidth(2)
                    owf.setframerate(sr)
                    while True:
                        raw_b = wf.readframes(chunk_frames)
                        if not raw_b:
                            break
                        blk = (np.frombuffer(raw_b, dtype="<i2").astype(np.float64) / 32768.0).reshape((-1, n_ch))
                        ext_in = np.concatenate([carry, blk], axis=0) if len(carry) > 0 else blk
                        left_h = len(carry)
                        carry = blk[-min(halo, len(blk)) :].copy()
                        sim_in = ext_in[:, 0] if n_ch == 1 else ext_in
                        sim_ext = cls.simulate_array(sim_in, sr=sr, profile=profile, seed=seed + blk_idx, **overrides)
                        blk_idx += 1
                        if sim_ext.ndim == 1:
                            sim_ext = sim_ext[:, None]
                        # Trim proportional left halo after transport speed stretch
                        scale_len = len(sim_ext) / float(max(1, len(ext_in)))
                        trim_l = int(round(left_h * scale_len))
                        sim_core = sim_ext[trim_l:]
                        if len(sim_core) == 0:
                            continue
                        pk_c = float(np.max(np.abs(sim_core)))
                        if pk_c > 0.96:
                            sim_core = sim_core * (0.94 / pk_c)
                        pcm_c = np.clip(np.round(sim_core * 32767.0), -32767, 32767).astype("<i2")
                        owf.writeframes(pcm_c.tobytes())
                        out_samples += len(sim_core)
                        mc = sim_core[:, 0]
                        fr_c = np.fft.rfftfreq(len(mc), d=1.0 / float(sr))
                        pw_c = np.abs(np.fft.rfft(mc)) ** 2
                        inb_sum += float(np.sum(pw_c[(fr_c >= 30.0) & (fr_c <= 12000.0)]))
                        tot_sum += float(np.sum(pw_c))
                os.replace(tmp_out, abs_out)
            finally:
                if os.path.isfile(tmp_out):
                    try:
                        os.remove(tmp_out)
                    except OSError:
                        pass
            inband = 100.0 * inb_sum / (tot_sum + 1e-12)
            return {
                "ok": True,
                "wav_path": output_wav,
                "profile": profile,
                "channels": n_ch,
                "sample_rate": sr,
                "duration_sec": round(out_samples / float(sr), 2),
                "r10_inband_pct": round(inband, 2),
            }


class _OverlapSaveBlockFilter:
    """
    Bounded O(1)-memory overlap-save zero-phase block processor.

    Applies any zero-phase block function `filter_fn(arr_1d) -> arr_1d` (such as
    `scipy.signal.sosfiltfilt` + optional FFT pre/de-emphasis) over `core_size`
    windows padded with `halo_size` real neighbor samples on both sides:
      - When total stream length `< core_size + halo_size`, executes in a single
        pass on `flush()` (100.0% bit-identical to whole-file `filter_fn`).
      - On arbitrary-length multi-hour streams, `halo_size = 16384` (341 ms @ 48 kHz,
        >56 time constants of 35 Hz Butterworth) keeps boundary error `< 1e-12`
        (0 LSB in PCM16) with `< 2 MB` constant RAM.
    """

    def __init__(
        self,
        np_mod: Any,
        filter_fn: Callable[[Any], Any],
        core_size: int = 131072,
        halo_size: int = 16384,
    ) -> None:
        self._np = np_mod
        self._fn = filter_fn
        self.core_size = max(1024, int(core_size))
        self.halo_size = max(256, int(halo_size))
        self._left_halo = np_mod.empty(0, dtype=np_mod.float64)
        self._pending: List[Any] = []
        self._pending_len: int = 0

    def push(self, chunk: Any) -> List[Any]:
        np = self._np
        arr = np.asarray(chunk, dtype=np.float64).ravel()
        if len(arr) == 0:
            return []
        self._pending.append(arr)
        self._pending_len += len(arr)
        need = self.core_size + self.halo_size
        if self._pending_len < need:
            return []

        buf = np.concatenate(self._pending) if len(self._pending) > 1 else self._pending[0]
        out: List[Any] = []
        pos = 0
        n_buf = len(buf)
        while n_buf - pos >= need:
            core_and_r = buf[pos : pos + need]
            left_n = len(self._left_halo)
            ext = np.concatenate([self._left_halo, core_and_r]) if left_n > 0 else core_and_r
            y_ext = self._fn(ext)
            out.append(y_ext[left_n : left_n + self.core_size])
            self._left_halo = buf[pos + self.core_size - self.halo_size : pos + self.core_size].copy()
            pos += self.core_size

        rem = buf[pos:]
        self._pending = [rem] if len(rem) > 0 else []
        self._pending_len = len(rem)
        return out

    def flush(self) -> List[Any]:
        np = self._np
        if self._pending_len == 0:
            self._left_halo = np.empty(0, dtype=np.float64)
            return []
        rem = np.concatenate(self._pending) if len(self._pending) > 1 else self._pending[0]
        self._pending = []
        self._pending_len = 0
        left_n = len(self._left_halo)
        ext = np.concatenate([self._left_halo, rem]) if left_n > 0 else rem
        self._left_halo = np.empty(0, dtype=np.float64)
        if len(ext) < 16:
            return [rem.copy()]
        y_ext = self._fn(ext)
        return [y_ext[left_n:]]


def _raised_cosine_bp_mask(freqs: Any, f_lo: float, f_hi: float, tw: float, np_mod: Any) -> Any:
    """Smooth raised-cosine bandpass mask on RFFT frequency grid."""
    m = np_mod.zeros_like(freqs, dtype=np_mod.float64)
    in_pass = (freqs >= f_lo) & (freqs <= f_hi)
    m = np_mod.where(in_pass, 1.0, 0.0)
    if tw > 0.0 and f_lo > 0.0:
        r_lo = (freqs >= (f_lo - tw)) & (freqs < f_lo)
        m = np_mod.where(r_lo, 0.5 * (1.0 - np_mod.cos(math.pi * (freqs - (f_lo - tw)) / tw)), m)
    if tw > 0.0:
        r_hi = (freqs > f_hi) & (freqs <= (f_hi + tw))
        m = np_mod.where(r_hi, 0.5 * (1.0 + np_mod.cos(math.pi * (freqs - f_hi) / tw)), m)
    return m


class _MovieFDMEncoderStream:
    """
    Bounded O(1)-memory overlap-save single-track Pilot-Carrier Hilbert USB FDM modulator.

    Places baseband low-passed movie audio cleanly below `audio_lp_hz` (`0..4` or `0..5 kHz`)
    and shifts baseband NBSC+ video `[150 Hz .. vbb_hi_hz]` onto Upper Sideband (USB) above
    `pilot_hz` (`4050` or `5000 Hz`) with a coherent `0.12` pilot carrier, preserving exact
    sample alignment and phase continuity across block boundaries.
    """

    def __init__(
        self,
        np_mod: Any,
        *,
        pilot_hz: float,
        audio_lp_hz: float,
        vbb_hi_hz: float,
        audio_gain: float = 1.0,
        sr: int = 48000,
        block_size: int = 4096,
        pad: int = 512,
    ) -> None:
        self._np = np_mod
        self.sr = int(sr)
        self.pilot_hz = float(pilot_hz)
        self.audio_lp_hz = float(audio_lp_hz)
        self.vbb_hi_hz = float(vbb_hi_hz)
        self.audio_gain = float(audio_gain)
        self.block_size = int(block_size)
        self.pad = int(pad)
        self.fft_n = 8192

        freqs = np_mod.fft.rfftfreq(self.fft_n, d=1.0 / float(self.sr))
        # Smooth 45..75 Hz raised-cosine lower edge + 3rd-order zero-phase Butterworth upper rolloff
        # (avoids the 40 Hz brick-wall FFT sinc ringing while preserving the 0..45 Hz pilot slot).
        h_lo = np_mod.where(freqs >= 75.0, 1.0, 0.0)
        r_lo = (freqs >= 45.0) & (freqs < 75.0)
        h_lo = np_mod.where(r_lo, 0.5 * (1.0 - np_mod.cos(math.pi * (freqs - 45.0) / 30.0)), h_lo)
        vhi = max(5500.0, float(self.vbb_hi_hz))
        h_hi = 1.0 / (1.0 + (freqs / vhi) ** 6)
        rf_nyq_max = min(22800.0, 0.95 * 0.5 * float(self.sr))
        f_usb_max = max(5500.0, rf_nyq_max - float(self.pilot_hz))
        h_nyq = np_mod.where(
            freqs <= (f_usb_max - 1200.0),
            1.0,
            np_mod.where(
                freqs > f_usb_max,
                0.0,
                0.5 * (1.0 + np_mod.cos(math.pi * (freqs - (f_usb_max - 1200.0)) / 1200.0)),
            ),
        )
        self._h_vid = h_lo * h_hi * h_nyq
        self._h_aud = _raised_cosine_bp_mask(freqs, 80.0, self.audio_lp_hz, 40.0, np_mod)
        h_hilb = np_mod.zeros(len(freqs), dtype=np_mod.float64)
        h_hilb[0] = 1.0
        h_hilb[1:-1] = 2.0
        h_hilb[-1] = 1.0
        self._h_vid_hilb = self._h_vid * h_hilb

        self._v_q = _FloatBlockQueue(np_mod)
        self._a_q = _FloatBlockQueue(np_mod)
        self._v_tail = np_mod.zeros(self.pad, dtype=np_mod.float64)
        self._a_tail = np_mod.zeros(self.pad, dtype=np_mod.float64)
        self._global_t0: int = 0

    def _run_window(self, win_v: Any, win_a: Any, core_n: int) -> Any:
        np = self._np
        L = len(win_v)
        V = np.fft.rfft(win_v, n=self.fft_n)
        Z_v = np.zeros(self.fft_n, dtype=np.complex128)
        Z_v[: len(V)] = V * self._h_vid_hilb
        z_v = np.fft.ifft(Z_v, n=self.fft_n)[:L]

        A = np.fft.rfft(win_a, n=self.fft_n)
        a_bp = np.fft.irfft(A * self._h_aud, n=self.fft_n)[:L] * self.audio_gain

        t_win = (np.arange(L, dtype=np.float64) + float(self._global_t0 - self.pad)) / float(self.sr)
        phase = 2.0 * math.pi * self.pilot_hz * t_win
        v_usb = np.real(z_v * np.exp(1j * phase)) * 0.36
        pilot = 0.12 * np.cos(phase)

        sl = slice(self.pad, self.pad + core_n)
        comp = v_usb[sl] + pilot[sl] + a_bp[sl]
        abs_c = np.abs(comp)
        over = abs_c > 0.90
        if np.any(over):
            comp = np.where(over, np.sign(comp) * (0.90 + 0.08 * np.tanh((abs_c - 0.90) / 0.08)), comp)
        self._global_t0 += core_n
        return comp

    def push(self, video_chunk: Any, audio_chunk: Any) -> List[Any]:
        np = self._np
        v = np.asarray(video_chunk, dtype=np.float64).ravel()
        a = np.asarray(audio_chunk, dtype=np.float64).ravel()
        if len(a) < len(v):
            a = np.concatenate([a, np.zeros(len(v) - len(a), dtype=np.float64)])
        elif len(a) > len(v):
            a = a[: len(v)]
        if len(v) > 0:
            self._v_q.push_one(v)
            self._a_q.push_one(a)

        out: List[Any] = []
        need = self.block_size + 2 * self.pad
        while min(len(self._v_tail) + self._v_q.total_len, len(self._a_tail) + self._a_q.total_len) >= need:
            pop_v = need - len(self._v_tail)
            pop_a = need - len(self._a_tail)
            win_v = np.concatenate([self._v_tail, self._v_q.pop(pop_v)]) if pop_v > 0 else self._v_tail
            win_a = np.concatenate([self._a_tail, self._a_q.pop(pop_a)]) if pop_a > 0 else self._a_tail
            out.append(self._run_window(win_v, win_a, self.block_size))
            self._v_tail = win_v[self.block_size :].copy()
            self._a_tail = win_a[self.block_size :].copy()
        return out

    def flush(self) -> List[Any]:
        np = self._np
        tot_v = len(self._v_tail) + self._v_q.total_len
        tot_a = len(self._a_tail) + self._a_q.total_len
        avail = min(tot_v, tot_a)
        rem = avail - self.pad
        if rem <= 0:
            self._v_tail = np.zeros(self.pad, dtype=np.float64)
            self._a_tail = np.zeros(self.pad, dtype=np.float64)
            return []
        z_pad = np.zeros(self.pad, dtype=np.float64)
        v_rem = self._v_q.pop(self._v_q.total_len)
        a_rem = self._a_q.pop(self._a_q.total_len)
        win_v = np.concatenate([self._v_tail, v_rem, z_pad])
        win_a = np.concatenate([self._a_tail, a_rem, z_pad])
        self._v_tail = np.zeros(self.pad, dtype=np.float64)
        self._a_tail = np.zeros(self.pad, dtype=np.float64)
        out: List[Any] = []
        pos = 0
        while rem > 0:
            take = min(rem, self.block_size)
            wv = win_v[pos : pos + take + 2 * self.pad]
            wa = win_a[pos : pos + take + 2 * self.pad]
            out.append(self._run_window(wv, wa, take))
            pos += take
            rem -= take
        return out


class _FloatBlockQueue:
    """Lightweight O(1) FIFO queue of 1D float64 NumPy blocks supporting exact `pop(n)`."""

    def __init__(self, np_mod: Any) -> None:
        self._np = np_mod
        self._q: "deque[Any]" = deque()
        self._head_off: int = 0
        self.total_len: int = 0

    def push_blocks(self, blocks: Sequence[Any]) -> None:
        for b in blocks:
            if len(b) > 0:
                self._q.append(b)
                self.total_len += len(b)

    def push_one(self, b: Any) -> None:
        if len(b) > 0:
            self._q.append(b)
            self.total_len += len(b)

    def pop(self, n: int) -> Any:
        np = self._np
        if n <= 0 or self.total_len == 0:
            return np.empty(0, dtype=np.float64)
        take = min(n, self.total_len)
        parts: List[Any] = []
        rem = take
        while rem > 0 and self._q:
            head = self._q[0]
            avail = len(head) - self._head_off
            if avail <= rem:
                parts.append(head[self._head_off :] if self._head_off > 0 else head)
                self._q.popleft()
                self._head_off = 0
                rem -= avail
            else:
                parts.append(head[self._head_off : self._head_off + rem])
                self._head_off += rem
                rem = 0
        self.total_len -= take
        return parts[0] if len(parts) == 1 else np.concatenate(parts)


class _StreamingAudioPipe:
    """Streams mono PCM16 audio from `media_path` via FFmpeg in bounded 64 KB chunks."""

    def __init__(
        self,
        np_mod: Any,
        ffmpeg: str,
        media_path: str,
        sr: int = 48000,
        max_duration_sec: Optional[float] = None,
        start_sec: Optional[float] = None,
    ) -> None:
        self._np = np_mod
        cmd = [ffmpeg, "-nostdin", "-v", "error"]
        if start_sec is not None and float(start_sec) > 0.0:
            cmd.extend(["-ss", f"{float(start_sec):.3f}"])
        cmd.extend(["-i", media_path])
        if max_duration_sec is not None and float(max_duration_sec) > 0.0:
            cmd.extend(["-t", f"{max(0.25, float(max_duration_sec)):.2f}"])
        cmd.extend(["-map", "0:a:0?", "-vn", "-sn", "-ac", "1", "-ar", str(int(sr)), "-f", "s16le", "-"])
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=131072,
        )
        self._sr = int(sr)
        self._carry_byte = b""
        self._head_chunks: "deque[Any]" = deque()
        self._eof = False

    def probe_has_audio(self) -> bool:
        """Read initial ~0.68s chunk to verify >=0.05s of valid PCM16 audio exists."""
        min_samps = int(0.05 * self._sr)
        got = 0
        while got < min_samps and not self._eof:
            blk = self._read_raw_samples(32768)
            if len(blk) == 0:
                break
            self._head_chunks.append(blk)
            got += len(blk)
        return got >= min_samps

    def _read_raw_samples(self, max_samples: int = 32768) -> Any:
        np = self._np
        if self._eof or self._proc.stdout is None:
            return np.empty(0, dtype=np.float64)
        want_bytes = max(2, int(max_samples) * 2)
        buf = bytearray(self._carry_byte)
        self._carry_byte = b""
        while len(buf) < want_bytes:
            chunk = self._proc.stdout.read(want_bytes - len(buf))
            if not chunk:
                self._eof = True
                break
            buf.extend(chunk)
        if len(buf) % 2 == 1:
            self._carry_byte = bytes(buf[-1:])
            del buf[-1:]
        if not buf:
            return np.empty(0, dtype=np.float64)
        return np.frombuffer(memoryview(buf), dtype="<i2").astype(np.float64) / 32768.0

    def read_chunk(self, max_samples: int = 32768) -> Any:
        if self._head_chunks:
            return self._head_chunks.popleft()
        return self._read_raw_samples(max_samples)

    def close(self) -> None:
        proc = getattr(self, "_proc", None)
        if proc is not None:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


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
            "-show_entries", "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,duration,nb_frames,sample_aspect_ratio,display_aspect_ratio,field_order:format=duration:stream_tags=rotate",
            "-of", "default=noprint_wrappers=1:nokey=0",
            media_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        info: Dict[str, Any] = {
            "width": 320,
            "height": 240,
            "fps": 25.0,
            "is_still": False,
            "codec": "",
            "dar_width": 320,
            "dar_height": 240,
            "interlaced_source": False,
        }
        nb_frames = "N/A"
        dur_s = None
        rot = 0
        sar_str = ""
        dar_str = ""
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
            elif k == "duration" and v != "N/A":
                try:
                    val_d = float(v)
                    if dur_s is None or val_d > 0:
                        dur_s = val_d
                        info["duration"] = dur_s
                except ValueError:
                    pass
            elif k == "r_frame_rate" and "/" in v:
                num, den = v.split("/", 1)
                if den.isdigit() and int(den) > 0:
                    info["fps"] = float(num) / float(den)
            elif k == "sample_aspect_ratio" and ":" in v:
                sar_str = v
            elif k == "display_aspect_ratio" and ":" in v:
                dar_str = v
            elif k == "field_order":
                info["interlaced_source"] = v.lower() not in ("", "unknown", "progressive")
            elif k == "rotate":
                try:
                    rot = int(float(v))
                except ValueError:
                    pass
        if abs(rot) in (90, 270):
            info["width"], info["height"] = info["height"], info["width"]

        disp_w, disp_h = int(info["width"]), int(info["height"])
        if sar_str and ":" in sar_str:
            sn, sd = sar_str.split(":", 1)
            if sn.isdigit() and sd.isdigit() and int(sn) > 0 and int(sd) > 0:
                disp_w = max(16, int(round(disp_w * float(sn) / float(sd))))
        elif dar_str and ":" in dar_str:
            dn, dd = dar_str.split(":", 1)
            if dn.isdigit() and dd.isdigit() and int(dn) > 0 and int(dd) > 0:
                disp_w = max(16, int(round(disp_h * float(dn) / float(dd))))
        info["dar_width"] = disp_w
        info["dar_height"] = disp_h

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
    def _iter_media_rgb_frames(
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
        scale_flags: str = "lanczos",
        deinterlace_interlaced: bool = False,
        start_sec: Optional[float] = None,
    ) -> Iterator[Any]:
        """
        Stream `(height, width, 3)` float64 `[0, 1]` frames one-by-one from FFmpeg
        with O(1) memory (`< 500 KB` regardless of whether video is 4s or 90 min).
        """
        np, _, _ = cls._ensure_deps()
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg is required for NBSC media loading.")

        vf_parts: List[str] = []
        if not is_still:
            vf_parts.append(f"fps={fps:.3f}")
        if deinterlace_interlaced and not is_still:
            vf_parts.append("yadif=mode=0:parity=auto:deint=interlaced")
        if crop_filter:
            vf_parts.append(crop_filter)
        if rotate_cw90:
            vf_parts.append("transpose=1")
        s_flag = str(scale_flags or "lanczos").strip().lower()
        vf_parts.append(f"scale={width}:{height}:flags={s_flag}")
        vf_parts.append("format=rgb24")
        vf = ",".join(vf_parts)

        frame_bytes = width * height * 3
        if is_still:
            cmd = [
                ffmpeg, "-nostdin", "-y", "-v", "error",
                "-i", media_path, "-vframes", "1", "-vf", vf,
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
            ]
            res = subprocess.run(cmd, capture_output=True, timeout=60)
            if res.returncode != 0 or len(res.stdout) < frame_bytes:
                raise RuntimeError(f"ffmpeg failed decoding '{media_path}': {res.stderr.decode(errors='replace')}")
            fr0 = np.frombuffer(res.stdout[:frame_bytes], dtype=np.uint8).reshape((height, width, 3)).astype(np.float64) / 255.0
            for _ in range(max(1, int(still_frames))):
                yield fr0
            return

        cmd = [ffmpeg, "-nostdin", "-y", "-v", "error"]
        if start_sec is not None and float(start_sec) > 0.0:
            cmd.extend(["-ss", f"{float(start_sec):.3f}"])
        cmd.extend(["-i", media_path])
        if max_duration_sec is not None and float(max_duration_sec) > 0.0:
            cmd.extend(["-t", f"{max(0.25, float(max_duration_sec)):.2f}"])
        cmd.extend(["-map", "0:v:0", "-sn", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])

        err_fd, err_path = tempfile.mkstemp(prefix="nbsc_ff_vid_", suffix=".err")
        err_fh = os.fdopen(err_fd, "w+b")
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=err_fh,
            bufsize=max(65536, frame_bytes * 8),
        )
        yielded = 0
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
                fr = np.frombuffer(memoryview(buf), dtype=np.uint8).reshape((height, width, 3)).astype(np.float64) / 255.0
                yielded += 1
                yield fr
            proc.stdout.close()
            rc = proc.wait(timeout=30)
            if yielded == 0:
                err_fh.seek(0)
                err_txt = err_fh.read(4096).decode(errors="replace")
                raise RuntimeError(f"No RGB frames decoded from '{media_path}' (rc={rc}): {err_txt}")
        finally:
            try:
                if proc.stdout and not proc.stdout.closed:
                    proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            try:
                err_fh.close()
            except Exception:
                pass
            if os.path.isfile(err_path):
                try:
                    os.remove(err_path)
                except OSError:
                    pass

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
        fr_list = list(
            cls._iter_media_rgb_frames(
                media_path,
                width=width,
                height=height,
                fps=fps,
                is_still=is_still,
                still_frames=still_frames,
                max_duration_sec=max_duration_sec,
                crop_filter=crop_filter,
                rotate_cw90=rotate_cw90,
            )
        )
        return np.stack(fr_list, axis=0)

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
        vision_vbi: Optional[bool] = None,
        width_override: Optional[int] = None,
        height_override: Optional[int] = None,
        fps_override: Optional[float] = None,
        channels_override: Optional[int] = None,
        bw_low_hz: Optional[float] = None,
        bw_high_hz: Optional[float] = None,
        clamp_realtime_fps: bool = False,
        movie_mode: bool = False,
        movie_detail_ch2: bool = False,
        movie_config: Optional[Any] = None,
        start_sec: Optional[float] = None,
        movie_res_mode: str = "auto",
        movie_audio_mode: str = MOVIE_AUDIO_DEFAULT,
        movie_mode_v2: bool = False,
        movie_v2_weave: int = 0,
        movie_v2_transport: Union[int, str] = "mono_base",
        collect_timeline: bool = False,
    ) -> Dict[str, Any]:
        """
        Encode any video or still image into an NBSC v2 hybrid binary-FEC +
        tiled polarity-alternating component MAC WAV (`hifi` or `worn_deck`).
        Supports both optional presets and arbitrary freeform `[Width x Height]`,
        `[Target FPS]`, `[Channels]`, custom `[Low Hz – High Hz]` passbands, and
        opt-in asymmetric Movie Mode (`movie_mode=True` or `movie_mode_v2=True`).
        """
        if bool(movie_mode_v2):
            from Reely_Core.NBSC_Plus.nbsc_movie_v2 import encode_movie_v2_wav
            from Reely_Core.NBSC_Plus.tape_profiles import get_tape_profile

            eff_tier = str(tape_type or ("worn_portable" if encoding_mode == "worn_deck" else "type_i")).strip()
            prof_v2 = get_tape_profile(eff_tier)
            res_v2 = encode_movie_v2_wav(
                video_path,
                output_wav_path,
                profile_or_tier=eff_tier,
                weave_pattern=int(movie_v2_weave),
                transport_mode=movie_v2_transport,
                worn_deck=(encoding_mode == "worn_deck" or eff_tier.lower() == "worn_portable"),
                max_duration_sec=max_duration_sec,
                collect_timeline=bool(collect_timeline),
            )
            hdr_v2 = res_v2.get("stream_header", {})
            w_v2 = int(hdr_v2.get("width", 160))
            h_v2 = int(hdr_v2.get("height", 120))
            fps_v2 = float(res_v2.get("fps", 4.853))
            written_v2 = int(res_v2.get("written_samples", 0))
            eff_sr_v2 = int(res_v2.get("sample_rate", prof_v2.codec_cfg.sr))
            dur_v2 = round(float(written_v2) / float(max(1, eff_sr_v2)), 3)
            out_v2: Dict[str, Any] = {
                "wav_path": output_wav_path,
                "output_wav_path": output_wav_path,
                "preset": "movie_mode_v2",
                "preset_label": f"Movie Mode v2 ({res_v2.get('profile_name', eff_tier)})",
                "width": w_v2,
                "height": h_v2,
                "output_width": w_v2,
                "dar_height": h_v2,
                "fps": fps_v2,
                "requested_fps": fps_v2,
                "fps_clamped": False,
                "interlace": int(hdr_v2.get("interlace", 2)),
                "channels": int(res_v2.get("channels", hdr_v2.get("channels", 1))),
                "color": bool(color),
                "bw_low_hz": 35.0,
                "bw_high_hz": float(prof_v2.channel_spec.lp_hz),
                "hs_samples": int(hdr_v2.get("hs_samples", 10)),
                "porch_samples": int(hdr_v2.get("porch_samples", 5)),
                "r10_inband_pct": 100.0,
                "auto_cropped": False,
                "rotated_vertical": False,
                "movie_mode": True,
                "movie_mode_v2": True,
                "is_movie_fdm": True,
                "movie_res_mode": str(movie_res_mode or "auto"),
                "movie_audio_mode": "movie_mode_v2",
                "vbi_mod_mode": 3,
                "tape_type": eff_tier,
                "profile_name": res_v2.get("profile_name"),
                "profile_id": int(res_v2.get("profile_id", 0)),
                "weave_pattern": int(res_v2.get("weave_pattern", 0)),
                "movie_v2_transport_mode": int(res_v2.get("transport_mode", 1)),
                "movie_v2_transport_name": str(res_v2.get("transport_name", "mono_base")),
                "auto_director": bool(res_v2.get("auto_director", False)),
                "mode_swaps": list(res_v2.get("mode_swaps", [])),
                "variable_fps": bool(res_v2.get("variable_fps", False)),
                "effective_fps": float(res_v2.get("effective_fps", res_v2.get("effective_mean_fps", fps_v2))),
                "frames_encoded": int(res_v2.get("frames_encoded", 0)),
                "written_samples": written_v2,
                "sample_rate": eff_sr_v2,
                "sector_aligned": bool(res_v2.get("sector_aligned", written_v2 % 588 == 0)),
                "duration_sec": dur_v2,
                "stream_header": hdr_v2,
            }
            if bool(collect_timeline):
                out_v2["encoder_timeline"] = res_v2.get("encoder_timeline", [])
                out_v2["fixed_overhead_samples"] = (
                    int(prof_v2.codec_cfg.vs_samples)
                    + int(prof_v2.codec_cfg.hdr_samples)
                    + int(prof_v2.codec_cfg.hs)
                )
                out_v2["nom_line_samples"] = int(prof_v2.codec_cfg.nom_line)
            return out_v2
        np, sp_signal, sp_ndimage = cls._ensure_deps()
        p_key = preset if preset in cls.PRESETS else "r10_standard"
        cfg = dict(cls.PRESETS[p_key])
        enc_mode = "worn_deck" if encoding_mode == "worn_deck" else "hifi"

        is_movie = bool(movie_mode)
        eff_movie_ch2 = bool(is_movie and movie_detail_ch2)
        eff_movie_audio = normalize_movie_audio_mode(movie_audio_mode)
        if is_movie:
            audio_mode = "vbi_video_first"
            if eff_movie_ch2:
                vbi_audio_key = "none"

        has_custom_dims = (width_override is not None) or (height_override is not None)
        is_freeform = has_custom_dims or (fps_override is not None) or (channels_override is not None)
        if is_movie and not has_custom_dims and p_key == "r10_standard":
            cfg["width"] = 64
            cfg["height"] = 72
            cfg["fps"] = 15.0
            cfg["interlace"] = 2
            cfg["chroma_div"] = 4
            cfg["spp_y"] = 1
            cfg["spp_c"] = 1
            cfg["vs_samples"] = 96
            cfg["hs_samples"] = 10
            cfg["porch_samples"] = 5
            cfg["embed_vitc"] = False
            cfg["allow_slow_time"] = True
            p_key = "nbsc_plus_movie"
        if width_override is not None:
            cfg["width"] = max(32, min(384, int(width_override)))
        if height_override is not None:
            cfg["height"] = max(24, min(320, int(height_override)))
        if fps_override is not None:
            cfg["fps"] = max(0.25, min(60.0, float(fps_override)))
        if is_movie:
            cfg["channels"] = 2 if eff_movie_ch2 else 1
        elif channels_override is not None:
            cfg["channels"] = 2 if int(channels_override) >= 2 else 1
        if is_freeform or is_movie:
            f_req = float(cfg["fps"])
            cfg["interlace"] = 1 if f_req <= 4.0 else 2
            cfg["chroma_div"] = 2 if f_req <= 4.0 else 4
            cfg["spp_y"] = (3 if f_req <= 1.5 else 2) if f_req <= 4.0 else 1
            cfg["spp_c"] = int(cfg["spp_y"])
            cfg["vs_samples"] = 192 if f_req < 10.0 else 96
            cfg["embed_vitc"] = bool(f_req <= 4.0)
            cfg["target_pixels"] = int(cfg["width"]) * int(cfg["height"])
            cfg["allow_slow_time"] = True
            if is_movie:
                p_key = "nbsc_plus_movie"
            else:
                p_key = preset if (preset and preset in cls.PRESETS and not has_custom_dims) else "nbsc_plus_freeform"

        requested_fps_val = float(cfg["fps"])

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
        if is_movie:
            cfg["channels"] = 2 if eff_movie_ch2 else 1
        elif audio_mode == "channel_split_music_first":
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
        elif is_movie:
            cfg["porch_samples"] = max(5, int(cfg["porch_samples"]))

        if tier is not None and not override_empirical_limits:
            cfg["hs_samples"] = max(int(cfg["hs_samples"]), int(tier.min_hs_samples))
            if int(cfg["hs_samples"]) % 2 != 0:
                cfg["hs_samples"] = min(30, int(cfg["hs_samples"]) + 1)
            cfg["porch_samples"] = max(int(cfg["porch_samples"]), int(tier.min_porch_samples))
            cfg["vs_samples"] = max(int(cfg["vs_samples"]), int(tier.min_vs_samples))
            if int(cfg["vs_samples"]) not in VS_LEN_TABLE:
                cfg["vs_samples"] = next((v for v in VS_LEN_TABLE if v >= int(cfg["vs_samples"])), 192)
        if is_movie and not override_empirical_limits:
            cfg["porch_samples"] = max(5, int(cfg["porch_samples"]))

        probe = cls.probe_media_geometry(video_path)
        eff_w = max(16, int(probe.get("dar_width", probe["width"]) if is_movie else probe["width"]))
        eff_h = max(16, int(probe.get("dar_height", probe["height"]) if is_movie else probe["height"]))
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

        eff_res_mode = str(movie_res_mode or "auto").strip().lower()
        is_scope = False
        if is_movie and (eff_res_mode != "custom") and (not has_custom_dims or eff_res_mode != "auto"):
            m_req_w, m_req_h, is_scope = resolve_movie_resolution(
                eff_res_mode,
                enc_src_w,
                enc_src_h,
                tape_type=norm_tape_tier,
                custom_w=int(cfg["width"]) if width_override is not None else None,
                custom_h=int(cfg["height"]) if height_override is not None else None,
            )
            if rotated_vertical and m_req_h > m_req_w:
                m_req_w, m_req_h = m_req_h, m_req_w
            width, height, n_tiles = align_freeform_nbsc_dims(
                m_req_w,
                m_req_h,
                channels=1,
                interlace=int(cfg["interlace"]),
                color=bool(color),
                chroma_div=int(cfg["chroma_div"]),
                max_tile_px=max_tile_px,
            )
        elif has_custom_dims:
            req_w = int(cfg["width"])
            req_h = int(cfg["height"])
            if rotated_vertical and req_h > req_w:
                req_w, req_h = req_h, req_w
            if is_movie:
                is_scope = (float(enc_src_w) / float(max(1, enc_src_h))) >= 2.15
            width, height, n_tiles = align_freeform_nbsc_dims(
                req_w,
                req_h,
                channels=1 if is_movie else int(cfg["channels"]),
                interlace=int(cfg["interlace"]),
                color=bool(color),
                chroma_div=int(cfg["chroma_div"]),
                max_tile_px=max_tile_px,
            )
        elif is_movie:
            _mw, _mh, is_scope = resolve_movie_resolution("auto", enc_src_w, enc_src_h, tape_type=norm_tape_tier)
            width, height, n_tiles = align_freeform_nbsc_dims(
                _mw,
                _mh,
                channels=1,
                interlace=int(cfg["interlace"]),
                color=bool(color),
                chroma_div=int(cfg["chroma_div"]),
                max_tile_px=max_tile_px,
            )
        else:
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

        # Probe & stream source audio track with O(1) memory (never loading whole track into RAM)
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise RuntimeError("ffmpeg is required for NBSC media encoding.")
        eff_max_dur: Optional[float] = (
            float(max_duration_sec) if (max_duration_sec is not None and float(max_duration_sec) > 0.0) else None
        )
        aud_pipe: Optional[_StreamingAudioPipe] = None
        split_gain_aud: float = 1.0
        fdm_gain_aud: float = 1.0
        audio_code = AUDIO_CODE_NONE
        wants_movie_fdm = bool(is_movie and not eff_movie_ch2)
        wants_split = (not is_movie) and (audio_mode == "channel_split_music_first")
        wants_vbi = (not is_movie) and (not wants_split) and (vbi_audio_key in VBI_KEY_TO_AUDIO_CODE)

        try:
            if (not bool(probe["is_still"])) and (wants_split or wants_vbi or wants_movie_fdm):
                cand_pipe = _StreamingAudioPipe(
                    np,
                    ffmpeg_bin,
                    video_path,
                    sr=sr,
                    max_duration_sec=eff_max_dur,
                    start_sec=start_sec,
                )
                if cand_pipe.probe_has_audio():
                    if wants_movie_fdm:
                        audio_code = AUDIO_CODE_MOVIE_FDM
                    elif wants_split:
                        audio_code = AUDIO_CODE_SPLIT_ANALOG
                    else:
                        audio_code = VBI_KEY_TO_AUDIO_CODE[vbi_audio_key]
                    if audio_code in (AUDIO_CODE_SPLIT_ANALOG, AUDIO_CODE_MOVIE_FDM):
                        # Lightweight O(1)-memory scalar peak scan (~1.5 MB) for exact headroom scaling
                        hi_pk = 12000.0 if audio_code == AUDIO_CODE_SPLIT_ANALOG else float(
                            MOVIE_AUDIO_CODE_META[MOVIE_AUDIO_KEY_TO_CODE[eff_movie_audio]]["audio_lp_hz"]
                        )
                        sos_aud_pk = sp_signal.butter(3, [80.0, hi_pk], btype="bandpass", fs=sr, output="sos")
                        pk_ols = _OverlapSaveBlockFilter(
                            np,
                            lambda seg: sp_signal.sosfiltfilt(sos_aud_pk, seg),
                            core_size=65536,
                            halo_size=4096,
                        )
                        pk_a = 1e-9
                        while True:
                            ac = cand_pipe.read_chunk(32768)
                            if len(ac) == 0:
                                break
                            for fb in pk_ols.push(ac):
                                pk_a = max(pk_a, float(np.max(np.abs(fb))))
                        for fb in pk_ols.flush():
                            if len(fb) > 0:
                                pk_a = max(pk_a, float(np.max(np.abs(fb))))
                        cand_pipe.close()
                        if audio_code == AUDIO_CODE_MOVIE_FDM:
                            fdm_gain_aud = min(3.0, 0.28 / max(pk_a, 1e-4))
                        else:
                            raw_cap_db = float(audio_cap_db)
                            if enc_mode == "worn_deck" or norm_tape_tier == "worn_portable":
                                eff_split_db = max(raw_cap_db, -4.5) if raw_cap_db >= -10.5 else raw_cap_db
                            else:
                                eff_split_db = max(raw_cap_db, -3.5) if raw_cap_db >= -10.5 else raw_cap_db
                            cap_lin = 10.0 ** (min(-1.0, eff_split_db) / 20.0)
                            split_gain_aud = min(3.5 * cap_lin, cap_lin / pk_a)
                        aud_pipe = _StreamingAudioPipe(
                            np,
                            ffmpeg_bin,
                            video_path,
                            sr=sr,
                            max_duration_sec=eff_max_dur,
                            start_sec=start_sec,
                        )
                    else:
                        aud_pipe = cand_pipe
                else:
                    cand_pipe.close()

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

            if audio_code == AUDIO_CODE_MOVIE_FDM:
                vbi_mod_code = MOVIE_AUDIO_KEY_TO_CODE[eff_movie_audio]
            elif vbi_mod_mode is not None:
                vbi_mod_code = VBI_MOD_KEY_TO_CODE.get(str(vbi_mod_mode).strip().lower(), VBI_MOD_FSK)
                if norm_tape_tier == "worn_portable" and vbi_mod_code == VBI_MOD_DQPSK and not override_empirical_limits:
                    raise ValueError(
                        "90° DQPSK VBI exceeds the Worn Portable (TCM-37V) scrape-jitter cliff; select DBPSK/FSK or enable Settings override."
                    )
            else:
                vbi_mod_code = select_vbi_digital_mode(norm_tape_tier, enc_mode, preset_key=p_key)

            if is_freeform and bw_high_hz is not None and float(bw_high_hz) < 9200.0 and spp_y == 1 and fps > 4.0:
                cand_f2, _, _, cand_ok2 = solve_realtime_nbsc_fps(
                    fps,
                    sr=sr,
                    width=width,
                    height=height,
                    interlace=interlace,
                    channels=channels,
                    color=bool(color),
                    chroma_div=chroma_div,
                    spp_y=2,
                    spp_c=2,
                    hs_samples=hs,
                    porch_samples=porch,
                    vs_samples=vs_samples,
                    n_tiles=n_tiles,
                    aspect_flag=aspect_flag,
                    audio_code=audio_code,
                    pal_chroma_alt=pal_alt,
                    vbi_mod_mode=vbi_mod_code,
                    embed_vitc=False,
                    allow_slow_time=True,
                    vision_vbi=bool(vision_vbi is not False and audio_code != AUDIO_CODE_SPLIT_ANALOG),
                )
                if cand_ok2 and cand_f2 + 0.05 >= fps:
                    spp_y = 2
                    spp_c = 2

            tw = width // n_tiles
            cw = max(2, tw // chroma_div)
            act_y_s = tw * spp_y
            act_c_s = (cw * spp_c) if color else 0
            nom_line_s = hs + 2 * porch + act_y_s + act_c_s
            lines_per_field_ch = max(1, (height // interlace) if is_movie else ((height // interlace) // channels))
            sub_per_field_ch = lines_per_field_ch * n_tiles
            preframe_samps = MOVIE_PREFRAME_SAMPLES if is_movie else 0
            base_field_samps = vs_samples + preframe_samps + sub_per_field_ch * nom_line_s + hs

            # Lock effective FPS <= real-time tape capacity when embedding synchronized A/V audio or in freeform/Movie RT mode
            realtime_feasible = True
            need_rt = (
                is_movie
                or (audio_code != AUDIO_CODE_NONE and audio_code != AUDIO_CODE_VBI_DATA_PACKET)
                or bool(clamp_realtime_fps)
            )
            solve_vis = (
                False
                if is_movie
                else (
                    bool(vision_vbi is not False and audio_code != AUDIO_CODE_SPLIT_ANALOG)
                    if clamp_realtime_fps
                    else bool(vision_vbi is True)
                )
            )
            if need_rt:
                if fps > 4.0 or audio_code != AUDIO_CODE_NONE or is_movie:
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
                    embed_vitc=embed_vitc,
                    allow_slow_time=bool(cfg.get("allow_slow_time", True)),
                    vision_vbi=solve_vis,
                    movie_mode=is_movie,
                )
                if not realtime_feasible:
                    print(
                        f"[!] NBSC+ note: {vbi_audio_key} on {channels}ch exceeds 48 kHz real-time "
                        f"budget; encoding slow-time archival at {fps:.2f} FPS (use Stereo or adpcm_4k for 1:1 real-time)."
                    )
            fps = max(0.25, round(float(fps), 2))
            if is_movie:
                cfg["label"] = (
                    f"NBSC+ Movie {width * 2}x{height} (tx {width}x{height}) @ {fps:g} FPS "
                    f"({'Ch1+Ch2 Detail' if eff_movie_ch2 else 'Ch1+HDR / Ch2 Aud'})"
                )
            elif is_freeform or abs(fps - requested_fps_val) > 0.05:
                cfg["label"] = f"NBSC+ {width}x{height} @ {fps:g} FPS ({'Stereo' if channels == 2 else 'Mono'})"
            n_still_rep = still_frames if still_frames is not None else (2 if interlace == 1 else max(6, interlace * 2))

            # Determine NBSC+ Vision 3-byte VBI activation (when movie_mode=True, bit-15 encodes 2.39:1 cinemascope DAR)
            if is_movie:
                eff_vision_vbi = bool(is_scope)
            elif vision_vbi is False:
                eff_vision_vbi = False
            elif vision_vbi is True:
                eff_vision_vbi = True
            elif audio_code == AUDIO_CODE_NONE:
                eff_vision_vbi = True
            elif AUDIO_CODE_SPLIT_ANALOG < audio_code < AUDIO_CODE_VBI_DATA_PACKET:
                # VBI audio embeds Vision inside existing CRC-16 audio body (0 extra samples)
                eff_vision_vbi = True
            elif audio_code == AUDIO_CODE_VBI_DATA_PACKET:
                # Enable automatically unless caller supplied full 16B custom payloads occupying bytes 10..15
                user_uses_tail = bool(
                    vbi_data_packets
                    and any(len(p) > 10 and any(b != 0 for b in bytes(p)[10:16]) for p in vbi_data_packets)
                )
                eff_vision_vbi = not user_uses_tail
            else:
                # Channel-Split analog audio: enable automatically whenever existing RT slot has >=168 samples slack
                rt_slot_chk = int(round(float(sr) / max(0.25, fps)))
                eff_vision_vbi = (rt_slot_chk - base_field_samps) >= (VISION_VBI_SAMPLES + 24)

            if eff_vision_vbi and audio_code == AUDIO_CODE_VBI_DATA_PACKET and not vbi_data_packets:
                embed_vitc = False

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
                "vision_vbi": eff_vision_vbi,
                "movie_mode": is_movie,
            }
            hdr_obj = NBSCStreamHeader.from_dict(hdr_meta)
            geom = hdr_obj.derived_geometry(sr)
            field_slot_samps = (
                hdr_obj.exact_field_slot_samples(sr)
                if hdr_obj.has_audio
                else ((geom.nom_payload_span + 24) if hdr_obj.has_vbi_data else 0)
            )

            # Setup streaming VBI anti-aliased resampler (if active)
            vbi_blk = geom.vbi_audio_block_samples
            vbi_ols: Optional[_OverlapSaveBlockFilter] = None
            vbi_filt_buf = np.empty(0, dtype=np.float64)
            vbi_filt_origin: int = 0
            vbi_aud_eof = False
            vbi_step_src = float(sr) / hdr_obj.exact_playback_fps(sr)
            if hdr_obj.is_vbi_audio and aud_pipe is not None and vbi_blk > 0:
                vbi_sr = float(hdr_obj.vbi_audio_sr_hz)
                sos_aa = sp_signal.butter(4, min(0.44 * vbi_sr, 0.44 * float(sr)), btype="lowpass", fs=sr, output="sos")
                vbi_ols = _OverlapSaveBlockFilter(
                    np,
                    lambda seg: sp_signal.sosfiltfilt(sos_aa, seg),
                    core_size=65536,
                    halo_size=4096,
                )

            def _pull_vbi_block(frame_i: int) -> Any:
                nonlocal vbi_filt_buf, vbi_filt_origin, vbi_aud_eof
                assert vbi_ols is not None and aud_pipe is not None
                step_v = vbi_step_src / float(max(1, vbi_blk))
                pos_k = (float(frame_i * vbi_blk) + np.arange(vbi_blk, dtype=np.float64)) * step_v
                need_abs = int(math.ceil(float(pos_k[-1]))) + 4
                while (vbi_filt_origin + len(vbi_filt_buf)) < need_abs and not vbi_aud_eof:
                    ac = aud_pipe.read_chunk(32768)
                    if len(ac) == 0:
                        fl = vbi_ols.flush()
                        if fl:
                            vbi_filt_buf = np.concatenate([vbi_filt_buf, *fl]) if len(vbi_filt_buf) > 0 else np.concatenate(fl)
                        vbi_aud_eof = True
                        break
                    pushed = vbi_ols.push(ac)
                    if pushed:
                        vbi_filt_buf = np.concatenate([vbi_filt_buf, *pushed]) if len(vbi_filt_buf) > 0 else np.concatenate(pushed)
                avail_abs = vbi_filt_origin + len(vbi_filt_buf)
                if avail_abs < need_abs:
                    pad_z = np.zeros(need_abs - avail_abs, dtype=np.float64)
                    vbi_filt_buf = np.concatenate([vbi_filt_buf, pad_z]) if len(vbi_filt_buf) > 0 else pad_z
                rel_pos = np.clip(pos_k - float(vbi_filt_origin), 0.0, float(max(0, len(vbi_filt_buf) - 1)))
                blk_out = np.interp(rel_pos, np.arange(len(vbi_filt_buf), dtype=np.float64), vbi_filt_buf)
                drop_n = int(math.floor(float(pos_k[-1]))) - 8 - vbi_filt_origin
                if drop_n >= 16384 and drop_n < len(vbi_filt_buf):
                    vbi_filt_buf = vbi_filt_buf[drop_n:]
                    vbi_filt_origin += drop_n
                return blk_out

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
            lead_n = len(leader_wave)
            vitc_wave = (
                np.concatenate([np.zeros(int(0.02 * sr)), cls._modulate_fsk_bits(np, pkt_bits_c0, cls.VITC_BAUD, sr=sr, amp=0.72), np.zeros(int(0.02 * sr))])
                if embed_vitc
                else None
            )

            # Precompute V-Sync pulses, Bipolar H-Sync & Porch templates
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
            br_pos = np.full(porch, -0.55, dtype=np.float64)
            wr_pos = np.full(porch, +0.55, dtype=np.float64)
            br_neg = np.full(porch, +0.55, dtype=np.float64)
            wr_neg = np.full(porch, -0.55, dtype=np.float64)

            is_hifi_sharp = (
                enc_mode != "worn_deck"
                and norm_tape_tier != "worn_portable"
                and (
                    norm_tape_tier in ("type_ii", "type_iv")
                    or (norm_tape_tier is None and spp_y == 1 and pal_alt)
                )
            )
            sigma_y = 0.16 if (is_movie and spp_y == 1) else (0.22 if is_hifi_sharp else 0.45)
            sigma_c = 0.25 if is_hifi_sharp else 0.45
            if is_hifi_sharp:
                lp_cut_hz = 14800.0 if norm_tape_tier == "type_ii" else 15500.0
            else:
                lp_cut_hz = 11700.0
            eff_low_hz = 35.0 if bw_low_hz is None else max(8.0, min(1500.0, float(bw_low_hz)))
            eff_high_hz = (
                lp_cut_hz
                if bw_high_hz is None
                else max(eff_low_hz + 500.0, min(0.475 * float(sr), float(bw_high_hz)))
            )
            if eff_low_hz >= eff_high_hz - 200.0:
                eff_low_hz = max(8.0, eff_high_hz - 500.0)
            sos_bp = sp_signal.butter(4, [eff_low_hz, eff_high_hz], btype="bandpass", fs=sr, output="sos")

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

            def _filter_video_block(seg_1d: Any) -> Any:
                bp = sp_signal.sosfiltfilt(sos_bp, seg_1d)
                if apply_eq_fn is not None and pre_pts:
                    bp = apply_eq_fn(bp, sr, pre_pts)
                abs_bp = np.abs(bp)
                over = abs_bp > 0.90
                if np.any(over):
                    bp = np.where(over, np.sign(bp) * (0.90 + 0.02 * np.tanh((abs_bp - 0.90) / 0.15)), bp)
                return bp

            vid_ols = [
                _OverlapSaveBlockFilter(np, _filter_video_block, core_size=131072, halo_size=16384)
                for _ in range(channels)
            ]
            vid_q = [_FloatBlockQueue(np) for _ in range(channels)]

            is_movie_fdm = bool(is_movie and audio_code == AUDIO_CODE_MOVIE_FDM and aud_pipe is not None)
            is_split_out = bool((not is_movie_fdm) and audio_code == AUDIO_CODE_SPLIT_ANALOG and aud_pipe is not None)
            wav_channels = 2 if is_split_out else channels
            split_ols: Optional[_OverlapSaveBlockFilter] = None
            split_q = _FloatBlockQueue(np)
            split_raw_fed: int = 0
            split_aud_eof = False
            fdm_enc: Optional[_MovieFDMEncoderStream] = None
            fdm_aud_q = _FloatBlockQueue(np)
            fdm_aud_eof = False
            fdm_aud_fade_rem = int(round(0.005 * sr))
            fdm_aud_fade_tot = max(1, fdm_aud_fade_rem)
            fdm_aud_fade_pos = 0
            fdm_leadin_n = int(round(0.02 * sr)) if is_movie_fdm else 0
            fdm_base_rem = lead_n if is_movie_fdm else 0
            if is_movie_fdm:
                fdm_meta = MOVIE_AUDIO_CODE_META[vbi_mod_code]
                fdm_pilot_hz = float(fdm_meta["pilot_hz"])
                fdm_aud_lp_hz = float(fdm_meta["audio_lp_hz"])
                fdm_vbb_hi = min(13500.0, max(6600.0, eff_high_hz - fdm_pilot_hz))
                fdm_enc = _MovieFDMEncoderStream(
                    np,
                    pilot_hz=fdm_pilot_hz,
                    audio_lp_hz=fdm_aud_lp_hz,
                    vbb_hi_hz=fdm_vbb_hi,
                    audio_gain=fdm_gain_aud,
                    sr=sr,
                )
                # Pre-fill silence matching the `fdm_leadin_n` (0.02 s) pure-pilot lead-in before Field 0
                fdm_aud_q.push_one(np.zeros(fdm_leadin_n, dtype=np.float64))
            elif is_split_out:
                sos_aud = sp_signal.butter(3, [120.0, 12000.0], btype="bandpass", fs=sr, output="sos")
                split_ols = _OverlapSaveBlockFilter(
                    np,
                    lambda seg: sp_signal.sosfiltfilt(sos_aud, seg) * split_gain_aud,
                    core_size=131072,
                    halo_size=8192,
                )
                # Track R opens with exact `lead_n` zeros matching Track L's opening leader
                split_q.push_one(np.zeros(lead_n, dtype=np.float64))

            def _pump_fdm_audio_to(need_samples: int) -> None:
                nonlocal fdm_aud_eof, fdm_aud_fade_rem, fdm_aud_fade_pos
                if not is_movie_fdm or aud_pipe is None:
                    return
                while fdm_aud_q.total_len < need_samples and not fdm_aud_eof:
                    ac = aud_pipe.read_chunk(min(32768, max(8192, need_samples - fdm_aud_q.total_len)))
                    if len(ac) == 0:
                        fdm_aud_eof = True
                        break
                    if fdm_aud_fade_rem > 0:
                        fn = min(len(ac), fdm_aud_fade_rem)
                        idx_f = np.arange(fdm_aud_fade_pos, fdm_aud_fade_pos + fn, dtype=np.float64)
                        w_f = 0.5 * (1.0 - np.cos(math.pi * idx_f / float(max(1, fdm_aud_fade_tot - 1))))
                        ac = ac.copy()
                        ac[:fn] *= w_f
                        fdm_aud_fade_pos += fn
                        fdm_aud_fade_rem -= fn
                    fdm_aud_q.push_one(ac)
                if fdm_aud_q.total_len < need_samples:
                    fdm_aud_q.push_one(np.zeros(need_samples - fdm_aud_q.total_len, dtype=np.float64))

            def _pump_split_audio_to(target_active_samples: int) -> None:
                nonlocal split_raw_fed, split_aud_eof
                if not is_split_out or split_ols is None or aud_pipe is None:
                    return
                while split_raw_fed < target_active_samples and not split_aud_eof:
                    need_s = min(32768, target_active_samples - split_raw_fed)
                    ac = aud_pipe.read_chunk(need_s)
                    if len(ac) == 0:
                        split_aud_eof = True
                        break
                    if len(ac) > (target_active_samples - split_raw_fed):
                        ac = ac[: target_active_samples - split_raw_fed]
                    split_raw_fed += len(ac)
                    split_q.push_blocks(split_ols.push(ac))
                if split_raw_fed < target_active_samples:
                    pad_n = target_active_samples - split_raw_fed
                    split_raw_fed += pad_n
                    split_q.push_blocks(split_ols.push(np.zeros(pad_n, dtype=np.float64)))

            inband_pwr_sum = 0.0
            total_pwr_sum = 0.0
            written_wav_frames = 0

            def _write_mono_stats_and_pcm(wf_out: wave.Wave_write, blk_out: Any, mono_c: Any) -> None:
                nonlocal inband_pwr_sum, total_pwr_sum, written_wav_frames
                if len(mono_c) >= 64:
                    fr_c = np.fft.rfftfreq(len(mono_c), d=1.0 / float(sr))
                    pw_c = np.abs(np.fft.rfft(mono_c)) ** 2
                    inband_lo = max(10.0, eff_low_hz * 0.8) if bw_low_hz is not None else 30.0
                    inband_hi = min(22000.0, eff_high_hz * 1.05) if bw_high_hz is not None else 12000.0
                    inband_pwr_sum += float(np.sum(pw_c[(fr_c >= inband_lo) & (fr_c <= inband_hi)]))
                    total_pwr_sum += float(np.sum(pw_c))
                pcm_blk = np.clip(np.round(blk_out * 32767.0), -32767, 32767).astype("<i2")
                wf_out.writeframes(pcm_blk.tobytes())
                written_wav_frames += len(blk_out)

            def _drain_ready_to_wav(wf_out: wave.Wave_write, force_all: bool = False) -> None:
                nonlocal fdm_base_rem
                if is_movie_fdm and fdm_enc is not None:
                    # First flush standard baseband leader (`0 .. lead_n`) directly to mono WAV
                    while fdm_base_rem > 0 and (force_all or vid_q[0].total_len > 0):
                        take_b = min(fdm_base_rem, vid_q[0].total_len, 65536)
                        if take_b <= 0:
                            break
                        b_seg = vid_q[0].pop(take_b)
                        _write_mono_stats_and_pcm(wf_out, b_seg, b_seg)
                        fdm_base_rem -= take_b

                    if fdm_base_rem == 0:
                        min_b = 1 if force_all else 16384
                        while vid_q[0].total_len >= min_b:
                            take_f = vid_q[0].total_len if force_all else min(vid_q[0].total_len, 32768)
                            v_seg = vid_q[0].pop(take_f)
                            _pump_fdm_audio_to(take_f)
                            a_seg = fdm_aud_q.pop(take_f)
                            for fb in fdm_enc.push(v_seg, a_seg):
                                _write_mono_stats_and_pcm(wf_out, fb, fb)
                        if force_all:
                            for fb in fdm_enc.flush():
                                _write_mono_stats_and_pcm(wf_out, fb, fb)
                    return

                min_vid = min(q.total_len for q in vid_q)
                avail = min(min_vid, split_q.total_len) if is_split_out else min_vid
                min_batch = 1 if force_all else 65536
                while avail >= min_batch:
                    take = avail if force_all else min(avail, 131072)
                    cols = [q.pop(take) for q in vid_q]
                    if is_split_out:
                        col_r = split_q.pop(take)
                        blk_out = np.stack([cols[0], col_r], axis=-1)
                        mono_c = cols[0]
                    elif wav_channels == 1:
                        blk_out = cols[0]
                        mono_c = cols[0]
                    else:
                        blk_out = np.stack(cols, axis=-1)
                        mono_c = cols[0]

                    _write_mono_stats_and_pcm(wf_out, blk_out, mono_c)
                    min_vid = min(q.total_len for q in vid_q)
                    avail = min(min_vid, split_q.total_len) if is_split_out else min_vid

            os.makedirs(os.path.dirname(os.path.abspath(output_wav_path)), exist_ok=True)
            n_frames = 0
            active_ch0_samples = 0
            tail_guard = max(
                int(0.15 * sr),
                max(geom.vbi_data_samples_per_ch, geom.vbi_vision_samples_per_ch) + int(0.05 * sr),
            )
            vision_enc = NBSCVisionEncoderTracker(color=bool(color)) if eff_vision_vbi else None
            vision_packets_sent: List[Tuple[int, int, int]] = []
            movie_analyzer: Optional[NBSCMovieAnalyzer] = (
                NBSCMovieAnalyzer(
                    width_tx=width,
                    height_tx=height,
                    ch2_detail=eff_movie_ch2,
                    interlace=interlace,
                    config=movie_config if isinstance(movie_config, NBSCMovieConfig) else None,
                    allow_8x6=(not is_movie_fdm),
                )
                if is_movie
                else None
            )

            with wave.open(output_wav_path, "wb") as wf:
                wf.setnchannels(wav_channels)
                wf.setsampwidth(2)
                wf.setframerate(sr)

                for ch in range(channels):
                    vid_q[ch].push_blocks(vid_ols[ch].push(leader_wave))
                    if is_movie_fdm and ch == 0 and fdm_leadin_n > 0:
                        vid_q[ch].push_blocks(vid_ols[ch].push(np.zeros(fdm_leadin_n, dtype=np.float64)))

                def _emit_encoded_frame(
                    frame_idx: int,
                    y_img: Any,
                    cb_img: Any,
                    cr_img: Any,
                    y_img_ch2: Any = None,
                    movie_hdr: Any = None,
                ) -> None:
                    nonlocal active_ch0_samples, n_frames
                    vis_meta: Optional[NBSCVisionMetadata] = None
                    if vision_enc is not None:
                        vis_meta, y_img, cb_img, cr_img = vision_enc.step_and_compand_numpy(
                            y_img, cb_img, cr_img, np
                        )
                        if len(vision_packets_sent) < 256:
                            vision_packets_sent.append(
                                (vis_meta.luma_compand, vis_meta.chroma_bias, vis_meta.region_hint)
                            )

                    fi = frame_idx % interlace
                    field_rows = list(range(fi, height, interlace))
                    vbi_waves_ch: Optional[List[List[float]]] = None
                    if vbi_ols is not None:
                        blk_slice = _pull_vbi_block(frame_idx)
                        vbi_waves_ch = encode_vbi_audio_field_waves(
                            blk_slice.tolist(),
                            audio_code,
                            channels,
                            amp=0.62,
                            vision_meta=vis_meta,
                        )

                    vbi_data_wave_arr = None
                    if hdr_obj.has_vbi_data and (vbi_data_packets or vis_meta is not None):
                        raw_u = (
                            bytes(vbi_data_packets[frame_idx % len(vbi_data_packets)])
                            if vbi_data_packets
                            else b""
                        )
                        if vis_meta is not None:
                            pkt_raw = embed_vision_in_vbi_data_payload(raw_u, vis_meta)
                        else:
                            pkt_raw = raw_u[:VBI_DATA_PAYLOAD_BYTES].ljust(VBI_DATA_PAYLOAD_BYTES, b"\x00")
                        vbi_data_wave_arr = np.asarray(
                            modulate_vbi_dpsk_packet(pkt_raw, mode=vbi_mod_code, sr=sr, amp=0.72),
                            dtype=np.float64,
                        )

                    vision_wave_arr = None
                    if (
                        vis_meta is not None
                        and geom.vbi_vision_samples_per_ch > 0
                        and vbi_waves_ch is None
                        and vbi_data_wave_arr is None
                    ):
                        vision_wave_arr = np.asarray(
                            encode_vision_vbi_wave(vis_meta, amp=0.62),
                            dtype=np.float64,
                        )

                    for ch in range(channels):
                        field_parts: List[Any] = []
                        if vitc_wave is not None and frame_idx > 0:
                            field_parts.append(vitc_wave)
                        field_parts.append(vs_waves[fi])
                        if is_movie:
                            if ch == 0 and movie_hdr is not None:
                                field_parts.append(
                                    np.asarray(
                                        encode_movie_preframe_wave(movie_hdr, spb=3 if is_movie_fdm else 2),
                                        dtype=np.float64,
                                    )
                                )
                            else:
                                field_parts.append(np.zeros(MOVIE_PREFRAME_SAMPLES, dtype=np.float64))
                            rows_ch = field_rows
                            y_src = y_img_ch2 if (ch == 1 and y_img_ch2 is not None) else y_img
                        else:
                            rows_ch = field_rows if channels == 1 else field_rows[ch::channels]
                            y_src = y_img
                        sub_idx = 0
                        for r in rows_ch:
                            for ti in range(n_tiles):
                                is_pos = (sub_idx % 2 == 0)
                                pol = 1.0 if is_pos else -1.0
                                c_phys = pal_chroma_polarity(r, ti) if pal_alt else -pol
                                x0, x1 = ti * tw, (ti + 1) * tw
                                y_up = sp_ndimage.gaussian_filter1d(np.repeat(y_src[r, x0:x1], spp_y), sigma=sigma_y)
                                field_parts.append(sync_p)
                                field_parts.append(br_pos if is_pos else br_neg)
                                field_parts.append(wr_pos if is_pos else wr_neg)
                                field_parts.append(pol * (y_up * 1.10 - 0.55))
                                if color:
                                    c_src = cb_img[r, x0:x1] if (r % 2 == 0) else cr_img[r, x0:x1]
                                    c_ds = c_src.reshape(cw, tw // cw).mean(axis=1)
                                    c_up = sp_ndimage.gaussian_filter1d(np.repeat(c_ds, spp_c), sigma=sigma_c)
                                    c_wave = c_phys * (c_up * 1.10 - 0.55)
                                    if pal_alt and len(c_wave) >= 2:
                                        c_wave[-1] = 0.0
                                    field_parts.append(c_wave)
                                sub_idx += 1
                        field_parts.append(sync_p)
                        field_written = base_field_samps
                        if vbi_waves_ch is not None and ch < len(vbi_waves_ch) and vbi_waves_ch[ch]:
                            v_arr = np.asarray(vbi_waves_ch[ch], dtype=np.float64)
                            field_parts.append(v_arr)
                            field_written += len(v_arr)
                        elif vbi_data_wave_arr is not None:
                            if ch == 0:
                                field_parts.append(vbi_data_wave_arr)
                            else:
                                field_parts.append(np.zeros(len(vbi_data_wave_arr), dtype=np.float64))
                            field_written += len(vbi_data_wave_arr)
                        elif vision_wave_arr is not None:
                            if ch == 0:
                                field_parts.append(vision_wave_arr)
                            else:
                                field_parts.append(np.zeros(len(vision_wave_arr), dtype=np.float64))
                            field_written += len(vision_wave_arr)
                        if field_slot_samps > field_written:
                            field_parts.append(np.zeros(field_slot_samps - field_written, dtype=np.float64))

                        field_arr = np.concatenate(field_parts)
                        if ch == 0:
                            active_ch0_samples += len(field_arr)
                        vid_q[ch].push_blocks(vid_ols[ch].push(field_arr))

                    if is_split_out:
                        _pump_split_audio_to(active_ch0_samples)
                    _drain_ready_to_wav(wf, force_all=False)
                    n_frames += 1

                frame_iter = cls._iter_media_rgb_frames(
                    video_path,
                    width=(2 * width) if is_movie else width,
                    height=height,
                    fps=fps,
                    is_still=bool(probe["is_still"]),
                    still_frames=n_still_rep,
                    max_duration_sec=eff_max_dur,
                    crop_filter=crop_info["filter"] if crop_info is not None else None,
                    rotate_cw90=rotated_vertical,
                    scale_flags="area" if is_movie else "bicubic",
                    deinterlace_interlaced=bool(is_movie and probe.get("interlaced_source", False)),
                    start_sec=start_sec,
                )

                for f_idx, fr in enumerate(frame_iter):
                    R, G, B = fr[:, :, 0], fr[:, :, 1], fr[:, :, 2]
                    Y_img = np.clip(0.299 * R + 0.587 * G + 0.114 * B, 0.0, 1.0)
                    Cb_img = np.clip(-0.168736 * R - 0.331264 * G + 0.5 * B + 0.5, 0.0, 1.0)
                    Cr_img = np.clip(0.5 * R - 0.418688 * G - 0.081312 * B + 0.5, 0.0, 1.0)

                    if movie_analyzer is not None:
                        m_item = movie_analyzer.push_hr_frame(f_idx, Y_img, Cb_img, Cr_img, np)
                        if m_item is not None:
                            _emit_encoded_frame(
                                int(m_item["frame_index"]),
                                m_item["Y_ch1"],
                                m_item["Cb_tx"],
                                m_item["Cr_tx"],
                                y_img_ch2=m_item["Y_ch2"],
                                movie_hdr=m_item["header"],
                            )
                    else:
                        _emit_encoded_frame(f_idx, Y_img, Cb_img, Cr_img)

                if movie_analyzer is not None:
                    for m_item in movie_analyzer.flush(np):
                        _emit_encoded_frame(
                            int(m_item["frame_index"]),
                            m_item["Y_ch1"],
                            m_item["Cb_tx"],
                            m_item["Cr_tx"],
                            y_img_ch2=m_item["Y_ch2"],
                            movie_hdr=m_item["header"],
                        )

                if n_frames <= 0:
                    raise RuntimeError(f"No video frames encoded from '{video_path}'.")

                for ch in range(channels):
                    vid_q[ch].push_blocks(vid_ols[ch].push(np.zeros(tail_guard, dtype=np.float64)))
                    vid_q[ch].push_blocks(vid_ols[ch].flush())

                max_q = max(q.total_len for q in vid_q)
                for ch in range(channels):
                    if vid_q[ch].total_len < max_q:
                        vid_q[ch].push_one(np.zeros(max_q - vid_q[ch].total_len, dtype=np.float64))

                if is_split_out and split_ols is not None:
                    _pump_split_audio_to(active_ch0_samples)
                    split_q.push_blocks(split_ols.flush())
                    target_total_r = vid_q[0].total_len
                    if split_q.total_len < target_total_r:
                        split_q.push_one(np.zeros(target_total_r - split_q.total_len, dtype=np.float64))

                _drain_ready_to_wav(wf, force_all=True)

            max_len = written_wav_frames
            r10_pct = 100.0 * inband_pwr_sum / (total_pwr_sum + 1e-12) if total_pwr_sum > 0.0 else 99.0
        finally:
            if aud_pipe is not None:
                aud_pipe.close()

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
            "output_width": hdr_obj.output_width,
            "dar_height": hdr_obj.movie_dar_height(restore_dar=True),
            "display_width": hdr_obj.display_width,
            "display_height": hdr_obj.display_height,
            "movie_mode": bool(is_movie),
            "movie_res_mode": eff_res_mode if is_movie else "auto",
            "movie_cinemascope": bool(is_scope),
            "movie_detail_ch2": bool(eff_movie_ch2),
            "movie_audio_mode": (
                eff_movie_audio if is_movie_fdm else ("silent_ch2" if eff_movie_ch2 else "none")
            ),
            "is_movie_fdm": bool(is_movie_fdm),
            "movie_mode_counts": dict(movie_analyzer.mode_counts) if movie_analyzer is not None else {},
            "movie_scene_cuts": int(movie_analyzer.scene_cuts) if movie_analyzer is not None else 0,
            "movie_avg_roi_pct": (
                round(100.0 * movie_analyzer.roi_frac_sum / max(1, movie_analyzer.frames_analyzed), 1)
                if movie_analyzer is not None
                else 0.0
            ),
            "aspect_flag": aspect_flag,
            "rotated_vertical": rotated_vertical,
            "auto_cropped": bool(crop_info is not None),
            "crop_rect": crop_info,
            "fps": fps,
            "requested_fps": round(requested_fps_val, 2),
            "fps_clamped": bool(requested_fps_val > fps + 0.05),
            "bw_low_hz": round(eff_low_hz, 1),
            "bw_high_hz": round(eff_high_hz, 1),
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
            "vision_vbi": bool(hdr_obj.vision_vbi),
            "vision_packets_sample": vision_packets_sent,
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

        # Precompute V-Sync matched normalized envelopes for field tones 0..interlace-1.
        # Centered matched-window RMS guarantees Cauchy-Schwarz <= 1.0 and avoids inflating
        # the denominator when full-white/full-black B&W active video follows V-Sync.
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
        vbi_vision_samps = int(geom_obj.vbi_vision_samples_per_ch)
        nom_payload_span = vs_samples + sub_per_field_ch * nom_line + hs + vbi_samps + vbi_data_samps + vbi_vision_samps
        field_slot_span = hdr_obj.exact_field_slot_samples(sr)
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
                inner_r = max(6, int(round(0.08 * float(vs_len_s))))
                inner_thresh = max(thresh + 0.08, 0.52)
                lo_in = max(lo_i + 3, int(round(inner_pred)) - inner_r)
                hi_in = min(hi_i - 3, int(round(inner_pred)) + inner_r + 1)
                if hi_in > lo_in:
                    ev_s = env_arr[lo_in:hi_in]
                    sc_s = sc_arr[lo_in:hi_in]
                    m_base = (sc_s >= thresh) & (rms_vs[lo_in:hi_in] >= rms_floor)
                    max_env_in = float(np.max(np.where(m_base, ev_s, 0.0))) if np.any(m_base) else 0.0
                    is_pk = (
                        (ev_s >= env_arr[lo_in - 1 : hi_in - 1])
                        & (ev_s >= env_arr[lo_in + 1 : hi_in + 1])
                        & (ev_s >= env_arr[lo_in - 3 : hi_in - 3])
                        & (ev_s >= env_arr[lo_in + 3 : hi_in + 3])
                    )
                    m_in = (
                        is_pk
                        & (sc_s >= inner_thresh)
                        & (rms_vs[lo_in:hi_in] >= rms_floor)
                        & (ev_s >= 0.86 * max_env_in)
                    )
                    if np.any(m_in):
                        return lo_in + int(np.argmax(np.where(m_in, sc_s * ev_s, -1.0)))
                prox_w = 1.0 / (1.0 + 0.005 * np.abs(np.arange(lo_i, hi_i, dtype=np.float64) - float(inner_pred)))
                return lo_i + int(np.argmax(np.where(mask, sc_arr[lo_i:hi_i] * env_arr[lo_i:hi_i] * prox_w, -1.0)))
            return lo_i + int(np.argmax(np.where(mask, sc_arr[lo_i:hi_i] * env_arr[lo_i:hi_i], -1.0)))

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

            use_tight_prior = freewheel_count == 0 and consecutive_locks >= 1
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
        ewma_dc: List[Optional[float]] = [None, None]
        ewma_blk: List[Optional[float]] = [None, None]
        ewma_wht: List[Optional[float]] = [None, None]
        ewma_ring_k: List[Optional[float]] = [None, None, None]
        ewma_step_taps: Optional[Tuple[float, ...]] = None
        vision_dec = NBSCVisionDecoderTracker(
            enabled=bool(hdr_obj.vision_vbi and not hdr_obj.is_vbi_audio and ch_idx == 0),
            color=bool(color),
        )
        line_offsets_np = np.arange(nom_line, dtype=np.float64)
        porch2_offsets_np = np.arange(2 * porch, dtype=np.float64)
        droop_ramp_unit = (line_offsets_np - float(hs + porch)) / float(max(1, nom_line))
        speed_ratios: List[float] = []
        est_stride = nom_line / speed_init
        nom_stride_base = est_stride
        stride_clamp_lo = (0.82 if comp_active else 0.90) * nom_stride_base
        stride_clamp_hi = (1.18 if comp_active else 1.10) * nom_stride_base
        local_dropouts = 0

        for f_seq, (vs_c, detected_fi, is_fw) in enumerate(vs_centers):
            ewma_dc[0] = None
            ewma_dc[1] = None
            est_stride = max(stride_clamp_lo, min(stride_clamp_hi, est_stride))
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

            # Pass 1: resample all valid tiles in the field so multi-tap seam de-ringing
            # can self-calibrate from alternating-polarity porches across the field.
            tile_entries: List[Tuple[int, int, int, float, float, float, Any]] = []
            for r_local in range(n_r):
                r_abs = rows_ch[r_local]
                for ti in range(n_tiles):
                    sub_i = r_local * n_tiles + ti
                    if sub_i + 1 >= len(tracked):
                        valid_tile[r_local, ti] = False
                        continue
                    c0, c1 = tracked[sub_i], tracked[sub_i + 1]
                    stride_nom = nom_line / max(0.45, min(2.35, speed_init))
                    stride = max(max(8.0, stride_nom * 0.78), min(stride_nom * 1.25, c1 - c0))
                    s_rate = nom_line / stride
                    line_start = c0 - (hs / 2.0) / s_rate
                    if line_start < 0 or line_start + stride >= len(rx) - 1:
                        valid_tile[r_local, ti] = False
                        continue
                    sample_idx = line_start + line_offsets_np / s_rate
                    l_tbc_i = (
                        cubic_interp_1d_numpy(rx, sample_idx)
                        if use_tier2
                        else np.interp(sample_idx, rx_idx_grid, rx)
                    )
                    tile_entries.append((r_local, ti, r_abs, s_rate, c0, c1, l_tbc_i))

            can_multitap = bool(porch >= 3 and (spp_y <= 2 or (color and spp_c <= 2)))
            if can_multitap and len(tile_entries) >= 2:
                field_taps = estimate_scanline_step_taps(
                    [ent[6] for ent in tile_entries],
                    hs,
                    porch,
                    prev_taps=ewma_step_taps,
                    n_taps=5,
                )
                if field_taps and field_taps[0] > 0.005:
                    ewma_step_taps = field_taps
            else:
                field_taps = None

            use_multitap = bool(can_multitap and field_taps is not None and len(field_taps) >= 2 and field_taps[0] > 0.005)
            do_luma_dr = bool(spp_y <= 2 and act_y >= 6 and use_multitap)
            do_chroma_dr = bool(color and spp_c <= 2 and act_c >= 6 and act_y >= 6 and use_multitap)

            prepared_entries: List[Tuple[int, int, int, float, float, float, Any, float, float, float]] = []
            for r_local, ti, r_abs, s_rate, c0, c1, l_tbc_i in tile_entries:
                v_blk_init, v_wht_init = measure_porch_pair_stdlib(l_tbc_i, hs, porch, comp_active=comp_active)
                if use_multitap:
                    l_pre, v_blk_raw, v_wht_raw = dering_scanline_multitap_numpy(
                        l_tbc_i, hs, porch, act_y, act_c if color else 0,
                        v_blk_init, v_wht_init, field_taps,
                        do_luma=do_luma_dr, do_chroma=do_chroma_dr, pal_end_zero=pal_alt,
                    )
                else:
                    l_pre, v_blk_raw, v_wht_raw = l_tbc_i, v_blk_init, v_wht_init
                act_slice = l_pre[hs + 2 * porch :]
                act_rms = float(np.sqrt(np.mean(act_slice * act_slice)))
                prepared_entries.append((r_local, ti, r_abs, s_rate, c0, c1, l_pre, v_blk_raw, v_wht_raw, act_rms))

            n_prep = len(prepared_entries)
            for p_idx_e, (r_local, ti, r_abs, s_rate, c0, c1, l_pre, v_blk_raw, v_wht_raw, act_rms) in enumerate(prepared_entries):
                sub_i = r_local * n_tiles + ti
                c_pal_neg = pal_alt and pal_chroma_same_as_luma(r_abs, ti, sub_i)
                span = v_wht_raw - v_blk_raw
                med_span = float(np.median(span_hist[-48:])) if len(span_hist) >= 6 else abs(span)
                is_dropout = abs(span) < doc_ratio * max(med_span, 0.14)
                if is_dropout:
                    valid_tile[r_local, ti] = False
                    continue

                speed_ratios.append(s_rate)
                span_hist.append(abs(span))
                if len(span_hist) > 96:
                    del span_hist[:-48]
                rms_hist.append(act_rms)
                if len(rms_hist) > 96:
                    del rms_hist[:-48]

                v_blk, v_wht, span_eff, dc_cur = clamp_scanline_back_porch(
                    v_blk_raw,
                    v_wht_raw,
                    med_span,
                    ewma_dc,
                    porch_blend=span_blend,
                    ewma_blk=ewma_blk,
                    ewma_wht=ewma_wht,
                )

                d_dc_y = 0.0
                used_adj = False
                if p_idx_e + 1 < n_prep:
                    nr_l, nti, _nra, _nsr, _nc0, _nc1, _nlp, nvb, nvw, _nrms = prepared_entries[p_idx_e + 1]
                    if (nr_l * n_tiles + nti) == (sub_i + 1) and abs(nvw - nvb) >= doc_ratio * max(med_span, 0.14):
                        d_dc_y = estimate_intraline_droop_step(
                            dc_cur, span_eff, nvb, nvw, med_span, dc_prev=ewma_dc[1]
                        )
                        used_adj = True
                if not used_adj and not use_multitap:
                    next_p_start = c1 + (hs / 2.0) / s_rate
                    if next_p_start >= 0.0 and next_p_start + (2.0 * porch) / s_rate < len(rx) - 1:
                        p_idx = next_p_start + porch2_offsets_np / s_rate
                        p_next = cubic_interp_1d_numpy(rx, p_idx) if use_tier2 else np.interp(p_idx, rx_idx_grid, rx)
                        vb_n, vw_n = measure_porch_pair_stdlib(p_next, 0, porch, comp_active=comp_active)
                        d_dc_y = estimate_intraline_droop_step(
                            dc_cur, span_eff, vb_n, vw_n, med_span, dc_prev=ewma_dc[1]
                        )

                if not use_multitap:
                    k0_r, k1_r, k3_r = estimate_porch_step_ring_coeffs(
                        l_pre, hs, porch, v_blk, v_wht, ewma_k=ewma_ring_k
                    )
                    dr_y_flag = bool(spp_y <= 2 and act_y >= 6 and (k0_r > 0.005 or abs(k1_r) > 0.005))
                    dr_c_flag = bool(color and spp_c <= 2 and act_c >= 6 and act_y >= 6 and (k0_r > 0.005 or abs(k1_r) > 0.005))
                    l_work = dering_scanline_seams_numpy(
                        l_pre, hs, porch, act_y, act_c if color else 0, v_blk, v_wht, k0_r, k1_r, k3_r,
                        do_luma=dr_y_flag, do_chroma=dr_c_flag,
                    )
                else:
                    dr_y_flag, dr_c_flag = do_luma_dr, do_chroma_dr
                    l_work = l_pre

                x0, x1 = ti * tw, (ti + 1) * tw
                y_act = l_work[hs + 2 * porch : hs + 2 * porch + act_y]
                if d_dc_y != 0.0:
                    y_act = y_act - d_dc_y * droop_ramp_unit[hs + 2 * porch : hs + 2 * porch + act_y]
                y_s = np.clip((y_act - v_blk) / span_eff, 0.0, 1.0)
                if spp_y == 3:
                    y_m = y_s[: tw * 3].reshape((tw, 3))
                    y_px = 0.25 * y_m[:, 0] + 0.50 * y_m[:, 1] + 0.25 * y_m[:, 2]
                    if tw >= 4:
                        y_px[0] = 0.25 * y_m[0, 2] + 0.75 * y_px[1]
                        y_px[-1] = 0.35 * y_m[-1, 0] + 0.65 * y_px[-2]
                    Y_out[r_local, x0:x1] = apply_shadow_floor_toe_numpy(y_px, np)
                elif spp_y > 3:
                    y_m = y_s[: tw * spp_y].reshape((tw, spp_y))
                    y_px = y_m[:, 1:-1].mean(axis=1)
                    if tw >= 4:
                        y_px[0] = 0.25 * y_m[0, -1] + 0.75 * y_px[1]
                        y_px[-1] = 0.35 * y_m[-1, 0] + 0.65 * y_px[-2]
                    Y_out[r_local, x0:x1] = apply_shadow_floor_toe_numpy(y_px, np)
                else:
                    yc = (np.arange(tw) * spp_y + spp_y // 2).astype(int)
                    y_px = y_s[yc].copy()
                    if spp_y == 1 and tw >= 4 and not dr_y_flag:
                        if pal_alt and not comp_active:
                            # Adaptive seam guard: damp porch/chroma step bleed on flat bars while
                            # preserving crisp 1px/2px horizontal detail on active edges.
                            w0 = 0.72 if abs(float(y_px[1]) - float(y_px[2])) < 0.10 else 0.15
                            w1 = 0.72 if abs(float(y_px[-2]) - float(y_px[-3])) < 0.10 else 0.15
                            y_px[0] = (1.0 - w0) * y_px[0] + w0 * y_px[1]
                            y_px[-1] = (1.0 - w1) * y_px[-1] + w1 * y_px[-2]
                        else:
                            y_px[0] = 0.50 * y_px[0] + 0.50 * y_px[1]
                            y_px[-1] = 0.50 * y_px[-1] + 0.50 * y_px[-2]
                    Y_out[r_local, x0:x1] = apply_shadow_floor_toe_numpy(y_px, np)

                if color and act_c > 0:
                    c_act = l_work[hs + 2 * porch + act_y : nom_line]
                    if d_dc_y != 0.0:
                        c_act = c_act - d_dc_y * droop_ramp_unit[hs + 2 * porch + act_y : nom_line]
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
                            if not dr_c_flag:
                                c_px[0] = c_px[1]
                            c_px[-2] = c_px[-3]
                            c_px[-1] = c_px[-3]
                        elif cw >= 4:
                            if not dr_c_flag:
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
            elif ch_idx == 0 and hdr_obj.has_vbi_data and vbi_data_samps > 0 and tracked:
                vbi_start = tracked[-1] + (hs / 2.0) / f_spd_safe
                s_idx = np.clip(vbi_start + np.arange(vbi_data_samps, dtype=np.float64) / f_spd_safe, 0.0, float(max(0, len(rx) - 1)))
                v_seg = cubic_interp_1d_numpy(rx, s_idx) if use_tier2 else np.interp(s_idx, rx_idx_grid, rx)
                d_res = demodulate_vbi_dpsk_packet(
                    v_seg.tolist(),
                    VBI_DATA_PAYLOAD_BYTES,
                    mode=hdr_obj.vbi_mod_mode,
                    sr=sr,
                    speed_hint=1.0,
                )
                if vbi_data_out is not None:
                    vbi_data_out.append(d_res)
                if vision_dec.enabled:
                    v_ext = extract_vision_from_vbi_data_payload(d_res[0]) if d_res[1] else None
                    v_act = vision_dec.update(v_ext, bool(d_res[1] and v_ext is not None))
                    Y_out, C_out = vision_dec.decompand_field_rows(Y_out, C_out, rows_ch, H, v_act, np_mod=np)
            elif vision_dec.enabled and vbi_vision_samps > 0 and tracked:
                vbi_start = tracked[-1] + (hs / 2.0) / f_spd_safe
                s_idx = np.clip(vbi_start + np.arange(vbi_vision_samps, dtype=np.float64) / f_spd_safe, 0.0, float(max(0, len(rx) - 1)))
                v_seg = cubic_interp_1d_numpy(rx, s_idx) if use_tier2 else np.interp(s_idx, rx_idx_grid, rx)
                v_rx, v_ok = decode_vision_vbi_wave(v_seg.tolist())
                v_act = vision_dec.update(v_rx, v_ok)
                Y_out, C_out = vision_dec.decompand_field_rows(Y_out, C_out, rows_ch, H, v_act, np_mod=np)

            records.append((fi, rows_ch, Y_out, C_out, valid_tile))
            field_quality.append((is_fw, is_dead))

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
                "-r", f"{fps:.6f}",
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
                "-r", f"{fps:.6f}",
                "-i", "-",
                "-c:v", "libx264", "-preset", "fast", "-crf", str(int(crf)),
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                output_mp4_path,
            ]
        enc = subprocess.run(out_cmd, input=raw_video, capture_output=True, timeout=60)
        if enc.returncode != 0 or not os.path.isfile(output_mp4_path):
            raise RuntimeError(f"ffmpeg failed writing decoded NBSC MP4: {enc.stderr.decode(errors='replace')}")

    @classmethod
    def process_split_track_r_audio(cls, seg_r_in: Any, sr: int) -> Tuple[Any, float]:
        """
        Condition Channel-Split Track R audio on decode:
          1. 40 Hz 2nd-order zero-phase Butterworth high-pass (the encoder already applies the 120 Hz
             HPF; a second ~115 Hz pass would eat kick/bass body, ~10 dB of SNR on drum material).
          2. Bounded peak AGC (`<= 2.4x`, floor `0.22`) avoids over-boosting dead/crosstalk-only passages.
          3. Adaptive quiet-gap expander: the stationary sync-buzz floor is estimated as the 15th
             percentile of the 18 ms RMS envelope; the gate threshold is `1.3x` that floor (capped at
             `0.042`), so clean tracks (floor ~ 0) are left untouched while bled tracks have their
             buzz-only gaps pulled down by at most ~26 dB (never fully muted).
        Returns `(gated_samples_f64, agc_gain)`.
        """
        np, sp_signal, sp_ndimage = cls._ensure_deps()
        seg_r = np.asarray(seg_r_in, dtype=np.float64)
        if len(seg_r) < 32:
            return seg_r, 1.0
        sos_hp = sp_signal.butter(2, 40.0, btype="highpass", fs=sr, output="sos")
        seg_hp = sp_signal.sosfiltfilt(sos_hp, seg_r)
        pk_r = float(np.max(np.abs(seg_hp))) + 1e-9
        gain_r = min(2.4, 0.82 / max(pk_r, 0.22))

        w_rms = max(64, int(round(0.018 * float(sr))))
        kern_g = np.ones(w_rms, dtype=np.float64) / float(w_rms)
        pad_g = w_rms // 2 + 1
        sq_pad = np.pad(seg_hp * seg_hp, (pad_g, pad_g), mode="edge")  # no zero-padded edge droop
        env_r = np.sqrt(np.maximum(1e-12, np.convolve(sq_pad, kern_g, mode="same")[pad_g:-pad_g]))
        floor_est = float(np.percentile(env_r, 15))
        gate_thr = min(0.042, max(0.0008, 1.30 * floor_est))
        ratio = np.minimum(1.0, env_r / gate_thr)
        raw_gate = np.where(env_r >= gate_thr, 1.0, np.maximum(0.05, ratio ** 3.0))
        # Open the gate ~10 ms early/late (max-dilate) so hit onsets and decay tails are never clipped
        raw_gate = sp_ndimage.maximum_filter1d(raw_gate, size=max(3, int(round(0.012 * float(sr)))))
        w_sm = max(32, int(round(0.010 * float(sr))))
        kern_sm = np.ones(w_sm, dtype=np.float64) / float(w_sm)
        pad_s = w_sm // 2 + 1
        smooth_gate = np.convolve(np.pad(raw_gate, (pad_s, pad_s), mode="edge"), kern_sm, mode="same")[pad_s:-pad_s]
        return seg_hp * smooth_gate, gain_r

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
    def _stream_split_track_r_to_wav(
        cls,
        wav_path: str,
        a0_48k: int,
        a1_48k: int,
        target_aud_samples: int,
        out_wav_path: str,
    ) -> bool:
        """
        Two-pass bounded O(1)-memory Channel-Split Track R conditioner & resampler.
        Matches `process_split_track_r_audio` (`40 Hz` zero-phase HPF + bounded peak AGC +
        adaptive P15 quiet-gap sync-buzz expander) using overlap-save blocks (`< 6 MB` RAM)
        and writes PCM16 directly to `out_wav_path`.
        """
        np, sp_signal, sp_ndimage = cls._ensure_deps()
        from Reely_Core.NBSC_Plus.nbsc_live import _ChunkedWavChannelStream

        sr = cls.SAMPLE_RATE
        n_span = int(a1_48k) - int(a0_48k)
        n_dst = max(1, int(target_aud_samples))
        if n_span < 32:
            return False

        sos_hp = sp_signal.butter(2, 40.0, btype="highpass", fs=sr, output="sos")
        w_rms = max(64, int(round(0.018 * float(sr))))
        kern_g = np.ones(w_rms, dtype=np.float64) / float(w_rms)
        pad_g = w_rms // 2 + 1
        dil_sz = max(3, int(round(0.012 * float(sr))))
        w_sm = max(32, int(round(0.010 * float(sr))))
        kern_sm = np.ones(w_sm, dtype=np.float64) / float(w_sm)
        pad_s = w_sm // 2 + 1

        # Pass 1: streaming 40 Hz HPF peak & 18 ms RMS histogram scan
        pk_r = 0.0
        rms_blocks: List[float] = []
        rms_tail = np.zeros(0, dtype=np.float64)
        n_true = 0
        hp_ols = _OverlapSaveBlockFilter(
            np,
            lambda b: sp_signal.sosfiltfilt(sos_hp, b),
            core_size=131072,
            halo_size=8192,
        )
        with _ChunkedWavChannelStream(wav_path, pre_filter_fn=None, np_mod=np) as st1:
            if st1.n_ch < 2:
                return False
            st1.seek_48k(max(0, int(a0_48k)))
            rem = n_span
            while rem > 0:
                ch_b = st1.read_chunk(min(32768, rem))
                if not ch_b[0] or len(ch_b) < 2:
                    break
                r_arr = np.asarray(ch_b[1], dtype=np.float64)
                rem -= len(r_arr)
                n_true += len(r_arr)
                for hp_blk in hp_ols.push(r_arr):
                    if len(hp_blk) == 0:
                        continue
                    b_pk = float(np.max(np.abs(hp_blk)))
                    if b_pk > pk_r:
                        pk_r = b_pk
                    comb = hp_blk if len(rms_tail) == 0 else np.concatenate([rms_tail, hp_blk])
                    n_w = len(comb) // w_rms
                    if n_w > 0:
                        mat = comb[: n_w * w_rms].reshape((n_w, w_rms))
                        r_vals = np.sqrt(np.maximum(1e-12, np.mean(mat * mat, axis=1)))
                        rms_blocks.extend(r_vals.tolist())
                        if len(rms_blocks) > 131072:
                            rms_blocks = rms_blocks[::2]
                        rms_tail = comb[n_w * w_rms :]
                    else:
                        rms_tail = comb
            for hp_blk in hp_ols.flush():
                if len(hp_blk) == 0:
                    continue
                b_pk = float(np.max(np.abs(hp_blk)))
                if b_pk > pk_r:
                    pk_r = b_pk
                comb = hp_blk if len(rms_tail) == 0 else np.concatenate([rms_tail, hp_blk])
                n_w = len(comb) // w_rms
                if n_w > 0:
                    mat = comb[: n_w * w_rms].reshape((n_w, w_rms))
                    r_vals = np.sqrt(np.maximum(1e-12, np.mean(mat * mat, axis=1)))
                    rms_blocks.extend(r_vals.tolist())
                    rms_tail = comb[n_w * w_rms :]
                else:
                    rms_tail = comb

        if n_true < 32:
            return False

        gain_r = min(2.4, 0.82 / max(pk_r + 1e-9, 0.22))
        floor_est = float(np.percentile(np.asarray(rms_blocks, dtype=np.float64), 15)) if rms_blocks else 0.0
        gate_thr = min(0.042, max(0.0008, 1.30 * floor_est))
        del rms_blocks, rms_tail

        def _cond_win(win_arr: Any) -> Any:
            seg_hp = sp_signal.sosfiltfilt(sos_hp, win_arr)
            sq_pad = np.pad(seg_hp * seg_hp, (pad_g, pad_g), mode="edge")
            env_r = np.sqrt(np.maximum(1e-12, np.convolve(sq_pad, kern_g, mode="same")[pad_g:-pad_g]))
            ratio = np.minimum(1.0, env_r / gate_thr)
            raw_gate = np.where(env_r >= gate_thr, 1.0, np.maximum(0.05, ratio ** 3.0))
            raw_gate = sp_ndimage.maximum_filter1d(raw_gate, size=dil_sz)
            sm_gate = np.convolve(np.pad(raw_gate, (pad_s, pad_s), mode="edge"), kern_sm, mode="same")[pad_s:-pad_s]
            return seg_hp * sm_gate

        # Pass 2: overlap-save conditioning + streaming linear resample -> PCM16 WAV
        cond_ols = _OverlapSaveBlockFilter(np, _cond_win, core_size=131072, halo_size=16384)
        step_src = float(max(0, n_true - 1)) / float(max(1, n_dst - 1))
        apply_soft = abs(float(gain_r) - 1.0) > 1e-4
        inv_tanh = 1.0 / math.tanh(1.15)
        dst_k = 0
        buf_base = 0
        cur_buf = np.zeros(0, dtype=np.float64)
        wrote_any = False

        def _emit_from_cur(awf_obj: wave.Wave_write, is_final: bool) -> None:
            nonlocal dst_k, buf_base, cur_buf, wrote_any
            if dst_k >= n_dst or len(cur_buf) == 0:
                return
            max_avail = buf_base + len(cur_buf) - 1
            if step_src <= 1e-12:
                k_end = n_dst if is_final else 0
            elif is_final:
                k_end = n_dst
            else:
                if float(max_avail) < float(dst_k) * step_src + 1.0:
                    return
                k_end = min(n_dst, int(math.floor((float(max_avail) - 1e-9) / step_src)) + 1)
            if k_end <= dst_k:
                return
            pos_g = np.arange(dst_k, k_end, dtype=np.float64) * step_src
            pos_l = np.clip(pos_g - float(buf_base), 0.0, float(max(0, len(cur_buf) - 1)))
            i0 = np.floor(pos_l).astype(np.int64)
            i1 = np.minimum(len(cur_buf) - 1, i0 + 1)
            frac = pos_l - i0
            vals = cur_buf[i0] * (1.0 - frac) + cur_buf[i1] * frac
            if apply_soft:
                vals = np.tanh(vals * (gain_r * 1.15)) * inv_tanh
            pcm = np.clip(np.round(vals * 32767.0), -32767, 32767).astype("<i2")
            awf_obj.writeframes(pcm.tobytes())
            wrote_any = True
            dst_k = k_end
            if dst_k < n_dst and len(cur_buf) > 4:
                next_need = int(math.floor(float(dst_k) * step_src)) - buf_base
                drop = max(0, min(len(cur_buf) - 2, next_need))
                if drop > 4096:
                    cur_buf = cur_buf[drop:]
                    buf_base += drop

        with wave.open(out_wav_path, "wb") as awf:
            awf.setnchannels(1)
            awf.setsampwidth(2)
            awf.setframerate(sr)
            with _ChunkedWavChannelStream(wav_path, pre_filter_fn=None, np_mod=np) as st2:
                st2.seek_48k(max(0, int(a0_48k)))
                rem2 = n_true
                while rem2 > 0:
                    ch_b2 = st2.read_chunk(min(32768, rem2))
                    if not ch_b2[0] or len(ch_b2) < 2:
                        break
                    r_arr2 = np.asarray(ch_b2[1], dtype=np.float64)
                    rem2 -= len(r_arr2)
                    for c_blk in cond_ols.push(r_arr2):
                        if len(c_blk) > 0:
                            cur_buf = c_blk if len(cur_buf) == 0 else np.concatenate([cur_buf, c_blk])
                            _emit_from_cur(awf, is_final=False)
                for c_blk in cond_ols.flush():
                    if len(c_blk) > 0:
                        cur_buf = c_blk if len(cur_buf) == 0 else np.concatenate([cur_buf, c_blk])
                        _emit_from_cur(awf, is_final=False)
                _emit_from_cur(awf, is_final=True)

        return wrote_any

    @classmethod
    def decode_nbsc_wav_to_mp4(
        cls,
        wav_path: str,
        output_mp4_path: str,
        compensation: Optional[Any] = None,
        tbc_tier: str = "tier2_frac_phase",
        demuffle_eq: bool = False,
        movie_restore_dar: bool = True,
        movie_v2_crt: bool = True,
    ) -> Dict[str, Any]:
        """
        Demodulate an NBSC v2 (or legacy NBSC v1) WAV back into a playable MP4
        using a true O(1)-memory streaming pipeline (`< 200 MB` RSS on multi-hour tapes).
        Auto-detects framing from the Hamming(7,4)+CRC-16 leader or mid-tape VITC,
        and falls back cleanly to pure-stdlib decoding when NumPy/SciPy are absent.
        """
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg is required to write decoded NBSC video.")

        from Reely_Core.NBSC_Plus.nbsc_live import (
            NBSCStreamDecoder,
            _ChunkedWavChannelStream,
            _NBSCNoV2HeaderError,
        )

        try:
            np, sp_signal, _ = cls._ensure_deps()
            has_scipy = True
        except ImportError:
            np = None
            sp_signal = None
            has_scipy = False

        comp_active = bool(compensation is not None and getattr(compensation, "active", False))
        pre_filter_fn: Optional[Callable[[Any, int], Any]] = None
        if has_scipy and np is not None and sp_signal is not None:
            de_pts: Tuple[Tuple[float, float], ...] = ()
            hpf_cut = 0.0
            has_cal_eq = False
            if comp_active:
                raw_de = getattr(compensation, "de_emphasis_db", None)
                hpf_cut = float(getattr(compensation, "hpf_cutoff_hz", 0.0) or 0.0)
                if isinstance(raw_de, dict):
                    de_pts = tuple(sorted((float(k), float(v)) for k, v in raw_de.items()))
                elif raw_de:
                    de_pts = tuple((float(p[0]), float(p[1])) for p in raw_de)
                has_cal_eq = any(abs(v) > 0.25 for _f, v in de_pts) or (hpf_cut > 36.0)

            if has_cal_eq or demuffle_eq:
                from Reely_Core.audio.deck_calibration import apply_eq_curve_numpy

                max_pos_db = max((float(v) for _f, v in de_pts if float(v) > 0.0), default=0.0)
                cal_scale = min(1.0, 0.90 / (10.0 ** (max_pos_db / 20.0)))
                dm_sos_cache: Dict[int, Tuple[Any, Any]] = {}

                def _get_dm_sos(sr_val: int) -> Tuple[Any, Any]:
                    sr_i = max(8000, int(sr_val))
                    pair = dm_sos_cache.get(sr_i)
                    if pair is None:
                        pair = (
                            sp_signal.butter(2, 160.0, btype="highpass", fs=float(sr_i), output="sos"),
                            sp_signal.butter(1, 2200.0, btype="highpass", fs=float(sr_i), output="sos"),
                        )
                        dm_sos_cache[sr_i] = pair
                    return pair

                def _pre_eq(sig_arr: Any, sr_val: int) -> Any:
                    y = sig_arr
                    if has_cal_eq:
                        y = apply_eq_curve_numpy(
                            y, sr_val, de_pts, hpf_hz=hpf_cut, normalize_peak=False
                        ) * cal_scale
                    if demuffle_eq:
                        sos_dm_hp, sos_dm_hs = _get_dm_sos(sr_val)
                        x_hp = sp_signal.sosfiltfilt(sos_dm_hp, y)
                        y = (x_hp + 1.2 * sp_signal.sosfiltfilt(sos_dm_hs, x_hp)) * 0.68
                    return y

                pre_filter_fn = _pre_eq

        out_abs = os.path.abspath(output_mp4_path)
        out_dir = os.path.dirname(out_abs)
        os.makedirs(out_dir, exist_ok=True)

        fd_v, tmp_vid_mp4 = tempfile.mkstemp(prefix=".nbsc_vid_", suffix=".mp4", dir=out_dir)
        os.close(fd_v)
        fd_e, tmp_vid_err = tempfile.mkstemp(prefix="nbsc_ffenc_err_", suffix=".log")
        os.close(fd_e)
        tmp_aud_wav: Optional[str] = None
        tmp_aud_wf: Optional[wave.Wave_write] = None
        vid_proc: Optional[subprocess.Popen] = None
        vid_err_fh: Optional[Any] = None
        stream_out_w = 0
        stream_out_h = 0
        has_inline_audio = False
        is_vfps_stream = False
        vfps_cum_aud_samps = 0
        vfps_written = 0
        vfps_cfr = 60.0

        def _on_decoded_frame(fr: Any) -> None:
            nonlocal vid_proc, vid_err_fh, tmp_aud_wav, tmp_aud_wf
            nonlocal stream_out_w, stream_out_h, has_inline_audio
            nonlocal is_vfps_stream, vfps_cum_aud_samps, vfps_written

            meta_d = getattr(fr, "movie_v2_meta", None) or {}
            if vid_proc is None:
                is_vfps_stream = bool(meta_d.get("variable_fps", False) or ("transport_mode" in meta_d))
                stream_out_w = fr.width if fr.width % 2 == 0 else fr.width - 1
                stream_out_h = fr.height if fr.height % 2 == 0 else fr.height - 1
                vid_err_fh = open(tmp_vid_err, "wb")
                v_fps_arg = f"{vfps_cfr:.6f}" if is_vfps_stream else f"{fr.fps:.6f}"
                v_cmd = [
                    ffmpeg, "-nostdin", "-y", "-v", "error",
                    "-f", "rawvideo", "-pix_fmt", "rgb24",
                    "-s", f"{stream_out_w}x{stream_out_h}",
                    "-r", v_fps_arg,
                    "-i", "-",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "16", "-bf", "0",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                    tmp_vid_mp4,
                ]
                vid_proc = subprocess.Popen(
                    v_cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=vid_err_fh,
                    bufsize=max(65536, stream_out_w * stream_out_h * 4),
                )

            rgb = fr.rgb_bytes
            if (stream_out_w, stream_out_h) != (fr.width, fr.height):
                in_stride = fr.width * 3
                out_stride = stream_out_w * 3
                rgb = b"".join(
                    rgb[r_i * in_stride : r_i * in_stride + out_stride]
                    for r_i in range(stream_out_h)
                )
            if vid_proc.stdin is not None:
                if is_vfps_stream:
                    fr_sr = max(1, int(meta_d.get("sample_rate", cls.SAMPLE_RATE)))
                    n_s = (len(fr.audio_pcm_48k) // 2) if fr.audio_pcm_48k else int(meta_d.get("field_samples_actual", 0))
                    if n_s <= 0:
                        n_s = max(1, int(round(float(fr_sr) / max(0.25, float(fr.fps)))))
                    vfps_cum_aud_samps += int(n_s)
                    target_cfr = int(round((float(vfps_cum_aud_samps) / float(fr_sr)) * vfps_cfr))
                    if vfps_written == 0:
                        target_cfr = max(1, target_cfr)
                    n_rep = max(0, target_cfr - vfps_written)
                    for _ in range(n_rep):
                        vid_proc.stdin.write(rgb)
                    vfps_written += n_rep
                else:
                    vid_proc.stdin.write(rgb)

            if fr.audio_pcm_48k:
                fr_sr_w = max(1, int(meta_d.get("sample_rate", cls.SAMPLE_RATE)))
                if tmp_aud_wf is None:
                    fd_a, tmp_aud_wav = tempfile.mkstemp(prefix="nbsc_dec_aud_", suffix=".wav")
                    os.close(fd_a)
                    tmp_aud_wf = wave.open(tmp_aud_wav, "wb")
                    tmp_aud_wf.setnchannels(1)
                    tmp_aud_wf.setsampwidth(2)
                    tmp_aud_wf.setframerate(fr_sr_w)
                tmp_aud_wf.writeframes(fr.audio_pcm_48k)
                has_inline_audio = True

        try:
            try:
                hdr_obj, stats = NBSCStreamDecoder.stream_decode_wav(
                    wav_path,
                    _on_decoded_frame,
                    compensation=compensation,
                    pre_filter_fn=pre_filter_fn,
                    tbc_tier=tbc_tier,
                    skip_live_split_audio=has_scipy,
                    movie_restore_dar=bool(movie_restore_dar),
                    enable_crt_v2=bool(movie_v2_crt),
                )
            except _NBSCNoV2HeaderError:
                if not has_scipy or np is None:
                    raise
                # Legacy NBSC v1 fallback (bounded to <= 120s so corrupt huge WAVs cannot OOM)
                with _ChunkedWavChannelStream(wav_path, pre_filter_fn=None, np_mod=np) as st_v1:
                    max_v1 = min(st_v1.total_est_48k, int(120.0 * cls.SAMPLE_RATE))
                    ch_v1 = st_v1._read_raw_up_to(max_v1)
                    if not ch_v1 or not ch_v1[0]:
                        raise RuntimeError("Invalid PCM16 WAV input for NBSC decoder.")
                    if len(ch_v1) == 1:
                        mono_v1 = np.asarray(ch_v1[0], dtype=np.float64)
                    else:
                        mono_v1 = np.mean(np.asarray(ch_v1, dtype=np.float64), axis=0)
                return cls._decode_legacy_v1_nbsc(mono_v1, cls.SAMPLE_RATE, output_mp4_path)

            if tmp_aud_wf is not None:
                tmp_aud_wf.close()
                tmp_aud_wf = None

            if vid_proc is not None:
                if vid_proc.stdin is not None:
                    try:
                        vid_proc.stdin.close()
                    except Exception:
                        pass
                    vid_proc.stdin = None
                rc_v = vid_proc.wait()
                vid_proc = None
                if vid_err_fh is not None:
                    vid_err_fh.close()
                    vid_err_fh = None
                if rc_v != 0 or not os.path.isfile(tmp_vid_mp4):
                    err_txt = ""
                    if os.path.isfile(tmp_vid_err):
                        with open(tmp_vid_err, "rb") as ef:
                            err_txt = ef.read().decode(errors="replace")
                    raise RuntimeError(f"ffmpeg failed writing decoded NBSC MP4: {err_txt}")

            n_frames_dec = int(stats.get("frames_decoded", 0))
            eff_out_sr = max(1, int(stats.get("sample_rate", cls.SAMPLE_RATE)))
            mux_fps = hdr_obj.exact_playback_fps(eff_out_sr) if hdr_obj.has_audio else hdr_obj.fps
            has_final_audio = has_inline_audio

            # Offline zero-phase Channel-Split Track R conditioning when SciPy is available
            if (
                has_scipy
                and hdr_obj.is_split_audio
                and int(stats.get("wav_channels", 1)) >= 2
                and n_frames_dec > 0
            ):
                target_aud_samples = max(
                    1,
                    int(round((float(n_frames_dec) / max(0.25, mux_fps)) * float(eff_out_sr))),
                )
                a0_s = max(0, int(stats.get("split_a0_48k", stats.get("data_start_48k", 0))))
                a1_s = int(stats.get("split_a1_48k", 0))
                wav_tot = int(stats.get("wav_total_48k", 0))
                if a1_s <= a0_s + 32:
                    avg_s = max(0.80, float(stats.get("avg_speed_ratio", 1.0)))
                    a1_s = min(wav_tot, a0_s + int(round(target_aud_samples / avg_s)))
                if a1_s > a0_s + 32:
                    fd_sa, tmp_aud_wav = tempfile.mkstemp(prefix="nbsc_mp4_aud_", suffix=".wav")
                    os.close(fd_sa)
                    has_final_audio = cls._stream_split_track_r_to_wav(
                        wav_path, a0_s, a1_s, target_aud_samples, tmp_aud_wav
                    )

            if has_final_audio and tmp_aud_wav and os.path.isfile(tmp_aud_wav):
                mux_cmd = [
                    ffmpeg, "-nostdin", "-y", "-v", "error",
                    "-i", tmp_vid_mp4,
                    "-i", tmp_aud_wav,
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy",
                    "-c:a", "aac", "-b:a", "128k",
                    "-movflags", "+faststart",
                    out_abs,
                ]
                mux_res = subprocess.run(mux_cmd, capture_output=True)
                if mux_res.returncode != 0 or not os.path.isfile(out_abs):
                    raise RuntimeError(
                        f"ffmpeg failed muxing NBSC MP4 audio: {mux_res.stderr.decode(errors='replace')}"
                    )
            else:
                os.replace(tmp_vid_mp4, out_abs)

            eff_channels = max(1, min(int(hdr_obj.channels), int(stats.get("wav_channels", 1))))
            return {
                "ok": True,
                "version": 2,
                "mp4_path": output_mp4_path,
                "preset": "nbsc_v2",
                "preset_label": f"NBSC v2 ({stream_out_w}x{stream_out_h} @ {hdr_obj.fps:g} FPS, {hdr_obj.interlace}:1 Int)",
                "width": stream_out_w,
                "height": stream_out_h,
                "fps": hdr_obj.fps,
                "color": hdr_obj.color,
                "interlace": hdr_obj.interlace,
                "channels": eff_channels,
                "aspect_flag": hdr_obj.aspect_flag,
                "aspect_label": hdr_obj.aspect_label,
                "auto_rotated_upright": hdr_obj.is_rotated_vertical,
                "has_audio": bool(has_final_audio),
                "audio_label": hdr_obj.audio_label,
                "tbc_tier": tbc_tier if has_scipy else "tier2_frac_phase",
                "pal_chroma_alt": hdr_obj.pal_chroma_alt,
                "vbi_mod_mode": hdr_obj.vbi_mod_mode,
                "vbi_mod_label": hdr_obj.vbi_mod_label,
                "vbi_data_packets": stats.get("vbi_data_packets", []),
                "vbi_crc_pass_pct": float(stats.get("vbi_crc_pass_pct", 0.0)),
                "vision_vbi": bool(hdr_obj.vision_vbi),
                "vision_packets_verified": int(stats.get("vision_packets_verified", 0)),
                "vision_crc_pass_pct": float(stats.get("vision_crc_pass_pct", 0.0)),
                "movie_mode": bool(getattr(hdr_obj, "movie_mode", False)),
                "movie_mode_v2": bool(getattr(hdr_obj, "is_movie_mode_v2", False)),
                "movie_v2_transport_mode": int(getattr(hdr_obj, "movie_v2_transport_mode", 1)),
                "variable_fps": bool(stats.get("variable_fps", is_vfps_stream)),
                "effective_fps": (
                    round(
                        float(n_frames_dec)
                        / max(1e-3, float(vfps_cum_aud_samps) / float(eff_out_sr)),
                        3,
                    )
                    if (is_vfps_stream and vfps_cum_aud_samps > 0)
                    else round(float(hdr_obj.fps), 3)
                ),
                "is_movie_fdm": bool(getattr(hdr_obj, "is_movie_fdm", False)),
                "movie_audio_mode": (
                    hdr_obj.movie_fdm_key
                    if getattr(hdr_obj, "is_movie_fdm", False)
                    else ("silent_ch2" if (getattr(hdr_obj, "movie_mode", False) and eff_channels >= 2) else "none")
                ),
                "movie_restore_dar": bool(movie_restore_dar),
                "movie_preframe_crc_pass_pct": float(stats.get("movie_preframe_crc_pass_pct", 0.0)),
                "movie_mode_counts": dict(stats.get("movie_mode_counts", {})),
                "frames_decoded": n_frames_dec,
                "dropouts_concealed": int(stats.get("dropouts_concealed", 0)),
                "avg_speed_ratio": float(stats.get("avg_speed_ratio", 1.0)),
                "vitc_recovered": bool(stats.get("vitc_recovered", False)),
                "calibrated": comp_active,
            }
        finally:
            if tmp_aud_wf is not None:
                try:
                    tmp_aud_wf.close()
                except Exception:
                    pass
            if vid_proc is not None:
                if vid_proc.stdin is not None:
                    try:
                        vid_proc.stdin.close()
                    except Exception:
                        pass
                try:
                    vid_proc.kill()
                    vid_proc.wait(timeout=2)
                except Exception:
                    pass
            if vid_err_fh is not None:
                try:
                    vid_err_fh.close()
                except Exception:
                    pass
            for p_tmp in (tmp_vid_mp4, tmp_vid_err, tmp_aud_wav):
                if p_tmp and os.path.isfile(p_tmp):
                    try:
                        os.remove(p_tmp)
                    except OSError:
                        pass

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
