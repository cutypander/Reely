#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NBSC+ Movie Mode v2 Adaptive Director & 5-Frame MV Trajectory Tracker.

Phase 4 scene-adaptive transport controller ("Auto-Director"):
- Consumes per-field spatial/temporal/MV telemetry from `SketchyActivityAnalyzer`
  across a 5-frame rolling lookahead trajectory (`MVTrajectoryTracker`).
- Computes multi-frame motion acceleration (`mv_accel_mag`), opposing /
  decelerating vector ratio (`mv_opposing_frac`), 2D cel stepped cadence
  (`stepped_cadence`), and dark-scene stability cues (`dark_luma_frac`,
  `mean_luma`).
- Classifies the shot and selects optimal mono (`1/2/3`) or stereo (`4/5/6`)
  transport modes with scene-cut awareness, confirmation hysteresis, and
  minimum dwell time (`min_dwell_sec`) to eliminate swap chatter.

This module uses pure Python stdlib only (no NumPy/SciPy/PIL imports).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Any, Deque, Dict, Optional, Tuple

from .nbsc_movie_v2_transport import (
    TRANSPORT_MONO_BASE,
    TRANSPORT_MONO_BURST_3_1,
    TRANSPORT_MONO_DIRTY_ROW,
    TRANSPORT_STEREO_PARALLEL_LR,
    TRANSPORT_STEREO_PINGPONG,
    TRANSPORT_STEREO_SPLIT_YC,
)


@dataclass
class AutoDirectorConfig:
    """Tunable heuristic thresholds for `MovieV2AutoDirector` (frozen after train calibration)."""

    window_frames: int = 5
    min_dwell_sec: float = 4.0
    scene_cut_dwell_sec: float = 3.5
    post_cut_settle_sec: float = 0.75
    confirm_frames: int = 3
    confirm_sec: float = 1.05

    # 1. Dark stability cue (favors Ping-Pong BASEBAND luma fidelity / Dirty-Row mono)
    dark_frac_min: float = 0.76
    dark_luma_max: float = 0.065

    # 2. Static / low-motion dialogue cue (favors Ping-Pong 4 max-SNR / Dirty-Row mono 2)
    static_mad_max: float = 0.011
    static_mv_active_max: float = 6.0

    # 3. 2D cel stepped animation ("on twos" / "on threes") cadence guard + redraw floor
    cel_stepped_min: float = 2.5
    cel_quiet_mad_max: float = 0.0085
    cel_mad_cap: float = 0.055
    cel_redraw_mad_min: float = 0.018
    cel_second_mad_min: float = 0.012

    # 4. Coherent pan & high-action thresholds + exit hysteresis (favors Parallel-LR 6 / Burst 3:1 3)
    action_mad_min: float = 0.030
    action_mv_active_min: float = 20.0
    pan_coh_min: float = 0.55
    pan_mad_min: float = 0.020
    pan_opp_max: float = 0.35
    accel_action_min: float = 0.75
    action_exit_mad_max: float = 0.015
    action_exit_mv_max: float = 12.0

    # Allow MONO_BASE fallback only for near-zero motion or extreme noise if enabled
    enable_mono_base_static: bool = False


class MVTrajectoryTracker:
    """Rolling 5-frame motion-vector trajectory, acceleration, opposing-vector & cadence tracker."""

    def __init__(self, window_frames: int = 5) -> None:
        self.window_frames = max(3, int(window_frames))
        self._buf: Deque[Dict[str, Any]] = deque(maxlen=self.window_frames)
        self._last_scene_cut_seen: bool = False
        self._cut_fallback: Optional[Tuple[float, float]] = None
        self._consec_cut: int = 0

    def reset(self) -> None:
        self._buf.clear()
        self._cut_fallback = None
        self._consec_cut = 0

    def push(self, item: Dict[str, Any]) -> Dict[str, float]:
        raw_cut = bool(item.get("scene_cut", False))
        f_mad = float(item.get("frame_mad", 0.0))
        scene_cut = raw_cut
        if raw_cut and len(self._buf) >= 1 and self._buf[-1]["mad"] >= 0.08:
            scene_cut = False
        elif raw_cut and len(self._buf) >= 2:
            m_prev = sorted(e["mad"] for e in self._buf)[len(self._buf) // 2]
            if f_mad < 0.14 and m_prev >= 0.028 and f_mad <= 2.2 * m_prev:
                scene_cut = False
        if scene_cut:
            self._consec_cut += 1
            if self._consec_cut == 1:
                self._buf.clear()
                self._last_scene_cut_seen = True
                self._cut_fallback = (
                    float(item.get("dark_luma_frac", 0.0)),
                    float(item.get("mean_luma", 0.5)),
                )
                return self.snapshot()
        else:
            self._consec_cut = 0
        self._last_scene_cut_seen = scene_cut
        self._cut_fallback = None

        vx, vy = item.get("mv_vec_mean", (0.0, 0.0))
        entry = {
            "mad": float(item.get("frame_mad", 0.0)),
            "p90": float(item.get("p90_tile_mad", 0.0)),
            "mv_active": float(item.get("mv_active_tiles", 0)),
            "mv_mag": float(item.get("mv_mean_mag", 0.0)),
            "mv_coh": float(item.get("mv_coherence", 0.0)),
            "vx": float(vx),
            "vy": float(vy),
            "dark_frac": float(item.get("dark_luma_frac", 0.0)),
            "mean_luma": float(item.get("mean_luma", 0.5)),
            "edge": float(item.get("edge_density", 0.0)),
        }
        self._buf.append(entry)
        return self.snapshot()

    def snapshot(self) -> Dict[str, float]:
        n = len(self._buf)
        if n == 0:
            df, lm = self._cut_fallback if self._cut_fallback is not None else (0.0, 0.5)
            return {
                "n": 0.0,
                "mad_mean": 0.0,
                "mad_med": 0.0,
                "mad_robust": 0.0,
                "mad_second": 0.0,
                "mad_max": 0.0,
                "p90_mean": 0.0,
                "mv_active_mean": 0.0,
                "mv_active_robust": 0.0,
                "mv_mag_mean": 0.0,
                "mv_coh_mean": 0.0,
                "mv_accel_mag": 0.0,
                "mv_opposing_frac": 0.0,
                "stepped_cadence": 1.0,
                "stepped_quiet_frac": 0.0,
                "single_spike": 0.0,
                "dark_frac_mean": float(df),
                "luma_mean": float(lm),
                "edge_mean": 0.0,
            }

        mads = [e["mad"] for e in self._buf]
        mads_sorted = sorted(mads)
        mad_mean = sum(mads) / float(n)
        mad_med = mads_sorted[n // 2]
        mad_max = mads_sorted[-1]
        mad_second = mads_sorted[-2] if n >= 2 else mad_max
        p25_mad = mads_sorted[max(0, (n - 1) // 4)]
        stepped_cadence = mad_max / max(0.002, p25_mad) if n >= 2 else 1.0
        quiet_cnt = sum(1 for m in mads if m <= 0.0085)

        mv_act_list = [e["mv_active"] for e in self._buf]
        mv_act_mean = sum(mv_act_list) / float(n)
        single_spike = (
            n >= 4
            and mad_max >= 0.085
            and mad_max > 3.5 * max(mad_med, 0.003)
            and mad_second <= 2.0 * max(mad_med, 0.003)
        )
        if single_spike:
            imax = mads.index(mad_max)
            mad_robust = (sum(mads) - mads[imax]) / float(n - 1)
            mv_act_robust = (sum(mv_act_list) - mv_act_list[imax]) / float(n - 1)
        else:
            mad_robust = mad_mean
            mv_act_robust = mv_act_mean

        accel_sum = 0.0
        opp_cnt = 0
        pair_cnt = max(0, n - 1)
        items = list(self._buf)
        for i in range(1, n):
            a = items[i - 1]
            b = items[i]
            dvx = b["vx"] - a["vx"]
            dvy = b["vy"] - a["vy"]
            accel_sum += math.hypot(dvx, dvy)
            na = math.hypot(a["vx"], a["vy"])
            nb = math.hypot(b["vx"], b["vy"])
            dot = a["vx"] * b["vx"] + a["vy"] * b["vy"]
            if (na > 0.08 and nb > 0.08 and dot < -0.02 * na * nb) or (na > 0.25 and nb < 0.55 * na):
                opp_cnt += 1

        return {
            "n": float(n),
            "mad_mean": mad_mean,
            "mad_med": mad_med,
            "mad_robust": mad_robust,
            "mad_second": mad_second,
            "mad_max": mad_max,
            "p90_mean": sum(e["p90"] for e in self._buf) / float(n),
            "mv_active_mean": mv_act_mean,
            "mv_active_robust": mv_act_robust,
            "mv_mag_mean": sum(e["mv_mag"] for e in self._buf) / float(n),
            "mv_coh_mean": sum(e["mv_coh"] for e in self._buf) / float(n),
            "mv_accel_mag": (accel_sum / float(pair_cnt)) if pair_cnt > 0 else 0.0,
            "mv_opposing_frac": (float(opp_cnt) / float(pair_cnt)) if pair_cnt > 0 else 0.0,
            "stepped_cadence": stepped_cadence,
            "stepped_quiet_frac": float(quiet_cnt) / float(n),
            "single_spike": 1.0 if single_spike else 0.0,
            "dark_frac_mean": sum(e["dark_frac"] for e in self._buf) / float(n),
            "luma_mean": sum(e["mean_luma"] for e in self._buf) / float(n),
            "edge_mean": sum(e["edge"] for e in self._buf) / float(n),
        }


def classify_trajectory(
    snap: Dict[str, float],
    cfg: AutoDirectorConfig,
) -> Tuple[str, int, int]:
    """Map a trajectory snapshot `(snap)` to `(scene_class, mono_mode, stereo_mode)`."""
    dark_f = snap["dark_frac_mean"]
    luma_m = snap["luma_mean"]
    mad_m = snap.get("mad_robust", snap["mad_mean"])
    mad_max = snap["mad_second"] if snap.get("single_spike", 0.0) > 0.5 else snap["mad_max"]
    mv_act = snap.get("mv_active_robust", snap["mv_active_mean"])
    mv_coh = snap["mv_coh_mean"]
    accel = snap["mv_accel_mag"]
    opp = snap["mv_opposing_frac"]
    stepped = snap["stepped_cadence"]

    # 1. Very dark / low-key scenes need Ping-Pong baseband SNR (or Dirty-Row mono)
    if dark_f >= cfg.dark_frac_min and luma_m <= cfg.dark_luma_max:
        return ("dark_stability", TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_STEREO_PINGPONG)

    # 2. Stepped 2D cel animation ("on twos" / "on threes"): bold redraws punctuated by quiet holds
    is_cel = (
        snap["n"] >= 3.0
        and snap.get("single_spike", 0.0) < 0.5
        and snap["mad_max"] >= cfg.cel_redraw_mad_min
        and snap.get("mad_second", 0.0) >= cfg.cel_second_mad_min
        and stepped >= cfg.cel_stepped_min
        and mad_m <= cfg.cel_mad_cap
        and snap["stepped_quiet_frac"] >= 0.20
        and mv_act < cfg.action_mv_active_min
    )
    if is_cel:
        return ("cel_stepped", TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_STEREO_SPLIT_YC)

    # 3. High-action, erratic acceleration, opposing motion vectors, or sustained camera whip
    if (
        mad_m >= cfg.action_mad_min
        or mv_act >= cfg.action_mv_active_min
        or (accel >= cfg.accel_action_min and mv_act >= 8.0 and mad_max >= 0.015)
    ):
        return ("high_action", TRANSPORT_MONO_BURST_3_1, TRANSPORT_STEREO_PARALLEL_LR)

    # 4. Smooth coherent pan (moderate MAD with aligned tile velocity vectors & low opposition)
    if (
        mad_m >= cfg.pan_mad_min
        and mv_coh >= cfg.pan_coh_min
        and opp <= cfg.pan_opp_max
        and mv_act >= cfg.static_mv_active_max
    ):
        return ("smooth_pan", TRANSPORT_MONO_BURST_3_1, TRANSPORT_STEREO_PARALLEL_LR)

    # 5. Near-static dialogue / held scenery (M4 Ping-Pong beats M5 crosstalk SNR on calm shots)
    if mad_m <= cfg.static_mad_max and mv_act <= cfg.static_mv_active_max:
        mono_m = TRANSPORT_MONO_BASE if cfg.enable_mono_base_static else TRANSPORT_MONO_DIRTY_ROW
        return ("static_dialogue", mono_m, TRANSPORT_STEREO_PINGPONG)

    # Default moderate detail-preserving balance
    if mad_m >= 0.022:
        return ("smooth_pan", TRANSPORT_MONO_BURST_3_1, TRANSPORT_STEREO_PARALLEL_LR)
    return ("static_dialogue", TRANSPORT_MONO_DIRTY_ROW, TRANSPORT_STEREO_PINGPONG)


class MovieV2AutoDirector:
    """Streaming Phase 4 Auto-Director selecting dynamic `0xA7` transport swaps."""

    def __init__(
        self,
        channels: int = 2,
        config: Optional[AutoDirectorConfig] = None,
    ) -> None:
        self.channels = 2 if int(channels) == 2 else 1
        self.config = config or AutoDirectorConfig()
        self.tracker = MVTrajectoryTracker(window_frames=self.config.window_frames)
        self._last_swap_t: float = -1e6
        self._last_cut_t: float = -1e6
        self._cand_mode: Optional[int] = None
        self._cand_streak: int = 0
        self._cand_start_t: Optional[float] = None
        self.last_class: str = "static_dialogue"
        self.last_snapshot: Dict[str, float] = self.tracker.snapshot()

    def _clear_cand(self) -> None:
        self._cand_mode = None
        self._cand_streak = 0
        self._cand_start_t = None

    def observe_and_decide(
        self,
        item_metrics: Dict[str, Any],
        current_mode: int,
        t_sec: float,
    ) -> Optional[int]:
        """Consume one encoder item and return a new target `mode_id` or `None` to hold."""
        snap = self.tracker.push(item_metrics)
        if snap["n"] == 0.0 and self.tracker._consec_cut == 1:
            self._last_cut_t = float(t_sec)
            self._clear_cand()
        self.last_snapshot = snap
        cls_label, target_mono, target_stereo = classify_trajectory(snap, self.config)
        self.last_class = cls_label
        target = int(target_stereo if self.channels == 2 else target_mono)

        if target == int(current_mode):
            self._clear_cand()
            return None

        # Asymmetric exit hysteresis: hold M6/M3 unless motion truly drops below calm exit band
        if (
            int(current_mode) in (TRANSPORT_STEREO_PARALLEL_LR, TRANSPORT_MONO_BURST_3_1)
            and cls_label == "static_dialogue"
            and (
                snap.get("mad_robust", snap["mad_mean"]) > float(self.config.action_exit_mad_max)
                or snap.get("mv_active_robust", snap["mv_active_mean"]) > float(self.config.action_exit_mv_max)
            )
        ):
            self._clear_cand()
            return None

        # Require a full clean trajectory window + post-cut settle margin before swapping
        if snap["n"] < float(self.config.window_frames):
            return None
        if (self._last_cut_t > -1e5) and ((float(t_sec) - self._last_cut_t) < float(self.config.post_cut_settle_sec)):
            self._clear_cand()
            return None

        if self._cand_mode == target:
            self._cand_streak += 1
        else:
            self._cand_mode = target
            self._cand_streak = 1
            self._cand_start_t = float(t_sec)

        if self._cand_streak < max(1, int(self.config.confirm_frames)):
            return None
        if self._cand_start_t is None or (float(t_sec) - float(self._cand_start_t)) < float(self.config.confirm_sec):
            return None

        near_cut = (self._last_cut_t > -1e5) and ((float(t_sec) - self._last_cut_t) <= 3.0)
        req_dwell = (
            self.config.scene_cut_dwell_sec if near_cut else self.config.min_dwell_sec
        )
        if (float(t_sec) - self._last_swap_t) < req_dwell:
            return None

        self._last_swap_t = float(t_sec)
        self._clear_cand()
        return target
