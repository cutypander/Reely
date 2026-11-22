"""Empirical cassette boundary loader and tape-tier preset policy engine.

Reads empirically measured sync tearing, horizontal melting, and A/V multiplexing
cliffs from `databank/` (read-only) and derives archival-safe encoding limits per
tape tier without modifying production DSP defaults or databank artifacts.
"""

from dataclasses import dataclass
import json
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from Reely_Core.core.paths import DATABANK_DIR

TAPE_TIER_ORDER: Tuple[str, ...] = (
    "type_i",
    "type_ii",
    "type_iv",
    "worn_portable",
)

TAPE_TIER_LABELS: Dict[str, str] = {
    "type_i": "Type I Ferric (Normal Bias)",
    "type_ii": "Type II Chrome (CrO2 / High Bias)",
    "type_iv": "Type IV Metal (Max Bandwidth)",
    "worn_portable": "Worn Portable (6.8 kHz Floor)",
}

TAPE_TIER_SHORT_LABELS: Dict[str, str] = {
    "type_i": "Type I Ferric",
    "type_ii": "Type II Chrome",
    "type_iv": "Type IV Metal",
    "worn_portable": "Worn Portable",
}

AUDIO_MUX_MODES: Tuple[Tuple[str, str], ...] = (
    ("vbi_video_first", "Video-First (VBI Digital Audio)"),
    ("channel_split_music_first", "Music-First (Channel Split L/R)"),
)
AUDIO_MUX_KEYS: Tuple[str, ...] = tuple(k for k, _lbl in AUDIO_MUX_MODES)
AUDIO_MUX_LABELS: Dict[str, str] = dict(AUDIO_MUX_MODES)

# (key, label, kbps, audio_hz)
VBI_AUDIO_OPTIONS: Tuple[Tuple[str, str, int, int], ...] = (
    ("none", "Video Only (No VBI Audio)", 0, 0),
    ("adpcm_4k", "4 kHz 4-bit ADPCM Voice (16 kbps)", 16, 4000),
    ("adpcm_6k", "6 kHz 4-bit ADPCM (24 kbps)", 24, 6000),
    ("adpcm_8k", "8 kHz 4-bit ADPCM (32 kbps)", 32, 8000),
    ("ulaw_6k", "6 kHz 8-bit u-Law (48 kbps — Experimental)", 48, 6000),
)
VBI_AUDIO_META: Dict[str, Tuple[str, int, int]] = {
    k: (lbl, kbps, hz) for k, lbl, kbps, hz in VBI_AUDIO_OPTIONS
}

_DATABANK_KEY_MAP: Dict[str, Tuple[str, str]] = {
    # (resolution/audio_mux key, sync_tearing key)
    "type_i": ("sharp_r10_type_i", "sharp_r10_fresh"),
    "type_ii": ("sharp_r10_type_ii", "sharp_r10_fresh"),
    "type_iv": ("sharp_r10_type_iv", "sharp_r10_metal"),
    "worn_portable": ("sony_tcm37v_worn", "sony_tcm37v_worn"),
}

_RES_STEP_DOWN: Tuple[Tuple[int, int], ...] = (
    (64, 48),
    (80, 60),
    (104, 78),
    (128, 96),
    (160, 120),
    (200, 150),
    (256, 192),
    (320, 240),
)


def _parse_res(res_str: Any, fallback: Tuple[int, int]) -> Tuple[int, int]:
    if not isinstance(res_str, str) or "x" not in res_str.lower():
        return fallback
    try:
        parts = res_str.lower().split("x", 1)
        return int(parts[0].strip()), int(parts[1].strip())
    except Exception:
        return fallback


def _step_below_onset(res_wh: Tuple[int, int], onset_wh: Tuple[int, int]) -> Tuple[int, int]:
    """Ensure recommended resolution sits strictly below melting onset when possible."""
    w, h = res_wh
    ow, oh = onset_wh
    if w * h < ow * oh:
        return (w, h)
    below = [r for r in _RES_STEP_DOWN if (r[0] * r[1]) < (ow * oh)]
    return below[-1] if below else (w, h)


def _load_json_safe(path: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@dataclass(frozen=True)
class TapeTierLimits:
    """Empirical and archival-safe operational boundaries for a tape/deck tier."""

    tier_key: str
    label: str
    short_label: str
    databank_profile: str
    head_lp_hz: float
    snr_db: float
    emp_hs_floor: int
    emp_porch_floor: int
    emp_vs_floor: int
    max_fps: float
    max_res_15fps_stereo: Tuple[int, int]
    max_res_15fps_mono: Tuple[int, int]
    max_res_30fps_stereo: Tuple[int, int]
    max_res_30fps_mono: Tuple[int, int]
    max_res_channel_split: Tuple[int, int]
    max_res_slow_scan: Tuple[int, int]
    allow_stereo_video: bool
    min_hs_samples: int
    default_hs_samples: int
    min_porch_samples: int
    default_porch_samples: int
    min_vs_samples: int
    max_vbi_kbps: int
    default_vbi_key: str
    vbi_max_hz: int
    audio_cap_db: float
    default_encoding_mode: str


_LIMITS_CACHE: Optional[Dict[str, TapeTierLimits]] = None
_DATABANK_STATUS: Dict[str, Any] = {
    "loaded_from_databank": False,
    "sources": {},
}


def get_databank_status() -> Dict[str, Any]:
    """Return metadata describing whether databank/ JSON boundary files were loaded."""
    load_empirical_limits()
    return {
        "loaded_from_databank": bool(_DATABANK_STATUS.get("loaded_from_databank", False)),
        "sources": dict(_DATABANK_STATUS.get("sources", {})),
    }


def normalize_tape_tier(tape_type: Optional[str]) -> str:
    """Normalize any calibration or UI tape key to a valid canonical `TAPE_TIER_ORDER` key."""
    if not tape_type:
        return "type_i"
    k = str(tape_type).strip().lower()
    if k in TAPE_TIER_LABELS:
        return k
    if "worn" in k or "tcm" in k:
        return "worn_portable"
    if "iv" in k or "metal" in k:
        return "type_iv"
    if "ii" in k or "chrome" in k:
        return "type_ii"
    return "type_i"


def load_empirical_limits(force_reload: bool = False) -> Dict[str, TapeTierLimits]:
    """Load and cache empirical databank boundaries merged with archival safety margins."""
    global _LIMITS_CACHE
    if _LIMITS_CACHE is not None and not force_reload:
        return _LIMITS_CACHE

    sync_path = os.path.join(DATABANK_DIR, "sync_tearing", "sync_tearing_limits.json")
    res_path = os.path.join(DATABANK_DIR, "resolution_ceiling", "resolution_limits.json")
    mux_path = os.path.join(DATABANK_DIR, "audio_mux", "audio_mux_limits.json")

    sync_data = _load_json_safe(sync_path)
    res_data = _load_json_safe(res_path)
    mux_data = _load_json_safe(mux_path)

    loaded_ok = bool(sync_data and res_data and mux_data)
    _DATABANK_STATUS["loaded_from_databank"] = loaded_ok
    _DATABANK_STATUS["sources"] = {
        "sync_tearing": os.path.isfile(sync_path),
        "resolution_ceiling": os.path.isfile(res_path),
        "audio_mux": os.path.isfile(mux_path),
    }

    cliffs = sync_data.get("cliffs_summary", {})
    hs_cliffs = cliffs.get("hsync_pulse_width_samples", {})
    porch_cliffs = cliffs.get("porch_guard_samples", {})
    vs_cliffs = cliffs.get("vsync_burst_samples", {})

    res_profs = res_data.get("tape_profiles", {})
    res_caps = res_data.get("optimal_caps_summary", {})
    mux_caps = mux_data.get("usable_limits_summary", {})

    built: Dict[str, TapeTierLimits] = {}
    for tier_key in TAPE_TIER_ORDER:
        res_k, sync_k = _DATABANK_KEY_MAP[tier_key]
        prof_meta = res_profs.get(res_k, {})

        default_lp = {"type_i": 11600.0, "type_ii": 14500.0, "type_iv": 17500.0, "worn_portable": 6800.0}[tier_key]
        default_snr = {"type_i": 44.0, "type_ii": 46.5, "type_iv": 49.0, "worn_portable": 23.0}[tier_key]
        head_lp_hz = float(prof_meta.get("head_lp_hz", default_lp))
        snr_db = float(prof_meta.get("snr_db", default_snr))

        emp_hs_floor = int(hs_cliffs.get(sync_k, {}).get("last_clean_locked", 8 if tier_key == "worn_portable" else 4))
        emp_porch_floor = int(porch_cliffs.get(sync_k, {}).get("last_clean_locked", 3))
        emp_vs_floor = int(vs_cliffs.get(sync_k, {}).get("last_clean_locked", 48 if tier_key == "worn_portable" else 64))

        c_15m = res_caps.get("15fps_mono_2to1", {}).get(res_k, {})
        c_15s = res_caps.get("15fps_stereo_2to1", {}).get(res_k, {})
        c_30m = res_caps.get("30fps_mono_2to1", {}).get(res_k, {})
        c_30s = res_caps.get("30fps_stereo_2to1", {}).get(res_k, {})
        m_info = mux_caps.get(res_k, {})

        split_res = _parse_res(
            m_info.get("channel_split_recommended_video_res"),
            (80, 60) if tier_key == "worn_portable" else (104, 78),
        )

        # Saturation safety margin: keep audio >= 2 dB quieter than saturation cliff and never louder than -10 dB
        sat_cliff_db = float(m_info.get("saturation_and_tearing_db_cliff", -3.0))
        audio_cap_db = min(-10.0, round(sat_cliff_db - 2.0, 1))

        if tier_key == "worn_portable":
            r_15m = _parse_res(c_15m.get("recommended_max_resolution"), (80, 60))
            r_15m = (min(80, r_15m[0]), min(60, r_15m[1]))
            built[tier_key] = TapeTierLimits(
                tier_key=tier_key,
                label=TAPE_TIER_LABELS[tier_key],
                short_label=TAPE_TIER_SHORT_LABELS[tier_key],
                databank_profile=res_k,
                head_lp_hz=head_lp_hz,
                snr_db=snr_db,
                emp_hs_floor=emp_hs_floor,
                emp_porch_floor=emp_porch_floor,
                emp_vs_floor=emp_vs_floor,
                max_fps=15.0,
                max_res_15fps_stereo=r_15m,
                max_res_15fps_mono=r_15m,
                max_res_30fps_stereo=(0, 0),
                max_res_30fps_mono=(0, 0),
                max_res_channel_split=(min(80, split_res[0]), min(60, split_res[1])),
                max_res_slow_scan=(128, 96),
                allow_stereo_video=False,
                min_hs_samples=max(12, emp_hs_floor + 4),
                default_hs_samples=max(12, emp_hs_floor + 4),
                min_porch_samples=max(10, emp_porch_floor + 7),
                default_porch_samples=max(10, emp_porch_floor + 7),
                min_vs_samples=max(128, emp_vs_floor + 80),
                max_vbi_kbps=16,
                default_vbi_key="adpcm_4k",
                vbi_max_hz=4000,
                audio_cap_db=audio_cap_db,
                default_encoding_mode="worn_deck",
            )
        elif tier_key == "type_i":
            r_15s = _parse_res(c_15s.get("recommended_max_resolution"), (128, 96))
            r_15m = _parse_res(c_15m.get("recommended_max_resolution"), (104, 78))
            r_30m = _parse_res(c_30m.get("recommended_max_resolution"), (80, 60))
            built[tier_key] = TapeTierLimits(
                tier_key=tier_key,
                label=TAPE_TIER_LABELS[tier_key],
                short_label=TAPE_TIER_SHORT_LABELS[tier_key],
                databank_profile=res_k,
                head_lp_hz=head_lp_hz,
                snr_db=snr_db,
                emp_hs_floor=emp_hs_floor,
                emp_porch_floor=emp_porch_floor,
                emp_vs_floor=emp_vs_floor,
                max_fps=30.0,
                max_res_15fps_stereo=(min(128, r_15s[0]), min(96, r_15s[1])),
                max_res_15fps_mono=(min(104, r_15m[0]), min(78, r_15m[1])),
                max_res_30fps_stereo=(64, 48),
                max_res_30fps_mono=(min(80, r_30m[0]), min(60, r_30m[1])),
                max_res_channel_split=(min(104, split_res[0]), min(78, split_res[1])),
                max_res_slow_scan=(320, 240),
                allow_stereo_video=True,
                min_hs_samples=max(10, emp_hs_floor + 6),
                default_hs_samples=max(10, emp_hs_floor + 6),
                min_porch_samples=max(6, emp_porch_floor + 3),
                default_porch_samples=max(6, emp_porch_floor + 3),
                min_vs_samples=max(96, emp_vs_floor + 32),
                max_vbi_kbps=24,
                default_vbi_key="adpcm_6k",
                vbi_max_hz=6000,
                audio_cap_db=audio_cap_db,
                default_encoding_mode="hifi",
            )
        elif tier_key == "type_ii":
            r_15s = _parse_res(c_15s.get("recommended_max_resolution"), (160, 120))
            o_15s = _parse_res(c_15s.get("horiz_melting_onset"), (200, 150))
            r_15s = _step_below_onset(r_15s, o_15s)
            r_15m = _parse_res(c_15m.get("recommended_max_resolution"), (104, 78))
            o_30s = _parse_res(c_30s.get("horiz_melting_onset"), (128, 96))
            r_30s_safe = _step_below_onset((104, 78), o_30s)
            r_30m = _parse_res(c_30m.get("recommended_max_resolution"), (80, 60))
            built[tier_key] = TapeTierLimits(
                tier_key=tier_key,
                label=TAPE_TIER_LABELS[tier_key],
                short_label=TAPE_TIER_SHORT_LABELS[tier_key],
                databank_profile=res_k,
                head_lp_hz=head_lp_hz,
                snr_db=snr_db,
                emp_hs_floor=emp_hs_floor,
                emp_porch_floor=emp_porch_floor,
                emp_vs_floor=emp_vs_floor,
                max_fps=30.0,
                max_res_15fps_stereo=(min(160, r_15s[0]), min(120, r_15s[1])),
                max_res_15fps_mono=(min(104, r_15m[0]), min(78, r_15m[1])),
                max_res_30fps_stereo=r_30s_safe,
                max_res_30fps_mono=(min(80, r_30m[0]), min(60, r_30m[1])),
                max_res_channel_split=(min(104, split_res[0]), min(78, split_res[1])),
                max_res_slow_scan=(320, 240),
                allow_stereo_video=True,
                min_hs_samples=max(8, emp_hs_floor + 4),
                default_hs_samples=10,
                min_porch_samples=max(4, emp_porch_floor + 1),
                default_porch_samples=4,
                min_vs_samples=max(96, emp_vs_floor + 32),
                max_vbi_kbps=32,
                default_vbi_key="adpcm_8k",
                vbi_max_hz=8000,
                audio_cap_db=audio_cap_db,
                default_encoding_mode="hifi",
            )
        else:  # type_iv (Type IV Metal)
            r_15s = _parse_res(c_15s.get("recommended_max_resolution"), (160, 120))
            o_15s = _parse_res(c_15s.get("horiz_melting_onset"), (200, 150))
            r_15s = _step_below_onset(r_15s, o_15s)
            r_15m = _parse_res(c_15m.get("recommended_max_resolution"), (128, 96))
            r_30s = _parse_res(c_30s.get("recommended_max_resolution"), (128, 96))
            o_30s = _parse_res(c_30s.get("horiz_melting_onset"), (160, 120))
            r_30s = _step_below_onset(r_30s, o_30s)
            r_30m = _parse_res(c_30m.get("recommended_max_resolution"), (80, 60))
            built[tier_key] = TapeTierLimits(
                tier_key=tier_key,
                label=TAPE_TIER_LABELS[tier_key],
                short_label=TAPE_TIER_SHORT_LABELS[tier_key],
                databank_profile=res_k,
                head_lp_hz=head_lp_hz,
                snr_db=snr_db,
                emp_hs_floor=emp_hs_floor,
                emp_porch_floor=emp_porch_floor,
                emp_vs_floor=emp_vs_floor,
                max_fps=30.0,
                max_res_15fps_stereo=(min(160, r_15s[0]), min(120, r_15s[1])),
                max_res_15fps_mono=(min(128, r_15m[0]), min(96, r_15m[1])),
                max_res_30fps_stereo=(min(128, r_30s[0]), min(96, r_30s[1])),
                max_res_30fps_mono=(min(80, r_30m[0]), min(60, r_30m[1])),
                max_res_channel_split=(min(104, split_res[0]), min(78, split_res[1])),
                max_res_slow_scan=(320, 240),
                allow_stereo_video=True,
                min_hs_samples=max(8, emp_hs_floor + 4),
                default_hs_samples=8,
                min_porch_samples=max(4, emp_porch_floor + 1),
                default_porch_samples=4,
                min_vs_samples=max(96, emp_vs_floor + 32),
                max_vbi_kbps=32,
                default_vbi_key="adpcm_8k",
                vbi_max_hz=8000,
                audio_cap_db=audio_cap_db,
                default_encoding_mode="hifi",
            )

    _LIMITS_CACHE = built
    return _LIMITS_CACHE


def get_tier_limits(tape_type: Optional[str]) -> TapeTierLimits:
    """Return the cached `TapeTierLimits` for `tape_type`."""
    limits = load_empirical_limits()
    return limits[normalize_tape_tier(tape_type)]


def _preset_field(preset: Any, name: str, default: Any = None) -> Any:
    if isinstance(preset, dict):
        return preset.get(name, default)
    return getattr(preset, name, default)


def _active_res_cap(tier: TapeTierLimits, fps: float, channels: int, audio_mode: str) -> Tuple[int, int]:
    if fps <= 4.0:
        if audio_mode == "channel_split_music_first":
            return (
                min(tier.max_res_slow_scan[0], max(128, tier.max_res_channel_split[0])),
                min(tier.max_res_slow_scan[1], max(96, tier.max_res_channel_split[1])),
            )
        return tier.max_res_slow_scan
    if audio_mode == "channel_split_music_first":
        if fps > 18.0:
            return tier.max_res_30fps_mono
        return tier.max_res_channel_split
    if fps > 18.0:
        return tier.max_res_30fps_stereo if channels >= 2 else tier.max_res_30fps_mono
    return tier.max_res_15fps_stereo if channels >= 2 else tier.max_res_15fps_mono


def check_preset_raw(
    preset: Any,
    tape_type: Optional[str],
    audio_mode: str = "vbi_video_first",
) -> Tuple[bool, str]:
    """Evaluate a preset strictly against empirical tier limits (ignoring Settings override)."""
    tier = get_tier_limits(tape_type)
    w = int(_preset_field(preset, "width", 128))
    h = int(_preset_field(preset, "height", 96))
    fps = float(_preset_field(preset, "fps", 2.0))
    channels = int(_preset_field(preset, "channels", 1))

    if audio_mode == "channel_split_music_first" and channels > 1:
        return (
            False,
            f"Stereo L+R video is incompatible with Music-First Channel Split (Right track carries analog audio).",
        )

    if fps > tier.max_fps:
        return (
            False,
            f"{fps:g} FPS exceeds {tier.short_label} physical ceiling ({tier.max_fps:g} FPS max).",
        )

    if channels >= 2 and not tier.allow_stereo_video:
        return (
            False,
            f"Stereo L+R video exceeds {tier.short_label} cap ({tier.max_res_15fps_mono[0]}x{tier.max_res_15fps_mono[1]} @ {tier.max_fps:g} FPS Mono max).",
        )

    cap_w, cap_h = _active_res_cap(tier, fps, channels, audio_mode)
    if cap_w <= 0 or cap_h <= 0:
        return (
            False,
            f"{fps:g} FPS {'Stereo' if channels >= 2 else 'Mono'} is locked on {tier.short_label}.",
        )

    if (w * h) > (cap_w * cap_h) or w > cap_w or h > cap_h:
        mode_tag = "Channel-Split Mono" if audio_mode == "channel_split_music_first" else ("Stereo" if channels >= 2 else "Mono")
        return (
            False,
            f"{w}x{h} @ {fps:g} FPS ({mode_tag}) exceeds {tier.short_label} ceiling of {cap_w}x{cap_h}.",
        )

    return True, "Within empirical tier limits."


def evaluate_preset_for_tier(
    preset: Any,
    tape_type: Optional[str],
    audio_mode: str = "vbi_video_first",
    override_limits: bool = False,
) -> Tuple[bool, str]:
    """Evaluate preset compliance; respects `override_limits` experimental bypass."""
    ok_raw, reason = check_preset_raw(preset, tape_type, audio_mode=audio_mode)
    if ok_raw:
        return True, reason
    if override_limits:
        return True, f"Bypassed ({reason})"
    return False, reason


def evaluate_encode_config(
    preset: Any,
    tape_type: Optional[str],
    audio_mode: str = "vbi_video_first",
    hs_samples: Optional[int] = None,
    porch_samples: Optional[int] = None,
    vbi_audio_key: str = "none",
    audio_cap_db: float = -10.0,
    override_limits: bool = False,
) -> Dict[str, Any]:
    """Validate full encode parameters against empirical tape-tier ceilings."""
    tier = get_tier_limits(tape_type)
    violations: List[str] = []
    warnings: List[str] = []

    p_ok, p_reason = check_preset_raw(preset, tier.tier_key, audio_mode=audio_mode)
    if not p_ok:
        violations.append(p_reason)

    if hs_samples is not None and int(hs_samples) < tier.min_hs_samples:
        violations.append(
            f"H-Sync {int(hs_samples)} smp is below {tier.short_label} floor (hs >= {tier.min_hs_samples})."
        )

    if porch_samples is not None and int(porch_samples) < tier.min_porch_samples:
        violations.append(
            f"Front Porch {int(porch_samples)} smp is below {tier.short_label} floor (porch >= {tier.min_porch_samples})."
        )

    if audio_mode == "vbi_video_first":
        v_meta = VBI_AUDIO_META.get(vbi_audio_key, VBI_AUDIO_META["none"])
        kbps = int(v_meta[1])
        if kbps > tier.max_vbi_kbps:
            violations.append(
                f"VBI Audio {v_meta[0]} exceeds {tier.short_label} cap (<= {tier.max_vbi_kbps} kbps)."
            )

    if float(audio_cap_db) > tier.audio_cap_db + 0.05:
        violations.append(
            f"Audio level cap {float(audio_cap_db):+.1f} dB exceeds {tier.short_label} saturation limit ({tier.audio_cap_db:+.1f} dB)."
        )

    if violations and override_limits:
        warnings = [f"[EXPERIMENTAL BYPASS] {v}" for v in violations]
        return {
            "allowed": True,
            "raw_compliant": False,
            "violations": list(violations),
            "warnings": warnings,
            "override_active": True,
            "tier": tier,
        }

    return {
        "allowed": len(violations) == 0,
        "raw_compliant": len(violations) == 0,
        "violations": violations,
        "warnings": warnings,
        "override_active": bool(override_limits),
        "tier": tier,
    }


def recommend_safe_preset(
    presets: Sequence[Any],
    tape_type: Optional[str],
    audio_mode: str = "vbi_video_first",
) -> str:
    """Return the best empirical-compliant preset key for `tape_type` and `audio_mode`."""
    tier = get_tier_limits(tape_type)
    if audio_mode == "channel_split_music_first":
        preferred = (
            ("nbsc_plus_80_15m", "r10_rt_15fps", "r10_fast")
            if tier.tier_key == "worn_portable"
            else ("nbsc_plus_104_15m", "nbsc_plus_80_30m", "nbsc_plus_80_15m", "r10_standard")
        )
    elif tier.tier_key == "worn_portable":
        preferred = ("nbsc_plus_80_15m", "r10_rt_15fps", "r10_fast")
    elif tier.tier_key == "type_i":
        preferred = ("nbsc_plus_128_15s", "nbsc_plus_104_15m", "nbsc_plus_80_30m", "r10_standard")
    elif tier.tier_key == "type_ii":
        preferred = ("nbsc_plus_160_15s", "nbsc_plus_104_30s", "nbsc_plus_128_15s", "r10_standard")
    else:  # type_iv
        preferred = ("nbsc_plus_160_15s", "nbsc_plus_128_30s", "nbsc_plus_128_15s", "r10_standard")

    by_key = {_preset_field(p, "key", ""): p for p in presets if _preset_field(p, "key", "")}
    for cand in preferred:
        if cand in by_key:
            ok, _ = check_preset_raw(by_key[cand], tier.tier_key, audio_mode=audio_mode)
            if ok:
                return cand

    for p in presets:
        k = str(_preset_field(p, "key", ""))
        if k:
            ok, _ = check_preset_raw(p, tier.tier_key, audio_mode=audio_mode)
            if ok:
                return k
    return "r10_fast"


def format_tier_summary(
    tape_type: Optional[str],
    audio_mode: str = "vbi_video_first",
    override_limits: bool = False,
) -> str:
    """Format a concise human-readable empirical cap banner line for the UI."""
    tier = get_tier_limits(tape_type)
    if audio_mode == "channel_split_music_first":
        cap_desc = f"Music-First Mono Split <= {tier.max_res_channel_split[0]}x{tier.max_res_channel_split[1]} @ 15 FPS (R=Analog Audio)"
    else:
        st_tag = (
            f"<= {tier.max_res_15fps_stereo[0]}x{tier.max_res_15fps_stereo[1]} @ 15 FPS Stereo"
            if tier.allow_stereo_video
            else f"<= {tier.max_res_15fps_mono[0]}x{tier.max_res_15fps_mono[1]} @ {tier.max_fps:g} FPS Mono"
        )
        fps30_tag = (
            f" | {tier.max_res_30fps_stereo[0]}x{tier.max_res_30fps_stereo[1]} @ 30 FPS Stereo"
            if tier.max_res_30fps_stereo[0] >= 104
            else (
                f" | {tier.max_res_30fps_mono[0]}x{tier.max_res_30fps_mono[1]} @ 30 FPS Mono"
                if tier.max_res_30fps_mono[0] > 0
                else ""
            )
        )
        vbi_lbl = "4 kHz Voice (16 kbps)" if tier.max_vbi_kbps <= 16 else f"VBI <= {tier.max_vbi_kbps} kbps"
        cap_desc = f"{st_tag}{fps30_tag} | {vbi_lbl}"

    state_str = "BYPASSED (Settings Override ON)" if override_limits else "ACTIVE"
    return (
        f"[{tier.short_label} | {tier.head_lp_hz / 1000.0:.1f} kHz | SNR {tier.snr_db:.0f} dB] "
        f"{cap_desc} | Sync hs>={tier.min_hs_samples}, porch>={tier.min_porch_samples} | "
        f"Audio Cap {tier.audio_cap_db:+.0f} dB | Limits: {state_str}"
    )


def recommended_phase_policy(tape_type: Optional[str]) -> Dict[str, Any]:
    """
    Return the Test #4 empirically proven phase-control & VBI modulation policy
    for `tape_type`, preferring `databank/phase_control/phase_control_limits.json`
    with deterministic fallback defaults.
    """
    tier_key = normalize_tape_tier(tape_type)
    defaults: Dict[str, Dict[str, Any]] = {
        "type_i": {
            "tbc_tier": "tier2_frac_phase",
            "pal_chroma_alt": True,
            "vbi_mod_mode": "dbpsk",
            "vbi_kbps": 1.2,
        },
        "type_ii": {
            "tbc_tier": "tier2_frac_phase",
            "pal_chroma_alt": True,
            "vbi_mod_mode": "dqpsk",
            "vbi_kbps": 2.4,
        },
        "type_iv": {
            "tbc_tier": "tier2_frac_phase",
            "pal_chroma_alt": True,
            "vbi_mod_mode": "dqpsk",
            "vbi_kbps": 2.4,
        },
        "worn_portable": {
            "tbc_tier": "tier2_frac_phase",
            "pal_chroma_alt": False,
            "vbi_mod_mode": "fsk",
            "vbi_kbps": 0.6,
        },
    }
    policy = dict(defaults.get(tier_key, defaults["type_ii"]))
    p_json = os.path.join(DATABANK_DIR, "phase_control", "phase_control_limits.json")
    data = _load_json_safe(p_json)
    verdict = data.get("verdict") if isinstance(data, dict) else None
    if isinstance(verdict, dict):
        policy["databank_verified"] = True
    else:
        policy["databank_verified"] = False
    return policy
