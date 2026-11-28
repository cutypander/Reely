#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
deck_calibration.py - Non-Destructive Cassette Deck Profiling & Compensation
============================================================================
Pure-stdlib audio calibration suite supporting physical and emulated cassette
decks across Type I (Ferric), Type II (Chrome), and Type IV (Metal) tapes:

  1. Generates a structured calibration WAV (`1500 Hz` reference pilot, blank-tape
     silence window for raw SNR/noise floor, stepped multi-tone passband ladder,
     and dual-tone wow/flutter burst).
  2. Analyzes playback returns without destructive gating or spectral subtraction,
     measuring capstan speed offset, wow/flutter jitter, low/high usable cutoff
     frequencies, and raw SNR/noise floor.
  3. Persists timestamped profiles in `logs/deck_calibration.json` with
     configurable expiry (default 90 days) and global non-blocking status badges
     (`ACTIVE`, `BYPASSED`, `STALE - Recalibrate Recommended`).
  4. Emits lightweight `CalibrationCompensation` guidance for TBC pre-seeding,
     auto jitter ring-buffer scaling, SNR-aware DOC confidence thresholds, and
     Encoding Target Mode (`hifi` vs `worn_deck`).
"""

import array
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import math
import os
import re
import sys
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple
import wave

from Reely_Core.core.packet_registry import is_packet_enabled_in_config

try:
    if not is_packet_enabled_in_config("NBSC_Plus"):
        raise ImportError("NBSC_Plus disabled in packet_config.json")
    from Reely_Core.NBSC_Plus.nbsc_protocol import PILOT_HZ, SAMPLE_RATE, goertzel_power
except ImportError:
    SAMPLE_RATE = 48000
    PILOT_HZ = 1800

    def goertzel_power(samples: Any, target_hz: float, sample_rate: int = SAMPLE_RATE) -> float:
        """Pure-stdlib Goertzel bin energy fallback when NBSC_Plus packet is absent."""
        n = len(samples)
        if n <= 0 or sample_rate <= 0:
            return 0.0
        w = (2.0 * math.pi * float(target_hz)) / float(sample_rate)
        coeff = 2.0 * math.cos(w)
        q1 = 0.0
        q2 = 0.0
        for s in samples:
            q0 = coeff * q1 - q2 + float(s)
            q2 = q1
            q1 = q0
        return (q1 * q1 + q2 * q2 - coeff * q1 * q2) / max(1, n * n)
from Reely_Core.core.paths import (
    PROJECT_ROOT as BASE_DIR,
    DECK_CALIBRATION_FILE as DEFAULT_CALIBRATION_FILE,
    DECKS_FILE as DEFAULT_DECKS_FILE,
)

TAPE_TYPE_ORDER: Tuple[str, ...] = ("type_i", "type_ii", "type_iv", "worn_portable")

TAPE_TYPES: Dict[str, Dict[str, Any]] = {
    "type_i": {
        "label": "Type I (Ferric / Normal)",
        "expected_ceiling_hz": 12000.0,
        "tone_dur_sec": 0.22,
        "ladder_hz": (
            60.0, 120.0, 250.0, 500.0, 1000.0, 2000.0,
            3500.0, 5000.0, 6500.0, 8000.0, 10000.0, 11500.0,
        ),
    },
    "type_ii": {
        "label": "Type II (Chrome / CrO2)",
        "expected_ceiling_hz": 15000.0,
        "tone_dur_sec": 0.20,
        "ladder_hz": (
            50.0, 100.0, 250.0, 500.0, 1000.0, 2000.0, 3500.0,
            5000.0, 6500.0, 8000.0, 10000.0, 12000.0, 13500.0, 15000.0,
        ),
    },
    "type_iv": {
        "label": "Type IV (Metal)",
        "expected_ceiling_hz": 18000.0,
        "tone_dur_sec": 0.18,
        "ladder_hz": (
            40.0, 100.0, 250.0, 500.0, 1000.0, 2000.0, 3500.0, 5000.0,
            6500.0, 8000.0, 10000.0, 12000.0, 14000.0, 16000.0, 17500.0,
        ),
    },
    "worn_portable": {
        "label": "Worn / Low-Bandwidth Portable (6.8 kHz Floor)",
        "expected_ceiling_hz": 6800.0,
        "tone_dur_sec": 0.25,
        "ladder_hz": (
            80.0, 160.0, 300.0, 600.0, 1000.0,
            1800.0, 3000.0, 4200.0, 5500.0, 7000.0,
        ),
    },
}

FOUR_PART_SWEEP_FREQS_HZ: Tuple[float, ...] = (
    100.0, 160.0, 250.0, 400.0, 630.0, 1000.0, 1600.0,
    2500.0, 3500.0, 5000.0, 6800.0, 8500.0, 10500.0, 12500.0, 15000.0,
)

ENCODING_TARGET_MODES: Tuple[Tuple[str, str], ...] = (
    ("hifi", "Like New / Hi-Fi (Max Bandwidth)"),
    ("worn_deck", "Used / Worn Deck (Wider Guards & Lower Density)"),
)
ENCODING_MODE_KEYS: Tuple[str, ...] = tuple(k for k, _lbl in ENCODING_TARGET_MODES)


def _utc_now(now_utc: Optional[datetime] = None) -> datetime:
    if now_utc is not None:
        return now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _parse_iso_utc(iso_str: str) -> Optional[datetime]:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def slugify_deck_id(name: str, existing: Sequence[str] = ()) -> str:
    """Create a deterministic filesystem/JSON-safe ID from a deck name."""
    raw = re.sub(r"[^a-z0-9]+", "_", str(name or "").strip().lower()).strip("_")
    base = raw or "deck"
    if base not in existing:
        return base
    idx = 2
    while f"{base}_{idx}" in existing:
        idx += 1
    return f"{base}_{idx}"


def _curve_dict_to_tuples(curve_dict: Dict[str, Any]) -> Tuple[Tuple[float, float], ...]:
    pts: List[Tuple[float, float]] = []
    for k, v in (curve_dict or {}).items():
        try:
            pts.append((float(k), float(v)))
        except (TypeError, ValueError):
            continue
    pts.sort(key=lambda item: item[0])
    return tuple(pts)


def apply_eq_curve_numpy(
    sig: Any,
    sr: int,
    curve_pts: Sequence[Tuple[float, float]],
    hpf_hz: float = 0.0,
    hum_hz: float = 0.0,
    normalize_peak: bool = True,
) -> Any:
    """
    Zero-phase FFT magnitude EQ + optional hum high-pass filter using lazy NumPy.
    Preserves linear phase across H-Sync edges and baseband MAC pixels.
    """
    import numpy as np

    arr = np.asarray(sig, dtype=np.float64)
    n = len(arr)
    if n < 64:
        return arr

    pts = sorted((float(f), float(db)) for f, db in (curve_pts or ()))
    max_abs_db = max((abs(db) for _f, db in pts), default=0.0)
    use_hpf = float(hpf_hz) > 36.0
    if max_abs_db < 0.35 and not use_hpf:
        return arr

    freqs = np.fft.rfftfreq(n, d=1.0 / float(sr))
    spec = np.fft.rfft(arr)

    gain = np.ones_like(freqs, dtype=np.float64)
    if pts and max_abs_db >= 0.35:
        f_pts = np.log10(np.maximum(20.0, np.asarray([p[0] for p in pts], dtype=np.float64)))
        db_pts = np.clip(np.asarray([p[1] for p in pts], dtype=np.float64), -12.0, 10.0)
        f_grid = np.log10(np.maximum(20.0, freqs))
        db_interp = np.interp(f_grid, f_pts, db_pts, left=0.0, right=0.0)
        gain *= np.power(10.0, db_interp / 20.0)

    if use_hpf:
        # Cap broadband HPF <= 75 Hz so NBSC baseband scanlines (~145+ Hz) never droop,
        # and notch narrowband motor hum peak (~hpf_hz / 1.35) cleanly.
        fc = max(35.0, min(75.0, float(hpf_hz)))
        r4 = np.power(freqs / fc, 4.0)
        gain *= r4 / (1.0 + r4)
        gain[0] = 0.0
        f_hum = float(hum_hz) if float(hum_hz) > 25.0 else (
            (float(hpf_hz) / 1.35) if float(hpf_hz) >= 85.0 else 0.0
        )
        if f_hum >= 30.0:
            gain *= 1.0 - np.exp(-0.5 * np.square((freqs - f_hum) / 5.5))

    y = np.fft.irfft(spec * gain, n=n)
    if normalize_peak:
        pk = float(np.max(np.abs(y)))
        if pk > 0.92:
            y = y * (0.90 / pk)
    return y


@dataclass(frozen=True)
class CalibrationCompensation:
    """
    Non-destructive decoder, EQ, gain-staging & sync-buffer compensation
    derived from the active deck profile (or Recorded-On + Played-Back-On pair).
    """

    active: bool = False
    speed_ratio: float = 1.0
    wow_flutter_pct: float = 0.0
    usable_ceiling_hz: float = 12000.0
    snr_db: float = 48.0
    encoding_target_mode: str = "hifi"
    recommended_buffer_ms: float = 600.0
    recorded_deck_name: str = ""
    playback_deck_name: str = ""
    cross_deck: bool = False
    tbc_window_frac: float = 0.11
    tx_gain: float = 1.0
    silence_floor_rms: float = 0.0
    dcd_squelch_dbfs: float = -42.0
    hpf_cutoff_hz: float = 35.0
    pre_emphasis_db: Tuple[Tuple[float, float], ...] = ()
    de_emphasis_db: Tuple[Tuple[float, float], ...] = ()

    @classmethod
    def flat(cls) -> "CalibrationCompensation":
        """Identity uncompensated parameters (used when calibration is bypassed or absent)."""
        return cls(
            active=False,
            speed_ratio=1.0,
            wow_flutter_pct=0.0,
            usable_ceiling_hz=12000.0,
            snr_db=48.0,
            encoding_target_mode="hifi",
            recommended_buffer_ms=600.0,
        )

    def vsync_search_frac(self) -> float:
        if not self.active:
            return 0.11
        return min(0.24, max(float(self.tbc_window_frac), 0.11 + 0.045 * max(0.0, float(self.wow_flutter_pct))))

    def hsync_search_frac(self) -> float:
        if not self.active:
            return 0.14
        return min(0.26, 0.14 + 0.045 * max(0.0, float(self.wow_flutter_pct)))

    def vsync_lock_thresh(self) -> float:
        if not self.active or self.snr_db >= 28.0:
            return 0.44
        return 0.36

    def doc_span_ratio(self) -> float:
        if not self.active:
            return 0.38
        return max(0.25, min(0.38, 0.25 + 0.0065 * max(0.0, float(self.snr_db) - 18.0)))

    def porch_smooth_blend(self) -> float:
        if not self.active or self.snr_db >= 32.0:
            return 0.0
        return min(0.32, (32.0 - float(self.snr_db)) * 0.025)

    def auto_buffer_extra_ms(self) -> float:
        if not self.active:
            return 0.0
        return min(1150.0, max(0.0, float(self.wow_flutter_pct) - 0.15) * 320.0)


@dataclass
class CalibrationProfile:
    """Persisted deck hardware & tape calibration measurements and preferences."""

    deck_id: str = ""
    deck_label: str = "Uncalibrated Deck"
    tape_type: str = "type_i"
    calibrated_at: str = ""
    expiry_days: int = 90
    bypassed: bool = False
    encoding_target_mode: str = "hifi"
    speed_ratio: float = 1.0
    speed_offset_pct: float = 0.0
    wow_flutter_pct: float = 0.0
    low_cutoff_hz: float = 35.0
    usable_ceiling_hz: float = 12000.0
    noise_floor_dbfs: float = -60.0
    snr_db: float = 48.0
    tone_response_db: Dict[str, float] = field(default_factory=dict)
    recommended_encoding_mode: str = "hifi"
    recommended_buffer_ms: float = 600.0
    tbc_window_frac: float = 0.11
    silence_floor_rms: float = 0.001
    hum_peak_hz: float = 0.0
    hum_ratio_db: float = -40.0
    hpf_cutoff_hz: float = 35.0
    dcd_squelch_dbfs: float = -42.0
    pre_emphasis_db: Dict[str, float] = field(default_factory=dict)
    de_emphasis_db: Dict[str, float] = field(default_factory=dict)
    tx_gain: float = 1.0
    alc_knee_detected: bool = False
    clip_level_dbfs: float = -3.0
    wpctl_sink_volume: Optional[float] = None
    wpctl_source_volume: Optional[float] = None
    sweep_version: int = 1

    def __post_init__(self) -> None:
        if not self.deck_id:
            self.deck_id = slugify_deck_id(self.deck_label)

    def age_days(self, now_utc: Optional[datetime] = None) -> float:
        dt = _parse_iso_utc(self.calibrated_at)
        if dt is None:
            return 9999.0
        delta = _utc_now(now_utc) - dt
        return max(0.0, delta.total_seconds() / 86400.0)

    def is_calibrated(self) -> bool:
        return _parse_iso_utc(self.calibrated_at) is not None

    def is_expired(self, now_utc: Optional[datetime] = None) -> bool:
        if not self.is_calibrated():
            return True
        return self.age_days(now_utc) > float(max(1, int(self.expiry_days)))

    def status_badge(self, now_utc: Optional[datetime] = None) -> Tuple[str, str, str]:
        """Return `(kind, short_badge_text, tooltip_detail)` across ACTIVE / BYPASSED / STALE."""
        if self.bypassed:
            return (
                "bypassed",
                "CAL: BYPASSED",
                "Calibration Bypassed -- Expecting flat uncompensated return (ideal for loopback / fresh tape).",
            )
        if not self.is_calibrated():
            return (
                "stale",
                "CAL: STALE - Recalibrate Recommended",
                "No deck calibration recorded yet -- non-blocking: open Calibration to profile deck or enable Bypass.",
            )
        age = self.age_days(now_utc)
        if self.is_expired(now_utc):
            return (
                "stale",
                "CAL: STALE - Recalibrate Recommended",
                f"Profile '{self.deck_label}' is {age:.0f}d old (>{int(self.expiry_days)}d). "
                "Still usable, but recalibration is recommended.",
            )
        return (
            "active",
            "CAL: ACTIVE",
            f"Deck '{self.deck_label}' | Spd {self.speed_ratio:.3f}x ({self.speed_offset_pct:+.2f}%) | "
            f"Wow {self.wow_flutter_pct:.2f}% | Ceil {self.usable_ceiling_hz:.0f} Hz | "
            f"TXGain {self.tx_gain:.2f} | HPF {self.hpf_cutoff_hz:.0f} Hz | "
            f"SNR {self.snr_db:.1f} dB ({age:.0f}d old)",
        )

    def to_compensation(self, now_utc: Optional[datetime] = None) -> CalibrationCompensation:
        """Convert profile into active non-destructive compensation (or `flat()` when bypassed/empty)."""
        if self.bypassed or not self.is_calibrated():
            return CalibrationCompensation.flat()
        return CalibrationCompensation(
            active=True,
            speed_ratio=max(0.45, min(2.30, float(self.speed_ratio))),
            wow_flutter_pct=max(0.0, float(self.wow_flutter_pct)),
            usable_ceiling_hz=max(2500.0, float(self.usable_ceiling_hz)),
            snr_db=max(6.0, float(self.snr_db)),
            encoding_target_mode=(
                self.encoding_target_mode
                if self.encoding_target_mode in ENCODING_MODE_KEYS
                else "hifi"
            ),
            recommended_buffer_ms=max(300.0, float(self.recommended_buffer_ms)),
            recorded_deck_name=self.deck_label,
            playback_deck_name=self.deck_label,
            cross_deck=False,
            tbc_window_frac=max(0.08, min(0.24, float(self.tbc_window_frac))),
            tx_gain=max(0.10, min(1.0, float(self.tx_gain))),
            silence_floor_rms=max(0.0, float(self.silence_floor_rms)),
            dcd_squelch_dbfs=float(self.dcd_squelch_dbfs),
            hpf_cutoff_hz=max(20.0, float(self.hpf_cutoff_hz)),
            pre_emphasis_db=_curve_dict_to_tuples(self.pre_emphasis_db),
            de_emphasis_db=_curve_dict_to_tuples(self.de_emphasis_db),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CalibrationProfile":
        if not isinstance(data, dict):
            return cls()
        tt = str(data.get("tape_type", "type_i"))
        if tt not in TAPE_TYPES:
            tt = "type_i"
        enc_m = str(data.get("encoding_target_mode", "hifi"))
        if enc_m not in ENCODING_MODE_KEYS:
            enc_m = "hifi"
        rec_m = str(data.get("recommended_encoding_mode", enc_m))
        if rec_m not in ENCODING_MODE_KEYS:
            rec_m = enc_m

        def _parse_db_map(raw_m: Any) -> Dict[str, float]:
            out: Dict[str, float] = {}
            if isinstance(raw_m, dict):
                for k, v in raw_m.items():
                    try:
                        out[str(k)] = round(float(v), 2)
                    except Exception:
                        pass
            return out

        def _opt_float(val: Any) -> Optional[float]:
            if val is None:
                return None
            try:
                return float(val)
            except (TypeError, ValueError):
                return None

        lbl = str(data.get("deck_label", "Uncalibrated Deck"))
        d_id = str(data.get("deck_id", "") or "").strip() or slugify_deck_id(lbl)
        return cls(
            deck_id=d_id,
            deck_label=lbl,
            tape_type=tt,
            calibrated_at=str(data.get("calibrated_at", "")),
            expiry_days=max(1, min(3650, int(data.get("expiry_days", 90)))),
            bypassed=bool(data.get("bypassed", False)),
            encoding_target_mode=enc_m,
            speed_ratio=float(data.get("speed_ratio", 1.0)),
            speed_offset_pct=float(data.get("speed_offset_pct", 0.0)),
            wow_flutter_pct=max(0.0, float(data.get("wow_flutter_pct", 0.0))),
            low_cutoff_hz=max(10.0, float(data.get("low_cutoff_hz", 35.0))),
            usable_ceiling_hz=max(500.0, float(data.get("usable_ceiling_hz", 12000.0))),
            noise_floor_dbfs=float(data.get("noise_floor_dbfs", -60.0)),
            snr_db=max(0.0, float(data.get("snr_db", 48.0))),
            tone_response_db=_parse_db_map(data.get("tone_response_db", {})),
            recommended_encoding_mode=rec_m,
            recommended_buffer_ms=max(300.0, float(data.get("recommended_buffer_ms", 600.0))),
            tbc_window_frac=max(0.06, min(0.24, float(data.get("tbc_window_frac", 0.11)))),
            silence_floor_rms=max(0.0, float(data.get("silence_floor_rms", 0.001))),
            hum_peak_hz=max(0.0, float(data.get("hum_peak_hz", 0.0))),
            hum_ratio_db=float(data.get("hum_ratio_db", -40.0)),
            hpf_cutoff_hz=max(20.0, min(400.0, float(data.get("hpf_cutoff_hz", 35.0)))),
            dcd_squelch_dbfs=float(data.get("dcd_squelch_dbfs", -42.0)),
            pre_emphasis_db=_parse_db_map(data.get("pre_emphasis_db", {})),
            de_emphasis_db=_parse_db_map(data.get("de_emphasis_db", {})),
            tx_gain=max(0.10, min(1.0, float(data.get("tx_gain", 1.0)))),
            alc_knee_detected=bool(data.get("alc_knee_detected", False)),
            clip_level_dbfs=float(data.get("clip_level_dbfs", -3.0)),
            wpctl_sink_volume=_opt_float(data.get("wpctl_sink_volume")),
            wpctl_source_volume=_opt_float(data.get("wpctl_source_volume")),
            sweep_version=int(data.get("sweep_version", 1)),
        )


def _blend_cross_deck_de_emphasis(
    rec: CalibrationProfile,
    play: CalibrationProfile,
    net_ceil: float,
) -> Tuple[Tuple[float, float], ...]:
    """Blend record-side + playback-side de-emphasis curves for cross-deck transfers."""
    all_keys = set((rec.de_emphasis_db or {}).keys()) | set((play.de_emphasis_db or {}).keys())
    if not all_keys:
        return ()
    out: List[Tuple[float, float]] = []
    for k in all_keys:
        try:
            freq = float(k)
        except (TypeError, ValueError):
            continue
        vr = float(rec.de_emphasis_db.get(k, 0.0))
        vp = float(play.de_emphasis_db.get(k, 0.0))
        val = 0.5 * (vr + vp)
        if freq > net_ceil * 1.15:
            taper = max(0.0, 1.0 - (freq - net_ceil * 1.15) / max(300.0, net_ceil * 0.25))
            val *= taper
        val = max(-4.0, min(9.0, round(val, 2)))
        if abs(val) >= 0.05:
            out.append((freq, val))
    out.sort(key=lambda item: item[0])
    return tuple(out)


@dataclass
class DeckRegistry:
    """User-managed multi-deck registry persisted to `logs/decks.json`."""

    version: int = 2
    routing_mode: str = "same_deck"
    active_deck_id: str = ""
    recorded_deck_id: str = ""
    playback_deck_id: str = ""
    bypassed: bool = False
    decks: Dict[str, CalibrationProfile] = field(default_factory=dict)

    def list_decks(self) -> List[CalibrationProfile]:
        return sorted(self.decks.values(), key=lambda p: (p.deck_label.lower(), p.deck_id))

    def get_deck(self, deck_id: str) -> Optional[CalibrationProfile]:
        return self.decks.get(str(deck_id or "").strip())

    def active_profile(self) -> CalibrationProfile:
        target_id = (
            self.playback_deck_id
            if (self.routing_mode == "cross_deck" and self.playback_deck_id in self.decks)
            else self.active_deck_id
        )
        prof = self.decks.get(target_id)
        if prof is not None:
            if self.bypassed and not prof.bypassed:
                return CalibrationProfile(**{**prof.to_dict(), "bypassed": True})
            return prof
        return CalibrationProfile(bypassed=self.bypassed)

    def upsert_deck(
        self,
        profile: CalibrationProfile,
        set_active: bool = True,
        role: str = "same_deck",
    ) -> CalibrationProfile:
        d_id = (profile.deck_id or "").strip()
        if not d_id or d_id == slugify_deck_id("Uncalibrated Deck"):
            d_id = slugify_deck_id(profile.deck_label)
            profile.deck_id = d_id
        self.decks[d_id] = profile
        if set_active:
            self.active_deck_id = d_id
            if role == "recorded_on":
                self.recorded_deck_id = d_id
            elif role == "played_back_on":
                self.playback_deck_id = d_id
            else:
                self.recorded_deck_id = d_id
                self.playback_deck_id = d_id
        if role in ("same_deck", "cross_deck"):
            self.routing_mode = role
        self.bypassed = bool(profile.bypassed)
        return profile

    def delete_deck(self, deck_id: str) -> None:
        self.decks.pop(str(deck_id or "").strip(), None)
        remaining = list(self.decks.keys())
        fallback = remaining[0] if remaining else ""
        if self.active_deck_id == deck_id:
            self.active_deck_id = fallback
        if self.recorded_deck_id == deck_id:
            self.recorded_deck_id = fallback
        if self.playback_deck_id == deck_id:
            self.playback_deck_id = fallback

    def set_routing(
        self,
        mode: str,
        recorded_deck_id: str,
        playback_deck_id: Optional[str] = None,
    ) -> None:
        r_mode = "cross_deck" if mode == "cross_deck" else "same_deck"
        self.routing_mode = r_mode
        if recorded_deck_id in self.decks:
            self.recorded_deck_id = recorded_deck_id
        if r_mode == "same_deck":
            self.playback_deck_id = self.recorded_deck_id
            if self.recorded_deck_id in self.decks:
                self.active_deck_id = self.recorded_deck_id
        else:
            if playback_deck_id and playback_deck_id in self.decks:
                self.playback_deck_id = playback_deck_id
                self.active_deck_id = playback_deck_id

    def stale_and_uncalibrated_counts(
        self, now_utc: Optional[datetime] = None
    ) -> Tuple[int, int, int]:
        uncal = 0
        stale = 0
        for p in self.decks.values():
            if not p.is_calibrated():
                uncal += 1
            elif p.is_expired(now_utc):
                stale += 1
        return uncal, stale, len(self.decks)

    def status_badge(self, now_utc: Optional[datetime] = None) -> Tuple[str, str, str]:
        """
        Return `(kind, badge_text, tooltip)` summarizing active deck state AND
        the count of uncalibrated/stale decks across `decks.json`.
        """
        uncal, stale, total = self.stale_and_uncalibrated_counts(now_utc)
        need_cal = uncal + stale
        stale_suffix = f" | {need_cal} uncal/stale" if need_cal > 0 else ""

        if self.bypassed:
            return (
                "bypassed",
                f"CAL: BYPASSED{stale_suffix}" if total > 0 else "CAL: BYPASSED",
                f"Calibration Bypassed (flat/uncompensated). Registry: {total} deck(s), {uncal} uncalibrated, {stale} stale.",
            )

        if total == 0:
            return (
                "stale",
                "CAL: STALE (0 Decks)",
                "No decks registered in decks.json -- open Calibration to add and sweep a deck.",
            )

        prof = self.active_profile()
        is_cross = (
            self.routing_mode == "cross_deck"
            and self.recorded_deck_id in self.decks
            and self.playback_deck_id in self.decks
            and self.recorded_deck_id != self.playback_deck_id
        )
        rec_p = self.decks.get(self.recorded_deck_id) if is_cross else prof
        play_p = self.decks.get(self.playback_deck_id) if is_cross else prof

        if is_cross and rec_p is not None and play_p is not None:
            pair_lbl = f"{rec_p.deck_label} -> {play_p.deck_label}"
            pair_ok = rec_p.is_calibrated() and play_p.is_calibrated()
            pair_exp = rec_p.is_expired(now_utc) or play_p.is_expired(now_utc)
            if pair_ok and not pair_exp:
                return (
                    "active",
                    f"CAL: ACTIVE ({pair_lbl}){stale_suffix}",
                    f"Cross-deck routing active ({pair_lbl}). Registry: {total} deck(s), {need_cal} needing calibration.",
                )
            return (
                "stale",
                f"CAL: STALE ({pair_lbl}) | {max(1, need_cal)} uncal/stale",
                f"Cross-deck pair needs calibration ({pair_lbl}). Registry: {total} deck(s), {uncal} uncal, {stale} stale.",
            )

        if not prof.is_calibrated():
            return (
                "stale",
                f"CAL: STALE ({prof.deck_label}) | {need_cal} uncal/stale",
                f"Deck '{prof.deck_label}' is uncalibrated. Registry: {total} deck(s), {uncal} uncal, {stale} stale.",
            )
        if prof.is_expired(now_utc):
            return (
                "stale",
                f"CAL: STALE ({prof.deck_label}) | {need_cal} uncal/stale",
                f"Deck '{prof.deck_label}' calibration expired ({prof.age_days(now_utc):.0f}d). Registry: {total} deck(s), {need_cal} uncal/stale.",
            )
        return (
            "active",
            f"CAL: ACTIVE ({prof.deck_label}){stale_suffix}",
            f"Active deck '{prof.deck_label}' | Spd {prof.speed_ratio:.3f}x | Ceil {prof.usable_ceiling_hz:.0f} Hz | Registry: {total} deck(s), {need_cal} uncal/stale.",
        )

    def get_compensation(self, now_utc: Optional[datetime] = None) -> CalibrationCompensation:
        if self.bypassed:
            return CalibrationCompensation.flat()
        if (
            self.routing_mode == "cross_deck"
            and self.recorded_deck_id in self.decks
            and self.playback_deck_id in self.decks
            and self.recorded_deck_id != self.playback_deck_id
        ):
            rec = self.decks[self.recorded_deck_id]
            play = self.decks[self.playback_deck_id]
            if rec.bypassed or play.bypassed:
                return CalibrationCompensation.flat()
            if rec.is_calibrated() and play.is_calibrated():
                net_speed = max(0.45, min(2.30, float(play.speed_ratio) / max(0.45, float(rec.speed_ratio))))
                net_wow = round(math.hypot(float(rec.wow_flutter_pct), float(play.wow_flutter_pct)), 3)
                net_tbc = round(min(0.24, max(0.11, 0.08 + 0.055 * net_wow)), 4)
                net_ceil = min(float(rec.usable_ceiling_hz), float(play.usable_ceiling_hz))
                net_snr = min(float(rec.snr_db), float(play.snr_db))
                net_hpf = max(float(rec.hpf_cutoff_hz), float(play.hpf_cutoff_hz))
                net_sil = max(float(rec.silence_floor_rms), float(play.silence_floor_rms))
                net_dcd = max(float(rec.dcd_squelch_dbfs), float(play.dcd_squelch_dbfs))
                net_buf = round(600.0 + min(1150.0, max(0.0, net_wow - 0.15) * 320.0), 0)
                enc_mode = (
                    "worn_deck"
                    if (rec.encoding_target_mode == "worn_deck" or play.encoding_target_mode == "worn_deck")
                    else "hifi"
                )
                return CalibrationCompensation(
                    active=True,
                    speed_ratio=net_speed,
                    wow_flutter_pct=net_wow,
                    usable_ceiling_hz=max(2500.0, net_ceil),
                    snr_db=max(6.0, net_snr),
                    encoding_target_mode=enc_mode,
                    recommended_buffer_ms=max(300.0, net_buf),
                    recorded_deck_name=rec.deck_label,
                    playback_deck_name=play.deck_label,
                    cross_deck=True,
                    tbc_window_frac=net_tbc,
                    tx_gain=max(0.10, min(1.0, float(rec.tx_gain))),
                    silence_floor_rms=net_sil,
                    dcd_squelch_dbfs=net_dcd,
                    hpf_cutoff_hz=net_hpf,
                    pre_emphasis_db=_curve_dict_to_tuples(rec.pre_emphasis_db),
                    de_emphasis_db=_blend_cross_deck_de_emphasis(rec, play, net_ceil),
                )
        return self.active_profile().to_compensation(now_utc)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": int(self.version),
            "routing_mode": self.routing_mode,
            "active_deck_id": self.active_deck_id,
            "recorded_deck_id": self.recorded_deck_id,
            "playback_deck_id": self.playback_deck_id,
            "bypassed": bool(self.bypassed),
            "decks": {did: prof.to_dict() for did, prof in self.decks.items()},
        }

    @classmethod
    def load(cls, path: Optional[str] = None) -> "DeckRegistry":
        reg_path = path or DEFAULT_DECKS_FILE
        if os.path.isfile(reg_path):
            try:
                with open(reg_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    decks_raw = raw.get("decks", {})
                    decks: Dict[str, CalibrationProfile] = {}
                    if isinstance(decks_raw, dict):
                        for did, d_obj in decks_raw.items():
                            prof = CalibrationProfile.from_dict(d_obj)
                            if did:
                                prof.deck_id = str(did)
                            decks[prof.deck_id] = prof
                    r_mode = "cross_deck" if raw.get("routing_mode") == "cross_deck" else "same_deck"
                    act_id = str(raw.get("active_deck_id", "") or "")
                    if act_id not in decks and decks:
                        act_id = next(iter(decks))
                    rec_id = str(raw.get("recorded_deck_id", act_id) or act_id)
                    play_id = str(raw.get("playback_deck_id", act_id) or act_id)
                    return cls(
                        version=int(raw.get("version", 2)),
                        routing_mode=r_mode,
                        active_deck_id=act_id,
                        recorded_deck_id=rec_id,
                        playback_deck_id=play_id,
                        bypassed=bool(raw.get("bypassed", False)),
                        decks=decks,
                    )
            except Exception:
                pass

        # Auto-migrate legacy single-deck deck_calibration.json if using default location
        if path is None and os.path.isfile(DEFAULT_CALIBRATION_FILE):
            try:
                with open(DEFAULT_CALIBRATION_FILE, "r", encoding="utf-8") as f:
                    leg = CalibrationProfile.from_dict(json.load(f))
                reg = cls()
                reg.upsert_deck(leg, set_active=True, role="same_deck")
                return reg
            except Exception:
                pass
        return cls()

    def save(self, path: Optional[str] = None) -> None:
        reg_path = path or DEFAULT_DECKS_FILE
        reg_dir = os.path.dirname(os.path.abspath(reg_path))
        os.makedirs(reg_dir, exist_ok=True)
        tmp_path = os.path.join(reg_dir, f".decks_{os.getpid()}.tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, reg_path)


class CalibrationManager:
    """Atomic disk persistence manager bridging legacy single-file API and `DeckRegistry`."""

    @staticmethod
    def load(path: Optional[str] = None) -> CalibrationProfile:
        if path is not None:
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        return CalibrationProfile.from_dict(json.load(f))
                except Exception:
                    pass
            return CalibrationProfile()
        return DeckRegistry.load().active_profile()

    @staticmethod
    def save(profile: CalibrationProfile, path: Optional[str] = None) -> None:
        if path is not None:
            cfg_dir = os.path.dirname(os.path.abspath(path))
            os.makedirs(cfg_dir, exist_ok=True)
            tmp_path = os.path.join(cfg_dir, f".deck_cal_{os.getpid()}.tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(profile.to_dict(), f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
            return
        reg = DeckRegistry.load()
        reg.upsert_deck(profile, set_active=True, role=reg.routing_mode or "same_deck")
        reg.save()

    @staticmethod
    def clear(path: Optional[str] = None) -> CalibrationProfile:
        if path is not None:
            if os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
            return CalibrationProfile()
        if os.path.isfile(DEFAULT_CALIBRATION_FILE):
            try:
                os.remove(DEFAULT_CALIBRATION_FILE)
            except OSError:
                pass
        reg = DeckRegistry.load()
        if reg.active_deck_id:
            reg.delete_deck(reg.active_deck_id)
        reg.bypassed = False
        reg.save()
        return CalibrationProfile()

    @classmethod
    def get_active_compensation(cls, path: Optional[str] = None) -> CalibrationCompensation:
        if path is not None:
            return cls.load(path=path).to_compensation()
        return DeckRegistry.load().get_compensation()


class DeckCalibrator:
    """
    Generates pure-stdlib multi-tone calibration sweeps and performs
    non-destructive acoustic measurement of return recordings.
    """

    LEAD_GUARD_SEC: float = 0.20
    PILOT_DUR_SEC: float = 0.90
    GAP_SEC: float = 0.10
    SILENCE_WIN_SEC: float = 0.65
    INTER_TONE_GAP_SEC: float = 0.03

    @classmethod
    def generate_calibration_sweep_wav(
        cls,
        output_wav: str,
        tape_type: str = "type_i",
        sr: int = SAMPLE_RATE,
    ) -> Dict[str, Any]:
        """Write a pure-stdlib PCM16 calibration WAV tuned for `tape_type`."""
        tt = tape_type if tape_type in TAPE_TYPES else "type_i"
        cfg = TAPE_TYPES[tt]
        ladder: Tuple[float, ...] = tuple(cfg["ladder_hz"])
        tone_dur = float(cfg["tone_dur_sec"])

        samples: List[float] = []

        def _append_silence(sec: float) -> None:
            samples.extend([0.0] * int(round(sec * sr)))

        def _append_tone(freq_hz: float, dur_sec: float, amp: float = 0.65) -> None:
            n = max(16, int(round(dur_sec * sr)))
            edge = min(n // 5, int(round(0.008 * sr)))
            w = 2.0 * math.pi * float(freq_hz) / float(sr)
            sin = math.sin
            for i in range(n):
                env = 1.0
                if i < edge:
                    env = i / float(max(1, edge))
                elif i >= n - edge:
                    env = (n - 1 - i) / float(max(1, edge))
                samples.append(amp * env * sin(w * i))

        _append_silence(cls.LEAD_GUARD_SEC)
        _append_tone(PILOT_HZ, cls.PILOT_DUR_SEC, amp=0.72)
        _append_silence(cls.GAP_SEC)
        _append_silence(cls.SILENCE_WIN_SEC)
        _append_silence(cls.GAP_SEC)

        for freq in ladder:
            _append_tone(freq, tone_dur, amp=0.65)
            _append_silence(cls.INTER_TONE_GAP_SEC)

        # Dual-tone jitter burst (1000 Hz + 3500 Hz)
        n_dual = int(round(0.25 * sr))
        edge_d = min(n_dual // 5, int(round(0.008 * sr)))
        w1 = 2.0 * math.pi * 1000.0 / float(sr)
        w2 = 2.0 * math.pi * 3500.0 / float(sr)
        for i in range(n_dual):
            env = 1.0
            if i < edge_d:
                env = i / float(max(1, edge_d))
            elif i >= n_dual - edge_d:
                env = (n_dual - 1 - i) / float(max(1, edge_d))
            samples.append(0.32 * env * (math.sin(w1 * i) + math.sin(w2 * i)))

        _append_silence(0.20)

        pcm = array.array(
            "h",
            (max(-32767, min(32767, int(round(v * 32767.0)))) for v in samples),
        )
        if sys.byteorder != "little":
            pcm.byteswap()
        os.makedirs(os.path.dirname(os.path.abspath(output_wav)), exist_ok=True)
        with wave.open(output_wav, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())

        dur_s = len(samples) / float(sr)
        return {
            "ok": True,
            "wav_path": output_wav,
            "tape_type": tt,
            "tape_label": cfg["label"],
            "expected_ceiling_hz": float(cfg["expected_ceiling_hz"]),
            "duration_sec": round(dur_s, 2),
            "ladder_hz": list(ladder),
        }

    @classmethod
    def _read_mono_pcm16(cls, wav_path: str) -> Tuple[List[float], int]:
        if not os.path.isfile(wav_path):
            raise RuntimeError(f"Calibration WAV not found: {wav_path}")
        with wave.open(wav_path, "rb") as wf:
            n_ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if sw != 2 or not raw:
            raise RuntimeError(f"Unsupported PCM16 calibration WAV: {wav_path}")
        arr = array.array("h")
        arr.frombytes(raw)
        if sys.byteorder != "little":
            arr.byteswap()
        inv = 1.0 / 32768.0
        if n_ch == 1:
            mono = [v * inv for v in arr]
        else:
            mono = [arr[i] * inv for i in range(0, len(arr) - n_ch + 1, n_ch)]
        return mono, sr

    @classmethod
    def _detect_pilot_runs(
        cls,
        mono: Sequence[float],
        sr: int,
        min_freq_hz: float = 675.0,
        max_freq_hz: float = 3450.0,
    ) -> List[List[Tuple[int, float, float]]]:
        """
        Locate all stationary tonal runs across `[min_freq_hz .. max_freq_hz]`.
        Promotes 1.5x (3/2) and 2.0x true fundamentals above strong 2/3 or 1/2
        sub-harmonics and bridges brief cassette dropouts up to 250 ms.
        """
        decim = max(1, sr // 16000)
        sub = mono[::decim]
        sr_d = sr // decim
        win_d = max(128, int(round(0.050 * sr_d)))
        hop_d = max(32, int(round(0.015 * sr_d)))
        hann = [0.5 * (1.0 - math.cos(2.0 * math.pi * k / max(1, win_d - 1))) for k in range(win_d)]

        step_hz = 18.0
        f_hi_safe = min(float(max_freq_hz), 0.44 * float(sr_d))
        n_steps = max(2, int((f_hi_safe - float(min_freq_hz)) / step_hz) + 1)
        coarse_grid = tuple(float(min_freq_hz) + step_hz * k for k in range(n_steps))

        pilot_wins: List[Tuple[int, float, float]] = []
        pos_d = 0
        while pos_d + win_d <= len(sub):
            raw_seg = sub[pos_d : pos_d + win_d]
            rms_sq = sum(x * x for x in raw_seg) / float(win_d)
            if rms_sq > 1.0e-4:
                w_seg = [x * h for x, h in zip(raw_seg, hann)]
                w_tot = sum(x * x for x in w_seg) * len(w_seg) * 0.5 + 1e-12
                pows = [goertzel_power(w_seg, sr_d, f) for f in coarse_grid]
                bi = max(range(len(pows)), key=lambda idx: pows[idx])
                fc = coarse_grid[bi]
                p_peak = pows[bi]

                # Guard against 2/3 or 1/2 sub-harmonic false-locks (e.g. 1000 Hz beating 1500 Hz)
                fc_sel = fc
                p_sel = p_peak
                promoted = False
                for mult in (1.5, 2.0):
                    f_up = fc * mult
                    if f_up <= f_hi_safe:
                        # Probe exact +-20 Hz around harmonic candidate in case coarse bin is off-grid
                        best_up_f = f_up
                        best_up_p = 0.0
                        for df in (-18.0, 0.0, 18.0):
                            fp = f_up + df
                            if min_freq_hz <= fp <= f_hi_safe:
                                gp = goertzel_power(w_seg, sr_d, fp)
                                if gp > best_up_p:
                                    best_up_p = gp
                                    best_up_f = fp
                        if (
                            best_up_p >= 0.35 * p_peak
                            and best_up_p > 0.15 * w_tot
                            and (p_peak + best_up_p) > 0.42 * w_tot
                        ):
                            fc_sel = best_up_f
                            p_sel = best_up_p
                            promoted = True
                            break

                if promoted or p_sel > 0.38 * w_tot:
                    pm = math.sqrt(goertzel_power(w_seg, sr_d, max(20.0, fc_sel - 10.0)))
                    p0 = math.sqrt(p_sel)
                    pp = math.sqrt(goertzel_power(w_seg, sr_d, min(0.47 * sr_d, fc_sel + 10.0)))
                    den = pm - 2.0 * p0 + pp
                    delta = max(-0.5, min(0.5, 0.5 * (pm - pp) / den)) if abs(den) > 1e-12 else 0.0
                    pilot_wins.append((pos_d * decim, fc_sel + delta * 10.0, math.sqrt(rms_sq)))
            pos_d += hop_d

        if not pilot_wins:
            return []

        runs: List[List[Tuple[int, float, float]]] = []
        cur_run: List[Tuple[int, float, float]] = [pilot_wins[0]]
        max_gap = int(0.25 * sr)
        for item in pilot_wins[1:]:
            prev = cur_run[-1]
            same_time = (item[0] - prev[0]) <= max_gap
            same_freq = abs(item[1] - prev[1]) <= max(35.0, 0.04 * prev[1])
            if same_time and same_freq:
                cur_run.append(item)
            else:
                runs.append(cur_run)
                cur_run = [item]
        runs.append(cur_run)
        valid_runs = [r for r in runs if len(r) >= 6]
        if valid_runs:
            return valid_runs
        return [max(runs, key=len)]

    @classmethod
    def _detect_pilot_run(
        cls,
        mono: Sequence[float],
        sr: int,
        min_freq_hz: float = 675.0,
        max_freq_hz: float = 3450.0,
    ) -> List[Tuple[int, float, float]]:
        """Locate longest stationary pilot tone run across `[min_freq_hz .. max_freq_hz]`."""
        runs = cls._detect_pilot_runs(
            mono, sr, min_freq_hz=min_freq_hz, max_freq_hz=max_freq_hz
        )
        return max(runs, key=len) if runs else []

    @classmethod
    def generate_4part_calibration_wav(
        cls,
        output_wav: str,
        tape_type: str = "type_i",
        sr: int = SAMPLE_RATE,
    ) -> Dict[str, Any]:
        """
        Synthesize 4-part PCM16 mono calibration WAV (~13.50s):
          1. 3.5s Steady 1500 Hz Pilot (supports 0.45x..2.30x speed + wow/flutter)
          2. 2.0s Silence Floor (noise floor + 50/60/120/180 Hz motor hum)
          3. 4.0s Log Sine Sweep (100 Hz -> 15 kHz for Pre/De-Emphasis EQ)
          4. 3.0s Amplitude Ramp (10 steps x 0.30s @ 1000 Hz for ALC/-3 dBFS clip)
        """
        tt = tape_type if tape_type in TAPE_TYPES else "type_i"
        cfg = TAPE_TYPES[tt]
        samples: List[float] = []
        sin = math.sin
        pi2 = 2.0 * math.pi

        def _append_silence(sec: float) -> None:
            samples.extend([0.0] * int(round(sec * sr)))

        def _append_tone(freq_hz: float, dur_sec: float, amp: float) -> None:
            n = max(16, int(round(dur_sec * sr)))
            edge = min(n // 5, int(round(0.008 * sr)))
            w = pi2 * float(freq_hz) / float(sr)
            for i in range(n):
                env = 1.0
                if i < edge:
                    env = i / float(max(1, edge))
                elif i >= n - edge:
                    env = (n - 1 - i) / float(max(1, edge))
                samples.append(amp * env * sin(w * i))

        _append_silence(0.20)
        # Part 1: 3.5s Steady Pilot
        _append_tone(PILOT_HZ, 3.50, amp=0.68)
        _append_silence(0.20)
        # Part 2: 2.0s Silence Floor
        _append_silence(2.00)
        _append_silence(0.20)

        # Part 3: 4.0s Logarithmic Sine Sweep (100 Hz -> 15 kHz)
        f0_log, f1_log, dur_log = 100.0, 15000.0, 4.00
        n_log = int(round(dur_log * sr))
        edge_log = int(round(0.015 * sr))
        ln_ratio = math.log(f1_log / f0_log)
        k_chirp = pi2 * f0_log * dur_log / ln_ratio
        for i in range(n_log):
            t_s = i / float(sr)
            phi = k_chirp * (math.exp(ln_ratio * (t_s / dur_log)) - 1.0)
            env = 1.0
            if i < edge_log:
                env = i / float(max(1, edge_log))
            elif i >= n_log - edge_log:
                env = (n_log - 1 - i) / float(max(1, edge_log))
            samples.append(0.65 * env * sin(phi))
        _append_silence(0.20)

        # Part 4: 3.0s Amplitude Ramp (10 steps x 0.30s @ 1000 Hz, 0.10 .. 1.00)
        for step_i in range(10):
            amp_step = 0.10 * float(step_i + 1)
            n_st = int(round(0.30 * sr))
            edge_st = int(round(0.005 * sr))
            w_st = pi2 * 1000.0 / float(sr)
            for i in range(n_st):
                env = 1.0
                if i < edge_st:
                    env = i / float(max(1, edge_st))
                elif i >= n_st - edge_st:
                    env = (n_st - 1 - i) / float(max(1, edge_st))
                samples.append(amp_step * env * sin(w_st * i))
        _append_silence(0.20)

        pcm = array.array(
            "h",
            (max(-32767, min(32767, int(round(v * 32767.0)))) for v in samples),
        )
        if sys.byteorder != "little":
            pcm.byteswap()
        os.makedirs(os.path.dirname(os.path.abspath(output_wav)), exist_ok=True)
        with wave.open(output_wav, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())

        return {
            "ok": True,
            "wav_path": output_wav,
            "tape_type": tt,
            "tape_label": cfg["label"],
            "expected_ceiling_hz": float(cfg["expected_ceiling_hz"]),
            "duration_sec": round(len(samples) / float(sr), 2),
            "ladder_hz": list(FOUR_PART_SWEEP_FREQS_HZ),
            "sweep_version": 2,
        }

    @classmethod
    def analyze_4part_calibration_wav(
        cls,
        wav_path: str,
        tape_type: str = "type_i",
        deck_label: str = "Custom Deck",
        expiry_days: int = 90,
        bypassed: bool = False,
        encoding_target_mode: Optional[str] = None,
        wpctl_levels: Optional[Dict[str, Optional[float]]] = None,
    ) -> CalibrationProfile:
        """
        Analyze a recorded 4-part calibration return WAV in pure stdlib:
          1. Wide DIY pilot speed (0.45x..2.30x) + wow/flutter -> auto TBC window
          2. 2s Silence floor -> raw SNR, DCD squelch threshold, hum peak -> HPF
          3. 100 Hz - 15 kHz Log sweep -> rolloff, record Pre-Emphasis & playback De-Emphasis
          4. Amplitude ramp -> ALC knee & -3 dBFS clip -> backed-off 10% `tx_gain` + wpctl snapshot
        """
        tt = tape_type if tape_type in TAPE_TYPES else "type_i"
        mono, sr = cls._read_mono_pcm16(wav_path)
        n_tot = len(mono)

        cand_runs = [
            r
            for r in cls._detect_pilot_runs(mono, sr, min_freq_hz=675.0, max_freq_hz=3450.0)
            if len(r) >= 6
        ]
        if not cand_runs:
            raise RuntimeError("Could not detect 1500 Hz reference pilot across 0.45x-2.30x range.")

        cand_info: List[Dict[str, Any]] = []
        for r_i in cand_runs:
            core_i = r_i[3:-3] if len(r_i) >= 12 else r_i
            fs_i = sorted(item[1] for item in core_i)
            rs_i = sorted(item[2] for item in core_i)
            med_f = fs_i[len(fs_i) // 2]
            med_r = max(1e-6, rs_i[len(rs_i) // 2])
            spd_i = max(0.45, min(2.30, med_f / PILOT_HZ))
            end_i = r_i[-1][0] + int(0.045 * sr)
            rem_sec = max(0.0, float(n_tot - end_i) / float(sr))

            # Amplitude stationarity: Part 1 is constant (~1.0), Part 4 is a 10x rising ramp (>1.8)
            r_lo = rs_i[max(0, int(0.10 * (len(rs_i) - 1)))]
            r_hi = rs_i[min(len(rs_i) - 1, int(0.90 * (len(rs_i) - 1)))]
            rms_spread = r_hi / max(r_lo, 1e-6)
            q_n = max(2, len(r_i) // 4)
            head_r = sum(it[2] for it in r_i[:q_n]) / float(q_n)
            tail_r = sum(it[2] for it in r_i[-q_n:]) / float(q_n)
            ramp_ratio = tail_r / max(head_r, 1e-6)

            score = min(3.5, len(r_i) * 0.03)
            if rem_sec < 4.0 / spd_i:
                score -= 100.0
            elif rem_sec < 7.5 / spd_i:
                score -= 15.0 * (1.0 - rem_sec / (7.5 / spd_i))
            else:
                score += 4.0

            if ramp_ratio <= 1.35 and rms_spread <= 1.45:
                score += 3.5
            elif ramp_ratio >= 1.75 or rms_spread >= 1.90:
                score -= 10.0

            # Structural look-ahead: Part 1 precedes Part 2 silence valley & Part 3 log sweep
            s0 = end_i + int(round((0.55 / spd_i) * sr))
            s1 = end_i + int(round((1.85 / spd_i) * sr))
            w0 = end_i + int(round((2.50 / spd_i) * sr))
            w1 = end_i + int(round((5.80 / spd_i) * sr))
            sil_r = None
            if 0 <= s0 and s1 <= n_tot and (s1 - s0) >= 64:
                seg_s = mono[s0:s1]
                sil_r = math.sqrt(sum(x * x for x in seg_s) / float(len(seg_s)))
                if sil_r < 0.70 * med_r:
                    score += 4.0
                else:
                    score -= 3.0
            if 0 <= w0 and w1 <= n_tot and (w1 - w0) >= 64:
                seg_w = mono[w0:w1]
                swp_r = math.sqrt(sum(x * x for x in seg_w) / float(len(seg_w)))
                if sil_r is not None and swp_r > 1.25 * max(sil_r, 1e-6):
                    score += 4.0

            cand_info.append({
                "run": r_i,
                "med_hz": med_f,
                "spd": spd_i,
                "score": score,
            })

        # Pairwise Part 1 (1500*s) vs Part 4 (1000*s) 3:2 spacing signature
        for idx_a, info_a in enumerate(cand_info):
            for idx_b, info_b in enumerate(cand_info):
                if idx_a == idx_b:
                    continue
                if info_b["run"][0][0] <= info_a["run"][-1][0]:
                    continue
                dt_sec = float(info_b["run"][0][0] - info_a["run"][-1][0]) / float(sr)
                ratio_ab = info_a["med_hz"] / max(1.0, info_b["med_hz"])
                if (
                    1.40 <= ratio_ab <= 1.60
                    and (6.0 / info_a["spd"]) <= dt_sec <= (11.5 / info_a["spd"])
                ):
                    info_a["score"] += 12.0
                    info_b["score"] -= 12.0

        best_run = max(cand_info, key=lambda item: item["score"])["run"]

        core = best_run[3:-3] if len(best_run) >= 12 else best_run
        freqs_sorted = sorted(item[1] for item in core)
        med_hz = freqs_sorted[len(freqs_sorted) // 2]
        speed_ratio = max(0.45, min(2.30, med_hz / PILOT_HZ))
        speed_offset_pct = (speed_ratio - 1.0) * 100.0

        rms_sorted = sorted(item[2] for item in core)
        ref_rms = rms_sorted[len(rms_sorted) // 2]
        ref_rms_db = 20.0 * math.log10(max(ref_rms, 1e-6))

        n_core = len(freqs_sorted)
        lo_i = min(n_core - 1, max(0, int(0.05 * (n_core - 1))))
        hi_i = min(n_core - 1, max(0, int(0.95 * (n_core - 1))))
        spread_pct = ((freqs_sorted[hi_i] - freqs_sorted[lo_i]) * 0.5 / max(1.0, med_hz)) * 100.0
        var_hz = sum((f - med_hz) ** 2 for f in freqs_sorted) / float(max(1, n_core))
        rms_pct = (math.sqrt(var_hz) / max(1.0, med_hz)) * 100.0
        wow_flutter_pct = max(0.0, round(max(spread_pct, 1.35 * rms_pct) - 0.04, 3))
        tbc_window_frac = round(min(0.24, max(0.11, 0.08 + 0.055 * wow_flutter_pct)), 4)

        pilot_end_idx = best_run[-1][0] + int(0.045 * sr)
        if best_run[0][0] > int(0.06 * sr):
            expected_end_est = best_run[0][0] + int(round((3.50 / speed_ratio) * sr))
            if abs(pilot_end_idx - expected_end_est) <= int(0.18 * sr):
                pilot_end_idx = int(round(0.5 * (pilot_end_idx + expected_end_est)))

        # 2. Silence floor + 50/60/120/180 Hz hum detection
        sil_center = pilot_end_idx + int(round((1.20 / speed_ratio) * sr))
        sil_half = int(round((0.65 / speed_ratio) * sr))
        s_lo = max(0, min(n_tot - 64, sil_center - sil_half))
        s_hi = min(n_tot, max(s_lo + 64, sil_center + sil_half))
        sil_seg = mono[s_lo:s_hi]
        n_sil = max(1, len(sil_seg))
        silence_floor_rms = math.sqrt(sum(x * x for x in sil_seg) / float(n_sil))
        noise_floor_dbfs = max(-90.0, 20.0 * math.log10(max(silence_floor_rms, 3.162e-5)))
        snr_db = max(0.0, round(ref_rms_db - noise_floor_dbfs, 2))
        dcd_squelch_dbfs = round(max(-52.0, min(-24.0, noise_floor_dbfs + 9.0)), 1)

        hum_candidates = (50.0, 60.0, 100.0, 120.0, 150.0, 180.0)
        ref_noise_freqs = (350.0, 520.0, 750.0, 1200.0, 2100.0)
        hum_gps = [(fh, goertzel_power(sil_seg, sr, fh)) for fh in hum_candidates]
        best_hum_hz, best_hum_gp = max(hum_gps, key=lambda item: item[1])
        ref_gps = sorted(goertzel_power(sil_seg, sr, fr) for fr in ref_noise_freqs)
        med_ref_gp = ref_gps[len(ref_gps) // 2]
        hum_amp = 2.0 * math.sqrt(best_hum_gp) / float(n_sil)
        if hum_amp >= 2e-4:
            hum_ratio_db = round(10.0 * math.log10(max(best_hum_gp, 1e-18) / max(med_ref_gp, 1e-18)), 2)
        else:
            hum_ratio_db = -40.0
            best_hum_hz = 0.0
        hpf_cutoff_hz = (
            round(min(200.0, max(90.0, best_hum_hz * 1.35)), 1)
            if (hum_ratio_db >= 8.0 and best_hum_hz >= 45.0)
            else 35.0
        )

        # 3. 100 Hz - 15 kHz Log Sine Sweep Response
        f0_log, f1_log, dur_log = 100.0, 15000.0, 4.00
        ln_ratio = math.log(f1_log / f0_log)
        sweep_start_nom = 2.40
        k_chirp = 2.0 * math.pi * f0_log * dur_log / ln_ratio
        raw_gain_db: Dict[float, float] = {}

        for f_nom in FOUR_PART_SWEEP_FREQS_HZ:
            f_rx = f_nom * speed_ratio
            if f_rx >= 0.46 * float(sr):
                continue
            tau_nom = dur_log * math.log(f_nom / f0_log) / ln_ratio
            c_rx = pilot_end_idx + int(round(((sweep_start_nom + tau_nom) / speed_ratio) * sr))
            w_s = max(256, min(int(0.075 * sr), int(round(sr / math.sqrt(max(40.0, 1.2528 * f_rx))))))
            w_s = w_s - (w_s % 2)
            half_w = w_s // 2
            hann_w = [0.5 * (1.0 - math.cos(2.0 * math.pi * j / max(1, w_s - 1))) for j in range(w_s)]

            # Clean analytical chirp reference for exact chirp-sweep-rate normalization
            ref_win = []
            for j in range(w_s):
                t_nom_j = tau_nom + ((j - half_w) / float(sr)) * speed_ratio
                t_nom_j = max(0.0, min(dur_log, t_nom_j))
                phi_j = k_chirp * (math.exp(ln_ratio * (t_nom_j / dur_log)) - 1.0)
                ref_win.append(0.65 * math.sin(phi_j) * hann_w[j])
            ref_gp = max(1e-12, goertzel_power(ref_win, sr, f_rx))

            shift_half = int(round(0.055 * sr))
            shift_step = max(32, int(round(0.012 * sr)))
            best_gp = 0.0
            measured_win = False
            for off in range(-shift_half, shift_half + 1, shift_step):
                s_start = c_rx + off - half_w
                if s_start < 0 or s_start + w_s > n_tot:
                    continue
                measured_win = True
                seg_w = [mono[s_start + j] * hann_w[j] for j in range(w_s)]
                for mult in (0.98, 1.0, 1.02):
                    fp = f_rx * mult
                    if fp >= 0.48 * float(sr):
                        continue
                    gp = goertzel_power(seg_w, sr, fp)
                    if gp > best_gp:
                        best_gp = gp
            if measured_win:
                raw_gain_db[f_nom] = 10.0 * math.log10(max(best_gp, 1e-18) / ref_gp)

        ref_1k_db = raw_gain_db.get(1000.0, (sorted(raw_gain_db.values())[len(raw_gain_db) // 2] if raw_gain_db else 0.0))
        tone_response_db: Dict[str, float] = {}
        measured_freqs = sorted(raw_gain_db.keys())
        for f_nom in measured_freqs:
            tone_response_db[f"{int(round(f_nom))}"] = round(raw_gain_db[f_nom] - ref_1k_db, 2)

        hi_freqs = [f for f in measured_freqs if f >= 1000.0]
        usable_ceiling_hz = hi_freqs[-1] if hi_freqs else 12000.0
        for idx_h in range(1, len(hi_freqs)):
            f_prev, f_cur = hi_freqs[idx_h - 1], hi_freqs[idx_h]
            db_prev = tone_response_db[f"{int(round(f_prev))}"]
            db_cur = tone_response_db[f"{int(round(f_cur))}"]
            if db_cur < -6.0:
                denom = db_prev - db_cur
                frac = max(0.0, min(1.0, (db_prev - (-6.0)) / denom)) if abs(denom) > 1e-6 else 0.5
                usable_ceiling_hz = f_prev + frac * (f_cur - f_prev)
                break

        lo_freqs = [f for f in measured_freqs if f <= 1000.0]
        low_cutoff_hz = lo_freqs[0] if lo_freqs else 35.0
        for idx_l in range(len(lo_freqs) - 2, -1, -1):
            f_cur, f_next = lo_freqs[idx_l], lo_freqs[idx_l + 1]
            db_cur = tone_response_db[f"{int(round(f_cur))}"]
            db_next = tone_response_db[f"{int(round(f_next))}"]
            if db_cur < -6.0:
                denom = db_next - db_cur
                frac = max(0.0, min(1.0, (db_next - (-6.0)) / denom)) if abs(denom) > 1e-6 else 0.5
                low_cutoff_hz = f_next - frac * (f_next - f_cur)
                break

        # Derive record Pre-Emphasis & playback De-Emphasis curves above noise floor
        pre_emphasis_db: Dict[str, float] = {}
        de_emphasis_db: Dict[str, float] = {}
        for f_nom in measured_freqs:
            resp_v = tone_response_db[f"{int(round(f_nom))}"]
            f_key = f"{int(round(f_nom))}"
            taper = 1.0
            if f_nom > usable_ceiling_hz:
                taper = max(0.0, 1.0 - (f_nom - usable_ceiling_hz) / max(300.0, usable_ceiling_hz * 0.20))

            if f_nom >= 1500.0 and resp_v < -0.8:
                pre_v = min(7.5, -0.45 * resp_v) * taper
            else:
                pre_v = 0.0
            pre_emphasis_db[f_key] = round(pre_v, 2)

            if resp_v < -0.5:
                de_v = min(8.5, -0.55 * resp_v) * taper
            elif resp_v > 0.8:
                de_v = max(-4.0, -0.60 * resp_v)
            else:
                de_v = 0.0
            de_emphasis_db[f_key] = round(de_v, 2)

        # 4. Amplitude Ramp (ALC knee & -3 dBFS clip detection -> 10% backoff)
        ramp_start_nom = 6.60
        step_peaks_db: List[float] = []
        step_rms_vals: List[float] = []
        step_crests: List[float] = []
        for st_i in range(10):
            s0 = pilot_end_idx + int(round(((ramp_start_nom + st_i * 0.30 + 0.06) / speed_ratio) * sr))
            s1 = pilot_end_idx + int(round(((ramp_start_nom + st_i * 0.30 + 0.24) / speed_ratio) * sr))
            s0 = max(0, min(n_tot - 32, s0))
            s1 = min(n_tot, max(s0 + 32, s1))
            seg_st = mono[s0:s1]
            pk = max(abs(x) for x in seg_st)
            rms_st = math.sqrt(sum(x * x for x in seg_st) / float(max(1, len(seg_st))))
            step_peaks_db.append(20.0 * math.log10(max(pk, 1e-6)))
            step_rms_vals.append(rms_st)
            step_crests.append(pk / max(rms_st, 1e-9))

        clean_slopes = sorted(step_rms_vals[k] / (0.10 * float(k + 1)) for k in range(3))
        ref_slope = max(1e-6, clean_slopes[len(clean_slopes) // 2])
        alc_knee_detected = False
        safe_amp = 1.0
        clip_level_dbfs = round(step_peaks_db[-1], 1)

        for st_i in range(10):
            amp_nom = 0.10 * float(st_i + 1)
            nom_peak_db = 20.0 * math.log10(amp_nom)
            over_hot = (step_peaks_db[st_i] >= -3.0) and (step_peaks_db[st_i] > nom_peak_db + 1.5)
            adc_saturated = (step_crests[st_i] < 1.32) or (step_peaks_db[st_i] >= -0.35 and ref_slope > 0.74)
            clipped = over_hot or adc_saturated
            total_ratio = step_rms_vals[st_i] / (amp_nom * ref_slope)
            inc_ratio = (
                (step_rms_vals[st_i] - step_rms_vals[st_i - 1]) / (0.10 * ref_slope)
                if st_i >= 1
                else 1.0
            )
            alc_hit = (st_i >= 2) and (inc_ratio < 0.62 or total_ratio < 0.72)
            if alc_hit or (st_i >= 2 and step_crests[st_i] < 1.32):
                alc_knee_detected = True
            if clipped or alc_hit:
                safe_amp = 0.10 * float(max(1, st_i))
                clip_level_dbfs = round(step_peaks_db[st_i], 1)
                break

        tx_gain = round(max(0.15, min(1.0, safe_amp * 0.90)), 3) if (alc_knee_detected or safe_amp < 1.0) else 1.0

        rec_worn = (
            usable_ceiling_hz < 8500.0
            or wow_flutter_pct >= 0.70
            or snr_db < 28.0
            or abs(speed_offset_pct) >= 3.0
        )
        recommended_encoding_mode = "worn_deck" if rec_worn else "hifi"
        chosen_enc_mode = (
            encoding_target_mode
            if encoding_target_mode in ENCODING_MODE_KEYS
            else recommended_encoding_mode
        )
        rec_buf_ms = round(600.0 + min(1150.0, max(0.0, wow_flutter_pct - 0.15) * 320.0), 0)

        w_sink = (wpctl_levels or {}).get("wpctl_sink_volume")
        w_src = (wpctl_levels or {}).get("wpctl_source_volume")

        return CalibrationProfile(
            deck_id=slugify_deck_id(deck_label),
            deck_label=deck_label,
            tape_type=tt,
            calibrated_at=_utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            expiry_days=max(1, min(3650, int(expiry_days))),
            bypassed=bool(bypassed),
            encoding_target_mode=chosen_enc_mode,
            speed_ratio=round(speed_ratio, 5),
            speed_offset_pct=round(speed_offset_pct, 2),
            wow_flutter_pct=wow_flutter_pct,
            low_cutoff_hz=round(low_cutoff_hz, 1),
            usable_ceiling_hz=round(usable_ceiling_hz, 0),
            noise_floor_dbfs=round(noise_floor_dbfs, 1),
            snr_db=snr_db,
            tone_response_db=tone_response_db,
            recommended_encoding_mode=recommended_encoding_mode,
            recommended_buffer_ms=rec_buf_ms,
            tbc_window_frac=tbc_window_frac,
            silence_floor_rms=round(silence_floor_rms, 6),
            hum_peak_hz=round(best_hum_hz, 1),
            hum_ratio_db=hum_ratio_db,
            hpf_cutoff_hz=hpf_cutoff_hz,
            dcd_squelch_dbfs=dcd_squelch_dbfs,
            pre_emphasis_db=pre_emphasis_db,
            de_emphasis_db=de_emphasis_db,
            tx_gain=tx_gain,
            alc_knee_detected=alc_knee_detected,
            clip_level_dbfs=clip_level_dbfs,
            wpctl_sink_volume=w_sink,
            wpctl_source_volume=w_src,
            sweep_version=2,
        )

    @classmethod
    def analyze_calibration_wav(
        cls,
        wav_path: str,
        tape_type: str = "type_i",
        deck_label: str = "Connected Deck",
        expiry_days: int = 90,
        bypassed: bool = False,
        encoding_target_mode: Optional[str] = None,
        wpctl_levels: Optional[Dict[str, Optional[float]]] = None,
    ) -> CalibrationProfile:
        """
        Analyze a recorded calibration WAV (auto-dispatching 4-part DIY/EQ sweeps
        while remaining 100% backward-compatible with legacy multi-tone sweeps).
        """
        if not os.path.isfile(wav_path):
            raise RuntimeError(f"Calibration WAV not found: {wav_path}")

        tt = tape_type if tape_type in TAPE_TYPES else "type_i"
        cfg = TAPE_TYPES[tt]
        ladder: Tuple[float, ...] = tuple(cfg["ladder_hz"])
        tone_dur = float(cfg["tone_dur_sec"])

        mono, sr = cls._read_mono_pcm16(wav_path)
        n_tot = len(mono)

        # Detect 4-part calibration sweep (steady pilot >= 1.25s anywhere in 0.45x..2.30x)
        wide_run = cls._detect_pilot_run(mono, sr, min_freq_hz=675.0, max_freq_hz=3450.0)
        wide_dur_s = ((wide_run[-1][0] - wide_run[0][0]) / float(sr)) if len(wide_run) >= 2 else 0.0
        if (n_tot / float(sr)) >= 6.3 and wide_dur_s >= 1.25:
            return cls.analyze_4part_calibration_wav(
                wav_path,
                tape_type=tt,
                deck_label=deck_label,
                expiry_days=expiry_days,
                bypassed=bypassed,
                encoding_target_mode=encoding_target_mode,
                wpctl_levels=wpctl_levels,
            )

        # Legacy sweep path: measure ~1500 Hz opening pilot across [1280..1720 Hz] window
        decim = max(1, sr // 16000)
        sub = mono[::decim]
        sr_d = sr // decim
        win_d = max(128, int(round(0.050 * sr_d)))
        hop_d = max(32, int(round(0.012 * sr_d)))
        hann = [0.5 * (1.0 - math.cos(2.0 * math.pi * k / max(1, win_d - 1))) for k in range(win_d)]

        coarse_grid = tuple(1280.0 + 16.0 * k for k in range(28))
        pilot_wins: List[Tuple[int, float, float]] = []
        pos_d = 0
        while pos_d + win_d <= len(sub):
            raw_seg = sub[pos_d : pos_d + win_d]
            rms_sq = sum(x * x for x in raw_seg) / float(win_d)
            if rms_sq > 1.0e-4:
                w_seg = [x * h for x, h in zip(raw_seg, hann)]
                w_tot = sum(x * x for x in w_seg) * len(w_seg) * 0.5 + 1e-12
                pows = [goertzel_power(w_seg, sr_d, f) for f in coarse_grid]
                bi = max(range(len(pows)), key=lambda idx: pows[idx])
                if pows[bi] > 0.38 * w_tot:
                    fc = coarse_grid[bi]
                    pm = math.sqrt(goertzel_power(w_seg, sr_d, fc - 10.0))
                    p0 = math.sqrt(pows[bi])
                    pp = math.sqrt(goertzel_power(w_seg, sr_d, fc + 10.0))
                    den = pm - 2.0 * p0 + pp
                    delta = max(-0.5, min(0.5, 0.5 * (pm - pp) / den)) if abs(den) > 1e-12 else 0.0
                    pilot_wins.append((pos_d * decim, fc + delta * 10.0, math.sqrt(rms_sq)))
            pos_d += hop_d

        if len(pilot_wins) < 4:
            raise RuntimeError("Could not detect 1500 Hz calibration reference pilot in recording.")

        # Extract longest contiguous pilot run
        best_run: List[Tuple[int, float, float]] = []
        cur_run: List[Tuple[int, float, float]] = [pilot_wins[0]]
        max_gap = int(0.08 * sr)
        for item in pilot_wins[1:]:
            if (item[0] - cur_run[-1][0]) <= max_gap:
                cur_run.append(item)
            else:
                if len(cur_run) > len(best_run):
                    best_run = cur_run
                cur_run = [item]
        if len(cur_run) > len(best_run):
            best_run = cur_run

        core = best_run[2:-2] if len(best_run) >= 8 else best_run
        freqs_sorted = sorted(item[1] for item in core)
        med_hz = freqs_sorted[len(freqs_sorted) // 2]
        speed_ratio = max(0.86, min(1.14, med_hz / PILOT_HZ))
        speed_offset_pct = (speed_ratio - 1.0) * 100.0

        rms_sorted = sorted(item[2] for item in core)
        ref_rms = rms_sorted[len(rms_sorted) // 2]
        ref_rms_db = 20.0 * math.log10(max(ref_rms, 1e-6))

        # Calibrated peak wow/flutter jitter estimation from 5th-95th frequency spread
        n_core = len(freqs_sorted)
        lo_i = min(n_core - 1, max(0, int(0.05 * (n_core - 1))))
        hi_i = min(n_core - 1, max(0, int(0.95 * (n_core - 1))))
        spread_pct = ((freqs_sorted[hi_i] - freqs_sorted[lo_i]) * 0.5 / max(1.0, med_hz)) * 100.0
        var_hz = sum((f - med_hz) ** 2 for f in freqs_sorted) / float(max(1, n_core))
        rms_pct = (math.sqrt(var_hz) / max(1.0, med_hz)) * 100.0
        wow_flutter_pct = max(0.0, round(max(spread_pct, 1.35 * rms_pct) - 0.04, 3))

        # Pilot end time (sample index right at end of last steady pilot window)
        pilot_end_idx = best_run[-1][0] + int(0.045 * sr)
        # Fallback cross-check with expected pilot duration from first core window
        expected_end_est = best_run[0][0] + int(round((cls.PILOT_DUR_SEC / speed_ratio) * sr))
        if abs(pilot_end_idx - expected_end_est) <= int(0.12 * sr):
            pilot_end_idx = int(round(0.5 * (pilot_end_idx + expected_end_est)))

        # 2. Raw blank-tape silence window measurement (no gating)
        sil_center = pilot_end_idx + int(round(((cls.GAP_SEC + 0.5 * cls.SILENCE_WIN_SEC) / speed_ratio) * sr))
        sil_half = int(round((0.18 / speed_ratio) * sr))
        s_lo = max(0, min(n_tot - 32, sil_center - sil_half))
        s_hi = min(n_tot, max(s_lo + 32, sil_center + sil_half))
        sil_seg = mono[s_lo:s_hi]
        noise_rms = math.sqrt(sum(x * x for x in sil_seg) / float(max(1, len(sil_seg))))
        noise_floor_dbfs = max(-90.0, 20.0 * math.log10(max(noise_rms, 3.162e-5)))
        snr_db = max(0.0, round(ref_rms_db - noise_floor_dbfs, 2))

        # 3. Stepped multi-tone ladder passband profiling (sub-window max defeats momentary oxide dropouts)
        ladder_start_off = cls.GAP_SEC + cls.SILENCE_WIN_SEC + cls.GAP_SEC
        step_nom = tone_dur + cls.INTER_TONE_GAP_SEC
        tone_raw_amp: Dict[float, float] = {}

        for idx_f, f_nom in enumerate(ladder):
            c_nom = ladder_start_off + idx_f * step_nom + 0.5 * tone_dur
            c_rx = pilot_end_idx + int(round((c_nom / speed_ratio) * sr))
            half_rx = int(round((0.30 * tone_dur / speed_ratio) * sr))
            t_lo = max(0, min(n_tot - 64, c_rx - half_rx))
            t_hi = min(n_tot, max(t_lo + 64, c_rx + half_rx))
            seg_full = mono[t_lo:t_hi]

            # Split active core into up to 3 sub-blocks; take strongest clean sub-block against short dropouts
            sub_len = max(48, len(seg_full) // 3)
            sub_chunks = [
                seg_full[j * sub_len : min(len(seg_full), (j + 1) * sub_len)]
                for j in range(3)
                if j * sub_len + 48 <= len(seg_full)
            ] or [seg_full]

            f_center = f_nom * speed_ratio
            best_amp = 1e-6
            for ch in sub_chunks:
                n_c = len(ch)
                norm_div = float(n_c) * 0.5
                for mult in (0.975, 0.988, 1.0, 1.012, 1.025):
                    f_probe = f_center * mult
                    if f_probe >= 0.47 * sr:
                        continue
                    gp = goertzel_power(ch, sr, f_probe)
                    amp_est = math.sqrt(gp) / max(1.0, norm_div)
                    if amp_est > best_amp:
                        best_amp = amp_est
            tone_raw_amp[f_nom] = best_amp

        ref_tone_amp = max(tone_raw_amp.get(1000.0, 1e-6), 1e-6)
        tone_response_db: Dict[str, float] = {}
        for f_nom in ladder:
            db_rel = 20.0 * math.log10(max(tone_raw_amp[f_nom], 1e-6) / ref_tone_amp)
            tone_response_db[f"{int(round(f_nom))}"] = round(db_rel, 2)

        # 4. Estimate low cutoff & high usable frequency ceiling (-6.0 dB threshold)
        hi_freqs = [f for f in ladder if f >= 1000.0]
        usable_ceiling_hz = hi_freqs[-1] if hi_freqs else 12000.0
        for idx_h in range(1, len(hi_freqs)):
            f_prev, f_cur = hi_freqs[idx_h - 1], hi_freqs[idx_h]
            db_prev = tone_response_db[f"{int(round(f_prev))}"]
            db_cur = tone_response_db[f"{int(round(f_cur))}"]
            if db_cur < -6.0:
                denom = db_prev - db_cur
                frac = max(0.0, min(1.0, (db_prev - (-6.0)) / denom)) if abs(denom) > 1e-6 else 0.5
                usable_ceiling_hz = f_prev + frac * (f_cur - f_prev)
                break

        lo_freqs = [f for f in ladder if f <= 1000.0]
        low_cutoff_hz = lo_freqs[0] if lo_freqs else 35.0
        for idx_l in range(len(lo_freqs) - 2, -1, -1):
            f_cur, f_next = lo_freqs[idx_l], lo_freqs[idx_l + 1]
            db_cur = tone_response_db[f"{int(round(f_cur))}"]
            db_next = tone_response_db[f"{int(round(f_next))}"]
            if db_cur < -6.0:
                denom = db_next - db_cur
                frac = max(0.0, min(1.0, (db_next - (-6.0)) / denom)) if abs(denom) > 1e-6 else 0.5
                low_cutoff_hz = f_next - frac * (f_next - f_cur)
                break

        rec_worn = (
            usable_ceiling_hz < 8500.0
            or wow_flutter_pct >= 0.70
            or snr_db < 28.0
            or abs(speed_offset_pct) >= 3.0
        )
        recommended_encoding_mode = "worn_deck" if rec_worn else "hifi"
        chosen_enc_mode = (
            encoding_target_mode
            if encoding_target_mode in ENCODING_MODE_KEYS
            else recommended_encoding_mode
        )
        rec_buf_ms = round(600.0 + min(1150.0, max(0.0, wow_flutter_pct - 0.15) * 320.0), 0)

        return CalibrationProfile(
            deck_label=deck_label,
            tape_type=tt,
            calibrated_at=_utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            expiry_days=max(1, min(3650, int(expiry_days))),
            bypassed=bool(bypassed),
            encoding_target_mode=chosen_enc_mode,
            speed_ratio=round(speed_ratio, 5),
            speed_offset_pct=round(speed_offset_pct, 2),
            wow_flutter_pct=wow_flutter_pct,
            low_cutoff_hz=round(low_cutoff_hz, 1),
            usable_ceiling_hz=round(usable_ceiling_hz, 0),
            noise_floor_dbfs=round(noise_floor_dbfs, 1),
            snr_db=snr_db,
            tone_response_db=tone_response_db,
            recommended_encoding_mode=recommended_encoding_mode,
            recommended_buffer_ms=rec_buf_ms,
        )

    @classmethod
    def run_simulated_calibration(
        cls,
        sim_profile: str = "sony_tcm37v_worn",
        tape_type: str = "type_i",
        expiry_days: int = 90,
        bypassed: bool = False,
        encoding_target_mode: Optional[str] = None,
    ) -> CalibrationProfile:
        """Synthesize a calibration sweep, pass through `CassetteTapeSimulator`, and analyze."""
        with tempfile.TemporaryDirectory(prefix="nbsc_cal_sim_") as tmp:
            clean_wav = os.path.join(tmp, "cal_sweep_clean.wav")
            sim_wav = os.path.join(tmp, "cal_sweep_sim.wav")
            cls.generate_calibration_sweep_wav(clean_wav, tape_type=tape_type)

            target_wav = clean_wav
            if sim_profile != "clean":
                try:
                    from Reely_Core.NBSC_Plus.nbsc_codec import CassetteTapeSimulator
                    CassetteTapeSimulator.simulate_wav(clean_wav, sim_wav, profile=sim_profile, seed=42)
                    target_wav = sim_wav
                except ImportError:
                    target_wav = clean_wav

            return cls.analyze_calibration_wav(
                target_wav,
                tape_type=tape_type,
                deck_label=f"Virtual Deck ({sim_profile})",
                expiry_days=expiry_days,
                bypassed=bypassed,
                encoding_target_mode=encoding_target_mode,
            )

    @classmethod
    def run_simulated_4part_calibration(
        cls,
        sim_profile: str = "aged_ferric",
        tape_type: str = "type_i",
        deck_label: Optional[str] = None,
        expiry_days: int = 90,
        bypassed: bool = False,
        encoding_target_mode: Optional[str] = None,
        speed_override: Optional[float] = None,
        alc_knee: Optional[float] = None,
        hum_hz: float = 0.0,
        hum_amp: float = 0.0,
        wpctl_levels: Optional[Dict[str, Optional[float]]] = None,
    ) -> CalibrationProfile:
        """Synthesize the 4-part calibration sweep, simulate deck/ALC/hum physics, and analyze."""
        lbl = deck_label or f"Virtual Deck ({sim_profile})"
        with tempfile.TemporaryDirectory(prefix="nbsc_cal4_sim_") as tmp:
            clean_wav = os.path.join(tmp, "cal4_clean.wav")
            sim_wav = os.path.join(tmp, "cal4_sim.wav")
            cls.generate_4part_calibration_wav(clean_wav, tape_type=tape_type)

            target_wav = clean_wav
            if sim_profile != "clean" or speed_override is not None or alc_knee is not None or hum_amp > 0.0:
                try:
                    import numpy as np
                    from Reely_Core.NBSC_Plus.nbsc_codec import CassetteTapeSimulator

                    with wave.open(clean_wav, "rb") as wf:
                        sr = wf.getframerate()
                        raw = wf.readframes(wf.getnframes())
                    arr = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
                    overrides: Dict[str, float] = {}
                    if speed_override is not None:
                        overrides["speed_err"] = float(speed_override) - 1.0
                    out = CassetteTapeSimulator.simulate_array(
                        arr, sr=sr, profile=sim_profile, seed=42, **overrides
                    )
                    if alc_knee is not None and float(alc_knee) > 0.05:
                        k_v = float(alc_knee)
                        out = np.tanh(out / k_v) * k_v
                    if hum_hz > 10.0 and hum_amp > 0.0:
                        t = np.arange(len(out), dtype=np.float64) / float(sr)
                        out = out + float(hum_amp) * np.sin(2.0 * math.pi * float(hum_hz) * t)
                    pcm = np.clip(np.round(out * 32767.0), -32767, 32767).astype("<i2")
                    with wave.open(sim_wav, "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(sr)
                        wf.writeframes(pcm.tobytes())
                    target_wav = sim_wav
                except ImportError:
                    target_wav = clean_wav

            return cls.analyze_4part_calibration_wav(
                target_wav,
                tape_type=tape_type,
                deck_label=lbl,
                expiry_days=expiry_days,
                bypassed=bypassed,
                encoding_target_mode=encoding_target_mode,
                wpctl_levels=wpctl_levels,
            )
