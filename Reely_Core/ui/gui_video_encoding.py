"""Dedicated NBSC+ Video Encoding UI views (GTK 4.0 and Tkinter) with freeform geometry,
honest live physics readout, custom deck bandwidth controls, and persistent settings memory.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import threading
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from Reely_Core.core.packet_registry import is_packet_enabled_in_config
from Reely_Core.audio.deck_calibration import (
    ENCODING_MODE_KEYS,
    ENCODING_TARGET_MODES,
    CalibrationManager,
    CalibrationProfile,
)
try:
    if not is_packet_enabled_in_config("NBSC_Plus"):
        raise ImportError("NBSC_Plus disabled in packet_config.json")
    from Reely_Core.NBSC_Plus.nbsc_protocol import (
        MOVIE_AUDIO_DEFAULT,
        MOVIE_AUDIO_LABELS,
        MOVIE_AUDIO_ORDER,
        NBSC_PRESETS,
        PRESET_ORDER,
        TAPE_SIM_PROFILES,
        compute_nbsc_live_physics,
        format_honest_preset_label,
        normalize_movie_audio_mode,
    )
except ImportError:
    _FALLBACK_PRESET = SimpleNamespace(
        key="nbsc_unavailable",
        short_label="NBSC+ Missing",
        label="NBSC+ Packet Not Installed",
        description="Install NBSC_Plus packet to enable analog video encoding.",
        width=96,
        height=72,
        fps=2.0,
        channels=1,
        hs_samples=10,
        porch_samples=6,
        vs_samples=96,
        nominal_fps=2.0,
        min_recommended_hz=8000.0,
        carrier_black_hz=3200.0,
        carrier_white_hz=7200.0,
    )
    NBSC_PRESETS = {"nbsc_unavailable": _FALLBACK_PRESET}  # type: ignore[assignment]
    PRESET_ORDER = ("nbsc_unavailable",)  # type: ignore[assignment]
    TAPE_SIM_PROFILES = ("clean",)  # type: ignore[assignment]
    MOVIE_AUDIO_ORDER = ("fdm_4k", "fdm_4k_guarded", "fdm_5k")
    MOVIE_AUDIO_DEFAULT = "fdm_4k_guarded"
    MOVIE_AUDIO_LABELS = {
        "fdm_4k": "4 kHz (Max Video BW)",
        "fdm_4k_guarded": "4 kHz Guarded (1 kHz Barrier)",
        "fdm_5k": "5 kHz (Full Warm Audio)",
    }

    def normalize_movie_audio_mode(mode: Optional[str]) -> str:
        k = str(mode or MOVIE_AUDIO_DEFAULT).strip().lower()
        return k if k in MOVIE_AUDIO_ORDER else MOVIE_AUDIO_DEFAULT

    def compute_nbsc_live_physics(width: int, height: int, target_fps: float, **kw: Any) -> Dict[str, Any]:
        ch = 2 if int(kw.get("channels", 1)) >= 2 else 1
        lo = float(kw.get("bw_low_hz", 35.0))
        hi = float(kw.get("bw_high_hz", 14500.0))
        return {
            "requested_width": int(width),
            "requested_height": int(height),
            "width": int(width),
            "height": int(height),
            "dims_snapped": False,
            "channels": ch,
            "requested_channels": ch,
            "target_fps": float(target_fps),
            "encoded_fps": float(target_fps),
            "slot_max_fps": float(target_fps),
            "bw_sustained_fps": float(target_fps),
            "achievable_fps": float(target_fps),
            "achievable_clean_fps": float(target_fps),
            "achievable_target_fps": float(target_fps),
            "bw_low_hz": lo,
            "bw_high_hz": hi,
            "req_bw_hz": 8000.0,
            "fps_clamped": False,
            "bw_exceeded": False,
            "summary": f"{width}x{height} @ {target_fps:g} FPS",
        }

    def format_honest_preset_label(preset: Any, **_kw: Any) -> str:
        return getattr(preset, "short_label", str(preset))

MOVIE_V2_TRANSPORT_ORDER: Tuple[str, ...] = (
    "mono_base",
    "mono_dirty_row",
    "mono_burst_3_1",
    "stereo_pingpong",
    "stereo_split_yc",
    "stereo_parallel_lr",
)
MOVIE_V2_TRANSPORT_LABELS: Dict[str, str] = {
    "mono_base": "Mono Base (Fixed 60L | Max Fidelity)",
    "mono_dirty_row": "Mono Dirty-Row Skip (Variable FPS)",
    "mono_burst_3_1": "Mono Dirty-Row + 3:1 Burst",
    "stereo_pingpong": "Stereo Ping-Pong (Dual-Ch Max SNR)",
    "stereo_split_yc": "Stereo Split-YC (Luma + 16px Chroma)",
    "stereo_parallel_lr": "Stereo Parallel L+R (Max FPS)",
}
MOVIE_V2_TRANSPORT_DEFAULT: str = "mono_dirty_row"


def normalize_movie_v2_transport(value: Any) -> str:
    """Normalize a GUI Movie Mode v2 manual transport mode key."""
    key = str(value or MOVIE_V2_TRANSPORT_DEFAULT).strip().lower()
    if key in MOVIE_V2_TRANSPORT_ORDER:
        return key
    return MOVIE_V2_TRANSPORT_DEFAULT


def resolve_gui_movie_v2_transport(selected_key: str, auto_director: bool = False) -> str:
    """Resolve GUI transport dropdown + opt-in Auto-Director toggle to encoder transport_mode."""
    key = normalize_movie_v2_transport(selected_key)
    if bool(auto_director):
        return "stereo_auto" if key.startswith("stereo_") else "mono_auto"
    return key


def _format_movie_v2_physics_summary(
    tape_type: str,
    movie_v2_transport: str = MOVIE_V2_TRANSPORT_DEFAULT,
    auto_director: bool = False,
) -> Dict[str, Any]:
    """Return honest physical stream metrics for Movie Mode v2 on a given tape tier."""
    key = normalize_movie_v2_transport(movie_v2_transport)
    eff_mode = resolve_gui_movie_v2_transport(key, auto_director=bool(auto_director))
    ch = 2 if key.startswith("stereo_") else 1
    is_vfr = bool(auto_director) or (key != "mono_base")
    mode_tag = (
        f"Auto-Director [{eff_mode}]"
        if bool(auto_director)
        else f"Manual [{MOVIE_V2_TRANSPORT_LABELS.get(key, key)}]"
    )
    try:
        from Reely_Core.NBSC_Plus.tape_profiles import get_tape_profile

        prof = get_tape_profile(str(tape_type or "type_i"))
        cc = prof.codec_cfg
        cs = prof.channel_spec
        fps = float(prof.native_fps)
        fdm_desc = "Stereo Dual-Ch FDM" if ch == 2 else "Mono FDM"
        fps_desc = (
            f"VFR (base {fps:.2f} FPS -> variable boost)"
            if is_vfr
            else f"@ {fps:.2f} FPS fixed"
        )
        summary = (
            f"Movie Mode v2 ({prof.name} | {mode_tag}): {cc.disp_w}x{cc.height} native -> 480x360 CRT (profile-locked) "
            f"{fps_desc} | {fdm_desc} (Audio <= {cc.audio_lp_hz:.0f} Hz, Pilot {cc.pilot_hz:.0f} Hz, Ch LP {cs.lp_hz:.0f} Hz)"
        )
        return {
            "width": int(cc.disp_w),
            "height": int(cc.height),
            "output_width": int(cc.disp_w),
            "dar_height": int(cc.height),
            "encoded_fps": fps,
            "bw_sustained_fps": fps,
            "channels": ch,
            "summary": summary,
        }
    except Exception:
        fps_desc = "VFR (base 4.85 FPS -> variable boost)" if is_vfr else "@ 4.85 FPS fixed"
        return {
            "width": 160,
            "height": 120,
            "output_width": 160,
            "dar_height": 120,
            "encoded_fps": 4.853,
            "bw_sustained_fps": 4.853,
            "channels": ch,
            "summary": f"Movie Mode v2 ({mode_tag}): 160x120 native -> 480x360 CRT (profile-locked) {fps_desc}",
        }


try:
    if not is_packet_enabled_in_config("NBSC_Plus"):
        raise ImportError("NBSC_Plus disabled in packet_config.json")
    from Reely_Core.NBSC_Plus.nbsc_movie import (
        MOVIE_RES_LABELS,
        MOVIE_RES_ORDER,
        resolve_movie_resolution,
    )
except ImportError:
    MOVIE_RES_ORDER = (
        "auto",
        "160x60_anamorphic",
        "128x72_16_9",
        "160x90_16_9",
        "160x120_4_3",
        "128x96_4_3",
        "custom",
    )
    MOVIE_RES_LABELS = {k: k for k in MOVIE_RES_ORDER}

    def resolve_movie_resolution(
        movie_res_mode: str,
        src_w: int,
        src_h: int,
        *,
        tape_type: Optional[str] = "type_ii",
        custom_w: Optional[int] = None,
        custom_h: Optional[int] = None,
    ) -> Tuple[int, int, bool]:
        return max(32, int(custom_w or 80)), max(24, int(custom_h or 60)), False

from Reely_Core.core.empirical_limits import (
    ALL_TAPE_TIER_ORDER,
    AUDIO_MUX_KEYS,
    AUDIO_MUX_LABELS,
    TAPE_TIER_ORDER,
    TAPE_TIER_SHORT_LABELS,
    VBI_AUDIO_OPTIONS,
    check_preset_raw,
    default_nbsc_encode_prefs,
    evaluate_freeform_encode_config,
    format_default_bandwidth_label,
    format_tier_summary,
    get_default_bandwidth_hz,
    get_tier_limits,
    load_nbsc_encode_prefs,
    normalize_tape_tier,
    recommend_safe_preset,
    reset_nbsc_encode_prefs,
    save_nbsc_encode_prefs,
)
from Reely_Core.core.file_io import (
    find_latest_file_in_dirs,
    is_nbsc_vault_filename as _core_is_nbsc_vault_filename,
    strip_vault_suffix,
)
from Reely_Core.ui.gui_file_io import (
    open_gtk4_export_dialog,
    open_in_file_manager,
    open_path_in_os,
    open_tk_export_dialog,
    run_packet_import_flow,
    run_tk_packet_import_flow,
)
try:
    if not is_packet_enabled_in_config("Data_Archival"):
        raise ImportError("Data_Archival disabled in packet_config.json")
    from Reely_Core.Data_Archival.vault_tags import (
        format_vault_display_label,
        resolve_decoder_hints_from_tags,
    )
except ImportError:
    def format_vault_display_label(path_or_name: str, *_args: Any, **_kwargs: Any) -> str:
        return os.path.basename(str(path_or_name or ""))

    def resolve_decoder_hints_from_tags(_path_or_name: str) -> Dict[str, Any]:
        return {}
from Reely_Core.core.video_crush import ImageAndFormatManager, VideoCrusher

ENCODING_MODE_MAP: Dict[str, str] = dict(ENCODING_TARGET_MODES)
FREEFORM_PRESET_SENTINEL = "-- Custom Freeform (Width / Height / FPS / Channels) --"


def get_visible_tape_tiers(optical_mode: bool = False) -> Tuple[str, ...]:
    """Return selectable encode tape/media tiers (`CD_AUDIO` visible only when Optical CD Mode is ON)."""
    return ALL_TAPE_TIER_ORDER if bool(optical_mode) else TAPE_TIER_ORDER


def _media_kind_tag(path: str) -> str:
    """Return UI tag `'MOVIE'`, `'VIDEO'`, or `'IMAGE'` for discovered media."""
    if VideoCrusher.is_video_file(path):
        parent_name = os.path.basename(os.path.dirname(os.path.abspath(path))).lower()
        return "MOVIE" if parent_name == "movies" else "VIDEO"
    return "IMAGE"


def _discover_source_media(app: Any) -> Tuple[List[str], List[str], List[str]]:
    """Return `(all_media, videos, images)` currently staged in `Convert/` (including `Convert/movies/`)."""
    raw_files = list(app.list_files_in(app.to_convert_dir))
    movies_dir = getattr(app, "convert_movies_dir", None)
    if isinstance(movies_dir, str) and os.path.isdir(movies_dir):
        raw_files.extend(app.list_files_in(movies_dir))
    seen = set()
    all_files: List[str] = []
    for p in raw_files:
        rp = os.path.realpath(p)
        if rp not in seen:
            seen.add(rp)
            all_files.append(p)
    videos = [f for f in all_files if VideoCrusher.is_video_file(f)]
    images = [f for f in all_files if ImageAndFormatManager.is_image_file(f)]
    media: List[str] = list(videos) + [im for im in images if im not in videos]
    return media, videos, images


def _discover_nbsc_decode_wavs(app: Any) -> List[str]:
    """Return unique candidate NBSC WAV files across `cassette_data/text/`, `received_audio/`, and `export/`."""
    raw = (
        app.list_files_in(app.cassette_text_dir, extensions=(".wav",))
        + app.list_files_in(app.received_dir, extensions=(".wav",))
        + app.list_files_in(app.export_dir, extensions=(".wav",))
    )
    seen = set()
    out: List[str] = []
    for w in raw:
        rp = os.path.realpath(w)
        if rp not in seen:
            seen.add(rp)
            out.append(w)
    return out


def _format_preset_labels(
    tape_type: str,
    audio_mode: str,
    override_limits: bool,
    *,
    vbi_audio_key: str = "none",
    bw_low_hz: float = 35.0,
    bw_high_hz: float = 14500.0,
    include_freeform_entry: bool = True,
) -> List[str]:
    labels: List[str] = [FREEFORM_PRESET_SENTINEL] if include_freeform_entry else []
    for k in PRESET_ORDER:
        p = NBSC_PRESETS[k]
        ok_raw, _reason = check_preset_raw(p, tape_type, audio_mode=audio_mode)
        honest_lbl = format_honest_preset_label(
            p,
            audio_mode=audio_mode,
            vbi_audio_key=vbi_audio_key,
            bw_low_hz=bw_low_hz,
            bw_high_hz=bw_high_hz,
        )
        if ok_raw or override_limits:
            tag = "[BYPASS] " if (override_limits and not ok_raw) else ""
            labels.append(f"{tag}{honest_lbl}")
        else:
            labels.append(f"[LOCKED] {honest_lbl}")
    return labels


def _format_vbi_labels(tape_type: str, override_limits: bool) -> List[str]:
    tier = get_tier_limits(tape_type)
    labels: List[str] = []
    for _key, lbl, kbps, _hz in VBI_AUDIO_OPTIONS:
        if kbps > tier.max_vbi_kbps:
            if override_limits:
                labels.append(f"[BYPASS] {lbl}")
            else:
                labels.append(f"[LOCKED] {lbl}")
        else:
            labels.append(lbl)
    return labels


def _sync_bridge_override(bridge: Any, enabled: bool) -> None:
    """Keep `bridge.settings['override_empirical_limits']` synchronized when available."""
    settings = getattr(bridge, "settings", None)
    if isinstance(settings, dict):
        settings["override_empirical_limits"] = bool(enabled)
        try:
            from Reely_Core.ui.gui import SettingsManager
            SettingsManager.save(settings)
        except Exception:
            pass


# ---------------------------------------------------------------------
# Resolution Preview Helpers (Pure-Stdlib + Lazy Cairo / FFmpeg)
# ---------------------------------------------------------------------

def _generate_reference_bars_bgra(
    width: int,
    height: int,
    color: bool = True,
    stride: Optional[int] = None,
) -> bytearray:
    """
    Generate an SMPTE-inspired 75% color bar + grayscale pluge test pattern
    in little-endian Cairo RGB24/ARGB32 byte order `[B, G, R, 255]`.
    """
    w = max(8, int(width))
    h = max(8, int(height))
    row_stride = int(stride) if stride is not None else (w * 4)
    buf = bytearray(row_stride * h)

    bars_rgb = (
        (191, 191, 191),
        (191, 191, 0),
        (0, 191, 191),
        (0, 191, 0),
        (191, 0, 191),
        (191, 0, 0),
        (0, 0, 191),
    )
    cast_rgb = (
        (0, 0, 191),
        (18, 18, 22),
        (191, 0, 191),
        (18, 18, 22),
        (0, 191, 191),
        (18, 18, 22),
        (191, 191, 191),
    )

    y_mid = int(h * 0.72)
    y_bot = int(h * 0.83)
    cx = w // 2
    cy = h // 2
    n_bars = len(bars_rgb)

    for y in range(h):
        row_off = y * row_stride
        is_border_y = (y == 0 or y == h - 1)
        for x in range(w):
            if is_border_y or x == 0 or x == w - 1:
                r, g, b = 46, 46, 54
            elif (x == cx and abs(y - cy) <= max(2, h // 12)) or (y == cy and abs(x - cx) <= max(2, w // 12)):
                r, g, b = 232, 232, 238
            elif y < y_mid:
                bi = min(n_bars - 1, (x * n_bars) // w)
                r, g, b = bars_rgb[bi]
            elif y < y_bot:
                bi = min(n_bars - 1, (x * n_bars) // w)
                r, g, b = cast_rgb[bi]
            else:
                ramp = (x * 235) // max(1, w - 1)
                if x < w // 6:
                    r, g, b = 12, 12, 16
                elif x > (w * 5) // 6:
                    r, g, b = 235, 235, 240
                else:
                    r, g, b = ramp, ramp, ramp

            if not color:
                lum = (77 * r + 150 * g + 29 * b) >> 8
                r = g = b = lum

            off = row_off + x * 4
            buf[off] = b
            buf[off + 1] = g
            buf[off + 2] = r
            buf[off + 3] = 255
    return buf


def _extract_source_frame_surface(media_path: str, max_dim: int = 360) -> Optional[Any]:
    """Decode one representative preview frame from `media_path` into a Cairo ImageSurface."""
    if not media_path or not os.path.isfile(media_path):
        return None
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    try:
        import cairo
        from Reely_Core.NBSC_Plus.nbsc_codec import NBSCVideoCodec

        info = NBSCVideoCodec.probe_media_geometry(media_path)
        dur = info.get("duration")
        is_still = bool(info.get("is_still")) or ImageAndFormatManager.is_image_file(media_path)
        vf = f"scale='min({int(max_dim)},iw)':'min({int(max_dim)},ih)':force_original_aspect_ratio=decrease"

        attempts: List[List[str]] = []
        if (not is_still) and isinstance(dur, (int, float)) and dur > 0.5:
            seek_s = min(2.0, float(dur) * 0.25)
            attempts.append([ffmpeg, "-v", "error", "-ss", f"{seek_s:.3f}", "-i", media_path, "-frames:v", "1", "-vf", vf, "-f", "image2pipe", "-vcodec", "png", "-"])
        attempts.append([ffmpeg, "-v", "error", "-i", media_path, "-frames:v", "1", "-vf", vf, "-f", "image2pipe", "-vcodec", "png", "-"])

        for cmd in attempts:
            res = subprocess.run(cmd, capture_output=True, timeout=6)
            if res.returncode == 0 and len(res.stdout) > 24:
                surf = cairo.ImageSurface.create_from_png(io.BytesIO(res.stdout))
                if surf.get_width() > 0 and surf.get_height() > 0:
                    return surf
    except Exception:
        return None
    return None


def _crush_surface_to_preset(src_surface: Any, target_w: int, target_h: int, color: bool) -> Any:
    """Downsample `src_surface` to exact NBSC+ `(target_w, target_h)` and optionally desaturate."""
    import cairo

    tw = max(4, int(target_w))
    th = max(4, int(target_h))
    dst = cairo.ImageSurface(cairo.FORMAT_ARGB32, tw, th)
    cr = cairo.Context(dst)
    cr.set_operator(cairo.OPERATOR_SOURCE)
    sw = max(1, int(src_surface.get_width()))
    sh = max(1, int(src_surface.get_height()))
    cr.scale(float(tw) / float(sw), float(th) / float(sh))
    cr.set_source_surface(src_surface, 0.0, 0.0)
    cr.get_source().set_filter(cairo.FILTER_BILINEAR)
    cr.paint()
    dst.flush()

    if not color:
        data = dst.get_data()
        stride = dst.get_stride()
        for y in range(th):
            row_off = y * stride
            for x in range(tw):
                off = row_off + x * 4
                b, g, r = data[off], data[off + 1], data[off + 2]
                lum = (77 * r + 150 * g + 29 * b) >> 8
                data[off] = lum
                data[off + 1] = lum
                data[off + 2] = lum
        dst.mark_dirty()
    return dst


def _classify_aspect_str(w: int, h: int) -> str:
    if h > w:
        return "9:16"
    ratio = float(w) / float(max(1, h))
    if ratio >= 1.55:
        return "16:9"
    if ratio <= 1.15:
        return "1:1"
    return "4:3"


def _compute_freeform_preview_dims(
    width: int,
    height: int,
    src_w: int,
    src_h: int,
    auto_rotate_vertical: bool,
) -> Tuple[int, int, str]:
    """Return `(disp_w, disp_h, aspect_tag)` for freeform `[width x height]`."""
    tw = max(16, int(width))
    th = max(16, int(height))
    if src_w > 0 and src_h > 0 and src_h > src_w:
        if auto_rotate_vertical and tw >= th:
            return th, tw, "9:16"
        return tw, th, "9:16"
    return tw, th, _classify_aspect_str(tw, th)


# ---------------------------------------------------------------------
# GTK 4.0 NBSC+ Video Encoding Page Builder
# ---------------------------------------------------------------------

def build_gtk4_video_encoding_page(
    *,
    app: Any,
    bridge: Any,
    stack: Any,
    make_gtk_section_header: Callable[[str, str], Any],
    make_gtk_action_button: Callable[[str, str, str], Any],
    append_gtk_ribbon: Callable[..., Any],
    get_profile_key: Callable[[], str],
    set_status: Callable[[str], None],
    initial_override: bool = False,
    parent_window: Any = None,
    refresh_global_cb: Optional[Callable[[], None]] = None,
    append_log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Build the dedicated GTK 4 NBSC+ Video Encoding workspace page."""
    import cairo
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk, Pango

    LEFT_COL_W = 790
    DROPDOWN_W = 764
    PREVIEW_OUTER_W = 336
    PREVIEW_OUTER_H = 386
    PREVIEW_CANVAS_W = 312
    PREVIEW_CANVAS_H = 234

    init_prof = CalibrationManager.load()
    cal_tier_key = normalize_tape_tier(init_prof.tape_type)
    saved_prefs, loaded_from_disk = load_nbsc_encode_prefs(app, fallback_tape_type=cal_tier_key)

    init_opt_mode = bool(getattr(bridge, "settings", {}).get("cd_optical_mode", False))
    init_visible_tiers = list(get_visible_tape_tiers(init_opt_mode))
    init_tier_key = normalize_tape_tier(saved_prefs.get("tape_type", cal_tier_key))
    if init_tier_key not in init_visible_tiers:
        init_tier_key = "type_ii"
    init_tier = get_tier_limits(init_tier_key)
    all_preset_objs = [NBSC_PRESETS[k] for k in PRESET_ORDER]

    eff_init_override = (
        bool(saved_prefs.get("override_empirical_limits", False) or initial_override)
        if loaded_from_disk
        else bool(initial_override)
    )
    init_preset_key = str(saved_prefs.get("preset_key", "") or "")
    if init_preset_key and init_preset_key not in PRESET_ORDER:
        init_preset_key = ""

    init_w = int(saved_prefs.get("width", 80))
    init_h = int(saved_prefs.get("height", 60))
    init_fps = float(saved_prefs.get("target_fps", 15.0))
    init_ch = 2 if int(saved_prefs.get("channels", 1)) >= 2 else 1
    init_bw_lo = float(saved_prefs.get("bw_low_hz", get_default_bandwidth_hz(init_tier_key)[0]))
    init_bw_hi = float(saved_prefs.get("bw_high_hz", get_default_bandwidth_hz(init_tier_key)[1]))
    init_bw_custom = bool(saved_prefs.get("bw_custom", False))
    init_movie_res = str(saved_prefs.get("movie_res_mode", "auto") or "auto").strip().lower()
    if init_movie_res not in MOVIE_RES_ORDER:
        init_movie_res = "auto"

    init_movie_mode = bool(saved_prefs.get("movie_mode", False))
    init_movie_v2 = bool(saved_prefs.get("movie_mode_v2", False)) and not init_movie_mode
    init_mv2_transport = normalize_movie_v2_transport(saved_prefs.get("movie_v2_transport", MOVIE_V2_TRANSPORT_DEFAULT))
    init_mv2_auto = bool(saved_prefs.get("movie_v2_auto_director", False))
    init_movie_ch2 = bool(init_movie_mode and saved_prefs.get("movie_detail_ch2", False))
    init_audio_mode = str(saved_prefs.get("audio_mode", "vbi_video_first"))
    init_vbi_key = str(saved_prefs.get("vbi_audio_key", init_tier.default_vbi_key))
    init_movie_audio_mode = normalize_movie_audio_mode(saved_prefs.get("movie_audio_mode", MOVIE_AUDIO_DEFAULT))
    init_vbi_labels = (
        [MOVIE_AUDIO_LABELS[k] for k in MOVIE_AUDIO_ORDER]
        if init_movie_mode
        else _format_vbi_labels(init_tier_key, eff_init_override)
    )
    init_preset_labels = _format_preset_labels(
        init_tier_key,
        init_audio_mode,
        eff_init_override,
        vbi_audio_key=init_vbi_key,
        bw_low_hz=init_bw_lo,
        bw_high_hz=init_bw_hi,
    )

    state: Dict[str, Any] = {
        "optical_mode": init_opt_mode,
        "visible_tiers": init_visible_tiers,
        "tape_type": init_tier_key,
        "audio_mode": init_audio_mode,
        "preset_key": init_preset_key,
        "width": init_w,
        "height": init_h,
        "target_fps": init_fps,
        "channels": init_ch,
        "bw_low_hz": init_bw_lo,
        "bw_high_hz": init_bw_hi,
        "bw_custom": init_bw_custom,
        "vbi_key": init_vbi_key,
        "override": eff_init_override,
        "movie_res_mode": init_movie_res,
        "movie_audio_mode": init_movie_audio_mode,
        "movie_v2_transport": init_mv2_transport,
        "vbi_dd_is_movie": init_movie_mode,
        "vbi_dd_labels": tuple(init_vbi_labels),
        "preset_dd_labels": tuple(init_preset_labels),
        "prev_movie_mode": init_movie_mode,
        "media": [],
        "videos": [],
        "images": [],
        "wavs": [],
        "syncing": False,
        "last_allowed": True,
        "last_physics": {},
        "last_advisory": [],
        "alive": True,
        "preview_gen": 0,
        "preview_timer_id": None,
        "preview_src_key": None,
        "preview_raw_surface": None,
        "preview_crushed_surface": None,
        "preview_dims": (init_w, init_h),
        "preview_src_label": "Example: Built-in Test Bars",
    }

    def _configure_capped_dropdown(dd: Any, width_px: int, max_chars: int = 74) -> None:
        fac = Gtk.SignalListItemFactory()

        def _on_setup(_f: Any, list_item: Any) -> None:
            lbl = Gtk.Label(xalign=0)
            lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            lbl.set_single_line_mode(True)
            lbl.set_hexpand(True)
            lbl.set_max_width_chars(max_chars)
            list_item.set_child(lbl)

        def _on_bind(_f: Any, list_item: Any) -> None:
            lbl = list_item.get_child()
            st = list_item.get_item()
            if lbl is not None:
                lbl.set_text(st.get_string() if st is not None else "")

        fac.connect("setup", _on_setup)
        fac.connect("bind", _on_bind)
        dd.set_factory(fac)
        dd.set_size_request(width_px, -1)
        dd.set_hexpand(False)
        dd.set_halign(Gtk.Align.START)

    def _make_adv_field(label_text: str, widget: Any) -> Any:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        box.set_valign(Gtk.Align.START)
        lbl = Gtk.Label(label=label_text, xalign=0)
        lbl.add_css_class("adv-field-label")
        box.append(lbl)
        box.append(widget)
        return box

    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroll.set_vexpand(True)

    v_enc = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    v_enc.add_css_class("card-panel")
    scroll.set_child(v_enc)

    top_split = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
    top_split.set_hexpand(True)
    top_split.set_valign(Gtk.Align.START)

    left_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    left_col.set_hexpand(False)
    left_col.set_halign(Gtk.Align.START)

    hdr_widget = make_gtk_section_header("Video Encoding -- NBSC+ Analog Cassette Workspace", "video_encode")
    left_col.append(hdr_widget)

    sub_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    sub_box.set_size_request(LEFT_COL_W, -1)
    sub_box.set_hexpand(False)
    sub_box.set_halign(Gtk.Align.START)

    sub_lbl = Gtk.Label(
        label=(
            "Set freeform [Width x Height], [Target FPS], [Channels], and deck [Low Hz – High Hz] "
            "bandwidth with live achievable FPS telemetry and automatic settings memory."
        ),
        xalign=0,
    )
    sub_lbl.add_css_class("muted-text")
    sub_lbl.set_wrap(True)
    sub_lbl.set_halign(Gtk.Align.START)
    sub_box.append(sub_lbl)

    cap_badge_lbl = Gtk.Label(label="EMPIRICAL CAPS: ACTIVE", xalign=1.0)
    cap_badge_lbl.add_css_class("cal-badge-btn")
    cap_badge_lbl.add_css_class("cal-badge-active")
    cap_badge_lbl.add_css_class("telemetry-mono")
    cap_badge_lbl.set_halign(Gtk.Align.END)
    sub_box.append(cap_badge_lbl)
    left_col.append(sub_box)

    enc_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    enc_card.add_css_class("sub-card")
    enc_card.set_size_request(LEFT_COL_W, -1)
    enc_card.set_hexpand(False)
    enc_card.set_halign(Gtk.Align.START)

    enc_hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    enc_hdr = Gtk.Label(label="ENCODE SOURCE, FREEFORM GEOMETRY & BANDWIDTH", xalign=0)
    enc_hdr.add_css_class("sub-card-title")
    enc_hdr.set_hexpand(True)
    enc_hdr_row.append(enc_hdr)
    btn_reset_defaults = Gtk.Button(label="Reset to Defaults")
    btn_reset_defaults.add_css_class("secondary-btn")
    btn_reset_defaults.set_tooltip_text("Restore default NBSC+ resolution, FPS, channels, and deck bandwidth")
    enc_hdr_row.append(btn_reset_defaults)
    enc_card.append(enc_hdr_row)

    # Source Media Picker + Self-Sufficient Import
    src_hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    src_hdr_lbl = Gtk.Label(label="Source Video or Image in 'Convert/':", xalign=0)
    src_hdr_lbl.set_hexpand(True)
    src_hdr_row.append(src_hdr_lbl)
    btn_nbsc_imp_media = make_gtk_action_button("Import Media...", "video", "secondary-btn")
    src_hdr_row.append(btn_nbsc_imp_media)
    enc_card.append(src_hdr_row)
    src_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
    _configure_capped_dropdown(src_dd, DROPDOWN_W, max_chars=74)
    enc_card.append(src_dd)

    # Tape Type + Audio Mode Toggle Row
    tier_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    tier_row.set_hexpand(False)
    tier_row.set_halign(Gtk.Align.START)
    tier_row.append(Gtk.Label(label="Tape Type:"))
    tape_dd = Gtk.DropDown(
        model=Gtk.StringList.new([TAPE_TIER_SHORT_LABELS[k] for k in state["visible_tiers"]])
    )
    tape_dd.set_selected(state["visible_tiers"].index(init_tier_key))
    tier_row.append(tape_dd)

    tier_row.append(Gtk.Label(label="Audio Mode:"))
    btn_mode_vbi = Gtk.Button(label=AUDIO_MUX_LABELS["vbi_video_first"])
    btn_mode_split = Gtk.Button(label=AUDIO_MUX_LABELS["channel_split_music_first"])
    btn_mode_vbi.add_css_class("cat-pill-active")
    btn_mode_split.add_css_class("cat-pill-btn")
    tier_row.append(btn_mode_vbi)
    tier_row.append(btn_mode_split)
    enc_card.append(tier_row)

    movie_audio_hint_lbl = Gtk.Label(
        label=(
            "Movie Mode Audio: controlled by 'Movie Audio (FDM)' in Advanced below "
            "(or muted when 'Ch2 Extra Detail' is checked)."
        ),
        xalign=0,
    )
    movie_audio_hint_lbl.add_css_class("muted-text")
    movie_audio_hint_lbl.set_wrap(True)
    movie_audio_hint_lbl.set_max_width_chars(88)
    movie_audio_hint_lbl.set_visible(init_movie_mode)
    enc_card.append(movie_audio_hint_lbl)

    # Empirical Boundary Banner
    tier_cap_lbl = Gtk.Label(label="", xalign=0)
    tier_cap_lbl.add_css_class("muted-text")
    tier_cap_lbl.add_css_class("telemetry-mono")
    tier_cap_lbl.set_wrap(True)
    tier_cap_lbl.set_max_width_chars(88)
    enc_card.append(tier_cap_lbl)

    # Primary Freeform [Width] x [Height] | [Target FPS] | [Channels] Controls
    free_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    free_row.set_halign(Gtk.Align.START)

    width_spin = Gtk.SpinButton.new_with_range(32, 384, 8)
    width_spin.set_value(float(init_w))
    width_spin.add_css_class("telemetry-mono")
    free_row.append(_make_adv_field("Width (px)", width_spin))

    height_spin = Gtk.SpinButton.new_with_range(24, 320, 4)
    height_spin.set_value(float(init_h))
    height_spin.add_css_class("telemetry-mono")
    free_row.append(_make_adv_field("Height (px)", height_spin))

    fps_spin = Gtk.SpinButton.new_with_range(0.5, 30.0, 1.0)
    fps_spin.set_digits(1)
    fps_spin.set_value(float(init_fps))
    fps_spin.add_css_class("telemetry-mono")
    free_row.append(_make_adv_field("Target FPS", fps_spin))

    ch_pill_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
    btn_ch_mono = Gtk.Button(label="Mono (1ch)")
    btn_ch_stereo = Gtk.Button(label="Stereo (2ch)")
    btn_ch_mono.add_css_class("cat-pill-active")
    btn_ch_stereo.add_css_class("cat-pill-btn")
    ch_pill_box.append(btn_ch_mono)
    ch_pill_box.append(btn_ch_stereo)
    free_row.append(_make_adv_field("Channels", ch_pill_box))
    enc_card.append(free_row)

    # Custom Deck Bandwidth Range: [Low Hz] – [High Hz] + Tier Safe Reference
    bw_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    bw_row.set_halign(Gtk.Align.START)

    bw_low_spin = Gtk.SpinButton.new_with_range(10, 400, 5)
    bw_low_spin.set_value(float(init_bw_lo))
    bw_low_spin.add_css_class("telemetry-mono")
    bw_row.append(_make_adv_field("Low Hz (HPF)", bw_low_spin))

    bw_high_spin = Gtk.SpinButton.new_with_range(2000, 22000, 250)
    bw_high_spin.set_value(float(init_bw_hi))
    bw_high_spin.add_css_class("telemetry-mono")
    bw_row.append(_make_adv_field("High Hz (LPF)", bw_high_spin))

    btn_match_tier_bw = Gtk.Button(label="Match Tape Default")
    btn_match_tier_bw.add_css_class("secondary-btn")
    btn_match_tier_bw.set_valign(Gtk.Align.END)
    bw_row.append(btn_match_tier_bw)

    bw_ref_lbl = Gtk.Label(label=format_default_bandwidth_label(init_tier_key), xalign=0)
    bw_ref_lbl.add_css_class("muted-text")
    bw_ref_lbl.add_css_class("telemetry-mono")
    bw_ref_lbl.set_valign(Gtk.Align.END)
    bw_ref_lbl.set_wrap(True)
    bw_ref_lbl.set_max_width_chars(46)
    bw_row.append(bw_ref_lbl)
    enc_card.append(bw_row)

    # Honest Live Physics Readout + Non-Blocking Trade-Off / Bandwidth Warnings
    physics_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    physics_box.add_css_class("dev-panel")
    physics_box.set_margin_top(5)
    physics_box.set_margin_bottom(5)
    physics_lbl = Gtk.Label(label="", xalign=0)
    physics_lbl.add_css_class("telemetry-mono")
    physics_lbl.set_wrap(True)
    physics_lbl.set_max_width_chars(88)
    physics_box.append(physics_lbl)

    advisory_lbl = Gtk.Label(label="", xalign=0)
    advisory_lbl.add_css_class("dcd-warning-banner")
    advisory_lbl.set_wrap(True)
    advisory_lbl.set_max_width_chars(88)
    advisory_lbl.set_visible(False)
    physics_box.append(advisory_lbl)
    enc_card.append(physics_box)

    # Secondary / Optional Quick-Fill Preset Selector
    enc_card.append(Gtk.Label(label="Quick-Fill Preset (Optional):", xalign=0))
    nbsc_preset_dd = Gtk.DropDown(model=Gtk.StringList.new(init_preset_labels))
    nbsc_preset_dd.set_selected(
        (PRESET_ORDER.index(init_preset_key) + 1) if init_preset_key in PRESET_ORDER else 0
    )
    _configure_capped_dropdown(nbsc_preset_dd, DROPDOWN_W, max_chars=74)
    enc_card.append(nbsc_preset_dd)

    # Progressive disclosure drawer for advanced sync, video flags, VBI audio & tape sim
    adv_expander = Gtk.Expander(label="Advanced Encoding, Sync & Tape Simulation Parameters")
    adv_expander.set_expanded(init_movie_mode or init_movie_v2)
    adv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    adv_box.set_margin_top(6)

    flags_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    nbsc_color_chk = Gtk.CheckButton(label="NTSC Color")
    nbsc_color_chk.set_active(bool(saved_prefs.get("color", True)))
    flags_row.append(nbsc_color_chk)

    autocrop_chk = Gtk.CheckButton(label="Auto-Crop Black Bars")
    autocrop_chk.set_active(bool(saved_prefs.get("auto_crop_black_bars", False)))
    flags_row.append(autocrop_chk)

    autorot_chk = Gtk.CheckButton(label="Auto-Rotate Vertical (9:16)")
    autorot_chk.set_active(bool(saved_prefs.get("auto_rotate_vertical", True)))
    flags_row.append(autorot_chk)

    override_chk = Gtk.CheckButton(label="Override Limits")
    override_chk.set_active(eff_init_override)
    flags_row.append(override_chk)
    adv_box.append(flags_row)

    movie_flags_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    movie_mode_chk = Gtk.CheckButton(label="Movie Mode (Lookahead + ROI Checkerboard)")
    movie_mode_chk.set_active(init_movie_mode)
    movie_mode_chk.set_tooltip_text(
        "Asymmetric Movie Mode: enables Auto-Crop, porch >= 5, automatic vertical blend on decode, and 2x horizontal ROI checkerboarding."
    )
    movie_flags_row.append(movie_mode_chk)

    movie_mode_v2_chk = Gtk.CheckButton(label="Movie Mode v2")
    movie_mode_v2_chk.set_active(init_movie_v2)
    movie_mode_v2_chk.set_tooltip_text(
        "Movie Mode v2 (160x120 -> 480x360 CRT @ 4.85/7.45/8.88 fps): lookahead FDM audio, 1500/2300 Hz V-Sync, Hamming+CRC pre-frame headers & DOC."
    )
    movie_flags_row.append(movie_mode_v2_chk)

    movie_ch2_chk = Gtk.CheckButton(label="Ch2 Extra Detail (Silent / Hi-Res)")
    movie_ch2_chk.set_active(bool(saved_prefs.get("movie_detail_ch2", False)))
    movie_ch2_chk.set_sensitive(bool(movie_mode_chk.get_active()))
    movie_flags_row.append(movie_ch2_chk)

    movie_restore_dar_chk = Gtk.CheckButton(label="Restore DAR on Decode (Bicubic Vertical)")
    movie_restore_dar_chk.set_active(bool(saved_prefs.get("movie_restore_dar", True)))
    movie_restore_dar_chk.set_tooltip_text(
        "Upscale vertical height with Catmull-Rom bicubic interpolation on decode (e.g. 160x60 -> 160x90 or 160x68)."
    )
    movie_flags_row.append(movie_restore_dar_chk)
    adv_box.append(movie_flags_row)

    movie_res_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    movie_res_dd = Gtk.DropDown(
        model=Gtk.StringList.new([MOVIE_RES_LABELS[k] for k in MOVIE_RES_ORDER])
    )
    movie_res_dd.set_selected(
        MOVIE_RES_ORDER.index(state["movie_res_mode"])
        if state["movie_res_mode"] in MOVIE_RES_ORDER
        else 0
    )
    _configure_capped_dropdown(movie_res_dd, 360, max_chars=46)
    movie_res_dd.set_sensitive(bool(movie_mode_chk.get_active()))
    movie_res_row.append(_make_adv_field("Movie Resolution", movie_res_dd))

    nbsc_sim_keys = list(TAPE_SIM_PROFILES)
    nbsc_sim_dd = Gtk.DropDown(model=Gtk.StringList.new(nbsc_sim_keys))
    init_sim = str(saved_prefs.get("tape_sim_profile", "clean"))
    nbsc_sim_dd.set_selected(nbsc_sim_keys.index(init_sim) if init_sim in nbsc_sim_keys else 0)
    _configure_capped_dropdown(nbsc_sim_dd, 195, max_chars=22)
    movie_res_row.append(_make_adv_field("Tape Sim", nbsc_sim_dd))
    adv_box.append(movie_res_row)

    movie_v2_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    movie_v2_transport_dd = Gtk.DropDown(
        model=Gtk.StringList.new([MOVIE_V2_TRANSPORT_LABELS[k] for k in MOVIE_V2_TRANSPORT_ORDER])
    )
    movie_v2_transport_dd.set_selected(
        MOVIE_V2_TRANSPORT_ORDER.index(state["movie_v2_transport"])
        if state["movie_v2_transport"] in MOVIE_V2_TRANSPORT_ORDER
        else MOVIE_V2_TRANSPORT_ORDER.index(MOVIE_V2_TRANSPORT_DEFAULT)
    )
    _configure_capped_dropdown(movie_v2_transport_dd, 310, max_chars=38)
    movie_v2_transport_dd.set_sensitive(bool(movie_mode_v2_chk.get_active()))
    movie_v2_row.append(_make_adv_field("Movie v2 Mode", movie_v2_transport_dd))

    movie_v2_auto_chk = Gtk.CheckButton(label="Auto-Director (Adaptive Swaps)")
    movie_v2_auto_chk.set_active(bool(init_mv2_auto))
    movie_v2_auto_chk.set_sensitive(bool(movie_mode_v2_chk.get_active()))
    movie_v2_auto_chk.set_tooltip_text(
        "Opt-in adaptive 0xA7 transport switcher (unchecked = steady manual transport selected above)."
    )
    movie_v2_row.append(movie_v2_auto_chk)
    adv_box.append(movie_v2_row)

    adv_dd_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    nbsc_mode_keys = list(ENCODING_MODE_KEYS)
    nbsc_mode_dd = Gtk.DropDown(
        model=Gtk.StringList.new([ENCODING_MODE_MAP[k] for k in nbsc_mode_keys])
    )
    pref_enc_mode = str(saved_prefs.get("encoding_mode", ""))
    init_enc_mode = (
        pref_enc_mode
        if pref_enc_mode in nbsc_mode_keys
        else (init_prof.encoding_target_mode if init_prof.encoding_target_mode in nbsc_mode_keys else init_tier.default_encoding_mode)
    )
    nbsc_mode_dd.set_selected(nbsc_mode_keys.index(init_enc_mode))
    _configure_capped_dropdown(nbsc_mode_dd, 375, max_chars=48)
    adv_dd_row.append(_make_adv_field("Encoding Target", nbsc_mode_dd))

    vbi_keys = tuple(item[0] for item in VBI_AUDIO_OPTIONS)
    vbi_dd = Gtk.DropDown(model=Gtk.StringList.new(init_vbi_labels))
    if init_movie_mode:
        vbi_dd.set_selected(MOVIE_AUDIO_ORDER.index(state["movie_audio_mode"]))
        vbi_dd.set_sensitive(not init_movie_ch2)
    else:
        vbi_dd.set_selected(vbi_keys.index(state["vbi_key"]) if state["vbi_key"] in vbi_keys else 0)
        vbi_dd.set_sensitive(init_audio_mode == "vbi_video_first")
    _configure_capped_dropdown(vbi_dd, 385, max_chars=52)
    vbi_field_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    vbi_field_box.set_valign(Gtk.Align.START)
    vbi_lbl_gtk = Gtk.Label(
        label="Movie Audio (FDM)" if init_movie_mode else "VBI Audio",
        xalign=0,
    )
    vbi_lbl_gtk.add_css_class("adv-field-label")
    vbi_field_box.append(vbi_lbl_gtk)
    vbi_field_box.append(vbi_dd)
    adv_dd_row.append(vbi_field_box)
    adv_box.append(adv_dd_row)

    sig_ids: Dict[str, Optional[int]] = {
        "vbi": None,
        "preset": None,
        "tape": None,
        "movie_res": None,
    }

    def _max_duration_opt() -> Optional[float]:
        val = float(max_dur_spin.get_value())
        return None if val <= 0.0 else val

    adv_num_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    max_dur_spin = Gtk.SpinButton.new_with_range(0, 7200, 5)
    max_dur_spin.set_value(float(saved_prefs.get("max_duration_sec", 0) or 0))
    max_dur_spin.set_tooltip_text("Optional trim limit in seconds (0 = full input video duration)")
    max_dur_spin.add_css_class("telemetry-mono")
    adv_num_row.append(_make_adv_field("Max Dur (s, 0=Full)", max_dur_spin))

    hs_spin = Gtk.SpinButton.new_with_range(
        4 if eff_init_override else init_tier.min_hs_samples,
        30,
        2,
    )
    hs_spin.set_value(float(saved_prefs.get("hs_samples", init_tier.default_hs_samples)))
    hs_spin.add_css_class("telemetry-mono")
    adv_num_row.append(_make_adv_field("H-Sync (smp)", hs_spin))

    porch_spin = Gtk.SpinButton.new_with_range(
        2 if eff_init_override else init_tier.min_porch_samples,
        15,
        1,
    )
    porch_spin.set_value(float(saved_prefs.get("porch_samples", init_tier.default_porch_samples)))
    porch_spin.add_css_class("telemetry-mono")
    adv_num_row.append(_make_adv_field("Porch (smp)", porch_spin))

    cap_db_spin = Gtk.SpinButton.new_with_range(-24, 0 if eff_init_override else int(init_tier.audio_cap_db), 1)
    cap_db_spin.set_value(float(saved_prefs.get("audio_cap_db", init_tier.audio_cap_db)))
    cap_db_spin.add_css_class("telemetry-mono")
    adv_num_row.append(_make_adv_field("Audio Cap (dB)", cap_db_spin))
    adv_box.append(adv_num_row)

    adv_expander.set_child(adv_box)
    enc_card.append(adv_expander)

    # Dynamic Cap Warning / Override Banner + Quick Safe Fix
    warn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    warn_box.add_css_class("dev-panel")
    warn_lbl = Gtk.Label(label="", xalign=0)
    warn_lbl.add_css_class("dcd-warning-banner")
    warn_lbl.set_wrap(True)
    warn_lbl.set_max_width_chars(68)
    warn_lbl.set_hexpand(True)
    warn_box.append(warn_lbl)
    btn_fix_safe = Gtk.Button(label="Use Safe Preset")
    btn_fix_safe.add_css_class("secondary-btn")
    warn_box.append(btn_fix_safe)
    warn_box.set_visible(False)
    enc_card.append(warn_box)

    # Encode Action Ribbon
    btn_nbsc_encode = make_gtk_action_button("Encode -> NBSC+ WAV", "video", "action-btn")
    btn_nbsc_encode_disc = make_gtk_action_button("Encode to Disc", "play_icon", "secondary-btn")
    btn_nbsc_encode_disc.set_visible(bool(state["optical_mode"]))
    btn_crush_nbsc = make_gtk_action_button("10-Stage Crush -> NBSC+", "dots_h", "secondary-btn")
    append_gtk_ribbon(enc_card, btn_nbsc_encode, btn_nbsc_encode_disc, btn_crush_nbsc, sep=False)
    left_col.append(enc_card)

    mid_spacer = Gtk.Box()
    mid_spacer.set_hexpand(True)

    # Top-Right Zero-Reflow Resolution Preview Box
    preview_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    preview_card.add_css_class("nbsc-preview-card")
    preview_card.set_size_request(PREVIEW_OUTER_W, PREVIEW_OUTER_H)
    preview_card.set_hexpand(False)
    preview_card.set_vexpand(False)
    preview_card.set_halign(Gtk.Align.END)
    preview_card.set_valign(Gtk.Align.START)

    preview_hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    preview_hdr_lbl = Gtk.Label(label="RESOLUTION PREVIEW", xalign=0)
    preview_hdr_lbl.add_css_class("sub-card-title")
    preview_hdr_lbl.set_hexpand(True)
    preview_aspect_lbl = Gtk.Label(label="4:3", xalign=1.0)
    preview_aspect_lbl.add_css_class("nbsc-preview-caption")
    preview_aspect_lbl.add_css_class("telemetry-mono")
    preview_hdr_row.append(preview_hdr_lbl)
    preview_hdr_row.append(preview_aspect_lbl)
    preview_card.append(preview_hdr_row)

    preview_vp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    preview_vp_box.add_css_class("nbsc-preview-viewport")
    preview_vp_box.set_halign(Gtk.Align.FILL)
    preview_vp_box.set_valign(Gtk.Align.FILL)
    preview_vp_box.set_hexpand(True)
    preview_vp_box.set_vexpand(True)

    preview_canvas = Gtk.DrawingArea()
    preview_canvas.set_content_width(PREVIEW_CANVAS_W)
    preview_canvas.set_content_height(PREVIEW_CANVAS_H)
    preview_canvas.set_halign(Gtk.Align.CENTER)
    preview_canvas.set_valign(Gtk.Align.CENTER)
    preview_canvas.set_hexpand(True)
    preview_canvas.set_vexpand(True)
    preview_vp_box.append(preview_canvas)
    preview_card.append(preview_vp_box)

    preview_cap_dims_lbl = Gtk.Label(label="", xalign=0)
    preview_cap_dims_lbl.add_css_class("nbsc-preview-caption")
    preview_cap_dims_lbl.add_css_class("telemetry-mono")
    preview_cap_dims_lbl.set_single_line_mode(True)
    preview_cap_dims_lbl.set_ellipsize(Pango.EllipsizeMode.END)
    preview_cap_dims_lbl.set_max_width_chars(38)
    preview_card.append(preview_cap_dims_lbl)

    preview_cap_src_lbl = Gtk.Label(label="Example: Built-in Test Bars", xalign=0)
    preview_cap_src_lbl.add_css_class("nbsc-preview-caption")
    preview_cap_src_lbl.add_css_class("telemetry-mono")
    preview_cap_src_lbl.set_single_line_mode(True)
    preview_cap_src_lbl.set_ellipsize(Pango.EllipsizeMode.END)
    preview_cap_src_lbl.set_max_width_chars(38)
    preview_card.append(preview_cap_src_lbl)

    def _draw_preview(_area: Any, cr: Any, w: int, h: int) -> None:
        cr.set_source_rgb(0.027, 0.027, 0.035)
        cr.rectangle(0, 0, w, h)
        cr.fill()
        surf = state.get("preview_crushed_surface")
        if surf is None:
            return
        sw = max(1, int(surf.get_width()))
        sh = max(1, int(surf.get_height()))
        pad = 6.0
        avail_w = max(8.0, float(w) - 2.0 * pad)
        avail_h = max(8.0, float(h) - 2.0 * pad)
        scale = min(avail_w / float(sw), avail_h / float(sh))
        draw_w = float(sw) * scale
        draw_h = float(sh) * scale
        x0 = (float(w) - draw_w) * 0.5
        y0 = (float(h) - draw_h) * 0.5

        cr.save()
        cr.translate(x0, y0)
        cr.scale(scale, scale)
        cr.set_source_surface(surf, 0.0, 0.0)
        cr.get_source().set_filter(cairo.FILTER_NEAREST)
        cr.paint()
        cr.restore()

        cr.set_source_rgb(0.212, 0.212, 0.251)
        cr.set_line_width(1.0)
        cr.rectangle(round(x0) + 0.5, round(y0) + 0.5, max(1.0, round(draw_w) - 1.0), max(1.0, round(draw_h) - 1.0))
        cr.stroke()

    preview_canvas.set_draw_func(_draw_preview)

    top_split.append(left_col)
    top_split.append(mid_spacer)
    top_split.append(preview_card)
    v_enc.append(top_split)

    # Decode NBSC+ WAV -> MP4 Section
    dec_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    dec_card.add_css_class("sub-card")
    dec_hdr = Gtk.Label(label="DECODE NBSC+ WAV -> .MP4", xalign=0)
    dec_hdr.add_css_class("sub-card-title")
    dec_card.append(dec_hdr)
    dec_card.append(Gtk.Label(label="Decode NBSC+ Cassette WAV -> .mp4 (from Convert/Loop_folder/ or Export/Videos/):", xalign=0))
    nbsc_wav_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
    _configure_capped_dropdown(nbsc_wav_dd, DROPDOWN_W, max_chars=74)
    dec_card.append(nbsc_wav_dd)
    wav_tags_lbl = Gtk.Label(label="", xalign=0)
    wav_tags_lbl.add_css_class("muted-text")
    wav_tags_lbl.add_css_class("telemetry-mono")
    wav_tags_lbl.set_wrap(True)
    dec_card.append(wav_tags_lbl)
    btn_nbsc_decode = make_gtk_action_button("Decode NBSC+ WAV -> .mp4", "checkmark", "secondary-btn")
    btn_nbsc_full_swipe = make_gtk_action_button("Full Disc Swipe (NBSC+)", "play_icon", "secondary-btn")
    btn_nbsc_full_swipe.set_visible(bool(state["optical_mode"]))
    btn_nbsc_imp_wav = make_gtk_action_button("Import WAV...", "audio", "secondary-btn")
    btn_nbsc_exp_wav = make_gtk_action_button("Export Playable .wav...", "cassette", "secondary-btn")
    btn_nbsc_exp_mp4 = make_gtk_action_button("Export Decoded .mp4...", "video", "secondary-btn")
    append_gtk_ribbon(
        dec_card,
        btn_nbsc_decode,
        btn_nbsc_full_swipe,
        btn_nbsc_imp_wav,
        btn_nbsc_exp_wav,
        btn_nbsc_exp_mp4,
        sep=False,
    )
    v_enc.append(dec_card)

    def _selected_src_media() -> str:
        idx = int(src_dd.get_selected())
        media = state.get("media", [])
        return media[idx] if 0 <= idx < len(media) else ""

    def _selected_src_video() -> str:
        sel = _selected_src_media()
        if sel and VideoCrusher.is_video_file(sel):
            return sel
        vids = state.get("videos", [])
        return vids[0] if vids else ""

    def _selected_wav() -> str:
        idx = int(nbsc_wav_dd.get_selected())
        wavs = state.get("wavs", [])
        return wavs[idx] if 0 <= idx < len(wavs) else ""

    def _current_preset_key() -> str:
        idx = int(nbsc_preset_dd.get_selected())
        if idx <= 0 or (idx - 1) >= len(PRESET_ORDER):
            return ""
        return PRESET_ORDER[idx - 1]

    def _current_vbi_key() -> str:
        if state.get("vbi_dd_is_movie", False):
            return state["vbi_key"]
        idx = int(vbi_dd.get_selected())
        return vbi_keys[idx] if 0 <= idx < len(vbi_keys) else state["vbi_key"]

    def _current_sim_key() -> str:
        idx = int(nbsc_sim_dd.get_selected())
        return nbsc_sim_keys[idx] if 0 <= idx < len(nbsc_sim_keys) else "clean"

    def _current_enc_mode() -> str:
        idx = int(nbsc_mode_dd.get_selected())
        return nbsc_mode_keys[idx] if 0 <= idx < len(nbsc_mode_keys) else "hifi"

    def _persist_current_prefs() -> None:
        if state.get("booting"):
            return
        save_nbsc_encode_prefs(
            {
                "preset_key": state["preset_key"],
                "width": int(state["width"]),
                "height": int(state["height"]),
                "target_fps": float(state["target_fps"]),
                "channels": int(state["channels"]),
                "tape_type": state["tape_type"],
                "audio_mode": state["audio_mode"],
                "vbi_audio_key": state["vbi_key"],
                "bw_low_hz": float(state["bw_low_hz"]),
                "bw_high_hz": float(state["bw_high_hz"]),
                "bw_custom": bool(state["bw_custom"]),
                "hs_samples": int(round(hs_spin.get_value())),
                "porch_samples": int(round(porch_spin.get_value())),
                "audio_cap_db": float(cap_db_spin.get_value()),
                "encoding_mode": _current_enc_mode(),
                "color": bool(nbsc_color_chk.get_active()),
                "auto_crop_black_bars": bool(autocrop_chk.get_active()),
                "auto_rotate_vertical": bool(autorot_chk.get_active()),
                "tape_sim_profile": _current_sim_key(),
                "override_empirical_limits": bool(state["override"]),
                "max_duration_sec": int(round(max_dur_spin.get_value())),
                "movie_mode": bool(movie_mode_chk.get_active()),
                "movie_mode_v2": bool(movie_mode_v2_chk.get_active()),
                "movie_v2_transport": str(state["movie_v2_transport"]),
                "movie_v2_auto_director": bool(movie_v2_auto_chk.get_active()),
                "movie_detail_ch2": bool(movie_ch2_chk.get_active()),
                "movie_res_mode": str(state["movie_res_mode"]),
                "movie_restore_dar": bool(movie_restore_dar_chk.get_active()),
                "movie_audio_mode": str(state["movie_audio_mode"]),
            },
            app,
        )

    def _resolve_movie_eval_geom(tk_key: str) -> Tuple[int, int, bool, Optional[float]]:
        sel_path = _selected_src_media()
        raw_surf = state.get("preview_raw_surface") if (sel_path and sel_path == state.get("preview_src_key")) else None
        sw = int(raw_surf.get_width()) if raw_surf is not None else 16
        sh = int(raw_surf.get_height()) if raw_surf is not None else 9
        tx_w, eff_h, is_scope = resolve_movie_resolution(
            state["movie_res_mode"],
            sw,
            sh,
            tape_type=tk_key,
            custom_w=int(state["width"]),
            custom_h=int(state["height"]),
        )
        src_dar = (float(sw) / float(max(1, sh))) if raw_surf is not None else None
        return int(tx_w), int(eff_h), bool(is_scope), src_dar

    def _render_preview_now() -> None:
        color = bool(nbsc_color_chk.get_active())
        auto_rot = bool(autorot_chk.get_active())
        sel_path = _selected_src_media()
        raw_surf = state.get("preview_raw_surface") if (sel_path and sel_path == state.get("preview_src_key")) else None

        phys = state.get("last_physics") or {}
        if bool(movie_mode_chk.get_active()):
            req_w = max(16, int(phys.get("output_width", int(state["width"]) * 2)))
            if bool(movie_restore_dar_chk.get_active()):
                req_h = max(16, int(phys.get("dar_height", phys.get("height", state["height"]))))
            else:
                req_h = max(16, int(phys.get("height", state["height"])))
        else:
            req_w = max(16, int(state["width"]))
            req_h = max(16, int(state["height"]))
        ach_fps = float(phys.get("encoded_fps", state["target_fps"]))
        eff_ch = int(phys.get("channels", state["channels"]))

        if raw_surf is not None:
            tw, th, aspect_tag = _compute_freeform_preview_dims(
                req_w,
                req_h,
                int(raw_surf.get_width()),
                int(raw_surf.get_height()),
                auto_rot,
            )
            crushed = _crush_surface_to_preset(raw_surf, tw, th, color)
            src_caption = f"Source: {os.path.basename(sel_path)}"
        else:
            tw, th, aspect_tag = req_w, req_h, _classify_aspect_str(req_w, req_h)
            surf = cairo.ImageSurface(cairo.FORMAT_RGB24, tw, th)
            stride = surf.get_stride()
            buf = _generate_reference_bars_bgra(tw, th, color=color, stride=stride)
            surf.flush()
            mv = surf.get_data()
            mv[:len(buf)] = buf
            surf.mark_dirty()
            crushed = surf
            if sel_path:
                src_caption = f"Example: {os.path.basename(sel_path)} (Ref Bars)"
            else:
                src_caption = "Example: Built-in Test Bars"

        ch_lbl = "Stereo" if eff_ch == 2 else "Mono"
        col_lbl = "NTSC Color" if color else "B&W"
        fps_str = f"{ach_fps:.2f}".rstrip("0").rstrip(".")
        state["preview_crushed_surface"] = crushed
        state["preview_dims"] = (tw, th)
        state["preview_src_label"] = src_caption
        preview_aspect_lbl.set_text(aspect_tag)
        preview_cap_dims_lbl.set_text(f"{tw}x{th} @ {fps_str} FPS | {ch_lbl} | {col_lbl}")
        preview_cap_src_lbl.set_text(src_caption)
        preview_canvas.queue_draw()

    def _schedule_source_frame_fetch() -> None:
        tid = state.get("preview_timer_id")
        if tid is not None:
            try:
                GLib.source_remove(tid)
            except Exception:
                pass
            state["preview_timer_id"] = None

        sel_path = _selected_src_media()
        if not sel_path:
            state["preview_src_key"] = None
            state["preview_raw_surface"] = None
            _render_preview_now()
            return
        if sel_path == state.get("preview_src_key") and state.get("preview_raw_surface") is not None:
            _render_preview_now()
            return

        state["preview_src_key"] = None
        state["preview_raw_surface"] = None
        state["preview_gen"] += 1
        req_gen = state["preview_gen"]
        _render_preview_now()

        def _kickoff_thread() -> bool:
            state["preview_timer_id"] = None
            if not state["alive"] or req_gen != state["preview_gen"]:
                return False

            def _worker() -> None:
                surf = _extract_source_frame_surface(sel_path)

                def _apply() -> bool:
                    if state["alive"] and req_gen == state["preview_gen"]:
                        state["preview_src_key"] = sel_path
                        state["preview_raw_surface"] = surf
                        if bool(movie_mode_chk.get_active()):
                            _update_policy_ui(repopulate_models=False, save_prefs=False)
                        else:
                            _render_preview_now()
                    return False

                if state["alive"]:
                    GLib.idle_add(_apply)

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            return False

        state["preview_timer_id"] = GLib.timeout_add(120, _kickoff_thread)

    def _on_destroy(*_a: Any) -> None:
        state["alive"] = False
        tid = state.get("preview_timer_id")
        if tid is not None:
            try:
                GLib.source_remove(tid)
            except Exception:
                pass
            state["preview_timer_id"] = None

    scroll.connect("destroy", _on_destroy)

    def _sync_dropdown_model(
        dd: Any,
        sig_key: str,
        new_labels: Sequence[str],
        target_idx: int,
        cache_key: str,
    ) -> None:
        labels_tuple = tuple(new_labels)
        if not labels_tuple:
            return
        idx_clamped = max(0, min(len(labels_tuple) - 1, int(target_idx)))
        sid = sig_ids.get(sig_key)
        if state.get(cache_key) == labels_tuple:
            if int(dd.get_selected()) != idx_clamped:
                if sid is not None:
                    dd.handler_block(sid)
                dd.freeze_notify()
                try:
                    dd.set_selected(idx_clamped)
                finally:
                    dd.thaw_notify()
                    if sid is not None:
                        dd.handler_unblock(sid)
            return

        if sid is not None:
            dd.handler_block(sid)
        dd.freeze_notify()
        try:
            dd.set_model(Gtk.StringList.new(list(labels_tuple)))
            dd.set_selected(idx_clamped)
            state[cache_key] = labels_tuple
        finally:
            dd.thaw_notify()
            if sid is not None:
                dd.handler_unblock(sid)

    def _select_dropdown_index(dd: Any, sig_key: str, target_idx: int) -> None:
        sid = sig_ids.get(sig_key)
        idx_clamped = max(0, int(target_idx))
        if int(dd.get_selected()) == idx_clamped:
            return
        if sid is not None:
            dd.handler_block(sid)
        dd.freeze_notify()
        try:
            dd.set_selected(idx_clamped)
        finally:
            dd.thaw_notify()
            if sid is not None:
                dd.handler_unblock(sid)

    def _ensure_movie_audio_dropdown_synced(*_a: Any) -> None:
        is_mov_on = bool(movie_mode_chk.get_active())
        is_mov_ch2 = bool(is_mov_on and movie_ch2_chk.get_active())
        tk_key = state["tape_type"]
        override = bool(state["override"])
        a_mode = state["audio_mode"]
        expected_labels = (
            tuple(MOVIE_AUDIO_LABELS[k] for k in MOVIE_AUDIO_ORDER)
            if is_mov_on
            else tuple(_format_vbi_labels(tk_key, override))
        )
        expected_lbl = "Movie Audio (FDM)" if is_mov_on else "VBI Audio"
        model = vbi_dd.get_model()
        actual_labels = (
            tuple(model.get_string(i) for i in range(model.get_n_items()))
            if model is not None
            else ()
        )
        if is_mov_on:
            cur_ma = normalize_movie_audio_mode(state["movie_audio_mode"])
            state["movie_audio_mode"] = cur_ma
            target_idx = MOVIE_AUDIO_ORDER.index(cur_ma)
            vbi_dd.set_sensitive(not is_mov_ch2)
        else:
            cur_vk = state["vbi_key"]
            target_idx = vbi_keys.index(cur_vk) if cur_vk in vbi_keys else 0
            vbi_dd.set_sensitive(a_mode == "vbi_video_first")

        if (
            state.get("vbi_dd_is_movie") != is_mov_on
            or vbi_lbl_gtk.get_text() != expected_lbl
            or actual_labels != expected_labels
        ):
            vbi_lbl_gtk.set_text(expected_lbl)
            state["vbi_dd_labels"] = ()
            _sync_dropdown_model(vbi_dd, "vbi", expected_labels, target_idx, "vbi_dd_labels")
            state["vbi_dd_is_movie"] = is_mov_on

    def _update_policy_ui(repopulate_models: bool = False, save_prefs: bool = True) -> None:
        if state["syncing"]:
            return
        state["syncing"] = True
        try:
            tk_key = state["tape_type"]
            a_mode = state["audio_mode"]
            override = bool(state["override"])
            tier = get_tier_limits(tk_key)

            override_chk.set_active(override)

            for cls_n in ("cal-badge-active", "cal-badge-bypassed"):
                cap_badge_lbl.remove_css_class(cls_n)
            if override:
                cap_badge_lbl.set_text("CAPS BYPASSED (EXPERIMENTAL)")
                cap_badge_lbl.add_css_class("cal-badge-bypassed")
            else:
                cap_badge_lbl.set_text("EMPIRICAL CAPS: ACTIVE")
                cap_badge_lbl.add_css_class("cal-badge-active")

            for cls_n in ("cat-pill-active", "cat-pill-btn"):
                btn_mode_vbi.remove_css_class(cls_n)
                btn_mode_split.remove_css_class(cls_n)
                btn_ch_mono.remove_css_class(cls_n)
                btn_ch_stereo.remove_css_class(cls_n)

            is_mov_on = bool(movie_mode_chk.get_active())
            is_mov_ch2 = bool(is_mov_on and movie_ch2_chk.get_active())

            btn_mode_vbi.set_sensitive(not is_mov_on)
            btn_mode_split.set_sensitive(not is_mov_on)
            if is_mov_on:
                mov_tip = (
                    "Movie Mode uses Movie Audio (FDM) in Advanced below (or silent Ch2 Extra Detail). "
                    "Turn off Movie Mode to switch standard VBI / Channel-Split modes."
                )
                btn_mode_vbi.set_tooltip_text(mov_tip)
                btn_mode_split.set_tooltip_text(mov_tip)
                if is_mov_ch2:
                    movie_audio_hint_lbl.set_text(
                        "Movie Mode Audio: muted ('Ch2 Extra Detail' allocates Ch2 to Hi-Res detail)."
                    )
                else:
                    movie_audio_hint_lbl.set_text(
                        "Movie Mode Audio: controlled by 'Movie Audio (FDM)' in Advanced below "
                        "(or muted when 'Ch2 Extra Detail' is checked)."
                    )
                movie_audio_hint_lbl.set_visible(True)
            else:
                btn_mode_vbi.set_tooltip_text(None)
                btn_mode_split.set_tooltip_text(None)
                movie_audio_hint_lbl.set_visible(False)

            if a_mode == "vbi_video_first":
                btn_mode_vbi.add_css_class("cat-pill-active")
                btn_mode_split.add_css_class("cat-pill-btn")
            else:
                btn_mode_vbi.add_css_class("cat-pill-btn")
                btn_mode_split.add_css_class("cat-pill-active")

            if int(state["channels"]) >= 2:
                btn_ch_stereo.add_css_class("cat-pill-active")
                btn_ch_mono.add_css_class("cat-pill-btn")
            else:
                btn_ch_mono.add_css_class("cat-pill-active")
                btn_ch_stereo.add_css_class("cat-pill-btn")

            tier_cap_lbl.set_text(format_tier_summary(tk_key, audio_mode=a_mode, override_limits=override))
            bw_ref_lbl.set_text(format_default_bandwidth_label(tk_key))

            min_hs = 4 if override else tier.min_hs_samples
            min_porch = 2 if override else tier.min_porch_samples
            max_db = 0 if override else int(round(tier.audio_cap_db))
            hs_val = max(min_hs, min(30, int(round(hs_spin.get_value()))))
            if hs_val % 2 != 0:
                hs_val = min(30, hs_val + 1)
            hs_spin.set_range(float(min_hs), 30.0)
            hs_spin.set_value(float(hs_val))

            porch_val = max(min_porch, min(15, int(round(porch_spin.get_value()))))
            porch_spin.set_range(float(min_porch), 15.0)
            porch_spin.set_value(float(porch_val))

            db_val = max(-24, min(max_db, int(round(cap_db_spin.get_value()))))
            cap_db_spin.set_range(-24.0, float(max_db))
            cap_db_spin.set_value(float(db_val))

            width_spin.set_value(float(state["width"]))
            height_spin.set_value(float(state["height"]))
            fps_spin.set_value(float(state["target_fps"]))
            bw_low_spin.set_value(float(state["bw_low_hz"]))
            bw_high_spin.set_value(float(state["bw_high_hz"]))

            if is_mov_on:
                vbi_lbl_gtk.set_text("Movie Audio (FDM)")
                vbi_dd.set_sensitive(not is_mov_ch2)
                if repopulate_models or (not state.get("vbi_dd_is_movie", False)):
                    cur_ma = normalize_movie_audio_mode(state["movie_audio_mode"])
                    state["movie_audio_mode"] = cur_ma
                    _sync_dropdown_model(
                        vbi_dd,
                        "vbi",
                        [MOVIE_AUDIO_LABELS[k] for k in MOVIE_AUDIO_ORDER],
                        MOVIE_AUDIO_ORDER.index(cur_ma),
                        "vbi_dd_labels",
                    )
                    state["vbi_dd_is_movie"] = True
            else:
                vbi_lbl_gtk.set_text("VBI Audio")
                vbi_dd.set_sensitive(a_mode == "vbi_video_first")
                if repopulate_models or state.get("vbi_dd_is_movie", False):
                    cur_vk = state["vbi_key"]
                    _sync_dropdown_model(
                        vbi_dd,
                        "vbi",
                        _format_vbi_labels(tk_key, override),
                        vbi_keys.index(cur_vk) if cur_vk in vbi_keys else 0,
                        "vbi_dd_labels",
                    )
                    state["vbi_dd_is_movie"] = False

            if repopulate_models:
                cur_vk = state["vbi_key"]
                cur_pk = state["preset_key"]
                _sync_dropdown_model(
                    nbsc_preset_dd,
                    "preset",
                    _format_preset_labels(
                        tk_key,
                        a_mode,
                        override,
                        vbi_audio_key=cur_vk,
                        bw_low_hz=float(state["bw_low_hz"]),
                        bw_high_hz=float(state["bw_high_hz"]),
                    ),
                    (PRESET_ORDER.index(cur_pk) + 1) if cur_pk in PRESET_ORDER else 0,
                    "preset_dd_labels",
                )

            v_key = _current_vbi_key()
            state["vbi_key"] = v_key
            is_mov_dar = bool(movie_restore_dar_chk.get_active())
            is_mov_custom = bool(state["movie_res_mode"] == "custom")
            is_mov_v2 = bool(movie_mode_v2_chk.get_active())
            movie_ch2_chk.set_sensitive(is_mov_on)
            movie_res_dd.set_sensitive(is_mov_on)
            movie_v2_transport_dd.set_sensitive(is_mov_v2)
            movie_v2_auto_chk.set_sensitive(is_mov_v2)
            width_spin.set_sensitive((not is_mov_v2) and ((not is_mov_on) or is_mov_custom))
            height_spin.set_sensitive((not is_mov_v2) and ((not is_mov_on) or is_mov_custom))
            fps_spin.set_sensitive(not is_mov_v2)
            btn_ch_mono.set_sensitive(not is_mov_v2)
            btn_ch_stereo.set_sensitive(not is_mov_v2)

            if is_mov_on:
                eff_w, eff_h, eff_scope, eff_src_dar = _resolve_movie_eval_geom(tk_key)
                if not override and porch_val < 5:
                    porch_val = 5
                    porch_spin.set_value(5.0)
            else:
                eff_w = int(state["width"])
                eff_h = int(state["height"])
                eff_scope = False
                eff_src_dar = None

            eval_res = evaluate_freeform_encode_config(
                width=eff_w,
                height=eff_h,
                target_fps=float(state["target_fps"]),
                channels=int(state["channels"]),
                color=bool(nbsc_color_chk.get_active()),
                tape_type=tk_key,
                audio_mode=a_mode,
                hs_samples=int(round(hs_spin.get_value())),
                porch_samples=int(round(porch_spin.get_value())),
                vbi_audio_key=v_key,
                audio_cap_db=float(cap_db_spin.get_value()),
                bw_low_hz=float(state["bw_low_hz"]),
                bw_high_hz=float(state["bw_high_hz"]),
                encoding_mode=_current_enc_mode(),
                override_limits=override,
                movie_mode=is_mov_on,
                movie_detail_ch2=is_mov_ch2,
                movie_restore_dar=is_mov_dar,
                movie_cinemascope=eff_scope,
                src_dar=eff_src_dar,
                movie_audio_mode=state["movie_audio_mode"],
            )
            phys = eval_res["physics"]
            advisory = list(eval_res["advisory_warnings"])
            is_mov_v2 = bool(movie_mode_v2_chk.get_active())
            if is_mov_v2:
                mv2_phys = _format_movie_v2_physics_summary(
                    tk_key,
                    movie_v2_transport=state["movie_v2_transport"],
                    auto_director=bool(movie_v2_auto_chk.get_active()),
                )
                phys = dict(phys)
                phys.update(mv2_phys)
                state["last_allowed"] = True
                state["last_physics"] = phys
                state["last_advisory"] = advisory
                physics_lbl.set_text(f"LIVE PHYSICS: {phys['summary']}")
                advisory_lbl.set_text("")
                advisory_lbl.set_visible(False)
                warn_box.set_visible(False)
                btn_nbsc_encode.set_sensitive(True)
                btn_crush_nbsc.set_sensitive(True)
            else:
                state["last_allowed"] = bool(eval_res["allowed"])
                state["last_physics"] = phys
                state["last_advisory"] = advisory

                physics_lbl.set_text(f"LIVE PHYSICS: {phys['summary']}")
                if advisory:
                    advisory_lbl.set_text(" | ".join(advisory))
                    advisory_lbl.set_visible(True)
                else:
                    advisory_lbl.set_text("")
                    advisory_lbl.set_visible(False)

                if not eval_res["allowed"]:
                    warn_lbl.set_text(
                        "Empirical Limit Exceeded: " + " ".join(eval_res["violations"])
                        + " Adjust freeform settings, click 'Use Safe Preset', or enable 'Override Limits'."
                    )
                    btn_fix_safe.set_visible(True)
                    warn_box.set_visible(True)
                    btn_nbsc_encode.set_sensitive(False)
                    btn_crush_nbsc.set_sensitive(False)
                elif eval_res["warnings"]:
                    warn_lbl.set_text(" | ".join(eval_res["warnings"]))
                    btn_fix_safe.set_visible(True)
                    warn_box.set_visible(True)
                    btn_nbsc_encode.set_sensitive(True)
                    btn_crush_nbsc.set_sensitive(True)
                else:
                    warn_box.set_visible(False)
                    btn_nbsc_encode.set_sensitive(True)
                    btn_crush_nbsc.set_sensitive(True)
        finally:
            state["syncing"] = False
        if save_prefs:
            _persist_current_prefs()
        _render_preview_now()

    def set_preset(preset_key: str) -> None:
        if preset_key and preset_key in PRESET_ORDER:
            p = NBSC_PRESETS[preset_key]
            state["preset_key"] = preset_key
            state["width"] = int(p.width)
            state["height"] = int(p.height)
            state["target_fps"] = float(p.fps)
            state["channels"] = int(p.channels)
        else:
            state["preset_key"] = ""
        _update_policy_ui(repopulate_models=True)

    def set_resolution(width: int, height: int) -> None:
        state["width"] = max(32, min(384, int(width)))
        state["height"] = max(24, min(320, int(height)))
        state["preset_key"] = ""
        _update_policy_ui(repopulate_models=True)

    def set_target_fps(fps: float) -> None:
        state["target_fps"] = round(max(0.5, min(60.0, float(fps))), 2)
        state["preset_key"] = ""
        _update_policy_ui(repopulate_models=True)

    def set_channels(channels: int) -> None:
        state["channels"] = 2 if int(channels) >= 2 else 1
        state["preset_key"] = ""
        _update_policy_ui(repopulate_models=True)

    def set_bandwidth(low_hz: float, high_hz: float, custom: bool = True) -> None:
        lo = max(10.0, min(400.0, float(low_hz)))
        hi = max(lo + 500.0, min(22000.0, float(high_hz)))
        state["bw_low_hz"] = round(lo, 1)
        state["bw_high_hz"] = round(hi, 1)
        state["bw_custom"] = bool(custom)
        _update_policy_ui(repopulate_models=True)

    def match_tier_bandwidth(*_a: Any) -> None:
        def_lo, def_hi = get_default_bandwidth_hz(state["tape_type"])
        set_bandwidth(def_lo, def_hi, custom=False)
        set_status(f"Matched deck bandwidth to {TAPE_TIER_SHORT_LABELS[state['tape_type']]}: {def_lo:.0f}–{def_hi:.0f} Hz.")

    def set_tape_type(tape_type: str) -> None:
        tk_key = normalize_tape_tier(tape_type)
        if tk_key not in state["visible_tiers"]:
            tk_key = "type_ii" if "type_ii" in state["visible_tiers"] else state["visible_tiers"][0]
        state["tape_type"] = tk_key
        tier = get_tier_limits(tk_key)
        if not state["bw_custom"]:
            def_lo, def_hi = get_default_bandwidth_hz(tk_key)
            state["bw_low_hz"] = def_lo
            state["bw_high_hz"] = def_hi
        state["syncing"] = True
        try:
            tape_dd.set_selected(state["visible_tiers"].index(tk_key))
            hs_spin.set_range(4.0 if state["override"] else float(tier.min_hs_samples), 30.0)
            hs_spin.set_value(float(tier.default_hs_samples))
            porch_spin.set_range(2.0 if state["override"] else float(tier.min_porch_samples), 15.0)
            porch_spin.set_value(float(tier.default_porch_samples))
            cap_db_spin.set_range(-24.0, 0.0 if state["override"] else float(tier.audio_cap_db))
            cap_db_spin.set_value(float(tier.audio_cap_db))
            if tier.default_vbi_key in vbi_keys:
                state["vbi_key"] = tier.default_vbi_key
            if tier.default_encoding_mode in nbsc_mode_keys:
                nbsc_mode_dd.set_selected(nbsc_mode_keys.index(tier.default_encoding_mode))
        finally:
            state["syncing"] = False
        _update_policy_ui(repopulate_models=True)

    def set_audio_mode(audio_mode: str) -> None:
        state["audio_mode"] = audio_mode if audio_mode in AUDIO_MUX_KEYS else "vbi_video_first"
        _update_policy_ui(repopulate_models=True)

    def set_override(enabled: bool) -> None:
        new_val = bool(enabled)
        if state["override"] == new_val:
            return
        state["override"] = new_val
        _sync_bridge_override(bridge, new_val)
        _update_policy_ui(repopulate_models=True)

    def select_safe_preset(*_a: Any) -> None:
        tk_key = state["tape_type"]
        a_mode = state["audio_mode"]
        tier = get_tier_limits(tk_key)
        safe_pk = recommend_safe_preset(all_preset_objs, tk_key, audio_mode=a_mode)
        p = NBSC_PRESETS[safe_pk]
        state["preset_key"] = safe_pk
        state["width"] = int(p.width)
        state["height"] = int(p.height)
        state["target_fps"] = float(p.fps)
        state["channels"] = 1 if a_mode == "channel_split_music_first" else int(p.channels)
        state["vbi_key"] = tier.default_vbi_key
        state["syncing"] = True
        try:
            hs_spin.set_value(float(tier.default_hs_samples))
            porch_spin.set_value(float(tier.default_porch_samples))
            cap_db_spin.set_value(float(tier.audio_cap_db))
        finally:
            state["syncing"] = False
        _update_policy_ui(repopulate_models=True)
        set_status(f"Applied safe config ({p.width}x{p.height}) for {tier.short_label}.")

    def reset_to_defaults(*_a: Any) -> None:
        prof = CalibrationManager.load()
        defs = reset_nbsc_encode_prefs(app, fallback_tape_type=normalize_tape_tier(prof.tape_type))
        state["tape_type"] = defs["tape_type"]
        state["audio_mode"] = defs["audio_mode"]
        state["preset_key"] = defs["preset_key"]
        state["width"] = int(defs["width"])
        state["height"] = int(defs["height"])
        state["target_fps"] = float(defs["target_fps"])
        state["channels"] = int(defs["channels"])
        state["bw_low_hz"] = float(defs["bw_low_hz"])
        state["bw_high_hz"] = float(defs["bw_high_hz"])
        state["bw_custom"] = False
        state["vbi_key"] = defs["vbi_audio_key"]
        state["override"] = bool(defs["override_empirical_limits"])
        state["movie_res_mode"] = str(defs.get("movie_res_mode", "auto") or "auto")
        if state["movie_res_mode"] not in MOVIE_RES_ORDER:
            state["movie_res_mode"] = "auto"
        state["movie_audio_mode"] = normalize_movie_audio_mode(defs.get("movie_audio_mode", MOVIE_AUDIO_DEFAULT))
        state["movie_v2_transport"] = normalize_movie_v2_transport(defs.get("movie_v2_transport", MOVIE_V2_TRANSPORT_DEFAULT))
        state["prev_movie_mode"] = bool(defs["movie_mode"])
        _sync_bridge_override(bridge, state["override"])
        state["syncing"] = True
        try:
            cur_tiers = state["visible_tiers"]
            if state["tape_type"] not in cur_tiers:
                state["tape_type"] = "type_ii"
            tape_dd.set_selected(cur_tiers.index(state["tape_type"]))
            nbsc_color_chk.set_active(bool(defs["color"]))
            autocrop_chk.set_active(bool(defs["auto_crop_black_bars"]))
            autorot_chk.set_active(bool(defs["auto_rotate_vertical"]))
            override_chk.set_active(bool(state["override"]))
            movie_mode_chk.set_active(bool(defs["movie_mode"]))
            movie_mode_v2_chk.set_active(bool(defs.get("movie_mode_v2", False)))
            movie_v2_transport_dd.set_selected(MOVIE_V2_TRANSPORT_ORDER.index(state["movie_v2_transport"]))
            movie_v2_auto_chk.set_active(bool(defs.get("movie_v2_auto_director", False)))
            movie_ch2_chk.set_active(bool(defs["movie_detail_ch2"]))
            movie_restore_dar_chk.set_active(bool(defs.get("movie_restore_dar", True)))
            movie_res_dd.set_selected(MOVIE_RES_ORDER.index(state["movie_res_mode"]))
            nbsc_sim_dd.set_selected(0)
            if defs["encoding_mode"] in nbsc_mode_keys:
                nbsc_mode_dd.set_selected(nbsc_mode_keys.index(defs["encoding_mode"]))
            max_dur_spin.set_value(float(defs["max_duration_sec"]))
            hs_spin.set_value(float(defs["hs_samples"]))
            porch_spin.set_value(float(defs["porch_samples"]))
            cap_db_spin.set_value(float(defs["audio_cap_db"]))
        finally:
            state["syncing"] = False
        _update_policy_ui(repopulate_models=True)
        set_status("NBSC+ Video Encoding preferences reset to defaults.")

    def _on_tape_dd(*_a: Any) -> None:
        if state["syncing"]:
            return
        idx = int(tape_dd.get_selected())
        tiers = state["visible_tiers"]
        if 0 <= idx < len(tiers):
            tk_key = tiers[idx]
            if tk_key == state["tape_type"]:
                return
            set_tape_type(tk_key)
            set_status(f"Video Encoding Tape Type: {TAPE_TIER_SHORT_LABELS[state['tape_type']]}")

    def set_optical_mode(enabled: bool) -> None:
        new_opt = bool(enabled)
        btn_nbsc_encode_disc.set_visible(new_opt)
        btn_nbsc_full_swipe.set_visible(new_opt)
        if bool(state["optical_mode"]) == new_opt:
            return
        state["optical_mode"] = new_opt
        tiers = list(get_visible_tape_tiers(new_opt))
        state["visible_tiers"] = tiers
        if state["tape_type"] not in tiers:
            set_tape_type("type_ii")
        state["syncing"] = True
        try:
            tape_dd.set_model(Gtk.StringList.new([TAPE_TIER_SHORT_LABELS[k] for k in tiers]))
            tape_dd.set_selected(tiers.index(state["tape_type"]))
        finally:
            state["syncing"] = False
        _update_policy_ui(repopulate_models=True)

    def _on_preset_dd(*_a: Any) -> None:
        if state["syncing"]:
            return
        pk = _current_preset_key()
        if pk == state["preset_key"]:
            if not pk:
                return
            if pk in PRESET_ORDER:
                p = NBSC_PRESETS[pk]
                if (
                    int(state["width"]) == int(p.width)
                    and int(state["height"]) == int(p.height)
                    and abs(float(state["target_fps"]) - float(p.fps)) < 1e-6
                    and int(state["channels"]) == int(p.channels)
                ):
                    return
        if pk and pk in PRESET_ORDER:
            p = NBSC_PRESETS[pk]
            state["preset_key"] = pk
            state["width"] = int(p.width)
            state["height"] = int(p.height)
            state["target_fps"] = float(p.fps)
            state["channels"] = int(p.channels)
        else:
            state["preset_key"] = ""
        _update_policy_ui(repopulate_models=False)

    def _on_freeform_geom_changed(*_a: Any) -> None:
        if state["syncing"]:
            return
        state["width"] = int(round(width_spin.get_value()))
        state["height"] = int(round(height_spin.get_value()))
        state["target_fps"] = round(float(fps_spin.get_value()), 2)
        state["preset_key"] = ""
        state["syncing"] = True
        try:
            _select_dropdown_index(nbsc_preset_dd, "preset", 0)
        finally:
            state["syncing"] = False
        _update_policy_ui(repopulate_models=False)

    def _on_bw_spin_changed(*_a: Any) -> None:
        if state["syncing"]:
            return
        lo = float(bw_low_spin.get_value())
        hi = float(bw_high_spin.get_value())
        if hi <= lo + 500.0:
            hi = lo + 500.0
        state["bw_low_hz"] = round(lo, 1)
        state["bw_high_hz"] = round(hi, 1)
        state["bw_custom"] = True
        _update_policy_ui(repopulate_models=True)

    def _on_vbi_dd(*_a: Any) -> None:
        if state["syncing"]:
            return
        idx = int(vbi_dd.get_selected())
        if state.get("vbi_dd_is_movie", False):
            if 0 <= idx < len(MOVIE_AUDIO_ORDER):
                new_ma = MOVIE_AUDIO_ORDER[idx]
                if new_ma == state["movie_audio_mode"]:
                    return
                state["movie_audio_mode"] = new_ma
                _update_policy_ui(repopulate_models=False)
        elif 0 <= idx < len(vbi_keys):
            new_vk = vbi_keys[idx]
            if new_vk == state["vbi_key"]:
                return
            state["vbi_key"] = new_vk
            _update_policy_ui(repopulate_models=True)

    def _on_spin_changed(*_a: Any) -> None:
        if state["syncing"]:
            return
        _update_policy_ui(repopulate_models=False)

    def _on_override_chk_toggled(*_a: Any) -> None:
        if state["syncing"]:
            return
        set_override(bool(override_chk.get_active()))

    def _on_movie_mode_toggled(*_a: Any) -> None:
        if state["syncing"]:
            return
        is_on = bool(movie_mode_chk.get_active())
        was_on = bool(state.get("prev_movie_mode", False))
        state["prev_movie_mode"] = is_on
        if is_on:
            state["syncing"] = True
            try:
                movie_mode_v2_chk.set_active(False)
                if not was_on:
                    autocrop_chk.set_active(True)
                    if not state["override"] and int(round(porch_spin.get_value())) < 5:
                        porch_spin.set_value(5.0)
            finally:
                state["syncing"] = False
        _update_policy_ui(repopulate_models=True)

    def _on_movie_mode_v2_toggled(*_a: Any) -> None:
        if state["syncing"]:
            return
        if bool(movie_mode_v2_chk.get_active()):
            state["syncing"] = True
            try:
                movie_mode_chk.set_active(False)
                state["prev_movie_mode"] = False
            finally:
                state["syncing"] = False
        _update_policy_ui(repopulate_models=True)

    def _on_movie_res_dd(*_a: Any) -> None:
        if state["syncing"]:
            return
        idx = int(movie_res_dd.get_selected())
        new_res = MOVIE_RES_ORDER[idx] if 0 <= idx < len(MOVIE_RES_ORDER) else "auto"
        if new_res == state["movie_res_mode"]:
            return
        state["movie_res_mode"] = new_res
        _update_policy_ui(repopulate_models=False)

    def _on_movie_v2_transport_dd(*_a: Any) -> None:
        if state["syncing"]:
            return
        idx = int(movie_v2_transport_dd.get_selected())
        new_t = (
            MOVIE_V2_TRANSPORT_ORDER[idx]
            if 0 <= idx < len(MOVIE_V2_TRANSPORT_ORDER)
            else MOVIE_V2_TRANSPORT_DEFAULT
        )
        if new_t == state["movie_v2_transport"]:
            return
        state["movie_v2_transport"] = new_t
        _update_policy_ui(repopulate_models=False)

    def _update_wav_tag_hint(*_a: Any) -> None:
        sel_w = _selected_wav()
        if not sel_w:
            wav_tags_lbl.set_text("")
            return
        hints = resolve_decoder_hints_from_tags(sel_w)
        if hints.get("is_vault"):
            wav_tags_lbl.set_text(f"Vault Tags Auto-Detected: {hints['summary']}")
        else:
            wav_tags_lbl.set_text("Standard .wav -- N2 FSK / V1 framing will be auto-detected.")

    def refresh_media() -> None:
        prev_src = _selected_src_media()
        prev_wav = _selected_wav()

        media, videos, images = _discover_source_media(app)
        state["media"] = media
        state["videos"] = videos
        state["images"] = images
        src_labels = [
            f"[{_media_kind_tag(p)}] {os.path.basename(p)} ({os.path.getsize(p):,} B)"
            for p in media
        ]
        src_dd.set_model(Gtk.StringList.new(src_labels))
        if prev_src and prev_src in media:
            src_dd.set_selected(media.index(prev_src))
        elif media:
            src_dd.set_selected(0)

        wavs = _discover_nbsc_decode_wavs(app)
        state["wavs"] = wavs
        wav_labels = [format_vault_display_label(w) for w in wavs]
        nbsc_wav_dd.set_model(Gtk.StringList.new(wav_labels))
        if prev_wav and prev_wav in wavs:
            nbsc_wav_dd.set_selected(wavs.index(prev_wav))
        elif wavs:
            nbsc_wav_dd.set_selected(0)
        _update_wav_tag_hint()
        _schedule_source_frame_fetch()

    src_dd.connect("notify::selected", lambda *_: _schedule_source_frame_fetch())
    adv_expander.connect("notify::expanded", _ensure_movie_audio_dropdown_synced)
    nbsc_color_chk.connect("toggled", _on_spin_changed)
    autocrop_chk.connect("toggled", _on_spin_changed)
    autorot_chk.connect("toggled", _on_spin_changed)
    override_chk.connect("toggled", _on_override_chk_toggled)
    movie_mode_chk.connect("toggled", _on_movie_mode_toggled)
    movie_mode_v2_chk.connect("toggled", _on_movie_mode_v2_toggled)
    movie_v2_transport_dd.connect("notify::selected", _on_movie_v2_transport_dd)
    movie_v2_auto_chk.connect("toggled", _on_spin_changed)
    movie_ch2_chk.connect("toggled", _on_spin_changed)
    movie_restore_dar_chk.connect("toggled", _on_spin_changed)
    sig_ids["movie_res"] = movie_res_dd.connect("notify::selected", _on_movie_res_dd)
    nbsc_sim_dd.connect("notify::selected", _on_spin_changed)
    nbsc_mode_dd.connect("notify::selected", _on_spin_changed)
    max_dur_spin.connect("value-changed", _on_spin_changed)
    nbsc_wav_dd.connect("notify::selected", _update_wav_tag_hint)

    def sync_from_calibration(prof: CalibrationProfile) -> None:
        if prof is None:
            return
        tk_key = normalize_tape_tier(getattr(prof, "tape_type", "type_i"))
        state["tape_type"] = tk_key
        if not state["bw_custom"]:
            def_lo, def_hi = get_default_bandwidth_hz(tk_key)
            state["bw_low_hz"] = def_lo
            state["bw_high_hz"] = def_hi
        state["syncing"] = True
        try:
            if tk_key in state["visible_tiers"]:
                tape_dd.set_selected(state["visible_tiers"].index(tk_key))
            enc_m = getattr(prof, "encoding_target_mode", "hifi")
            if enc_m in nbsc_mode_keys:
                nbsc_mode_dd.set_selected(nbsc_mode_keys.index(enc_m))
        finally:
            state["syncing"] = False
        _update_policy_ui(repopulate_models=True)

    sig_ids["tape"] = tape_dd.connect("notify::selected", _on_tape_dd)
    btn_mode_vbi.connect("clicked", lambda *_: (set_audio_mode("vbi_video_first"), set_status("Audio Mode: Video-First (VBI Digital Audio)")))
    btn_mode_split.connect("clicked", lambda *_: (set_audio_mode("channel_split_music_first"), set_status("Audio Mode: Music-First (Channel Split L/R)")))
    btn_ch_mono.connect("clicked", lambda *_: set_channels(1))
    btn_ch_stereo.connect("clicked", lambda *_: set_channels(2))
    width_spin.connect("value-changed", _on_freeform_geom_changed)
    height_spin.connect("value-changed", _on_freeform_geom_changed)
    fps_spin.connect("value-changed", _on_freeform_geom_changed)
    bw_low_spin.connect("value-changed", _on_bw_spin_changed)
    bw_high_spin.connect("value-changed", _on_bw_spin_changed)
    btn_match_tier_bw.connect("clicked", match_tier_bandwidth)
    btn_reset_defaults.connect("clicked", reset_to_defaults)
    sig_ids["preset"] = nbsc_preset_dd.connect("notify::selected", _on_preset_dd)
    sig_ids["vbi"] = vbi_dd.connect("notify::selected", _on_vbi_dd)
    hs_spin.connect("value-changed", _on_spin_changed)
    porch_spin.connect("value-changed", _on_spin_changed)
    cap_db_spin.connect("value-changed", _on_spin_changed)
    btn_fix_safe.connect("clicked", select_safe_preset)

    def _launch_gtk_encode(*, ticket: Optional[Any] = None, tape_type_override: Optional[str] = None) -> None:
        eff_tape_type = tape_type_override or state["tape_type"]
        if tape_type_override and tape_type_override != state["tape_type"]:
            set_tape_type(tape_type_override)
        _persist_current_prefs()
        is_mov_v2 = bool(movie_mode_v2_chk.get_active())
        is_mov = bool(movie_mode_chk.get_active()) and (not is_mov_v2)
        eff_w, eff_h = (
            _resolve_movie_eval_geom(eff_tape_type)[:2]
            if is_mov
            else (int(state["width"]), int(state["height"]))
        )
        bridge.encode_video_nbsc(
            _selected_src_media(),
            preset=state["preset_key"] or "r10_standard",
            color=bool(nbsc_color_chk.get_active()),
            tape_sim_profile=_current_sim_key(),
            encoding_mode=_current_enc_mode(),
            tape_type=eff_tape_type,
            audio_mode=state["audio_mode"],
            hs_samples=int(round(hs_spin.get_value())),
            porch_samples=int(round(porch_spin.get_value())),
            vbi_audio_key=_current_vbi_key(),
            audio_cap_db=float(cap_db_spin.get_value()),
            override_empirical_limits=bool(state["override"]),
            auto_crop_black_bars=bool(autocrop_chk.get_active()),
            auto_rotate_vertical=bool(autorot_chk.get_active()),
            max_duration_sec=_max_duration_opt(),
            custom_width=eff_w,
            custom_height=eff_h,
            target_fps=float(state["target_fps"]),
            channels=int(state["channels"]),
            bw_low_hz=float(state["bw_low_hz"]),
            bw_high_hz=float(state["bw_high_hz"]),
            movie_mode=is_mov,
            movie_detail_ch2=bool(is_mov and movie_ch2_chk.get_active()),
            movie_res_mode=str(state["movie_res_mode"]),
            movie_audio_mode=str(state["movie_audio_mode"]),
            movie_mode_v2=is_mov_v2,
            movie_v2_transport=resolve_gui_movie_v2_transport(
                state["movie_v2_transport"],
                auto_director=bool(movie_v2_auto_chk.get_active()),
            ),
            ticket=ticket,
        )

    def _on_click_encode(*_a: Any) -> None:
        _launch_gtk_encode()

    def _on_click_encode_to_disc(*_a: Any) -> None:
        from Reely_Core.ui.gui_optical_disc import _probe_drive_and_media

        src_p = _selected_src_media()
        if not src_p or not os.path.isfile(src_p):
            set_status("Select a valid video or image before Encode to Disc.")
            return
        dev = str(bridge.settings.get("cd_device", "") or "").strip()
        be_key = str(bridge.settings.get("cd_burner_backend", "auto") or "auto")
        spd = int(bridge.settings.get("cd_write_speed", 4) or 4)
        settle = int(bridge.settings.get("cd_burn_settle_sec", 10) or 10)
        _drives, media = _probe_drive_and_media(dev)
        rw_blank = bool(media and media.get("needs_blank"))
        msg = (
            f"Encode '{os.path.basename(src_p)}' using CD AUDIO (44.1 kHz) Red Book profile, "
            f"wait {settle}s for OS file finalization, and burn via '{be_key}' @ {spd}x ({dev or 'Auto-detect'})?"
        )
        if rw_blank:
            msg += f"\n\n[!] Disc is not blank ({media.get('disc_type')}). Quick-blank CD-RW will erase existing tracks."

        dlg = Gtk.Window(title="Confirm NBSC+ Encode to Optical Disc", transient_for=parent_window, modal=True)
        dlg.set_default_size(460, 220)
        dbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        dbox.set_margin_top(14)
        dbox.set_margin_bottom(14)
        dbox.set_margin_start(14)
        dbox.set_margin_end(14)
        dlbl = Gtk.Label(label=msg, xalign=0)
        dlbl.set_wrap(True)
        dbox.append(dlbl)
        rw_chk = Gtk.CheckButton(label="Confirm quick-blank CD-RW before burning (destructive)")
        rw_chk.set_visible(rw_blank)
        dbox.append(rw_chk)
        brow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        brow.set_halign(Gtk.Align.END)
        cb_btn = Gtk.Button(label="Cancel")
        cb_btn.add_css_class("secondary-btn")
        ok_btn = Gtk.Button(label="Confirm Encode & Burn")
        ok_btn.add_css_class("action-btn")
        ok_btn.set_sensitive(not rw_blank)
        if rw_blank:
            rw_chk.connect("toggled", lambda b: ok_btn.set_sensitive(bool(b.get_active())))
        cb_btn.connect("clicked", lambda _b: dlg.close())

        def _commit_disc(_b) -> None:
            blank_ok = bool(rw_chk.get_active()) if rw_blank else False
            dlg.close()
            if not bool(state["optical_mode"]):
                set_optical_mode(True)
            tkt = bridge.register_encode_ticket("nbsc", os.path.basename(src_p))
            _launch_gtk_encode(ticket=tkt, tape_type_override="cd_audio")
            bridge.queue_optical_burn(
                [{"ticket": tkt, "label": os.path.basename(src_p), "category": "nbsc"}],
                category="nbsc",
                blank_rw_confirmed=blank_ok,
            )

        ok_btn.connect("clicked", _commit_disc)
        brow.append(cb_btn)
        brow.append(ok_btn)
        dbox.append(brow)
        dlg.set_child(dbox)
        dlg.present()

    def _on_click_crush_nbsc(*_a: Any) -> None:
        _persist_current_prefs()
        is_mov_v2 = bool(movie_mode_v2_chk.get_active())
        is_mov = bool(movie_mode_chk.get_active()) and (not is_mov_v2)
        eff_w, eff_h = (
            _resolve_movie_eval_geom(state["tape_type"])[:2]
            if is_mov
            else (int(state["width"]), int(state["height"]))
        )
        bridge.crush_video(
            _selected_src_video(),
            get_profile_key(),
            force_monochrome=False,
            auto_nbsc=True,
            nbsc_preset=state["preset_key"] or "r10_standard",
            nbsc_color=bool(nbsc_color_chk.get_active()),
            nbsc_encoding_mode=_current_enc_mode(),
            nbsc_tape_type=state["tape_type"],
            nbsc_audio_mode=state["audio_mode"],
            nbsc_hs_samples=int(round(hs_spin.get_value())),
            nbsc_porch_samples=int(round(porch_spin.get_value())),
            nbsc_vbi_audio_key=_current_vbi_key(),
            nbsc_audio_cap_db=float(cap_db_spin.get_value()),
            nbsc_override_limits=bool(state["override"]),
            nbsc_auto_crop=bool(autocrop_chk.get_active()),
            nbsc_auto_rotate_vertical=bool(autorot_chk.get_active()),
            nbsc_max_duration_sec=_max_duration_opt(),
            nbsc_width=eff_w,
            nbsc_height=eff_h,
            nbsc_fps=float(state["target_fps"]),
            nbsc_channels=int(state["channels"]),
            nbsc_bw_low_hz=float(state["bw_low_hz"]),
            nbsc_bw_high_hz=float(state["bw_high_hz"]),
            nbsc_movie_mode=is_mov,
            nbsc_movie_detail_ch2=bool(is_mov and movie_ch2_chk.get_active()),
            nbsc_movie_res_mode=str(state["movie_res_mode"]),
            nbsc_movie_audio_mode=str(state["movie_audio_mode"]),
            nbsc_movie_mode_v2=is_mov_v2,
            nbsc_movie_v2_transport=resolve_gui_movie_v2_transport(
                state["movie_v2_transport"],
                auto_director=bool(movie_v2_auto_chk.get_active()),
            ),
        )

    btn_nbsc_encode.connect("clicked", _on_click_encode)
    btn_nbsc_encode_disc.connect("clicked", _on_click_encode_to_disc)
    btn_crush_nbsc.connect("clicked", _on_click_crush_nbsc)
    btn_nbsc_decode.connect(
        "clicked",
        lambda *_: bridge.decode_nbsc_wav(
            _selected_wav(),
            movie_restore_dar=bool(movie_restore_dar_chk.get_active()),
        ),
    )
    btn_nbsc_full_swipe.connect("clicked", lambda *_: bridge.decode_optical_disc_tracks("nbsc"))

    def _emit_io_log(msg: str) -> None:
        if append_log is not None:
            append_log(msg)

    def _refresh_after_io() -> None:
        refresh_media()
        if refresh_global_cb is not None:
            refresh_global_cb()

    def _on_nbsc_import_media(*_: Any) -> None:
        def _done(copied: List[str], errors: List[Tuple[str, str]]) -> None:
            _refresh_after_io()
            if copied:
                first_rp = os.path.realpath(copied[0])
                for idx_m, cand in enumerate(state.get("media", [])):
                    if os.path.realpath(cand) == first_rp:
                        src_dd.set_selected(idx_m)
                        break
                names = ", ".join(os.path.basename(p) for p in copied)
                set_status(f"Imported {len(copied)} media file(s): {names}")
                _emit_io_log(f"\n[IMPORT] Added to Convert/: {names}\n")
            elif errors:
                set_status(f"Media import failed: {errors[0][1]}")

        run_packet_import_flow(
            parent_window,
            title="Import Source Video or Image (NBSC+)",
            convert_root=app.to_convert_dir,
            allowed_subdirs=("Video", "Images"),
            fallback_subdir="Video",
            filters=[
                (
                    "Video & Image Files",
                    ["*.mp4", "*.mkv", "*.avi", "*.mov", "*.webm", "*.png", "*.jpg", "*.jpeg", "*.bmp", "*.webp", "*.gif"],
                )
            ],
            multiple=True,
            on_done=_done,
        )

    def _on_nbsc_import_wav(*_: Any) -> None:
        def _done(copied: List[str], errors: List[Tuple[str, str]]) -> None:
            _refresh_after_io()
            if copied:
                first_rp = os.path.realpath(copied[0])
                for idx_w, cand in enumerate(state.get("wavs", [])):
                    if os.path.realpath(cand) == first_rp:
                        nbsc_wav_dd.set_selected(idx_w)
                        break
                names = ", ".join(os.path.basename(p) for p in copied)
                set_status(f"Imported {len(copied)} NBSC+ WAV file(s): {names}")
                _emit_io_log(f"\n[IMPORT] Added to Convert/Loop_folder/: {names}\n")
            elif errors:
                set_status(f"WAV import failed: {errors[0][1]}")

        run_packet_import_flow(
            parent_window,
            title="Import NBSC+ Cassette WAV",
            dest_dir=app.received_dir,
            filters=[("Cassette WAV / NBSC+ Vault", ["*.wav", "*.wav.*", "*.NBSC_plus*"])],
            multiple=True,
            on_done=_done,
        )

    def _on_nbsc_export_wav(*_: Any) -> None:
        target = _selected_wav()
        if not target or not os.path.isfile(target):
            target = find_latest_file_in_dirs(
                [getattr(app, "export_videos_dir", ""), app.export_dir, app.received_dir],
                (".wav",),
            ) or ""
        if not target or not os.path.isfile(target):
            set_status("No NBSC+ WAV file found to export.")
            return
        open_gtk4_export_dialog(
            parent_window,
            src_path=target,
            title="Export Playable NBSC+ WAV",
            clean_nbsc_name=True,
            filters=[("WAV Audio", ["*.wav"])],
            on_exported=lambda dst: (
                set_status(f"Exported playable WAV -> {dst}"),
                _emit_io_log(f"\n[EXPORT] Playable WAV saved: {dst}\n"),
            ),
            on_error=lambda err: set_status(f"WAV export failed: {err}"),
        )

    def _on_nbsc_export_mp4(*_: Any) -> None:
        sel_wav = _selected_wav()
        search_dirs = [
            getattr(app, "formatted_video_dir", ""),
            app.converted_dir,
            getattr(app, "export_videos_dir", ""),
            app.export_dir,
        ]
        target = None
        if sel_wav:
            stem = strip_vault_suffix(os.path.basename(sel_wav))
            if stem:
                target = find_latest_file_in_dirs(search_dirs, (".mp4",), contains_any=(stem,))
        if not target:
            target = find_latest_file_in_dirs(search_dirs, (".mp4",))
        if not target or not os.path.isfile(target):
            set_status("No decoded or processed .mp4 file found to export.")
            return
        open_gtk4_export_dialog(
            parent_window,
            src_path=target,
            title="Export NBSC+ MP4 Video",
            clean_nbsc_name=False,
            filters=[("MP4 Video", ["*.mp4"])],
            on_exported=lambda dst: (
                set_status(f"Exported MP4 -> {dst}"),
                _emit_io_log(f"\n[EXPORT] MP4 saved: {dst}\n"),
            ),
            on_error=lambda err: set_status(f"MP4 export failed: {err}"),
        )

    btn_nbsc_imp_media.connect("clicked", _on_nbsc_import_media)
    btn_nbsc_imp_wav.connect("clicked", _on_nbsc_import_wav)
    btn_nbsc_exp_wav.connect("clicked", _on_nbsc_export_wav)
    btn_nbsc_exp_mp4.connect("clicked", _on_nbsc_export_mp4)

    state["booting"] = True
    try:
        _update_policy_ui(repopulate_models=True, save_prefs=False)
        _ensure_movie_audio_dropdown_synced()
    finally:
        state["booting"] = False
    refresh_media()
    stack.add_named(scroll, "video_encode")

    return {
        "refresh_media": refresh_media,
        "set_override": set_override,
        "set_optical_mode": set_optical_mode,
        "set_tape_type": set_tape_type,
        "set_audio_mode": set_audio_mode,
        "set_preset": set_preset,
        "set_resolution": set_resolution,
        "set_target_fps": set_target_fps,
        "set_channels": set_channels,
        "set_bandwidth": set_bandwidth,
        "match_tier_bandwidth": match_tier_bandwidth,
        "reset_to_defaults": reset_to_defaults,
        "sync_from_calibration": sync_from_calibration,
        "select_safe_preset": select_safe_preset,
        "get_state": lambda: {
            "tape_type": state["tape_type"],
            "audio_mode": state["audio_mode"],
            "preset_key": state["preset_key"],
            "width": int(state["width"]),
            "height": int(state["height"]),
            "target_fps": float(state["target_fps"]),
            "achievable_fps": float((state.get("last_physics") or {}).get("encoded_fps", state["target_fps"])),
            "bw_sustained_fps": float((state.get("last_physics") or {}).get("bw_sustained_fps", state["target_fps"])),
            "channels": int(state["channels"]),
            "bw_low_hz": float(state["bw_low_hz"]),
            "bw_high_hz": float(state["bw_high_hz"]),
            "bw_custom": bool(state["bw_custom"]),
            "vbi_key": state["vbi_key"],
            "override": state["override"],
            "color": bool(nbsc_color_chk.get_active()),
            "tape_sim_profile": _current_sim_key(),
            "auto_crop_black_bars": bool(autocrop_chk.get_active()),
            "auto_rotate_vertical": bool(autorot_chk.get_active()),
            "max_duration_sec": _max_duration_opt(),
            "movie_mode": bool(movie_mode_chk.get_active()),
            "movie_mode_v2": bool(movie_mode_v2_chk.get_active()),
            "movie_v2_transport": str(state["movie_v2_transport"]),
            "movie_v2_auto_director": bool(movie_v2_auto_chk.get_active()),
            "movie_detail_ch2": bool(movie_ch2_chk.get_active()),
            "movie_res_mode": str(state["movie_res_mode"]),
            "movie_restore_dar": bool(movie_restore_dar_chk.get_active()),
            "movie_audio_mode": str(state["movie_audio_mode"]),
            "vbi_dd_label": vbi_lbl_gtk.get_text(),
            "vbi_dd_sensitive": bool(vbi_dd.get_sensitive()),
            "vbi_dd_items": [
                vbi_dd.get_model().get_string(i)
                for i in range(vbi_dd.get_model().get_n_items())
            ],
            "adv_expanded": bool(adv_expander.get_expanded()),
            "mode_vbi_sensitive": bool(btn_mode_vbi.get_sensitive()),
            "mode_split_sensitive": bool(btn_mode_split.get_sensitive()),
            "encode_sensitive": bool(btn_nbsc_encode.get_sensitive()),
            "warn_visible": bool(warn_box.get_visible()),
            "advisory_visible": bool(advisory_lbl.get_visible()),
            "advisory_warnings": list(state.get("last_advisory", [])),
            "physics_text": physics_lbl.get_text(),
            "cap_badge_text": cap_badge_lbl.get_text(),
            "preview_dims": state["preview_dims"],
            "preview_box_req": preview_card.get_size_request(),
            "preview_canvas_req": (preview_canvas.get_content_width(), preview_canvas.get_content_height()),
            "preset_labels": [
                nbsc_preset_dd.get_model().get_string(i)
                for i in range(nbsc_preset_dd.get_model().get_n_items())
            ],
        },
        "widgets": {
            "movie_mode_chk": movie_mode_chk,
            "movie_mode_v2_chk": movie_mode_v2_chk,
            "movie_v2_transport_dd": movie_v2_transport_dd,
            "movie_v2_auto_chk": movie_v2_auto_chk,
            "movie_ch2_chk": movie_ch2_chk,
            "vbi_dd": vbi_dd,
            "vbi_lbl": vbi_lbl_gtk,
            "adv_expander": adv_expander,
            "btn_mode_vbi": btn_mode_vbi,
            "btn_mode_split": btn_mode_split,
            "movie_audio_hint_lbl": movie_audio_hint_lbl,
        },
    }


# ---------------------------------------------------------------------
# Standard Library Tkinter NBSC+ Video Encoding Page Builder
# ---------------------------------------------------------------------

def build_tk_video_encoding_page(
    *,
    app: Any,
    bridge: Any,
    parent_page: Any,
    make_tk_section_header: Callable[[Any, str, str], None],
    make_tk_ribbon: Callable[..., Any],
    get_profile_key: Callable[[], str],
    set_status: Callable[[str], None],
    parent_window: Any = None,
    append_log: Optional[Callable[[str], None]] = None,
    refresh_global_cb: Optional[Callable[[], None]] = None,
    initial_override: bool = False,
    bg_input: str = "#16161a",
    fg_main: str = "#f5f5f7",
    fg_muted: str = "#a1a1aa",
    accent: str = "#b91c1c",
) -> Dict[str, Any]:
    """Build the Tkinter NBSC+ Video Encoding workspace page."""
    import tkinter as tk
    from tkinter import ttk

    init_prof = CalibrationManager.load()
    cal_tier_key = normalize_tape_tier(init_prof.tape_type)
    saved_prefs, loaded_from_disk = load_nbsc_encode_prefs(app, fallback_tape_type=cal_tier_key)
    init_opt_mode_tk = bool(getattr(bridge, "settings", {}).get("cd_optical_mode", False))
    init_visible_tiers_tk = list(get_visible_tape_tiers(init_opt_mode_tk))
    init_tier_key = normalize_tape_tier(saved_prefs.get("tape_type", cal_tier_key))
    if init_tier_key not in init_visible_tiers_tk:
        init_tier_key = "type_ii"
    init_tier = get_tier_limits(init_tier_key)
    all_preset_objs = [NBSC_PRESETS[k] for k in PRESET_ORDER]

    eff_init_override = (
        bool(saved_prefs.get("override_empirical_limits", False) or initial_override)
        if loaded_from_disk
        else bool(initial_override)
    )
    init_preset_key = str(saved_prefs.get("preset_key", "") or "")
    if init_preset_key and init_preset_key not in PRESET_ORDER:
        init_preset_key = ""
    init_movie_res_tk = str(saved_prefs.get("movie_res_mode", "auto") or "auto").strip().lower()
    if init_movie_res_tk not in MOVIE_RES_ORDER:
        init_movie_res_tk = "auto"

    state: Dict[str, Any] = {
        "optical_mode": init_opt_mode_tk,
        "visible_tiers": init_visible_tiers_tk,
        "tape_type": init_tier_key,
        "audio_mode": str(saved_prefs.get("audio_mode", "vbi_video_first")),
        "preset_key": init_preset_key,
        "vbi_key": str(saved_prefs.get("vbi_audio_key", init_tier.default_vbi_key)),
        "bw_custom": bool(saved_prefs.get("bw_custom", False)),
        "override": eff_init_override,
        "movie_res_mode": init_movie_res_tk,
        "movie_audio_mode": normalize_movie_audio_mode(saved_prefs.get("movie_audio_mode", MOVIE_AUDIO_DEFAULT)),
        "movie_v2_transport": normalize_movie_v2_transport(saved_prefs.get("movie_v2_transport", MOVIE_V2_TRANSPORT_DEFAULT)),
        "vbi_dd_is_movie": False,
        "prev_movie_mode": bool(saved_prefs.get("movie_mode", False)),
        "last_physics": {},
        "last_advisory": [],
        "media": [],
        "videos": [],
        "images": [],
        "wavs": [],
        "syncing": False,
        "booting": False,
    }

    make_tk_section_header(parent_page, "Video Encoding -- NBSC+ Analog Cassette Workspace", "video_encode")

    top_status_row = ttk.Frame(parent_page, style="Card.TFrame")
    top_status_row.pack(fill="x", pady=(2, 8))
    ttk.Label(
        top_status_row,
        text="Freeform [Resolution] [FPS] [Channels] & [Low–High Hz] deck bandwidth with live physics.",
        style="Muted.TLabel",
    ).pack(side="left")
    badge_var = tk.StringVar(value="[EMPIRICAL CAPS: ACTIVE]")
    tk_cap_badge = tk.Label(
        top_status_row,
        textvariable=badge_var,
        bg="#064e3b",
        fg="#6ee7b7",
        padx=8,
        pady=2,
        font=("Sans", 8, "bold"),
    )
    tk_cap_badge.pack(side="right")

    SUB_BG = "#101014"
    SUB_BORDER = "#26262e"
    SUB_DIVIDER = "#22171b"
    SUB_TITLE_FG = "#fca5a5"
    PHYS_BG = "#14141a"
    PHYS_BORDER = "#2b1a1f"

    def _make_tk_section_box(
        title: str,
        *,
        pad_top: int = 8,
        pad_bottom: int = 4,
    ) -> Tuple[Any, Any]:
        box = tk.Frame(
            parent_page,
            bg=SUB_BG,
            highlightbackground=SUB_BORDER,
            highlightthickness=1,
            padx=12,
            pady=9,
        )
        box.pack(fill="x", pady=(pad_top, pad_bottom))
        hdr_row = tk.Frame(box, bg=SUB_BG)
        hdr_row.pack(fill="x", pady=(0, 5))
        tk.Label(
            hdr_row,
            text=title,
            bg=SUB_BG,
            fg=SUB_TITLE_FG,
            font=("Sans", 9, "bold"),
            anchor="w",
        ).pack(side="left")
        tk.Frame(box, bg=SUB_DIVIDER, height=1).pack(fill="x", pady=(0, 8))
        return box, hdr_row

    def _tk_sub_lbl(
        parent_w: Any,
        *,
        text: str = "",
        textvariable: Any = None,
        muted: bool = False,
        bold: bool = False,
        wraplength: Optional[int] = None,
        bg_override: Optional[str] = None,
        fg_override: Optional[str] = None,
    ) -> Any:
        lbl_kw: Dict[str, Any] = {
            "bg": bg_override or SUB_BG,
            "fg": fg_override or (fg_muted if muted else fg_main),
            "font": ("Sans", 9, "bold") if bold else ("Sans", 9),
            "anchor": "w",
        }
        if textvariable is not None:
            lbl_kw["textvariable"] = textvariable
        else:
            lbl_kw["text"] = text
        if wraplength is not None:
            lbl_kw["wraplength"] = wraplength
            lbl_kw["justify"] = "left"
        return tk.Label(parent_w, **lbl_kw)

    src_box, src_box_hdr = _make_tk_section_box("Source Media & Tape Profile", pad_top=4, pad_bottom=6)
    btn_open_out = ttk.Button(src_box_hdr, text="Open Output Folder", style="Secondary.TButton")
    btn_open_out.pack(side="right", padx=(8, 0))
    btn_refresh_media = ttk.Button(src_box_hdr, text="Refresh Convert/", style="Secondary.TButton")
    btn_refresh_media.pack(side="right", padx=(8, 0))
    btn_imp_media = ttk.Button(src_box_hdr, text="Import Media...", style="Secondary.TButton")
    btn_imp_media.pack(side="right", padx=(8, 0))

    _tk_sub_lbl(src_box, text="Source Video / Image in 'Convert/':", muted=True).pack(anchor="w", pady=(0, 4))
    src_list = tk.Listbox(
        src_box, height=4, bg=bg_input, fg=fg_main,
        selectbackground=accent, selectforeground="#ffffff", relief="flat",
    )
    src_list.pack(fill="x", pady=(0, 8))

    tape_label_to_key = {TAPE_TIER_SHORT_LABELS[k]: k for k in ALL_TAPE_TIER_ORDER}
    tape_key_to_label = {k: TAPE_TIER_SHORT_LABELS[k] for k in ALL_TAPE_TIER_ORDER}
    vbi_keys = tuple(item[0] for item in VBI_AUDIO_OPTIONS)

    row_tier = tk.Frame(src_box, bg=SUB_BG)
    row_tier.pack(fill="x", pady=(2, 6))
    _tk_sub_lbl(row_tier, text="Tape Type:").pack(side="left", padx=(0, 6))
    tape_var = tk.StringVar(value=tape_key_to_label[init_tier_key])
    tape_combo = ttk.Combobox(
        row_tier, textvariable=tape_var,
        values=[TAPE_TIER_SHORT_LABELS[k] for k in state["visible_tiers"]],
        state="readonly", width=22,
    )
    tape_combo.pack(side="left", padx=(0, 14))

    _tk_spin_kw: Dict[str, Any] = {
        "bg": bg_input,
        "fg": fg_main,
        "insertbackground": fg_main,
        "buttonbackground": "#27272e",
        "disabledbackground": "#141418",
        "disabledforeground": "#71717a",
        "readonlybackground": bg_input,
        "selectbackground": "#b91c1c",
        "selectforeground": "#ffffff",
        "relief": "flat",
        "bd": 0,
        "highlightthickness": 1,
        "highlightbackground": "#33333a",
        "highlightcolor": "#dc2626",
    }

    _tk_sub_lbl(row_tier, text="Audio Mode:").pack(side="left", padx=(0, 6))
    btn_mode_vbi = tk.Button(
        row_tier,
        text=AUDIO_MUX_LABELS["vbi_video_first"],
        bg=accent,
        fg="#ffffff",
        activebackground="#dc2626",
        activeforeground="#ffffff",
        cursor="hand2",
        relief="flat",
        bd=0,
        highlightthickness=0,
        padx=10,
        pady=3,
    )
    btn_mode_vbi.pack(side="left", padx=(0, 6))
    btn_mode_split = tk.Button(
        row_tier,
        text=AUDIO_MUX_LABELS["channel_split_music_first"],
        bg="#1c1c22",
        fg=fg_muted,
        activebackground="#dc2626",
        activeforeground="#ffffff",
        cursor="hand2",
        relief="flat",
        bd=0,
        highlightthickness=0,
        padx=10,
        pady=3,
    )
    btn_mode_split.pack(side="left", padx=(0, 12))
    btn_reset_tk = ttk.Button(row_tier, text="Reset Defaults", style="Secondary.TButton")
    btn_reset_tk.pack(side="right")

    tier_summary_var = tk.StringVar(value="")
    _tk_sub_lbl(src_box, textvariable=tier_summary_var, muted=True, wraplength=760).pack(anchor="w", pady=(4, 2))

    # Ribbon Box 2: Geometry, Bandwidth & Live Physics
    geo_box, _geo_hdr = _make_tk_section_box("Geometry, Bandwidth & Live Physics", pad_top=6, pad_bottom=6)

    # Freeform [Width] x [Height] | [Target FPS] | [Channels]
    row_free = tk.Frame(geo_box, bg=SUB_BG)
    row_free.pack(fill="x", pady=(2, 8))
    _tk_sub_lbl(row_free, text="Width:").pack(side="left", padx=(0, 4))
    width_var = tk.IntVar(value=int(saved_prefs.get("width", 80)))
    width_spin_tk = tk.Spinbox(row_free, from_=32, to=384, increment=8, textvariable=width_var, width=5, **_tk_spin_kw)
    width_spin_tk.pack(side="left", padx=(0, 12))

    _tk_sub_lbl(row_free, text="Height:").pack(side="left", padx=(0, 4))
    height_var = tk.IntVar(value=int(saved_prefs.get("height", 60)))
    height_spin_tk = tk.Spinbox(row_free, from_=24, to=320, increment=4, textvariable=height_var, width=5, **_tk_spin_kw)
    height_spin_tk.pack(side="left", padx=(0, 14))

    _tk_sub_lbl(row_free, text="Target FPS:").pack(side="left", padx=(0, 4))
    fps_var = tk.DoubleVar(value=float(saved_prefs.get("target_fps", 15.0)))
    fps_spin_tk = tk.Spinbox(row_free, from_=0.5, to=30.0, increment=1.0, textvariable=fps_var, width=5, **_tk_spin_kw)
    fps_spin_tk.pack(side="left", padx=(0, 14))

    _tk_sub_lbl(row_free, text="Channels:").pack(side="left", padx=(0, 6))
    ch_var = tk.StringVar(value="Stereo" if int(saved_prefs.get("channels", 1)) >= 2 else "Mono")
    ch_combo = ttk.Combobox(row_free, textvariable=ch_var, values=["Mono", "Stereo"], state="readonly", width=8)
    ch_combo.pack(side="left", padx=(0, 14))

    override_var = tk.BooleanVar(value=eff_init_override)
    override_chk_tk = ttk.Checkbutton(row_free, text="Override Limits", style="Sub.TCheckbutton", variable=override_var)
    override_chk_tk.pack(side="left")

    # Bandwidth Range [Low Hz] – [High Hz]
    row_bw = tk.Frame(geo_box, bg=SUB_BG)
    row_bw.pack(fill="x", pady=(2, 10))
    def_lo0, def_hi0 = get_default_bandwidth_hz(init_tier_key)
    _tk_sub_lbl(row_bw, text="Low Hz:").pack(side="left", padx=(0, 4))
    bw_lo_var = tk.IntVar(value=int(round(float(saved_prefs.get("bw_low_hz", def_lo0)))))
    bw_lo_spin_tk = tk.Spinbox(row_bw, from_=10, to=400, increment=5, textvariable=bw_lo_var, width=5, **_tk_spin_kw)
    bw_lo_spin_tk.pack(side="left", padx=(0, 12))

    _tk_sub_lbl(row_bw, text="High Hz:").pack(side="left", padx=(0, 4))
    bw_hi_var = tk.IntVar(value=int(round(float(saved_prefs.get("bw_high_hz", def_hi0)))))
    bw_hi_spin_tk = tk.Spinbox(row_bw, from_=2000, to=22000, increment=250, textvariable=bw_hi_var, width=6, **_tk_spin_kw)
    bw_hi_spin_tk.pack(side="left", padx=(0, 12))

    btn_match_bw_tk = ttk.Button(row_bw, text="Match Tier", style="Secondary.TButton")
    btn_match_bw_tk.pack(side="left", padx=(0, 12))

    bw_ref_var = tk.StringVar(value=format_default_bandwidth_label(init_tier_key))
    _tk_sub_lbl(row_bw, textvariable=bw_ref_var, muted=True).pack(side="left")

    # Inset Live Physics readout with clear 14 px vertical breathing room before Quick-Fill Preset
    physics_box = tk.Frame(
        geo_box,
        bg=PHYS_BG,
        highlightbackground=PHYS_BORDER,
        highlightthickness=1,
        padx=10,
        pady=7,
    )
    physics_box.pack(fill="x", pady=(9, 14))
    physics_var = tk.StringVar(value="")
    _tk_sub_lbl(
        physics_box,
        textvariable=physics_var,
        bold=True,
        wraplength=740,
        bg_override=PHYS_BG,
        fg_override="#f4f4f6",
    ).pack(anchor="w")
    advisory_var = tk.StringVar(value="")
    _tk_sub_lbl(
        physics_box,
        textvariable=advisory_var,
        muted=True,
        wraplength=740,
        bg_override=PHYS_BG,
    ).pack(anchor="w", pady=(3, 0))

    # Optional Quick-Fill Preset + Video Flags
    row_preset = tk.Frame(geo_box, bg=SUB_BG)
    row_preset.pack(fill="x", pady=(0, 2))
    _tk_sub_lbl(row_preset, text="Quick-Fill Preset (Optional):").pack(side="left", padx=(0, 8))
    preset_var = tk.StringVar(value="")
    preset_combo = ttk.Combobox(row_preset, textvariable=preset_var, values=[], state="readonly", width=36)
    preset_combo.pack(side="left", padx=(0, 14))
    color_var = tk.BooleanVar(value=bool(saved_prefs.get("color", True)))
    color_chk_tk = ttk.Checkbutton(row_preset, text="NTSC Color", style="Sub.TCheckbutton", variable=color_var)
    color_chk_tk.pack(side="left", padx=(0, 10))
    autocrop_var = tk.BooleanVar(value=bool(saved_prefs.get("auto_crop_black_bars", False)))
    autocrop_chk_tk = ttk.Checkbutton(row_preset, text="Auto-Crop", style="Sub.TCheckbutton", variable=autocrop_var)
    autocrop_chk_tk.pack(side="left", padx=(0, 10))
    autorot_var = tk.BooleanVar(value=bool(saved_prefs.get("auto_rotate_vertical", True)))
    autorot_chk_tk = ttk.Checkbutton(row_preset, text="Auto-Rotate 9:16", style="Sub.TCheckbutton", variable=autorot_var)
    autorot_chk_tk.pack(side="left")

    # Ribbon Box 3: Additional Settings (Movie Mode, Sync & VBI/FDM Audio)
    add_box, _add_hdr = _make_tk_section_box("Additional Settings", pad_top=6, pad_bottom=6)

    row_movie = tk.Frame(add_box, bg=SUB_BG)
    row_movie.pack(fill="x", pady=(2, 8))
    movie_mode_var = tk.BooleanVar(value=bool(saved_prefs.get("movie_mode", False)))
    movie_mode_chk_tk = ttk.Checkbutton(
        row_movie,
        text="Movie Mode (Lookahead + ROI Checkerboard)",
        style="Sub.TCheckbutton",
        variable=movie_mode_var,
    )
    movie_mode_chk_tk.pack(side="left", padx=(0, 12))
    movie_mode_v2_var = tk.BooleanVar(value=bool(saved_prefs.get("movie_mode_v2", False)))
    movie_mode_v2_chk_tk = ttk.Checkbutton(
        row_movie,
        text="Movie Mode v2",
        style="Sub.TCheckbutton",
        variable=movie_mode_v2_var,
    )
    movie_mode_v2_chk_tk.pack(side="left", padx=(0, 12))
    movie_ch2_var = tk.BooleanVar(value=bool(saved_prefs.get("movie_detail_ch2", False)))
    movie_ch2_chk_tk = ttk.Checkbutton(
        row_movie,
        text="Ch2 Extra Detail (Silent / Hi-Res)",
        style="Sub.TCheckbutton",
        variable=movie_ch2_var,
    )
    movie_ch2_chk_tk.pack(side="left", padx=(0, 12))
    movie_ch2_chk_tk.configure(state="normal" if movie_mode_var.get() else "disabled")
    movie_restore_dar_var = tk.BooleanVar(value=bool(saved_prefs.get("movie_restore_dar", True)))
    movie_restore_dar_chk_tk = ttk.Checkbutton(
        row_movie,
        text="Restore DAR on Decode (Bicubic Vertical)",
        style="Sub.TCheckbutton",
        variable=movie_restore_dar_var,
    )
    movie_restore_dar_chk_tk.pack(side="left")

    row_movie_res = tk.Frame(add_box, bg=SUB_BG)
    row_movie_res.pack(fill="x", pady=(2, 8))
    _tk_sub_lbl(row_movie_res, text="Movie Resolution:").pack(side="left", padx=(0, 8))
    movie_res_var = tk.StringVar(value=MOVIE_RES_LABELS[state["movie_res_mode"]])
    movie_res_combo = ttk.Combobox(
        row_movie_res,
        textvariable=movie_res_var,
        values=[MOVIE_RES_LABELS[k] for k in MOVIE_RES_ORDER],
        state="readonly" if movie_mode_var.get() else "disabled",
        width=42,
    )
    movie_res_combo.pack(side="left")

    row_movie_v2 = tk.Frame(add_box, bg=SUB_BG)
    row_movie_v2.pack(fill="x", pady=(2, 8))
    _tk_sub_lbl(row_movie_v2, text="Movie v2 Mode:").pack(side="left", padx=(0, 8))
    movie_v2_transport_var = tk.StringVar(
        value=MOVIE_V2_TRANSPORT_LABELS[state["movie_v2_transport"]]
    )
    movie_v2_transport_combo = ttk.Combobox(
        row_movie_v2,
        textvariable=movie_v2_transport_var,
        values=[MOVIE_V2_TRANSPORT_LABELS[k] for k in MOVIE_V2_TRANSPORT_ORDER],
        state="readonly" if movie_mode_v2_var.get() else "disabled",
        width=36,
    )
    movie_v2_transport_combo.pack(side="left", padx=(0, 12))
    movie_v2_auto_var = tk.BooleanVar(value=bool(saved_prefs.get("movie_v2_auto_director", False)))
    movie_v2_auto_chk_tk = ttk.Checkbutton(
        row_movie_v2,
        text="Auto-Director (Adaptive Swaps)",
        style="Sub.TCheckbutton",
        variable=movie_v2_auto_var,
    )
    movie_v2_auto_chk_tk.pack(side="left")
    movie_v2_auto_chk_tk.configure(state="normal" if movie_mode_v2_var.get() else "disabled")

    row_sync = tk.Frame(add_box, bg=SUB_BG)
    row_sync.pack(fill="x", pady=(2, 8))
    _tk_sub_lbl(row_sync, text="Tape Sim:").pack(side="left", padx=(0, 6))
    sim_var = tk.StringVar(value=str(saved_prefs.get("tape_sim_profile", "clean")))
    sim_combo = ttk.Combobox(row_sync, textvariable=sim_var, values=list(TAPE_SIM_PROFILES), state="readonly", width=20)
    sim_combo.pack(side="left", padx=(0, 14))
    _tk_sub_lbl(row_sync, text="Target:").pack(side="left", padx=(0, 6))
    mode_var = tk.StringVar(
        value=str(saved_prefs.get("encoding_mode", init_prof.encoding_target_mode if init_prof.encoding_target_mode in ENCODING_MODE_KEYS else init_tier.default_encoding_mode))
    )
    mode_combo = ttk.Combobox(row_sync, textvariable=mode_var, values=list(ENCODING_MODE_KEYS), state="readonly", width=11)
    mode_combo.pack(side="left", padx=(0, 14))

    _tk_sub_lbl(row_sync, text="H-Sync:").pack(side="left", padx=(0, 4))
    hs_var = tk.IntVar(value=int(saved_prefs.get("hs_samples", init_tier.default_hs_samples)))
    hs_spin = tk.Spinbox(row_sync, from_=init_tier.min_hs_samples, to=30, increment=2, textvariable=hs_var, width=4, **_tk_spin_kw)
    hs_spin.pack(side="left", padx=(0, 12))

    _tk_sub_lbl(row_sync, text="Porch:").pack(side="left", padx=(0, 4))
    porch_var = tk.IntVar(value=int(saved_prefs.get("porch_samples", init_tier.default_porch_samples)))
    porch_spin = tk.Spinbox(row_sync, from_=init_tier.min_porch_samples, to=15, increment=1, textvariable=porch_var, width=4, **_tk_spin_kw)
    porch_spin.pack(side="left")

    row_audio = tk.Frame(add_box, bg=SUB_BG)
    row_audio.pack(fill="x", pady=(2, 2))
    init_mov_tk = bool(movie_mode_var.get())
    init_mov_ch2_tk = bool(init_mov_tk and movie_ch2_var.get())
    vbi_lbl_tk = _tk_sub_lbl(
        row_audio,
        text="Movie Audio (FDM):" if init_mov_tk else "VBI Audio:",
    )
    vbi_lbl_tk.pack(side="left", padx=(0, 6))
    init_vbi_vals_tk = (
        [MOVIE_AUDIO_LABELS[k] for k in MOVIE_AUDIO_ORDER]
        if init_mov_tk
        else _format_vbi_labels(init_tier_key, eff_init_override)
    )
    state["vbi_dd_is_movie"] = init_mov_tk
    state["vbi_dd_labels"] = tuple(init_vbi_vals_tk)
    vbi_var = tk.StringVar(value="")
    vbi_combo = ttk.Combobox(
        row_audio,
        textvariable=vbi_var,
        values=init_vbi_vals_tk,
        state=(
            ("disabled" if init_mov_ch2_tk else "readonly")
            if init_mov_tk
            else ("readonly" if state["audio_mode"] == "vbi_video_first" else "disabled")
        ),
        width=44,
    )
    if init_mov_tk:
        vbi_combo.current(MOVIE_AUDIO_ORDER.index(state["movie_audio_mode"]))
    else:
        vbi_combo.current(vbi_keys.index(state["vbi_key"]) if state["vbi_key"] in vbi_keys else 0)
    vbi_combo.pack(side="left", padx=(0, 14))
    _tk_sub_lbl(row_audio, text="Audio Cap (dB):").pack(side="left", padx=(0, 4))
    cap_db_var = tk.IntVar(value=int(round(float(saved_prefs.get("audio_cap_db", init_tier.audio_cap_db)))))
    cap_spin = tk.Spinbox(row_audio, from_=-24, to=int(round(init_tier.audio_cap_db)), increment=1, textvariable=cap_db_var, width=4, **_tk_spin_kw)
    cap_spin.pack(side="left", padx=(0, 14))
    _tk_sub_lbl(row_audio, text="Max Dur (s, 0=Full):").pack(side="left", padx=(0, 4))
    max_dur_var = tk.IntVar(value=int(saved_prefs.get("max_duration_sec", 0) or 0))
    max_dur_spin_tk = tk.Spinbox(row_audio, from_=0, to=7200, increment=5, textvariable=max_dur_var, width=5, **_tk_spin_kw)
    max_dur_spin_tk.pack(side="left")

    def _safe_tk_int(var: Any, default: int) -> int:
        try:
            return int(var.get())
        except Exception:
            return int(default)

    def _safe_tk_float(var: Any, default: float) -> float:
        try:
            return float(var.get())
        except Exception:
            return float(default)

    def _tk_max_duration_opt() -> Optional[float]:
        val = _safe_tk_float(max_dur_var, 0.0)
        return None if val <= 0.0 else val

    def _tk_channels_int() -> int:
        return 2 if ch_var.get().strip().lower() == "stereo" else 1

    warn_var = tk.StringVar(value="")
    warn_lbl = ttk.Label(parent_page, textvariable=warn_var, style="Muted.TLabel", wraplength=760)
    warn_lbl.pack(anchor="w", pady=(6, 4))

    ribbon = make_tk_ribbon(parent_page)
    btn_encode = ttk.Button(ribbon, text="Encode -> NBSC+ WAV")
    btn_encode.pack(side="left", padx=(0, 10), pady=(4, 4))
    btn_encode_disc = ttk.Button(ribbon, text="Encode to Disc", style="Secondary.TButton")
    if bool(state["optical_mode"]):
        btn_encode_disc.pack(side="left", padx=(0, 10), pady=(4, 4))
    btn_crush_nbsc = ttk.Button(ribbon, text="10-Stage Crush -> NBSC+", style="Secondary.TButton")
    btn_crush_nbsc.pack(side="left", padx=(0, 10), pady=(4, 4))
    btn_fix_safe = ttk.Button(ribbon, text="Use Safe Preset", style="Secondary.TButton")
    btn_fix_safe.pack(side="left", pady=(4, 4))

    # Ribbon Box 4: Decode & Export NBSC+ WAV
    dec_box, _dec_hdr = _make_tk_section_box("Decode & Export NBSC+ WAV", pad_top=8, pad_bottom=4)

    wav_row = tk.Frame(dec_box, bg=SUB_BG)
    wav_row.pack(fill="x", pady=(2, 8))
    _tk_sub_lbl(wav_row, text="Decode NBSC+ WAV:").pack(side="left", padx=(0, 8))
    wav_var = tk.StringVar(value="")
    wav_combo = ttk.Combobox(wav_row, textvariable=wav_var, values=[], state="readonly", width=44)
    wav_combo.pack(side="left", fill="x", expand=True, padx=(0, 10))
    btn_decode = ttk.Button(wav_row, text="Decode -> .mp4", style="Secondary.TButton")
    btn_decode.pack(side="left")

    dec_io_row = tk.Frame(dec_box, bg=SUB_BG)
    dec_io_row.pack(fill="x", pady=(2, 6))
    btn_imp_wav = ttk.Button(dec_io_row, text="Import WAV...", style="Secondary.TButton")
    btn_imp_wav.pack(side="left", padx=(0, 8))
    btn_exp_wav = ttk.Button(dec_io_row, text="Export Playable .wav...", style="Secondary.TButton")
    btn_exp_wav.pack(side="left", padx=(0, 8))
    btn_exp_mp4 = ttk.Button(dec_io_row, text="Export Decoded .mp4...", style="Secondary.TButton")
    btn_exp_mp4.pack(side="left", padx=(0, 8))
    btn_open_fmt = ttk.Button(dec_io_row, text="Open Formatted Folder", style="Secondary.TButton")
    btn_open_fmt.pack(side="left", padx=(0, 8))
    btn_full_swipe_tk = ttk.Button(dec_io_row, text="Full Disc Swipe (NBSC+)", style="Secondary.TButton")
    if bool(state["optical_mode"]):
        btn_full_swipe_tk.pack(side="left")

    wav_hint_var = tk.StringVar(value="")
    _tk_sub_lbl(dec_box, textvariable=wav_hint_var, muted=True, wraplength=760).pack(anchor="w", pady=(4, 2))

    def _tk_combo_index(combo: Any, var: Any, values: Sequence[str]) -> int:
        try:
            idx = int(combo.current())
            if 0 <= idx < len(values):
                return idx
        except Exception:
            pass
        val = str(var.get() or "")
        for i, item in enumerate(values):
            if str(item) == val:
                return i
        return -1

    def _selected_src_media() -> str:
        sel = src_list.curselection()
        media = state.get("media", [])
        if sel and 0 <= sel[0] < len(media):
            return media[sel[0]]
        return media[0] if media else ""

    def _selected_src_video() -> str:
        sel = _selected_src_media()
        if sel and VideoCrusher.is_video_file(sel):
            return sel
        vids = state.get("videos", [])
        return vids[0] if vids else ""

    def _selected_wav() -> str:
        wavs = state.get("wavs", [])
        try:
            idx = int(wav_combo.current())
        except Exception:
            idx = -1
        if 0 <= idx < len(wavs):
            return wavs[idx]
        lbl_now = str(wav_var.get() or "")
        if lbl_now and wavs:
            for w in wavs:
                if format_vault_display_label(w) == lbl_now:
                    return w
        return wavs[0] if wavs else ""

    def _persist_tk_prefs() -> None:
        if state.get("booting"):
            return
        save_nbsc_encode_prefs(
            {
                "preset_key": state["preset_key"],
                "width": _safe_tk_int(width_var, 80),
                "height": _safe_tk_int(height_var, 60),
                "target_fps": _safe_tk_float(fps_var, 15.0),
                "channels": _tk_channels_int(),
                "tape_type": state["tape_type"],
                "audio_mode": state["audio_mode"],
                "vbi_audio_key": state["vbi_key"],
                "bw_low_hz": _safe_tk_float(bw_lo_var, def_lo0),
                "bw_high_hz": _safe_tk_float(bw_hi_var, def_hi0),
                "bw_custom": bool(state["bw_custom"]),
                "hs_samples": _safe_tk_int(hs_var, 10),
                "porch_samples": _safe_tk_int(porch_var, 6),
                "audio_cap_db": _safe_tk_float(cap_db_var, -12.0),
                "encoding_mode": mode_var.get(),
                "color": bool(color_var.get()),
                "auto_crop_black_bars": bool(autocrop_var.get()),
                "auto_rotate_vertical": bool(autorot_var.get()),
                "tape_sim_profile": sim_var.get(),
                "override_empirical_limits": bool(state["override"]),
                "max_duration_sec": _safe_tk_int(max_dur_var, 0),
                "movie_mode": bool(movie_mode_var.get()),
                "movie_mode_v2": bool(movie_mode_v2_var.get()),
                "movie_v2_transport": str(state["movie_v2_transport"]),
                "movie_v2_auto_director": bool(movie_v2_auto_var.get()),
                "movie_detail_ch2": bool(movie_ch2_var.get()),
                "movie_res_mode": str(state["movie_res_mode"]),
                "movie_restore_dar": bool(movie_restore_dar_var.get()),
                "movie_audio_mode": str(state["movie_audio_mode"]),
            },
            app,
        )

    def _update_policy_ui(repopulate: bool = False, save_prefs: bool = True) -> None:
        if state["syncing"]:
            return
        state["syncing"] = True
        try:
            tk_key = state["tape_type"]
            a_mode = state["audio_mode"]
            override = bool(state["override"])
            tier = get_tier_limits(tk_key)
            override_var.set(override)

            if override:
                badge_var.set("[CAPS BYPASSED (EXPERIMENTAL)]")
                tk_cap_badge.configure(bg="#272014", fg="#fbbf24")
            else:
                badge_var.set("[EMPIRICAL CAPS: ACTIVE]")
                tk_cap_badge.configure(bg="#064e3b", fg="#6ee7b7")

            is_mov_on = bool(movie_mode_var.get())
            is_mov_ch2 = bool(is_mov_on and movie_ch2_var.get())

            btn_mode_vbi.configure(state="disabled" if is_mov_on else "normal")
            btn_mode_split.configure(state="disabled" if is_mov_on else "normal")
            if a_mode == "vbi_video_first":
                btn_mode_vbi.configure(bg=accent, fg="#ffffff")
                btn_mode_split.configure(bg="#1c1c22", fg=fg_muted)
            else:
                btn_mode_vbi.configure(bg="#1c1c22", fg=fg_muted)
                btn_mode_split.configure(bg=accent, fg="#ffffff")

            tier_summary_var.set(format_tier_summary(tk_key, audio_mode=a_mode, override_limits=override))
            bw_ref_var.set(format_default_bandwidth_label(tk_key))

            min_hs = 4 if override else tier.min_hs_samples
            min_porch = 2 if override else tier.min_porch_samples
            max_db = 0 if override else int(round(tier.audio_cap_db))
            hs_spin.configure(from_=min_hs, to=30)
            porch_spin.configure(from_=min_porch, to=15)
            cap_spin.configure(from_=-24, to=max_db)
            hs_val = max(min_hs, min(30, _safe_tk_int(hs_var, tier.default_hs_samples)))
            porch_val = max(min_porch, min(15, _safe_tk_int(porch_var, tier.default_porch_samples)))
            cap_val = max(-24, min(max_db, _safe_tk_int(cap_db_var, int(round(tier.audio_cap_db)))))
            hs_var.set(hs_val)
            porch_var.set(porch_val)
            cap_db_var.set(cap_val)

            if is_mov_on:
                vbi_lbl_tk.configure(text="Movie Audio (FDM):")
                vbi_combo.configure(state="disabled" if is_mov_ch2 else "readonly")
                ma_vals = tuple(MOVIE_AUDIO_LABELS[k] for k in MOVIE_AUDIO_ORDER)
                if state.get("vbi_dd_labels") != ma_vals:
                    vbi_combo["values"] = list(ma_vals)
                    state["vbi_dd_labels"] = ma_vals
                cur_ma = normalize_movie_audio_mode(state["movie_audio_mode"])
                state["movie_audio_mode"] = cur_ma
                ma_idx = MOVIE_AUDIO_ORDER.index(cur_ma)
                if vbi_combo.current() != ma_idx:
                    vbi_combo.current(ma_idx)
                state["vbi_dd_is_movie"] = True
            else:
                vbi_lbl_tk.configure(text="VBI Audio:")
                vbi_combo.configure(state="readonly" if a_mode == "vbi_video_first" else "disabled")
                v_labels = tuple(_format_vbi_labels(tk_key, override))
                if state.get("vbi_dd_labels") != v_labels:
                    vbi_combo["values"] = list(v_labels)
                    state["vbi_dd_labels"] = v_labels
                v_idx = vbi_keys.index(state["vbi_key"]) if state["vbi_key"] in vbi_keys else 0
                if vbi_combo.current() != v_idx:
                    vbi_combo.current(v_idx)
                state["vbi_dd_is_movie"] = False

            eff_bw_lo = _safe_tk_float(bw_lo_var, def_lo0)
            eff_bw_hi = _safe_tk_float(bw_hi_var, def_hi0)
            if repopulate:
                p_labels = _format_preset_labels(
                    tk_key,
                    a_mode,
                    override,
                    vbi_audio_key=state["vbi_key"],
                    bw_low_hz=eff_bw_lo,
                    bw_high_hz=eff_bw_hi,
                )
                preset_combo["values"] = p_labels
                p_idx = (PRESET_ORDER.index(state["preset_key"]) + 1) if state["preset_key"] in PRESET_ORDER else 0
                preset_combo.current(p_idx)

            is_mov_dar = bool(movie_restore_dar_var.get())
            is_mov_custom = bool(state["movie_res_mode"] == "custom")
            if is_mov_on:
                autocrop_var.set(True)
                autocrop_chk_tk.configure(state="disabled")
            else:
                autocrop_chk_tk.configure(state="normal")
            movie_ch2_chk_tk.configure(state="normal" if is_mov_on else "disabled")
            movie_res_combo.configure(state="readonly" if is_mov_on else "disabled")
            is_mov_v2_tk = bool(movie_mode_v2_var.get())
            movie_v2_transport_combo.configure(state="readonly" if is_mov_v2_tk else "disabled")
            movie_v2_auto_chk_tk.configure(state="normal" if is_mov_v2_tk else "disabled")
            width_spin_tk.configure(state="normal" if ((not is_mov_v2_tk) and ((not is_mov_on) or is_mov_custom)) else "disabled")
            height_spin_tk.configure(state="normal" if ((not is_mov_v2_tk) and ((not is_mov_on) or is_mov_custom)) else "disabled")
            fps_spin_tk.configure(state="disabled" if is_mov_v2_tk else "normal")
            ch_combo.configure(state="disabled" if is_mov_v2_tk else "readonly")

            cur_w = _safe_tk_int(width_var, 80)
            cur_h = _safe_tk_int(height_var, 60)
            if is_mov_on:
                if not override and porch_val < 5:
                    porch_val = 5
                    porch_var.set(5)
                eff_w, eff_h, eff_scope = resolve_movie_resolution(
                    state["movie_res_mode"],
                    16,
                    9,
                    tape_type=tk_key,
                    custom_w=cur_w,
                    custom_h=cur_h,
                )
            else:
                eff_w, eff_h, eff_scope = cur_w, cur_h, False

            eval_res = evaluate_freeform_encode_config(
                width=eff_w,
                height=eff_h,
                target_fps=_safe_tk_float(fps_var, 15.0),
                channels=_tk_channels_int(),
                color=bool(color_var.get()),
                tape_type=tk_key,
                audio_mode=a_mode,
                hs_samples=hs_val,
                porch_samples=porch_val,
                vbi_audio_key=state["vbi_key"],
                audio_cap_db=float(cap_val),
                bw_low_hz=eff_bw_lo,
                bw_high_hz=eff_bw_hi,
                encoding_mode=mode_var.get(),
                override_limits=override,
                movie_mode=is_mov_on,
                movie_detail_ch2=is_mov_ch2,
                movie_restore_dar=is_mov_dar,
                movie_cinemascope=eff_scope,
                movie_audio_mode=state["movie_audio_mode"],
            )
            phys = eval_res["physics"]
            state["last_advisory"] = list(eval_res["advisory_warnings"])
            if bool(movie_mode_v2_var.get()):
                phys = dict(phys)
                phys.update(
                    _format_movie_v2_physics_summary(
                        tk_key,
                        movie_v2_transport=state["movie_v2_transport"],
                        auto_director=bool(movie_v2_auto_var.get()),
                    )
                )
                state["last_physics"] = phys
                physics_var.set(f"LIVE PHYSICS: {phys['summary']}")
                advisory_var.set("")
                warn_var.set("")
                btn_encode.configure(state="normal")
                btn_crush_nbsc.configure(state="normal")
            else:
                state["last_physics"] = phys
                physics_var.set(f"LIVE PHYSICS: {phys['summary']}")
                advisory_var.set(" | ".join(eval_res["advisory_warnings"]))

                if not eval_res["allowed"]:
                    warn_var.set("Empirical Limit Exceeded: " + " ".join(eval_res["violations"]))
                    btn_encode.configure(state="disabled")
                    btn_crush_nbsc.configure(state="disabled")
                elif eval_res["warnings"]:
                    warn_var.set(" | ".join(eval_res["warnings"]))
                    btn_encode.configure(state="normal")
                    btn_crush_nbsc.configure(state="normal")
                else:
                    warn_var.set("")
                    btn_encode.configure(state="normal")
                    btn_crush_nbsc.configure(state="normal")
        finally:
            state["syncing"] = False
        if save_prefs:
            _persist_tk_prefs()

    def set_tape_type(tape_type: str) -> None:
        tk_key = normalize_tape_tier(tape_type)
        if tk_key not in state["visible_tiers"]:
            tk_key = "type_ii" if "type_ii" in state["visible_tiers"] else state["visible_tiers"][0]
        state["tape_type"] = tk_key
        tier = get_tier_limits(tk_key)
        tape_var.set(tape_key_to_label[tk_key])
        if not state["bw_custom"]:
            def_lo, def_hi = get_default_bandwidth_hz(tk_key)
            bw_lo_var.set(int(round(def_lo)))
            bw_hi_var.set(int(round(def_hi)))
        hs_var.set(tier.default_hs_samples)
        porch_var.set(tier.default_porch_samples)
        cap_db_var.set(int(round(tier.audio_cap_db)))
        state["vbi_key"] = tier.default_vbi_key
        mode_var.set(tier.default_encoding_mode)
        _update_policy_ui(repopulate=True)

    def set_audio_mode(audio_mode: str) -> None:
        state["audio_mode"] = audio_mode if audio_mode in AUDIO_MUX_KEYS else "vbi_video_first"
        _update_policy_ui(repopulate=True)

    def set_override(enabled: bool) -> None:
        new_val = bool(enabled)
        if state["override"] == new_val:
            return
        state["override"] = new_val
        _sync_bridge_override(bridge, new_val)
        _update_policy_ui(repopulate=True)

    def set_preset(preset_key: str) -> None:
        if preset_key and preset_key in PRESET_ORDER:
            p = NBSC_PRESETS[preset_key]
            state["preset_key"] = preset_key
            width_var.set(int(p.width))
            height_var.set(int(p.height))
            fps_var.set(float(p.fps))
            ch_var.set("Stereo" if int(p.channels) >= 2 else "Mono")
        else:
            state["preset_key"] = ""
        _update_policy_ui(repopulate=True)

    def select_safe_preset() -> None:
        safe_pk = recommend_safe_preset(all_preset_objs, state["tape_type"], audio_mode=state["audio_mode"])
        tier = get_tier_limits(state["tape_type"])
        p = NBSC_PRESETS[safe_pk]
        state["preset_key"] = safe_pk
        width_var.set(int(p.width))
        height_var.set(int(p.height))
        fps_var.set(float(p.fps))
        ch_var.set("Mono" if state["audio_mode"] == "channel_split_music_first" else ("Stereo" if int(p.channels) >= 2 else "Mono"))
        state["vbi_key"] = tier.default_vbi_key
        hs_var.set(tier.default_hs_samples)
        porch_var.set(tier.default_porch_samples)
        cap_db_var.set(int(round(tier.audio_cap_db)))
        _update_policy_ui(repopulate=True)
        set_status(f"Applied safe config ({p.width}x{p.height}).")

    def reset_to_defaults_tk() -> None:
        prof = CalibrationManager.load()
        defs = reset_nbsc_encode_prefs(app, fallback_tape_type=normalize_tape_tier(prof.tape_type))
        state["tape_type"] = defs["tape_type"]
        state["audio_mode"] = defs["audio_mode"]
        state["preset_key"] = ""
        state["vbi_key"] = defs["vbi_audio_key"]
        state["bw_custom"] = False
        state["override"] = bool(defs["override_empirical_limits"])
        _sync_bridge_override(bridge, state["override"])
        tape_var.set(tape_key_to_label[state["tape_type"]])
        width_var.set(int(defs["width"]))
        height_var.set(int(defs["height"]))
        fps_var.set(float(defs["target_fps"]))
        ch_var.set("Stereo" if int(defs["channels"]) >= 2 else "Mono")
        bw_lo_var.set(int(round(defs["bw_low_hz"])))
        bw_hi_var.set(int(round(defs["bw_high_hz"])))
        color_var.set(bool(defs["color"]))
        autocrop_var.set(bool(defs["auto_crop_black_bars"]))
        autorot_var.set(bool(defs["auto_rotate_vertical"]))
        movie_mode_var.set(bool(defs["movie_mode"]))
        movie_mode_v2_var.set(bool(defs.get("movie_mode_v2", False)))
        movie_ch2_var.set(bool(defs["movie_detail_ch2"]))
        state["movie_res_mode"] = str(defs.get("movie_res_mode", "auto") or "auto")
        if state["movie_res_mode"] not in MOVIE_RES_ORDER:
            state["movie_res_mode"] = "auto"
        state["movie_audio_mode"] = normalize_movie_audio_mode(defs.get("movie_audio_mode", MOVIE_AUDIO_DEFAULT))
        state["movie_v2_transport"] = normalize_movie_v2_transport(defs.get("movie_v2_transport", MOVIE_V2_TRANSPORT_DEFAULT))
        state["prev_movie_mode"] = bool(defs["movie_mode"])
        movie_res_var.set(MOVIE_RES_LABELS[state["movie_res_mode"]])
        movie_v2_transport_var.set(MOVIE_V2_TRANSPORT_LABELS[state["movie_v2_transport"]])
        movie_v2_auto_var.set(bool(defs.get("movie_v2_auto_director", False)))
        movie_restore_dar_var.set(bool(defs.get("movie_restore_dar", True)))
        sim_var.set(defs["tape_sim_profile"])
        mode_var.set(defs["encoding_mode"])
        hs_var.set(int(defs["hs_samples"]))
        porch_var.set(int(defs["porch_samples"]))
        cap_db_var.set(int(round(defs["audio_cap_db"])))
        max_dur_var.set(int(defs["max_duration_sec"]))
        _update_policy_ui(repopulate=True)
        set_status("NBSC+ Video Encoding preferences reset to defaults.")

    def _match_bw_tk() -> None:
        def_lo, def_hi = get_default_bandwidth_hz(state["tape_type"])
        state["bw_custom"] = False
        bw_lo_var.set(int(round(def_lo)))
        bw_hi_var.set(int(round(def_hi)))
        _update_policy_ui(repopulate=True)

    def refresh_media() -> None:
        prev_src = _selected_src_media() if src_list.curselection() else ""
        media, videos, images = _discover_source_media(app)
        state["media"] = media
        state["videos"] = videos
        state["images"] = images
        src_list.delete(0, "end")
        for p in media:
            tag = _media_kind_tag(p)
            src_list.insert("end", f"[{tag}] {os.path.basename(p)} ({os.path.getsize(p):,} B)")
        if prev_src and prev_src in media:
            src_list.selection_set(media.index(prev_src))
        elif media:
            src_list.selection_set(0)

        prev_wav = _selected_wav() if wav_combo.current() >= 0 else ""
        wavs = _discover_nbsc_decode_wavs(app)
        state["wavs"] = wavs
        wav_combo["values"] = [format_vault_display_label(w) for w in wavs]
        if prev_wav and prev_wav in wavs:
            wav_combo.current(wavs.index(prev_wav))
        elif wavs:
            wav_combo.current(0)
        else:
            wav_var.set("")

        _on_tk_wav_sel(None)

    def _on_tk_wav_sel(_e: Any) -> None:
        sel_w = _selected_wav()
        if not sel_w:
            wav_hint_var.set("")
            return
        hints = resolve_decoder_hints_from_tags(sel_w)
        wav_hint_var.set(
            f"Vault Tags Auto-Detected: {hints['summary']}"
            if hints.get("is_vault")
            else "Standard .wav -- N2 FSK / V1 framing will be auto-detected."
        )

    wav_combo.bind("<<ComboboxSelected>>", _on_tk_wav_sel)

    def sync_from_calibration(prof: CalibrationProfile) -> None:
        if prof is None:
            return
        tk_key = normalize_tape_tier(getattr(prof, "tape_type", "type_i"))
        state["tape_type"] = tk_key
        tape_var.set(tape_key_to_label[tk_key])
        if not state["bw_custom"]:
            def_lo, def_hi = get_default_bandwidth_hz(tk_key)
            bw_lo_var.set(int(round(def_lo)))
            bw_hi_var.set(int(round(def_hi)))
        enc_m = getattr(prof, "encoding_target_mode", "hifi")
        if enc_m in ENCODING_MODE_KEYS:
            mode_var.set(enc_m)
        _update_policy_ui(repopulate=True)

    def _on_tk_tape_sel(_e: Any) -> None:
        tk_key = tape_label_to_key.get(tape_var.get())
        tiers = state["visible_tiers"]
        if tk_key is None or tk_key not in tiers:
            idx = _tk_combo_index(tape_combo, tape_var, [TAPE_TIER_SHORT_LABELS[k] for k in tiers])
            tk_key = tiers[idx] if 0 <= idx < len(tiers) else "type_i"
        set_tape_type(tk_key)

    def set_optical_mode(enabled: bool) -> None:
        new_opt = bool(enabled)
        if new_opt:
            btn_encode_disc.pack(side="left", padx=(0, 10), pady=(4, 4), before=btn_crush_nbsc)
            btn_full_swipe_tk.pack(side="left")
        else:
            btn_encode_disc.pack_forget()
            btn_full_swipe_tk.pack_forget()
        if bool(state["optical_mode"]) == new_opt:
            return
        state["optical_mode"] = new_opt
        tiers = list(get_visible_tape_tiers(new_opt))
        state["visible_tiers"] = tiers
        tape_combo.configure(values=[TAPE_TIER_SHORT_LABELS[k] for k in tiers])
        if state["tape_type"] not in tiers:
            set_tape_type("type_ii")
        else:
            tape_var.set(tape_key_to_label[state["tape_type"]])
            _update_policy_ui(repopulate=True)

    tape_combo.bind("<<ComboboxSelected>>", _on_tk_tape_sel)
    btn_mode_vbi.configure(command=lambda: set_audio_mode("vbi_video_first"))
    btn_mode_split.configure(command=lambda: set_audio_mode("channel_split_music_first"))
    btn_reset_tk.configure(command=reset_to_defaults_tk)
    btn_match_bw_tk.configure(command=_match_bw_tk)

    def _on_tk_freeform(*_a: Any) -> None:
        if state["syncing"]:
            return
        state["preset_key"] = ""
        preset_combo.current(0)
        _update_policy_ui(repopulate=False)

    def _on_tk_bw(*_a: Any) -> None:
        if state["syncing"]:
            return
        state["bw_custom"] = True
        _update_policy_ui(repopulate=True)

    def _on_tk_preset(_e: Any) -> None:
        if state["syncing"]:
            return
        vals = list(preset_combo["values"] or [])
        idx = _tk_combo_index(preset_combo, preset_var, vals)
        if 1 <= idx <= len(PRESET_ORDER):
            set_preset(PRESET_ORDER[idx - 1])
        else:
            state["preset_key"] = ""
            _update_policy_ui(repopulate=False)

    def _on_tk_vbi(_e: Any) -> None:
        if state["syncing"]:
            return
        vals = list(vbi_combo["values"] or [])
        idx = _tk_combo_index(vbi_combo, vbi_var, vals)
        if state.get("vbi_dd_is_movie", False):
            if 0 <= idx < len(MOVIE_AUDIO_ORDER):
                state["movie_audio_mode"] = MOVIE_AUDIO_ORDER[idx]
                _update_policy_ui(repopulate=False)
        elif 0 <= idx < len(vbi_keys):
            state["vbi_key"] = vbi_keys[idx]
            _update_policy_ui(repopulate=True)

    def _on_tk_movie_mode_changed(*_a: Any) -> None:
        if state["syncing"]:
            return
        is_on = bool(movie_mode_var.get())
        was_on = bool(state.get("prev_movie_mode", False))
        state["prev_movie_mode"] = is_on
        if is_on:
            state["syncing"] = True
            try:
                movie_mode_v2_var.set(False)
                autocrop_var.set(True)
                if not was_on and not state["override"] and _safe_tk_int(porch_var, 6) < 5:
                    porch_var.set(5)
            finally:
                state["syncing"] = False
        _update_policy_ui(repopulate=True)

    def _on_tk_movie_mode_v2_changed(*_a: Any) -> None:
        if state["syncing"]:
            return
        if bool(movie_mode_v2_var.get()):
            state["syncing"] = True
            try:
                movie_mode_var.set(False)
                state["prev_movie_mode"] = False
            finally:
                state["syncing"] = False
        _update_policy_ui(repopulate=True)

    def _on_tk_autocrop_changed(*_a: Any) -> None:
        if state["syncing"]:
            return
        if bool(movie_mode_var.get()) and not bool(autocrop_var.get()):
            state["syncing"] = True
            try:
                autocrop_var.set(True)
            finally:
                state["syncing"] = False
        _update_policy_ui(repopulate=False)

    def _on_tk_movie_res(_e: Any) -> None:
        if state["syncing"]:
            return
        vals = [MOVIE_RES_LABELS[k] for k in MOVIE_RES_ORDER]
        idx = _tk_combo_index(movie_res_combo, movie_res_var, vals)
        state["movie_res_mode"] = MOVIE_RES_ORDER[idx] if 0 <= idx < len(MOVIE_RES_ORDER) else "auto"
        _update_policy_ui(repopulate=False)

    def _on_tk_movie_v2_transport(_e: Any) -> None:
        if state["syncing"]:
            return
        vals = [MOVIE_V2_TRANSPORT_LABELS[k] for k in MOVIE_V2_TRANSPORT_ORDER]
        idx = _tk_combo_index(movie_v2_transport_combo, movie_v2_transport_var, vals)
        state["movie_v2_transport"] = (
            MOVIE_V2_TRANSPORT_ORDER[idx]
            if 0 <= idx < len(MOVIE_V2_TRANSPORT_ORDER)
            else MOVIE_V2_TRANSPORT_DEFAULT
        )
        _update_policy_ui(repopulate=False)

    def _emit_io_log(msg: str) -> None:
        if append_log is not None:
            append_log(msg)

    def _refresh_after_io() -> None:
        refresh_media()
        if refresh_global_cb is not None:
            refresh_global_cb()

    def _on_tk_io_error(msg: str) -> None:
        set_status(msg)
        _emit_io_log(f"\n[ERROR] {msg}\n")

    def _on_tk_import_media() -> Tuple[List[str], List[Tuple[str, str]]]:
        def _done(copied: List[str], errors: List[Tuple[str, str]]) -> None:
            try:
                _refresh_after_io()
                if copied:
                    first_rp = os.path.realpath(copied[0])
                    for idx_m, cand in enumerate(state.get("media", [])):
                        if os.path.realpath(cand) == first_rp:
                            try:
                                src_list.selection_clear(0, "end")
                            except Exception:
                                pass
                            src_list.selection_set(idx_m)
                            break
                    names = ", ".join(os.path.basename(p) for p in copied)
                    set_status(f"Imported {len(copied)} media file(s): {names}")
                    _emit_io_log(f"\n[IMPORT] Added to Convert/: {names}\n")
                elif errors:
                    _on_tk_io_error(f"Media import failed: {errors[0][1]}")
            except Exception as exc:
                _on_tk_io_error(f"Media import refresh failed: {exc}")

        return run_tk_packet_import_flow(
            parent_window or parent_page,
            title="Import Source Video or Image (NBSC+)",
            convert_root=app.to_convert_dir,
            allowed_subdirs=("Video", "Images"),
            fallback_subdir="Video",
            filters=[
                (
                    "Video & Image Files",
                    ["*.mp4", "*.mkv", "*.avi", "*.mov", "*.webm", "*.png", "*.jpg", "*.jpeg", "*.bmp", "*.webp", "*.gif"],
                )
            ],
            multiple=True,
            on_done=_done,
            on_error=_on_tk_io_error,
        )

    def _on_tk_import_wav() -> Tuple[List[str], List[Tuple[str, str]]]:
        def _done(copied: List[str], errors: List[Tuple[str, str]]) -> None:
            try:
                _refresh_after_io()
                if copied:
                    first_rp = os.path.realpath(copied[0])
                    for idx_w, cand in enumerate(state.get("wavs", [])):
                        if os.path.realpath(cand) == first_rp:
                            wav_combo.current(idx_w)
                            _on_tk_wav_sel(None)
                            break
                    names = ", ".join(os.path.basename(p) for p in copied)
                    set_status(f"Imported {len(copied)} NBSC+ WAV file(s): {names}")
                    _emit_io_log(f"\n[IMPORT] Added to Convert/Loop_folder/: {names}\n")
                elif errors:
                    _on_tk_io_error(f"WAV import failed: {errors[0][1]}")
            except Exception as exc:
                _on_tk_io_error(f"WAV import refresh failed: {exc}")

        return run_tk_packet_import_flow(
            parent_window or parent_page,
            title="Import NBSC+ Cassette WAV",
            dest_dir=app.received_dir,
            filters=[("Cassette WAV / NBSC+ Vault", ["*.wav", "*.nbsc_plus", "*.vbi", "*.split"])],
            multiple=True,
            on_done=_done,
            on_error=_on_tk_io_error,
        )

    def _on_tk_export_wav() -> Optional[str]:
        target = _selected_wav()
        if not target or not os.path.isfile(target):
            target = find_latest_file_in_dirs(
                [getattr(app, "export_videos_dir", ""), app.export_dir, app.received_dir],
                (".wav",),
            ) or ""
        if not target or not os.path.isfile(target):
            msg = "No NBSC+ WAV file found to export."
            warn_var.set(msg)
            set_status(msg)
            return None
        return open_tk_export_dialog(
            parent_window or parent_page,
            src_path=target,
            title="Export Playable NBSC+ WAV",
            clean_nbsc_name=True,
            filters=[("WAV Audio", ["*.wav"])],
            on_exported=lambda dst: (
                set_status(f"Exported playable WAV -> {dst}"),
                _emit_io_log(f"\n[EXPORT] Playable WAV saved: {dst}\n"),
            ),
            on_error=lambda err: _on_tk_io_error(f"WAV export failed: {err}"),
        )

    def _on_tk_export_mp4() -> Optional[str]:
        sel_wav = _selected_wav()
        search_dirs = [
            getattr(app, "formatted_video_dir", ""),
            app.converted_dir,
            getattr(app, "export_videos_dir", ""),
            app.export_dir,
        ]
        target = None
        if sel_wav:
            stem = strip_vault_suffix(os.path.basename(sel_wav))
            if stem:
                target = find_latest_file_in_dirs(search_dirs, (".mp4",), contains_any=(stem,))
        if not target:
            target = find_latest_file_in_dirs(search_dirs, (".mp4",))
        if not target or not os.path.isfile(target):
            msg = "No decoded or processed .mp4 file found to export."
            warn_var.set(msg)
            set_status(msg)
            return None
        return open_tk_export_dialog(
            parent_window or parent_page,
            src_path=target,
            title="Export NBSC+ MP4 Video",
            clean_nbsc_name=False,
            filters=[("MP4 Video", ["*.mp4"])],
            on_exported=lambda dst: (
                set_status(f"Exported MP4 -> {dst}"),
                _emit_io_log(f"\n[EXPORT] MP4 saved: {dst}\n"),
            ),
            on_error=lambda err: _on_tk_io_error(f"MP4 export failed: {err}"),
        )

    def _on_tk_open_output_folder() -> bool:
        out_dir = getattr(app, "export_videos_dir", "") or app.export_dir
        ok, detail = open_in_file_manager(out_dir, create_dir=True)
        set_status(f"Opened output folder: {detail}" if ok else f"Could not open output folder: {detail}")
        return ok

    def _on_tk_open_formatted_folder() -> bool:
        fmt_dir = getattr(app, "formatted_video_dir", "") or app.converted_dir
        ok, detail = open_in_file_manager(fmt_dir, create_dir=True)
        set_status(f"Opened formatted folder: {detail}" if ok else f"Could not open formatted folder: {detail}")
        return ok

    def _on_tk_param_change(*_a: Any) -> None:
        if state["syncing"]:
            return
        _update_policy_ui(repopulate=False)

    def _on_tk_param_repop(*_a: Any) -> None:
        if state["syncing"]:
            return
        _update_policy_ui(repopulate=True)

    btn_imp_media.configure(command=_on_tk_import_media)
    btn_refresh_media.configure(command=lambda: (_refresh_after_io(), set_status("Refreshed Convert/ & WAV lists.")))
    btn_open_out.configure(command=_on_tk_open_output_folder)
    btn_imp_wav.configure(command=_on_tk_import_wav)
    btn_exp_wav.configure(command=_on_tk_export_wav)
    btn_exp_mp4.configure(command=_on_tk_export_mp4)
    btn_open_fmt.configure(command=_on_tk_open_formatted_folder)

    ch_combo.bind("<<ComboboxSelected>>", _on_tk_freeform)
    width_spin_tk.configure(command=_on_tk_freeform)
    height_spin_tk.configure(command=_on_tk_freeform)
    fps_spin_tk.configure(command=_on_tk_freeform)
    bw_lo_spin_tk.configure(command=_on_tk_bw)
    bw_hi_spin_tk.configure(command=_on_tk_bw)
    hs_spin.configure(command=_on_tk_param_repop)
    porch_spin.configure(command=_on_tk_param_repop)
    cap_spin.configure(command=_on_tk_param_repop)
    max_dur_spin_tk.configure(command=_on_tk_param_change)
    for sp_w, sp_fn in (
        (width_spin_tk, _on_tk_freeform),
        (height_spin_tk, _on_tk_freeform),
        (fps_spin_tk, _on_tk_freeform),
        (bw_lo_spin_tk, _on_tk_bw),
        (bw_hi_spin_tk, _on_tk_bw),
        (hs_spin, _on_tk_param_repop),
        (porch_spin, _on_tk_param_repop),
        (cap_spin, _on_tk_param_repop),
        (max_dur_spin_tk, _on_tk_param_change),
    ):
        sp_w.bind("<FocusOut>", lambda _e, fn=sp_fn: fn())
        sp_w.bind("<Return>", lambda _e, fn=sp_fn: fn())

    override_var.trace_add("write", lambda *_: None if state["syncing"] else set_override(bool(override_var.get())))
    color_var.trace_add("write", _on_tk_param_repop)
    autocrop_var.trace_add("write", _on_tk_autocrop_changed)
    autorot_var.trace_add("write", _on_tk_param_change)
    movie_mode_var.trace_add("write", _on_tk_movie_mode_changed)
    movie_mode_v2_var.trace_add("write", _on_tk_movie_mode_v2_changed)
    movie_v2_auto_var.trace_add("write", _on_tk_param_change)
    movie_v2_transport_combo.bind("<<ComboboxSelected>>", _on_tk_movie_v2_transport)
    movie_ch2_var.trace_add("write", _on_tk_param_repop)
    movie_restore_dar_var.trace_add("write", _on_tk_param_change)
    movie_res_combo.bind("<<ComboboxSelected>>", _on_tk_movie_res)
    sim_combo.bind("<<ComboboxSelected>>", _on_tk_param_change)
    mode_combo.bind("<<ComboboxSelected>>", _on_tk_param_repop)
    preset_combo.bind("<<ComboboxSelected>>", _on_tk_preset)
    vbi_combo.bind("<<ComboboxSelected>>", _on_tk_vbi)
    btn_fix_safe.configure(command=select_safe_preset)

    def _tk_eff_encode_geom() -> Tuple[int, int]:
        cur_w = _safe_tk_int(width_var, 80)
        cur_h = _safe_tk_int(height_var, 60)
        if not bool(movie_mode_var.get()):
            return cur_w, cur_h
        ew, eh, _ = resolve_movie_resolution(
            state["movie_res_mode"],
            16,
            9,
            tape_type=state["tape_type"],
            custom_w=cur_w,
            custom_h=cur_h,
        )
        return int(ew), int(eh)

    def _launch_tk_encode(*, ticket: Optional[Any] = None, tape_type_override: Optional[str] = None) -> None:
        src_p = _selected_src_media()
        if not src_p or not os.path.isfile(src_p):
            msg = "No source video or image selected in 'Convert/'. Click 'Import Media...' to add one."
            warn_var.set(msg)
            set_status(msg)
        if tape_type_override and tape_type_override != state["tape_type"]:
            set_tape_type(tape_type_override)
        eff_tape_type = tape_type_override or state["tape_type"]
        _persist_tk_prefs()
        bridge.encode_video_nbsc(
            src_p,
            preset=state["preset_key"] or "r10_standard",
            color=bool(color_var.get()),
            tape_sim_profile=sim_var.get(),
            encoding_mode=mode_var.get(),
            tape_type=eff_tape_type,
            audio_mode=state["audio_mode"],
            hs_samples=_safe_tk_int(hs_var, 10),
            porch_samples=_safe_tk_int(porch_var, 6),
            vbi_audio_key=state["vbi_key"],
            audio_cap_db=_safe_tk_float(cap_db_var, -12.0),
            override_empirical_limits=bool(state["override"]),
            auto_crop_black_bars=bool(autocrop_var.get()),
            auto_rotate_vertical=bool(autorot_var.get()),
            max_duration_sec=_tk_max_duration_opt(),
            custom_width=_tk_eff_encode_geom()[0],
            custom_height=_tk_eff_encode_geom()[1],
            target_fps=_safe_tk_float(fps_var, 15.0),
            channels=_tk_channels_int(),
            bw_low_hz=_safe_tk_float(bw_lo_var, def_lo0),
            bw_high_hz=_safe_tk_float(bw_hi_var, def_hi0),
            movie_mode=bool(movie_mode_var.get()) and (not bool(movie_mode_v2_var.get())),
            movie_detail_ch2=bool(movie_mode_var.get() and (not bool(movie_mode_v2_var.get())) and movie_ch2_var.get()),
            movie_res_mode=str(state["movie_res_mode"]),
            movie_audio_mode=str(state["movie_audio_mode"]),
            movie_mode_v2=bool(movie_mode_v2_var.get()),
            movie_v2_transport=resolve_gui_movie_v2_transport(
                state["movie_v2_transport"],
                auto_director=bool(movie_v2_auto_var.get()),
            ),
            ticket=ticket,
        )

    def _on_tk_encode_clicked() -> None:
        _launch_tk_encode()

    def _on_tk_encode_to_disc_clicked() -> None:
        from tkinter import messagebox as _tk_mb
        from Reely_Core.ui.gui_optical_disc import _probe_drive_and_media

        src_p = _selected_src_media()
        if not src_p or not os.path.isfile(src_p):
            msg = "No source video or image selected in 'Convert/'. Click 'Import Media...' to add one."
            warn_var.set(msg)
            set_status(msg)
            return
        dev = str(bridge.settings.get("cd_device", "") or "").strip()
        be_key = str(bridge.settings.get("cd_burner_backend", "auto") or "auto")
        spd = int(bridge.settings.get("cd_write_speed", 4) or 4)
        settle = int(bridge.settings.get("cd_burn_settle_sec", 10) or 10)
        _drives, media = _probe_drive_and_media(dev)
        rw_blank = bool(media and media.get("needs_blank"))
        rw_note = f"\n\n[!] Disc is not blank ({media.get('disc_type')}). Quick-blank CD-RW will erase existing tracks." if rw_blank else ""
        ok = bool(_tk_mb.askyesno(
            "Confirm NBSC+ Encode to Optical Disc",
            f"Encode '{os.path.basename(src_p)}' using CD AUDIO (44.1 kHz) Red Book profile, "
            f"wait {settle}s for OS file finalization, and burn via '{be_key}' @ {spd}x ({dev or 'Auto-detect'})?{rw_note}",
        ))
        if not ok:
            return
        blank_ok = False
        if rw_blank:
            blank_ok = bool(_tk_mb.askyesno(
                "Confirm CD-RW Quick Blank",
                "Erase existing tracks on the CD-RW before burning?",
            ))
            if not blank_ok:
                set_status("CD-RW blanking not confirmed — Encode to Disc cancelled.")
                return
        if not bool(state["optical_mode"]):
            set_optical_mode(True)
        tkt = bridge.register_encode_ticket("nbsc", os.path.basename(src_p))
        _launch_tk_encode(ticket=tkt, tape_type_override="cd_audio")
        bridge.queue_optical_burn(
            [{"ticket": tkt, "label": os.path.basename(src_p), "category": "nbsc"}],
            category="nbsc",
            blank_rw_confirmed=blank_ok,
        )

    def _on_tk_crush_clicked() -> None:
        vid_p = _selected_src_video()
        if not vid_p or not os.path.isfile(vid_p):
            msg = "No source video selected in 'Convert/Video/'. Click 'Import Media...' to add one."
            warn_var.set(msg)
            set_status(msg)
        _persist_tk_prefs()
        bridge.crush_video(
            vid_p,
            get_profile_key(),
            force_monochrome=False,
            auto_nbsc=True,
            nbsc_preset=state["preset_key"] or "r10_standard",
            nbsc_color=bool(color_var.get()),
            nbsc_encoding_mode=mode_var.get(),
            nbsc_tape_type=state["tape_type"],
            nbsc_audio_mode=state["audio_mode"],
            nbsc_hs_samples=_safe_tk_int(hs_var, 10),
            nbsc_porch_samples=_safe_tk_int(porch_var, 6),
            nbsc_vbi_audio_key=state["vbi_key"],
            nbsc_audio_cap_db=_safe_tk_float(cap_db_var, -12.0),
            nbsc_override_limits=bool(state["override"]),
            nbsc_auto_crop=bool(autocrop_var.get()),
            nbsc_auto_rotate_vertical=bool(autorot_var.get()),
            nbsc_max_duration_sec=_tk_max_duration_opt(),
            nbsc_width=_tk_eff_encode_geom()[0],
            nbsc_height=_tk_eff_encode_geom()[1],
            nbsc_fps=_safe_tk_float(fps_var, 15.0),
            nbsc_channels=_tk_channels_int(),
            nbsc_bw_low_hz=_safe_tk_float(bw_lo_var, def_lo0),
            nbsc_bw_high_hz=_safe_tk_float(bw_hi_var, def_hi0),
            nbsc_movie_mode=bool(movie_mode_var.get()) and (not bool(movie_mode_v2_var.get())),
            nbsc_movie_detail_ch2=bool(movie_mode_var.get() and (not bool(movie_mode_v2_var.get())) and movie_ch2_var.get()),
            nbsc_movie_res_mode=str(state["movie_res_mode"]),
            nbsc_movie_audio_mode=str(state["movie_audio_mode"]),
            nbsc_movie_mode_v2=bool(movie_mode_v2_var.get()),
            nbsc_movie_v2_transport=resolve_gui_movie_v2_transport(
                state["movie_v2_transport"],
                auto_director=bool(movie_v2_auto_var.get()),
            ),
        )

    def _on_tk_decode_clicked() -> None:
        wav_p = _selected_wav()
        if not wav_p or not os.path.isfile(wav_p):
            msg = "No NBSC+ WAV file found to decode. Click 'Import WAV...' or encode a video first."
            warn_var.set(msg)
            set_status(msg)
        bridge.decode_nbsc_wav(
            wav_p,
            movie_restore_dar=bool(movie_restore_dar_var.get()),
        )

    btn_encode.configure(command=_on_tk_encode_clicked)
    btn_encode_disc.configure(command=_on_tk_encode_to_disc_clicked)
    btn_crush_nbsc.configure(command=_on_tk_crush_clicked)
    btn_decode.configure(command=_on_tk_decode_clicked)
    btn_full_swipe_tk.configure(command=lambda: bridge.decode_optical_disc_tracks("nbsc"))

    state["booting"] = True
    try:
        _update_policy_ui(repopulate=True, save_prefs=False)
        if bool(movie_mode_var.get()):
            expected_ma = tuple(MOVIE_AUDIO_LABELS[k] for k in MOVIE_AUDIO_ORDER)
            if tuple(vbi_combo["values"]) != expected_ma:
                vbi_combo["values"] = list(expected_ma)
                state["vbi_dd_labels"] = expected_ma
                vbi_combo.current(MOVIE_AUDIO_ORDER.index(normalize_movie_audio_mode(state["movie_audio_mode"])))
                state["vbi_dd_is_movie"] = True
    finally:
        state["booting"] = False
    refresh_media()

    return {
        "refresh_media": refresh_media,
        "set_override": set_override,
        "set_optical_mode": set_optical_mode,
        "set_tape_type": set_tape_type,
        "set_audio_mode": set_audio_mode,
        "set_preset": set_preset,
        "reset_to_defaults": reset_to_defaults_tk,
        "sync_from_calibration": sync_from_calibration,
        "select_safe_preset": select_safe_preset,
        "widgets": {
            "src_list": src_list,
            "tape_combo": tape_combo,
            "preset_combo": preset_combo,
            "movie_res_combo": movie_res_combo,
            "sim_combo": sim_combo,
            "mode_combo": mode_combo,
            "vbi_combo": vbi_combo,
            "ch_combo": ch_combo,
            "wav_combo": wav_combo,
            "override_chk": override_chk_tk,
            "color_chk": color_chk_tk,
            "autocrop_chk": autocrop_chk_tk,
            "autorot_chk": autorot_chk_tk,
            "movie_mode_chk": movie_mode_chk_tk,
            "movie_ch2_chk": movie_ch2_chk_tk,
            "movie_restore_dar_chk": movie_restore_dar_chk_tk,
            "width_spin": width_spin_tk,
            "height_spin": height_spin_tk,
            "fps_spin": fps_spin_tk,
            "bw_lo_spin": bw_lo_spin_tk,
            "bw_hi_spin": bw_hi_spin_tk,
            "hs_spin": hs_spin,
            "porch_spin": porch_spin,
            "cap_spin": cap_spin,
            "max_dur_spin": max_dur_spin_tk,
            "btn_imp_media": btn_imp_media,
            "btn_refresh_media": btn_refresh_media,
            "btn_open_out": btn_open_out,
            "btn_imp_wav": btn_imp_wav,
            "btn_exp_wav": btn_exp_wav,
            "btn_exp_mp4": btn_exp_mp4,
            "btn_open_fmt": btn_open_fmt,
            "btn_mode_vbi": btn_mode_vbi,
            "btn_mode_split": btn_mode_split,
            "btn_encode": btn_encode,
            "btn_crush_nbsc": btn_crush_nbsc,
            "btn_decode": btn_decode,
        },
        "vars": {
            "tape_var": tape_var,
            "preset_var": preset_var,
            "movie_res_var": movie_res_var,
            "sim_var": sim_var,
            "mode_var": mode_var,
            "vbi_var": vbi_var,
            "ch_var": ch_var,
            "wav_var": wav_var,
            "override_var": override_var,
            "color_var": color_var,
            "autocrop_var": autocrop_var,
            "autorot_var": autorot_var,
            "movie_mode_var": movie_mode_var,
            "movie_mode_v2_var": movie_mode_v2_var,
            "movie_v2_transport_var": movie_v2_transport_var,
            "movie_v2_auto_var": movie_v2_auto_var,
            "movie_ch2_var": movie_ch2_var,
            "movie_restore_dar_var": movie_restore_dar_var,
            "width_var": width_var,
            "height_var": height_var,
            "fps_var": fps_var,
            "porch_var": porch_var,
            "warn_var": warn_var,
        },
        "io_actions": {
            "import_media": _on_tk_import_media,
            "import_wav": _on_tk_import_wav,
            "export_wav": _on_tk_export_wav,
            "export_mp4": _on_tk_export_mp4,
            "open_output_folder": _on_tk_open_output_folder,
            "open_formatted_folder": _on_tk_open_formatted_folder,
        },
        "sections": {
            "source_box": src_box,
            "geometry_box": geo_box,
            "physics_box": physics_box,
            "additional_settings_box": add_box,
            "decode_box": dec_box,
            "titles": (
                "Source Media & Tape Profile",
                "Geometry, Bandwidth & Live Physics",
                "Additional Settings",
                "Decode & Export NBSC+ WAV",
            ),
            "physics_to_quickfill_pady": 14,
        },
        "get_state": lambda: {
            "tape_type": state["tape_type"],
            "audio_mode": state["audio_mode"],
            "preset_key": state["preset_key"],
            "width": _safe_tk_int(width_var, 80),
            "height": _safe_tk_int(height_var, 60),
            "target_fps": _safe_tk_float(fps_var, 15.0),
            "achievable_fps": float((state.get("last_physics") or {}).get("encoded_fps", _safe_tk_float(fps_var, 15.0))),
            "channels": _tk_channels_int(),
            "bw_low_hz": _safe_tk_float(bw_lo_var, def_lo0),
            "bw_high_hz": _safe_tk_float(bw_hi_var, def_hi0),
            "bw_custom": bool(state["bw_custom"]),
            "vbi_key": state["vbi_key"],
            "override": state["override"],
            "auto_crop_black_bars": bool(autocrop_var.get()),
            "auto_rotate_vertical": bool(autorot_var.get()),
            "max_duration_sec": _tk_max_duration_opt(),
            "movie_mode": bool(movie_mode_var.get()),
            "movie_mode_v2": bool(movie_mode_v2_var.get()),
            "movie_v2_transport": str(state["movie_v2_transport"]),
            "movie_v2_auto_director": bool(movie_v2_auto_var.get()),
            "movie_detail_ch2": bool(movie_ch2_var.get()),
            "movie_res_mode": str(state["movie_res_mode"]),
            "movie_restore_dar": bool(movie_restore_dar_var.get()),
            "movie_audio_mode": str(state["movie_audio_mode"]),
            "tape_sim_profile": sim_var.get(),
            "encoding_mode": mode_var.get(),
            "physics_text": physics_var.get(),
        },
    }
