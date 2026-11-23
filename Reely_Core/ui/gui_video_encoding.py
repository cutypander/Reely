"""Dedicated NBSC+ Video Encoding UI views (GTK 4.0 and Tkinter) with empirical caps."""

import io
import os
import shutil
import subprocess
import threading
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple

from Reely_Core.audio.deck_calibration import (
    ENCODING_MODE_KEYS,
    ENCODING_TARGET_MODES,
    CalibrationManager,
    CalibrationProfile,
)
try:
    from Reely_Core.NBSC_Plus.nbsc_protocol import (
        NBSC_PRESETS,
        PRESET_ORDER,
        TAPE_SIM_PROFILES,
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
        nominal_fps=2.0,
        min_recommended_hz=8000.0,
        carrier_black_hz=3200.0,
        carrier_white_hz=7200.0,
    )
    NBSC_PRESETS = {"nbsc_unavailable": _FALLBACK_PRESET}  # type: ignore[assignment]
    PRESET_ORDER = ("nbsc_unavailable",)  # type: ignore[assignment]
    TAPE_SIM_PROFILES = ("clean",)  # type: ignore[assignment]
from Reely_Core.core.empirical_limits import (
    AUDIO_MUX_KEYS,
    AUDIO_MUX_LABELS,
    TAPE_TIER_ORDER,
    TAPE_TIER_SHORT_LABELS,
    VBI_AUDIO_OPTIONS,
    check_preset_raw,
    evaluate_encode_config,
    format_tier_summary,
    get_tier_limits,
    normalize_tape_tier,
    recommend_safe_preset,
)
from Reely_Core.core.file_io import (
    find_latest_file_in_dirs,
    is_nbsc_vault_filename as _core_is_nbsc_vault_filename,
    strip_vault_suffix,
)
from Reely_Core.ui.gui_file_io import (
    open_gtk4_export_dialog,
    run_packet_import_flow,
)
try:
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


def _discover_source_media(app: Any) -> Tuple[List[str], List[str], List[str]]:
    """Return `(all_media, videos, images)` currently staged in `to_convert/`."""
    all_files = app.list_files_in(app.to_convert_dir)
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
) -> List[str]:
    labels: List[str] = []
    for k in PRESET_ORDER:
        p = NBSC_PRESETS[k]
        ok_raw, _reason = check_preset_raw(p, tape_type, audio_mode=audio_mode)
        if ok_raw or override_limits:
            tag = "[BYPASS] " if (override_limits and not ok_raw) else ""
            labels.append(f"{tag}{p.short_label}")
        else:
            labels.append(f"[LOCKED] {p.short_label}")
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


# ---------------------------------------------------------------------
# Preset Resolution Preview Helpers (Pure-Stdlib + Lazy Cairo / FFmpeg)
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

    # 75% SMPTE primary/secondary bars: White, Yellow, Cyan, Green, Magenta, Red, Blue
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


def _compute_preview_dims(
    preset_obj: Any,
    src_w: int,
    src_h: int,
    auto_rotate_vertical: bool,
) -> Tuple[int, int, str]:
    """Return `(disp_w, disp_h, aspect_tag)` matching the encoder's NBSC+ geometry rules."""
    if src_w <= 0 or src_h <= 0:
        return int(preset_obj.width), int(preset_obj.height), "4:3"
    from Reely_Core.NBSC_Plus.nbsc_codec import NBSCVideoCodec

    cfg = preset_obj.to_dict()
    if src_h > src_w:
        if auto_rotate_vertical:
            tw, th, _ = NBSCVideoCodec.compute_aspect_geometry(src_h, src_w, cfg)
            return int(th), int(tw), "9:16"
        tw, th, _ = NBSCVideoCodec.compute_aspect_geometry(src_w, src_h, cfg)
        return int(tw), int(th), "9:16"

    tw, th, _ = NBSCVideoCodec.compute_aspect_geometry(src_w, src_h, cfg)
    ratio = float(tw) / float(max(1, th))
    aspect_tag = "16:9" if ratio >= 1.55 else ("1:1" if ratio <= 1.15 else "4:3")
    return int(tw), int(th), aspect_tag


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
    init_tier_key = normalize_tape_tier(init_prof.tape_type)
    init_tier = get_tier_limits(init_tier_key)
    all_preset_objs = [NBSC_PRESETS[k] for k in PRESET_ORDER]
    init_preset_key = recommend_safe_preset(all_preset_objs, init_tier_key, audio_mode="vbi_video_first")

    state: Dict[str, Any] = {
        "tape_type": init_tier_key,
        "audio_mode": "vbi_video_first",
        "preset_key": init_preset_key,
        "vbi_key": init_tier.default_vbi_key,
        "override": bool(initial_override),
        "media": [],
        "videos": [],
        "images": [],
        "wavs": [],
        "syncing": False,
        "last_allowed": True,
        "alive": True,
        "preview_gen": 0,
        "preview_timer_id": None,
        "preview_src_key": None,
        "preview_raw_surface": None,
        "preview_crushed_surface": None,
        "preview_dims": (NBSC_PRESETS[init_preset_key].width, NBSC_PRESETS[init_preset_key].height),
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

    # Top horizontal split: left controls column + right fixed preview card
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
            "Encode videos or still images to NBSC+ analog tape audio with databank-derived "
            "tape-tier ceilings and non-blocking empirical safety guards."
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

    enc_hdr = Gtk.Label(label="ENCODE SOURCE, TAPE TIER & PRESET", xalign=0)
    enc_hdr.add_css_class("sub-card-title")
    enc_card.append(enc_hdr)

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
        model=Gtk.StringList.new([TAPE_TIER_SHORT_LABELS[k] for k in TAPE_TIER_ORDER])
    )
    tape_dd.set_selected(TAPE_TIER_ORDER.index(init_tier_key))
    tier_row.append(tape_dd)

    tier_row.append(Gtk.Label(label="Audio Mode:"))
    btn_mode_vbi = Gtk.Button(label=AUDIO_MUX_LABELS["vbi_video_first"])
    btn_mode_split = Gtk.Button(label=AUDIO_MUX_LABELS["channel_split_music_first"])
    btn_mode_vbi.add_css_class("cat-pill-active")
    btn_mode_split.add_css_class("cat-pill-btn")
    tier_row.append(btn_mode_vbi)
    tier_row.append(btn_mode_split)
    enc_card.append(tier_row)

    # Empirical Boundary Banner
    tier_cap_lbl = Gtk.Label(label="", xalign=0)
    tier_cap_lbl.add_css_class("muted-text")
    tier_cap_lbl.add_css_class("telemetry-mono")
    tier_cap_lbl.set_wrap(True)
    tier_cap_lbl.set_max_width_chars(88)
    enc_card.append(tier_cap_lbl)

    # Preset Primary Selector (label above dropdown for exact width parity)
    enc_card.append(Gtk.Label(label="NBSC+ Preset:", xalign=0))
    nbsc_preset_dd = Gtk.DropDown(
        model=Gtk.StringList.new(_format_preset_labels(init_tier_key, "vbi_video_first", bool(initial_override)))
    )
    nbsc_preset_dd.set_selected(PRESET_ORDER.index(init_preset_key))
    _configure_capped_dropdown(nbsc_preset_dd, DROPDOWN_W, max_chars=74)
    enc_card.append(nbsc_preset_dd)

    # Progressive disclosure drawer for advanced sync, video flags, VBI audio & tape sim
    adv_expander = Gtk.Expander(label="Advanced Encoding, Sync & Tape Simulation Parameters")
    adv_expander.set_expanded(False)
    adv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    adv_box.set_margin_top(6)

    flags_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    nbsc_color_chk = Gtk.CheckButton(label="NTSC Color")
    nbsc_color_chk.set_active(True)
    flags_row.append(nbsc_color_chk)

    autocrop_chk = Gtk.CheckButton(label="Auto-Crop Black Bars (cropdetect)")
    autocrop_chk.set_active(False)
    flags_row.append(autocrop_chk)

    autorot_chk = Gtk.CheckButton(label="Auto-Rotate Vertical (9:16)")
    autorot_chk.set_active(True)
    flags_row.append(autorot_chk)
    adv_box.append(flags_row)

    adv_dd_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    nbsc_sim_keys = list(TAPE_SIM_PROFILES)
    nbsc_sim_dd = Gtk.DropDown(model=Gtk.StringList.new(nbsc_sim_keys))
    nbsc_sim_dd.set_selected(0)
    _configure_capped_dropdown(nbsc_sim_dd, 175, max_chars=20)
    adv_dd_row.append(_make_adv_field("Tape Sim", nbsc_sim_dd))

    nbsc_mode_keys = list(ENCODING_MODE_KEYS)
    nbsc_mode_dd = Gtk.DropDown(
        model=Gtk.StringList.new([ENCODING_MODE_MAP[k] for k in nbsc_mode_keys])
    )
    init_enc_mode = init_prof.encoding_target_mode if init_prof.encoding_target_mode in nbsc_mode_keys else init_tier.default_encoding_mode
    nbsc_mode_dd.set_selected(nbsc_mode_keys.index(init_enc_mode))
    _configure_capped_dropdown(nbsc_mode_dd, 270, max_chars=30)
    adv_dd_row.append(_make_adv_field("Encoding Target", nbsc_mode_dd))

    vbi_keys = tuple(item[0] for item in VBI_AUDIO_OPTIONS)
    vbi_dd = Gtk.DropDown(model=Gtk.StringList.new(_format_vbi_labels(init_tier_key, bool(initial_override))))
    vbi_dd.set_selected(vbi_keys.index(init_tier.default_vbi_key))
    _configure_capped_dropdown(vbi_dd, 240, max_chars=26)
    adv_dd_row.append(_make_adv_field("VBI Audio", vbi_dd))
    adv_box.append(adv_dd_row)

    def _max_duration_opt() -> Optional[float]:
        val = float(max_dur_spin.get_value())
        return None if val <= 0.0 else val

    adv_num_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    max_dur_spin = Gtk.SpinButton.new_with_range(0, 7200, 5)
    max_dur_spin.set_value(0)
    max_dur_spin.set_tooltip_text("Optional trim limit in seconds (0 = full input video duration)")
    max_dur_spin.add_css_class("telemetry-mono")
    adv_num_row.append(_make_adv_field("Max Dur (s, 0=Full)", max_dur_spin))

    hs_spin = Gtk.SpinButton.new_with_range(
        4 if initial_override else init_tier.min_hs_samples,
        30,
        2,
    )
    hs_spin.set_value(float(init_tier.default_hs_samples))
    hs_spin.add_css_class("telemetry-mono")
    adv_num_row.append(_make_adv_field("H-Sync (smp)", hs_spin))

    porch_spin = Gtk.SpinButton.new_with_range(
        2 if initial_override else init_tier.min_porch_samples,
        15,
        1,
    )
    porch_spin.set_value(float(init_tier.default_porch_samples))
    porch_spin.add_css_class("telemetry-mono")
    adv_num_row.append(_make_adv_field("Porch (smp)", porch_spin))

    cap_db_spin = Gtk.SpinButton.new_with_range(-24, 0 if initial_override else int(init_tier.audio_cap_db), 1)
    cap_db_spin.set_value(float(init_tier.audio_cap_db))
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
    btn_crush_nbsc = make_gtk_action_button("10-Stage Crush -> NBSC+", "dots_h", "secondary-btn")
    append_gtk_ribbon(enc_card, btn_nbsc_encode, btn_crush_nbsc, sep=False)
    left_col.append(enc_card)

    mid_spacer = Gtk.Box()
    mid_spacer.set_hexpand(True)

    # Top-Right Zero-Reflow Preset Resolution Preview Box
    preview_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    preview_card.add_css_class("nbsc-preview-card")
    preview_card.set_size_request(PREVIEW_OUTER_W, PREVIEW_OUTER_H)
    preview_card.set_hexpand(False)
    preview_card.set_vexpand(False)
    preview_card.set_halign(Gtk.Align.END)
    preview_card.set_valign(Gtk.Align.START)

    preview_hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    preview_hdr_lbl = Gtk.Label(label="PRESET RESOLUTION PREVIEW", xalign=0)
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
    btn_nbsc_imp_wav = make_gtk_action_button("Import WAV...", "audio", "secondary-btn")
    btn_nbsc_exp_wav = make_gtk_action_button("Export Playable .wav...", "cassette", "secondary-btn")
    btn_nbsc_exp_mp4 = make_gtk_action_button("Export Decoded .mp4...", "video", "secondary-btn")
    append_gtk_ribbon(
        dec_card,
        btn_nbsc_decode,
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
        return PRESET_ORDER[idx] if 0 <= idx < len(PRESET_ORDER) else state["preset_key"]

    def _current_vbi_key() -> str:
        idx = int(vbi_dd.get_selected())
        return vbi_keys[idx] if 0 <= idx < len(vbi_keys) else state["vbi_key"]

    def _render_preview_now() -> None:
        preset = NBSC_PRESETS.get(state["preset_key"], NBSC_PRESETS[init_preset_key])
        color = bool(nbsc_color_chk.get_active())
        auto_rot = bool(autorot_chk.get_active())
        sel_path = _selected_src_media()
        raw_surf = state.get("preview_raw_surface") if (sel_path and sel_path == state.get("preview_src_key")) else None

        if raw_surf is not None:
            tw, th, aspect_tag = _compute_preview_dims(
                preset,
                int(raw_surf.get_width()),
                int(raw_surf.get_height()),
                auto_rot,
            )
            crushed = _crush_surface_to_preset(raw_surf, tw, th, color)
            src_caption = f"Source: {os.path.basename(sel_path)}"
        else:
            tw, th, aspect_tag = int(preset.width), int(preset.height), "4:3"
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

        ch_lbl = "Stereo" if int(preset.channels) == 2 else "Mono"
        col_lbl = "NTSC Color" if color else "B&W"
        fps_str = f"{preset.fps:.1f}".rstrip("0").rstrip(".")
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

    def _update_policy_ui(repopulate_models: bool = False) -> None:
        state["syncing"] = True
        try:
            tk_key = state["tape_type"]
            a_mode = state["audio_mode"]
            override = bool(state["override"])
            tier = get_tier_limits(tk_key)

            # Badge styling
            for cls_n in ("cal-badge-active", "cal-badge-bypassed"):
                cap_badge_lbl.remove_css_class(cls_n)
            if override:
                cap_badge_lbl.set_text("CAPS BYPASSED (EXPERIMENTAL)")
                cap_badge_lbl.add_css_class("cal-badge-bypassed")
            else:
                cap_badge_lbl.set_text("EMPIRICAL CAPS: ACTIVE")
                cap_badge_lbl.add_css_class("cal-badge-active")

            # Audio mode pill styling
            for cls_n in ("cat-pill-active", "cat-pill-btn"):
                btn_mode_vbi.remove_css_class(cls_n)
                btn_mode_split.remove_css_class(cls_n)
            if a_mode == "vbi_video_first":
                btn_mode_vbi.add_css_class("cat-pill-active")
                btn_mode_split.add_css_class("cat-pill-btn")
                vbi_dd.set_sensitive(True)
            else:
                btn_mode_vbi.add_css_class("cat-pill-btn")
                btn_mode_split.add_css_class("cat-pill-active")
                vbi_dd.set_sensitive(False)

            tier_cap_lbl.set_text(format_tier_summary(tk_key, audio_mode=a_mode, override_limits=override))

            # Update SpinButton bounds smoothly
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

            if repopulate_models:
                cur_pk = state["preset_key"]
                nbsc_preset_dd.set_model(
                    Gtk.StringList.new(_format_preset_labels(tk_key, a_mode, override))
                )
                nbsc_preset_dd.set_selected(PRESET_ORDER.index(cur_pk) if cur_pk in PRESET_ORDER else 0)

                cur_vk = state["vbi_key"]
                vbi_dd.set_model(Gtk.StringList.new(_format_vbi_labels(tk_key, override)))
                vbi_dd.set_selected(vbi_keys.index(cur_vk) if cur_vk in vbi_keys else 0)

            p_key = _current_preset_key()
            v_key = _current_vbi_key()
            state["preset_key"] = p_key
            state["vbi_key"] = v_key

            eval_res = evaluate_encode_config(
                preset=NBSC_PRESETS[p_key],
                tape_type=tk_key,
                audio_mode=a_mode,
                hs_samples=int(round(hs_spin.get_value())),
                porch_samples=int(round(porch_spin.get_value())),
                vbi_audio_key=v_key,
                audio_cap_db=float(cap_db_spin.get_value()),
                override_limits=override,
            )
            state["last_allowed"] = bool(eval_res["allowed"])

            if not eval_res["allowed"]:
                warn_lbl.set_text(
                    "Empirical Limit Exceeded: " + " ".join(eval_res["violations"])
                    + " Select a safe preset or enable 'Override Empirical Tape Limits (Experimental)' in Settings."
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
        _render_preview_now()

    def set_tape_type(tape_type: str) -> None:
        tk_key = normalize_tape_tier(tape_type)
        state["tape_type"] = tk_key
        tier = get_tier_limits(tk_key)
        state["syncing"] = True
        try:
            tape_dd.set_selected(TAPE_TIER_ORDER.index(tk_key))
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
        _update_policy_ui(repopulate_models=True)

    def select_safe_preset(*_a: Any) -> None:
        tk_key = state["tape_type"]
        a_mode = state["audio_mode"]
        tier = get_tier_limits(tk_key)
        safe_pk = recommend_safe_preset(all_preset_objs, tk_key, audio_mode=a_mode)
        state["preset_key"] = safe_pk
        state["vbi_key"] = tier.default_vbi_key
        state["syncing"] = True
        try:
            hs_spin.set_value(float(tier.default_hs_samples))
            porch_spin.set_value(float(tier.default_porch_samples))
            cap_db_spin.set_value(float(tier.audio_cap_db))
        finally:
            state["syncing"] = False
        _update_policy_ui(repopulate_models=True)
        set_status(f"Applied empirical safe preset '{NBSC_PRESETS[safe_pk].short_label}' for {tier.short_label}.")

    def _on_tape_dd(*_a: Any) -> None:
        if state["syncing"]:
            return
        idx = int(tape_dd.get_selected())
        if 0 <= idx < len(TAPE_TIER_ORDER):
            set_tape_type(TAPE_TIER_ORDER[idx])
            set_status(f"Video Encoding Tape Type: {TAPE_TIER_SHORT_LABELS[state['tape_type']]}")

    def _on_preset_dd(*_a: Any) -> None:
        if state["syncing"]:
            return
        idx = int(nbsc_preset_dd.get_selected())
        if 0 <= idx < len(PRESET_ORDER):
            state["preset_key"] = PRESET_ORDER[idx]
            _update_policy_ui(repopulate_models=False)

    def _on_vbi_dd(*_a: Any) -> None:
        if state["syncing"]:
            return
        idx = int(vbi_dd.get_selected())
        if 0 <= idx < len(vbi_keys):
            state["vbi_key"] = vbi_keys[idx]
            _update_policy_ui(repopulate_models=False)

    def _on_spin_changed(*_a: Any) -> None:
        if state["syncing"]:
            return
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
            f"[{'VIDEO' if VideoCrusher.is_video_file(p) else 'IMAGE'}] {os.path.basename(p)} ({os.path.getsize(p):,} B)"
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
    nbsc_color_chk.connect("toggled", lambda *_: _render_preview_now())
    autorot_chk.connect("toggled", lambda *_: _render_preview_now())
    nbsc_wav_dd.connect("notify::selected", _update_wav_tag_hint)

    def sync_from_calibration(prof: CalibrationProfile) -> None:
        if prof is None:
            return
        state["syncing"] = True
        try:
            tk_key = normalize_tape_tier(getattr(prof, "tape_type", "type_i"))
            state["tape_type"] = tk_key
            if tk_key in TAPE_TIER_ORDER:
                tape_dd.set_selected(TAPE_TIER_ORDER.index(tk_key))
            enc_m = getattr(prof, "encoding_target_mode", "hifi")
            if enc_m in nbsc_mode_keys:
                nbsc_mode_dd.set_selected(nbsc_mode_keys.index(enc_m))
        finally:
            state["syncing"] = False
        _update_policy_ui(repopulate_models=True)

    tape_dd.connect("notify::selected", _on_tape_dd)
    btn_mode_vbi.connect("clicked", lambda *_: (set_audio_mode("vbi_video_first"), set_status("Audio Mode: Video-First (VBI Digital Audio)")))
    btn_mode_split.connect("clicked", lambda *_: (set_audio_mode("channel_split_music_first"), set_status("Audio Mode: Music-First (Channel Split L/R)")))
    nbsc_preset_dd.connect("notify::selected", _on_preset_dd)
    vbi_dd.connect("notify::selected", _on_vbi_dd)
    hs_spin.connect("value-changed", _on_spin_changed)
    porch_spin.connect("value-changed", _on_spin_changed)
    cap_db_spin.connect("value-changed", _on_spin_changed)
    btn_fix_safe.connect("clicked", select_safe_preset)

    btn_nbsc_encode.connect(
        "clicked",
        lambda *_: bridge.encode_video_nbsc(
            _selected_src_media(),
            preset=_current_preset_key(),
            color=bool(nbsc_color_chk.get_active()),
            tape_sim_profile=(
                nbsc_sim_keys[nbsc_sim_dd.get_selected()]
                if nbsc_sim_dd.get_selected() < len(nbsc_sim_keys)
                else "clean"
            ),
            encoding_mode=(
                nbsc_mode_keys[nbsc_mode_dd.get_selected()]
                if nbsc_mode_dd.get_selected() < len(nbsc_mode_keys)
                else "hifi"
            ),
            tape_type=state["tape_type"],
            audio_mode=state["audio_mode"],
            hs_samples=int(round(hs_spin.get_value())),
            porch_samples=int(round(porch_spin.get_value())),
            vbi_audio_key=_current_vbi_key(),
            audio_cap_db=float(cap_db_spin.get_value()),
            override_empirical_limits=bool(state["override"]),
            auto_crop_black_bars=bool(autocrop_chk.get_active()),
            auto_rotate_vertical=bool(autorot_chk.get_active()),
            max_duration_sec=_max_duration_opt(),
        ),
    )
    btn_crush_nbsc.connect(
        "clicked",
        lambda *_: bridge.crush_video(
            _selected_src_video(),
            get_profile_key(),
            force_monochrome=False,
            auto_nbsc=True,
            nbsc_preset=_current_preset_key(),
            nbsc_color=bool(nbsc_color_chk.get_active()),
            nbsc_encoding_mode=(
                nbsc_mode_keys[nbsc_mode_dd.get_selected()]
                if nbsc_mode_dd.get_selected() < len(nbsc_mode_keys)
                else "hifi"
            ),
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
        ),
    )
    btn_nbsc_decode.connect("clicked", lambda *_: bridge.decode_nbsc_wav(_selected_wav()))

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

    _update_policy_ui(repopulate_models=True)
    refresh_media()
    stack.add_named(scroll, "video_encode")

    return {
        "refresh_media": refresh_media,
        "set_override": set_override,
        "set_tape_type": set_tape_type,
        "set_audio_mode": set_audio_mode,
        "set_preset": lambda pk: (
            state.__setitem__("preset_key", pk if pk in PRESET_ORDER else state["preset_key"]),
            _update_policy_ui(repopulate_models=True),
        ),
        "sync_from_calibration": sync_from_calibration,
        "select_safe_preset": select_safe_preset,
        "get_state": lambda: {
            "tape_type": state["tape_type"],
            "audio_mode": state["audio_mode"],
            "preset_key": state["preset_key"],
            "vbi_key": state["vbi_key"],
            "override": state["override"],
            "auto_crop_black_bars": bool(autocrop_chk.get_active()),
            "auto_rotate_vertical": bool(autorot_chk.get_active()),
            "max_duration_sec": _max_duration_opt(),
            "encode_sensitive": bool(btn_nbsc_encode.get_sensitive()),
            "warn_visible": bool(warn_box.get_visible()),
            "cap_badge_text": cap_badge_lbl.get_text(),
            "preview_dims": state["preview_dims"],
            "preview_box_req": preview_card.get_size_request(),
            "preview_canvas_req": (preview_canvas.get_content_width(), preview_canvas.get_content_height()),
            "preset_labels": [
                nbsc_preset_dd.get_model().get_string(i)
                for i in range(nbsc_preset_dd.get_model().get_n_items())
            ],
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
    init_tier_key = normalize_tape_tier(init_prof.tape_type)
    init_tier = get_tier_limits(init_tier_key)
    all_preset_objs = [NBSC_PRESETS[k] for k in PRESET_ORDER]
    init_preset_key = recommend_safe_preset(all_preset_objs, init_tier_key, audio_mode="vbi_video_first")

    state: Dict[str, Any] = {
        "tape_type": init_tier_key,
        "audio_mode": "vbi_video_first",
        "preset_key": init_preset_key,
        "vbi_key": init_tier.default_vbi_key,
        "override": bool(initial_override),
        "media": [],
        "videos": [],
        "images": [],
        "wavs": [],
        "syncing": False,
    }

    make_tk_section_header(parent_page, "Video Encoding -- NBSC+ Analog Cassette Workspace", "video_encode")

    top_status_row = ttk.Frame(parent_page, style="Card.TFrame")
    top_status_row.pack(fill="x", pady=(0, 4))
    ttk.Label(
        top_status_row,
        text="Encode video/images to NBSC+ cassette WAV using empirical databank tape ceilings.",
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

    ttk.Label(parent_page, text="Source Video / Image in 'Convert/':", style="Card.TLabel").pack(anchor="w")
    src_list = tk.Listbox(
        parent_page, height=4, bg=bg_input, fg=fg_main,
        selectbackground=accent, selectforeground="#ffffff", relief="flat",
    )
    src_list.pack(fill="x", pady=3)

    tape_label_to_key = {TAPE_TIER_SHORT_LABELS[k]: k for k in TAPE_TIER_ORDER}
    tape_key_to_label = {k: TAPE_TIER_SHORT_LABELS[k] for k in TAPE_TIER_ORDER}
    vbi_keys = tuple(item[0] for item in VBI_AUDIO_OPTIONS)

    row_tier = ttk.Frame(parent_page, style="Card.TFrame")
    row_tier.pack(fill="x", pady=3)
    ttk.Label(row_tier, text="Tape Type:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    tape_var = tk.StringVar(value=tape_key_to_label[init_tier_key])
    tape_combo = ttk.Combobox(
        row_tier, textvariable=tape_var,
        values=[TAPE_TIER_SHORT_LABELS[k] for k in TAPE_TIER_ORDER],
        state="readonly", width=22,
    )
    tape_combo.pack(side="left", padx=(0, 10))

    ttk.Label(row_tier, text="Audio Mode:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    btn_mode_vbi = tk.Button(row_tier, text=AUDIO_MUX_LABELS["vbi_video_first"], bg=accent, fg="#ffffff", relief="flat", padx=8, pady=2)
    btn_mode_vbi.pack(side="left", padx=(0, 4))
    btn_mode_split = tk.Button(row_tier, text=AUDIO_MUX_LABELS["channel_split_music_first"], bg="#1c1c22", fg=fg_muted, relief="flat", padx=8, pady=2)
    btn_mode_split.pack(side="left")

    tier_summary_var = tk.StringVar(value="")
    ttk.Label(parent_page, textvariable=tier_summary_var, style="Muted.TLabel", wraplength=700).pack(anchor="w", pady=(2, 4))

    row_preset = ttk.Frame(parent_page, style="Card.TFrame")
    row_preset.pack(fill="x", pady=2)
    ttk.Label(row_preset, text="NBSC+ Preset:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    preset_var = tk.StringVar(value="")
    preset_combo = ttk.Combobox(row_preset, textvariable=preset_var, values=[], state="readonly", width=44)
    preset_combo.pack(side="left", padx=(0, 8))
    color_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(row_preset, text="NTSC Color", style="Sub.TCheckbutton", variable=color_var).pack(side="left", padx=(0, 8))
    autocrop_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(row_preset, text="Auto-Crop Black Bars", style="Sub.TCheckbutton", variable=autocrop_var).pack(side="left", padx=(0, 8))
    autorot_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(row_preset, text="Auto-Rotate Vertical (9:16)", style="Sub.TCheckbutton", variable=autorot_var).pack(side="left")

    row_sync = ttk.Frame(parent_page, style="Card.TFrame")
    row_sync.pack(fill="x", pady=2)
    ttk.Label(row_sync, text="Tape Sim:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    sim_var = tk.StringVar(value="clean")
    ttk.Combobox(row_sync, textvariable=sim_var, values=list(TAPE_SIM_PROFILES), state="readonly", width=18).pack(side="left", padx=(0, 8))
    ttk.Label(row_sync, text="Target:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    mode_var = tk.StringVar(
        value=init_prof.encoding_target_mode if init_prof.encoding_target_mode in ENCODING_MODE_KEYS else init_tier.default_encoding_mode
    )
    ttk.Combobox(row_sync, textvariable=mode_var, values=list(ENCODING_MODE_KEYS), state="readonly", width=11).pack(side="left", padx=(0, 8))

    ttk.Label(row_sync, text="H-Sync:", style="Card.TLabel").pack(side="left", padx=(0, 2))
    hs_var = tk.IntVar(value=init_tier.default_hs_samples)
    hs_spin = tk.Spinbox(row_sync, from_=init_tier.min_hs_samples, to=30, increment=2, textvariable=hs_var, width=4, bg=bg_input, fg=fg_main, relief="flat")
    hs_spin.pack(side="left", padx=(0, 6))

    ttk.Label(row_sync, text="Porch:", style="Card.TLabel").pack(side="left", padx=(0, 2))
    porch_var = tk.IntVar(value=init_tier.default_porch_samples)
    porch_spin = tk.Spinbox(row_sync, from_=init_tier.min_porch_samples, to=15, increment=1, textvariable=porch_var, width=4, bg=bg_input, fg=fg_main, relief="flat")
    porch_spin.pack(side="left")

    row_audio = ttk.Frame(parent_page, style="Card.TFrame")
    row_audio.pack(fill="x", pady=2)
    ttk.Label(row_audio, text="VBI Audio:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    vbi_var = tk.StringVar(value="")
    vbi_combo = ttk.Combobox(row_audio, textvariable=vbi_var, values=[], state="readonly", width=36)
    vbi_combo.pack(side="left", padx=(0, 8))
    ttk.Label(row_audio, text="Audio Cap (dB):", style="Card.TLabel").pack(side="left", padx=(0, 4))
    cap_db_var = tk.IntVar(value=int(round(init_tier.audio_cap_db)))
    cap_spin = tk.Spinbox(row_audio, from_=-24, to=int(round(init_tier.audio_cap_db)), increment=1, textvariable=cap_db_var, width=4, bg=bg_input, fg=fg_main, relief="flat")
    cap_spin.pack(side="left", padx=(0, 8))
    ttk.Label(row_audio, text="Max Dur (s, 0=Full):", style="Card.TLabel").pack(side="left", padx=(0, 4))
    max_dur_var = tk.IntVar(value=0)
    max_dur_spin_tk = tk.Spinbox(row_audio, from_=0, to=7200, increment=5, textvariable=max_dur_var, width=5, bg=bg_input, fg=fg_main, relief="flat")
    max_dur_spin_tk.pack(side="left")

    def _tk_max_duration_opt() -> Optional[float]:
        val = float(max_dur_var.get())
        return None if val <= 0.0 else val

    warn_var = tk.StringVar(value="")
    warn_lbl = ttk.Label(parent_page, textvariable=warn_var, style="Muted.TLabel", wraplength=700)
    warn_lbl.pack(anchor="w", pady=(2, 2))

    ribbon = make_tk_ribbon(parent_page)
    btn_encode = ttk.Button(ribbon, text="Encode -> NBSC+ WAV")
    btn_encode.pack(side="left", padx=(0, 6))
    btn_crush_nbsc = ttk.Button(ribbon, text="10-Stage Crush -> NBSC+", style="Secondary.TButton")
    btn_crush_nbsc.pack(side="left", padx=(0, 6))
    btn_fix_safe = ttk.Button(ribbon, text="Use Safe Preset", style="Secondary.TButton")
    btn_fix_safe.pack(side="left")

    wav_row = ttk.Frame(parent_page, style="Card.TFrame")
    wav_row.pack(fill="x", pady=3)
    ttk.Label(wav_row, text="Decode NBSC+ WAV:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    wav_var = tk.StringVar(value="")
    wav_combo = ttk.Combobox(wav_row, textvariable=wav_var, values=[], state="readonly", width=44)
    wav_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
    btn_decode = ttk.Button(wav_row, text="Decode -> .mp4", style="Secondary.TButton")
    btn_decode.pack(side="left")
    wav_hint_var = tk.StringVar(value="")
    ttk.Label(parent_page, textvariable=wav_hint_var, style="Muted.TLabel", wraplength=700).pack(anchor="w", pady=(0, 2))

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
        idx = wav_combo.current()
        wavs = state.get("wavs", [])
        if 0 <= idx < len(wavs):
            return wavs[idx]
        return wavs[0] if wavs else ""

    def _update_policy_ui(repopulate: bool = False) -> None:
        state["syncing"] = True
        try:
            tk_key = state["tape_type"]
            a_mode = state["audio_mode"]
            override = bool(state["override"])
            tier = get_tier_limits(tk_key)

            if override:
                badge_var.set("[CAPS BYPASSED (EXPERIMENTAL)]")
                tk_cap_badge.configure(bg="#272014", fg="#fbbf24")
            else:
                badge_var.set("[EMPIRICAL CAPS: ACTIVE]")
                tk_cap_badge.configure(bg="#064e3b", fg="#6ee7b7")

            if a_mode == "vbi_video_first":
                btn_mode_vbi.configure(bg=accent, fg="#ffffff")
                btn_mode_split.configure(bg="#1c1c22", fg=fg_muted)
                vbi_combo.configure(state="readonly")
            else:
                btn_mode_vbi.configure(bg="#1c1c22", fg=fg_muted)
                btn_mode_split.configure(bg=accent, fg="#ffffff")
                vbi_combo.configure(state="disabled")

            tier_summary_var.set(format_tier_summary(tk_key, audio_mode=a_mode, override_limits=override))

            min_hs = 4 if override else tier.min_hs_samples
            min_porch = 2 if override else tier.min_porch_samples
            max_db = 0 if override else int(round(tier.audio_cap_db))
            hs_spin.configure(from_=min_hs, to=30)
            porch_spin.configure(from_=min_porch, to=15)
            cap_spin.configure(from_=-24, to=max_db)
            hs_var.set(max(min_hs, min(30, int(hs_var.get()))))
            porch_var.set(max(min_porch, min(15, int(porch_var.get()))))
            cap_db_var.set(max(-24, min(max_db, int(cap_db_var.get()))))

            if repopulate:
                p_labels = _format_preset_labels(tk_key, a_mode, override)
                preset_combo["values"] = p_labels
                p_idx = PRESET_ORDER.index(state["preset_key"]) if state["preset_key"] in PRESET_ORDER else 0
                preset_combo.current(p_idx)

                v_labels = _format_vbi_labels(tk_key, override)
                vbi_combo["values"] = v_labels
                v_idx = vbi_keys.index(state["vbi_key"]) if state["vbi_key"] in vbi_keys else 0
                vbi_combo.current(v_idx)

            eval_res = evaluate_encode_config(
                preset=NBSC_PRESETS[state["preset_key"]],
                tape_type=tk_key,
                audio_mode=a_mode,
                hs_samples=int(hs_var.get()),
                porch_samples=int(porch_var.get()),
                vbi_audio_key=state["vbi_key"],
                audio_cap_db=float(cap_db_var.get()),
                override_limits=override,
            )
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

    def set_tape_type(tape_type: str) -> None:
        tk_key = normalize_tape_tier(tape_type)
        state["tape_type"] = tk_key
        tier = get_tier_limits(tk_key)
        tape_var.set(tape_key_to_label[tk_key])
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
        _update_policy_ui(repopulate=True)

    def select_safe_preset() -> None:
        safe_pk = recommend_safe_preset(all_preset_objs, state["tape_type"], audio_mode=state["audio_mode"])
        tier = get_tier_limits(state["tape_type"])
        state["preset_key"] = safe_pk
        state["vbi_key"] = tier.default_vbi_key
        hs_var.set(tier.default_hs_samples)
        porch_var.set(tier.default_porch_samples)
        cap_db_var.set(int(round(tier.audio_cap_db)))
        _update_policy_ui(repopulate=True)
        set_status(f"Applied safe preset '{NBSC_PRESETS[safe_pk].short_label}'.")

    def refresh_media() -> None:
        prev_src = _selected_src_media() if src_list.curselection() else ""
        media, videos, images = _discover_source_media(app)
        state["media"] = media
        state["videos"] = videos
        state["images"] = images
        src_list.delete(0, "end")
        for p in media:
            tag = "VIDEO" if VideoCrusher.is_video_file(p) else "IMAGE"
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
        enc_m = getattr(prof, "encoding_target_mode", "hifi")
        if enc_m in ENCODING_MODE_KEYS:
            mode_var.set(enc_m)
        _update_policy_ui(repopulate=True)

    tape_combo.bind("<<ComboboxSelected>>", lambda _e: set_tape_type(tape_label_to_key.get(tape_var.get(), "type_i")))
    btn_mode_vbi.configure(command=lambda: set_audio_mode("vbi_video_first"))
    btn_mode_split.configure(command=lambda: set_audio_mode("channel_split_music_first"))

    def _on_tk_preset(_e: Any) -> None:
        if state["syncing"]:
            return
        idx = preset_combo.current()
        if 0 <= idx < len(PRESET_ORDER):
            state["preset_key"] = PRESET_ORDER[idx]
            _update_policy_ui(repopulate=False)

    def _on_tk_vbi(_e: Any) -> None:
        if state["syncing"]:
            return
        idx = vbi_combo.current()
        if 0 <= idx < len(vbi_keys):
            state["vbi_key"] = vbi_keys[idx]
            _update_policy_ui(repopulate=False)

    preset_combo.bind("<<ComboboxSelected>>", _on_tk_preset)
    vbi_combo.bind("<<ComboboxSelected>>", _on_tk_vbi)
    btn_fix_safe.configure(command=select_safe_preset)

    btn_encode.configure(
        command=lambda: bridge.encode_video_nbsc(
            _selected_src_media(),
            preset=state["preset_key"],
            color=bool(color_var.get()),
            tape_sim_profile=sim_var.get(),
            encoding_mode=mode_var.get(),
            tape_type=state["tape_type"],
            audio_mode=state["audio_mode"],
            hs_samples=int(hs_var.get()),
            porch_samples=int(porch_var.get()),
            vbi_audio_key=state["vbi_key"],
            audio_cap_db=float(cap_db_var.get()),
            override_empirical_limits=bool(state["override"]),
            auto_crop_black_bars=bool(autocrop_var.get()),
            auto_rotate_vertical=bool(autorot_var.get()),
            max_duration_sec=_tk_max_duration_opt(),
        )
    )
    btn_crush_nbsc.configure(
        command=lambda: bridge.crush_video(
            _selected_src_video(),
            get_profile_key(),
            force_monochrome=False,
            auto_nbsc=True,
            nbsc_preset=state["preset_key"],
            nbsc_color=bool(color_var.get()),
            nbsc_encoding_mode=mode_var.get(),
            nbsc_tape_type=state["tape_type"],
            nbsc_audio_mode=state["audio_mode"],
            nbsc_hs_samples=int(hs_var.get()),
            nbsc_porch_samples=int(porch_var.get()),
            nbsc_vbi_audio_key=state["vbi_key"],
            nbsc_audio_cap_db=float(cap_db_var.get()),
            nbsc_override_limits=bool(state["override"]),
            nbsc_auto_crop=bool(autocrop_var.get()),
            nbsc_auto_rotate_vertical=bool(autorot_var.get()),
            nbsc_max_duration_sec=_tk_max_duration_opt(),
        )
    )
    btn_decode.configure(command=lambda: bridge.decode_nbsc_wav(_selected_wav()))

    _update_policy_ui(repopulate=True)
    refresh_media()

    return {
        "refresh_media": refresh_media,
        "set_override": set_override,
        "set_tape_type": set_tape_type,
        "set_audio_mode": set_audio_mode,
        "sync_from_calibration": sync_from_calibration,
        "select_safe_preset": select_safe_preset,
        "get_state": lambda: {
            "tape_type": state["tape_type"],
            "audio_mode": state["audio_mode"],
            "preset_key": state["preset_key"],
            "vbi_key": state["vbi_key"],
            "override": state["override"],
            "auto_crop_black_bars": bool(autocrop_var.get()),
            "auto_rotate_vertical": bool(autorot_var.get()),
            "max_duration_sec": _tk_max_duration_opt(),
        },
    }
