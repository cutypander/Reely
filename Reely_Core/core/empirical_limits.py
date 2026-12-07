"""Empirical cassette boundary loader and tape-tier preset policy engine.

Reads empirically measured sync tearing, horizontal melting, and A/V multiplexing
cliffs from `databank/` (read-only) and derives archival-safe encoding limits per
tape tier without modifying production DSP defaults or databank artifacts.
"""

from dataclasses import dataclass
import json
import os
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

from Reely_Core.core.paths import (
    DATABANK_DIR,
    NBSC_ENCODE_PREFS_FILE,
    nbsc_encode_prefs_path_for,
)

TAPE_TIER_ORDER: Tuple[str, ...] = (
    "type_i",
    "type_ii",
    "type_iv",
    "worn_portable",
)

OPTICAL_TIER_KEY: str = "cd_audio"

ALL_TAPE_TIER_ORDER: Tuple[str, ...] = (
    *TAPE_TIER_ORDER,
    OPTICAL_TIER_KEY,
)

TAPE_TIER_LABELS: Dict[str, str] = {
    "type_i": "Type I Ferric (Normal Bias)",
    "type_ii": "Type II Chrome (CrO2 / High Bias)",
    "type_iv": "Type IV Metal (Max Bandwidth)",
    "worn_portable": "Worn Portable (6.8 kHz Floor)",
    "cd_audio": "CD_AUDIO (44.1 kHz Red Book Optical)",
}

TAPE_TIER_SHORT_LABELS: Dict[str, str] = {
    "type_i": "Type I Ferric",
    "type_ii": "Type II Chrome",
    "type_iv": "Type IV Metal",
    "worn_portable": "Worn Portable",
    "cd_audio": "CD_AUDIO (44.1 kHz)",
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


_CD_AUDIO_TIER_LIMITS = TapeTierLimits(
    tier_key="cd_audio",
    label="CD_AUDIO (44.1 kHz Red Book Optical)",
    short_label="CD_AUDIO (44.1 kHz)",
    databank_profile="redbook_cdda_44k1",
    head_lp_hz=19500.0,
    snr_db=90.0,
    emp_hs_floor=4,
    emp_porch_floor=2,
    emp_vs_floor=48,
    max_fps=30.0,
    max_res_15fps_stereo=(160, 120),
    max_res_15fps_mono=(160, 120),
    max_res_30fps_stereo=(160, 120),
    max_res_30fps_mono=(128, 96),
    max_res_channel_split=(160, 120),
    max_res_slow_scan=(320, 240),
    allow_stereo_video=True,
    min_hs_samples=4,
    default_hs_samples=8,
    min_porch_samples=2,
    default_porch_samples=4,
    min_vs_samples=64,
    max_vbi_kbps=48,
    default_vbi_key="adpcm_8k",
    vbi_max_hz=8000,
    audio_cap_db=-10.0,
    default_encoding_mode="hifi",
)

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
    if "cd_audio" in k or "cd-da" in k or "cdda" in k or "optical" in k:
        return "cd_audio"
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
    tk = normalize_tape_tier(tape_type)
    if tk == OPTICAL_TIER_KEY:
        return _CD_AUDIO_TIER_LIMITS
    limits = load_empirical_limits()
    return limits[tk]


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
        "cd_audio": {
            "tbc_tier": "tier2_frac_phase",
            "pal_chroma_alt": True,
            "vbi_mod_mode": "dqpsk",
            "vbi_kbps": 2.4,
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


# =====================================================================
# FREEFORM BANDWIDTH BOUNDARIES, LIVE PHYSICS POLICY & PREFS MEMORY
# =====================================================================

TAPE_TIER_DEFAULT_BANDWIDTH_HZ: Dict[str, Tuple[float, float]] = {
    "type_i": (35.0, 11600.0),
    "type_ii": (35.0, 14500.0),
    "type_iv": (35.0, 15800.0),
    "worn_portable": (60.0, 6800.0),
    "cd_audio": (20.0, 19500.0),
}


def get_default_bandwidth_hz(tape_type: Optional[str]) -> Tuple[float, float]:
    """Return the safe average `(low_hz, high_hz)` cassette deck boundary for `tape_type`."""
    tier_key = normalize_tape_tier(tape_type)
    return TAPE_TIER_DEFAULT_BANDWIDTH_HZ.get(tier_key, (35.0, 11600.0))


def format_default_bandwidth_label(tape_type: Optional[str]) -> str:
    """Format a concise UI reference string for the selected Tape Type's safe bandwidth."""
    tier = get_tier_limits(tape_type)
    lo_hz, hi_hz = get_default_bandwidth_hz(tier.tier_key)
    return f"Safe Avg ({tier.short_label}): {lo_hz:.0f} Hz – {hi_hz / 1000.0:.1f} kHz (Head LP {tier.head_lp_hz / 1000.0:.1f} kHz)"


def evaluate_bandwidth_warnings(
    bw_low_hz: float,
    bw_high_hz: float,
    tape_type: Optional[str] = None,
) -> List[str]:
    """
    Return non-blocking advisory warnings when `[bw_low_hz, bw_high_hz]` exceeds
    typical cassette deck head response or AC-coupled low-frequency limits.
    Never blocks or locks out the user.
    """
    notes: List[str] = []
    lo = float(bw_low_hz)
    hi = float(bw_high_hz)
    tier = get_tier_limits(tape_type) if tape_type is not None else None
    _def_lo, def_hi = get_default_bandwidth_hz(tier.tier_key if tier else "type_ii")

    if hi > 16000.0:
        notes.append(
            f"High Hz ({hi:.0f} Hz) exceeds typical cassette limits (~16 kHz) — expect HF head roll-off or tape saturation."
        )
    elif tier is not None and hi > max(def_hi, float(tier.head_lp_hz)) + 400.0:
        notes.append(
            f"High Hz ({hi:.0f} Hz) exceeds {tier.short_label} safe average ({def_hi:.0f} Hz) — fine detail may roll off on tape."
        )

    if lo < 28.0:
        notes.append(
            f"Low Hz ({lo:.0f} Hz) is too low for typical AC-coupled tape decks (< 28 Hz) — expect LF head-bump hum or baseline droop."
        )
    elif lo > 110.0:
        notes.append(
            f"Low Hz ({lo:.0f} Hz) cuts into NBSC+ scanline fundamentals (> 110 Hz) — expect horizontal shading or line tilt."
        )
    return notes


def evaluate_freeform_encode_config(
    *,
    width: int,
    height: int,
    target_fps: float,
    channels: int = 1,
    color: bool = True,
    tape_type: Optional[str] = "type_ii",
    audio_mode: str = "vbi_video_first",
    hs_samples: Optional[int] = None,
    porch_samples: Optional[int] = None,
    vbi_audio_key: str = "none",
    audio_cap_db: float = -10.0,
    bw_low_hz: Optional[float] = None,
    bw_high_hz: Optional[float] = None,
    encoding_mode: str = "hifi",
    override_limits: bool = False,
    movie_mode: bool = False,
    movie_detail_ch2: bool = False,
    movie_restore_dar: bool = True,
    movie_cinemascope: bool = False,
    src_dar: Optional[float] = None,
    movie_audio_mode: str = "fdm_4k_guarded",
) -> Dict[str, Any]:
    """
    Evaluate a freeform `[Width x Height] @ [Target FPS] [Channels]` + `[Low Hz – High Hz]`
    configuration, returning both empirical compliance (`allowed`, `violations`, `warnings`)
    and exact live protocol/bandwidth physics (`physics`, `advisory_warnings`).
    """
    from Reely_Core.NBSC_Plus.nbsc_protocol import compute_nbsc_live_physics

    tier = get_tier_limits(tape_type)
    def_lo, def_hi = get_default_bandwidth_hz(tier.tier_key)
    eff_lo = float(def_lo if bw_low_hz is None else bw_low_hz)
    eff_hi = float(def_hi if bw_high_hz is None else bw_high_hz)
    eff_hs = int(tier.default_hs_samples if hs_samples is None else hs_samples)
    is_movie = bool(movie_mode)
    eff_porch = int(tier.default_porch_samples if porch_samples is None else porch_samples)
    if is_movie and porch_samples is None:
        eff_porch = max(5, eff_porch)
    eff_movie_ch2 = bool(is_movie and movie_detail_ch2)
    eff_audio_mode = "vbi_video_first" if is_movie else audio_mode
    eff_vbi_key = "none" if is_movie else vbi_audio_key
    eff_ch_emp = (2 if eff_movie_ch2 else 1) if is_movie else (2 if int(channels) >= 2 else 1)

    physics = compute_nbsc_live_physics(
        int(width),
        int(height),
        float(target_fps),
        channels=int(channels),
        color=bool(color),
        audio_mode=eff_audio_mode,
        vbi_audio_key=eff_vbi_key,
        hs_samples=eff_hs,
        porch_samples=eff_porch,
        vs_samples=192 if float(target_fps) < 10.0 else max(96, tier.min_vs_samples),
        bw_low_hz=eff_lo,
        bw_high_hz=eff_hi,
        encoding_mode=encoding_mode,
        tape_type=tier.tier_key,
        movie_mode=is_movie,
        movie_detail_ch2=eff_movie_ch2,
        movie_restore_dar=bool(movie_restore_dar),
        movie_cinemascope=bool(movie_cinemascope),
        src_dar=src_dar,
        movie_audio_mode=movie_audio_mode,
    )

    # Check empirical tier guardrails against requested geometry & channels
    synthetic_preset = {
        "width": int(width),
        "height": int(height),
        "fps": float(target_fps),
        "channels": eff_ch_emp,
    }
    emp = evaluate_encode_config(
        preset=synthetic_preset,
        tape_type=tier.tier_key,
        audio_mode=eff_audio_mode,
        hs_samples=hs_samples,
        porch_samples=porch_samples,
        vbi_audio_key=eff_vbi_key,
        audio_cap_db=audio_cap_db,
        override_limits=bool(override_limits),
    )

    advisory: List[str] = []
    if physics["dims_snapped"]:
        advisory.append(
            f"Resolution {int(width)}x{int(height)} aligns to {physics['width']}x{physics['height']} for NBSC+ scanline/chroma framing."
        )
    if physics["fps_clamped"]:
        ch_tag = "Stereo" if physics["channels"] == 2 else "Mono"
        advisory.append(
            f"Will clamp to {physics['encoded_fps']:.2f} fps (48 kHz protocol slot ceiling for {physics['width']}x{physics['height']} {ch_tag}; requested {float(target_fps):g} fps)."
        )
    if physics["bw_exceeded"]:
        advisory.append(
            f"Bandwidth exceeded ({physics['req_bw_hz'] / 1000.0:.1f} kHz pixel rate > {eff_hi / 1000.0:.1f} kHz High Hz; clean ceiling ~{physics['bw_sustained_fps']:.2f} fps) — expect soft/smeared detail."
        )
    advisory.extend(evaluate_bandwidth_warnings(eff_lo, eff_hi, tier.tier_key))

    out = dict(emp)
    out["physics"] = physics
    out["advisory_warnings"] = advisory
    out["bw_low_hz"] = physics["bw_low_hz"]
    out["bw_high_hz"] = physics["bw_high_hz"]
    return out


DEFAULT_NBSC_ENCODE_PREFS: Dict[str, Any] = {
    "preset_key": "",
    "width": 80,
    "height": 60,
    "target_fps": 15.0,
    "channels": 1,
    "tape_type": "type_ii",
    "audio_mode": "vbi_video_first",
    "vbi_audio_key": "adpcm_6k",
    "bw_low_hz": 35.0,
    "bw_high_hz": 14500.0,
    "bw_custom": False,
    "hs_samples": 10,
    "porch_samples": 4,
    "audio_cap_db": -12.0,
    "encoding_mode": "hifi",
    "color": True,
    "auto_crop_black_bars": False,
    "auto_rotate_vertical": True,
    "tape_sim_profile": "clean",
    "override_empirical_limits": False,
    "max_duration_sec": 0,
    "movie_mode": False,
    "movie_mode_v2": False,
    "movie_detail_ch2": False,
    "movie_res_mode": "auto",
    "movie_restore_dar": True,
    "movie_audio_mode": "fdm_4k_guarded",
    "movie_v2_transport": "mono_dirty_row",
    "movie_v2_auto_director": False,
}


def default_nbsc_encode_prefs(tape_type: Optional[str] = None) -> Dict[str, Any]:
    """Build clean default NBSC+ GUI preferences (optionally seeded for `tape_type`)."""
    prefs = dict(DEFAULT_NBSC_ENCODE_PREFS)
    tk_key = normalize_tape_tier(tape_type or prefs["tape_type"])
    tier = get_tier_limits(tk_key)
    lo_hz, hi_hz = get_default_bandwidth_hz(tk_key)
    prefs["tape_type"] = tk_key
    prefs["bw_low_hz"] = lo_hz
    prefs["bw_high_hz"] = hi_hz
    prefs["bw_custom"] = False
    prefs["hs_samples"] = int(tier.default_hs_samples)
    prefs["porch_samples"] = int(tier.default_porch_samples)
    prefs["audio_cap_db"] = float(tier.audio_cap_db)
    prefs["vbi_audio_key"] = str(tier.default_vbi_key)
    prefs["encoding_mode"] = str(tier.default_encoding_mode)
    if tier.allow_stereo_video and tk_key in ("type_ii", "type_iv"):
        prefs["width"] = 104
        prefs["height"] = 78
        prefs["channels"] = 2
    else:
        prefs["width"] = 80
        prefs["height"] = 60
        prefs["channels"] = 1
    return prefs


def resolve_nbsc_encode_prefs_path(app_or_path: Any = None) -> str:
    """
    Resolve the JSON file path for persistent NBSC+ GUI preferences.
    Supports explicit file/dir paths, real `CassetteApp` instances, and isolated test stubs.
    """
    if isinstance(app_or_path, str) and app_or_path.strip():
        p = app_or_path.strip()
        if p.lower().endswith(".json"):
            return p
        return os.path.join(p, "nbsc_encode_prefs.json")
    if app_or_path is not None:
        logs_d = getattr(app_or_path, "logs_dir", None)
        if isinstance(logs_d, str) and logs_d:
            return os.path.join(logs_d, "nbsc_encode_prefs.json")
        root_d = getattr(app_or_path, "root_dir", None)
        if isinstance(root_d, str) and root_d:
            return nbsc_encode_prefs_path_for(root_d)
        exp_d = getattr(app_or_path, "export_dir", None)
        if isinstance(exp_d, str) and exp_d:
            return os.path.join(exp_d, ".nbsc_encode_prefs.json")
    return NBSC_ENCODE_PREFS_FILE


def _sanitize_nbsc_prefs(raw: Dict[str, Any], fallback_tape_type: Optional[str] = None) -> Dict[str, Any]:
    tk_raw = raw.get("tape_type", fallback_tape_type or DEFAULT_NBSC_ENCODE_PREFS["tape_type"])
    prefs = default_nbsc_encode_prefs(str(tk_raw))
    try:
        if "preset_key" in raw and isinstance(raw["preset_key"], str):
            prefs["preset_key"] = raw["preset_key"].strip()
        if "width" in raw:
            prefs["width"] = max(32, min(384, int(round(float(raw["width"])))))
        if "height" in raw:
            prefs["height"] = max(24, min(320, int(round(float(raw["height"])))))
        if "target_fps" in raw:
            prefs["target_fps"] = round(max(0.5, min(60.0, float(raw["target_fps"]))), 2)
        if "channels" in raw:
            prefs["channels"] = 2 if int(raw["channels"]) >= 2 else 1
        if "audio_mode" in raw and str(raw["audio_mode"]) in AUDIO_MUX_KEYS:
            prefs["audio_mode"] = str(raw["audio_mode"])
        if "vbi_audio_key" in raw and str(raw["vbi_audio_key"]) in VBI_AUDIO_META:
            prefs["vbi_audio_key"] = str(raw["vbi_audio_key"])
        if "bw_custom" in raw:
            prefs["bw_custom"] = bool(raw["bw_custom"])
        if "bw_low_hz" in raw:
            prefs["bw_low_hz"] = round(max(10.0, min(500.0, float(raw["bw_low_hz"]))), 1)
        if "bw_high_hz" in raw:
            prefs["bw_high_hz"] = round(max(2000.0, min(22000.0, float(raw["bw_high_hz"]))), 1)
        if prefs["bw_high_hz"] <= prefs["bw_low_hz"] + 500.0:
            prefs["bw_high_hz"] = max(2000.0, prefs["bw_low_hz"] + 1000.0)
        if "hs_samples" in raw:
            hs_i = max(4, min(30, int(round(float(raw["hs_samples"])))))
            prefs["hs_samples"] = hs_i if (hs_i % 2 == 0) else min(30, hs_i + 1)
        if "porch_samples" in raw:
            prefs["porch_samples"] = max(2, min(15, int(round(float(raw["porch_samples"])))))
        if "audio_cap_db" in raw:
            prefs["audio_cap_db"] = round(max(-30.0, min(-1.0, float(raw["audio_cap_db"]))), 1)
        if "encoding_mode" in raw and str(raw["encoding_mode"]) in ("hifi", "worn_deck"):
            prefs["encoding_mode"] = str(raw["encoding_mode"])
        if "color" in raw:
            prefs["color"] = bool(raw["color"])
        if "auto_crop_black_bars" in raw:
            prefs["auto_crop_black_bars"] = bool(raw["auto_crop_black_bars"])
        if "auto_rotate_vertical" in raw:
            prefs["auto_rotate_vertical"] = bool(raw["auto_rotate_vertical"])
        if "tape_sim_profile" in raw and isinstance(raw["tape_sim_profile"], str) and raw["tape_sim_profile"].strip():
            prefs["tape_sim_profile"] = raw["tape_sim_profile"].strip()
        if "override_empirical_limits" in raw:
            prefs["override_empirical_limits"] = bool(raw["override_empirical_limits"])
        if "max_duration_sec" in raw and raw["max_duration_sec"] is not None:
            prefs["max_duration_sec"] = max(0, min(7200, int(round(float(raw["max_duration_sec"])))))
        if "movie_mode" in raw:
            prefs["movie_mode"] = bool(raw["movie_mode"])
        if "movie_mode_v2" in raw:
            prefs["movie_mode_v2"] = bool(raw["movie_mode_v2"])
        if "movie_detail_ch2" in raw:
            prefs["movie_detail_ch2"] = bool(raw["movie_detail_ch2"])
        if "movie_res_mode" in raw and isinstance(raw["movie_res_mode"], str):
            mr = raw["movie_res_mode"].strip().lower()
            if mr in ("auto", "160x60_anamorphic", "128x72_16_9", "160x90_16_9", "160x120_4_3", "128x96_4_3", "custom"):
                prefs["movie_res_mode"] = mr
        if "movie_restore_dar" in raw:
            prefs["movie_restore_dar"] = bool(raw["movie_restore_dar"])
        if "movie_audio_mode" in raw and isinstance(raw["movie_audio_mode"], str):
            ma = raw["movie_audio_mode"].strip().lower()
            if ma in ("fdm_4k", "fdm_4k_guarded", "fdm_5k"):
                prefs["movie_audio_mode"] = ma
        if "movie_v2_transport" in raw and isinstance(raw["movie_v2_transport"], str):
            mvt = raw["movie_v2_transport"].strip().lower()
            if mvt in (
                "mono_base",
                "mono_dirty_row",
                "mono_burst_3_1",
                "stereo_pingpong",
                "stereo_split_yc",
                "stereo_parallel_lr",
            ):
                prefs["movie_v2_transport"] = mvt
        if "movie_v2_auto_director" in raw:
            prefs["movie_v2_auto_director"] = bool(raw["movie_v2_auto_director"])
    except Exception:
        return default_nbsc_encode_prefs(fallback_tape_type)
    return prefs


def load_nbsc_encode_prefs(
    app_or_path: Any = None,
    *,
    fallback_tape_type: Optional[str] = None,
) -> Tuple[Dict[str, Any], bool]:
    """
    Load persistent NBSC+ GUI settings from JSON (`pure-stdlib` only).
    Returns `(prefs_dict, loaded_from_disk)`; safely falls back to defaults if
    the config file is missing, empty, or corrupted.
    """
    path = resolve_nbsc_encode_prefs_path(app_or_path)
    if not os.path.isfile(path):
        return default_nbsc_encode_prefs(fallback_tape_type), False
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return default_nbsc_encode_prefs(fallback_tape_type), False
        return _sanitize_nbsc_prefs(data, fallback_tape_type=fallback_tape_type), True
    except Exception:
        return default_nbsc_encode_prefs(fallback_tape_type), False


def save_nbsc_encode_prefs(prefs: Dict[str, Any], app_or_path: Any = None) -> bool:
    """Atomically persist NBSC+ GUI settings to JSON (`pure-stdlib` only)."""
    path = resolve_nbsc_encode_prefs_path(app_or_path)
    clean = _sanitize_nbsc_prefs(prefs if isinstance(prefs, dict) else {})
    parent = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".nbsc_prefs_", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(clean, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp_path, path)
            return True
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
    except Exception:
        return False


def reset_nbsc_encode_prefs(
    app_or_path: Any = None,
    *,
    fallback_tape_type: Optional[str] = None,
) -> Dict[str, Any]:
    """Reset NBSC+ GUI preferences back to clean defaults and persist immediately."""
    defaults = default_nbsc_encode_prefs(fallback_tape_type)
    save_nbsc_encode_prefs(defaults, app_or_path)
    return defaults
