#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
deck_calibration_v3.py - Differential 3-Pass Cassette Calibrator & Digital Twin
================================================================================
Clean-room differential hardware/tape calibration layer producing portable,
swappable 3-section JSON deck profiles:
  1. `raw_diagnostics`: per-pass measurements, inter-pass spread, hum spurs, warnings
  2. `emulator_twin`: physical channel signature for `TapeSimConfig.from_calibration_profile()`
  3. `codec_tuning`: variance-weighted tapered EQ, safe `tx_gain`, `speed_init`, & tier match

Pure stdlib at import time (NumPy & SciPy loaded lazily inside DSP helpers).
"""

from __future__ import annotations

import array
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import math
import os
import sys
import wave
from typing import Any, Dict, List, Optional, Sequence, Tuple

SAMPLE_RATE: int = 48000
PILOT_HZ: float = 1500.0
PRECHECK_HZ: float = 700.0
SWEEP_F0_HZ: float = 60.0
SWEEP_F1_HZ: float = 18000.0
SWEEP_DUR_SEC: float = 4.00
RAMP_STEP_COUNT: int = 10
RAMP_STEP_SEC: float = 0.25
RAMP_TONE_HZ: float = 1000.0
IMD_F1_HZ: float = 1800.0
IMD_F2_HZ: float = 2450.0

MAINS_PROBE_FREQS_HZ: Tuple[float, ...] = (50.0, 100.0, 150.0, 200.0, 60.0, 120.0, 180.0, 240.0)
OCTAVE_BAND_HZ: Tuple[float, ...] = (63.0, 125.0, 250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0, 16000.0)
RESPONSE_GRID_HZ: Tuple[float, ...] = (
    63.0,
    100.0,
    160.0,
    250.0,
    400.0,
    630.0,
    1000.0,
    1600.0,
    2500.0,
    3500.0,
    5000.0,
    6800.0,
    7000.0,
    8500.0,
    10000.0,
    11500.0,
    13000.0,
    14500.0,
    16000.0,
    17500.0,
)


def _load_dsp_backends() -> Tuple[Any, Any]:
    import numpy as np  # type: ignore
    from scipy import interpolate as sp_interp  # type: ignore
    from scipy import signal as sp_signal  # type: ignore

    return np, (sp_signal, sp_interp)


@dataclass
class RawDiagnosticsSection:
    """Uncleaned per-pass measurements, variances, spurs, and health warnings."""

    pass_summaries: List[Dict[str, Any]] = field(default_factory=list)
    host_loopback_used: bool = False
    loopback_ceiling_hz: Optional[float] = None
    tape_ceiling_hz: float = 12000.0
    azimuth_wander_db: float = 0.0
    belt_drag_pct: float = 0.0
    belt_drag_pct_per_min: float = 0.0
    wow_pct: float = 0.0
    flutter_pct: float = 0.0
    dropout_passes: List[int] = field(default_factory=list)
    hum_spurs_raw: List[List[float]] = field(default_factory=list)
    cable_hum_spurs: List[List[float]] = field(default_factory=list)
    tape_hum_spurs: List[List[float]] = field(default_factory=list)
    median_h2_db: float = -60.0
    median_h3_db: float = -60.0
    farina_h2_db: float = -60.0
    farina_h3_db: float = -60.0
    imd_bleed_db: float = -60.0
    alc_knee_dbfs: Optional[float] = None
    sat_knee_dbfs: Optional[float] = None
    warnings: List[str] = field(default_factory=list)


@dataclass
class EmulatorTwinSection:
    """Measured physical channel twin consumed by `TapeSimConfig.from_calibration_profile()`."""

    usable_ceiling_hz: float = 12000.0
    snr_db: float = 47.0
    speed_ratio: float = 1.0
    belt_drag_pct_per_min: float = 0.0
    wow_depth: float = 0.0018
    flutter_depth: float = 0.0007
    wow_flutter_pct: float = 0.25
    saturation_drive: float = 1.25
    saturation_asym_dc: float = 0.0
    alc_knee_dbfs: Optional[float] = None
    azimuth_wander_db: float = 0.0
    imd_bleed_db: float = -60.0
    freq_response_db: List[List[float]] = field(default_factory=list)
    colored_noise_db: List[List[float]] = field(default_factory=list)
    hum_spurs: List[List[float]] = field(default_factory=list)


@dataclass
class CodecTuningSection:
    """Derived Reely codec & calibration parameters."""

    recommended_movie_v2_profile: str = "TYPE_I_FERRIC"
    recommended_tape_type: str = "type_i"
    worn_deck: bool = False
    tx_gain: float = 0.90
    speed_init: float = 1.0
    tbc_window_frac: float = 0.12
    doc_span_ratio: float = 0.76
    hpf_cutoff_hz: float = 35.0
    hum_peak_hz: float = 0.0
    hum_ratio_db: float = -40.0
    recommended_buffer_ms: float = 650.0
    de_emphasis_db: Dict[str, float] = field(default_factory=dict)
    pre_emphasis_db: Dict[str, float] = field(default_factory=dict)


@dataclass
class SwappableDeckProfile:
    """Self-contained swappable v3 hardware/tape calibration JSON profile."""

    schema_version: str = "3.0"
    deck_id: str = "custom_deck"
    deck_label: str = "Custom Cassette Deck"
    tape_type: str = "type_i"
    calibrated_at: str = ""
    raw_diagnostics: RawDiagnosticsSection = field(default_factory=RawDiagnosticsSection)
    emulator_twin: EmulatorTwinSection = field(default_factory=EmulatorTwinSection)
    codec_tuning: CodecTuningSection = field(default_factory=CodecTuningSection)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SwappableDeckProfile":
        if not isinstance(data, dict):
            return cls()
        raw_d = data.get("raw_diagnostics") or {}
        twin_d = data.get("emulator_twin") or {}
        cod_d = data.get("codec_tuning") or {}

        raw_obj = RawDiagnosticsSection(
            pass_summaries=list(raw_d.get("pass_summaries", [])),
            host_loopback_used=bool(raw_d.get("host_loopback_used", False)),
            loopback_ceiling_hz=(
                float(raw_d["loopback_ceiling_hz"])
                if raw_d.get("loopback_ceiling_hz") is not None
                else None
            ),
            tape_ceiling_hz=float(raw_d.get("tape_ceiling_hz", 12000.0)),
            azimuth_wander_db=float(raw_d.get("azimuth_wander_db", 0.0)),
            belt_drag_pct=float(raw_d.get("belt_drag_pct", 0.0)),
            belt_drag_pct_per_min=float(raw_d.get("belt_drag_pct_per_min", 0.0)),
            wow_pct=float(raw_d.get("wow_pct", 0.0)),
            flutter_pct=float(raw_d.get("flutter_pct", 0.0)),
            dropout_passes=[int(v) for v in raw_d.get("dropout_passes", [])],
            hum_spurs_raw=[[float(a), float(b)] for a, b in raw_d.get("hum_spurs_raw", [])],
            cable_hum_spurs=[[float(a), float(b)] for a, b in raw_d.get("cable_hum_spurs", [])],
            tape_hum_spurs=[[float(a), float(b)] for a, b in raw_d.get("tape_hum_spurs", [])],
            median_h2_db=float(raw_d.get("median_h2_db", -60.0)),
            median_h3_db=float(raw_d.get("median_h3_db", -60.0)),
            farina_h2_db=float(raw_d.get("farina_h2_db", -60.0)),
            farina_h3_db=float(raw_d.get("farina_h3_db", -60.0)),
            imd_bleed_db=float(raw_d.get("imd_bleed_db", -60.0)),
            alc_knee_dbfs=(
                float(raw_d["alc_knee_dbfs"]) if raw_d.get("alc_knee_dbfs") is not None else None
            ),
            sat_knee_dbfs=(
                float(raw_d["sat_knee_dbfs"]) if raw_d.get("sat_knee_dbfs") is not None else None
            ),
            warnings=[str(w) for w in raw_d.get("warnings", [])],
        )

        twin_obj = EmulatorTwinSection(
            usable_ceiling_hz=float(twin_d.get("usable_ceiling_hz", 12000.0)),
            snr_db=float(twin_d.get("snr_db", 47.0)),
            speed_ratio=float(twin_d.get("speed_ratio", 1.0)),
            belt_drag_pct_per_min=float(twin_d.get("belt_drag_pct_per_min", 0.0)),
            wow_depth=float(twin_d.get("wow_depth", 0.0018)),
            flutter_depth=float(twin_d.get("flutter_depth", 0.0007)),
            wow_flutter_pct=float(twin_d.get("wow_flutter_pct", 0.25)),
            saturation_drive=float(twin_d.get("saturation_drive", 1.25)),
            saturation_asym_dc=float(twin_d.get("saturation_asym_dc", 0.0)),
            alc_knee_dbfs=(
                float(twin_d["alc_knee_dbfs"]) if twin_d.get("alc_knee_dbfs") is not None else None
            ),
            azimuth_wander_db=float(twin_d.get("azimuth_wander_db", 0.0)),
            imd_bleed_db=float(twin_d.get("imd_bleed_db", -60.0)),
            freq_response_db=[[float(a), float(b)] for a, b in twin_d.get("freq_response_db", [])],
            colored_noise_db=[[float(a), float(b)] for a, b in twin_d.get("colored_noise_db", [])],
            hum_spurs=[[float(a), float(b)] for a, b in twin_d.get("hum_spurs", [])],
        )

        cod_obj = CodecTuningSection(
            recommended_movie_v2_profile=str(cod_d.get("recommended_movie_v2_profile", "TYPE_I_FERRIC")),
            recommended_tape_type=str(cod_d.get("recommended_tape_type", "type_i")),
            worn_deck=bool(cod_d.get("worn_deck", False)),
            tx_gain=float(cod_d.get("tx_gain", 0.90)),
            speed_init=float(cod_d.get("speed_init", 1.0)),
            tbc_window_frac=float(cod_d.get("tbc_window_frac", 0.12)),
            doc_span_ratio=float(cod_d.get("doc_span_ratio", 0.76)),
            hpf_cutoff_hz=float(cod_d.get("hpf_cutoff_hz", 35.0)),
            hum_peak_hz=float(cod_d.get("hum_peak_hz", 0.0)),
            hum_ratio_db=float(cod_d.get("hum_ratio_db", -40.0)),
            recommended_buffer_ms=float(cod_d.get("recommended_buffer_ms", 650.0)),
            de_emphasis_db={str(k): float(v) for k, v in (cod_d.get("de_emphasis_db") or {}).items()},
            pre_emphasis_db={str(k): float(v) for k, v in (cod_d.get("pre_emphasis_db") or {}).items()},
        )

        return cls(
            schema_version=str(data.get("schema_version", "3.0")),
            deck_id=str(data.get("deck_id", "custom_deck")),
            deck_label=str(data.get("deck_label", "Custom Cassette Deck")),
            tape_type=str(data.get("tape_type", "type_i")),
            calibrated_at=str(data.get("calibrated_at", "")),
            raw_diagnostics=raw_obj,
            emulator_twin=twin_obj,
            codec_tuning=cod_obj,
        )

    def save_json(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(self.to_dict(), fp, indent=2)

    @classmethod
    def load_json(cls, path: str) -> "SwappableDeckProfile":
        with open(path, "r", encoding="utf-8") as fp:
            return cls.from_dict(json.load(fp))

    def to_calibration_profile(self) -> Any:
        """Convert to a standard Reely `CalibrationProfile` for seamless DeckRegistry interoperability."""
        from Reely_Core.audio.deck_calibration import CalibrationProfile

        tw = self.emulator_twin
        cd = self.codec_tuning
        rw = self.raw_diagnostics
        spd_pct = round((float(tw.speed_ratio) - 1.0) * 100.0, 3)
        tt = cd.recommended_tape_type if cd.recommended_tape_type in ("type_i", "type_ii", "type_iv", "worn_portable") else "type_i"
        return CalibrationProfile(
            deck_id=self.deck_id,
            deck_label=self.deck_label,
            tape_type=tt,
            calibrated_at=self.calibrated_at or datetime.now(timezone.utc).isoformat(),
            encoding_target_mode="worn_deck" if cd.worn_deck else "hifi",
            speed_ratio=round(float(tw.speed_ratio), 5),
            speed_offset_pct=spd_pct,
            wow_flutter_pct=round(float(tw.wow_flutter_pct), 4),
            low_cutoff_hz=float(cd.hpf_cutoff_hz),
            usable_ceiling_hz=round(float(tw.usable_ceiling_hz), 1),
            noise_floor_dbfs=round(-float(tw.snr_db) - 12.0, 2),
            snr_db=round(float(tw.snr_db), 2),
            tone_response_db={str(int(round(f))): round(float(db), 2) for f, db in tw.freq_response_db},
            recommended_encoding_mode="worn_deck" if cd.worn_deck else "hifi",
            recommended_buffer_ms=round(float(cd.recommended_buffer_ms), 1),
            tbc_window_frac=round(float(cd.tbc_window_frac), 4),
            hum_peak_hz=round(float(cd.hum_peak_hz), 1),
            hum_ratio_db=round(float(cd.hum_ratio_db), 2),
            hpf_cutoff_hz=round(float(cd.hpf_cutoff_hz), 1),
            pre_emphasis_db=dict(cd.pre_emphasis_db),
            de_emphasis_db=dict(cd.de_emphasis_db),
            tx_gain=round(float(cd.tx_gain), 3),
            alc_knee_detected=(rw.alc_knee_dbfs is not None),
            clip_level_dbfs=round(float(rw.sat_knee_dbfs if rw.sat_knee_dbfs is not None else -3.0), 2),
            sweep_version=3,
        )


def _write_mono_pcm16(path: str, samples: Sequence[float], sr: int = SAMPLE_RATE) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    pcm = array.array("h", (max(-32767, min(32767, int(round(float(v) * 32767.0)))) for v in samples))
    if sys.byteorder != "little":
        pcm.byteswap()
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sr))
        wf.writeframes(pcm.tobytes())


def _read_mono_f64(wav_path: str) -> Tuple[Any, int]:
    np, _ = _load_dsp_backends()
    with wave.open(wav_path, "rb") as wf:
        n_ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        if sw != 2:
            raise ValueError(f"Expected 16-bit PCM WAV, got sampwidth={sw}")
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
    if n_ch > 1:
        arr = np.mean(arr.reshape(-1, n_ch), axis=1)
    return arr, int(sr)


def _append_silence(buf: List[float], dur_sec: float, sr: int) -> None:
    buf.extend([0.0] * max(0, int(round(float(dur_sec) * float(sr)))))


def _append_tone(buf: List[float], freq_hz: float, dur_sec: float, amp: float, sr: int, fade_sec: float = 0.010) -> None:
    n = max(16, int(round(float(dur_sec) * float(sr))))
    edge = min(n // 4, max(4, int(round(float(fade_sec) * float(sr)))))
    w = 2.0 * math.pi * float(freq_hz) / float(sr)
    for i in range(n):
        env = 1.0
        if i < edge:
            env = 0.5 * (1.0 - math.cos(math.pi * float(i) / float(edge)))
        elif i >= n - edge:
            env = 0.5 * (1.0 - math.cos(math.pi * float(n - 1 - i) / float(edge)))
        buf.append(float(amp) * env * math.sin(w * float(i)))


def _append_twin_tone(
    buf: List[float], f1_hz: float, f2_hz: float, dur_sec: float, amp_each: float, sr: int
) -> None:
    n = max(32, int(round(float(dur_sec) * float(sr))))
    edge = min(n // 4, int(round(0.012 * float(sr))))
    w1 = 2.0 * math.pi * float(f1_hz) / float(sr)
    w2 = 2.0 * math.pi * float(f2_hz) / float(sr)
    for i in range(n):
        env = 1.0
        if i < edge:
            env = 0.5 * (1.0 - math.cos(math.pi * float(i) / float(edge)))
        elif i >= n - edge:
            env = 0.5 * (1.0 - math.cos(math.pi * float(n - 1 - i) / float(edge)))
        buf.append(float(amp_each) * env * (math.sin(w1 * float(i)) + math.sin(w2 * float(i))))


def _build_log_sweep_list(
    f0: float = SWEEP_F0_HZ,
    f1: float = SWEEP_F1_HZ,
    dur_sec: float = SWEEP_DUR_SEC,
    amp: float = 0.58,
    sr: int = SAMPLE_RATE,
) -> List[float]:
    n = max(64, int(round(float(dur_sec) * float(sr))))
    edge = min(n // 8, int(round(0.012 * float(sr))))
    ln_r = math.log(float(f1) / float(f0))
    k = 2.0 * math.pi * float(f0) * float(dur_sec) / ln_r
    out: List[float] = []
    for i in range(n):
        t = float(i) / float(sr)
        phi = k * (math.exp(ln_r * (t / float(dur_sec))) - 1.0)
        env = 1.0
        if i < edge:
            env = 0.5 * (1.0 - math.cos(math.pi * float(i) / float(edge)))
        elif i >= n - edge:
            env = 0.5 * (1.0 - math.cos(math.pi * float(n - 1 - i) / float(edge)))
        out.append(float(amp) * env * math.sin(phi))
    return out


def generate_loopback_baseline_wav(output_wav: str, sr: int = SAMPLE_RATE) -> Dict[str, Any]:
    """Synthesize Stage 0 Direct Cable / Soundcard Loopback baseline WAV (~10.5s)."""
    samples: List[float] = []
    _append_silence(samples, 0.20, sr)
    _append_tone(samples, PILOT_HZ, 1.50, 0.65, sr)
    _append_silence(samples, 0.25, sr)
    _append_silence(samples, 1.50, sr)
    _append_silence(samples, 0.25, sr)
    samples.extend(_build_log_sweep_list(amp=0.58, sr=sr))
    _append_silence(samples, 0.15, sr)
    _append_tone(samples, PILOT_HZ, 0.45, 0.65, sr)
    _append_silence(samples, 0.25, sr)
    for st in range(6):
        amp_s = 0.12 + 0.14 * float(st)
        _append_tone(samples, RAMP_TONE_HZ, 0.25, amp_s, sr, fade_sec=0.008)
    _append_silence(samples, 0.20, sr)
    _write_mono_pcm16(output_wav, samples, sr=sr)
    return {
        "ok": True,
        "wav_path": output_wav,
        "duration_sec": round(len(samples) / float(sr), 2),
        "sr": int(sr),
        "stage": 0,
    }


def generate_v3_calibration_wav(
    output_wav: str,
    tape_type: str = "type_i",
    sr: int = SAMPLE_RATE,
) -> Dict[str, Any]:
    """Synthesize 3x differential v3 calibration WAV (~41.9s) with pre-check & twin-tone IMD."""
    samples: List[float] = []
    _append_silence(samples, 0.15, sr)
    # 0.80s Pre-check burst (700 Hz @ -6 dBFS peak = 0.50, outside pilot search band)
    _append_tone(samples, PRECHECK_HZ, 0.80, 0.50, sr)
    _append_silence(samples, 0.35, sr)

    sweep_ref = _build_log_sweep_list(amp=0.58, sr=sr)
    for _pass_idx in range(3):
        _append_tone(samples, PILOT_HZ, 2.40, 0.65, sr)  # Pilot Anchor A
        _append_silence(samples, 0.25, sr)
        _append_silence(samples, 1.50, sr)               # Silence Floor
        _append_silence(samples, 0.25, sr)
        samples.extend(sweep_ref)                        # Clock-Resampled Log Sweep
        _append_silence(samples, 0.15, sr)
        _append_tone(samples, PILOT_HZ, 0.50, 0.65, sr)  # Pilot Anchor B
        _append_silence(samples, 0.25, sr)
        for st in range(RAMP_STEP_COUNT):
            amp_s = 0.08 + 0.085 * float(st)             # 0.08 -> 0.845
            _append_tone(samples, RAMP_TONE_HZ, RAMP_STEP_SEC, amp_s, sr, fade_sec=0.008)
        _append_silence(samples, 0.20, sr)
        _append_twin_tone(samples, IMD_F1_HZ, IMD_F2_HZ, 1.00, 0.28, sr)
        _append_silence(samples, 0.35, sr)

    _write_mono_pcm16(output_wav, samples, sr=sr)
    return {
        "ok": True,
        "wav_path": output_wav,
        "tape_type": tape_type,
        "duration_sec": round(len(samples) / float(sr), 2),
        "sr": int(sr),
        "passes": 3,
        "sweep_version": 3,
    }


def precheck_input_level(wav_or_samples: Any, sr: int = SAMPLE_RATE) -> Dict[str, Any]:
    """Quick pre-check on live or recorded input burst for silence/clipping/DC before 40s capture."""
    np, _ = _load_dsp_backends()
    if isinstance(wav_or_samples, (str, os.PathLike)):
        arr, _ = _read_mono_f64(str(wav_or_samples))
    else:
        arr = np.asarray(wav_or_samples, dtype=np.float64).ravel()
    if len(arr) == 0:
        return {"ok": False, "status": "EMPTY", "peak_dbfs": -120.0, "rms_dbfs": -120.0, "clipped": False, "too_quiet": True}
    pk = float(np.max(np.abs(arr)))
    rms = float(np.sqrt(np.mean(arr * arr)))
    dc = float(np.mean(arr))
    pk_db = 20.0 * math.log10(max(1e-6, pk))
    rms_db = 20.0 * math.log10(max(1e-6, rms))
    clipped = pk >= 0.985
    too_quiet = rms_db < -45.0
    status = "CLIPPING" if clipped else ("TOO_QUIET" if too_quiet else "OK")
    return {
        "ok": not (clipped or too_quiet),
        "status": status,
        "peak_dbfs": round(pk_db, 2),
        "rms_dbfs": round(rms_db, 2),
        "dc_offset": round(dc, 5),
        "clipped": clipped,
        "too_quiet": too_quiet,
    }


def _find_pilot_anchors(samples: Any, sr: int) -> List[Tuple[int, int, float]]:
    """Locate pure-tone ~1500 Hz pilot segments across 0.60x..1.65x tape speed variation."""
    np, _ = _load_dsp_backends()
    win_n = max(512, int(round(0.060 * sr)))
    hop_n = max(128, int(round(0.015 * sr)))
    if len(samples) < win_n * 2:
        return []
    hann = np.hanning(win_n)
    freqs = np.fft.rfftfreq(win_n, d=1.0 / float(sr))
    f_lo, f_hi = PILOT_HZ * 0.58, PILOT_HZ * 1.65
    band_m = (freqs >= f_lo) & (freqs <= f_hi)

    blocks = []
    for s0 in range(0, len(samples) - win_n + 1, hop_n):
        seg = samples[s0 : s0 + win_n]
        rms = float(np.sqrt(np.mean(seg * seg)))
        if rms < 0.02:
            blocks.append((s0, False, 0.0))
            continue
        mag = np.abs(np.fft.rfft(seg * hann))
        tot_e = float(np.sum(mag * mag)) + 1e-12
        mag_b = np.where(band_m, mag, 0.0)
        pk_i = int(np.argmax(mag_b))
        pk_f = float(freqs[pk_i])
        # Parabolic interpolation around pk_i
        if 1 <= pk_i < len(mag) - 1:
            a, b, c_m = float(mag[pk_i - 1]), float(mag[pk_i]), float(mag[pk_i + 1])
            den = a - 2.0 * b + c_m
            if abs(den) > 1e-12:
                pk_f += 0.5 * (a - c_m) / den * (freqs[1] - freqs[0])
        b0 = max(0, pk_i - 2)
        b1 = min(len(mag), pk_i + 3)
        tonal_ratio = float(np.sum(mag[b0:b1] ** 2)) / tot_e
        is_pil = (f_lo <= pk_f <= f_hi) and (tonal_ratio >= 0.65)
        blocks.append((s0, is_pil, pk_f))

    raw_runs: List[Tuple[int, int, float]] = []
    in_run = False
    r_start = 0
    r_freqs: List[float] = []
    last_s = 0
    for s0, flag, pf in blocks:
        if flag:
            if not in_run:
                in_run = True
                r_start = s0
                r_freqs = [pf]
            else:
                r_freqs.append(pf)
            last_s = s0 + win_n
        else:
            if in_run:
                dur = float(last_s - r_start) / float(sr)
                if dur >= 0.25:
                    med_f = float(np.median(np.asarray(r_freqs, dtype=np.float64)))
                    raw_runs.append((r_start, last_s, med_f / PILOT_HZ))
                in_run = False
    if in_run:
        dur = float(last_s - r_start) / float(sr)
        if dur >= 0.25:
            med_f = float(np.median(np.asarray(r_freqs, dtype=np.float64)))
            raw_runs.append((r_start, last_s, med_f / PILOT_HZ))

    # Refine exact leading/trailing pilot edges via 4 ms moving RMS envelope (~<2 ms error)
    k_rms = max(16, int(round(0.004 * sr)))
    kern = np.ones(k_rms, dtype=np.float64) / float(k_rms)
    pad_e = int(round(0.08 * sr))
    runs: List[Tuple[int, int, float]] = []
    for rs, re_s, spd_r in raw_runs:
        mid_a = min(len(samples), rs + max(k_rms, (re_s - rs) // 3))
        mid_b = max(mid_a + k_rms, re_s - max(k_rms, (re_s - rs) // 3))
        int_rms = float(np.sqrt(np.mean(samples[mid_a:mid_b] ** 2))) if mid_b > mid_a else 0.1
        thr = max(0.02, 0.35 * int_rms)
        thr_sq = thr * thr

        # Leading edge inside [rs - 40ms, rs + 80ms]
        l0 = max(0, rs - pad_e // 2)
        l1 = min(len(samples), rs + pad_e)
        e_start = rs
        if l1 - l0 > k_rms:
            es_l = np.convolve(samples[l0:l1] ** 2, kern, mode="same")
            idx_l = np.where(es_l >= thr_sq)[0]
            if len(idx_l) > 0:
                e_start = l0 + int(idx_l[0])

        # Trailing edge inside [re_s - 80ms, re_s + 40ms]
        r0 = max(0, re_s - pad_e)
        r1 = min(len(samples), re_s + pad_e // 2)
        e_end = re_s
        if r1 - r0 > k_rms:
            es_r = np.convolve(samples[r0:r1] ** 2, kern, mode="same")
            idx_r = np.where(es_r >= thr_sq)[0]
            if len(idx_r) > 0:
                e_end = r0 + int(idx_r[-1]) + 1

        if e_end > e_start + int(round(0.20 * sr)):
            runs.append((e_start, e_end, spd_r))
    return runs


def _analyze_pilot_segment(seg: Any, sr: int, np_mod: Any, sp_signal: Any) -> Dict[str, float]:
    """Measure speed ratio, separate wow (0.4-6 Hz) & flutter (6-80 Hz), and H2/H3 on Pilot A."""
    trim = min(len(seg) // 6, int(round(0.18 * sr)))
    core = seg[trim : len(seg) - trim] if len(seg) > 2 * trim + 256 else seg
    if len(core) < 512:
        return {"speed_ratio": 1.0, "wow_depth": 0.0, "flutter_depth": 0.0, "h2_db": -80.0, "h3_db": -80.0}

    n_fft = 1 << max(12, int(math.ceil(math.log2(len(core)))))
    hann = np_mod.hanning(len(core))
    spec = np_mod.abs(np_mod.fft.rfft(core * hann, n=n_fft))
    freqs = np_mod.fft.rfftfreq(n_fft, d=1.0 / float(sr))
    bm = (freqs >= PILOT_HZ * 0.55) & (freqs <= PILOT_HZ * 1.70)
    pk_i = int(np_mod.argmax(np_mod.where(bm, spec, 0.0)))
    f_fund = float(freqs[pk_i])
    if 1 <= pk_i < len(spec) - 1:
        a, b, c_m = float(spec[pk_i - 1]), float(spec[pk_i]), float(spec[pk_i + 1])
        den = a - 2.0 * b + c_m
        if abs(den) > 1e-12:
            f_fund += 0.5 * (a - c_m) / den * float(freqs[1] - freqs[0])
    spd_ratio = f_fund / PILOT_HZ

    # Harmonic H2/H3 around 2*f_fund and 3*f_fund
    fund_amp = max(1e-9, float(np_mod.max(spec[max(0, pk_i - 4) : min(len(spec), pk_i + 5)])))
    h2_m = (freqs >= 2.0 * f_fund - 35.0) & (freqs <= 2.0 * f_fund + 35.0)
    h3_m = (freqs >= 3.0 * f_fund - 45.0) & (freqs <= 3.0 * f_fund + 45.0)
    h2_amp = float(np_mod.max(spec[h2_m])) if np_mod.any(h2_m) else 1e-9
    h3_amp = float(np_mod.max(spec[h3_m])) if np_mod.any(h3_m) else 1e-9
    h2_db = 20.0 * math.log10(max(1e-6, h2_amp / fund_amp))
    h3_db = 20.0 * math.log10(max(1e-6, h3_amp / fund_amp))

    # Hilbert instantaneous frequency for wow (0.4-6 Hz) & flutter (6-80 Hz)
    sos_bp = sp_signal.butter(3, [max(250.0, f_fund * 0.65), min(float(sr) * 0.45, f_fund * 1.35)], btype="bandpass", fs=float(sr), output="sos")
    tone_bp = sp_signal.sosfiltfilt(sos_bp, core)
    ph = np_mod.unwrap(np_mod.angle(sp_signal.hilbert(tone_bp)))
    inst_f = np_mod.diff(ph) * (float(sr) / (2.0 * math.pi))
    m_trim = min(len(inst_f) // 6, int(round(0.08 * sr)))
    inst_mid = inst_f[m_trim : len(inst_f) - m_trim]
    rel_err = (inst_mid - float(np_mod.median(inst_mid))) / max(100.0, f_fund)

    sos_w = sp_signal.butter(2, [0.4, 6.0], btype="bandpass", fs=float(sr), output="sos")
    sos_fl = sp_signal.butter(2, [6.0, 80.0], btype="bandpass", fs=float(sr), output="sos")
    w_sig = sp_signal.sosfiltfilt(sos_w, rel_err)
    fl_sig = sp_signal.sosfiltfilt(sos_fl, rel_err)
    wow_d = float(np_mod.sqrt(np_mod.mean(w_sig * w_sig))) * math.sqrt(2.0)
    flt_d = float(np_mod.sqrt(np_mod.mean(fl_sig * fl_sig))) * math.sqrt(2.0)
    return {
        "speed_ratio": float(spd_ratio),
        "wow_depth": float(max(0.0, wow_d)),
        "flutter_depth": float(max(0.0, flt_d)),
        "h2_db": float(h2_db),
        "h3_db": float(h3_db),
    }


def _analyze_silence_segment(seg: Any, sr: int, np_mod: Any, sp_signal: Any) -> Dict[str, Any]:
    """Measure colored octave noise floor + explicit 50/60 Hz mains & RF spurs (Guardrail #4)."""
    trim = min(len(seg) // 6, int(round(0.12 * sr)))
    core = seg[trim : len(seg) - trim] if len(seg) > 2 * trim + 1024 else seg
    if len(core) < 2048:
        return {
            "noise_total_p": 1e-8,
            "octave_p": {str(int(f)): 1e-10 for f in OCTAVE_BAND_HZ},
            "spurs": [],
        }

    nper = min(len(core), 16384)
    freqs, psd = sp_signal.welch(core, fs=float(sr), window="hann", nperseg=nper, noverlap=nper // 2, scaling="spectrum")
    df = float(freqs[1] - freqs[0]) if len(freqs) > 1 else 3.0

    # Octave-band median PSD estimates broadband hiss immunity to narrowband hum spurs
    octave_p: Dict[str, float] = {}
    for fc in OCTAVE_BAND_HZ:
        m = (freqs >= fc / 1.38) & (freqs <= fc * 1.38)
        if np_mod.any(m):
            med_bin_p = float(np_mod.median(psd[m]))
            n_bins_eff = max(1.0, (fc * (1.38 - 1.0 / 1.38)) / max(1e-3, 1.5 * df))
            octave_p[str(int(fc))] = max(1e-13, med_bin_p * n_bins_eff)
        else:
            octave_p[str(int(fc))] = 1e-13

    # Detect explicit 50/60 Hz harmonics + arbitrary narrowband spurs (Guardrail #4)
    spur_map: Dict[int, float] = {}
    cand_bins: List[int] = []
    for f_m in MAINS_PROBE_FREQS_HZ:
        bm = (freqs >= f_m - 3.5) & (freqs <= f_m + 3.5)
        if np_mod.any(bm):
            sub_i = np_mod.where(bm)[0]
            pk_i = int(sub_i[int(np_mod.argmax(psd[sub_i]))])
            cand_bins.append(pk_i)

    # Arbitrary spurs 30..18000 Hz > 10 dB above local +-35 Hz median & > -78 dBFS
    loc_half = max(6, int(round(35.0 / max(1e-3, df))))
    for bi in range(max(2, int(round(30.0 / max(1e-3, df)))), min(len(psd) - 2, int(round(18000.0 / max(1e-3, df))))):
        if psd[bi] >= psd[bi - 1] and psd[bi] >= psd[bi + 1]:
            lo = max(1, bi - loc_half)
            hi = min(len(psd), bi + loc_half + 1)
            med_loc = max(1e-14, float(np_mod.median(psd[lo:hi])))
            p_spur = max(0.0, float(psd[bi]) - med_loc)
            if p_spur / med_loc >= 10.0 and 10.0 * math.log10(max(1e-14, p_spur)) >= -78.0:
                cand_bins.append(bi)

    for bi in cand_bins:
        f_b = float(freqs[bi])
        lo = max(1, bi - loc_half)
        hi = min(len(psd), bi + loc_half + 1)
        med_loc = max(1e-14, float(np_mod.median(psd[lo:hi])))
        # Hann ENBW-corrected main-lobe integral (~1.50 bins on scaling='spectrum') removes half-bin scalloping loss
        b0 = max(1, bi - 1)
        b1 = min(len(psd), bi + 2)
        p_tone = max(0.0, (float(np_mod.sum(psd[b0:b1])) - float(b1 - b0) * med_loc) / 1.50)
        closest_m = min(MAINS_PROBE_FREQS_HZ, key=lambda fm: abs(f_b - fm))
        f_snap = closest_m if abs(f_b - closest_m) <= max(3.5, 1.25 * df) else f_b
        if p_tone > 0.0 and (p_tone / max(1e-14, med_loc) >= 5.0) and (10.0 * math.log10(max(1e-14, p_tone)) >= -78.0):
            key = int(round(f_snap))
            if key not in spur_map or p_tone > spur_map[key]:
                spur_map[key] = float(p_tone)

    # Subtract detected spur power from broadband noise power
    tot_p = max(1e-12, float(np_mod.mean(core * core)) - sum(spur_map.values()))
    spurs_out = sorted([(float(f), p) for f, p in spur_map.items()], key=lambda it: it[0])
    return {"noise_total_p": tot_p, "octave_p": octave_p, "spurs": spurs_out}


def _compute_farina_reference_curve(sr: int, np_mod: Any, sp_signal: Any) -> Tuple[Any, Any, int]:
    """Compute exact unit Farina inverse filter & wide fundamental spectrum on zero-loss sweep."""
    ref_list = _build_log_sweep_list(amp=0.58, sr=sr)
    x_ref = np_mod.asarray(ref_list, dtype=np_mod.float64)
    n_sw = len(x_ref)
    ln_r = math.log(SWEEP_F1_HZ / SWEEP_F0_HZ)
    t_sw = np_mod.arange(n_sw, dtype=np_mod.float64) / float(sr)
    inv_f = x_ref[::-1] * np_mod.exp(-t_sw * (ln_r / SWEEP_DUR_SEC))
    ir_ref = sp_signal.fftconvolve(x_ref, inv_f, mode="full")
    pk_ref = int(np_mod.argmax(np_mod.abs(ir_ref)))
    w_pre = int(round(0.160 * sr))
    w_post = int(round(0.160 * sr))
    ir_win = ir_ref[max(0, pk_ref - w_pre) : min(len(ir_ref), pk_ref + w_post)]
    ref_spec = np_mod.abs(np_mod.fft.rfft(ir_win, n=32768))
    return inv_f, ref_spec, pk_ref


def _analyze_resampled_sweep(
    raw_sweep: Any,
    sr: int,
    speed_ratio: float,
    inv_f: Any,
    ref_spec: Any,
    np_mod: Any,
    sp_signal: Any,
    sp_interp: Any,
) -> Dict[str, Any]:
    """Clock-resample log sweep & run Farina deconvolution with lag-windowed H2/H3 (Guardrail #2)."""
    n_nom = int(round(SWEEP_DUR_SEC * float(sr)))
    if len(raw_sweep) < n_nom // 3:
        return {
            "mag_db": [0.0 for _ in RESPONSE_GRID_HZ],
            "h2_db": -60.0,
            "h3_db": -60.0,
            "ceiling_hz": 12000.0,
            "dropout_detected": True,
        }

    # Cubic resample captured sweep back to exact nominal sample clock
    t_src = np_mod.linspace(0.0, 1.0, len(raw_sweep), dtype=np_mod.float64)
    t_dst = np_mod.linspace(0.0, 1.0, n_nom, dtype=np_mod.float64)
    cs_int = sp_interp.CubicSpline(t_src, raw_sweep)
    sw_nom = cs_int(t_dst)

    # Check for transient oxide dropout inside sweep (RMS dip > 9 dB below 120 ms neighborhood)
    win_rms_n = max(64, int(round(0.025 * sr)))
    env_sq = np_mod.convolve(sw_nom * sw_nom, np_mod.ones(win_rms_n) / float(win_rms_n), mode="same")
    env_db = 10.0 * np_mod.log10(np_mod.maximum(1e-10, env_sq))
    mid_sl = slice(int(round(0.25 * sr)), max(int(round(0.30 * sr)), len(env_db) - int(round(0.25 * sr))))
    med_env_db = float(np_mod.median(env_db[mid_sl]))
    dropout_detected = bool(np_mod.min(env_db[mid_sl]) < med_env_db - 9.0)

    ir = sp_signal.fftconvolve(sw_nom, inv_f, mode="full")
    search_lo = max(0, len(inv_f) - int(round(0.25 * sr)))
    search_hi = min(len(ir), len(inv_f) + int(round(0.25 * sr)))
    pk_loc = search_lo + int(np_mod.argmax(np_mod.abs(ir[search_lo:search_hi])))

    w_pre = int(round(0.160 * sr))
    w_post = int(round(0.160 * sr))
    ir_fund = ir[max(0, pk_loc - w_pre) : min(len(ir), pk_loc + w_post)]
    spec = np_mod.abs(np_mod.fft.rfft(ir_fund, n=32768))
    freqs = np_mod.fft.rfftfreq(32768, d=1.0 / float(sr))

    # Ratio against zero-loss reference IR (eliminates inverse-filter scaling tilt cleanly)
    ratio_db = 20.0 * np_mod.log10(np_mod.maximum(1e-7, spec) / np_mod.maximum(1e-7, ref_spec))
    # Anchor 0 dB at 1000 Hz passband median [800..1250 Hz]
    m_1k = (freqs >= 800.0) & (freqs <= 1250.0)
    ref_0db = float(np_mod.median(ratio_db[m_1k])) if np_mod.any(m_1k) else 0.0
    rel_db = ratio_db - ref_0db

    mag_grid: List[float] = []
    for fg in RESPONSE_GRID_HZ:
        m_f = (freqs >= fg * 0.88) & (freqs <= fg * 1.12)
        if np_mod.any(m_f):
            mag_grid.append(float(np_mod.median(rel_db[m_f])))
        else:
            mag_grid.append(-30.0)

    # Measure -5 dB upper ceiling above 1.2 kHz
    ceiling_hz = SWEEP_F1_HZ
    for i_g in range(len(RESPONSE_GRID_HZ) - 1):
        f_a, db_a = RESPONSE_GRID_HZ[i_g], mag_grid[i_g]
        f_b, db_b = RESPONSE_GRID_HZ[i_g + 1], mag_grid[i_g + 1]
        if f_b <= 1200.0:
            continue
        if db_b <= -5.0 and db_a > -5.0:
            frac = (-5.0 - db_a) / min(-1e-6, db_b - db_a)
            ceiling_hz = f_a + frac * (f_b - f_a)
            break

    # Guardrail #2: Integrate H2 & H3 over +-55 ms lag window around Farina harmonic offsets
    ln_r = math.log(SWEEP_F1_HZ / SWEEP_F0_HZ)
    half_lag = int(round(0.055 * sr))
    # Quiet noise baseline far ahead of H3
    q0 = max(0, pk_loc - int(round(0.45 * SWEEP_DUR_SEC * sr)))
    q1 = max(q0 + 256, q0 + 2 * half_lag)
    quiet_bin_e = float(np_mod.median(ir[q0:q1] ** 2)) if q1 <= len(ir) else 1e-14

    e1_lo = max(0, pk_loc - half_lag)
    e1_hi = min(len(ir), pk_loc + half_lag + 1)
    e1 = max(1e-12, float(np_mod.sum(ir[e1_lo:e1_hi] ** 2)) - quiet_bin_e * float(e1_hi - e1_lo))

    h_dbs: Dict[int, float] = {}
    for k_h in (2, 3):
        ds = int(round(float(n_nom) * math.log(float(k_h)) / ln_r))
        c_k = pk_loc - ds
        k0 = max(0, c_k - half_lag)
        k1 = min(len(ir), c_k + half_lag + 1)
        if k1 > k0 + 8:
            e_k = float(np_mod.sum(ir[k0:k1] ** 2)) - quiet_bin_e * float(k1 - k0)
            h_dbs[k_h] = 10.0 * math.log10(max(1e-10, max(0.0, e_k) / e1))
        else:
            h_dbs[k_h] = -75.0

    return {
        "mag_db": mag_grid,
        "h2_db": float(h_dbs[2]),
        "h3_db": float(h_dbs[3]),
        "ceiling_hz": float(max(2000.0, min(SWEEP_F1_HZ, ceiling_hz))),
        "dropout_detected": dropout_detected,
    }


def _analyze_amplitude_ramp(
    ramp_seg: Any,
    sr: int,
    speed_ratio: float,
    np_mod: Any,
) -> Dict[str, Any]:
    """Window steady interior ~160 ms of each 250 ms step (Guardrail #3) to separate ALC vs saturation vs H2 asymmetry."""
    step_len = float(RAMP_STEP_SEC * sr) / max(0.5, speed_ratio)
    trim = int(round(0.045 * sr / max(0.5, speed_ratio)))
    f_tone = RAMP_TONE_HZ * speed_ratio

    step_in_db: List[float] = []
    step_out_db: List[float] = []
    step_h2_db: List[float] = []
    step_h3_db: List[float] = []

    for st in range(RAMP_STEP_COUNT):
        amp_tx = 0.08 + 0.085 * float(st)
        s0 = int(round(float(st) * step_len)) + trim
        s1 = min(len(ramp_seg), int(round(float(st + 1) * step_len)) - trim)
        if s1 - s0 < 256:
            continue
        seg = ramp_seg[s0:s1]
        hann = np_mod.hanning(len(seg))
        n_fft = max(8192, 1 << int(math.ceil(math.log2(len(seg)))))
        spec = np_mod.abs(np_mod.fft.rfft(seg * hann, n=n_fft))
        freqs = np_mod.fft.rfftfreq(n_fft, d=1.0 / float(sr))
        # Calibrate FFT bin amplitude back to sinusoidal peak (Hann coherent gain = 0.5)
        coh_div = 0.5 * float(np_mod.mean(hann)) * float(len(seg)) / 0.5
        scale_v = 2.0 / max(1.0, float(np_mod.sum(hann)))

        def _pk_amp(target_f: float, tol_hz: float = 45.0) -> float:
            m = (freqs >= target_f - tol_hz) & (freqs <= target_f + tol_hz)
            return float(np_mod.max(spec[m])) * scale_v if np_mod.any(m) else 1e-8

        a1 = max(1e-7, _pk_amp(f_tone, 45.0))
        a2 = max(1e-8, _pk_amp(2.0 * f_tone, 65.0))
        a3 = max(1e-8, _pk_amp(3.0 * f_tone, 85.0))
        step_in_db.append(20.0 * math.log10(amp_tx))
        step_out_db.append(20.0 * math.log10(a1))
        step_h2_db.append(20.0 * math.log10(a2 / a1))
        step_h3_db.append(20.0 * math.log10(a3 / a1))

    if len(step_in_db) < 4:
        return {"alc_active": False, "alc_knee_dbfs": None, "sat_knee_dbfs": None, "h2_high_db": -60.0, "h3_high_db": -60.0, "gain_comp_db": 0.0}

    # Reference linear gain at steps 1..2 (low drive)
    g0 = float(np_mod.median(np_mod.asarray([step_out_db[i] - step_in_db[i] for i in range(min(3, len(step_in_db)))])))
    comp_arr = [g0 - (step_out_db[i] - step_in_db[i]) for i in range(len(step_in_db))]
    max_comp = float(max(comp_arr))
    h2_hi = float(max(step_h2_db[-3:]))
    h3_hi = float(max(step_h3_db[-3:]))
    thd_hi = max(h2_hi, h3_hi)

    alc_active = (max_comp >= 1.8) and (thd_hi < -22.0) and (h3_hi < -24.0)
    alc_knee = None
    sat_knee = None
    for i, c_db in enumerate(comp_arr):
        if c_db >= 1.2:
            if alc_active and alc_knee is None:
                alc_knee = float(step_in_db[i])
            elif (not alc_active) and thd_hi >= -28.0 and sat_knee is None:
                sat_knee = float(step_in_db[i])

    return {
        "alc_active": bool(alc_active),
        "alc_knee_dbfs": alc_knee,
        "sat_knee_dbfs": sat_knee,
        "h2_high_db": float(h2_hi),
        "h3_high_db": float(h3_hi),
        "gain_comp_db": float(max_comp),
    }


def _analyze_imd_probe(imd_seg: Any, sr: int, speed_ratio: float, np_mod: Any) -> float:
    """Measure intermodulation distortion products near pilot/video boundary from 1800 + 2450 Hz probe."""
    trim = min(len(imd_seg) // 6, int(round(0.10 * sr)))
    core = imd_seg[trim : len(imd_seg) - trim] if len(imd_seg) > 2 * trim + 512 else imd_seg
    if len(core) < 1024:
        return -60.0
    hann = np_mod.hanning(len(core))
    n_fft = 1 << max(13, int(math.ceil(math.log2(len(core)))))
    spec = np_mod.abs(np_mod.fft.rfft(core * hann, n=n_fft))
    freqs = np_mod.fft.rfftfreq(n_fft, d=1.0 / float(sr))
    f1 = IMD_F1_HZ * speed_ratio
    f2 = IMD_F2_HZ * speed_ratio

    def _p_band(fc: float) -> float:
        m = (freqs >= fc - 40.0) & (freqs <= fc + 40.0)
        return float(np_mod.max(spec[m])) ** 2 if np_mod.any(m) else 1e-14

    p_fund = max(1e-12, _p_band(f1) + _p_band(f2))
    # Products hitting pilot/video band: 2*f1 (3600 Hz), f1+f2 (4250 Hz), 2*f2-f1 (3100 Hz), 2*f2 (4900 Hz)
    p_imd = _p_band(2.0 * f1) + _p_band(f1 + f2) + _p_band(2.0 * f2 - f1) + _p_band(2.0 * f2)
    return 10.0 * math.log10(max(1e-9, p_imd / p_fund))


def analyze_loopback_baseline_wav(wav_path: str) -> Dict[str, Any]:
    """Analyze Stage 0 direct cable / soundcard loopback baseline WAV."""
    np, (sp_signal, sp_interp) = _load_dsp_backends()
    samples, sr = _read_mono_f64(wav_path)
    runs = _find_pilot_anchors(samples, sr)
    if not runs:
        raise ValueError("Could not locate Stage 0 loopback pilot tone.")
    pairs0 = _pair_3pass_anchors(runs, sr)
    if pairs0:
        (p0_s, p0_e, spd), (p1_s, _p1_e, spd_b) = pairs0[0]
        eff_spd = max(0.55, min(1.75, (6.15 * float(sr)) / max(1.0, float(p1_s - p0_e))))
        sil_s = p0_e + int(round(0.25 * float(sr) / eff_spd))
        sil_e = sil_s + int(round(1.50 * float(sr) / eff_spd))
        sw_s = p0_e + int(round(2.00 * float(sr) / eff_spd))
        sw_e = p1_s - int(round(0.15 * float(sr) / eff_spd))
    else:
        p0_s, p0_e, spd = runs[0]
        eff_spd = spd
        sil_s = p0_e + int(round(0.25 * float(sr) / eff_spd))
        sil_e = sil_s + int(round(1.50 * float(sr) / eff_spd))
        sw_s = sil_e + int(round(0.25 * float(sr) / eff_spd))
        sw_e = min(len(samples), sw_s + int(round(SWEEP_DUR_SEC * float(sr) / eff_spd)))
    sil_res = _analyze_silence_segment(samples[sil_s:sil_e], sr, np, sp_signal)

    inv_f, ref_spec, _ = _compute_farina_reference_curve(sr, np, sp_signal)
    sw_res = _analyze_resampled_sweep(samples[sw_s:sw_e], sr, spd, inv_f, ref_spec, np, sp_signal, sp_interp)
    return {
        "stage": 0,
        "sr": sr,
        "speed_ratio": float(spd),
        "ceiling_hz": float(sw_res["ceiling_hz"]),
        "mag_db": list(sw_res["mag_db"]),
        "noise_total_p": float(sil_res["noise_total_p"]),
        "octave_p": dict(sil_res["octave_p"]),
        "spurs": list(sil_res["spurs"]),
    }


def _pair_3pass_anchors(runs: Sequence[Tuple[int, int, float]], sr: int) -> List[Tuple[Tuple[int, int, float], Tuple[int, int, float]]]:
    """Match the 3 (Pilot A ~2.4s, Pilot B ~0.5s) pairs cleanly with pitch agreement."""
    long_runs = [r for r in runs if float(r[1] - r[0]) / float(sr) >= 1.35]
    pairs: List[Tuple[Tuple[int, int, float], Tuple[int, int, float]]] = []
    for lr in long_runs:
        l_end = lr[1]
        spd = max(0.55, float(lr[2]))
        exp_gap = (0.25 + 1.50 + 0.25 + SWEEP_DUR_SEC + 0.15) * float(sr) / spd
        best_b: Optional[Tuple[int, int, float]] = None
        best_err = float("inf")
        for cand in runs:
            if cand[0] <= l_end:
                continue
            dur_c = float(cand[1] - cand[0]) / float(sr)
            if 0.22 <= dur_c <= 1.15 and abs(float(cand[2]) - spd) <= 0.12 * spd:
                gap = float(cand[0] - l_end)
                err = abs(gap - exp_gap)
                if err < 0.90 * float(sr) and err < best_err:
                    best_err = err
                    best_b = cand
        if best_b is not None:
            pairs.append((lr, best_b))
    return pairs[:3]


def analyze_v3_calibration_wav(
    wav_path: str,
    *,
    deck_id: str = "custom_deck",
    deck_label: str = "Calibrated Deck",
    tape_type: str = "type_i",
    loopback_baseline: Optional[Dict[str, Any]] = None,
) -> SwappableDeckProfile:
    """
    Analyze a 3x differential v3 calibration capture (with optional Stage 0 host loopback subtraction)
    and emit a portable 3-section `SwappableDeckProfile`.
    """
    np, (sp_signal, sp_interp) = _load_dsp_backends()
    samples, sr = _read_mono_f64(wav_path)
    runs = _find_pilot_anchors(samples, sr)
    pairs = _pair_3pass_anchors(runs, sr)
    if not pairs:
        raise ValueError("Could not detect 3-pass calibration pilot anchors in WAV.")

    inv_f, ref_spec, _ = _compute_farina_reference_curve(sr, np, sp_signal)

    pass_summaries: List[Dict[str, Any]] = []
    mag_matrix: List[List[float]] = []
    oct_p_lists: Dict[str, List[float]] = {str(int(f)): [] for f in OCTAVE_BAND_HZ}
    noise_p_list: List[float] = []
    spur_p_by_freq: Dict[int, List[float]] = {}
    spd_list: List[float] = []
    wow_list: List[float] = []
    flt_list: List[float] = []
    pil_h2_list: List[float] = []
    pil_h3_list: List[float] = []
    far_h2_list: List[float] = []
    far_h3_list: List[float] = []
    ramp_h2_list: List[float] = []
    ramp_h3_list: List[float] = []
    alc_flags: List[bool] = []
    alc_knees: List[float] = []
    sat_knees: List[float] = []
    imd_list: List[float] = []
    ceil_list: List[float] = []
    dropout_passes: List[int] = []

    for p_idx, (pa, pb) in enumerate(pairs, start=1):
        pa_s, pa_e, _ = pa
        pb_s, pb_e, spd_b = pb
        pil_res = _analyze_pilot_segment(samples[pa_s:pa_e], sr, np, sp_signal)
        spd = max(0.55, min(1.75, 0.5 * (pil_res["speed_ratio"] + spd_b)))

        # Anchor strictly between midband Pilot A end and Pilot B start (6.15s nominal span)
        # so HF roll-off never truncates the upper sweep tail
        eff_spd = max(0.55, min(1.75, (6.15 * float(sr)) / max(1.0, float(pb_s - pa_e))))
        sil_s = pa_e + int(round(0.25 * float(sr) / eff_spd))
        sil_e = pa_e + int(round(1.75 * float(sr) / eff_spd))
        sil_res = _analyze_silence_segment(samples[sil_s:sil_e], sr, np, sp_signal)

        sw_s = pa_e + int(round(2.00 * float(sr) / eff_spd))
        sw_e = max(sw_s + int(round(1.0 * sr)), pb_s - int(round(0.15 * float(sr) / eff_spd)))
        sw_res = _analyze_resampled_sweep(samples[sw_s:sw_e], sr, spd, inv_f, ref_spec, np, sp_signal, sp_interp)
        if sw_res["dropout_detected"]:
            dropout_passes.append(p_idx)

        ramp_s = pb_e + int(round(0.25 * float(sr) / spd))
        ramp_len = int(round(float(RAMP_STEP_COUNT) * RAMP_STEP_SEC * float(sr) / spd))
        ramp_e = min(len(samples), ramp_s + ramp_len)
        ramp_res = _analyze_amplitude_ramp(samples[ramp_s:ramp_e], sr, spd, np)

        imd_s = ramp_e + int(round(0.20 * float(sr) / spd))
        imd_e = min(len(samples), imd_s + int(round(1.00 * float(sr) / spd)))
        imd_db = _analyze_imd_probe(samples[imd_s:imd_e], sr, spd, np)

        spd_list.append(spd)
        wow_list.append(pil_res["wow_depth"])
        flt_list.append(pil_res["flutter_depth"])
        pil_h2_list.append(pil_res["h2_db"])
        pil_h3_list.append(pil_res["h3_db"])
        far_h2_list.append(sw_res["h2_db"])
        far_h3_list.append(sw_res["h3_db"])
        ramp_h2_list.append(ramp_res["h2_high_db"])
        ramp_h3_list.append(ramp_res["h3_high_db"])
        alc_flags.append(bool(ramp_res["alc_active"]))
        if ramp_res["alc_knee_dbfs"] is not None:
            alc_knees.append(float(ramp_res["alc_knee_dbfs"]))
        if ramp_res["sat_knee_dbfs"] is not None:
            sat_knees.append(float(ramp_res["sat_knee_dbfs"]))
        imd_list.append(imd_db)
        ceil_list.append(sw_res["ceiling_hz"])
        mag_matrix.append(list(sw_res["mag_db"]))
        noise_p_list.append(sil_res["noise_total_p"])
        for fk, pv in sil_res["octave_p"].items():
            oct_p_lists[fk].append(pv)
        for sf, sp_v in sil_res["spurs"]:
            spur_p_by_freq.setdefault(int(round(sf)), []).append(sp_v)

        pass_summaries.append({
            "pass": p_idx,
            "speed_ratio": round(spd, 5),
            "wow_pct": round(pil_res["wow_depth"] * 100.0, 4),
            "flutter_pct": round(pil_res["flutter_depth"] * 100.0, 4),
            "ceiling_hz": round(sw_res["ceiling_hz"], 1),
            "dropout_detected": bool(sw_res["dropout_detected"]),
            "farina_h2_db": round(sw_res["h2_db"], 2),
            "farina_h3_db": round(sw_res["h3_db"], 2),
            "ramp_h2_db": round(ramp_res["h2_high_db"], 2),
            "ramp_h3_db": round(ramp_res["h3_high_db"], 2),
            "alc_active": bool(ramp_res["alc_active"]),
            "imd_bleed_db": round(imd_db, 2),
        })

    # 3-pass robust median aggregation & spread
    mag_np = np.asarray(mag_matrix, dtype=np.float64)
    mag_med = np.median(mag_np, axis=0)
    # Inter-pass HF spread above 4 kHz (rejects single-pass dropout outlier when >= 3 passes)
    hf_idx = [i for i, fg in enumerate(RESPONSE_GRID_HZ) if 4000.0 <= fg <= 12500.0]
    if len(mag_matrix) >= 3:
        az_spread = float(np.median(np.ptp(mag_np[:, hf_idx], axis=0))) if hf_idx else 0.0
    elif len(mag_matrix) == 2:
        az_spread = float(np.median(np.abs(mag_np[1, hf_idx] - mag_np[0, hf_idx]))) if hf_idx else 0.0
    else:
        az_spread = 0.0

    # Stage 0 differential subtraction
    has_loop = loopback_baseline is not None and isinstance(loopback_baseline.get("mag_db"), list)
    loop_ceil = float(loopback_baseline["ceiling_hz"]) if (has_loop and loopback_baseline.get("ceiling_hz")) else None
    if has_loop and len(loopback_baseline["mag_db"]) == len(RESPONSE_GRID_HZ):
        loop_mag = np.asarray(loopback_baseline["mag_db"], dtype=np.float64)
        idx_1k = list(RESPONSE_GRID_HZ).index(1000.0)
        net_mag = (mag_med - loop_mag) - float(mag_med[idx_1k] - loop_mag[idx_1k])
    else:
        net_mag = mag_med.copy()

    # Noise & hum spurs power-domain differential subtraction
    raw_noise_p = float(np.median(np.asarray(noise_p_list, dtype=np.float64)))
    loop_noise_p = float(loopback_baseline.get("noise_total_p", 0.0)) if has_loop else 0.0
    net_noise_p = max(1e-11, raw_noise_p - loop_noise_p)
    # Match nbsc_movie_v2 reference RMS (~0.25) -> SNR dB
    snr_db = max(14.0, min(72.0, 10.0 * math.log10((0.25 ** 2) / net_noise_p)))

    colored_noise_pts: List[List[float]] = []
    loop_oct = (loopback_baseline.get("octave_p") or {}) if has_loop else {}
    raw_oct_meds: List[Tuple[float, float]] = []
    for fc in OCTAVE_BAND_HZ:
        k = str(int(fc))
        p_t = float(np.median(np.asarray(oct_p_lists[k], dtype=np.float64)))
        p_l = float(loop_oct.get(k, 0.0))
        p_net = max(1e-13, p_t - p_l)
        raw_oct_meds.append((fc, p_net))
    p_1k_n = max(1e-13, dict(raw_oct_meds).get(1000.0, 1e-12))
    for fc, p_net in raw_oct_meds:
        colored_noise_pts.append([float(fc), round(max(-18.0, min(18.0, 10.0 * math.log10(p_net / p_1k_n))), 2)])

    loop_spur_map: Dict[int, float] = {}
    if has_loop:
        for sf, sp_p in loopback_baseline.get("spurs", []):
            loop_spur_map[int(round(float(sf)))] = float(sp_p)

    hum_spurs_raw: List[List[float]] = []
    cable_hum_spurs: List[List[float]] = []
    tape_hum_spurs: List[List[float]] = []
    dominant_cable_p = 0.0
    dominant_tape_p = 0.0

    for sf_i, p_vals in sorted(spur_p_by_freq.items()):
        p_raw = float(np.median(np.asarray(p_vals, dtype=np.float64)))
        db_raw = round(10.0 * math.log10(max(1e-14, p_raw)), 2)
        hum_spurs_raw.append([float(sf_i), db_raw])
        p_loop = loop_spur_map.get(sf_i, 0.0)
        p_net = 0.0 if (p_loop > 0.0 and p_loop >= 0.72 * p_raw) else max(0.0, p_raw - p_loop)
        if p_loop >= 0.50 * p_raw and p_loop > 0.0:
            cable_hum_spurs.append([float(sf_i), round(10.0 * math.log10(max(1e-14, p_loop)), 2)])
            dominant_cable_p += p_loop
        if p_net > 0.0 and 10.0 * math.log10(max(1e-14, p_net)) >= -72.0:
            tape_hum_spurs.append([float(sf_i), round(10.0 * math.log10(max(1e-14, p_net)), 2)])
            dominant_tape_p += p_net

    # Compute net usable ceiling from net_mag curve
    tape_ceil = float(np.median(np.asarray(ceil_list, dtype=np.float64)))
    net_ceil = SWEEP_F1_HZ
    for i_g in range(len(RESPONSE_GRID_HZ) - 1):
        f_a, db_a = RESPONSE_GRID_HZ[i_g], float(net_mag[i_g])
        f_b, db_b = RESPONSE_GRID_HZ[i_g + 1], float(net_mag[i_g + 1])
        if f_b <= 1200.0:
            continue
        if db_b <= -5.0 and db_a > -5.0:
            frac = (-5.0 - db_a) / min(-1e-6, db_b - db_a)
            net_ceil = f_a + frac * (f_b - f_a)
            break
    net_ceil = max(2500.0, min(SWEEP_F1_HZ, net_ceil))

    # Mechanical speed, drag & wow/flutter
    med_spd = float(np.median(np.asarray(spd_list, dtype=np.float64)))
    belt_drag_pct = (spd_list[-1] - spd_list[0]) * 100.0 if len(spd_list) >= 2 else 0.0
    # ~27.5s between Pass 1 center and Pass 3 center -> per minute rate
    belt_drag_per_min = belt_drag_pct * (60.0 / 27.0) if len(spd_list) >= 2 else 0.0
    med_wow = float(np.median(np.asarray(wow_list, dtype=np.float64)))
    med_flt = float(np.median(np.asarray(flt_list, dtype=np.float64)))
    wf_pct = (med_wow + med_flt) * 100.0

    # Harmonics & diagnostics
    med_h2 = float(np.median(np.asarray(ramp_h2_list, dtype=np.float64)))
    med_h3 = float(np.median(np.asarray(ramp_h3_list, dtype=np.float64)))
    far_h2 = float(np.median(np.asarray(far_h2_list, dtype=np.float64)))
    far_h3 = float(np.median(np.asarray(far_h3_list, dtype=np.float64)))
    med_pil_h2 = float(np.median(np.asarray(pil_h2_list, dtype=np.float64)))
    med_imd = float(np.median(np.asarray(imd_list, dtype=np.float64)))

    alc_active = sum(1 for f in alc_flags if f) >= max(1, (len(alc_flags) + 1) // 2)
    alc_knee = float(np.median(np.asarray(alc_knees, dtype=np.float64))) if (alc_active and alc_knees) else None
    sat_knee = float(np.median(np.asarray(sat_knees, dtype=np.float64))) if sat_knees else None

    # Warnings & physical saturation twin inference
    warnings: List[str] = []
    if has_loop and dominant_cable_p >= 1e-4 and dominant_cable_p >= dominant_tape_p:
        warnings.append("CABLE_HUM_DOMINANT")
    # Magnetized head: elevated even H2 across Pilot / Ramp / Farina exceeding H3 dominance
    best_h2 = max(med_h2, far_h2, med_pil_h2)
    if (best_h2 >= -29.0) and (best_h2 > max(med_h3, far_h3) - 2.0):
        warnings.append("MAGNETIZED_HEAD_SUSPECT")
        asym_dc = min(0.30, max(0.05, 10.0 ** (best_h2 / 20.0) * 1.4))
    else:
        asym_dc = 0.0
    if alc_active:
        warnings.append("ALC_ACTIVE")
    if abs(belt_drag_pct) >= 0.25:
        warnings.append("BELT_DRAG_DETECTED")
    if az_spread >= 2.2:
        warnings.append("AZIMUTH_UNSTABLE")
    if net_ceil < 9200.0:
        warnings.append("LOW_BANDWIDTH_CEILING")

    sat_drive = 1.25
    if alc_active and med_h3 < -28.0:
        sat_drive = 0.90
    elif med_h3 >= -20.0:
        sat_drive = 1.75
    elif med_h3 >= -28.0:
        sat_drive = 1.40

    # Variance-weighted tapered de-emphasis EQ (zero boosts above net_ceil or where azimuth wanders)
    de_emph: Dict[str, float] = {}
    pre_emph: Dict[str, float] = {}
    mag_std = np.std(mag_np, axis=0) if len(mag_matrix) >= 2 else np.zeros_like(net_mag)
    for fg, db_val, s_val in zip(RESPONSE_GRID_HZ, net_mag, mag_std):
        if fg < 80.0 or fg > net_ceil * 0.96:
            continue
        req = -float(db_val)
        var_weight = 1.0 / (1.0 + max(0.0, float(s_val) - 0.8) * 1.2)
        taper = max(0.0, min(1.0, (net_ceil - fg) / max(800.0, net_ceil * 0.18)))
        corr = max(-4.0, min(6.5, req * var_weight * taper))
        if abs(corr) >= 0.25:
            de_emph[str(int(round(fg)))] = round(corr, 2)
            pre_emph[str(int(round(fg)))] = round(max(-3.0, min(3.5, corr * 0.55)), 2)

    # Profile & tuning automation
    is_worn = bool(net_ceil < 10200.0 or wf_pct > 0.38 or abs(belt_drag_pct) >= 0.25 or az_spread >= 2.2)
    if net_ceil >= 16500.0 and snr_db >= 52.0 and not is_worn:
        mv2_prof = "TYPE_IV_METAL"
        t_type = "type_iv"
    elif net_ceil >= 13200.0 and snr_db >= 49.0 and not is_worn:
        mv2_prof = "TYPE_II_CHROME"
        t_type = "type_ii"
    else:
        mv2_prof = "TYPE_I_FERRIC"
        t_type = "worn_portable" if (net_ceil < 9200.0 or is_worn) else "type_i"

    # Back off tx_gain below ALC/saturation knee
    tx_gain = 0.90
    if alc_knee is not None:
        tx_gain = max(0.35, min(0.85, (10.0 ** (alc_knee / 20.0)) * 0.85))
    elif sat_knee is not None:
        tx_gain = max(0.45, min(0.88, (10.0 ** (sat_knee / 20.0)) * 0.88))

    hum_pk_f = tape_hum_spurs[0][0] if tape_hum_spurs else 0.0
    hum_pk_db = tape_hum_spurs[0][1] if tape_hum_spurs else -65.0
    tbc_w = min(0.24, max(0.11, 0.11 + 0.035 * wf_pct + abs(belt_drag_pct) * 0.02))
    doc_r = 0.72 if snr_db < 38.0 else 0.76

    raw_sec = RawDiagnosticsSection(
        pass_summaries=pass_summaries,
        host_loopback_used=bool(has_loop),
        loopback_ceiling_hz=round(loop_ceil, 1) if loop_ceil is not None else None,
        tape_ceiling_hz=round(tape_ceil, 1),
        azimuth_wander_db=round(az_spread, 3),
        belt_drag_pct=round(belt_drag_pct, 4),
        belt_drag_pct_per_min=round(belt_drag_per_min, 4),
        wow_pct=round(med_wow * 100.0, 4),
        flutter_pct=round(med_flt * 100.0, 4),
        dropout_passes=dropout_passes,
        hum_spurs_raw=hum_spurs_raw,
        cable_hum_spurs=cable_hum_spurs,
        tape_hum_spurs=tape_hum_spurs,
        median_h2_db=round(med_h2, 2),
        median_h3_db=round(med_h3, 2),
        farina_h2_db=round(far_h2, 2),
        farina_h3_db=round(far_h3, 2),
        imd_bleed_db=round(med_imd, 2),
        alc_knee_dbfs=round(alc_knee, 2) if alc_knee is not None else None,
        sat_knee_dbfs=round(sat_knee, 2) if sat_knee is not None else None,
        warnings=warnings,
    )
    twin_sec = EmulatorTwinSection(
        usable_ceiling_hz=round(net_ceil, 1),
        snr_db=round(snr_db, 2),
        speed_ratio=round(med_spd, 5),
        belt_drag_pct_per_min=round(belt_drag_per_min, 4),
        wow_depth=round(med_wow, 5),
        flutter_depth=round(med_flt, 5),
        wow_flutter_pct=round(wf_pct, 4),
        saturation_drive=round(sat_drive, 3),
        saturation_asym_dc=round(asym_dc, 4),
        alc_knee_dbfs=round(alc_knee, 2) if alc_knee is not None else None,
        azimuth_wander_db=round(az_spread, 3),
        imd_bleed_db=round(med_imd, 2),
        freq_response_db=[[float(f), round(float(db), 2)] for f, db in zip(RESPONSE_GRID_HZ, net_mag)],
        colored_noise_db=colored_noise_pts,
        hum_spurs=tape_hum_spurs,
    )
    cod_sec = CodecTuningSection(
        recommended_movie_v2_profile=mv2_prof,
        recommended_tape_type=t_type,
        worn_deck=is_worn,
        tx_gain=round(tx_gain, 3),
        speed_init=round(med_spd, 5),
        tbc_window_frac=round(tbc_w, 4),
        doc_span_ratio=round(doc_r, 3),
        hpf_cutoff_hz=72.0 if tape_hum_spurs and hum_pk_f <= 125.0 else 35.0,
        hum_peak_hz=round(hum_pk_f, 1),
        hum_ratio_db=round(hum_pk_db, 2),
        recommended_buffer_ms=round(600.0 + min(800.0, wf_pct * 220.0), 1),
        de_emphasis_db=de_emph,
        pre_emphasis_db=pre_emph,
    )

    return SwappableDeckProfile(
        schema_version="3.0",
        deck_id=deck_id,
        deck_label=deck_label,
        tape_type=tape_type,
        calibrated_at=datetime.now(timezone.utc).isoformat(),
        raw_diagnostics=raw_sec,
        emulator_twin=twin_sec,
        codec_tuning=cod_sec,
    )
