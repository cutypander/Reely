#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nbsc_movie_v2_lab.py - Hidden Movie Mode v2 Tape Simulator, Fault Injector & Qualification CLI
==============================================================================================
Internal developer/engineering harness (kept intentionally out of normal GUI controls):
  - Profile-matched O(1)-RAM analog cassette channel simulator (Type I/II/IV LP/SNR/wow/flutter)
  - 15 ms oxide-flake burst dropout & 150-250 ms dead-gap splice injector
  - Telemetry HUD overlay renderer (`480x360`: cyan frozen tiles, amber DOC, red fault rows)
  - End-to-end qualification runner exporting Guardrail #6 `events.jsonl` + JSON summaries

Pure stdlib at import time (loads NumPy/SciPy/PIL lazily on demand).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
import json
import math
import os
import shutil
import subprocess
import wave
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from .event_hooks import EventHookEmitter, META_DROPOUT_INJECTED
from .nbsc_codec import _OverlapSaveBlockFilter, _load_nbsc_dsp_backends
from .nbsc_live import NBSCStreamDecoder
from .nbsc_movie_v2 import AutoThrottleConfig, encode_movie_v2_wav
from .tape_profiles import TapeProfile, get_tape_profile
from .telemetry import ChannelDropoutSpan, TelemetryEngine


@dataclass(frozen=True)
class TapeSimConfig:
    """Physical tape degradation & fault injection parameters."""

    sr: int = 48000
    hp_hz: float = 35.0
    lp_hz: float = 10800.0
    snr_db: float = 47.0
    ref_rms: float = 0.25
    saturation_drive: float = 1.25
    speed_err: float = 0.006
    wow_depth: float = 0.0018
    wow_hz: float = 1.6
    flutter_depth: float = 0.0007
    flutter_hz: float = 22.0
    dropouts_enabled: bool = False
    dropout_duration_ms: float = 15.0
    dropout_depth_db: float = -34.0
    dropout_taper_ms: float = 1.5
    dropout_times_sec: Optional[Tuple[float, ...]] = None
    splice_gaps_sec: Tuple[Tuple[float, float], ...] = ()
    seed: int = 1337
    # Optional Digital Twin extensions derived from real-world v3 calibration profiles
    freq_response_db: Optional[Tuple[Tuple[float, float], ...]] = None
    colored_noise_db: Optional[Tuple[Tuple[float, float], ...]] = None
    hum_spurs: Tuple[Tuple[float, float], ...] = ()
    saturation_asym_dc: float = 0.0
    alc_knee_level: Optional[float] = None
    alc_attack_ms: float = 25.0
    alc_release_ms: float = 220.0
    speed_drift_pct_per_min: float = 0.0
    azimuth_wander_db: float = 0.0

    @classmethod
    def from_profile(
        cls,
        profile_or_tier: Union[str, TapeProfile] = "type_i",
        *,
        dropouts_enabled: bool = False,
        dropout_duration_ms: float = 15.0,
        dropout_times_sec: Optional[Tuple[float, ...]] = None,
        splice_gaps_sec: Sequence[Tuple[float, float]] = (),
        seed: int = 1337,
    ) -> "TapeSimConfig":
        prof = profile_or_tier if isinstance(profile_or_tier, TapeProfile) else get_tape_profile(profile_or_tier)
        cs = prof.channel_spec
        return cls(
            lp_hz=float(cs.lp_hz),
            snr_db=float(cs.snr_db),
            saturation_drive=float(cs.saturation_drive),
            speed_err=float(cs.speed_err),
            wow_depth=float(cs.wow_depth),
            flutter_depth=float(cs.flutter_depth),
            dropouts_enabled=bool(dropouts_enabled),
            dropout_duration_ms=float(dropout_duration_ms),
            dropout_times_sec=dropout_times_sec,
            splice_gaps_sec=tuple((float(a), float(b)) for a, b in splice_gaps_sec),
            seed=int(seed),
        )

    @classmethod
    def from_calibration_profile(
        cls,
        profile_or_path: Any,
        *,
        dropouts_enabled: bool = False,
        dropout_duration_ms: float = 15.0,
        dropout_times_sec: Optional[Tuple[float, ...]] = None,
        splice_gaps_sec: Sequence[Tuple[float, float]] = (),
        seed: int = 1337,
    ) -> "TapeSimConfig":
        """Construct a Digital Twin `TapeSimConfig` from a v3 `SwappableDeckProfile` or JSON path."""
        from Reely_Core.audio.deck_calibration_v3 import SwappableDeckProfile

        if isinstance(profile_or_path, (str, os.PathLike)):
            prof_v3 = SwappableDeckProfile.load_json(str(profile_or_path))
        elif isinstance(profile_or_path, SwappableDeckProfile):
            prof_v3 = profile_or_path
        elif isinstance(profile_or_path, dict):
            prof_v3 = SwappableDeckProfile.from_dict(profile_or_path)
        else:
            raise TypeError(f"Unsupported calibration profile object: {type(profile_or_path)!r}")

        tw = prof_v3.emulator_twin
        alc_lvl: Optional[float] = None
        if tw.alc_knee_dbfs is not None and float(tw.alc_knee_dbfs) < -0.5:
            alc_lvl = max(0.05, min(0.95, 10.0 ** (float(tw.alc_knee_dbfs) / 20.0)))

        return cls(
            lp_hz=max(2500.0, min(21500.0, float(tw.usable_ceiling_hz))),
            snr_db=max(12.0, min(80.0, float(tw.snr_db))),
            saturation_drive=max(0.0, float(tw.saturation_drive)),
            speed_err=float(tw.speed_ratio) - 1.0,
            wow_depth=max(0.0, float(tw.wow_depth)),
            flutter_depth=max(0.0, float(tw.flutter_depth)),
            dropouts_enabled=bool(dropouts_enabled),
            dropout_duration_ms=float(dropout_duration_ms),
            dropout_times_sec=dropout_times_sec,
            splice_gaps_sec=tuple((float(a), float(b)) for a, b in splice_gaps_sec),
            seed=int(seed),
            freq_response_db=tuple((float(f), float(db)) for f, db in tw.freq_response_db),
            colored_noise_db=tuple((float(f), float(db)) for f, db in tw.colored_noise_db),
            hum_spurs=tuple((float(f), float(db)) for f, db in tw.hum_spurs),
            saturation_asym_dc=float(tw.saturation_asym_dc),
            alc_knee_level=alc_lvl,
            speed_drift_pct_per_min=float(tw.belt_drag_pct_per_min),
            azimuth_wander_db=float(tw.azimuth_wander_db),
        )


class _StreamingWowFlutterResampler:
    """Continuous-phase Catmull-Rom speed-error + wow/flutter resampler in O(1) RAM."""

    def __init__(self, np_mod: Any, cfg: TapeSimConfig) -> None:
        self._np = np_mod
        self.cfg = cfg
        self._buf = np_mod.empty(0, dtype=np_mod.float64)
        self._in_origin: int = 0
        self._total_in: int = 0
        self._out_idx: int = 0
        self._read_pos: float = 0.0

    def _cubic_catmull_rom(self, pos: Any) -> Any:
        np = self._np
        rel = pos - float(self._in_origin)
        i1 = np.floor(rel).astype(np.int64)
        t = rel - i1.astype(np.float64)
        n_b = len(self._buf)
        i0 = np.clip(i1 - 1, 0, n_b - 1)
        ia = np.clip(i1, 0, n_b - 1)
        i2 = np.clip(i1 + 1, 0, n_b - 1)
        i3 = np.clip(i1 + 2, 0, n_b - 1)
        p0, p1, p2, p3 = self._buf[i0], self._buf[ia], self._buf[i2], self._buf[i3]
        t2 = t * t
        t3 = t2 * t
        return 0.5 * (
            (2.0 * p1)
            + (-p0 + p2) * t
            + (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3) * t2
            + (-p0 + 3.0 * p1 - 3.0 * p2 + p3) * t3
        )

    def _emit_ready(self, *, final: bool = False) -> Any:
        np = self._np
        end_avail = float(self._in_origin + len(self._buf))
        safe_limit = (float(self._total_in) - 1.0) if final else (end_avail - 4.0)
        if self._read_pos >= safe_limit or len(self._buf) == 0:
            return np.empty(0, dtype=np.float64)

        sr = float(self.cfg.sr)
        base_r = 1.0 + float(self.cfg.speed_err)
        drift_per_s = (float(self.cfg.speed_drift_pct_per_min) / 100.0) / 60.0
        wow_d = float(self.cfg.wow_depth)
        wow_w = 2.0 * math.pi * float(self.cfg.wow_hz) / sr
        flt_d = float(self.cfg.flutter_depth)
        flt_w = 2.0 * math.pi * float(self.cfg.flutter_hz) / sr
        max_step = max(0.5, base_r + abs(drift_per_s) * 120.0 + abs(wow_d) + abs(flt_d) + 0.02)

        chunks: List[Any] = []
        while self._read_pos < safe_limit:
            est_n = max(1, min(16384, int((safe_limit - self._read_pos) / max_step)))
            idx = np.arange(self._out_idx, self._out_idx + est_n, dtype=np.float64)
            rates = base_r + wow_d * np.sin(wow_w * idx) + flt_d * np.sin(flt_w * idx)
            if abs(drift_per_s) > 1e-9:
                rates = np.maximum(0.40, rates + drift_per_s * (idx / sr))
            cum = np.cumsum(rates)
            pos = self._read_pos + np.concatenate([np.zeros(1, dtype=np.float64), cum[:-1]])
            if pos[-1] >= safe_limit:
                k_take = int(np.count_nonzero(pos < safe_limit))
                if k_take <= 0:
                    break
                pos = pos[:k_take]
                next_pos = self._read_pos + float(cum[k_take - 1])
                n_emitted = k_take
            else:
                next_pos = self._read_pos + float(cum[-1])
                n_emitted = est_n

            chunks.append(self._cubic_catmull_rom(pos))
            self._read_pos = next_pos
            self._out_idx += n_emitted

        if not final:
            keep_from = max(0, int(math.floor(self._read_pos)) - self._in_origin - 3)
            if keep_from > 0:
                self._buf = self._buf[keep_from:].copy()
                self._in_origin += keep_from
        else:
            self._buf = np.empty(0, dtype=np.float64)

        if not chunks:
            return np.empty(0, dtype=np.float64)
        return np.concatenate(chunks) if len(chunks) > 1 else chunks[0]

    def push(self, samples: Any) -> Any:
        np = self._np
        arr = np.asarray(samples, dtype=np.float64).ravel()
        if len(arr) > 0:
            self._buf = np.concatenate([self._buf, arr]) if len(self._buf) > 0 else arr.copy()
            self._total_in += len(arr)
        return self._emit_ready(final=False)

    def flush(self) -> Any:
        np = self._np
        if len(self._buf) == 0:
            return np.empty(0, dtype=np.float64)
        pad = np.full(8, float(self._buf[-1]), dtype=np.float64)
        self._buf = np.concatenate([self._buf, pad])
        return self._emit_ready(final=True)


def _resolve_fault_windows(
    total_frames: int, cfg: TapeSimConfig
) -> Tuple[List[Tuple[int, int, float]], List[Tuple[int, int, float]]]:
    sr = float(cfg.sr)
    total_sec = float(total_frames) / sr
    drop_wins: List[Tuple[int, int, float]] = []
    if cfg.dropouts_enabled and total_frames > 0:
        if cfg.dropout_times_sec is not None:
            times = [float(t) for t in cfg.dropout_times_sec]
        else:
            times = [max(2.75, 0.62 * total_sec)] if total_sec > 3.1 else [0.65 * total_sec]
        dur_s = max(1, int(round(float(cfg.dropout_duration_ms) * sr / 1000.0)))
        depth_lin = 10.0 ** (float(cfg.dropout_depth_db) / 20.0)
        for t_s in times:
            s0 = max(0, min(total_frames - dur_s, int(round(t_s * sr))))
            s1 = min(total_frames, s0 + dur_s)
            if s1 > s0:
                drop_wins.append((s0, s1, depth_lin))

    splice_wins: List[Tuple[int, int, float]] = []
    for t0_s, t1_s in cfg.splice_gaps_sec:
        s0 = max(0, min(total_frames, int(round(float(t0_s) * sr))))
        s1 = max(s0, min(total_frames, int(round(float(t1_s) * sr))))
        if s1 > s0:
            splice_wins.append((s0, s1, 1e-4))
    return drop_wins, splice_wins


def _apply_windows(
    blk: Any, blk_start: int, wins: Sequence[Tuple[int, int, float]], taper_s: int, np_mod: Any
) -> Any:
    if not wins:
        return blk
    blk_end = blk_start + len(blk)
    out = None
    for s0, s1, depth in wins:
        lo = max(blk_start, s0)
        hi = min(blk_end, s1)
        if hi <= lo:
            continue
        if out is None:
            out = blk.copy()
        tp = min(max(1, taper_s), max(1, (s1 - s0) // 4))
        idx = np_mod.arange(lo, hi, dtype=np_mod.float64)
        env = np_mod.full(hi - lo, float(depth), dtype=np_mod.float64)
        left_m = idx < float(s0 + tp)
        if np_mod.any(left_m):
            u = (idx[left_m] - float(s0)) / float(tp)
            env[left_m] = 1.0 - 0.5 * (1.0 - np_mod.cos(math.pi * u)) * (1.0 - float(depth))
        right_m = idx >= float(s1 - tp)
        if np_mod.any(right_m):
            u = (float(s1) - idx[right_m]) / float(tp)
            env[right_m] = 1.0 - 0.5 * (1.0 - np_mod.cos(math.pi * u)) * (1.0 - float(depth))
        out[lo - blk_start : hi - blk_start] *= env
    return out if out is not None else blk


def simulate_tape_wav(
    in_wav: str,
    out_wav: str,
    profile_or_tier: Union[str, TapeProfile, TapeSimConfig] = "type_i",
    *,
    dropouts_enabled: bool = False,
    dropout_duration_ms: float = 15.0,
    dropout_times_sec: Optional[Tuple[float, ...]] = None,
    splice_gaps_sec: Sequence[Tuple[float, float]] = (),
    seed: int = 1337,
    crosstalk_db: float = -28.0,
    azimuth_skew_samples: float = 2.5,
    hook_logger: Optional[EventHookEmitter] = None,
    scene: str = "",
    run_tag: str = "",
) -> Dict[str, Any]:
    """Stream `in_wav` through an O(1)-RAM analog cassette channel & fault injector."""
    np, sp_signal, _ = _load_nbsc_dsp_backends()
    c = (
        profile_or_tier
        if isinstance(profile_or_tier, TapeSimConfig)
        else TapeSimConfig.from_profile(
            profile_or_tier,
            dropouts_enabled=dropouts_enabled,
            dropout_duration_ms=dropout_duration_ms,
            dropout_times_sec=dropout_times_sec,
            splice_gaps_sec=splice_gaps_sec,
            seed=seed,
        )
    )
    os.makedirs(os.path.dirname(os.path.abspath(out_wav)), exist_ok=True)

    with wave.open(in_wav, "rb") as wf_in:
        n_ch = wf_in.getnchannels()
        samp_w = wf_in.getsampwidth()
        sr = wf_in.getframerate()
        n_frames = wf_in.getnframes()
        if n_ch not in (1, 2) or samp_w != 2 or sr != c.sr:
            raise ValueError(f"Expected 48 kHz 16-bit mono/stereo WAV, got ch={n_ch} sw={samp_w} sr={sr}")

        sos_bp = sp_signal.butter(4, [float(c.hp_hz), float(c.lp_hz)], btype="bandpass", fs=float(sr), output="sos")
        has_eq_curve = bool(c.freq_response_db and len(c.freq_response_db) >= 2)
        if has_eq_curve:
            eq_pts = sorted((float(f), float(db)) for f, db in c.freq_response_db)
            eq_f_log = np.log10(np.maximum(20.0, np.asarray([p[0] for p in eq_pts], dtype=np.float64)))
            eq_db_vals = np.clip(np.asarray([p[1] for p in eq_pts], dtype=np.float64), -24.0, 12.0)

            def _apply_bp_and_eq(seg_arr: Any) -> Any:
                y_bp = sp_signal.sosfiltfilt(sos_bp, seg_arr)
                freqs = np.fft.rfftfreq(len(y_bp), d=1.0 / float(sr))
                db_i = np.interp(np.log10(np.maximum(20.0, freqs)), eq_f_log, eq_db_vals, left=0.0, right=eq_db_vals[-1])
                gain = np.power(10.0, db_i / 20.0)
                return np.fft.irfft(np.fft.rfft(y_bp) * gain, n=len(y_bp))

            bp_filter = _OverlapSaveBlockFilter(np, _apply_bp_and_eq, core_size=16384, halo_size=4096)
        else:
            bp_filter = _OverlapSaveBlockFilter(
                np, lambda s: sp_signal.sosfiltfilt(sos_bp, s), core_size=16384, halo_size=4096
            )
        resampler = _StreamingWowFlutterResampler(np, c)

        rng = np.random.default_rng(int(c.seed))
        pink_prev = 0.0
        noise_rms_target = float(c.ref_rms) * (10.0 ** (-float(c.snr_db) / 20.0))
        pink_alpha = 0.35
        pink_var_scale = math.sqrt((1.0 - pink_alpha * pink_alpha) / ((1.0 - pink_alpha) ** 2))
        has_colored_noise = bool(c.colored_noise_db and len(c.colored_noise_db) >= 2)
        if has_colored_noise:
            cn_pts = sorted((float(f), float(db)) for f, db in c.colored_noise_db)
            cn_f_log = np.log10(np.maximum(20.0, np.asarray([p[0] for p in cn_pts], dtype=np.float64)))
            cn_db_vals = np.clip(np.asarray([p[1] for p in cn_pts], dtype=np.float64), -24.0, 24.0)

        drop_wins, splice_wins = _resolve_fault_windows(n_frames, c)
        taper_s = max(1, int(round(float(c.dropout_taper_ms) * float(sr) / 1000.0)))
        if hook_logger is not None:
            for d_idx, (s0, s1, depth_lin) in enumerate(drop_wins):
                hook_logger.emit(
                    META_DROPOUT_INJECTED,
                    source="tape_sim",
                    scene=scene,
                    run_tag=run_tag,
                    region=f"burst_{d_idx}",
                    detail={
                        "s0": int(s0),
                        "s1": int(s1),
                        "t_start_sec": round(float(s0) / float(sr), 4),
                        "duration_ms": round(float(s1 - s0) * 1000.0 / float(sr), 2),
                        "depth_db": round(20.0 * math.log10(max(1e-6, depth_lin)), 2),
                    },
                )

        sat_drive = float(c.saturation_drive)
        sat_asym_dc = float(c.saturation_asym_dc)
        if abs(sat_asym_dc) > 1e-6:
            # Normalize slope around origin with DC bias offset for even-harmonic magnetization asymmetry
            sat_dc_off = math.tanh(max(0.05, sat_drive) * sat_asym_dc)
            sat_norm = 0.5 / max(1e-6, math.tanh(max(0.05, sat_drive) * (1.0 + sat_asym_dc)) - sat_dc_off)
        else:
            sat_dc_off = 0.0
            sat_norm = 1.0 / max(1e-6, math.tanh(sat_drive))

        alc_knee = float(c.alc_knee_level) if (c.alc_knee_level is not None and float(c.alc_knee_level) > 0.02) else 0.0
        alc_env = 0.0
        alc_att_a = math.exp(-1.0 / max(1.0, (float(c.alc_attack_ms) * 0.001) * float(sr))) if alc_knee > 0.0 else 0.0
        alc_rel_a = math.exp(-1.0 / max(1.0, (float(c.alc_release_ms) * 0.001) * float(sr))) if alc_knee > 0.0 else 0.0
        az_wander_db = max(0.0, float(c.azimuth_wander_db))

        bp_cursor = 0
        out_samples = 0

        def _process_bp_block(blk_bp: Any, wf_out: wave.Wave_write) -> None:
            nonlocal bp_cursor, pink_prev, out_samples
            if len(blk_bp) == 0:
                return
            if az_wander_db > 0.1 and len(blk_bp) >= 64:
                t_mid = (float(bp_cursor) + 0.5 * float(len(blk_bp))) / float(sr)
                az_att_db = -0.5 * az_wander_db * (1.0 - math.sin(2.0 * math.pi * 0.075 * t_mid))
                if az_att_db < -0.1:
                    freqs_az = np.fft.rfftfreq(len(blk_bp), d=1.0 / float(sr))
                    tilt = np.clip((freqs_az - 3200.0) / 8000.0, 0.0, 1.0)
                    blk_bp = np.fft.irfft(np.fft.rfft(blk_bp) * np.power(10.0, (az_att_db * tilt) / 20.0), n=len(blk_bp))

            blk_drop = _apply_windows(blk_bp, bp_cursor, drop_wins, taper_s, np)
            w = rng.standard_normal(len(blk_drop))
            if has_colored_noise and len(w) >= 32:
                freqs_n = np.fft.rfftfreq(len(w), d=1.0 / float(sr))
                db_n = np.interp(np.log10(np.maximum(20.0, freqs_n)), cn_f_log, cn_db_vals, left=cn_db_vals[0], right=cn_db_vals[-1])
                sh = np.fft.irfft(np.fft.rfft(w) * np.power(10.0, db_n / 20.0), n=len(w))
                sh_rms = float(np.sqrt(np.mean(sh * sh)))
                if sh_rms > 1e-9:
                    sh = sh * (1.0 / sh_rms)
                blk_noisy = blk_drop + sh * noise_rms_target
            else:
                ar_pink = sp_signal.lfilter([1.0 - pink_alpha], [1.0, -pink_alpha], w)
                decay = pink_alpha ** np.arange(1, len(w) + 1, dtype=np.float64)
                ar_pink = ar_pink + (pink_prev * pink_alpha) * decay
                pink_prev = float(ar_pink[-1])
                blk_noisy = blk_drop + ar_pink * (noise_rms_target * pink_var_scale)

            if c.hum_spurs:
                idx_h = bp_cursor + np.arange(len(blk_noisy), dtype=np.float64)
                t_h = idx_h / float(sr)
                for f_hum, dbfs_hum in c.hum_spurs:
                    if float(f_hum) > 1.0 and float(dbfs_hum) > -110.0:
                        amp_h = math.sqrt(2.0) * (10.0 ** (float(dbfs_hum) / 20.0))
                        blk_noisy = blk_noisy + amp_h * np.sin(2.0 * math.pi * float(f_hum) * t_h)

            # Dead-gap splices mute both carrier and tape hiss across [s0, s1)
            blk_noisy = _apply_windows(blk_noisy, bp_cursor, splice_wins, taper_s, np)
            bp_cursor += len(blk_bp)

            y_rs = resampler.push(blk_noisy)
            if len(y_rs) > 0:
                pcm = np.clip(np.round(y_rs * 32767.0), -32767, 32767).astype("<i2")
                wf_out.writeframes(pcm.tobytes())
                out_samples += len(y_rs)

        if n_ch == 2:
            xtalk_lin = 10.0 ** (float(crosstalk_db) / 20.0)
            az_s = float(azimuth_skew_samples)
            bp_l = _OverlapSaveBlockFilter(
                np,
                (lambda s: np.fft.irfft(np.fft.rfft(sp_signal.sosfiltfilt(sos_bp, s)) * np.power(10.0, np.interp(np.log10(np.maximum(20.0, np.fft.rfftfreq(len(s), d=1.0 / float(sr)))), eq_f_log, eq_db_vals, left=0.0, right=eq_db_vals[-1]) / 20.0), n=len(s)))
                if has_eq_curve
                else (lambda s: sp_signal.sosfiltfilt(sos_bp, s)),
                core_size=16384,
                halo_size=4096,
            )
            bp_r = _OverlapSaveBlockFilter(
                np,
                (lambda s: np.fft.irfft(np.fft.rfft(sp_signal.sosfiltfilt(sos_bp, s)) * np.power(10.0, np.interp(np.log10(np.maximum(20.0, np.fft.rfftfreq(len(s), d=1.0 / float(sr)))), eq_f_log, eq_db_vals, left=0.0, right=eq_db_vals[-1]) / 20.0), n=len(s)))
                if has_eq_curve
                else (lambda s: sp_signal.sosfiltfilt(sos_bp, s)),
                core_size=16384,
                halo_size=4096,
            )
            rs_l = _StreamingWowFlutterResampler(np, c)
            rs_r = _StreamingWowFlutterResampler(np, c)
            rng_r = np.random.default_rng(int(c.seed) + 7919)
            az_pad = max(8, int(math.ceil(abs(az_s))) + 4)
            az_hist = np.zeros(az_pad, dtype=np.float64)
            pos_st = 0

            def _emit_stereo_bp(b_l: Any, b_r: Any, wf_o: wave.Wave_write) -> None:
                nonlocal pos_st, out_samples, az_hist
                n = min(len(b_l), len(b_r))
                if n <= 0:
                    return
                ext_r = np.concatenate([az_hist, b_r[:n]])
                idx_r = az_pad + np.arange(n, dtype=np.float64) - az_s
                r_az = np.interp(np.clip(idx_r, 0.0, float(len(ext_r) - 1)), np.arange(len(ext_r), dtype=np.float64), ext_r)
                az_hist = ext_r[-az_pad:].copy()

                l_xt = b_l[:n] + xtalk_lin * r_az
                r_xt = r_az + xtalk_lin * b_l[:n]
                l_d = _apply_windows(l_xt, pos_st, drop_wins, taper_s, np)
                r_d = _apply_windows(r_xt, pos_st, drop_wins, taper_s, np)
                n_l = rng.standard_normal(n) * noise_rms_target
                n_r = rng_r.standard_normal(n) * noise_rms_target
                l_n = _apply_windows(l_d + n_l, pos_st, splice_wins, taper_s, np)
                r_n = _apply_windows(r_d + n_r, pos_st, splice_wins, taper_s, np)
                pos_st += n
                yl = rs_l.push(l_n)
                yr = rs_r.push(r_n)
                ny = min(len(yl), len(yr))
                if ny > 0:
                    pcm_st = np.clip(np.round(np.column_stack([yl[:ny], yr[:ny]]) * 32767.0), -32767, 32767).astype("<i2")
                    wf_o.writeframes(pcm_st.tobytes())
                    out_samples += ny

            with wave.open(out_wav, "wb") as wf_out:
                wf_out.setnchannels(2)
                wf_out.setsampwidth(2)
                wf_out.setframerate(sr)
                while True:
                    raw = wf_in.readframes(16384)
                    if not raw:
                        break
                    st = np.frombuffer(raw, dtype="<i2").astype(np.float64).reshape((-1, 2)) / 32768.0
                    xl = np.tanh(sat_drive * st[:, 0]) * sat_norm if sat_drive > 0.05 else st[:, 0]
                    xr = np.tanh(sat_drive * st[:, 1]) * sat_norm if sat_drive > 0.05 else st[:, 1]
                    for bl, br in zip(bp_l.push(xl), bp_r.push(xr)):
                        _emit_stereo_bp(bl, br, wf_out)
                for bl, br in zip(bp_l.flush(), bp_r.flush()):
                    _emit_stereo_bp(bl, br, wf_out)
                yl_t = rs_l.flush()
                yr_t = rs_r.flush()
                ny_t = min(len(yl_t), len(yr_t))
                if ny_t > 0:
                    pcm_st = np.clip(np.round(np.column_stack([yl_t[:ny_t], yr_t[:ny_t]]) * 32767.0), -32767, 32767).astype("<i2")
                    wf_out.writeframes(pcm_st.tobytes())
                    out_samples += ny_t
        else:
            with wave.open(out_wav, "wb") as wf_out:
                wf_out.setnchannels(1)
                wf_out.setsampwidth(2)
                wf_out.setframerate(sr)
                while True:
                    raw = wf_in.readframes(16384)
                    if not raw:
                        break
                    x = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
                    if alc_knee > 0.0:
                        # Smooth envelope-following ALC limiter (low THD compression)
                        g_arr = np.ones_like(x)
                        one_att = 1.0 - alc_att_a
                        one_rel = 1.0 - alc_rel_a
                        env_val = alc_env
                        for i_a in range(len(x)):
                            ax = abs(float(x[i_a]))
                            if ax > env_val:
                                env_val = alc_att_a * env_val + one_att * ax
                            else:
                                env_val = alc_rel_a * env_val + one_rel * ax
                            if env_val > alc_knee:
                                g_arr[i_a] = alc_knee / max(1e-6, env_val)
                        alc_env = env_val
                        x = x * g_arr
                    if sat_drive > 0.05:
                        if abs(sat_asym_dc) > 1e-6:
                            x = (np.tanh(sat_drive * (x + sat_asym_dc)) - sat_dc_off) * sat_norm
                        else:
                            x = np.tanh(sat_drive * x) * sat_norm
                    for blk in bp_filter.push(x):
                        _process_bp_block(blk, wf_out)
                for blk in bp_filter.flush():
                    _process_bp_block(blk, wf_out)
                y_tail = resampler.flush()
                if len(y_tail) > 0:
                    pcm_t = np.clip(np.round(y_tail * 32767.0), -32767, 32767).astype("<i2")
                    wf_out.writeframes(pcm_t.tobytes())
                    out_samples += len(y_tail)

    return {
        "in_wav": in_wav,
        "out_wav": out_wav,
        "in_samples": int(n_frames),
        "out_samples": int(out_samples),
        "lp_hz": float(c.lp_hz),
        "snr_db": float(c.snr_db),
        "dropouts_injected": len(drop_wins),
        "dropout_windows": [
            {
                "s0": int(s0),
                "s1": int(s1),
                "t_sec": round(s0 / float(sr), 4),
                "duration_ms": round(float(s1 - s0) * 1000.0 / float(sr), 2),
                "depth_db": round(20.0 * math.log10(max(1e-6, depth_lin)), 2),
            }
            for s0, s1, depth_lin in drop_wins
        ],
        "splices_injected": len(splice_wins),
    }


def render_telemetry_hud(rgb_frame: Any, meta: Dict[str, Any]) -> Any:
    """Render cyan frozen-tile / amber concealed-row / red fault diagnostic HUD via PIL."""
    np, _, _ = _load_nbsc_dsp_backends()
    from PIL import Image, ImageDraw

    arr = np.asarray(rgb_frame, dtype=np.uint8)
    h, w = arr.shape[:2]
    im = Image.fromarray(arr, "RGB").convert("RGBA")
    ov = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(ov)

    # Cyan border around frozen tiles (bitmap == 0) + optional amber velocity arrows
    bm = list(meta.get("bitmap", meta.get("bitmap_48", ())))
    n_bm = len(bm)
    cols = max(1, int(meta.get("grid_cols", 8)))
    rows = max(1, int(meta.get("grid_rows", 12 if n_bm == 96 else 6)))
    if n_bm == rows * cols:
        for ty in range(rows):
            y0 = (ty * h) // rows
            y1 = max(y0 + 1, ((ty + 1) * h) // rows - 1)
            for tx in range(cols):
                if int(bm[ty * cols + tx]) == 0:
                    x0 = (tx * w) // cols
                    x1 = max(x0 + 1, ((tx + 1) * w) // cols - 1)
                    draw.rectangle([x0, y0, x1, y1], outline=(34, 211, 238, 120), width=1)

    mvs = meta.get("motion_vectors")
    if mvs is not None and len(mvs) == rows:
        sx_scale = max(1.0, float(w) / 160.0)
        sy_scale = max(1.0, float(h) / 120.0)
        for ty in range(rows):
            y0 = (ty * h) // rows
            y1 = max(y0 + 1, ((ty + 1) * h) // rows)
            cy = (y0 + y1) // 2
            row_mv = mvs[ty]
            if len(row_mv) != cols:
                continue
            for tx in range(cols):
                vx_v = float(row_mv[tx][0])
                vy_v = float(row_mv[tx][1])
                if (vx_v * vx_v + vy_v * vy_v) >= 1.0:
                    x0 = (tx * w) // cols
                    x1 = max(x0 + 1, ((tx + 1) * w) // cols)
                    cx = (x0 + x1) // 2
                    ex = int(round(cx + vx_v * sx_scale * 1.4))
                    ey = int(round(cy + vy_v * sy_scale * 1.4))
                    draw.line([cx, cy, ex, ey], fill=(250, 204, 21, 230), width=2)
                    draw.ellipse([ex - 2, ey - 2, ex + 2, ey + 2], fill=(251, 146, 60, 240))

    # Amber highlight on concealed dropout rows, red on loss-of-lock
    scale_y = float(h) / 120.0
    is_lol = bool(meta.get("loss_of_lock", False))
    for r_120 in meta.get("dropped_rows", ()):
        y0 = int(round(float(r_120) * scale_y))
        y1 = max(y0 + 1, int(round((float(r_120) + 1.0) * scale_y)))
        color = (239, 68, 68, 95) if is_lol else (245, 158, 11, 80)
        draw.rectangle([0, y0, w - 1, y1], fill=color)

    # Top bar summary
    draw.rectangle([0, 0, w, 16], fill=(12, 12, 16, 195))
    crc_s = "CRC:OK" if meta.get("header_crc_ok", False) else "CRC:ERR"
    bar_txt = (
        f"F{int(meta.get('frame_idx', 0)):03d} | {crc_s} | "
        f"ms={float(meta.get('total_ms', 0.0)):.1f} | L{int(meta.get('throttle_level', 0))} | "
        f"W={int(meta.get('weave_pattern', 0))}:{int(meta.get('weave_flag', 0))}"
    )
    draw.text((4, 2), bar_txt, fill=(244, 244, 245, 255))

    comp = Image.alpha_composite(im, ov).convert("RGB")
    return np.asarray(comp, dtype=np.uint8)


def run_qualification_run(
    clip_path: str,
    profile_or_tier: Union[str, TapeProfile] = "type_i",
    out_dir: str = ".",
    *,
    weave_pattern: Optional[int] = None,
    dropouts_enabled: bool = True,
    dropout_times_sec: Optional[Tuple[float, ...]] = None,
    splice_gaps_sec: Sequence[Tuple[float, float]] = (),
    throttle_cfg: Optional[AutoThrottleConfig] = None,
    max_duration_sec: Optional[float] = None,
    tape_sim_cfg: Optional[TapeSimConfig] = None,
    seed: int = 1337,
) -> Dict[str, Any]:
    """Run hidden end-to-end Movie v2 qualification pipeline and export JSON + JSONL."""
    np, _, _ = _load_nbsc_dsp_backends()
    os.makedirs(out_dir, exist_ok=True)
    prof = profile_or_tier if isinstance(profile_or_tier, TapeProfile) else get_tape_profile(profile_or_tier)
    events_path = os.path.join(out_dir, "events.jsonl")
    timeline_path = os.path.join(out_dir, "events_timeline.jsonl")
    clean_wav = os.path.join(out_dir, f"{prof.name.lower()}_clean.wav")
    clean_tape_wav = os.path.join(out_dir, f"{prof.name.lower()}_clean_tape.wav")
    sim_wav = os.path.join(out_dir, f"{prof.name.lower()}_sim.wav")
    summary_path = os.path.join(out_dir, "qualification_summary.json")

    run_tag = f"qual_{prof.name.lower()}"
    hooks = EventHookEmitter(events_path)
    try:
        enc_res = encode_movie_v2_wav(
            clip_path,
            clean_wav,
            prof,
            weave_pattern=weave_pattern,
            hook_logger=hooks,
            scene=os.path.basename(clip_path),
            run_tag=run_tag,
            max_duration_sec=max_duration_sec,
            collect_truths=True,
            collect_timeline=True,
        )

        # Clean-tape channel baseline (matching speed/bandpass/hiss without fault bursts)
        simulate_tape_wav(
            clean_wav,
            clean_tape_wav,
            prof,
            dropouts_enabled=False,
            seed=seed,
        )

        # Extract unthrottled clean-tape 160x120 references
        clean_refs_160: List[Any] = []

        def _collect_clean(fr: Any) -> None:
            clean_refs_160.append(
                np.frombuffer(fr.rgb_bytes, dtype=np.uint8).reshape((fr.height, fr.width, 3)).copy()
            )

        NBSCStreamDecoder.stream_decode_wav(
            clean_tape_wav, _collect_clean, enable_crt_v2=False
        )

        # Resolve mid-payload dropout timestamp dynamically past leader + initial warm-up
        eff_drop_times = dropout_times_sec
        if dropouts_enabled and eff_drop_times is None and clean_refs_160:
            n_cl = len(clean_refs_160)
            tgt_fi = min(max(4, n_cl // 2), max(0, n_cl - 3))
            d_start_48k = int(enc_res.get("fdm_start_sample", 0))
            fld_samps = int(prof.codec_cfg.field_samples)
            mid_in_s = float(d_start_48k) + (float(tgt_fi) + 0.50) * float(fld_samps)
            eff_drop_times = (round(mid_in_s / float(prof.codec_cfg.sr), 4),)

        throttle_refs_160: Optional[List[Any]] = None
        if throttle_cfg is not None:
            throttle_refs_160 = []

            def _collect_th(fr: Any) -> None:
                throttle_refs_160.append(
                    np.frombuffer(fr.rgb_bytes, dtype=np.uint8).reshape((fr.height, fr.width, 3)).copy()
                )

            NBSCStreamDecoder.stream_decode_wav(
                clean_tape_wav, _collect_th, enable_crt_v2=False, v2_throttle_cfg=throttle_cfg
            )

        if tape_sim_cfg is not None:
            sim_target: Union[TapeProfile, TapeSimConfig] = replace(
                tape_sim_cfg,
                dropouts_enabled=bool(dropouts_enabled),
                dropout_times_sec=eff_drop_times,
                splice_gaps_sec=tuple((float(a), float(b)) for a, b in splice_gaps_sec),
                seed=int(seed),
            )
            sim_stats = simulate_tape_wav(
                clean_wav,
                sim_wav,
                sim_target,
                hook_logger=hooks,
                scene=os.path.basename(clip_path),
                run_tag=run_tag,
            )
        else:
            sim_stats = simulate_tape_wav(
                clean_wav,
                sim_wav,
                prof,
                dropouts_enabled=dropouts_enabled,
                dropout_times_sec=eff_drop_times,
                splice_gaps_sec=splice_gaps_sec,
                seed=seed,
                hook_logger=hooks,
                scene=os.path.basename(clip_path),
                run_tag=run_tag,
            )

        tel = TelemetryEngine(hook_logger=hooks)
        for et in enc_res.get("encoder_truths", []):
            tel.record_encoder_truth(os.path.basename(clip_path), run_tag, et)
        for dw in sim_stats.get("dropout_windows", []):
            tel.record_channel_dropout(
                os.path.basename(clip_path),
                run_tag,
                ChannelDropoutSpan(
                    s0=int(dw["s0"]),
                    s1=int(dw["s1"]),
                    t_start_sec=float(dw["t_sec"]),
                    duration_ms=float(dw["duration_ms"]),
                    depth_db=float(dw["depth_db"]),
                ),
            )

        dec_meta_by_fi: Dict[int, Dict[str, Any]] = {}

        def _collect_sim_meta(fr: Any) -> None:
            m2 = dict(getattr(fr, "movie_v2_meta", None) or {})
            fi_k = int(m2.get("frame_idx", getattr(fr, "frame_index", len(dec_meta_by_fi))))
            dec_meta_by_fi[fi_k] = m2

        _, dec_stats = NBSCStreamDecoder.stream_decode_wav(
            sim_wav,
            _collect_sim_meta,
            enable_crt_v2=True,
            v2_throttle_cfg=throttle_cfg,
            v2_telemetry=tel,
            v2_scene=os.path.basename(clip_path),
            v2_run_tag=run_tag,
            v2_clean_refs_160=clean_refs_160,
            v2_throttle_matched_refs_160=throttle_refs_160,
        )
        tel_summary = tel.summarize()["aggregate"]
    finally:
        hooks.close()

    cc = prof.codec_cfg
    fixed_s = int(cc.vs_samples) + int(cc.hdr_samples) + int(cc.hs)
    nom_line_s = int(cc.nom_line)
    tot_field_s = int(cc.field_samples)
    enc_tl = list(enc_res.get("encoder_timeline", []))
    with open(timeline_path, "w", encoding="utf-8") as tfp:
        for row_t in enc_tl:
            fi_k = int(row_t["field_idx"])
            dm = dec_meta_by_fi.get(fi_k, {})
            crc_ok = bool(dm.get("header_crc_ok", True))
            is_lol = bool(dm.get("loss_of_lock", False))
            dr_n = len(dm.get("dropped_rows", ()))
            merged = dict(row_t)
            merged.update({
                "profile": prof.name,
                "fixed_overhead_samples": fixed_s,
                "nom_line_samples": nom_line_s,
                "field_samples": tot_field_s,
                "header_crc_ok": crc_ok,
                "loss_of_lock": is_lol,
                "concealed_rows": 0 if is_lol else dr_n,
                "unconcealed_rows": dr_n if is_lol else 0,
                "decode_ms": float(dm.get("decode_ms", 0.0)),
                "crt_ms": float(dm.get("crt_ms", 0.0)),
                "throttle_level": int(dm.get("throttle_level", 0)),
            })
            tfp.write(json.dumps(merged) + "\n")

    dirty_proj = summarize_timeline_dirty_row_projection(timeline_path, profile=prof)
    payload = {
        "profile": prof.name,
        "clip": clip_path,
        "encode": {k: v for k, v in enc_res.items() if k not in ("encoder_truths", "encoder_timeline")},
        "channel_sim": sim_stats,
        "decode": dec_stats,
        "telemetry": tel_summary,
        "dirty_row_projection": dirty_proj,
        "events_jsonl": events_path,
        "timeline_jsonl": timeline_path,
    }
    with open(summary_path, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, indent=2)
    return payload


def audit_wav_and_mp4_safety(
    wav_path: str,
    mp4_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Stream-audit WAV & optional MP4 outputs for hardware/software safety & A/V duration alignment."""
    np, _, _ = _load_nbsc_dsp_backends()
    violations: List[str] = []
    wav_info: Dict[str, Any] = {}
    if not os.path.isfile(wav_path):
        return {"safe": False, "wav": wav_info, "mp4": {}, "violations": [f"Missing WAV: {wav_path}"]}

    total_sum = 0.0
    total_sq = 0.0
    total_n = 0
    peak_abs = 0.0
    max_clip_run = 0
    cur_clip_run = 0
    first_samp: Optional[float] = None
    last_samp: float = 0.0

    with wave.open(wav_path, "rb") as wf:
        n_ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        n_frames = wf.getnframes()
        if sr != 48000 or sw != 2 or n_frames <= 0:
            violations.append(f"Invalid WAV format (ch={n_ch}, sw={sw}, sr={sr}, n={n_frames})")
        while True:
            raw = wf.readframes(32768)
            if not raw:
                break
            arr = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
            if len(arr) == 0:
                break
            if first_samp is None:
                first_samp = float(arr[0])
            last_samp = float(arr[-1])
            total_n += len(arr)
            total_sum += float(np.sum(arr))
            total_sq += float(np.sum(arr * arr))
            a_abs = np.abs(arr)
            peak_abs = max(peak_abs, float(np.max(a_abs)))
            clipped = a_abs >= 0.9995
            if np.any(clipped):
                for c_flag in clipped:
                    if c_flag:
                        cur_clip_run += 1
                        if cur_clip_run > max_clip_run:
                            max_clip_run = cur_clip_run
                    else:
                        cur_clip_run = 0
            else:
                cur_clip_run = 0

    dc_offset = (total_sum / float(max(1, total_n))) if total_n > 0 else 0.0
    rms_val = math.sqrt(total_sq / float(max(1, total_n))) if total_n > 0 else 0.0
    first_val = abs(first_samp or 0.0)
    last_val = abs(last_samp)

    if abs(dc_offset) > 0.008:
        violations.append(f"Excessive DC offset: {dc_offset:+.5f}")
    if max_clip_run >= 12:
        violations.append(f"Sustained hard-rail clipping: {max_clip_run} consecutive samples")
    if first_val > 0.05 or last_val > 0.05:
        violations.append(f"Loud boundary transient (head={first_val:.4f}, tail={last_val:.4f})")
    if rms_val > 0.70:
        violations.append(f"Excessive RMS power: {rms_val:.4f}")

    wav_info = {
        "samples": int(total_n),
        "sr": int(sr),
        "dc_offset": round(dc_offset, 6),
        "rms": round(rms_val, 5),
        "peak_abs": round(peak_abs, 5),
        "max_clip_run": int(max_clip_run),
        "head_abs": round(first_val, 5),
        "tail_abs": round(last_val, 5),
    }

    mp4_info: Dict[str, Any] = {}
    if mp4_path is not None:
        if not os.path.isfile(mp4_path):
            violations.append(f"Missing MP4: {mp4_path}")
        else:
            fp_bin = shutil.which("ffprobe")
            if fp_bin:
                raw_j = subprocess.check_output(
                    [fp_bin, "-v", "error", "-show_streams", "-show_format", "-of", "json", mp4_path],
                    text=True,
                )
                probe = json.loads(raw_j)
                streams = probe.get("streams", [])
                vs = [s for s in streams if s.get("codec_type") == "video"]
                as_ = [s for s in streams if s.get("codec_type") == "audio"]
                if not vs or not as_:
                    violations.append(f"MP4 missing streams (video={len(vs)}, audio={len(as_)})")
                else:
                    v_dur = float(vs[0].get("duration") or probe.get("format", {}).get("duration") or 0.0)
                    a_dur = float(as_[0].get("duration") or probe.get("format", {}).get("duration") or 0.0)
                    av_diff = abs(v_dur - a_dur)
                    if v_dur <= 0.0 or a_dur <= 0.0:
                        violations.append(f"Zero MP4 stream duration (v={v_dur:.3f}, a={a_dur:.3f})")
                    if av_diff > 0.30:
                        violations.append(f"MP4 A/V duration skew {av_diff:.3f}s > 0.30s")
                    mp4_info = {
                        "video_codec": vs[0].get("codec_name"),
                        "pix_fmt": vs[0].get("pix_fmt"),
                        "width": int(vs[0].get("width", 0)),
                        "height": int(vs[0].get("height", 0)),
                        "audio_codec": as_[0].get("codec_name"),
                        "video_dur_s": round(v_dur, 4),
                        "audio_dur_s": round(a_dur, 4),
                        "av_diff_s": round(av_diff, 4),
                    }

    return {
        "safe": len(violations) == 0,
        "wav": wav_info,
        "mp4": mp4_info,
        "violations": violations,
    }


def run_escalation_boundary_sweep(
    clip_path: str,
    profile_or_tier: Union[str, TapeProfile] = "type_i",
    out_dir: str = ".",
    *,
    max_duration_sec: Optional[float] = None,
    seed: int = 1337,
) -> Dict[str, Any]:
    """Escalate SNR, bandwidth LP, speed/wow, and dropout ms until regression, recording last-safe rung."""
    np, _, _ = _load_nbsc_dsp_backends()
    os.makedirs(out_dir, exist_ok=True)
    prof = profile_or_tier if isinstance(profile_or_tier, TapeProfile) else get_tape_profile(profile_or_tier)
    cs = prof.channel_spec

    clean_wav = os.path.join(out_dir, f"{prof.name.lower()}_esc_clean.wav")
    clean_tape_wav = os.path.join(out_dir, f"{prof.name.lower()}_esc_clean_tape.wav")
    sim_wav = os.path.join(out_dir, f"{prof.name.lower()}_esc_step.wav")

    enc_res = encode_movie_v2_wav(
        clip_path, clean_wav, prof, max_duration_sec=max_duration_sec, collect_truths=True
    )
    clean_safety = audit_wav_and_mp4_safety(clean_wav)

    simulate_tape_wav(clean_wav, clean_tape_wav, prof, dropouts_enabled=False, seed=seed)
    nominal_safety = audit_wav_and_mp4_safety(clean_tape_wav)

    clean_refs_160: List[Any] = []
    NBSCStreamDecoder.stream_decode_wav(
        clean_tape_wav,
        lambda fr: clean_refs_160.append(
            np.frombuffer(fr.rgb_bytes, dtype=np.uint8).reshape((fr.height, fr.width, 3)).copy()
        ),
        enable_crt_v2=False,
    )

    n_cl = len(clean_refs_160)
    tgt_fi = min(max(4, n_cl // 2), max(0, n_cl - 3))
    mid_in_s = float(enc_res.get("fdm_start_sample", 0)) + (float(tgt_fi) + 0.50) * float(prof.codec_cfg.field_samples)
    mid_t_s = round(mid_in_s / float(prof.codec_cfg.sr), 4)

    def _eval_sim_cfg(sim_cfg: TapeSimConfig) -> Dict[str, Any]:
        # Match clean-tape reference when speed_err escalates beyond nominal
        ref_list = clean_refs_160
        if abs(sim_cfg.speed_err - cs.speed_err) > 1e-5:
            alt_ref_wav = os.path.join(out_dir, "_esc_spd_ref.wav")
            spd_only = TapeSimConfig(
                lp_hz=sim_cfg.lp_hz,
                snr_db=cs.snr_db,
                saturation_drive=cs.saturation_drive,
                speed_err=sim_cfg.speed_err,
                wow_depth=sim_cfg.wow_depth,
                flutter_depth=sim_cfg.flutter_depth,
                dropouts_enabled=False,
                seed=seed,
            )
            simulate_tape_wav(clean_wav, alt_ref_wav, spd_only, dropouts_enabled=False, seed=seed)
            ref_list = []
            NBSCStreamDecoder.stream_decode_wav(
                alt_ref_wav,
                lambda fr: ref_list.append(
                    np.frombuffer(fr.rgb_bytes, dtype=np.uint8).reshape((fr.height, fr.width, 3)).copy()
                ),
                enable_crt_v2=False,
            )

        sim_st = simulate_tape_wav(clean_wav, sim_wav, sim_cfg, seed=seed)
        tel = TelemetryEngine()
        for et in enc_res.get("encoder_truths", []):
            tel.record_encoder_truth(os.path.basename(clip_path), "esc", et)
        for dw in sim_st.get("dropout_windows", []):
            tel.record_channel_dropout(
                os.path.basename(clip_path),
                "esc",
                ChannelDropoutSpan(
                    s0=int(dw["s0"]),
                    s1=int(dw["s1"]),
                    t_start_sec=float(dw["t_sec"]),
                    duration_ms=float(dw["duration_ms"]),
                    depth_db=float(dw["depth_db"]),
                ),
            )
        _, dec_st = NBSCStreamDecoder.stream_decode_wav(
            sim_wav,
            lambda _fr: None,
            enable_crt_v2=False,
            v2_telemetry=tel,
            v2_scene=os.path.basename(clip_path),
            v2_run_tag="esc",
            v2_clean_refs_160=ref_list,
        )
        tax = tel.summarize()["aggregate"]["taxonomy_unit_counts"]
        crc = float(dec_st.get("header_crc_pass_pct", 0.0))
        lol = int(dec_st.get("loss_of_lock_fields", 0))
        faults = int(tax.get("UNCONCEALED_FAULT", 0))
        passed = (crc == 100.0) and (faults == 0) and (lol == 0)
        return {"passed": passed, "crc_pct": crc, "faults": faults, "lol": lol}

    # Build escalation ladders per axis
    lp_step = 600.0 if prof.profile_id == 0 else (800.0 if prof.profile_id == 1 else 1000.0)
    snr_vals = [float(cs.snr_db) - 3.0 * k for k in range(12) if float(cs.snr_db) - 3.0 * k >= 20.0]
    lp_vals = [float(cs.lp_hz) - lp_step * k for k in range(12) if float(cs.lp_hz) - lp_step * k >= 0.55 * float(cs.lp_hz)]
    spd_mults = [1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0]
    drop_ms_vals = [10.0, 15.0, 20.0, 25.0, 30.0, 40.0, 55.0]

    def _run_axis(axis_name: str, rungs: List[Any], build_cfg: Callable[[Any], TapeSimConfig]) -> Dict[str, Any]:
        last_safe = None
        cliff = None
        history: List[Dict[str, Any]] = []
        for val in rungs:
            ev = _eval_sim_cfg(build_cfg(val))
            entry = {"value": round(float(val), 2), **ev}
            history.append(entry)
            if ev["passed"]:
                last_safe = entry
            else:
                cliff = entry
                break
        return {
            "axis": axis_name,
            "nominal": round(float(rungs[0]), 2),
            "last_safe": last_safe,
            "regression_cliff": cliff,
            "history": history,
        }

    axes = {
        "snr_db": _run_axis(
            "snr_db",
            snr_vals,
            lambda v: TapeSimConfig(
                lp_hz=cs.lp_hz, snr_db=v, saturation_drive=cs.saturation_drive,
                speed_err=cs.speed_err, wow_depth=cs.wow_depth, flutter_depth=cs.flutter_depth,
                dropouts_enabled=False, seed=seed,
            ),
        ),
        "lp_hz": _run_axis(
            "lp_hz",
            lp_vals,
            lambda v: TapeSimConfig(
                lp_hz=v, snr_db=cs.snr_db, saturation_drive=cs.saturation_drive,
                speed_err=cs.speed_err, wow_depth=cs.wow_depth, flutter_depth=cs.flutter_depth,
                dropouts_enabled=False, seed=seed,
            ),
        ),
        "speed_wow_mult": _run_axis(
            "speed_wow_mult",
            spd_mults,
            lambda m: TapeSimConfig(
                lp_hz=cs.lp_hz, snr_db=cs.snr_db, saturation_drive=cs.saturation_drive,
                speed_err=cs.speed_err * m, wow_depth=cs.wow_depth * m, flutter_depth=cs.flutter_depth * m,
                dropouts_enabled=False, seed=seed,
            ),
        ),
        "dropout_ms": _run_axis(
            "dropout_ms",
            drop_ms_vals,
            lambda dms: TapeSimConfig(
                lp_hz=cs.lp_hz, snr_db=cs.snr_db, saturation_drive=cs.saturation_drive,
                speed_err=cs.speed_err, wow_depth=cs.wow_depth, flutter_depth=cs.flutter_depth,
                dropouts_enabled=True, dropout_duration_ms=dms, dropout_times_sec=(mid_t_s,), seed=seed,
            ),
        ),
    }

    summary = {
        "profile": prof.name,
        "clip": clip_path,
        "clean_wav_safety": clean_safety,
        "nominal_sim_safety": nominal_safety,
        "axes": axes,
    }
    with open(os.path.join(out_dir, "escalation_summary.json"), "w", encoding="utf-8") as fp:
        json.dump(summary, fp, indent=2)
    return summary


def run_vsync_ab_benchmark(
    profiles: Sequence[str] = ("TYPE_I_FERRIC", "TYPE_II_CHROME", "TYPE_IV_METAL"),
    out_json_path: Optional[str] = None,
    *,
    n_fields: int = 12,
    seed: int = 1337,
) -> Dict[str, Any]:
    """Lab-only A/B benchmark comparing full-length (72-96s) V-Sync pulses:
    (a) current (640, 780) Hz tones,
    (b) prototype (1500, 2300) Hz tones, and
    (c) constant-envelope 1100<->3100 Hz linear chirp + speed-scaled analytic complex matched filter.
    Zero production wire-format modifications.
    """
    np, sp_signal, _ = _load_nbsc_dsp_backends()
    from .nbsc_movie_v2 import _MovieFDMEncoderStream

    sr = 48000
    candidates = (
        ("tones_640_780", "tone", (640.0, 780.0)),
        ("tones_1500_2300", "tone", (1500.0, 2300.0)),
        ("chirp_1100_3100", "chirp", (1100.0, 3100.0)),
    )
    rng = np.random.default_rng(int(seed))
    results: List[Dict[str, Any]] = []

    def _build_vsync_wave(kind: str, f_pair: Tuple[float, float], n_vs: int, fi: int) -> Any:
        t_vs = np.arange(n_vs, dtype=np.float64) / float(sr)
        win_vs = np.ones(n_vs, dtype=np.float64)
        if n_vs > 16:
            win_vs[:8] = np.linspace(0.2, 1.0, 8)
            win_vs[-8:] = np.linspace(1.0, 0.2, 8)
        if kind == "tone":
            f_hz = float(f_pair[fi % 2])
            return 0.78 * np.sin(2.0 * math.pi * f_hz * t_vs) * win_vs
        f_lo, f_hi = float(f_pair[0]), float(f_pair[1])
        f_start, f_end = (f_lo, f_hi) if (fi % 2 == 0) else (f_hi, f_lo)
        dur = float(n_vs) / float(sr)
        k_r = (f_end - f_start) / max(1e-6, dur)
        phi = 2.0 * math.pi * (f_start * t_vs + 0.5 * k_r * (t_vs * t_vs))
        return 0.78 * np.sin(phi) * win_vs

    def _eval_candidate(
        prof: TapeProfile, kind: str, f_pair: Tuple[float, float], scenario: str
    ) -> Dict[str, Any]:
        c = prof.codec_cfg
        cs = prof.channel_spec
        n_vs = int(c.vs_samples)
        field_len = int(c.field_samples)

        # Build realistic baseband stream: lead pad + n_fields alternating F0/F1 fields + tail pad
        lead = 300
        bb_chunks = [np.zeros(lead, dtype=np.float64)]
        sync_p = np.concatenate([np.full(c.hs // 2, -0.92), np.full(c.hs - (c.hs // 2), +0.92)])
        hdr_noise_template = 0.65 * np.sign(rng.standard_normal(c.hdr_bits * c.hdr_spb))
        line_body_len = c.nom_line - c.hs

        true_centers_in: List[int] = []
        guard_spans_in: List[Tuple[int, int]] = []
        cursor = lead
        for fi in range(n_fields):
            vs_w = _build_vsync_wave(kind, f_pair, n_vs, fi)
            true_centers_in.append(cursor + n_vs // 2)
            bb_chunks.append(vs_w)
            g0 = cursor + n_vs
            guard_spans_in.append((g0, g0 + c.hdr_guard))
            bb_chunks.append(np.zeros(c.hdr_guard, dtype=np.float64))
            bb_chunks.append(hdr_noise_template)
            bb_chunks.append(np.zeros(c.hdr_guard, dtype=np.float64))
            for li in range(c.lines_per_field):
                bb_chunks.append(sync_p)
                body = 0.35 * np.sin(2.0 * math.pi * (0.04 + 0.01 * ((li + fi) % 7)) * np.arange(line_body_len))
                bb_chunks.append(body)
            bb_chunks.append(sync_p)
            cursor += field_len
        bb_chunks.append(np.zeros(600, dtype=np.float64))
        bb = np.concatenate(bb_chunks)

        # Modulate to RF FDM band, pass through scenario channel, then SSB-demodulate back to baseband
        fdm = _MovieFDMEncoderStream(
            np,
            pilot_hz=c.pilot_hz,
            audio_lp_hz=c.audio_lp_hz,
            vbb_hi_hz=c.vbb_hi_hz,
            audio_gain=0.55,
            sr=sr,
        )
        aud_bed = 0.25 * np.sin(2.0 * math.pi * 440.0 * (np.arange(len(bb)) / float(sr)))
        rf_blocks = list(fdm.push(bb, aud_bed)) + list(fdm.flush())
        rf = np.concatenate(rf_blocks)

        # Scenario channel parameters
        lp_hz = float(cs.lp_hz)
        snr_db = float(cs.snr_db)
        speed_err = float(cs.speed_err)
        wow_d = float(cs.wow_depth)
        flt_d = float(cs.flutter_depth)
        speed_init = 1.0 + speed_err
        phase_theta = 0.65
        add_head_bump = False
        splice_field_idx: Optional[int] = None

        if scenario == "nominal_tape":
            pass
        elif scenario == "uncomp_speed_4pct":
            speed_err = 0.040
            speed_init = 1.0  # intentionally uncompensated to expose range-Doppler coupling
        elif scenario == "comp_speed_4pct_wow":
            speed_err = 0.040
            speed_init = 1.040
            wow_d = cs.wow_depth * 3.0
            flt_d = cs.flutter_depth * 3.0
        elif scenario == "head_bump_low_tilt":
            add_head_bump = True
            phase_theta = 1.570796  # 90-degree phase rotation + low-end head tilt
        elif scenario == "lp_cliff_and_splice":
            lp_hz = 8400.0 if prof.profile_id == 0 else (10000.0 if prof.profile_id == 1 else 10500.0)
            snr_db = 22.0
            splice_field_idx = max(3, n_fields // 2)

        # Apply saturation -> LP/BPF -> noise -> speed+wow+flutter -> optional splice
        sat_d = float(cs.saturation_drive)
        rf_ch = np.tanh(sat_d * rf) / max(1e-6, math.tanh(sat_d))
        sos_bp = sp_signal.butter(4, [35.0, lp_hz], btype="bandpass", fs=float(sr), output="sos")
        rf_ch = sp_signal.sosfiltfilt(sos_bp, rf_ch)

        if add_head_bump:
            sos_hb_hp = sp_signal.butter(2, 240.0, btype="highpass", fs=float(sr), output="sos")
            rf_ch = sp_signal.sosfilt(sos_hb_hp, rf_ch)

        noise_sigma = 0.25 * (10.0 ** (-snr_db / 20.0))
        rf_ch = rf_ch + rng.standard_normal(len(rf_ch)) * noise_sigma

        idx_out = np.arange(len(rf_ch), dtype=np.float64)
        rates = (1.0 + speed_err) + wow_d * np.sin(2.0 * math.pi * 1.6 * idx_out / float(sr)) + flt_d * np.sin(
            2.0 * math.pi * 22.0 * idx_out / float(sr)
        )
        pos_in = np.concatenate([np.zeros(1), np.cumsum(rates[:-1])])
        valid_mask = pos_in < float(len(rf_ch) - 2)
        pos_in = pos_in[valid_mask]
        i0 = np.floor(pos_in).astype(np.int64)
        frac = pos_in - i0.astype(np.float64)
        rf_rs = rf_ch[i0] * (1.0 - frac) + rf_ch[i0 + 1] * frac

        sp0_s = -1
        sp1_s = -1
        if splice_field_idx is not None:
            sp_c = int(round((true_centers_in[splice_field_idx] + n_vs // 2) / (1.0 + speed_err)))
            sp0_s = max(0, sp_c - int(0.08 * sr))
            sp1_s = min(len(rf_rs), sp_c + int(0.12 * sr))
            rf_rs[sp0_s:sp1_s] *= 1e-4

        # SSB complex downconvert back around speed_init * pilot_hz
        t_rs = np.arange(len(rf_rs), dtype=np.float64) / float(sr)
        analytic = sp_signal.hilbert(rf_rs)
        carrier = np.exp(-1j * (2.0 * math.pi * (float(c.pilot_hz) * speed_init) * t_rs + phase_theta))
        bb_rx_raw = np.real(analytic * carrier)
        sos_vid_lp = sp_signal.butter(4, min(float(sr) * 0.45, float(c.vbb_hi_hz) * speed_init * 1.05), btype="lowpass", fs=float(sr), output="sos")
        bb_rx = sp_signal.sosfiltfilt(sos_vid_lp, bb_rx_raw)

        # Speed-scaled V-Sync scoring bank (Guardrail #1)
        vs_len_s = max(32, int(round(float(n_vs) / speed_init)))
        kern_vs = np.ones(vs_len_s, dtype=np.float64) / float(vs_len_s)
        pad = vs_len_s
        if kind == "chirp":
            t_t = np.arange(vs_len_s, dtype=np.float64) / float(sr)
            win_t = np.ones(vs_len_s, dtype=np.float64)
            if vs_len_s > 16:
                win_t[:8] = np.linspace(0.2, 1.0, 8)
                win_t[-8:] = np.linspace(1.0, 0.2, 8)
            w_sq_rev = (win_t * win_t)[::-1]
            h_energy = max(1e-9, float(np.sum(w_sq_rev)))
            dur_t = float(vs_len_s) / float(sr)
            f0_s = float(f_pair[0]) * speed_init
            f1_s = float(f_pair[1]) * speed_init
            templates = []
            for f_a, f_b in ((f0_s, f1_s), (f1_s, f0_s)):
                k_t = (f_b - f_a) / max(1e-6, dur_t)
                phi_t = 2.0 * math.pi * (f_a * t_t + 0.5 * k_t * (t_t * t_t))
                # Reverse conjugate for Cauchy-Schwarz normalized complex matched filter
                templates.append((win_t * np.exp(-1j * phi_t))[::-1])

        eff_scale = float(len(pos_in)) / max(1.0, float(pos_in[-1]))
        eval_indices = [
            fi
            for fi in range(1, n_fields - 1)
            if sp0_s < 0 or not (sp0_s - vs_len_s <= (float(true_centers_in[fi]) * eff_scale) <= sp1_s + vs_len_s)
        ]

        detects = 0
        confusions = 0
        psrs: List[float] = []
        cross_margins: List[float] = []
        abs_errs: List[float] = []
        signed_errs_f0: List[float] = []
        signed_errs_f1: List[float] = []
        guard_ring_dbs: List[float] = []

        half_search = int(round(0.11 * float(field_len) / speed_init))
        excl_half = max(8, vs_len_s // 2)

        for fi in eval_indices:
            true_c_out = float(true_centers_in[fi]) * eff_scale
            w0 = max(0, int(round(true_c_out)) - half_search - pad)
            w1 = min(len(bb_rx), int(round(true_c_out)) + half_search + pad)
            seg = bb_rx[w0:w1]
            if len(seg) < 2 * pad + 16:
                continue
            sl = slice(pad, len(seg) - pad)
            t_seg = np.arange(len(seg), dtype=np.float64) / float(sr)

            if kind == "tone":
                rms_seg = np.maximum(0.004, np.sqrt(np.maximum(1e-5, np.convolve(seg * seg, kern_vs, mode="same"))))
            else:
                local_e = np.convolve(seg * seg, w_sq_rev, mode="same")
                rms_seg = np.maximum(0.004 * math.sqrt(h_energy), np.sqrt(np.maximum(1e-8, h_energy * local_e)))

            scores_by_f = []
            for cand_i in (0, 1):
                if kind == "tone":
                    f_hz = float(f_pair[cand_i]) * speed_init
                    mix = seg * np.exp(-1j * 2.0 * math.pi * f_hz * t_seg)
                    env = np.abs(np.convolve(mix, kern_vs, mode="same"))
                    sc = (env / rms_seg)[sl]
                else:
                    # Multiply by sqrt(2) so peak amplitude aligns with [0..1] scale (real signal on complex template -> 1/sqrt(2))
                    env = np.abs(np.convolve(seg, templates[cand_i], mode="same")) * math.sqrt(2.0)
                    sc = (env / rms_seg)[sl]
                scores_by_f.append(sc)

            sc_true = scores_by_f[fi % 2]
            sc_wrong = scores_by_f[1 - (fi % 2)]
            pk_rel = int(np.argmax(sc_true))
            pk_val = float(sc_true[pk_rel])
            wrong_at_pk = float(np.max(sc_wrong))
            det_c = float(w0 + pad + pk_rel)
            err = det_c - true_c_out

            # Sidelobe floor outside +-vs_len_s//2 of peak
            sl_mask = np.ones(len(sc_true), dtype=bool)
            sl_mask[max(0, pk_rel - excl_half) : min(len(sc_true), pk_rel + excl_half + 1)] = False
            sidelobe = float(np.max(sc_true[sl_mask])) if np.any(sl_mask) else 0.01
            psr = pk_val / max(1e-4, sidelobe)

            is_right_field = pk_val > wrong_at_pk
            is_locked = pk_val >= 0.40 and abs(err) <= float(vs_len_s // 2)
            if is_locked and is_right_field:
                detects += 1
            if not is_right_field:
                confusions += 1
            psrs.append(psr)
            cross_margins.append(pk_val - wrong_at_pk)
            abs_errs.append(abs(err))
            if fi % 2 == 0:
                signed_errs_f0.append(err)
            else:
                signed_errs_f1.append(err)

            g0_in, g1_in = guard_spans_in[fi]
            g0_o = max(0, int(round(g0_in * eff_scale)) + 1)
            g1_o = min(len(bb_rx), int(round(g1_in * eff_scale)) - 1)
            if g1_o > g0_o:
                g_rms = float(np.sqrt(np.mean(bb_rx[g0_o:g1_o] ** 2)))
                guard_ring_dbs.append(20.0 * math.log10(max(1e-6, g_rms / 0.50)))

        n_ev = max(1, len(eval_indices))
        f0_m = float(np.mean(signed_errs_f0)) if signed_errs_f0 else 0.0
        f1_m = float(np.mean(signed_errs_f1)) if signed_errs_f1 else 0.0
        return {
            "detect_rate_pct": round(100.0 * float(detects) / float(n_ev), 2),
            "field_confusion_pct": round(100.0 * float(confusions) / float(n_ev), 2),
            "psr_mean": round(float(np.mean(psrs)) if psrs else 0.0, 3),
            "cross_margin_mean": round(float(np.mean(cross_margins)) if cross_margins else 0.0, 4),
            "timing_mae_samples": round(float(np.mean(abs_errs)) if abs_errs else 0.0, 3),
            "timing_f0_f1_skew_samples": round(abs(f0_m - f1_m), 3),
            "header_guard_ringing_db": round(float(np.mean(guard_ring_dbs)) if guard_ring_dbs else -99.0, 2),
        }

    scenarios = (
        "nominal_tape",
        "uncomp_speed_4pct",
        "comp_speed_4pct_wow",
        "head_bump_low_tilt",
        "lp_cliff_and_splice",
    )
    for pname in profiles:
        prof = get_tape_profile(pname)
        for scen in scenarios:
            row_sc: Dict[str, Any] = {
                "profile": prof.name,
                "vs_samples": int(prof.codec_cfg.vs_samples),
                "scenario": scen,
                "candidates": {},
            }
            for cname, kind, f_pair in candidates:
                row_sc["candidates"][cname] = _eval_candidate(prof, kind, f_pair, scen)
            results.append(row_sc)

    out_payload = {"schema": "vsync_ab_v1", "rows": results}
    if out_json_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_json_path)), exist_ok=True)
        with open(out_json_path, "w", encoding="utf-8") as fp:
            json.dump(out_payload, fp, indent=2)
    return out_payload


def _load_timeline_rows(jsonl_path: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not os.path.isfile(jsonl_path):
        return rows
    with open(jsonl_path, "r", encoding="utf-8") as fp:
        for ln in fp:
            s = ln.strip()
            if not s:
                continue
            try:
                rows.append(json.loads(s))
            except Exception:
                continue
    return rows


def summarize_timeline_dirty_row_projection(
    jsonl_path: str,
    *,
    profile: Optional[TapeProfile] = None,
) -> Dict[str, Any]:
    """Compute theoretical variable-length dirty-row packing FPS from `events_timeline.jsonl`."""
    rows = _load_timeline_rows(jsonl_path)
    if not rows:
        return {
            "fields": 0,
            "baseline_fps": 0.0,
            "projected_mean_fps": 0.0,
            "projected_p50_fps": 0.0,
            "projected_p90_fps": 0.0,
            "mean_active_lines": 0.0,
            "line_savings_pct": 0.0,
        }

    first = rows[0]
    prof_obj = profile if profile is not None else get_tape_profile(str(first.get("profile", "type_i")))
    cc = prof_obj.codec_cfg
    sr = float(cc.sr)
    fixed_s = int(first.get("fixed_overhead_samples", int(cc.vs_samples) + int(cc.hdr_samples) + int(cc.hs)))
    nom_line = int(first.get("nom_line_samples", int(cc.nom_line)))
    base_lines = int(cc.lines_per_field)
    base_samples = fixed_s + base_lines * nom_line
    base_fps = sr / float(max(1, base_samples))

    proj_fps_list: List[float] = []
    act_lines_list: List[int] = []
    has_actual_vlen = any(
        ("tx_lines_count" in r) and ("dt_ms" in r) and not bool(r.get("mode_swap", False)) and int(r.get("tx_lines_count", 0)) > 0
        for r in rows
    )
    if has_actual_vlen:
        dt_sum_s = 0.0
        for r in rows:
            if bool(r.get("mode_swap", False)) or int(r.get("tx_lines_count", 0)) <= 0:
                continue
            act_lines = int(r["tx_lines_count"])
            dt_s = max(1e-6, float(r.get("dt_ms", 0.0)) / 1000.0)
            f_fps = float(r.get("inst_fps", 1.0 / dt_s))
            act_lines_list.append(act_lines)
            proj_fps_list.append(f_fps)
            dt_sum_s += dt_s
        n = max(1, len(proj_fps_list))
        proj_sorted = sorted(proj_fps_list) if proj_fps_list else [base_fps]
        mean_lines = (sum(act_lines_list) / float(n)) if act_lines_list else float(base_lines)
        eff_mean_fps = (float(len(act_lines_list)) / max(1e-6, dt_sum_s)) if act_lines_list else base_fps
    else:
        for r in rows:
            f_rows = max(0, min(int(cc.grid_rows) - 1, int(r.get("frozen_rows", 0))))
            if bool(r.get("scene_cut", False)):
                act_bands = int(cc.grid_rows)
            else:
                act_bands = max(1, int(cc.grid_rows) - f_rows)
            act_lines = max(10, min(base_lines, int(round((float(act_bands) / float(cc.grid_rows)) * float(base_lines)))))
            samp = fixed_s + act_lines * nom_line
            proj_fps_list.append(sr / float(max(1, samp)))
            act_lines_list.append(act_lines)

        proj_sorted = sorted(proj_fps_list)
        n = len(proj_sorted)
        mean_lines = sum(act_lines_list) / float(n)
        total_time_s = sum((fixed_s + al * nom_line) / sr for al in act_lines_list)
        eff_mean_fps = float(n) / max(1e-6, total_time_s)
    pct_boost = ((eff_mean_fps / max(1e-6, base_fps)) - 1.0) * 100.0
    return {
        "fields": n,
        "profile": prof_obj.name,
        "has_actual_vlen": bool(has_actual_vlen),
        "baseline_fps": round(base_fps, 3),
        "projected_mean_fps": round(eff_mean_fps, 3),
        "projected_p50_fps": round(proj_sorted[len(proj_sorted) // 2], 3),
        "projected_p90_fps": round(proj_sorted[min(len(proj_sorted) - 1, int(0.90 * (len(proj_sorted) - 1)))], 3),
        "mean_active_lines": round(mean_lines, 2),
        "line_savings_pct": round(100.0 * (1.0 - mean_lines / float(max(1, base_lines))), 2),
        "fps_boost_pct": round(pct_boost, 1),
    }


def render_timeline_graph(
    jsonl_path: str,
    out_png_path: str,
    *,
    width: int = 1800,
    height: int = 1000,
) -> Dict[str, Any]:
    """Render a stacked 4-track ms-accurate PIL PNG graph from `events_timeline.jsonl`."""
    _np, _, _ = _load_nbsc_dsp_backends()
    from PIL import Image, ImageDraw

    rows = _load_timeline_rows(jsonl_path)
    if not rows:
        raise ValueError(f"Empty or missing timeline JSONL: {jsonl_path}")

    proj = summarize_timeline_dirty_row_projection(jsonl_path)
    W = max(1200, int(width))
    H = max(720, int(height))
    bg = (14, 15, 20)
    panel_bg = (22, 24, 32)
    grid_c = (44, 48, 62)
    txt_c = (232, 234, 242)
    muted_c = (152, 158, 178)

    im = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(im)

    t0_min = float(rows[0].get("t_start_ms", 0.0))
    t1_max = max(t0_min + 100.0, float(rows[-1].get("t_end_ms", t0_min + 1000.0)))
    span_ms = max(100.0, t1_max - t0_min)

    cc_prof = get_tape_profile(str(proj.get("profile", "type_i"))).codec_cfg
    base_fps_val = float(proj["baseline_fps"] or cc_prof.fps)
    max_fc = max(3600.0, float(cc_prof.audio_lp_hz))
    first_r = rows[0]
    first_bm_hex = str(first_r.get("bitmap_hex") or first_r.get("bitmap_48_hex") or "")
    if "n_tiles" in first_r:
        n_tiles_disp = max(1, int(first_r["n_tiles"]))
    elif len(first_bm_hex) >= 24:
        n_tiles_disp = 96
    else:
        n_tiles_disp = 48
    bm_bytes_len = max(1, (n_tiles_disp + 7) // 8)
    t3_track_title = f"3. Motion & {n_tiles_disp}-Tile Strip"
    t3_tile_lbl = f"{n_tiles_disp} Tiles"

    def _measure_text_w(text_s: str) -> float:
        if hasattr(draw, "textlength"):
            return float(draw.textlength(text_s))
        if hasattr(draw, "textbbox"):
            box = draw.textbbox((0, 0), text_s)
            return float(box[2] - box[0])
        return float(len(text_s) * 7)

    has_actual_vlen = bool(proj.get("has_actual_vlen", False))
    gutter_proj_lbl = (
        f"Mean {proj['projected_mean_fps']:.2f} fps"
        if has_actual_vlen
        else f"Proj {proj['projected_mean_fps']:.2f} fps"
    )
    gutter_labels = (
        "1. FPS & Cadence",
        f"Nom {base_fps_val:.2f} fps",
        "Inst (Cyan)",
        gutter_proj_lbl,
        "2. Weave / Mode",
        "Cut/Full = Red",
        "Part+W = Amber",
        "Part/Prog = Blue",
        "Hold = Emerald",
        t3_track_title,
        "MAD (Yellow)",
        "P90 (Orange)",
        "Frozen % (Gray)",
        t3_tile_lbl,
        "(Cyan = Active)",
        "4. Audio LP & Health",
        f"AudLP <= {max_fc:.0f} Hz",
        "Latency ms (Purple)",
        "CRC / DOC Health",
    )
    max_label_w = max(_measure_text_w(lbl) for lbl in gutter_labels)
    ML = max(188, int(math.ceil(max_label_w)) + 26)
    MR, MT, MB = 36, 48, 40
    PW = W - ML - MR

    def _tx(t_ms: float) -> int:
        u = max(0.0, min(1.0, (float(t_ms) - t0_min) / span_ms))
        return int(round(ML + u * float(PW)))

    if has_actual_vlen:
        boost_pct_val = float(proj.get("fps_boost_pct", 0.0))
        proj_title = (
            f"Achieved: {proj['projected_mean_fps']:.2f} vs {proj['baseline_fps']:.2f} FPS "
            f"(+{boost_pct_val:.0f}%, -{proj['line_savings_pct']:.1f}% lines)"
        )
    else:
        proj_title = (
            f"Dirty-Row Projection: {proj['projected_mean_fps']:.2f} vs {proj['baseline_fps']:.2f} FPS, "
            f"-{proj['line_savings_pct']:.1f}% lines"
        )
    title = (
        f"NBSC+ Movie v2 Timeline ({proj.get('profile', 'UNKNOWN')} | "
        f"{len(rows)} fields | {(t1_max - t0_min) / 1000.0:.2f}s | {proj_title})"
    )
    draw.text((ML, 16), title, fill=txt_c)

    # 4 vertical tracks sharing the synchronized ms x-axis
    gap = 18
    bottom_y = H - MB - 18
    avail_h = max(320, bottom_y - MT - 3 * gap)
    h1 = int(round(0.23 * avail_h))
    h2 = int(round(0.19 * avail_h))
    h3 = int(round(0.35 * avail_h))
    h4 = avail_h - h1 - h2 - h3
    y_t1_0, y_t1_1 = MT, MT + h1
    y_t2_0, y_t2_1 = y_t1_1 + gap, y_t1_1 + gap + h2
    y_t3_0, y_t3_1 = y_t2_1 + gap, y_t2_1 + gap + h3
    y_t4_0, y_t4_1 = y_t3_1 + gap, y_t3_1 + gap + h4

    tracks = [
        ("1. FPS & Cadence", y_t1_0, y_t1_1),
        ("2. Weave / Mode", y_t2_0, y_t2_1),
        (t3_track_title, y_t3_0, y_t3_1),
        ("4. Audio LP & Health", y_t4_0, y_t4_1),
    ]
    for label_t, y0, y1 in tracks:
        draw.rectangle([ML, y0, W - MR, y1], fill=panel_bg, outline=grid_c, width=1)
        draw.text((12, y0 + 8), label_t, fill=txt_c)

    # Vertical grid ticks in seconds
    tot_s = span_ms / 1000.0
    step_s = 1.0 if tot_s <= 12.0 else (2.0 if tot_s <= 26.0 else 5.0)
    t_tick = 0.0
    while t_tick <= tot_s + 1e-6:
        gx = _tx(t0_min + t_tick * 1000.0)
        for _lbl, y0, y1 in tracks:
            draw.line([gx, y0, gx, y1], fill=grid_c, width=1)
        draw.text((max(ML, gx - 10), bottom_y + 8), f"{t_tick:.0f}s", fill=muted_c)
        t_tick += step_s

    # Track 1: Instantaneous FPS (cyan), projected dirty-row or mean achieved FPS (green), baseline FPS
    t1_y0, t1_y1 = tracks[0][1] + 10, tracks[0][2] - 12
    max_obs_fps = max((float(r.get("inst_fps", 0.0)) for r in rows), default=0.0)
    max_fps_y = max(14.0, proj["projected_p90_fps"] * 1.15, max_obs_fps * 1.10)
    by = int(round(t1_y1 - min(1.0, base_fps_val / max_fps_y) * float(t1_y1 - t1_y0)))
    draw.line([ML, by, W - MR, by], fill=(120, 130, 160), width=1)
    draw.text((12, tracks[0][1] + 28), f"Nom {base_fps_val:.2f} fps", fill=muted_c)
    draw.text((12, tracks[0][1] + 44), "Inst (Cyan)", fill=(34, 211, 238))
    draw.text((12, tracks[0][1] + 60), gutter_proj_lbl, fill=(74, 222, 128))

    fixed_s = int(rows[0].get("fixed_overhead_samples", int(cc_prof.vs_samples) + int(cc_prof.hdr_samples) + int(cc_prof.hs)))
    nom_line_s = int(rows[0].get("nom_line_samples", int(cc_prof.nom_line)))
    base_lines_n = int(cc_prof.lines_per_field)

    pts_fps: List[Tuple[int, int]] = []
    pts_proj: List[Tuple[int, int]] = []
    for r in rows:
        cx = _tx(0.5 * (float(r["t_start_ms"]) + float(r["t_end_ms"])))
        fy = int(round(t1_y1 - min(1.0, float(r.get("inst_fps", base_fps_val)) / max_fps_y) * float(t1_y1 - t1_y0)))
        pts_fps.append((cx, fy))
        if not has_actual_vlen:
            f_rows = max(0, min(int(cc_prof.grid_rows) - 1, int(r.get("frozen_rows", 0))))
            act_b = int(cc_prof.grid_rows) if r.get("scene_cut") else max(1, int(cc_prof.grid_rows) - f_rows)
            act_l = max(10, min(base_lines_n, int(round((float(act_b) / float(cc_prof.grid_rows)) * float(base_lines_n)))))
            p_fps = float(cc_prof.sr) / float(max(1, fixed_s + act_l * nom_line_s))
            py = int(round(t1_y1 - min(1.0, p_fps / max_fps_y) * float(t1_y1 - t1_y0)))
            pts_proj.append((cx, py))
    if has_actual_vlen:
        mean_y = int(round(t1_y1 - min(1.0, float(proj["projected_mean_fps"]) / max_fps_y) * float(t1_y1 - t1_y0)))
        draw.line([ML, mean_y, W - MR, mean_y], fill=(74, 222, 128), width=2)
    elif len(pts_proj) >= 2:
        draw.line(pts_proj, fill=(74, 222, 128), width=2)
    if len(pts_fps) >= 2:
        draw.line(pts_fps, fill=(34, 211, 238), width=2)

    # Track 2: Weave & Mode Ribbon + Scene Cuts
    t2_y0, t2_y1 = tracks[1][1] + 22, tracks[1][2] - 24
    draw.text((12, tracks[1][1] + 28), "Cut/Full = Red", fill=(248, 113, 113))
    draw.text((12, tracks[1][1] + 44), "Part+W = Amber", fill=(251, 191, 36))
    draw.text((12, tracks[1][1] + 60), "Part/Prog = Blue", fill=(96, 165, 250))
    draw.text((12, tracks[1][1] + 76), "Hold = Emerald", fill=(52, 211, 153))
    for r in rows:
        x0 = _tx(float(r["t_start_ms"]))
        x1 = max(x0 + 1, _tx(float(r["t_end_ms"])))
        fm = int(r.get("frame_mode", 0))
        wf_v = int(r.get("weave_flag", 0))
        if r.get("scene_cut") or fm == 0:
            col = (220, 68, 68)
        elif fm == 3:
            col = (40, 185, 130)
        elif wf_v == 1:
            col = (234, 170, 38)
        else:
            col = (72, 145, 236)
        draw.rectangle([x0, t2_y0, x1, t2_y1], fill=col)
        if r.get("scene_cut"):
            draw.line([x0, tracks[1][1], x0, tracks[1][2]], fill=(255, 255, 255), width=2)

    # Track 3: Motion (frame_mad / p90_tile_mad) + Dynamic 96/48-Row Tile Bitmap Strip
    t3_top = tracks[2][1] + 10
    t3_mid = tracks[2][1] + int(round(0.41 * h3))
    t3_strip0 = t3_mid + 10
    t3_strip1 = tracks[2][2] - 8
    draw.text((12, tracks[2][1] + 28), "MAD (Yellow)", fill=(250, 204, 21))
    draw.text((12, tracks[2][1] + 44), "P90 (Orange)", fill=(251, 146, 60))
    draw.text((12, tracks[2][1] + 60), "Frozen % (Gray)", fill=(148, 163, 184))
    draw.text((12, t3_strip0 + 24), t3_tile_lbl, fill=muted_c)
    draw.text((12, t3_strip0 + 40), "(Cyan = Active)", fill=(56, 189, 248))

    pts_mad: List[Tuple[int, int]] = []
    pts_p90: List[Tuple[int, int]] = []
    pts_frz: List[Tuple[int, int]] = []
    strip_h = max(n_tiles_disp, t3_strip1 - t3_strip0)
    for r in rows:
        x0 = _tx(float(r["t_start_ms"]))
        x1 = max(x0 + 1, _tx(float(r["t_end_ms"])))
        cx = (x0 + x1) // 2
        mad_v = min(1.0, float(r.get("frame_mad", 0.0)) / 0.30)
        p90_v = min(1.0, float(r.get("p90_tile_mad", 0.0)) / 0.45)
        frz_v = min(1.0, float(r.get("frozen_tiles", 0)) / float(n_tiles_disp))
        pts_mad.append((cx, int(round(t3_mid - mad_v * float(t3_mid - t3_top)))))
        pts_p90.append((cx, int(round(t3_mid - p90_v * float(t3_mid - t3_top)))))
        pts_frz.append((cx, int(round(t3_mid - frz_v * float(t3_mid - t3_top)))))

        bm_hex = str(r.get("bitmap_hex") or r.get("bitmap_48_hex") or ("ff" * bm_bytes_len))
        try:
            bm_b = bytes.fromhex(bm_hex)
        except Exception:
            bm_b = b"\xff" * bm_bytes_len
        for t_i in range(n_tiles_disp):
            bit_on = bool(bm_b[t_i // 8] & (1 << (7 - (t_i % 8)))) if len(bm_b) >= bm_bytes_len else True
            sy0 = t3_strip0 + (t_i * strip_h) // n_tiles_disp
            sy1 = max(sy0 + 1, t3_strip0 + ((t_i + 1) * strip_h) // n_tiles_disp)
            scol = (56, 189, 248) if bit_on else (28, 34, 46)
            draw.rectangle([x0, sy0, x1, sy1], fill=scol)

    if len(pts_frz) >= 2:
        draw.line(pts_frz, fill=(148, 163, 184), width=1)
    if len(pts_p90) >= 2:
        draw.line(pts_p90, fill=(251, 146, 60), width=1)
    if len(pts_mad) >= 2:
        draw.line(pts_mad, fill=(250, 204, 21), width=2)

    # Track 4: Audio LP Cutoff (green), Latency ms (purple), CRC/DOC/LOL markers
    t4_y0, t4_y1 = tracks[3][1] + 12, tracks[3][2] - 30
    t4_crc0, t4_crc1 = tracks[3][2] - 22, tracks[3][2] - 6
    draw.text((12, tracks[3][1] + 28), f"AudLP <= {max_fc:.0f} Hz", fill=(74, 222, 128))
    draw.text((12, tracks[3][1] + 44), "Latency ms (Purple)", fill=(192, 132, 252))
    draw.text((12, t4_crc0 + 2), "CRC / DOC Health", fill=muted_c)

    pts_aud: List[Tuple[int, int]] = []
    pts_lat: List[Tuple[int, int]] = []
    for r in rows:
        x0 = _tx(float(r["t_start_ms"]))
        x1 = max(x0 + 1, _tx(float(r["t_end_ms"])))
        cx = (x0 + x1) // 2
        afc = min(1.0, max(0.0, float(r.get("audio_cutoff_hz", max_fc)) / max_fc))
        lat = min(1.0, (float(r.get("decode_ms", 0.0)) + float(r.get("crt_ms", 0.0))) / 80.0)
        pts_aud.append((cx, int(round(t4_y1 - afc * float(t4_y1 - t4_y0)))))
        pts_lat.append((cx, int(round(t4_y1 - lat * float(t4_y1 - t4_y0)))))

        crc_ok = bool(r.get("header_crc_ok", True))
        is_lol = bool(r.get("loss_of_lock", False))
        conc = int(r.get("concealed_rows", 0))
        if (not crc_ok) or is_lol:
            hcol = (239, 68, 68)
        elif conc > 0:
            hcol = (245, 158, 11)
        else:
            hcol = (34, 197, 94)
        draw.rectangle([x0, t4_crc0, x1, t4_crc1], fill=hcol)

    if len(pts_aud) >= 2:
        draw.line(pts_aud, fill=(74, 222, 128), width=2)
    if len(pts_lat) >= 2:
        draw.line(pts_lat, fill=(192, 132, 252), width=2)

    os.makedirs(os.path.dirname(os.path.abspath(out_png_path)), exist_ok=True)
    im.save(out_png_path, format="PNG")
    return {
        "ok": True,
        "png_path": out_png_path,
        "width": W,
        "height": H,
        "fields": len(rows),
        "duration_ms": round(t1_max - t0_min, 2),
        "dirty_row_projection": proj,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Hidden NBSC+ Movie Mode v2 Qualification Lab CLI")
    parser.add_argument("clip", nargs="?", default="", help="Input media path")
    parser.add_argument("--profile", default="type_i", help="type_i | type_ii | type_iv | worn_portable")
    parser.add_argument("--out-dir", default="movie_v2_qual_out", help="Output directory")
    parser.add_argument("--weave", type=int, default=0, help="Stream weave_pattern (0..3)")
    parser.add_argument("--dropouts", action="store_true", help="Inject 15 ms ferric oxide dropouts")
    parser.add_argument("--splice", nargs=2, type=float, metavar=("T0", "T1"), help="Inject dead-gap splice (sec)")
    parser.add_argument("--pi-stress", type=float, default=0.0, help="Simulated slowdown factor under 111 ms budget")
    parser.add_argument("--escalate", action="store_true", help="Run escalation stress-boundary sweep")
    parser.add_argument("--from-calibration", default="", help="Path to SwappableDeckProfile v3 JSON for Digital Twin simulation")
    parser.add_argument("--vsync-ab", action="store_true", help="Run lab-only V-Sync A/B benchmark")
    parser.add_argument("--plot-timeline", default="", help="Render 4-track PNG graph from existing events_timeline.jsonl (or auto-plot after run)")
    parser.add_argument("--timeline-png", default="", help="Optional output PNG path when using --plot-timeline")
    args = parser.parse_args(argv)

    if args.plot_timeline and not args.clip:
        png_out = args.timeline_png or os.path.join(args.out_dir, "timeline_graph.png")
        rep_p = render_timeline_graph(args.plot_timeline, png_out)
        print(json.dumps(rep_p, indent=2))
        return 0

    if args.vsync_ab:
        out_p = os.path.join(args.out_dir, "vsync_ab_table.json")
        rep_v = run_vsync_ab_benchmark(out_json_path=out_p)
        print(json.dumps(rep_v, indent=2))
        return 0

    if not args.clip:
        parser.error("clip argument is required unless --vsync-ab or --plot-timeline is specified")

    twin_cfg = TapeSimConfig.from_calibration_profile(args.from_calibration) if args.from_calibration else None

    if args.escalate:
        rep_e = run_escalation_boundary_sweep(args.clip, args.profile, args.out_dir)
        print(json.dumps(rep_e, indent=2))
        return 0

    th_cfg = (
        AutoThrottleConfig(budget_ms=111.0, simulated_slowdown_factor=float(args.pi_stress))
        if args.pi_stress > 0.0
        else None
    )
    splices = ((float(args.splice[0]), float(args.splice[1])),) if args.splice else ()
    rep = run_qualification_run(
        args.clip,
        args.profile,
        args.out_dir,
        weave_pattern=args.weave,
        dropouts_enabled=bool(args.dropouts),
        splice_gaps_sec=splices,
        throttle_cfg=th_cfg,
        tape_sim_cfg=twin_cfg,
    )
    if args.plot_timeline:
        png_out = args.timeline_png or os.path.join(args.out_dir, "timeline_graph.png")
        rep["timeline_plot"] = render_timeline_graph(rep["timeline_jsonl"], png_out)
    print(
        json.dumps(
            {
                "decode": rep["decode"],
                "telemetry_taxonomy": rep["telemetry"]["taxonomy_unit_counts"],
                "dirty_row_projection": rep.get("dirty_row_projection"),
                "timeline_jsonl": rep.get("timeline_jsonl"),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
