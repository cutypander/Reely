"""
GUI views (GTK 4.0 and Tkinter) for the Deck Calibration & Characterization Suite.

Strictly 7-bit ASCII, pure-stdlib + lazy imports so GUI startup stays < 0.35s
without importing NumPy, SciPy, or Librosa at module import time.
"""

import os
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple

from Reely_Core.audio.deck_calibration import (
    ENCODING_MODE_KEYS,
    ENCODING_TARGET_MODES,
    TAPE_TYPES,
    TAPE_TYPE_ORDER,
    CalibrationManager,
    CalibrationProfile,
    DeckCalibrator,
    DeckRegistry,
    slugify_deck_id,
)

SIM_CALIBRATION_PROFILES: Tuple[str, ...] = (
    "worn_portable",
    "extreme_wear",
    "aged_ferric",
    "fresh_ferric",
    "diy_fast_1_5x",
    "clean",
)

ROUTING_MODE_OPTIONS: Tuple[Tuple[str, str], ...] = (
    ("same_deck", "(a) Same Deck (Record & Playback)"),
    ("cross_deck", "(b) Existing Registered Deck (Cross-Deck)"),
    ("new_deck", "(c) New Deck (Register & Calibrate)"),
)

ENCODING_MODE_LABELS: Dict[str, str] = dict(ENCODING_TARGET_MODES)


def _list_calibration_wavs(app: Any) -> List[str]:
    """Collect candidate WAV recordings from Convert/Loop_folder/ and Export/ for sweep analysis."""
    dirs = [getattr(app, "received_dir", ""), getattr(app, "export_dir", "")]
    seen = set()
    out: List[str] = []

    def _scan_dir(folder: str, include_subdirs: bool) -> None:
        if not folder or not os.path.isdir(folder):
            return
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return
        for fn in names:
            if fn.startswith(".") or fn == "__pycache__":
                continue
            full = os.path.join(folder, fn)
            if os.path.isdir(full):
                if include_subdirs:
                    _scan_dir(full, False)
                continue
            if not fn.lower().endswith(".wav") or not os.path.isfile(full):
                continue
            rp = os.path.realpath(full)
            if rp not in seen:
                seen.add(rp)
                out.append(full)

    for d in dirs:
        _scan_dir(d, True)
    out.sort(key=lambda p: (0 if "cal" in os.path.basename(p).lower() else 1, os.path.basename(p).lower()))
    return out


def _format_profile_summary(
    prof: CalibrationProfile,
    registry: Optional[DeckRegistry] = None,
) -> Tuple[str, str]:
    """Return `(headline_text, detail_text)` describing current calibration profile & routing."""
    kind, short_badge, badge_detail = prof.status_badge()
    tape_meta = TAPE_TYPES.get(prof.tape_type, TAPE_TYPES["type_i"])
    mode_lbl = ENCODING_MODE_LABELS.get(prof.encoding_target_mode, "Like New / Hi-Fi")
    rec_mode_lbl = ENCODING_MODE_LABELS.get(prof.recommended_encoding_mode, "Like New / Hi-Fi")

    route_str = f"Route: Same Deck ({prof.deck_label})"
    if registry is not None and registry.routing_mode == "cross_deck":
        rec_p = registry.get_deck(registry.recorded_deck_id)
        play_p = registry.get_deck(registry.playback_deck_id)
        rec_n = rec_p.deck_label if rec_p else (registry.recorded_deck_id or "None")
        play_n = play_p.deck_label if play_p else (registry.playback_deck_id or "None")
        route_str = f"Route: Cross-Deck (Rec '{rec_n}' -> Play '{play_n}')"

    if not prof.is_calibrated():
        headline = f"{short_badge} | Mode: {mode_lbl} | Non-Destructive Audio Archival Active"
        detail = (
            f"{route_str} | Selected Tape: {tape_meta['label']}\n"
            f"Run a 4-part Physical Hardware Sweep or Virtual Deck Calibration below to measure capstan speed (0.45x-2.30x), "
            f"wow/flutter TBC sizing, Pre/De-Emphasis EQ, ALC clipping knee, and hum/noise floor. Raw WAVs are never gated."
        )
        return headline, detail

    age = prof.age_days()
    headline = (
        f"{short_badge} | {prof.deck_label} ({tape_meta['label']}) | "
        f"Age: {age:.1f}d / {int(prof.expiry_days)}d | Target: {mode_lbl}"
    )
    alc_txt = "ALC/Clip Knee" if prof.alc_knee_detected else "Linear"
    hpf_txt = f"{prof.hpf_cutoff_hz:.0f} Hz (Hum {prof.hum_peak_hz:.0f} Hz)" if prof.hum_peak_hz > 0 else f"{prof.hpf_cutoff_hz:.0f} Hz"
    sink_v = f"{prof.wpctl_sink_volume:.2f}" if prof.wpctl_sink_volume is not None else "n/a"
    src_v = f"{prof.wpctl_source_volume:.2f}" if prof.wpctl_source_volume is not None else "n/a"
    detail = (
        f"{route_str} | Capstan Speed: {prof.speed_ratio:.4f}x ({prof.speed_offset_pct:+.2f}%) | "
        f"Wow/Flutter: {prof.wow_flutter_pct:.2f}% | Passband: {prof.low_cutoff_hz:.0f} - {prof.usable_ceiling_hz:.0f} Hz\n"
        f"Raw Noise: {prof.noise_floor_dbfs:.1f} dBFS | SNR: {prof.snr_db:.1f} dB | "
        f"TBC Win: {prof.tbc_window_frac:.2f} | Buffer: {prof.recommended_buffer_ms:.0f} ms | "
        f"Rec Mode: {rec_mode_lbl}\n"
        f"TX Gain: {prof.tx_gain:.2f}x ({alc_txt}, Clip {prof.clip_level_dbfs:.1f} dBFS) | "
        f"DCD Squelch: {prof.dcd_squelch_dbfs:.1f} dBFS | Hum HPF: {hpf_txt} | "
        f"wpctl Sink={sink_v} Src={src_v}\n"
        f"{badge_detail}"
    )
    return headline, detail


def _sorted_tone_bars(tone_response_db: Dict[str, float]) -> List[Tuple[int, float]]:
    bars: List[Tuple[int, float]] = []
    for k, v in (tone_response_db or {}).items():
        try:
            bars.append((int(float(k)), float(v)))
        except (TypeError, ValueError):
            continue
    bars.sort(key=lambda item: item[0])
    return bars


def _curve_xy_points(
    bars: List[Tuple[int, float]],
    curve_db: Dict[str, float],
    pad_l: float,
    plot_w: float,
    pad_t: float,
    plot_h: float,
    db_top: float,
    db_bot: float,
) -> List[Tuple[float, float]]:
    """Map an EQ curve dict onto bar-aligned X,Y canvas coordinates for Cairo/Tk overlays."""
    if not bars or not curve_db:
        return []
    parsed: List[Tuple[int, float]] = []
    for k, v in curve_db.items():
        try:
            parsed.append((int(float(k)), float(v)))
        except (TypeError, ValueError):
            continue
    parsed.sort(key=lambda item: item[0])
    if not parsed:
        return []

    bar_freqs = [float(b[0]) for b in bars]
    n_b = len(bar_freqs)
    slot_w = plot_w / float(n_b)
    pts: List[Tuple[float, float]] = []
    for f_hz, val_db in parsed:
        ff = float(f_hz)
        if ff <= bar_freqs[0]:
            pos_i = 0.0
        elif ff >= bar_freqs[-1]:
            pos_i = float(n_b - 1)
        else:
            pos_i = 0.0
            for j in range(n_b - 1):
                if bar_freqs[j] <= ff <= bar_freqs[j + 1]:
                    span_f = max(1.0, bar_freqs[j + 1] - bar_freqs[j])
                    pos_i = float(j) + (ff - bar_freqs[j]) / span_f
                    break
        x = pad_l + (pos_i + 0.5) * slot_w
        clamped = max(db_bot, min(db_top, val_db))
        y = pad_t + (db_top - clamped) / (db_top - db_bot) * plot_h
        pts.append((x, y))
    return pts


def _deck_display_label(prof: CalibrationProfile) -> str:
    tag = "Cal" if prof.is_calibrated() else "Uncal"
    stale_s = "" if (not prof.is_calibrated() or not prof.is_expired()) else " STALE"
    return f"{prof.deck_label} [{tag}{stale_s}] ({prof.speed_ratio:.2f}x)"


def _tape_hint_text(tape_type: str) -> str:
    """Format sweep tone density plus empirical databank boundary limits for `tape_type`."""
    tt = TAPE_TYPES.get(tape_type, TAPE_TYPES["type_i"])
    ladder = tt["ladder_hz"]
    try:
        from Reely_Core.core.empirical_limits import format_tier_summary
        cap_str = format_tier_summary(tape_type)
    except Exception:
        cap_str = ""
    base = (
        f"{tt['label']}: Expected ceiling ~{tt['expected_ceiling_hz']:.0f} Hz | "
        f"4-Part Sweep: 14-pt Log EQ (100-15000 Hz) + 3.5s Pilot + ALC Ramp + 2s Silence (~13.5s) | "
        f"Legacy Ladder: {len(ladder)} pts"
    )
    return f"{base}\n{cap_str}" if cap_str else base


# ---------------------------------------------------------------------
# GTK 4.0 Calibration Page Builder
# ---------------------------------------------------------------------

def build_gtk4_calibration_page(
    *,
    app: Any,
    bridge: Any,
    stack: Any,
    make_gtk_section_header: Callable[[str, str], Any],
    make_gtk_action_button: Callable[[str, str, str], Any],
    append_gtk_ribbon: Callable[..., Any],
    dispatch_gtk: Callable[[Callable[[], None]], None],
    set_status: Callable[[str], None],
    append_log: Callable[[str], None],
    on_profile_changed: Callable[[CalibrationProfile], None],
) -> Dict[str, Any]:
    """Build the GTK 4 Deck Registry & 4-Part Calibration page and return refresh/sync hooks."""
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    reg0 = DeckRegistry.load()
    state: Dict[str, Any] = {
        "registry": reg0,
        "profile": reg0.active_profile(),
        "deck_ids": [],
        "wavs": [],
        "syncing": False,
    }

    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroll.set_vexpand(True)

    v_cal = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    v_cal.add_css_class("card-panel")
    scroll.set_child(v_cal)

    v_cal.append(make_gtk_section_header("Deck Registry & 4-Part Calibration Suite", "calibration"))

    # Status summary banner
    banner_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    banner_card.add_css_class("sub-card")
    headline_lbl = Gtk.Label(label="", xalign=0)
    headline_lbl.add_css_class("section-header")
    headline_lbl.add_css_class("telemetry-mono")
    headline_lbl.set_wrap(True)
    banner_card.append(headline_lbl)

    detail_lbl = Gtk.Label(label="", xalign=0)
    detail_lbl.add_css_class("muted-text")
    detail_lbl.add_css_class("telemetry-mono")
    detail_lbl.set_wrap(True)
    banner_card.append(detail_lbl)
    v_cal.append(banner_card)

    # 3-Option Deck Routing Selector (decks.json)
    route_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    route_card.add_css_class("sub-card")
    route_hdr = Gtk.Label(label="DECK ROUTING & REGISTRY (DELEGATES RECORDED-ON / PLAYED-BACK-ON)", xalign=0)
    route_hdr.add_css_class("sub-card-title")
    route_card.append(route_hdr)

    route_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    route_row.append(Gtk.Label(label="Deck Workflow:"))
    route_mode_dd = Gtk.DropDown(
        model=Gtk.StringList.new([lbl for _k, lbl in ROUTING_MODE_OPTIONS])
    )
    route_row.append(route_mode_dd)
    btn_reg_new = Gtk.Button(label="Register New Deck (Uncalibrated)")
    btn_reg_new.add_css_class("secondary-btn")
    route_row.append(btn_reg_new)
    btn_del_deck = Gtk.Button(label="Delete Selected Deck")
    btn_del_deck.add_css_class("danger-btn")
    route_row.append(btn_del_deck)
    route_card.append(route_row)

    deck_sel_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    deck_sel_row.append(Gtk.Label(label="Recorded-On Deck:"))
    rec_deck_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
    rec_deck_dd.set_hexpand(True)
    deck_sel_row.append(rec_deck_dd)

    deck_sel_row.append(Gtk.Label(label="Played-Back-On Deck:"))
    play_deck_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
    play_deck_dd.set_hexpand(True)
    deck_sel_row.append(play_deck_dd)
    route_card.append(deck_sel_row)
    v_cal.append(route_card)

    # 4-part sweep hardware actions + Frequency Response Chart (primary immediate controls)
    cal_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    cal_card.add_css_class("sub-card")
    cal_hdr = Gtk.Label(label="4-PART PHYSICAL SWEEP & FREQUENCY RESPONSE", xalign=0)
    cal_hdr.add_css_class("sub-card-title")
    cal_card.append(cal_hdr)

    cal_card.append(Gtk.Label(label="Physical Cassette Deck 4-Part Calibration (Raw Capture, Non-Destructive):", xalign=0))
    btn_play_sweep = make_gtk_action_button("1. Play 4-Part Sweep (~13.5s)", "volume_high", "action-btn")
    btn_rec_analyze = make_gtk_action_button("2. Record 16s Return & Analyze", "microphone_alt", "secondary-btn")
    append_gtk_ribbon(cal_card, btn_play_sweep, btn_rec_analyze, sep=False)

    cal_card.append(
        Gtk.Label(
            label="Frequency Response Bars (dB rel. 1 kHz) | Overlay: Amber = Pre-Emphasis (Rec), Cyan = De-Emphasis (Play):",
            xalign=0,
        )
    )
    chart = Gtk.DrawingArea()
    chart.set_content_height(195)
    chart.set_hexpand(True)
    cal_card.append(chart)
    v_cal.append(cal_card)

    # Progressive Disclosure 1: Tape Bias, Target, Bypass, Expiry & Deck Label
    prefs_exp = Gtk.Expander(label="Deck Preferences, Tape Bias & Manual Bypass")
    prefs_exp.set_expanded(False)
    prefs_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    prefs_box.set_margin_top(6)

    cfg_row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    cfg_row1.append(Gtk.Label(label="Tape Bias Type:"))
    tape_dd = Gtk.DropDown(
        model=Gtk.StringList.new([TAPE_TYPES[k]["label"] for k in TAPE_TYPE_ORDER])
    )
    cfg_row1.append(tape_dd)

    cfg_row1.append(Gtk.Label(label="Encoding Target:"))
    enc_mode_dd = Gtk.DropDown(
        model=Gtk.StringList.new([ENCODING_MODE_LABELS[k] for k in ENCODING_MODE_KEYS])
    )
    cfg_row1.append(enc_mode_dd)
    prefs_box.append(cfg_row1)

    tape_hint_lbl = Gtk.Label(label="", xalign=0)
    tape_hint_lbl.add_css_class("muted-text")
    tape_hint_lbl.add_css_class("telemetry-mono")
    tape_hint_lbl.set_wrap(True)
    prefs_box.append(tape_hint_lbl)

    cfg_row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    bypass_chk = Gtk.CheckButton(label="Bypass Calibration (Expect Flat Uncompensated Return)")
    cfg_row2.append(bypass_chk)

    cfg_row2.append(Gtk.Label(label="Expiry (days):"))
    expiry_spin = Gtk.SpinButton.new_with_range(7, 365, 1)
    expiry_spin.set_value(90)
    cfg_row2.append(expiry_spin)
    prefs_box.append(cfg_row2)

    cfg_row3 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    cfg_row3.append(Gtk.Label(label="Deck Label:"))
    deck_entry = Gtk.Entry()
    deck_entry.set_hexpand(True)
    deck_entry.set_placeholder_text("e.g. Living Room Deck / Studio Portable")
    cfg_row3.append(deck_entry)
    btn_save_prefs = make_gtk_action_button("Save Calibration Preferences", "cog", "secondary-btn")
    cfg_row3.append(btn_save_prefs)
    prefs_box.append(cfg_row3)
    prefs_exp.set_child(prefs_box)
    v_cal.append(prefs_exp)

    # Progressive Disclosure 2: Offline WAV Sweep Analysis & Virtual Deck Simulation
    tools_exp = Gtk.Expander(label="Offline Sweep WAV Analysis & Virtual Deck Emulation")
    tools_exp.set_expanded(False)
    tools_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    tools_box.set_margin_top(6)

    wav_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    wav_row.append(Gtk.Label(label="Analyze Existing Sweep WAV:"))
    cal_wav_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
    cal_wav_dd.set_hexpand(True)
    wav_row.append(cal_wav_dd)
    btn_analyze_wav = make_gtk_action_button("Analyze Selected WAV", "checkmark", "secondary-btn")
    wav_row.append(btn_analyze_wav)
    tools_box.append(wav_row)

    sim_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    sim_row.append(Gtk.Label(label="Virtual Deck Emulation Test:"))
    sim_dd = Gtk.DropDown(model=Gtk.StringList.new(list(SIM_CALIBRATION_PROFILES)))
    sim_dd.set_selected(0)
    sim_row.append(sim_dd)
    btn_run_sim = make_gtk_action_button("Run 4-Part Virtual Calibration", "video", "action-btn")
    btn_clear_cal = make_gtk_action_button("Reset / Clear Profile", "delete", "danger-btn")
    sim_row.append(btn_run_sim)
    sim_row.append(btn_clear_cal)
    tools_box.append(sim_row)
    tools_exp.set_child(tools_box)
    v_cal.append(tools_exp)

    def _draw_gtk_chart(_area: Any, cr: Any, width: int, height: int) -> None:
        w = max(240, float(width))
        h = max(120, float(height))
        cr.set_source_rgb(0.05, 0.05, 0.07)
        cr.rectangle(0, 0, w, h)
        cr.fill()

        pad_l, pad_r, pad_t, pad_b = 46.0, 18.0, 16.0, 30.0
        plot_w = max(40.0, w - pad_l - pad_r)
        plot_h = max(40.0, h - pad_t - pad_b)

        db_top, db_bot = 12.0, -27.0
        for db_mark in (6.0, 0.0, -6.0, -12.0, -18.0, -24.0):
            frac = (db_top - db_mark) / (db_top - db_bot)
            y = pad_t + frac * plot_h
            cr.set_source_rgba(0.35, 0.16, 0.20, 0.65 if db_mark == -12.0 else 0.35)
            cr.set_line_width(1.2 if db_mark == -12.0 else 0.8)
            cr.move_to(pad_l, y)
            cr.line_to(pad_l + plot_w, y)
            cr.stroke()
            cr.set_source_rgb(0.65, 0.65, 0.72)
            cr.select_font_face("Monospace")
            cr.set_font_size(9.5)
            cr.move_to(6.0, y + 3.0)
            cr.show_text(f"{int(db_mark):+3d}" if db_mark > 0 else f"{int(db_mark):>3d}dB")

        prof: CalibrationProfile = state["profile"]
        bars = _sorted_tone_bars(prof.tone_response_db)
        if not bars:
            cr.set_source_rgb(0.65, 0.65, 0.72)
            cr.set_font_size(11.0)
            cr.move_to(pad_l + 16.0, pad_t + plot_h * 0.5)
            cr.show_text("No sweep curve captured yet -- run Physical Sweep or Virtual Deck Calibration.")
            return

        n_b = len(bars)
        slot_w = plot_w / float(n_b)
        bar_w = max(8.0, slot_w * 0.68)
        y_floor = pad_t + plot_h

        for idx, (freq_hz, val_db) in enumerate(bars):
            clamped = max(db_bot, min(db_top, float(val_db)))
            y_val = pad_t + (db_top - clamped) / (db_top - db_bot) * plot_h
            bx = pad_l + idx * slot_w + (slot_w - bar_w) * 0.5
            bh_floor = max(4.0, y_floor - y_val)
            if freq_hz > prof.usable_ceiling_hz or clamped < -12.0:
                cr.set_source_rgb(0.60, 0.14, 0.14)
            elif clamped >= -6.0:
                cr.set_source_rgb(0.10, 0.72, 0.45)
            else:
                cr.set_source_rgb(0.88, 0.44, 0.12)
            cr.rectangle(bx, y_val, bar_w, bh_floor)
            cr.fill()

            lbl = f"{freq_hz // 1000}k" if freq_hz >= 1000 and freq_hz % 1000 == 0 else (
                f"{freq_hz / 1000.0:.1f}k" if freq_hz >= 1000 else f"{freq_hz}"
            )
            cr.set_source_rgb(0.84, 0.84, 0.88)
            cr.set_font_size(8.5)
            cr.move_to(bx, h - 10.0)
            cr.show_text(lbl)

        for curve_dict, rgb in (
            (getattr(prof, "pre_emphasis_db", None) or {}, (0.96, 0.62, 0.04)),
            (getattr(prof, "de_emphasis_db", None) or {}, (0.13, 0.83, 0.93)),
        ):
            pts = _curve_xy_points(bars, curve_dict, pad_l, plot_w, pad_t, plot_h, db_top, db_bot)
            if len(pts) >= 2:
                cr.set_source_rgb(*rgb)
                cr.set_line_width(2.0)
                cr.move_to(pts[0][0], pts[0][1])
                for px, py in pts[1:]:
                    cr.line_to(px, py)
                cr.stroke()
                for px, py in pts:
                    cr.arc(px, py, 2.5, 0.0, 6.2831853)
                    cr.fill()

    chart.set_draw_func(_draw_gtk_chart)

    def _selected_tape_key() -> str:
        idx = int(tape_dd.get_selected())
        return TAPE_TYPE_ORDER[idx] if 0 <= idx < len(TAPE_TYPE_ORDER) else "type_i"

    def _selected_enc_mode() -> str:
        idx = int(enc_mode_dd.get_selected())
        return ENCODING_MODE_KEYS[idx] if 0 <= idx < len(ENCODING_MODE_KEYS) else "hifi"

    def _selected_routing_mode() -> str:
        idx = int(route_mode_dd.get_selected())
        return ROUTING_MODE_OPTIONS[idx][0] if 0 <= idx < len(ROUTING_MODE_OPTIONS) else "same_deck"

    def _refresh_deck_dropdowns(reg: DeckRegistry) -> None:
        decks = reg.list_decks()
        ids = [d.deck_id for d in decks]
        labels = [_deck_display_label(d) for d in decks] if decks else ["(No registered decks)"]
        state["deck_ids"] = ids
        rec_deck_dd.set_model(Gtk.StringList.new(labels))
        play_deck_dd.set_model(Gtk.StringList.new(labels))
        if ids:
            rec_id = reg.recorded_deck_id if reg.recorded_deck_id in ids else (reg.active_deck_id if reg.active_deck_id in ids else ids[0])
            play_id = reg.playback_deck_id if reg.playback_deck_id in ids else rec_id
            rec_deck_dd.set_selected(ids.index(rec_id))
            play_deck_dd.set_selected(ids.index(play_id))
        else:
            rec_deck_dd.set_selected(0)
            play_deck_dd.set_selected(0)

        rmode = reg.routing_mode if reg.routing_mode in ("same_deck", "cross_deck", "new_deck") else "same_deck"
        rmode_keys = [k for k, _ in ROUTING_MODE_OPTIONS]
        if rmode in rmode_keys:
            route_mode_dd.set_selected(rmode_keys.index(rmode))
        has_decks = bool(ids)
        rec_deck_dd.set_sensitive(has_decks and rmode != "new_deck")
        play_deck_dd.set_sensitive(has_decks and rmode == "cross_deck")
        btn_del_deck.set_sensitive(has_decks)

    def _sync_ui_from_profile(prof: CalibrationProfile, reg: Optional[DeckRegistry] = None) -> None:
        state["syncing"] = True
        state["profile"] = prof
        if reg is not None:
            state["registry"] = reg
        cur_reg: DeckRegistry = state["registry"]
        try:
            _refresh_deck_dropdowns(cur_reg)
            headline, detail = _format_profile_summary(prof, registry=cur_reg)
            headline_lbl.set_text(headline)
            detail_lbl.set_text(detail)

            if prof.tape_type in TAPE_TYPE_ORDER:
                tape_dd.set_selected(TAPE_TYPE_ORDER.index(prof.tape_type))
            tape_hint_lbl.set_text(_tape_hint_text(prof.tape_type))

            if prof.encoding_target_mode in ENCODING_MODE_KEYS:
                enc_mode_dd.set_selected(ENCODING_MODE_KEYS.index(prof.encoding_target_mode))
            bypass_chk.set_active(bool(prof.bypassed))
            expiry_spin.set_value(float(max(7, min(365, int(prof.expiry_days)))))
            if deck_entry.get_text() != prof.deck_label:
                deck_entry.set_text(prof.deck_label)
            chart.queue_draw()
        finally:
            state["syncing"] = False

    def _selected_wav_path() -> str:
        wavs = state.get("wavs", [])
        idx = int(cal_wav_dd.get_selected())
        return wavs[idx] if 0 <= idx < len(wavs) else ""

    def refresh_wavs() -> None:
        prev = _selected_wav_path()
        wavs = _list_calibration_wavs(app)
        state["wavs"] = wavs
        cal_wav_dd.set_model(Gtk.StringList.new([os.path.basename(w) for w in wavs]))
        if prev and prev in wavs:
            cal_wav_dd.set_selected(wavs.index(prev))
        elif wavs:
            cal_wav_dd.set_selected(0)

    def _commit_profile_to_registry(prof: CalibrationProfile, role: str = "same_deck") -> DeckRegistry:
        reg = DeckRegistry.load()
        reg.upsert_deck(prof, set_active=True, role=role)
        reg.save()
        return reg

    def _on_route_changed(*_a: Any) -> None:
        if state["syncing"]:
            return
        rmode = _selected_routing_mode()
        reg = DeckRegistry.load()
        ids = list(state.get("deck_ids", []))
        if rmode == "new_deck":
            rec_deck_dd.set_sensitive(False)
            play_deck_dd.set_sensitive(False)
            state["syncing"] = True
            try:
                if deck_entry.get_text().strip() in ("", "Uncalibrated Deck"):
                    deck_entry.set_text("")
            finally:
                state["syncing"] = False
            deck_entry.grab_focus()
            set_status("New Deck selected: enter Deck Label, then click Register or Run 4-Part Sweep.")
            return

        if not ids:
            rec_deck_dd.set_sensitive(False)
            play_deck_dd.set_sensitive(False)
            return

        r_idx = int(rec_deck_dd.get_selected())
        p_idx = int(play_deck_dd.get_selected())
        rec_id = ids[r_idx] if 0 <= r_idx < len(ids) else ids[0]
        play_id = ids[p_idx] if (rmode == "cross_deck" and 0 <= p_idx < len(ids)) else rec_id
        reg.set_routing("cross_deck" if rmode == "cross_deck" else "same_deck", rec_id, play_id)
        reg.save()
        prof = reg.active_profile()
        _sync_ui_from_profile(prof, reg=reg)
        on_profile_changed(prof)
        set_status(f"Deck Routing updated ({reg.status_badge()[1]}).")

    def _on_register_new_clicked(*_a: Any) -> None:
        reg = DeckRegistry.load()
        lbl = deck_entry.get_text().strip() or f"Deck {len(reg.decks) + 1}"
        did = slugify_deck_id(lbl)
        if did in reg.decks and did != reg.active_deck_id:
            did = f"{did}_{len(reg.decks) + 1}"
        new_prof = CalibrationProfile(
            deck_id=did,
            deck_label=lbl,
            tape_type=_selected_tape_key(),
            expiry_days=int(expiry_spin.get_value()),
            bypassed=bool(bypass_chk.get_active()),
            encoding_target_mode=_selected_enc_mode(),
        )
        reg.upsert_deck(new_prof, set_active=True, role="same_deck")
        reg.save()
        _sync_ui_from_profile(new_prof, reg=reg)
        on_profile_changed(new_prof)
        append_log(f"\n[CALIBRATION] Registered new uncalibrated deck '{lbl}' ({did}).\n")
        set_status(f"Registered deck '{lbl}' (Uncalibrated).")

    def _on_delete_deck_clicked(*_a: Any) -> None:
        reg = DeckRegistry.load()
        ids = list(state.get("deck_ids", []))
        r_idx = int(rec_deck_dd.get_selected())
        sel_id = ids[r_idx] if 0 <= r_idx < len(ids) else reg.active_deck_id
        if not sel_id:
            return
        reg.delete_deck(sel_id)
        reg.save()
        prof = reg.active_profile()
        _sync_ui_from_profile(prof, reg=reg)
        on_profile_changed(prof)
        append_log(f"\n[CALIBRATION] Deleted deck '{sel_id}' from decks.json.\n")
        set_status(f"Deleted deck '{sel_id}'.")

    def _save_preferences_now() -> None:
        if state["syncing"]:
            return
        reg = DeckRegistry.load()
        prof = reg.active_profile()
        prof.tape_type = _selected_tape_key()
        prof.encoding_target_mode = _selected_enc_mode()
        prof.bypassed = bool(bypass_chk.get_active())
        prof.expiry_days = int(expiry_spin.get_value())
        txt_lbl = deck_entry.get_text().strip()
        if txt_lbl:
            prof.deck_label = txt_lbl
            if not prof.deck_id or prof.deck_id == "uncalibrated_deck":
                prof.deck_id = slugify_deck_id(txt_lbl)
        reg.bypassed = bool(prof.bypassed)
        role_k = "recorded_on" if reg.routing_mode == "cross_deck" else "same_deck"
        reg.upsert_deck(prof, set_active=True, role=role_k)
        reg.save()
        _sync_ui_from_profile(prof, reg=reg)
        on_profile_changed(prof)
        set_status(f"Calibration settings updated ({reg.status_badge()[1]}).")

    def _on_tape_changed(*_a: Any) -> None:
        tk_key = _selected_tape_key()
        tape_hint_lbl.set_text(_tape_hint_text(tk_key))
        if not state["syncing"]:
            _save_preferences_now()

    def _play_sweep_task() -> None:
        tk_key = _selected_tape_key()
        with tempfile.TemporaryDirectory(prefix="nbsc_cal_play_") as td:
            wav_p = os.path.join(td, f"cal_4part_{tk_key}.wav")
            meta = DeckCalibrator.generate_4part_calibration_wav(wav_p, tape_type=tk_key)
            from Reely_Core.audio.audio_hw import AudioHardware, DeviceManager
            _, active_out = DeviceManager.get_active_devices()
            append_log(
                f"\n[CALIBRATION] Playing 4-part {meta['tape_label']} sweep "
                f"({meta['duration_sec']:.1f}s) at unity gain to '{active_out.get('desc', active_out['name'])}'...\n"
            )
            AudioHardware.play_to_tape(wav_p, countdown_sec=3, output_device=active_out, tx_gain=1.0)
            set_status("4-part calibration sweep playback finished.")

    def _rec_analyze_task() -> None:
        tk_key = _selected_tape_key()
        exp_days = int(expiry_spin.get_value())
        enc_mode = _selected_enc_mode()
        d_label = deck_entry.get_text().strip() or "Connected Cassette Deck"
        with tempfile.TemporaryDirectory(prefix="nbsc_cal_rx_") as td:
            rx_wav = os.path.join(td, "cal_4part_return.wav")
            from Reely_Core.audio.audio_hw import AudioHardware, DeviceManager, PipeWireMixer
            active_in, active_out = DeviceManager.get_active_devices()
            wpctl_lvls = PipeWireMixer.capture_baseline_levels(active_in, active_out)
            append_log(
                f"\n[CALIBRATION] Recording 16s 4-part sweep return (raw un-gated WAV) from "
                f"'{active_in.get('desc', active_in['name'])}'...\n"
            )
            AudioHardware.record_from_tape(rx_wav, duration_sec=16, input_device=active_in)
            prof = DeckCalibrator.analyze_4part_calibration_wav(
                rx_wav,
                tape_type=tk_key,
                deck_label=d_label,
                expiry_days=exp_days,
                bypassed=False,
                encoding_target_mode=enc_mode,
                wpctl_levels=wpctl_lvls,
            )
            reg = _commit_profile_to_registry(prof, role="same_deck")
            append_log(
                f"[4-PART CALIBRATION COMPLETE] {prof.deck_label}: Spd={prof.speed_ratio:.3f}x ({prof.speed_offset_pct:+.2f}%), "
                f"Wow={prof.wow_flutter_pct:.2f}%, Ceil={prof.usable_ceiling_hz:.0f} Hz, TXGain={prof.tx_gain:.2f}x, "
                f"Squelch={prof.dcd_squelch_dbfs:.1f} dBFS, HPF={prof.hpf_cutoff_hz:.0f} Hz\n"
            )
            dispatch_gtk(lambda: (_sync_ui_from_profile(prof, reg=reg), on_profile_changed(prof), set_status(f"Calibration Active: {prof.deck_label}")))

    def _analyze_wav_task(wav_p: str) -> None:
        tk_key = _selected_tape_key()
        exp_days = int(expiry_spin.get_value())
        enc_mode = _selected_enc_mode()
        d_label = deck_entry.get_text().strip() or os.path.basename(wav_p)
        try:
            from Reely_Core.audio.audio_hw import DeviceManager, PipeWireMixer
            active_in, active_out = DeviceManager.get_active_devices()
            wpctl_lvls = PipeWireMixer.capture_baseline_levels(active_in, active_out)
        except Exception:
            wpctl_lvls = None
        prof = DeckCalibrator.analyze_calibration_wav(
            wav_p,
            tape_type=tk_key,
            deck_label=d_label,
            expiry_days=exp_days,
            bypassed=False,
            encoding_target_mode=enc_mode,
            wpctl_levels=wpctl_lvls,
        )
        reg = _commit_profile_to_registry(prof, role="same_deck")
        append_log(
            f"\n[CALIBRATION ANALYZED] '{os.path.basename(wav_p)}' -> "
            f"Spd={prof.speed_ratio:.3f}x ({prof.speed_offset_pct:+.2f}%), Ceil={prof.usable_ceiling_hz:.0f} Hz, "
            f"TXGain={prof.tx_gain:.2f}x, HPF={prof.hpf_cutoff_hz:.0f} Hz\n"
        )
        dispatch_gtk(lambda: (_sync_ui_from_profile(prof, reg=reg), on_profile_changed(prof), set_status(f"Analyzed sweep WAV: {os.path.basename(wav_p)}")))

    def _run_sim_task(sim_name: str) -> None:
        tk_key = _selected_tape_key()
        exp_days = int(expiry_spin.get_value())
        custom_lbl = deck_entry.get_text().strip()
        lbl_arg = custom_lbl if (_selected_routing_mode() == "new_deck" and custom_lbl) else None
        append_log(f"\n[CALIBRATION SIM] Profiling virtual cassette deck '{sim_name}' ({tk_key})...\n")
        prof = DeckCalibrator.run_simulated_4part_calibration(
            sim_profile=sim_name,
            tape_type=tk_key,
            deck_label=lbl_arg,
            expiry_days=exp_days,
            bypassed=False,
        )
        reg = _commit_profile_to_registry(prof, role="same_deck")
        append_log(
            f"[CALIBRATION SIM READY] {prof.deck_label}: Spd={prof.speed_ratio:.3f}x ({prof.speed_offset_pct:+.2f}%), "
            f"Wow={prof.wow_flutter_pct:.2f}%, Ceil={prof.usable_ceiling_hz:.0f} Hz, SNR={prof.snr_db:.1f} dB, "
            f"TXGain={prof.tx_gain:.2f}x\n"
        )
        dispatch_gtk(lambda: (_sync_ui_from_profile(prof, reg=reg), on_profile_changed(prof), set_status(f"Virtual Calibration Complete: {prof.deck_label}")))

    def _on_clear_clicked(*_a: Any) -> None:
        prof = CalibrationManager.clear()
        reg = DeckRegistry.load()
        _sync_ui_from_profile(prof, reg=reg)
        on_profile_changed(prof)
        append_log("\n[CALIBRATION] Registry cleared / reset.\n")
        set_status("Calibration registry reset.")

    route_mode_dd.connect("notify::selected", _on_route_changed)
    rec_deck_dd.connect("notify::selected", _on_route_changed)
    play_deck_dd.connect("notify::selected", _on_route_changed)
    btn_reg_new.connect("clicked", _on_register_new_clicked)
    btn_del_deck.connect("clicked", _on_delete_deck_clicked)
    tape_dd.connect("notify::selected", _on_tape_changed)
    enc_mode_dd.connect("notify::selected", lambda *_a: _save_preferences_now())
    bypass_chk.connect("toggled", lambda *_a: _save_preferences_now())
    btn_save_prefs.connect("clicked", lambda *_a: _save_preferences_now())
    btn_play_sweep.connect("clicked", lambda *_a: bridge.run_in_background(_play_sweep_task, "Playing 4-Part Calibration Sweep..."))
    btn_rec_analyze.connect("clicked", lambda *_a: bridge.run_in_background(_rec_analyze_task, "Recording & Analyzing 4-Part Sweep..."))

    def _on_analyze_selected(*_a: Any) -> None:
        sel_wav = _selected_wav_path()
        if sel_wav:
            bridge.run_in_background(lambda p=sel_wav: _analyze_wav_task(p), "Analyzing Sweep WAV...")
        else:
            set_status("Select a recorded sweep WAV from received_audio/ or export/.")

    btn_analyze_wav.connect("clicked", _on_analyze_selected)
    btn_run_sim.connect(
        "clicked",
        lambda *_a: bridge.run_in_background(
            lambda s=SIM_CALIBRATION_PROFILES[
                sim_dd.get_selected() if sim_dd.get_selected() < len(SIM_CALIBRATION_PROFILES) else 0
            ]: _run_sim_task(s),
            "Running 4-Part Virtual Deck Calibration...",
        ),
    )
    btn_clear_cal.connect("clicked", _on_clear_clicked)

    _sync_ui_from_profile(state["profile"], reg=state["registry"])
    refresh_wavs()
    stack.add_named(scroll, "calibration")

    return {
        "sync_profile": _sync_ui_from_profile,
        "refresh_wavs": refresh_wavs,
        "get_profile": lambda: state["profile"],
        "get_registry": lambda: state["registry"],
        "set_routing_mode": lambda mode_key: (
            route_mode_dd.set_selected([k for k, _ in ROUTING_MODE_OPTIONS].index(mode_key))
            if mode_key in [k for k, _ in ROUTING_MODE_OPTIONS]
            else None
        ),
    }


# ---------------------------------------------------------------------
# Tkinter Calibration Page Builder
# ---------------------------------------------------------------------

def build_tk_calibration_page(
    *,
    app: Any,
    bridge: Any,
    parent_page: Any,
    make_tk_section_header: Callable[[Any, str, str], None],
    make_tk_ribbon: Callable[..., Any],
    dispatch_tk: Callable[[Callable[[], None]], None],
    set_status: Callable[[str], None],
    append_log: Callable[[str], None],
    on_profile_changed: Callable[[CalibrationProfile], None],
    bg_input: str = "#16161a",
    fg_main: str = "#f5f5f7",
    fg_muted: str = "#a1a1aa",
) -> Dict[str, Any]:
    """Build the Tkinter Deck Registry & 4-Part Calibration Suite page."""
    import tkinter as tk
    from tkinter import ttk

    reg0 = DeckRegistry.load()
    state: Dict[str, Any] = {
        "registry": reg0,
        "profile": reg0.active_profile(),
        "deck_ids": [],
        "wavs": [],
        "syncing": False,
    }

    make_tk_section_header(parent_page, "Deck Registry & 4-Part Calibration Suite", "calibration")

    headline_var = tk.StringVar(value="")
    detail_var = tk.StringVar(value="")
    ttk.Label(parent_page, textvariable=headline_var, style="Card.TLabel", font=("Sans", 10, "bold")).pack(anchor="w", pady=(0, 2))
    ttk.Label(parent_page, textvariable=detail_var, style="Muted.TLabel", wraplength=720).pack(anchor="w", pady=(0, 6))

    route_key_to_lbl = {k: lbl for k, lbl in ROUTING_MODE_OPTIONS}
    route_lbl_to_key = {lbl: k for k, lbl in ROUTING_MODE_OPTIONS}
    tape_label_to_key = {TAPE_TYPES[k]["label"]: k for k in TAPE_TYPE_ORDER}
    tape_key_to_label = {k: TAPE_TYPES[k]["label"] for k in TAPE_TYPE_ORDER}
    enc_label_to_key = {ENCODING_MODE_LABELS[k]: k for k in ENCODING_MODE_KEYS}
    enc_key_to_label = {k: ENCODING_MODE_LABELS[k] for k in ENCODING_MODE_KEYS}

    route_row = ttk.Frame(parent_page, style="Card.TFrame")
    route_row.pack(fill="x", pady=3)
    ttk.Label(route_row, text="Workflow:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    route_var = tk.StringVar(value=route_key_to_lbl.get(reg0.routing_mode, ROUTING_MODE_OPTIONS[0][1]))
    route_combo = ttk.Combobox(route_row, textvariable=route_var, values=list(route_lbl_to_key.keys()), state="readonly", width=36)
    route_combo.pack(side="left", padx=(0, 8))
    ttk.Button(route_row, text="Register New Deck", style="Secondary.TButton", command=lambda: _on_register_new()).pack(side="left", padx=(0, 6))
    btn_del_deck = ttk.Button(route_row, text="Delete Deck", style="Secondary.TButton", command=lambda: _on_delete_deck())
    btn_del_deck.pack(side="left")

    deck_row = ttk.Frame(parent_page, style="Card.TFrame")
    deck_row.pack(fill="x", pady=3)
    ttk.Label(deck_row, text="Recorded-On:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    rec_deck_var = tk.StringVar(value="")
    rec_deck_combo = ttk.Combobox(deck_row, textvariable=rec_deck_var, values=[], state="readonly", width=26)
    rec_deck_combo.pack(side="left", padx=(0, 10))
    ttk.Label(deck_row, text="Played-Back-On:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    play_deck_var = tk.StringVar(value="")
    play_deck_combo = ttk.Combobox(deck_row, textvariable=play_deck_var, values=[], state="readonly", width=26)
    play_deck_combo.pack(side="left")

    row1 = ttk.Frame(parent_page, style="Card.TFrame")
    row1.pack(fill="x", pady=3)
    ttk.Label(row1, text="Tape Type:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    tape_var = tk.StringVar(value=tape_key_to_label.get(state["profile"].tape_type, tape_key_to_label["type_i"]))
    tape_combo = ttk.Combobox(row1, textvariable=tape_var, values=list(tape_label_to_key.keys()), state="readonly", width=26)
    tape_combo.pack(side="left", padx=(0, 12))

    ttk.Label(row1, text="Encoding Target:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    enc_var = tk.StringVar(value=enc_key_to_label.get(state["profile"].encoding_target_mode, enc_key_to_label["hifi"]))
    enc_combo = ttk.Combobox(row1, textvariable=enc_var, values=list(enc_label_to_key.keys()), state="readonly", width=28)
    enc_combo.pack(side="left")

    tape_hint_var = tk.StringVar(value="")
    ttk.Label(parent_page, textvariable=tape_hint_var, style="Muted.TLabel", wraplength=720).pack(anchor="w", pady=(2, 4))

    row2 = ttk.Frame(parent_page, style="Card.TFrame")
    row2.pack(fill="x", pady=3)
    bypass_var = tk.BooleanVar(value=bool(state["profile"].bypassed))
    ttk.Checkbutton(row2, text="Bypass Calibration (Expect Flat Return)", style="Sub.TCheckbutton", variable=bypass_var).pack(side="left", padx=(0, 12))
    ttk.Label(row2, text="Expiry (days):", style="Card.TLabel").pack(side="left", padx=(0, 4))
    expiry_var = tk.IntVar(value=int(state["profile"].expiry_days))
    tk.Spinbox(
        row2,
        from_=7,
        to=365,
        textvariable=expiry_var,
        width=5,
        bg=bg_input,
        fg=fg_main,
        insertbackground=fg_main,
        buttonbackground="#27272e",
        disabledbackground="#141418",
        disabledforeground="#71717a",
        readonlybackground=bg_input,
        selectbackground="#b91c1c",
        selectforeground="#ffffff",
        relief="flat",
        bd=0,
        highlightthickness=1,
        highlightbackground="#33333a",
        highlightcolor="#dc2626",
    ).pack(side="left", padx=(0, 10))
    ttk.Label(row2, text="Deck Label:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    deck_var = tk.StringVar(value=state["profile"].deck_label)
    deck_entry_tk = ttk.Entry(row2, textvariable=deck_var, width=28)
    deck_entry_tk.pack(side="left", fill="x", expand=True, padx=(0, 6))
    ttk.Button(row2, text="Save Prefs", style="Secondary.TButton", command=lambda: _save_preferences_now()).pack(side="left")

    ribbon_hw = make_tk_ribbon(parent_page)
    ttk.Button(ribbon_hw, text="1. Play 4-Part Sweep (~13.5s)", command=lambda: bridge.run_in_background(_play_sweep_task, "Playing 4-Part Sweep...")).pack(side="left", padx=(0, 6))
    ttk.Button(ribbon_hw, text="2. Record 16s Return & Analyze", style="Secondary.TButton", command=lambda: bridge.run_in_background(_rec_analyze_task, "Recording 4-Part Calibration Sweep...")).pack(side="left", padx=(0, 6))

    wav_row = ttk.Frame(parent_page, style="Card.TFrame")
    wav_row.pack(fill="x", pady=3)
    ttk.Label(wav_row, text="Sweep WAV:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    wav_var = tk.StringVar(value="")
    wav_combo = ttk.Combobox(wav_row, textvariable=wav_var, values=[], state="readonly", width=40)
    wav_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
    ttk.Button(wav_row, text="Analyze WAV", style="Secondary.TButton", command=lambda: _on_analyze_selected()).pack(side="left")

    sim_row = ttk.Frame(parent_page, style="Card.TFrame")
    sim_row.pack(fill="x", pady=3)
    ttk.Label(sim_row, text="Virtual Deck Sim:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    sim_var = tk.StringVar(value=SIM_CALIBRATION_PROFILES[0])
    ttk.Combobox(sim_row, textvariable=sim_var, values=list(SIM_CALIBRATION_PROFILES), state="readonly", width=22).pack(side="left", padx=(0, 8))
    ttk.Button(sim_row, text="Run 4-Part Virtual Cal", command=lambda: bridge.run_in_background(lambda s=sim_var.get(): _run_sim_task(s), "Running 4-Part Virtual Calibration...")).pack(side="left", padx=(0, 6))
    ttk.Button(sim_row, text="Reset / Clear", style="Secondary.TButton", command=lambda: _on_clear()).pack(side="left")

    ttk.Label(
        parent_page,
        text="Frequency Response Bars (dB rel. 1 kHz) | Amber Line = Pre-Emphasis (Rec), Cyan Line = De-Emphasis (Play):",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(4, 0))
    chart_canvas = tk.Canvas(parent_page, height=175, bg="#0d0d11", highlightthickness=1, highlightbackground="#28171a")
    chart_canvas.pack(fill="x", pady=(2, 2))

    def _draw_tk_chart(prof: CalibrationProfile) -> None:
        chart_canvas.delete("all")
        w = max(460, int(chart_canvas.winfo_width() or 600))
        h = max(145, int(chart_canvas.winfo_height() or 175))
        pad_l, pad_r, pad_t, pad_b = 44, 14, 14, 24
        pw = max(60, w - pad_l - pad_r)
        ph = max(40, h - pad_t - pad_b)
        db_top, db_bot = 12.0, -27.0

        for db_m in (6.0, 0.0, -6.0, -12.0, -18.0, -24.0):
            y = pad_t + (db_top - db_m) / (db_top - db_bot) * ph
            chart_canvas.create_line(pad_l, y, pad_l + pw, y, fill="#58222a" if db_m == -12.0 else "#22181c")
            chart_canvas.create_text(22, y, text=f"{int(db_m):+d}dB" if db_m > 0 else f"{int(db_m)}dB", fill=fg_muted, font=("Monospace", 8))

        bars = _sorted_tone_bars(prof.tone_response_db)
        if not bars:
            chart_canvas.create_text(
                pad_l + pw * 0.5,
                pad_t + ph * 0.5,
                text="No sweep curve captured yet -- run Sweep or Virtual Deck Calibration.",
                fill=fg_muted,
                font=("Sans", 9),
            )
            return

        slot_w = pw / float(len(bars))
        bar_w = max(8.0, slot_w * 0.65)
        y_floor = pad_t + ph
        for idx, (freq_hz, val_db) in enumerate(bars):
            clamped = max(db_bot, min(db_top, float(val_db)))
            y_val = pad_t + (db_top - clamped) / (db_top - db_bot) * ph
            bx = pad_l + idx * slot_w + (slot_w - bar_w) * 0.5
            color = "#991b1b" if (freq_hz > prof.usable_ceiling_hz or clamped < -12.0) else (
                "#10b981" if clamped >= -6.0 else "#ea580c"
            )
            chart_canvas.create_rectangle(bx, y_val, bx + bar_w, y_floor, fill=color, outline="")
            lbl = f"{freq_hz // 1000}k" if freq_hz >= 1000 and freq_hz % 1000 == 0 else (
                f"{freq_hz / 1000.0:.1f}k" if freq_hz >= 1000 else f"{freq_hz}"
            )
            chart_canvas.create_text(bx + bar_w * 0.5, h - 10, text=lbl, fill="#d4d4d8", font=("Monospace", 8))

        for curve_dict, color_hex in (
            (getattr(prof, "pre_emphasis_db", None) or {}, "#f59e0b"),
            (getattr(prof, "de_emphasis_db", None) or {}, "#22d3ee"),
        ):
            pts = _curve_xy_points(bars, curve_dict, float(pad_l), float(pw), float(pad_t), float(ph), db_top, db_bot)
            if len(pts) >= 2:
                flat = [coord for pt in pts for coord in pt]
                chart_canvas.create_line(*flat, fill=color_hex, width=2)

    chart_canvas.bind("<Configure>", lambda _e: _draw_tk_chart(state["profile"]))

    def _refresh_deck_combos(reg: DeckRegistry) -> None:
        decks = reg.list_decks()
        ids = [d.deck_id for d in decks]
        labels = [_deck_display_label(d) for d in decks] if decks else ["(No registered decks)"]
        state["deck_ids"] = ids
        rec_deck_combo["values"] = labels
        play_deck_combo["values"] = labels
        if ids:
            rec_id = reg.recorded_deck_id if reg.recorded_deck_id in ids else (reg.active_deck_id if reg.active_deck_id in ids else ids[0])
            play_id = reg.playback_deck_id if reg.playback_deck_id in ids else rec_id
            rec_deck_var.set(labels[ids.index(rec_id)])
            play_deck_var.set(labels[ids.index(play_id)])
        else:
            rec_deck_var.set(labels[0])
            play_deck_var.set(labels[0])

        rmode = reg.routing_mode if reg.routing_mode in route_key_to_lbl else "same_deck"
        route_var.set(route_key_to_lbl[rmode])
        rec_deck_combo.configure(state="readonly" if (ids and rmode != "new_deck") else "disabled")
        play_deck_combo.configure(state="readonly" if (ids and rmode == "cross_deck") else "disabled")
        btn_del_deck.configure(state="normal" if ids else "disabled")

    def _sync_ui_from_profile(prof: CalibrationProfile, reg: Optional[DeckRegistry] = None) -> None:
        state["syncing"] = True
        state["profile"] = prof
        if reg is not None:
            state["registry"] = reg
        cur_reg: DeckRegistry = state["registry"]
        try:
            _refresh_deck_combos(cur_reg)
            headline, detail = _format_profile_summary(prof, registry=cur_reg)
            headline_var.set(headline)
            detail_var.set(detail)
            tape_var.set(tape_key_to_label.get(prof.tape_type, tape_key_to_label["type_i"]))
            tape_hint_var.set(_tape_hint_text(prof.tape_type))
            enc_var.set(enc_key_to_label.get(prof.encoding_target_mode, enc_key_to_label["hifi"]))
            bypass_var.set(bool(prof.bypassed))
            expiry_var.set(int(prof.expiry_days))
            deck_var.set(prof.deck_label)
            _draw_tk_chart(prof)
        finally:
            state["syncing"] = False

    def refresh_wavs() -> None:
        wavs = _list_calibration_wavs(app)
        state["wavs"] = wavs
        names = [os.path.basename(w) for w in wavs]
        wav_combo["values"] = names
        if wavs and wav_var.get() not in names:
            wav_var.set(names[0])
        elif not wavs:
            wav_var.set("")

    def _on_route_changed(*_a: Any) -> None:
        if state["syncing"]:
            return
        rmode = route_lbl_to_key.get(route_var.get(), "same_deck")
        reg = DeckRegistry.load()
        ids = list(state.get("deck_ids", []))
        if rmode == "new_deck":
            rec_deck_combo.configure(state="disabled")
            play_deck_combo.configure(state="disabled")
            if deck_var.get().strip() == "Uncalibrated Deck":
                deck_var.set("")
            deck_entry_tk.focus_set()
            set_status("New Deck selected: enter Deck Label, then Register or Run 4-Part Sweep.")
            return
        if not ids:
            rec_deck_combo.configure(state="disabled")
            play_deck_combo.configure(state="disabled")
            return
        r_idx = rec_deck_combo.current()
        p_idx = play_deck_combo.current()
        rec_id = ids[r_idx] if 0 <= r_idx < len(ids) else ids[0]
        play_id = ids[p_idx] if (rmode == "cross_deck" and 0 <= p_idx < len(ids)) else rec_id
        reg.set_routing("cross_deck" if rmode == "cross_deck" else "same_deck", rec_id, play_id)
        reg.save()
        prof = reg.active_profile()
        _sync_ui_from_profile(prof, reg=reg)
        on_profile_changed(prof)
        set_status(f"Deck Routing updated ({reg.status_badge()[1]}).")

    def _safe_expiry() -> int:
        try:
            return max(7, min(365, int(expiry_var.get())))
        except Exception:
            return 90

    def _on_register_new() -> None:
        reg = DeckRegistry.load()
        lbl = deck_var.get().strip() or f"Deck {len(reg.decks) + 1}"
        did = slugify_deck_id(lbl)
        if did in reg.decks and did != reg.active_deck_id:
            did = f"{did}_{len(reg.decks) + 1}"
        new_prof = CalibrationProfile(
            deck_id=did,
            deck_label=lbl,
            tape_type=tape_label_to_key.get(tape_var.get(), "type_i"),
            expiry_days=_safe_expiry(),
            bypassed=bool(bypass_var.get()),
            encoding_target_mode=enc_label_to_key.get(enc_var.get(), "hifi"),
        )
        reg.upsert_deck(new_prof, set_active=True, role="same_deck")
        reg.save()
        _sync_ui_from_profile(new_prof, reg=reg)
        on_profile_changed(new_prof)
        set_status(f"Registered deck '{lbl}' (Uncalibrated).")

    def _on_delete_deck() -> None:
        reg = DeckRegistry.load()
        ids = list(state.get("deck_ids", []))
        r_idx = rec_deck_combo.current()
        sel_id = ids[r_idx] if 0 <= r_idx < len(ids) else reg.active_deck_id
        if not sel_id:
            return
        reg.delete_deck(sel_id)
        reg.save()
        prof = reg.active_profile()
        _sync_ui_from_profile(prof, reg=reg)
        on_profile_changed(prof)
        set_status(f"Deleted deck '{sel_id}'.")

    def _save_preferences_now() -> None:
        if state["syncing"]:
            return
        reg = DeckRegistry.load()
        prof = reg.active_profile()
        prof.tape_type = tape_label_to_key.get(tape_var.get(), "type_i")
        prof.encoding_target_mode = enc_label_to_key.get(enc_var.get(), "hifi")
        prof.bypassed = bool(bypass_var.get())
        prof.expiry_days = _safe_expiry()
        if deck_var.get().strip():
            prof.deck_label = deck_var.get().strip()
            if not prof.deck_id or prof.deck_id == "uncalibrated_deck":
                prof.deck_id = slugify_deck_id(prof.deck_label)
        reg.bypassed = bool(prof.bypassed)
        role_k = "recorded_on" if reg.routing_mode == "cross_deck" else "same_deck"
        reg.upsert_deck(prof, set_active=True, role=role_k)
        reg.save()
        _sync_ui_from_profile(prof, reg=reg)
        on_profile_changed(prof)
        set_status(f"Calibration updated ({reg.status_badge()[1]}).")

    def _play_sweep_task() -> None:
        tk_key = tape_label_to_key.get(tape_var.get(), "type_i")
        with tempfile.TemporaryDirectory(prefix="nbsc_cal_play_") as td:
            wav_p = os.path.join(td, f"cal_4part_{tk_key}.wav")
            DeckCalibrator.generate_4part_calibration_wav(wav_p, tape_type=tk_key)
            from Reely_Core.audio.audio_hw import AudioHardware, DeviceManager
            _, active_out = DeviceManager.get_active_devices()
            append_log(f"\n[CALIBRATION] Playing 4-part {tk_key} sweep at unity gain...\n")
            AudioHardware.play_to_tape(wav_p, countdown_sec=3, output_device=active_out, tx_gain=1.0)
            set_status("4-part calibration sweep playback finished.")

    def _rec_analyze_task() -> None:
        tk_key = tape_label_to_key.get(tape_var.get(), "type_i")
        enc_mode = enc_label_to_key.get(enc_var.get(), "hifi")
        exp_days = _safe_expiry()
        d_label = deck_var.get().strip() or "Connected Cassette Deck"
        with tempfile.TemporaryDirectory(prefix="nbsc_cal_rx_") as td:
            rx_wav = os.path.join(td, "cal_4part_return.wav")
            from Reely_Core.audio.audio_hw import AudioHardware, DeviceManager, PipeWireMixer
            active_in, active_out = DeviceManager.get_active_devices()
            wpctl_lvls = PipeWireMixer.capture_baseline_levels(active_in, active_out)
            AudioHardware.record_from_tape(rx_wav, duration_sec=16, input_device=active_in)
            prof = DeckCalibrator.analyze_4part_calibration_wav(
                rx_wav, tape_type=tk_key, deck_label=d_label,
                expiry_days=exp_days, bypassed=False, encoding_target_mode=enc_mode,
                wpctl_levels=wpctl_lvls,
            )
            reg = DeckRegistry.load()
            reg.upsert_deck(prof, set_active=True, role="same_deck")
            reg.save()
            dispatch_tk(lambda: (_sync_ui_from_profile(prof, reg=reg), on_profile_changed(prof), set_status(f"Calibration Active: {prof.deck_label}")))

    def _analyze_wav_task(wav_p: str) -> None:
        tk_key = tape_label_to_key.get(tape_var.get(), "type_i")
        enc_mode = enc_label_to_key.get(enc_var.get(), "hifi")
        exp_days = _safe_expiry()
        d_label = deck_var.get().strip() or os.path.basename(wav_p)
        try:
            from Reely_Core.audio.audio_hw import DeviceManager, PipeWireMixer
            active_in, active_out = DeviceManager.get_active_devices()
            wpctl_lvls = PipeWireMixer.capture_baseline_levels(active_in, active_out)
        except Exception:
            wpctl_lvls = None
        prof = DeckCalibrator.analyze_calibration_wav(
            wav_p, tape_type=tk_key, deck_label=d_label,
            expiry_days=exp_days, bypassed=False, encoding_target_mode=enc_mode,
            wpctl_levels=wpctl_lvls,
        )
        reg = DeckRegistry.load()
        reg.upsert_deck(prof, set_active=True, role="same_deck")
        reg.save()
        dispatch_tk(lambda: (_sync_ui_from_profile(prof, reg=reg), on_profile_changed(prof), set_status(f"Analyzed: {os.path.basename(wav_p)}")))

    def _run_sim_task(sim_name: str) -> None:
        tk_key = tape_label_to_key.get(tape_var.get(), "type_i")
        exp_days = _safe_expiry()
        custom_lbl = deck_var.get().strip()
        lbl_arg = custom_lbl if (route_lbl_to_key.get(route_var.get()) == "new_deck" and custom_lbl) else None
        prof = DeckCalibrator.run_simulated_4part_calibration(
            sim_profile=sim_name, tape_type=tk_key, deck_label=lbl_arg, expiry_days=exp_days, bypassed=False,
        )
        reg = DeckRegistry.load()
        reg.upsert_deck(prof, set_active=True, role="same_deck")
        reg.save()
        dispatch_tk(lambda: (_sync_ui_from_profile(prof, reg=reg), on_profile_changed(prof), set_status(f"Virtual Calibration Complete: {prof.deck_label}")))

    def _on_analyze_selected() -> None:
        idx = wav_combo.current()
        if 0 <= idx < len(state["wavs"]):
            bridge.run_in_background(lambda p=state["wavs"][idx]: _analyze_wav_task(p), "Analyzing Sweep WAV...")
        else:
            set_status("Select a recorded sweep WAV first.")

    def _on_clear() -> None:
        prof = CalibrationManager.clear()
        reg = DeckRegistry.load()
        _sync_ui_from_profile(prof, reg=reg)
        on_profile_changed(prof)
        set_status("Calibration registry reset.")

    route_combo.bind("<<ComboboxSelected>>", _on_route_changed)
    rec_deck_combo.bind("<<ComboboxSelected>>", _on_route_changed)
    play_deck_combo.bind("<<ComboboxSelected>>", _on_route_changed)
    tape_combo.bind("<<ComboboxSelected>>", lambda _e: _save_preferences_now())
    enc_combo.bind("<<ComboboxSelected>>", lambda _e: _save_preferences_now())
    bypass_var.trace_add("write", lambda *_a: _save_preferences_now())

    _sync_ui_from_profile(state["profile"], reg=state["registry"])
    refresh_wavs()

    return {
        "sync_profile": _sync_ui_from_profile,
        "refresh_wavs": refresh_wavs,
        "get_profile": lambda: state["profile"],
        "get_registry": lambda: state["registry"],
    }
