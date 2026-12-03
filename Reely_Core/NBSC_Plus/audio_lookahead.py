#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Streaming 3-frame (~333 ms) audio lookahead pre-conditioner for NBSC+ FDM.

Pure stdlib at import time; loads NumPy/SciPy lazily inside `AudioLookaheadProcessor`
and `measure_pop_click_metrics`. Uses a click-free halo-warmed Linkwitz-Riley 4th-order
`sosfilt` crossfade path by default (`filter_backend="sos_crossfade"`), with the
exact sample-by-sample TPT SVF reference path preserved under `"tpt_svf"`.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Dict, List, Optional, Tuple

from Reely_Core.NBSC_Plus.nbsc_codec import _load_nbsc_dsp_backends

from .event_hooks import EventHookEmitter, META_AUDIO_LOOKAHEAD_WINDOW


@dataclass(frozen=True)
class AudioLookaheadConfig:
    """Configuration parameters for the streaming 3-frame audio lookahead conditioner."""

    sr: int = 48000
    fps: float = 9.27
    lookahead_frames: float = 3.0
    hop_ms: float = 10.0
    max_cutoff_hz: float = 3900.0
    loud_cutoff_hz: float = 2000.0
    silence_rms_db: float = -45.0
    speech_hi_rms_db: float = -23.5
    loud_rms_db: float = -14.5
    peak_transient_db: float = -10.0
    max_duck_db: float = 9.5
    attack_ms: float = 40.0
    release_ms: float = 180.0
    silence_gate_db: float = 24.0
    fc_step_hz: float = 8.0
    crossfade_halo_samples: int = 256
    filter_backend: str = "sos_crossfade"


class AudioLookaheadProcessor:
    """Bounded 3-frame sliding-window streaming audio conditioner (~125 KB ring buffer)."""

    def __init__(
        self,
        cfg: Optional[AudioLookaheadConfig] = None,
        *,
        hook_logger: Optional[EventHookEmitter] = None,
        scene: str = "",
        run_tag: str = "",
    ) -> None:
        self._np, self._sp_signal, _ = _load_nbsc_dsp_backends()
        self.cfg = cfg if cfg is not None else AudioLookaheadConfig()
        self.hook_logger = hook_logger
        self.scene = str(scene)
        self.run_tag = str(run_tag)

        self.sr = int(self.cfg.sr)
        self.hop_samples = max(64, int(round(self.cfg.hop_ms * float(self.sr) / 1000.0)))
        self.lookahead_samples = max(
            self.hop_samples * 4,
            int(round(self.cfg.lookahead_frames * float(self.sr) / max(1.0, float(self.cfg.fps)))),
        )
        self.samples_per_frame = max(self.hop_samples, int(round(float(self.sr) / max(1.0, float(self.cfg.fps)))))

        self._ring = self._np.empty(0, dtype=self._np.float64)
        self._cur_gain: float = 1.0
        self._cur_fc: float = float(self.cfg.max_cutoff_hz)

        # Reference per-sample TPT SVF state (used when filter_backend == "tpt_svf" or SciPy absent)
        self._ic1a: float = 0.0
        self._ic2a: float = 0.0
        self._ic1b: float = 0.0
        self._ic2b: float = 0.0

        # C-speed cascaded 4th-order Linkwitz-Riley SOS + halo-warmed crossfade state
        has_sos = hasattr(self._sp_signal, "sosfilt") and hasattr(self._sp_signal, "sosfilt_zi")
        self._use_sos = bool(str(self.cfg.filter_backend).strip().lower() == "sos_crossfade" and has_sos)
        self._halo_n = max(64, int(self.cfg.crossfade_halo_samples))
        self._pre_hist = self._np.empty(0, dtype=self._np.float64)
        self._sos_cache: Dict[float, Tuple[Any, Any]] = {}
        self._sos_fc: float = float(self.cfg.max_cutoff_hz)
        if self._use_sos:
            step = max(1.0, float(self.cfg.fc_step_hz))
            self._sos_fc = self._clamp_fc(round(self._clamp_fc(self._sos_fc) / step) * step)
            self._sos, _ = self._get_sos_with_zi(self._sos_fc)
            self._sos_zi: Any = self._np.zeros((self._sos.shape[0], 2), dtype=self._np.float64)
            self._gain_t: Any = (
                self._np.arange(1, self.hop_samples + 1, dtype=self._np.float64) / float(self.hop_samples)
            )
            self._cos_ramp: Any = 0.5 * (
                1.0
                - self._np.cos(
                    math.pi
                    * self._np.arange(self.hop_samples, dtype=self._np.float64)
                    / float(max(1, self.hop_samples - 1))
                )
            )
        else:
            self._sos = None
            self._sos_zi = None
            self._gain_t = None
            self._cos_ramp = None

        self._samples_emitted: int = 0
        self._next_hook_sample: int = 0
        self._frame_hook_idx: int = 0

        self.min_cutoff_seen: float = float(self.cfg.max_cutoff_hz)
        self.min_gain_seen: float = 1.0
        self.last_cutoff_hz: float = float(self.cfg.max_cutoff_hz)
        self.last_audio_class: str = "speech"
        self.frames_logged: int = 0

    def _clamp_fc(self, fc_hz: float) -> float:
        return max(400.0, min(0.45 * float(self.sr), float(fc_hz)))

    def _quantize_fc(self, fc_hz: float) -> float:
        step = max(1.0, float(self.cfg.fc_step_hz))
        clamped = self._clamp_fc(fc_hz)
        return self._clamp_fc(round(clamped / step) * step)

    def _get_sos_with_zi(self, fc_hz: float) -> Tuple[Any, Any]:
        fc_key = self._quantize_fc(fc_hz)
        cached = self._sos_cache.get(fc_key)
        if cached is None:
            sos2 = self._sp_signal.butter(2, fc_key, btype="low", fs=float(self.sr), output="sos")
            sos = self._np.vstack([sos2, sos2])
            zi_unit = self._sp_signal.sosfilt_zi(sos)
            cached = (sos, zi_unit)
            self._sos_cache[fc_key] = cached
        return cached

    def _get_sos(self, fc_hz: float) -> Any:
        return self._get_sos_with_zi(fc_hz)[0]

    def _analyze_window(self, win: Any) -> Tuple[float, float, Dict[str, Any]]:
        """Analyze upcoming lookahead slice and return `(target_gain, target_cutoff_hz, stats)`."""
        np = self._np
        c = self.cfg
        n = len(win)
        if n <= 0:
            return 0.0, float(c.loud_cutoff_hz), {"class": "silence", "rms_db": -90.0, "sub_rms_db": -90.0}

        rms = math.sqrt(float(np.mean(win * win)))
        rms_db = 20.0 * math.log10(max(1e-6, rms))
        peak = float(np.max(np.abs(win)))
        peak_db = 20.0 * math.log10(max(1e-6, peak))

        # Split window into ~20 ms sub-frames to separate bursts/transients from sustained energy
        sub_n = max(128, int(round(0.020 * float(self.sr))))
        n_sub = max(1, n // sub_n)
        if n_sub >= 2:
            trimmed = win[: n_sub * sub_n].reshape((n_sub, sub_n))
            sub_rms = np.sqrt(np.mean(trimmed * trimmed, axis=1))
            max_sub_rms = float(np.max(sub_rms))
            sub_rms_db = 20.0 * math.log10(max(1e-6, max_sub_rms))
            sustained_ratio = float(np.mean(sub_rms >= 0.40 * max(1e-6, max_sub_rms)))
        else:
            sub_rms_db = rms_db
            sustained_ratio = 1.0

        if n >= 2:
            signs = win >= 0.0
            zcr_hz = float(np.mean(signs[1:] != signs[:-1])) * 0.5 * float(self.sr)
        else:
            zcr_hz = 0.0

        if sub_rms_db <= c.silence_rms_db:
            u_sil = max(0.0, min(1.0, (sub_rms_db - (c.silence_rms_db - 6.0)) / 6.0))
            min_sil_gain = 10.0 ** (-float(c.silence_gate_db) / 20.0)
            target_gain = min_sil_gain + (0.85 - min_sil_gain) * (u_sil * u_sil)
            target_fc = c.loud_cutoff_hz + (c.max_cutoff_hz - c.loud_cutoff_hz) * (0.25 + 0.55 * u_sil)
            return target_gain, target_fc, {
                "class": "silence",
                "rms_db": round(rms_db, 2),
                "sub_rms_db": round(sub_rms_db, 2),
                "peak_db": round(peak_db, 2),
                "zcr_hz": round(zcr_hz, 1),
                "sustained_ratio": round(sustained_ratio, 3),
            }

        u_rms = max(0.0, min(1.0, (sub_rms_db - c.speech_hi_rms_db) / max(1.0, c.loud_rms_db - c.speech_hi_rms_db)))
        u_pk = max(0.0, min(1.0, (peak_db - (c.peak_transient_db - 4.0)) / 6.0))
        sustained_boost = (
            1.0
            + 0.30 * max(0.0, sustained_ratio - 0.55)
            + 0.25 * max(0.0, min(1.0, (zcr_hz - 1200.0) / 1800.0))
        )
        pressure = max(u_rms, 0.85 * u_pk) * sustained_boost
        pressure = max(0.0, min(1.0, pressure))

        duck_db = float(c.max_duck_db) * pressure
        target_gain = 10.0 ** (-duck_db / 20.0)
        target_fc = float(c.max_cutoff_hz) - pressure * (float(c.max_cutoff_hz) - float(c.loud_cutoff_hz))
        cls_name = "loud_or_transient" if pressure >= 0.42 else "speech"

        return target_gain, target_fc, {
            "class": cls_name,
            "rms_db": round(rms_db, 2),
            "sub_rms_db": round(sub_rms_db, 2),
            "peak_db": round(peak_db, 2),
            "zcr_hz": round(zcr_hz, 1),
            "sustained_ratio": round(sustained_ratio, 3),
            "pressure": round(pressure, 3),
        }

    def _slew_step(self, cur: float, target: float, hop_sec: float, *, down_is_attack: bool = True) -> float:
        tau_ms = (
            float(self.cfg.attack_ms)
            if ((target < cur) == down_is_attack)
            else float(self.cfg.release_ms)
        )
        alpha = 1.0 - math.exp(-hop_sec / max(1e-4, tau_ms / 1000.0))
        return cur + alpha * (target - cur)

    def _run_hop_sos_crossfade(self, hop_arr: Any, next_gain: float, next_fc: float) -> Any:
        np = self._np
        sp_signal = self._sp_signal
        n_hop = len(hop_arr)
        g0 = self._cur_gain
        if n_hop == self.hop_samples and self._gain_t is not None:
            gain_t = self._gain_t
        else:
            gain_t = np.arange(1, n_hop + 1, dtype=np.float64) / float(n_hop)
        gain_ramp = g0 + (next_gain - g0) * gain_t
        x_hop = hop_arr * gain_ramp

        fc_clamped = self._clamp_fc(next_fc)
        if abs(fc_clamped - self._sos_fc) <= float(self.cfg.fc_step_hz):
            out, zi_out = sp_signal.sosfilt(self._sos, x_hop, zi=self._sos_zi)
            self._sos_zi = zi_out
        else:
            y_old, _ = sp_signal.sosfilt(self._sos, x_hop, zi=self._sos_zi)
            fc_quant = self._quantize_fc(fc_clamped)
            sos_new, zi_unit = self._get_sos_with_zi(fc_quant)
            n_hist = len(self._pre_hist)
            warm_in = np.concatenate([self._pre_hist, x_hop]) if n_hist > 0 else x_hop
            init_sample = float(warm_in[0]) if len(warm_in) > 0 else 0.0
            zi_start = zi_unit * init_sample
            y_warm, zi_new = sp_signal.sosfilt(sos_new, warm_in, zi=zi_start)
            y_new = y_warm[n_hist:]
            if n_hop > 1:
                if n_hop == self.hop_samples and self._cos_ramp is not None:
                    w = self._cos_ramp
                else:
                    w = 0.5 * (1.0 - np.cos(math.pi * np.arange(n_hop, dtype=np.float64) / float(n_hop - 1)))
                out = (1.0 - w) * y_old + w * y_new
            else:
                out = y_new
            self._sos = sos_new
            self._sos_zi = zi_new
            self._sos_fc = fc_quant

        if n_hop >= self._halo_n:
            self._pre_hist = x_hop[-self._halo_n :].copy()
        elif len(self._pre_hist) > 0:
            self._pre_hist = np.concatenate([self._pre_hist, x_hop])[-self._halo_n :].copy()
        else:
            self._pre_hist = x_hop[-self._halo_n :].copy()
        return out

    def _run_hop_tpt_svf(self, hop_arr: Any, next_gain: float, next_fc: float) -> Any:
        np = self._np
        n_hop = len(hop_arr)
        g0 = self._cur_gain
        dg = (next_gain - g0) / float(n_hop)
        fc0 = self._cur_fc
        dfc = (next_fc - fc0) / float(n_hop)

        sr_f = float(self.sr)
        pi_over_sr = math.pi / sr_f
        k = math.sqrt(2.0)

        ic1a = self._ic1a
        ic2a = self._ic2a
        ic1b = self._ic1b
        ic2b = self._ic2b

        out = np.empty(n_hop, dtype=np.float64)
        for i in range(n_hop):
            gain_i = g0 + dg * float(i + 1)
            fc_i = max(400.0, min(0.45 * sr_f, fc0 + dfc * float(i + 1)))
            g_c = math.tan(pi_over_sr * fc_i)
            a1 = 1.0 / (1.0 + g_c * (g_c + k))
            a2 = g_c * a1
            a3 = g_c * a2

            x_i = float(hop_arr[i]) * gain_i
            v3a = x_i - ic2a
            v1a = a1 * ic1a + a2 * v3a
            v2a = ic2a + a2 * ic1a + a3 * v3a
            ic1a = 2.0 * v1a - ic1a
            ic2a = 2.0 * v2a - ic2a

            v3b = v2a - ic2b
            v1b = a1 * ic1b + a2 * v3b
            v2b = ic2b + a2 * ic1b + a3 * v3b
            ic1b = 2.0 * v1b - ic1b
            ic2b = 2.0 * v2b - ic2b
            out[i] = v2b

        self._ic1a = ic1a
        self._ic2a = ic2a
        self._ic1b = ic1b
        self._ic2b = ic2b
        return out

    def _run_hop(self, hop_arr: Any, lookahead_win: Any) -> Any:
        np = self._np
        n_hop = len(hop_arr)
        if n_hop == 0:
            return np.empty(0, dtype=np.float64)

        tgt_gain, tgt_fc, stats = self._analyze_window(lookahead_win)
        hop_sec = float(n_hop) / float(self.sr)
        next_gain = self._slew_step(self._cur_gain, tgt_gain, hop_sec, down_is_attack=True)
        next_fc = self._slew_step(self._cur_fc, tgt_fc, hop_sec, down_is_attack=True)

        self.min_gain_seen = min(self.min_gain_seen, next_gain)
        self.min_cutoff_seen = min(self.min_cutoff_seen, next_fc)
        self.last_cutoff_hz = float(next_fc)
        self.last_audio_class = str(stats.get("class", "speech"))

        if self.hook_logger is not None and self._samples_emitted >= self._next_hook_sample:
            self.hook_logger.emit(
                META_AUDIO_LOOKAHEAD_WINDOW,
                source="audio_lookahead",
                scene=self.scene,
                run_tag=self.run_tag,
                frame_idx=self._frame_hook_idx,
                region="audio_track",
                detail={
                    **stats,
                    "gain": round(next_gain, 4),
                    "gain_db": round(20.0 * math.log10(max(1e-6, next_gain)), 2),
                    "cutoff_hz": round(next_fc, 1),
                },
            )
            self.frames_logged += 1
            self._frame_hook_idx += 1
            self._next_hook_sample += self.samples_per_frame

        if self._use_sos:
            out = self._run_hop_sos_crossfade(hop_arr, next_gain, next_fc)
        else:
            out = self._run_hop_tpt_svf(hop_arr, next_gain, next_fc)

        self._cur_gain = next_gain
        self._cur_fc = next_fc
        self._samples_emitted += n_hop
        return out

    def push(self, chunk: Any) -> Any:
        """Feed an incoming PCM float block and return conditioned samples once lookahead fills."""
        np = self._np
        arr = np.asarray(chunk, dtype=np.float64).ravel()
        if len(arr) > 0:
            self._ring = np.concatenate([self._ring, arr]) if len(self._ring) > 0 else arr.copy()

        need = self.hop_samples + self.lookahead_samples
        if len(self._ring) < need:
            return np.empty(0, dtype=np.float64)

        parts: List[Any] = []
        pos = 0
        total = len(self._ring)
        while total - pos >= need:
            hop = self._ring[pos : pos + self.hop_samples]
            win = self._ring[pos : pos + need]
            parts.append(self._run_hop(hop, win))
            pos += self.hop_samples

        self._ring = self._ring[pos:].copy()
        if not parts:
            return np.empty(0, dtype=np.float64)
        return np.concatenate(parts) if len(parts) > 1 else parts[0]

    def flush(self) -> Any:
        """Drain remaining lookahead samples at end of stream."""
        np = self._np
        if len(self._ring) == 0:
            return np.empty(0, dtype=np.float64)
        parts: List[Any] = []
        pos = 0
        total = len(self._ring)
        while pos < total:
            take = min(self.hop_samples, total - pos)
            hop = self._ring[pos : pos + take]
            win = self._ring[pos : min(total, pos + self.lookahead_samples + take)]
            parts.append(self._run_hop(hop, win))
            pos += take
        self._ring = np.empty(0, dtype=np.float64)
        return np.concatenate(parts) if len(parts) > 1 else parts[0]


def measure_pop_click_metrics(audio_in: Any, audio_out: Any, sr: int = 48000) -> Dict[str, float]:
    """Measure transient derivative smoothness and residual >6 kHz bleed/click energy."""
    np, sp_signal, _ = _load_nbsc_dsp_backends()
    x_in = np.asarray(audio_in, dtype=np.float64).ravel()
    x_out = np.asarray(audio_out, dtype=np.float64).ravel()
    if len(x_out) < 8:
        return {
            "in_rms_db": -90.0,
            "out_rms_db": -90.0,
            "max_abs_diff": 0.0,
            "max_2nd_diff": 0.0,
            "max_to_p99_diff_ratio": 0.0,
            "hf_above_6khz_db": -90.0,
        }

    d1_out = np.abs(np.diff(x_out))
    d2_out = np.abs(x_out[2:] - 2.0 * x_out[1:-1] + x_out[:-2])
    rms_out = max(1e-6, float(np.sqrt(np.mean(x_out * x_out))))
    rms_in = max(1e-6, float(np.sqrt(np.mean(x_in * x_in))))

    p99 = max(1e-6, float(np.percentile(d1_out, 99.0)))
    max_d1 = float(np.max(d1_out))
    max_d2 = float(np.max(d2_out))

    sos_hp = sp_signal.butter(4, 6000.0, btype="highpass", fs=float(sr), output="sos")
    hf = sp_signal.sosfiltfilt(sos_hp, x_out)
    hf_rms = float(np.sqrt(np.mean(hf * hf)))
    hf_db = 20.0 * math.log10(max(1e-7, hf_rms / max(rms_in, 1e-4)))

    return {
        "in_rms_db": round(20.0 * math.log10(rms_in), 2),
        "out_rms_db": round(20.0 * math.log10(rms_out), 2),
        "max_abs_diff": round(max_d1, 5),
        "max_2nd_diff": round(max_d2, 5),
        "max_to_p99_diff_ratio": round(max_d1 / p99, 2),
        "hf_above_6khz_db": round(hf_db, 2),
    }
