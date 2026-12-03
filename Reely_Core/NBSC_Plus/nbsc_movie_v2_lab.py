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
from dataclasses import dataclass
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
        wow_d = float(self.cfg.wow_depth)
        wow_w = 2.0 * math.pi * float(self.cfg.wow_hz) / sr
        flt_d = float(self.cfg.flutter_depth)
        flt_w = 2.0 * math.pi * float(self.cfg.flutter_hz) / sr
        max_step = max(0.5, base_r + abs(wow_d) + abs(flt_d) + 0.02)

        chunks: List[Any] = []
        while self._read_pos < safe_limit:
            est_n = max(1, min(16384, int((safe_limit - self._read_pos) / max_step)))
            idx = np.arange(self._out_idx, self._out_idx + est_n, dtype=np.float64)
            rates = base_r + wow_d * np.sin(wow_w * idx) + flt_d * np.sin(flt_w * idx)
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
        if n_ch != 1 or samp_w != 2 or sr != c.sr:
            raise ValueError(f"Expected 48 kHz 16-bit mono WAV, got ch={n_ch} sw={samp_w} sr={sr}")

        sos_bp = sp_signal.butter(4, [float(c.hp_hz), float(c.lp_hz)], btype="bandpass", fs=float(sr), output="sos")
        bp_filter = _OverlapSaveBlockFilter(
            np, lambda s: sp_signal.sosfiltfilt(sos_bp, s), core_size=16384, halo_size=4096
        )
        resampler = _StreamingWowFlutterResampler(np, c)

        rng = np.random.default_rng(int(c.seed))
        pink_prev = 0.0
        noise_rms_target = float(c.ref_rms) * (10.0 ** (-float(c.snr_db) / 20.0))
        pink_alpha = 0.35
        pink_var_scale = math.sqrt((1.0 - pink_alpha * pink_alpha) / ((1.0 - pink_alpha) ** 2))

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
        sat_norm = 1.0 / max(1e-6, math.tanh(sat_drive))
        bp_cursor = 0
        out_samples = 0

        def _process_bp_block(blk_bp: Any, wf_out: wave.Wave_write) -> None:
            nonlocal bp_cursor, pink_prev, out_samples
            if len(blk_bp) == 0:
                return
            blk_drop = _apply_windows(blk_bp, bp_cursor, drop_wins, taper_s, np)
            w = rng.standard_normal(len(blk_drop))
            ar_pink = sp_signal.lfilter([1.0 - pink_alpha], [1.0, -pink_alpha], w)
            decay = pink_alpha ** np.arange(1, len(w) + 1, dtype=np.float64)
            ar_pink = ar_pink + (pink_prev * pink_alpha) * decay
            pink_prev = float(ar_pink[-1])
            blk_noisy = blk_drop + ar_pink * (noise_rms_target * pink_var_scale)
            # Dead-gap splices mute both carrier and tape hiss across [s0, s1)
            blk_noisy = _apply_windows(blk_noisy, bp_cursor, splice_wins, taper_s, np)
            bp_cursor += len(blk_bp)

            y_rs = resampler.push(blk_noisy)
            if len(y_rs) > 0:
                pcm = np.clip(np.round(y_rs * 32767.0), -32767, 32767).astype("<i2")
                wf_out.writeframes(pcm.tobytes())
                out_samples += len(y_rs)

        with wave.open(out_wav, "wb") as wf_out:
            wf_out.setnchannels(1)
            wf_out.setsampwidth(2)
            wf_out.setframerate(sr)
            while True:
                raw = wf_in.readframes(16384)
                if not raw:
                    break
                x = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
                if sat_drive > 0.05:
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

    # Cyan border around frozen tiles (bitmap == 0)
    bm = list(meta.get("bitmap_48", ()))
    if len(bm) == 48:
        cols, rows = 8, 6
        for ty in range(rows):
            y0 = (ty * h) // rows
            y1 = max(y0 + 1, ((ty + 1) * h) // rows - 1)
            for tx in range(cols):
                if int(bm[ty * cols + tx]) == 0:
                    x0 = (tx * w) // cols
                    x1 = max(x0 + 1, ((tx + 1) * w) // cols - 1)
                    draw.rectangle([x0, y0, x1, y1], outline=(34, 211, 238, 120), width=1)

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
    seed: int = 1337,
) -> Dict[str, Any]:
    """Run hidden end-to-end Movie v2 qualification pipeline and export JSON + JSONL."""
    np, _, _ = _load_nbsc_dsp_backends()
    os.makedirs(out_dir, exist_ok=True)
    prof = profile_or_tier if isinstance(profile_or_tier, TapeProfile) else get_tape_profile(profile_or_tier)
    events_path = os.path.join(out_dir, "events.jsonl")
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

        _, dec_stats = NBSCStreamDecoder.stream_decode_wav(
            sim_wav,
            lambda _fr: None,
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

    payload = {
        "profile": prof.name,
        "clip": clip_path,
        "encode": {k: v for k, v in enc_res.items() if k != "encoder_truths"},
        "channel_sim": sim_stats,
        "decode": dec_stats,
        "telemetry": tel_summary,
        "events_jsonl": events_path,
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


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Hidden NBSC+ Movie Mode v2 Qualification Lab CLI")
    parser.add_argument("clip", help="Input media path")
    parser.add_argument("--profile", default="type_i", help="type_i | type_ii | type_iv | worn_portable")
    parser.add_argument("--out-dir", default="movie_v2_qual_out", help="Output directory")
    parser.add_argument("--weave", type=int, default=0, help="Stream weave_pattern (0..3)")
    parser.add_argument("--dropouts", action="store_true", help="Inject 15 ms ferric oxide dropouts")
    parser.add_argument("--splice", nargs=2, type=float, metavar=("T0", "T1"), help="Inject dead-gap splice (sec)")
    parser.add_argument("--pi-stress", type=float, default=0.0, help="Simulated slowdown factor under 111 ms budget")
    parser.add_argument("--escalate", action="store_true", help="Run escalation stress-boundary sweep")
    args = parser.parse_args(argv)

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
    )
    print(json.dumps({"decode": rep["decode"], "telemetry_taxonomy": rep["telemetry"]["taxonomy_unit_counts"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
