"""
NBSC+ Vault Suffix Tagging, Parsing & Standard-WAV Export Helpers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Vault files saved inside Reely workspace folders use an intentional non-`.wav`
trailing suffix so OS media players and desktop indexers ignore raw FSK/MAC
cassette signals:

    <name>.wav.NBSC_plus.<tape_tier>.<fps>fps.<channels>.<audio_mode>
    Example: clip.wav.NBSC_plus.t4.15fps.stereo.vbi

When exporting for external tools or deck playback apps via the Export File
sub-section, the internal suffix flips into a standard playable `.wav`:

    clip_[NBSC+_t4_15fps_stereo_vbi].wav
"""

from dataclasses import dataclass
import os
import re
import shutil
from typing import Any, Dict, List, Optional, Tuple

VAULT_MARKER = ".wav.NBSC_plus"
_VAULT_MARKER_LOWER = VAULT_MARKER.lower()

_TIER_TO_CODE: Dict[str, str] = {
    "type_i": "t1",
    "type_ii": "t2",
    "type_iv": "t4",
    "worn_portable": "worn",
    "cd_audio": "cd",
    "cd": "cd",
    "cdda": "cd",
}

_CODE_TO_TIER: Dict[str, Optional[str]] = {
    "t1": "type_i",
    "type_i": "type_i",
    "type1": "type_i",
    "ferric": "type_i",
    "t2": "type_ii",
    "type_ii": "type_ii",
    "type2": "type_ii",
    "chrome": "type_ii",
    "t4": "type_iv",
    "type_iv": "type_iv",
    "type4": "type_iv",
    "metal": "type_iv",
    "worn": "worn_portable",
    "worn_portable": "worn_portable",
    "cd": "cd_audio",
    "cd_audio": "cd_audio",
    "cdda": "cd_audio",
    "cd44": "cd_audio",
    "hifi": None,
}

_TIER_BADGES: Dict[str, str] = {
    "t1": "T1 Ferric",
    "t2": "T2 Chrome",
    "t4": "T4 Metal",
    "worn": "Worn Portable",
    "cd": "CD Audio 44.1k",
    "hifi": "HiFi",
}

_BOOST_METHOD_TO_CODE: Dict[str, str] = {
    "auto": "auto",
    "mono_auto": "auto",
    "stereo_auto": "auto",
    "dirtyrow": "dirtyrow",
    "dirty_row": "dirtyrow",
    "mono_dirty_row": "dirtyrow",
    "burst31": "burst31",
    "burst_3_1": "burst31",
    "mono_burst_3_1": "burst31",
    "pingpong": "pingpong",
    "stereo_pingpong": "pingpong",
    "splityc": "splityc",
    "split_yc": "splityc",
    "stereo_split_yc": "splityc",
    "parallel": "parallel",
    "parallel_lr": "parallel",
    "stereo_parallel_lr": "parallel",
}

_BOOST_METHOD_BADGES: Dict[str, str] = {
    "auto": "Auto-Director",
    "dirtyrow": "Dirty-Row",
    "burst31": "3:1 Burst",
    "pingpong": "Ping-Pong",
    "splityc": "Split Y/C",
    "parallel": "Parallel L/R",
}

_AUDIO_TO_CODE: Dict[str, str] = {
    "vbi_video_first": "vbi",
    "vbi": "vbi",
    "channel_split_music_first": "split",
    "split": "split",
}

_CODE_TO_AUDIO: Dict[str, str] = {
    "vbi": "vbi_video_first",
    "vbi_video_first": "vbi_video_first",
    "split": "channel_split_music_first",
    "channel_split_music_first": "channel_split_music_first",
}

_AUDIO_BADGES: Dict[str, str] = {
    "vbi": "VBI",
    "split": "Split",
}

_FPS_RE = re.compile(r"^(\d+(?:\.\d+)?)fps$", re.IGNORECASE)
_VFR_FPS_RE = re.compile(r"^vfr(\d+(?:\.\d+)?)fps$", re.IGNORECASE)
_BASE_FPS_RE = re.compile(r"^base(\d+(?:\.\d+)?)fps$", re.IGNORECASE)
_FPS_DEC_PREFIX_RE = re.compile(r"^(?:vfr|base)?\d+$", re.IGNORECASE)
_FPS_DEC_SUFFIX_RE = re.compile(r"^\d+fps$", re.IGNORECASE)


def _split_vault_tokens(raw_tail: str) -> List[str]:
    """Split vault suffix tokens on `.`, keeping fractional FPS like `3.64fps` or `vfr25.4fps` intact."""
    parts = [t for t in raw_tail.lstrip(".").split(".") if t]
    tokens: List[str] = []
    i = 0
    while i < len(parts):
        part = parts[i]
        if _FPS_DEC_PREFIX_RE.match(part) and i + 1 < len(parts) and _FPS_DEC_SUFFIX_RE.match(parts[i + 1]):
            tokens.append(f"{part}.{parts[i + 1]}")
            i += 2
        else:
            tokens.append(part)
            i += 1
    return tokens


@dataclass(frozen=True)
class VaultTagInfo:
    """Structured representation of parsed `.wav.NBSC_plus.*` vault filename metadata."""

    is_vault: bool
    raw_filename: str
    base_name: str
    tape_tier_code: str = ""
    tape_type: Optional[str] = None
    tape_tier_badge: str = ""
    fps: Optional[float] = None
    channels: Optional[int] = None
    channel_label: str = ""
    audio_mode_code: str = ""
    audio_mode: Optional[str] = None
    audio_mode_badge: str = ""
    extra_tokens: Tuple[str, ...] = ()
    badges: Tuple[str, ...] = ()
    variable_fps: bool = False
    base_fps: Optional[float] = None
    fps_boost_method: str = ""
    fps_boost_badge: str = ""


def is_nbsc_vault_file(path_or_name: str) -> bool:
    """Return True if basename contains the `.wav.NBSC_plus` vault suffix marker."""
    if not path_or_name:
        return False
    bn = os.path.basename(str(path_or_name))
    low = bn.lower()
    idx = low.find(_VAULT_MARKER_LOWER)
    if idx < 0:
        return False
    tail = low[idx + len(_VAULT_MARKER_LOWER) :]
    return tail == "" or tail.startswith(".")


def is_cassette_audio_file(path_or_name: str) -> bool:
    """Return True for plain `.wav` files AND `.wav.NBSC_plus.*` vault WAV files."""
    if not path_or_name:
        return False
    bn = os.path.basename(str(path_or_name))
    return bn.lower().endswith(".wav") or is_nbsc_vault_file(bn)


def strip_vault_suffix(path_or_name: str) -> str:
    """Strip `.wav.NBSC_plus...` (or `.wav`) from a filename/path, returning the base stem."""
    bn = os.path.basename(str(path_or_name or ""))
    low = bn.lower()
    idx = low.find(_VAULT_MARKER_LOWER)
    if idx >= 0:
        tail = low[idx + len(_VAULT_MARKER_LOWER) :]
        if tail == "" or tail.startswith("."):
            return bn[:idx]
    if low.endswith(".wav"):
        return bn[:-4]
    root, ext = os.path.splitext(bn)
    if ext and re.match(r"^\.\d+fps(?:_|$)", ext, re.IGNORECASE):
        return bn
    return root


def _normalize_tier_code(tape_type: Optional[str]) -> str:
    if not tape_type:
        return "hifi"
    key = str(tape_type).strip().lower()
    return _TIER_TO_CODE.get(key, key if key in _TIER_BADGES else "t1")


def _normalize_audio_code(audio_mode: Optional[str]) -> str:
    if not audio_mode:
        return "vbi"
    key = str(audio_mode).strip().lower()
    return _AUDIO_TO_CODE.get(key, "vbi")


def normalize_fps_boost_method(
    method: Optional[str],
    *,
    auto_director: bool = False,
) -> str:
    """Normalize an FPS-boosting Movie Mode v2 method name into a compact vault token."""
    if auto_director:
        return "auto"
    key = str(method or "").strip().lower()
    return _BOOST_METHOD_TO_CODE.get(key, "")


def format_honest_nbsc_stem(
    stem: str,
    *,
    width: int,
    height: int,
    fps: float,
    channels: int,
    movie_mode: bool = False,
    variable_fps: bool = False,
    base_fps: Optional[float] = None,
    fps_boost_method: Optional[str] = None,
) -> str:
    """
    Build an honest base stem `<clean_stem>_<W>x<H>_<fps_spec>_<mono|stereo>[_movie]`
    using the true encoded resolution, achievable frame rate (or VFR/base/method),
    and channel count (never misleading `30s`/`30m` preset names).
    """
    clean_stem = strip_vault_suffix(stem).strip() or "nbsc_clip"
    w_i = max(16, int(width))
    h_i = max(16, int(height))
    fps_r = round(max(0.25, float(fps)), 1)
    if variable_fps:
        fps_parts = [f"vfr{fps_r:g}fps"]
        if base_fps is not None:
            base_r = round(max(0.25, float(base_fps)), 1)
            fps_parts.append(f"base{base_r:g}fps")
        m_code = normalize_fps_boost_method(fps_boost_method)
        if m_code:
            fps_parts.append(m_code)
        fps_tok = "_".join(fps_parts)
    else:
        fps_tok = f"{fps_r:g}fps"
    ch_tok = "stereo" if int(channels) >= 2 else "mono"
    suffix = f"_{w_i}x{h_i}_{fps_tok}_{ch_tok}{'_movie' if movie_mode else ''}"
    if clean_stem.lower().endswith(suffix.lower()):
        return clean_stem
    return f"{clean_stem}{suffix}"


def build_nbsc_vault_filename(
    stem: str,
    *,
    tape_type: Optional[str],
    fps: float,
    channels: int,
    audio_mode: str = "vbi_video_first",
    sim_profile: Optional[str] = None,
    variable_fps: bool = False,
    base_fps: Optional[float] = None,
    fps_boost_method: Optional[str] = None,
) -> str:
    """
    Build `<name>.wav.NBSC_plus.<tape_tier>.<fps_tags>.<channels>.<audio_mode>`.
    """
    clean_stem = strip_vault_suffix(stem).strip() or "nbsc_clip"
    if sim_profile and sim_profile != "clean":
        sim_tok = f"_{sim_profile}"
        if not clean_stem.endswith(sim_tok):
            clean_stem = f"{clean_stem}{sim_tok}"
    tier_code = _normalize_tier_code(tape_type)
    fps_val = max(0.25, float(fps))
    ch_tok = "stereo" if int(channels) >= 2 else "mono"
    aud_code = _normalize_audio_code(audio_mode)
    if variable_fps:
        fps_seg_parts = [f"vfr{round(fps_val, 1):g}fps"]
        if base_fps is not None:
            fps_seg_parts.append(f"base{round(max(0.25, float(base_fps)), 1):g}fps")
        m_code = normalize_fps_boost_method(fps_boost_method)
        if m_code:
            fps_seg_parts.append(m_code)
        fps_seg = ".".join(fps_seg_parts)
    else:
        fps_seg = f"{fps_val:g}fps"
    return f"{clean_stem}{VAULT_MARKER}.{tier_code}.{fps_seg}.{ch_tok}.{aud_code}"


def parse_vault_filename(path_or_name: str) -> VaultTagInfo:
    """Parse `.wav.NBSC_plus.*` tags (gracefully falling back for plain `.wav` files)."""
    bn = os.path.basename(str(path_or_name or ""))
    low = bn.lower()
    idx = low.find(_VAULT_MARKER_LOWER)
    if idx < 0 or (low[idx + len(_VAULT_MARKER_LOWER) :] not in ("",) and not low[idx + len(_VAULT_MARKER_LOWER) :].startswith(".")):
        return VaultTagInfo(
            is_vault=False,
            raw_filename=bn,
            base_name=strip_vault_suffix(bn),
        )

    base = bn[:idx] or "nbsc_clip"
    raw_tail = bn[idx + len(VAULT_MARKER) :]
    tokens = _split_vault_tokens(raw_tail)

    tier_code = ""
    tape_type: Optional[str] = None
    tier_badge = ""
    fps_val: Optional[float] = None
    variable_fps = False
    base_fps_val: Optional[float] = None
    boost_code = ""
    boost_badge = ""
    channels: Optional[int] = None
    channel_label = ""
    aud_code = ""
    audio_mode: Optional[str] = None
    aud_badge = ""
    extra: List[str] = []

    for tok in tokens:
        tl = tok.lower()
        if not tier_code and tl in _CODE_TO_TIER:
            tier_code = tl if tl in _TIER_BADGES else _normalize_tier_code(_CODE_TO_TIER[tl])
            tape_type = _CODE_TO_TIER[tl]
            tier_badge = _TIER_BADGES.get(tier_code, tok.upper())
            continue
        m_vfr = _VFR_FPS_RE.match(tok)
        if m_vfr:
            try:
                fps_val = float(m_vfr.group(1))
                variable_fps = True
                continue
            except ValueError:
                pass
        m_base = _BASE_FPS_RE.match(tok)
        if m_base:
            try:
                base_fps_val = float(m_base.group(1))
                variable_fps = True
                continue
            except ValueError:
                pass
        if not boost_code and tl in _BOOST_METHOD_BADGES:
            boost_code = tl
            boost_badge = _BOOST_METHOD_BADGES[tl]
            variable_fps = True
            continue
        m_fps = _FPS_RE.match(tok)
        if fps_val is None and m_fps:
            try:
                fps_val = float(m_fps.group(1))
                continue
            except ValueError:
                pass
        if channels is None and tl in ("mono", "stereo"):
            channels = 2 if tl == "stereo" else 1
            channel_label = "Stereo" if channels == 2 else "Mono"
            continue
        if not aud_code and tl in _CODE_TO_AUDIO:
            aud_code = _AUDIO_TO_CODE.get(tl, tl)
            audio_mode = _CODE_TO_AUDIO[tl]
            aud_badge = _AUDIO_BADGES.get(aud_code, tok.upper())
            continue
        extra.append(tok)

    badges: List[str] = ["NBSC+"]
    if tier_badge:
        badges.append(tier_badge)
    if variable_fps and fps_val is not None:
        vfr_parts: List[str] = []
        if boost_badge:
            vfr_parts.append(boost_badge)
        if base_fps_val is not None:
            vfr_parts.append(f"base {base_fps_val:g}")
            if base_fps_val > 0.0 and fps_val > base_fps_val:
                pct_inc = int(round((fps_val / base_fps_val - 1.0) * 100.0))
                vfr_parts.append(f"+{pct_inc}%")
        if vfr_parts:
            badges.append(f"VFR {fps_val:g} FPS ({', '.join(vfr_parts)})")
        else:
            badges.append(f"VFR {fps_val:g} FPS")
    elif fps_val is not None:
        badges.append(f"{fps_val:g} FPS")
    if channel_label:
        badges.append(channel_label)
    if aud_badge:
        badges.append(aud_badge)
    for ex in extra:
        badges.append(ex)

    return VaultTagInfo(
        is_vault=True,
        raw_filename=bn,
        base_name=base,
        tape_tier_code=tier_code,
        tape_type=tape_type,
        tape_tier_badge=tier_badge,
        fps=fps_val,
        channels=channels,
        channel_label=channel_label,
        audio_mode_code=aud_code,
        audio_mode=audio_mode,
        audio_mode_badge=aud_badge,
        extra_tokens=tuple(extra),
        badges=tuple(badges),
        variable_fps=variable_fps,
        base_fps=base_fps_val,
        fps_boost_method=boost_code,
        fps_boost_badge=boost_badge,
    )


def format_vault_display_label(
    path: str,
    *,
    include_dir: bool = True,
    include_size: bool = True,
) -> str:
    """
    Format a cassette WAV path for GUI lists/dropdowns, stripping `.wav.NBSC_plus...`
    into a clean base name alongside compact metadata badges.
    """
    bn = os.path.basename(path)
    info = parse_vault_filename(bn)
    if info.is_vault:
        badge_str = " | ".join(info.badges)
        label = f"{info.base_name}  [{badge_str}]"
    else:
        label = bn

    if include_size and os.path.isfile(path):
        try:
            label = f"{label} ({os.path.getsize(path):,} B)"
        except OSError:
            pass
    if include_dir:
        dname = os.path.basename(os.path.dirname(path))
        if dname:
            label = f"{label} [{dname}/]"
    return label


def build_export_wav_filename(path_or_name: str) -> str:
    """
    Flip an internal vault suffix into a standard playable `.wav` filename:
      `clip.wav.NBSC_plus.t4.15fps.stereo.vbi` -> `clip_[NBSC+_t4_15fps_stereo_vbi].wav`
    """
    bn = os.path.basename(str(path_or_name or ""))
    if not is_nbsc_vault_file(bn):
        return bn if bn.lower().endswith(".wav") else f"{strip_vault_suffix(bn)}.wav"

    low = bn.lower()
    idx = low.find(_VAULT_MARKER_LOWER)
    base = bn[:idx] or "nbsc_clip"
    tail = bn[idx + len(VAULT_MARKER) :].lstrip(".")
    tokens = _split_vault_tokens(tail)
    if tokens:
        tag_part = "_".join(tokens)
        return f"{base}_[NBSC+_{tag_part}].wav"
    return f"{base}_[NBSC+].wav"


def default_export_dir() -> str:
    """Return the default external export destination (`~/Downloads`)."""
    return os.path.expanduser("~/Downloads")


def export_vault_file(
    src_path: str,
    dest_dir: Optional[str] = None,
    *,
    overwrite: bool = False,
) -> Dict[str, Any]:
    """
    Copy an internal `.wav.NBSC_plus.*` (or `.wav`) file to `dest_dir` (default
    `~/Downloads`) using the flipped playable `.wav` filename. Non-destructive:
    keeps the source file untouched in the workspace vault.
    """
    if not src_path or not os.path.isfile(src_path):
        raise FileNotFoundError(f"Source vault WAV not found: {src_path}")

    target_dir = os.path.abspath(os.path.expanduser(dest_dir) if dest_dir else default_export_dir())
    os.makedirs(target_dir, exist_ok=True)

    out_name = build_export_wav_filename(src_path)
    dest_path = os.path.join(target_dir, out_name)
    if not overwrite and os.path.exists(dest_path):
        stem, ext = os.path.splitext(out_name)
        idx = 1
        while os.path.exists(dest_path):
            dest_path = os.path.join(target_dir, f"{stem}_{idx}{ext}")
            idx += 1

    shutil.copy2(src_path, dest_path)
    info = parse_vault_filename(src_path)
    return {
        "ok": True,
        "src_path": src_path,
        "dest_path": dest_path,
        "dest_dir": target_dir,
        "dest_filename": os.path.basename(dest_path),
        "size_bytes": os.path.getsize(dest_path),
        "tag_info": info,
    }


def resolve_decoder_hints_from_tags(path_or_name: str) -> Dict[str, Any]:
    """
    Derive decoder configuration hints from `.wav.NBSC_plus.*` tags for
    automatic Live / Offline decoder configuration.
    """
    info = parse_vault_filename(path_or_name)
    if not info.is_vault:
        return {
            "is_vault": False,
            "tape_type": None,
            "fps": None,
            "variable_fps": False,
            "base_fps": None,
            "fps_boost_method": "",
            "channels": None,
            "audio_mode": None,
            "worn_tier": False,
            "recommended_buffer_mode": "auto",
            "summary": "Standard WAV (header auto-detect on N2/v1 sync)",
        }

    worn_tier = info.tape_type == "worn_portable"
    rec_buf = "resilient" if worn_tier else "auto"
    return {
        "is_vault": True,
        "tape_type": info.tape_type,
        "fps": info.fps,
        "variable_fps": info.variable_fps,
        "base_fps": info.base_fps,
        "fps_boost_method": info.fps_boost_method,
        "channels": info.channels,
        "audio_mode": info.audio_mode,
        "worn_tier": worn_tier,
        "recommended_buffer_mode": rec_buf,
        "summary": " | ".join(info.badges),
    }
