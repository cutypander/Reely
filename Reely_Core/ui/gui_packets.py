"""GTK 4 & Tkinter Installed Packets management view, left-fade honeycomb backdrop & install modal."""

import math
from typing import Any, Callable, Dict, List, Optional, Tuple

PACKET_CATALOG: Tuple[Dict[str, Any], ...] = (
    {
        "id": "GUI",
        "title": "GUI",
        "role": "interface",
        "builtin_core": True,
        "icon": "system",
        "short_desc": "GTK 4 / Tkinter desktop studio interface",
        "overview_text": (
            "Provides the Reely graphical desktop workspace (GTK 4.0 and Tkinter fallback). "
            "Disabled automatically if free RAM drops below 250 MB during boot."
        ),
        "workspaces": ("Desktop Studio UI",),
        "section_keys": (),
        "category_keys": (),
        "dashboard_keys": (),
    },
    {
        "id": "CLI",
        "title": "CLI",
        "role": "interface",
        "builtin_core": True,
        "icon": "code_block",
        "short_desc": "Interactive terminal menu & headless subcommands",
        "overview_text": (
            "Provides the lightweight interactive terminal menu and headless subcommands "
            "(encode, decode, nbsc, music, text, sandbox). Always reachable via emergency '--cli'."
        ),
        "workspaces": ("Interactive CLI", "Headless Subcommands"),
        "section_keys": (),
        "category_keys": (),
        "dashboard_keys": (),
    },
    {
        "id": "Data_Archival",
        "title": "Data_Archival",
        "role": "feature",
        "builtin_core": False,
        "icon": "file",
        "short_desc": "UTF-8 FSK data blocks & tape archives",
        "overview_text": (
            "Encodes and decodes UTF-8 block-parsed text notes, documents, scripts, and bulk "
            "CRC32/SHA-256 compressed archives onto standard audio cassettes with verified bit-exact checksums."
        ),
        "workspaces": ("Text & Data Storage", "Bulk File Archive", "Export File", "Decode Saved WAV"),
        "section_keys": ("text_storage", "convert", "export_file", "decode"),
        "category_keys": ("cat_data",),
        "dashboard_keys": ("text_storage",),
    },
    {
        "id": "Music",
        "title": "Music",
        "role": "feature",
        "builtin_core": False,
        "icon": "music",
        "short_desc": "Audio -> MIDI -> 3-voice SID translator",
        "overview_text": (
            "Filters source recordings to tape/SID passbands, extracts polyphonic MIDI via HPSS or "
            "Omni-Transcription, compiles 3-voice MOS 6581 SID arrangements, and imports/exports audio, MIDI, and SID."
        ),
        "workspaces": ("Music Translator",),
        "section_keys": ("music_trans",),
        "category_keys": (),
        "dashboard_keys": ("music_trans",),
    },
    {
        "id": "NBSC_Plus",
        "title": "NBSC_Plus",
        "role": "feature",
        "builtin_core": False,
        "icon": "video",
        "short_desc": "NBSC+ analog video encode, decode & live CRT receiver",
        "overview_text": (
            "Encodes video and images into NBSC+ analog baseband WAVs (VBI audio or L/R split), "
            "demodulates saved tape recordings to MP4, drives the Live CRT receiver, and exports playable WAV or MP4 directly."
        ),
        "workspaces": ("Video Encoding", "Live NBSC+ Video"),
        "section_keys": ("video_encode", "nbsc_live"),
        "category_keys": (),
        "dashboard_keys": ("video_encode", "nbsc_live"),
    },
    {
        "id": "Retro_Emu",
        "title": "Retro_Emu",
        "role": "feature",
        "builtin_core": False,
        "icon": "play_icon",
        "short_desc": "Safe WAV header parser, SID emulator & retro games",
        "overview_text": (
            "Audits WAV headers non-destructively in the Mystery Sandbox, recognizes C64/ZX/MSX/BBC "
            "binaries, emulates MOS 6510/6581 programs with explicit confirmation, and imports/exports retro files."
        ),
        "workspaces": ("Mystery Sandbox", "Legacy / Games"),
        "section_keys": ("sandbox", "games"),
        "category_keys": ("cat_retro",),
        "dashboard_keys": ("sandbox",),
    },
)

PACKET_IDS: Tuple[str, ...] = tuple(str(spec["id"]) for spec in PACKET_CATALOG)

_LOCKOUT_TOOLTIP = (
    "Cannot disable the last remaining interface packet (GUI or CLI must stay enabled). "
    "Re-enable the other interface first, or use '--cli' for emergency CLI access."
)


def _get_packet_spec(packet_id: str) -> Optional[Dict[str, Any]]:
    for spec in PACKET_CATALOG:
        if spec["id"] == packet_id:
            return spec
    return None


def _default_get_suppress_prompt() -> bool:
    try:
        from Reely_Core.ui.gui import SettingsManager

        return bool(SettingsManager.load().get("suppress_packet_install_prompt", False))
    except Exception:
        return False


def _default_set_suppress_prompt(suppress: bool) -> None:
    try:
        from Reely_Core.ui.gui import SettingsManager

        cfg = SettingsManager.load()
        cfg["suppress_packet_install_prompt"] = bool(suppress)
        SettingsManager.save(cfg)
    except Exception:
        pass


def set_widget_packet_locked(widget: Any, locked: bool) -> None:
    """Apply or clear `.packet-locked` (~45% opacity) styling on a GTK 4 widget."""
    if widget is None:
        return
    try:
        if locked:
            widget.add_css_class("packet-locked")
        else:
            widget.remove_css_class("packet-locked")
    except Exception:
        pass


def _build_left_fade_honeycomb_surface(
    width: int,
    height: int,
    hex_r: float = 16.0,
    fade_frac: float = 0.50,
) -> Optional[Any]:
    """
    Pre-render the Reely dark-maroon hexagonal honeycomb grid anchored at the left
    edge (`x = 0`) and masked horizontally so opacity fades smoothly to 0% by
    `x = width * fade_frac` (center / halfway point), uniformly top-to-bottom.
    """
    try:
        import cairo

        w = max(64, int(width))
        h = max(64, int(height))
        fade_end_x = max(16.0, float(w) * max(0.05, min(1.0, float(fade_frac))))

        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        cr = cairo.Context(surf)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.0)
        cr.paint()

        cr.push_group()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0.35, 0.06, 0.06, 1.0)  # Deep dark maroon (#590F0F)
        cr.set_line_width(1.2)
        cr.set_line_join(cairo.LINE_JOIN_MITER)

        dx = math.sqrt(3.0) * float(hex_r)
        dy = 1.5 * float(hex_r)
        max_col = int(math.ceil((fade_end_x + hex_r * 2.0) / dx)) + 1
        max_row = int(math.ceil(float(h) / dy)) + 2
        x_limit = fade_end_x + float(hex_r) + 2.0

        for row_i in range(-1, max_row):
            hy = float(row_i) * dy
            x_off = (0.5 * dx) if (row_i & 1) else 0.0
            for col_i in range(-1, max_col):
                hx = float(col_i) * dx + x_off
                if hx - float(hex_r) > x_limit:
                    continue
                for k in range(6):
                    ang = math.radians(60 * k - 30)
                    vx = hx + float(hex_r) * math.cos(ang)
                    vy = hy + float(hex_r) * math.sin(ang)
                    if k == 0:
                        cr.move_to(vx, vy)
                    else:
                        cr.line_to(vx, vy)
                cr.close_path()
                cr.stroke()

        grid_pattern = cr.pop_group()
        # Horizontal left-to-center fade mask (uniform across full vertical height)
        mask = cairo.LinearGradient(0.0, 0.0, fade_end_x, 0.0)
        mask.add_color_stop_rgba(0.00, 0.0, 0.0, 0.0, 0.62)
        mask.add_color_stop_rgba(0.35, 0.0, 0.0, 0.0, 0.48)
        mask.add_color_stop_rgba(0.65, 0.0, 0.0, 0.0, 0.24)
        mask.add_color_stop_rgba(0.88, 0.0, 0.0, 0.0, 0.06)
        mask.add_color_stop_rgba(1.00, 0.0, 0.0, 0.0, 0.00)

        cr.set_operator(cairo.OPERATOR_OVER)
        cr.set_source(grid_pattern)
        cr.mask(mask)
        surf.flush()
        return surf
    except Exception:
        return None


def show_packet_install_prompt(
    packet_name: str,
    on_confirm: Optional[Callable[[], None]] = None,
    *,
    parent_window: Optional[Any] = None,
    get_suppress_flag: Optional[Callable[[], bool]] = None,
    set_suppress_flag: Optional[Callable[[bool], None]] = None,
    on_cancel: Optional[Callable[[], None]] = None,
    respect_suppress: bool = False,
    present: bool = True,
) -> Optional[Any]:
    """
    Display a dark-themed confirmation modal asking to install `packet_name`.

    When `respect_suppress=True` and the persisted `suppress_packet_install_prompt`
    flag is True, skips showing the dialog and invokes `on_confirm()` directly.
    """
    getter = get_suppress_flag or _default_get_suppress_prompt
    setter = set_suppress_flag or _default_set_suppress_prompt

    if respect_suppress and bool(getter()):
        if on_confirm is not None:
            on_confirm()
        return None

    import gi

    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, Gtk

    dlg = Gtk.Window()
    dlg.set_title("Install Packet")
    dlg.set_modal(True)
    dlg.set_resizable(False)
    dlg.set_default_size(430, -1)
    dlg.add_css_class("packet-modal-window")
    if parent_window is not None:
        try:
            dlg.set_transient_for(parent_window)
        except Exception:
            pass

    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
    card.add_css_class("packet-modal-card")
    dlg.set_child(card)

    prompt_lbl = Gtk.Label(label=f"Would you like to install {packet_name}?", xalign=0.5)
    prompt_lbl.set_halign(Gtk.Align.CENTER)
    prompt_lbl.set_wrap(True)
    prompt_lbl.add_css_class("packet-modal-title")
    card.append(prompt_lbl)

    btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    btn_row.set_halign(Gtk.Align.CENTER)

    btn_install = Gtk.Button(label="Install")
    btn_install.add_css_class("action-btn")
    btn_install.set_size_request(112, -1)

    btn_no = Gtk.Button(label="No")
    btn_no.add_css_class("secondary-btn")
    btn_no.set_size_request(112, -1)

    btn_row.append(btn_install)
    btn_row.append(btn_no)
    card.append(btn_row)

    mute_chk = Gtk.CheckButton(
        label="Don't show this confirmation when clicking uninstalled sidebar items"
    )
    mute_chk.add_css_class("packet-modal-mute-chk")
    mute_chk.set_halign(Gtk.Align.CENTER)
    mute_chk.set_active(bool(getter()))
    card.append(mute_chk)

    resolved = {"done": False}

    def _finish_confirm(*_a: Any) -> None:
        if resolved["done"]:
            return
        resolved["done"] = True
        new_suppress = bool(mute_chk.get_active())
        if new_suppress != bool(getter()):
            setter(new_suppress)
        try:
            dlg.close()
        except Exception:
            pass
        if on_confirm is not None:
            on_confirm()

    def _finish_cancel(*_a: Any) -> None:
        if resolved["done"]:
            return
        resolved["done"] = True
        try:
            dlg.close()
        except Exception:
            pass
        if on_cancel is not None:
            on_cancel()

    btn_install.connect("clicked", _finish_confirm)
    btn_no.connect("clicked", _finish_cancel)

    key_ctl = Gtk.EventControllerKey()

    def _on_key(_ctl: Any, keyval: int, _kc: int, _st: Any) -> bool:
        if keyval == Gdk.KEY_Escape:
            _finish_cancel()
            return True
        return False

    key_ctl.connect("key-pressed", _on_key)
    dlg.add_controller(key_ctl)

    dlg._prompt_lbl = prompt_lbl
    dlg._btn_install = btn_install
    dlg._btn_no = btn_no
    dlg._mute_chk = mute_chk

    if present:
        dlg.present()
    return dlg


def build_gtk4_packets_page(
    *,
    stack: Any,
    get_gtk_texture: Callable[[str], Optional[Any]],
    make_gtk_action_button: Callable[[str, str, str], Any],
    set_status: Callable[[str], None],
    append_log: Callable[[str], None],
    parent_window: Optional[Any] = None,
    get_suppress_flag: Optional[Callable[[], bool]] = None,
    set_suppress_flag: Optional[Callable[[bool], None]] = None,
    alive_flag: Optional[Dict[str, bool]] = None,
    packet_registry: Optional[Any] = None,
    on_rescan: Optional[Callable[[], Any]] = None,
    on_install_confirmed: Optional[Callable[[str], Any]] = None,
    on_toggle_enabled: Optional[Callable[[str, bool], Any]] = None,
) -> Dict[str, Any]:
    """Build the clean GTK 4 Installed Packets view with left-to-center honeycomb backdrop."""
    import cairo
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    getter = get_suppress_flag or _default_get_suppress_prompt
    setter = set_suppress_flag or _default_set_suppress_prompt

    overlay = Gtk.Overlay()
    overlay.add_css_class("packets-page")
    overlay.set_hexpand(True)
    overlay.set_vexpand(True)

    bg_canvas = Gtk.DrawingArea()
    bg_canvas.set_hexpand(True)
    bg_canvas.set_vexpand(True)
    bg_canvas.set_can_target(False)
    overlay.set_child(bg_canvas)

    hc_cache: Dict[str, Any] = {"w": 0, "h": 0, "surf": _build_left_fade_honeycomb_surface(900, 620)}
    if hc_cache["surf"] is not None:
        hc_cache["w"], hc_cache["h"] = 900, 620

    def _draw_bg(_area: Any, cr: Any, width: int, height: int) -> None:
        if alive_flag is not None and not alive_flag.get("ok", True):
            return
        cr.set_source_rgb(0.0863, 0.0863, 0.0941)  # #161618 matte charcoal
        cr.paint()
        if width <= 0 or height <= 0:
            return
        if hc_cache["surf"] is None or hc_cache["w"] != width or hc_cache["h"] != height:
            hc_cache["surf"] = _build_left_fade_honeycomb_surface(width, height, hex_r=16.0, fade_frac=0.50)
            hc_cache["w"] = width
            hc_cache["h"] = height
        if hc_cache["surf"] is not None:
            cr.set_source_surface(hc_cache["surf"], 0.0, 0.0)
            cr.paint()

    bg_canvas.set_draw_func(_draw_bg)

    scroll = Gtk.ScrolledWindow()
    scroll.add_css_class("packets-scroll")
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroll.set_hexpand(True)
    scroll.set_vexpand(True)
    overlay.add_overlay(scroll)

    outer_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    outer_col.set_hexpand(True)
    outer_col.set_vexpand(True)
    scroll.set_child(outer_col)

    content_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    content_col.set_halign(Gtk.Align.CENTER)
    content_col.set_size_request(760, -1)
    content_col.set_margin_top(18)
    content_col.set_margin_bottom(22)
    content_col.set_margin_start(22)
    content_col.set_margin_end(22)
    outer_col.append(content_col)

    # Header card with edition pill & Rescan Keys placeholder button
    header_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    header_card.add_css_class("packets-header-box")

    hdr_left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    hdr_left.set_hexpand(True)
    hdr_title = Gtk.Label(label="Installed Packets", xalign=0.0)
    hdr_title.add_css_class("packets-title")
    hdr_left.append(hdr_title)

    hdr_sub = Gtk.Label(
        label="Inspect modular feature packs, read packet details, and manage install prompts.",
        xalign=0.0,
    )
    hdr_sub.add_css_class("muted-text")
    hdr_sub.set_wrap(True)
    hdr_left.append(hdr_sub)
    header_card.append(hdr_left)

    hdr_right = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    hdr_right.set_valign(Gtk.Align.CENTER)

    edition_badge = Gtk.Label(label="Edition: Reely (All Packets Active)")
    edition_badge.add_css_class("packet-edition-badge")
    edition_badge.add_css_class("telemetry-mono")
    hdr_right.append(edition_badge)

    def set_edition_badge(text: str, is_lite: Optional[bool] = None) -> None:
        txt = str(text)
        edition_badge.set_text(txt)
        lite_flag = ("Reely-Lite" in txt) if is_lite is None else bool(is_lite)
        if lite_flag:
            edition_badge.add_css_class("packet-edition-lite")
        else:
            edition_badge.remove_css_class("packet-edition-lite")

    rescan_btn = make_gtk_action_button("Rescan Keys", "circle_dots", "secondary-btn")

    def _on_rescan_clicked(*_a: Any) -> None:
        if on_rescan is not None:
            on_rescan()
            return
        if packet_registry is not None:
            packet_registry.rescan(create_dirs=True)
            sync_from_registry(packet_registry)
            append_log(f"\n[PACKETS] Rescanned packet keys -> {packet_registry.edition_badge_text}\n")
            set_status(f"Packet keys rescanned: {packet_registry.edition_badge_text}")
            return
        append_log("\n[PACKETS] Rescan Keys requested (standalone preview: all 4 packets active).\n")
        set_status("Packet keys rescanned (UI preview: all 4 packets active).")

    rescan_btn.connect("clicked", _on_rescan_clicked)
    hdr_right.append(rescan_btn)
    header_card.append(hdr_right)
    content_col.append(header_card)

    # Prompt re-enable bar synced cleanly with suppress_packet_install_prompt
    pref_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    pref_bar.add_css_class("packets-pref-bar")

    prompt_chk = Gtk.CheckButton(
        label="Show confirmation prompt when clicking uninstalled sidebar items"
    )
    prompt_chk.set_hexpand(True)
    sync_guard = {"active": False}

    def sync_prompt_pref() -> None:
        sync_guard["active"] = True
        try:
            prompt_chk.set_active(not bool(getter()))
        finally:
            sync_guard["active"] = False

    def _on_prompt_toggled(chk: Any) -> None:
        if sync_guard["active"]:
            return
        show_prompt = bool(chk.get_active())
        setter(not show_prompt)
        state_lbl = "enabled" if show_prompt else "muted"
        set_status(f"Sidebar packet install confirmation prompt {state_lbl}.")

    sync_prompt_pref()
    prompt_chk.connect("toggled", _on_prompt_toggled)
    pref_bar.append(prompt_chk)

    pref_hint = Gtk.Label(label="Persisted in Settings", xalign=1.0)
    pref_hint.add_css_class("muted-text")
    pref_bar.append(pref_hint)
    content_col.append(pref_bar)

    lazy_info_lbl = Gtk.Label(
        label=(
            "Disabled packets are skipped completely on startup (0 bytes RAM). "
            "Disabling an already-loaded packet takes full effect cleanly after restarting Reely."
        ),
        xalign=0.0,
    )
    lazy_info_lbl.add_css_class("muted-text")
    lazy_info_lbl.set_wrap(True)
    content_col.append(lazy_info_lbl)

    restart_banner_lbl = Gtk.Label(label="", xalign=0.0)
    restart_banner_lbl.add_css_class("dcd-warning-banner")
    restart_banner_lbl.set_wrap(True)
    restart_banner_lbl.set_visible(False)
    content_col.append(restart_banner_lbl)

    # Packet Cards (Interface + Feature packets)
    installed_state: Dict[str, bool] = {spec["id"]: True for spec in PACKET_CATALOG}
    enabled_state: Dict[str, bool] = {spec["id"]: True for spec in PACKET_CATALOG}
    loaded_ram_state: Dict[str, bool] = {spec["id"]: False for spec in PACKET_CATALOG}
    restart_required_packets: set = set()
    toggle_sync_guard = {"active": False}
    cards: Dict[str, Dict[str, Any]] = {}
    cards_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    content_col.append(cards_box)

    def _can_disable_local(pid: str, reg: Optional[Any] = None) -> Tuple[bool, str]:
        spec = _get_packet_spec(pid)
        if spec is None or spec.get("role") != "interface":
            return True, ""
        if reg is not None and hasattr(reg, "can_disable_packet"):
            return reg.can_disable_packet(pid)
        if not enabled_state.get(pid, True):
            return True, ""
        others = [
            s["id"]
            for s in PACKET_CATALOG
            if s.get("role") == "interface" and s["id"] != pid and enabled_state.get(s["id"], True)
        ]
        if not others:
            return False, _LOCKOUT_TOOLTIP
        return True, ""

    def _refresh_card_visuals(pid: str, reg: Optional[Any] = None) -> None:
        entry = cards.get(pid)
        if not entry:
            return
        spec = _get_packet_spec(pid) or {}
        installed = bool(installed_state.get(pid, True))
        enabled = bool(enabled_state.get(pid, True))
        badge_w = entry["badge"]
        btn_w = entry["action_btn"]
        sw_w = entry["enable_switch"]
        sw_lbl = entry["enable_lbl"]

        badge_w.remove_css_class("packet-badge-locked")
        badge_w.remove_css_class("packet-badge-installed")
        if not installed:
            badge_w.set_text("Not Installed")
            badge_w.add_css_class("packet-badge-locked")
            if btn_w is not None:
                btn_w._lbl.set_text("Install")
                btn_w.remove_css_class("secondary-btn")
                btn_w.add_css_class("action-btn")
        elif enabled:
            badge_w.set_text("Installed")
            badge_w.add_css_class("packet-badge-installed")
            if btn_w is not None:
                btn_w._lbl.set_text("Remove")
                btn_w.remove_css_class("action-btn")
                btn_w.add_css_class("secondary-btn")
        else:
            badge_w.set_text("Disabled")
            badge_w.add_css_class("packet-badge-locked")
            if btn_w is not None:
                btn_w._lbl.set_text("Remove")
                btn_w.remove_css_class("action-btn")
                btn_w.add_css_class("secondary-btn")

        toggle_sync_guard["active"] = True
        try:
            if bool(sw_w.get_active()) != enabled:
                sw_w.set_active(enabled)
        finally:
            toggle_sync_guard["active"] = False
        sw_lbl.set_text("Enabled" if enabled else "Disabled")

        if spec.get("role") == "interface":
            can_dis, reason = _can_disable_local(pid, reg=reg)
            locked_last = enabled and (not can_dis)
            sw_w.set_sensitive(not locked_last)
            sw_w.set_tooltip_text(_LOCKOUT_TOOLTIP if locked_last else (reason or f"Toggle {pid} interface at boot"))
        else:
            sw_w.set_sensitive(installed)
            if not installed:
                sw_w.set_tooltip_text(f"Install '{pid}' before enabling.")
            elif pid in restart_required_packets or (not enabled and loaded_ram_state.get(pid, False)):
                sw_w.set_tooltip_text("Disabled for future boots; restart Reely to unload already-imported modules from RAM.")
            else:
                sw_w.set_tooltip_text(f"Enable or disable '{pid}' lazy loading on startup.")

    def _refresh_all_lockout_and_banner(reg: Optional[Any] = None) -> None:
        for s in PACKET_CATALOG:
            _refresh_card_visuals(s["id"], reg=reg)
        if restart_required_packets:
            names = ", ".join(sorted(restart_required_packets))
            restart_banner_lbl.set_text(
                f"Restart required to unload already-imported module(s) from RAM: {names}. "
                f"(They will not load on next launch.)"
            )
            restart_banner_lbl.set_visible(True)
        else:
            restart_banner_lbl.set_visible(False)

    def set_packet_installed(packet_id: str, installed: bool) -> None:
        installed_state[packet_id] = bool(installed)
        _refresh_all_lockout_and_banner(reg=packet_registry)

    def open_install_prompt(
        packet_id: str,
        on_confirm: Optional[Callable[[], None]] = None,
        respect_suppress: bool = False,
        present: bool = True,
    ) -> Optional[Any]:
        spec = _get_packet_spec(packet_id)
        disp_name = spec["title"] if spec else str(packet_id)

        def _wrapped_confirm() -> None:
            sync_prompt_pref()
            if on_confirm is not None:
                on_confirm()
            else:
                append_log(
                    f"\n[PACKETS] Install confirmed for '{disp_name}' -- live packet actuation will be wired in the next step.\n"
                )
                set_status(f"Install placeholder confirmed for {disp_name}.")

        return show_packet_install_prompt(
            disp_name,
            on_confirm=_wrapped_confirm,
            parent_window=parent_window,
            get_suppress_flag=getter,
            set_suppress_flag=setter,
            respect_suppress=respect_suppress,
            present=present,
        )

    for spec in PACKET_CATALOG:
        pid = spec["id"]
        is_iface = spec.get("role") == "interface"
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("packet-card")

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)

        icon_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        icon_wrap.add_css_class("packet-icon-wrap")
        icon_wrap.set_valign(Gtk.Align.CENTER)
        tex = get_gtk_texture(spec["icon"]) or get_gtk_texture("code_block")
        if tex is not None:
            img = Gtk.Image.new_from_paintable(tex)
            img.set_pixel_size(22)
            icon_wrap._tex = tex
            icon_wrap.append(img)
        top_row.append(icon_wrap)

        meta_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        meta_col.set_hexpand(True)
        meta_col.set_valign(Gtk.Align.CENTER)

        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_lbl = Gtk.Label(label=spec["title"], xalign=0.0)
        title_lbl.add_css_class("packet-card-title")
        title_row.append(title_lbl)

        role_chip = Gtk.Label(label="Interface" if is_iface else "Feature")
        role_chip.add_css_class("packet-ws-chip")
        title_row.append(role_chip)

        status_badge = Gtk.Label(label="Installed")
        status_badge.add_css_class("packet-badge-installed")
        status_badge.add_css_class("telemetry-mono")
        title_row.append(status_badge)
        meta_col.append(title_row)

        desc_lbl = Gtk.Label(label=spec["short_desc"], xalign=0.0)
        desc_lbl.add_css_class("packet-card-desc")
        desc_lbl.set_wrap(True)
        meta_col.append(desc_lbl)
        top_row.append(meta_col)

        ctrl_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        ctrl_row.set_valign(Gtk.Align.CENTER)

        enable_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        enable_box.set_valign(Gtk.Align.CENTER)
        enable_lbl = Gtk.Label(label="Enabled", xalign=1.0)
        enable_lbl.add_css_class("muted-text")
        enable_lbl.add_css_class("telemetry-mono")
        enable_sw = Gtk.Switch()
        enable_sw.set_active(True)
        enable_sw.set_valign(Gtk.Align.CENTER)
        enable_box.append(enable_lbl)
        enable_box.append(enable_sw)
        ctrl_row.append(enable_box)

        if not is_iface:
            action_btn = make_gtk_action_button("Remove", "delete", "secondary-btn")
            action_btn.set_valign(Gtk.Align.CENTER)

            def _on_action_clicked(_btn: Any, p_id: str = pid, p_title: str = spec["title"]) -> None:
                if installed_state.get(p_id, True):
                    append_log(
                        f"\n[PACKETS] Remove requested for '{p_title}' -- remove or move Reely_Core/{p_id}/packet.json "
                        f"and click Rescan Keys to switch to Reely-Lite manually.\n"
                    )
                    set_status(f"Packet '{p_title}' is currently active (verified via packet.json key).")
                else:
                    confirm_cb = (
                        (lambda pid_c=p_id: on_install_confirmed(pid_c))
                        if on_install_confirmed is not None
                        else None
                    )
                    open_install_prompt(
                        p_id,
                        on_confirm=confirm_cb,
                        respect_suppress=False,
                        present=True,
                    )

            action_btn.connect("clicked", _on_action_clicked)
            ctrl_row.append(action_btn)
        else:
            action_btn = None

        def _on_enable_toggled(sw: Any, _pspec: Any, p_id: str = pid) -> None:
            if toggle_sync_guard["active"]:
                return
            want_en = bool(sw.get_active())
            active_reg = packet_registry
            if not want_en:
                can_dis, reason = _can_disable_local(p_id, reg=active_reg)
                if not can_dis:
                    toggle_sync_guard["active"] = True
                    try:
                        sw.set_active(True)
                    finally:
                        toggle_sync_guard["active"] = False
                    set_status(reason)
                    append_log(f"\n[PACKETS] {reason}\n")
                    _refresh_all_lockout_and_banner(reg=active_reg)
                    return

            if on_toggle_enabled is not None:
                res = on_toggle_enabled(p_id, want_en) or {}
                if res.get("locked_out"):
                    enabled_state[p_id] = True
                    _refresh_all_lockout_and_banner(reg=active_reg)
                    return
                enabled_state[p_id] = bool(res.get("enabled", want_en))
                loaded_ram = bool(res.get("loaded_in_ram", loaded_ram_state.get(p_id, False)))
                restart_req = bool(res.get("restart_required", (not enabled_state[p_id]) and loaded_ram))
            elif active_reg is not None and hasattr(active_reg, "set_packet_enabled"):
                res = active_reg.set_packet_enabled(p_id, want_en, raise_on_lockout=False)
                if res.get("locked_out"):
                    enabled_state[p_id] = True
                    _refresh_all_lockout_and_banner(reg=active_reg)
                    set_status(res.get("message", _LOCKOUT_TOOLTIP))
                    return
                enabled_state[p_id] = bool(res.get("enabled", want_en))
                loaded_ram = bool(res.get("loaded_in_ram", False))
                restart_req = bool(res.get("restart_required", False))
                if res.get("message"):
                    append_log(f"\n[PACKETS] {res['message']}\n")
                    set_status(res["message"])
            else:
                enabled_state[p_id] = want_en
                restart_req = (not want_en) and bool(loaded_ram_state.get(p_id, False))

            if enabled_state[p_id]:
                restart_required_packets.discard(p_id)
            elif restart_req:
                restart_required_packets.add(p_id)

            _refresh_all_lockout_and_banner(reg=active_reg)

        enable_sw.connect("notify::active", _on_enable_toggled)
        top_row.append(ctrl_row)
        card.append(top_row)

        # Collapsible "Information" dropdown showing packet overview & included workspaces
        info_exp = Gtk.Expander(label="Information")
        info_exp.add_css_class("packet-info-expander")
        info_exp.set_expanded(False)

        info_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        info_body.add_css_class("packet-info-body")

        overview_hdr = Gtk.Label(label="OVERVIEW", xalign=0.0)
        overview_hdr.add_css_class("packet-info-heading")
        info_body.append(overview_hdr)

        overview_lbl = Gtk.Label(label=spec["overview_text"], xalign=0.0)
        overview_lbl.add_css_class("packet-info-text")
        overview_lbl.set_wrap(True)
        info_body.append(overview_lbl)

        ws_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ws_row.set_margin_top(2)
        ws_caption = Gtk.Label(label="Workspaces:", xalign=0.0)
        ws_caption.add_css_class("muted-text")
        ws_row.append(ws_caption)
        for ws_name in spec["workspaces"]:
            chip = Gtk.Label(label=ws_name)
            chip.add_css_class("packet-ws-chip")
            ws_row.append(chip)
        info_body.append(ws_row)

        info_exp.set_child(info_body)
        card.append(info_exp)
        cards_box.append(card)

        cards[pid] = {
            "card": card,
            "badge": status_badge,
            "action_btn": action_btn,
            "enable_switch": enable_sw,
            "enable_lbl": enable_lbl,
            "expander": info_exp,
            "overview_lbl": overview_lbl,
        }

    def sync_from_registry(reg: Optional[Any] = None) -> None:
        active_reg = reg if reg is not None else packet_registry
        if active_reg is None:
            _refresh_all_lockout_and_banner(reg=None)
            return
        set_edition_badge(active_reg.edition_badge_text, is_lite=active_reg.is_lite)
        for spec in PACKET_CATALOG:
            pid = spec["id"]
            st = active_reg.get_status(pid) if hasattr(active_reg, "get_status") else None
            installed_state[pid] = bool(active_reg.is_installed(pid))
            enabled_state[pid] = bool(active_reg.is_enabled(pid)) if hasattr(active_reg, "is_enabled") else True
            loaded_ram_state[pid] = bool(st.loaded_in_ram) if st is not None else False
            if enabled_state[pid]:
                restart_required_packets.discard(pid)
            elif loaded_ram_state[pid]:
                restart_required_packets.add(pid)
            entry = cards.get(pid)
            if entry is not None and st is not None and entry["action_btn"] is not None:
                entry["action_btn"].set_tooltip_text(st.reason)
        _refresh_all_lockout_and_banner(reg=active_reg)

    sync_from_registry(packet_registry)

    stack.add_named(overlay, "packets")

    return {
        "overlay": overlay,
        "bg_canvas": bg_canvas,
        "rescan_btn": rescan_btn,
        "prompt_chk": prompt_chk,
        "edition_badge": edition_badge,
        "restart_banner_lbl": restart_banner_lbl,
        "cards": cards,
        "sync_prompt_pref": sync_prompt_pref,
        "sync_from_registry": sync_from_registry,
        "set_packet_installed": set_packet_installed,
        "set_edition_badge": set_edition_badge,
        "set_edition_label": lambda txt: set_edition_badge(str(txt)),
        "open_install_prompt": open_install_prompt,
        "get_state": lambda: {
            "edition_text": edition_badge.get_text(),
            "suppress_prompt": not bool(prompt_chk.get_active()),
            "packet_ids": [spec["id"] for spec in PACKET_CATALOG],
            "installed_map": dict(installed_state),
            "enabled_map": dict(enabled_state),
            "badge_texts": {k: v["badge"].get_text() for k, v in cards.items()},
            "action_labels": {
                k: (v["action_btn"]._lbl.get_text() if v["action_btn"] is not None else "Core")
                for k, v in cards.items()
            },
            "toggle_sensitive_map": {k: bool(v["enable_switch"].get_sensitive()) for k, v in cards.items()},
            "toggle_tooltips": {k: (v["enable_switch"].get_tooltip_text() or "") for k, v in cards.items()},
            "restart_required_packets": sorted(restart_required_packets),
            "restart_banner_visible": bool(restart_banner_lbl.get_visible()),
            "expanded_map": {k: bool(v["expander"].get_expanded()) for k, v in cards.items()},
            "honeycomb_ready": bool(hc_cache["surf"] is not None),
        },
    }


def build_tk_packets_page(
    *,
    parent_page: Any,
    make_tk_section_header: Callable[[Any, str, str], None],
    set_status: Callable[[str], None],
    append_log: Callable[[str], None],
    get_suppress_flag: Optional[Callable[[], bool]] = None,
    set_suppress_flag: Optional[Callable[[bool], None]] = None,
    bg_input: str = "#111114",
    fg_main: str = "#e4e4e7",
    fg_muted: str = "#9ca3af",
    packet_registry: Optional[Any] = None,
    on_rescan: Optional[Callable[[], Any]] = None,
    on_toggle_enabled: Optional[Callable[[str, bool], Any]] = None,
) -> Dict[str, Any]:
    """Build the Tkinter fallback Installed Packets view with Information dropdowns."""
    import tkinter as tk
    from tkinter import ttk

    getter = get_suppress_flag or _default_get_suppress_prompt
    setter = set_suppress_flag or _default_set_suppress_prompt

    make_tk_section_header(parent_page, "Installed Packets", "packets")

    top_row = ttk.Frame(parent_page, style="Card.TFrame")
    top_row.pack(fill="x", pady=(0, 6))

    ed_text = packet_registry.edition_badge_text if packet_registry is not None else "Edition: Reely (All Packets Active)"
    ed_lite = bool(packet_registry.is_lite) if packet_registry is not None else False
    ed_lbl = tk.Label(
        top_row,
        text=ed_text,
        bg="#78350f" if ed_lite else "#064e3b",
        fg="#fde68a" if ed_lite else "#6ee7b7",
        padx=8,
        pady=3,
        font=("Monospace", 8, "bold"),
    )
    ed_lbl.pack(side="left")

    def _tk_rescan() -> None:
        if on_rescan is not None:
            on_rescan()
            return
        if packet_registry is not None:
            packet_registry.rescan(create_dirs=True)
            ed_lbl.configure(
                text=packet_registry.edition_badge_text,
                bg="#78350f" if packet_registry.is_lite else "#064e3b",
                fg="#fde68a" if packet_registry.is_lite else "#6ee7b7",
            )
            append_log(f"\n[PACKETS] Rescanned packet keys -> {packet_registry.edition_badge_text}\n")
            set_status(f"Packet keys rescanned: {packet_registry.edition_badge_text}")
            return
        append_log("\n[PACKETS] Rescan Keys requested (UI preview).\n")
        set_status("Packet keys rescanned (UI preview: all 4 packets active).")

    ttk.Button(
        top_row,
        text="Rescan Keys",
        style="Secondary.TButton",
        command=_tk_rescan,
    ).pack(side="right")

    show_prompt_var = tk.BooleanVar(value=(not bool(getter())))

    def _on_tk_prompt_toggle() -> None:
        show_p = bool(show_prompt_var.get())
        setter(not show_p)
        set_status(f"Sidebar packet install confirmation prompt {'enabled' if show_p else 'muted'}.")

    ttk.Checkbutton(
        parent_page,
        text="Show confirmation prompt when clicking uninstalled sidebar items",
        style="Sub.TCheckbutton",
        variable=show_prompt_var,
        command=_on_tk_prompt_toggle,
    ).pack(anchor="w", pady=(0, 8))

    ttk.Label(
        parent_page,
        text="Disabled packets skip loading at boot (0 bytes RAM). Disabling an already-loaded packet requires a restart to unload.",
        style="Muted.TLabel",
        wraplength=680,
    ).pack(anchor="w", pady=(0, 4))

    restart_var_tk = tk.StringVar(value="")
    ttk.Label(parent_page, textvariable=restart_var_tk, style="Muted.TLabel", wraplength=680).pack(anchor="w", pady=(0, 4))

    tk_enabled: Dict[str, bool] = {
        spec["id"]: (
            bool(packet_registry.is_enabled(spec["id"]))
            if packet_registry is not None and hasattr(packet_registry, "is_enabled")
            else True
        )
        for spec in PACKET_CATALOG
    }
    tk_restart_pkts: set = set()
    tk_cards: Dict[str, Dict[str, Any]] = {}
    tk_sync = {"active": False}

    def _tk_sync_lockout_and_banner() -> None:
        for s in PACKET_CATALOG:
            pid = s["id"]
            c = tk_cards.get(pid)
            if not c:
                continue
            en = bool(tk_enabled.get(pid, True))
            tk_sync["active"] = True
            try:
                c["var"].set(en)
            finally:
                tk_sync["active"] = False
            if s.get("role") == "interface":
                others = [
                    x["id"] for x in PACKET_CATALOG
                    if x.get("role") == "interface" and x["id"] != pid and tk_enabled.get(x["id"], True)
                ]
                locked = en and (not others)
                c["chk"].configure(state="disabled" if locked else "normal")
                c["hint"].configure(text="(Required: last interface)" if locked else "")
            else:
                inst = packet_registry.is_installed(pid) if packet_registry is not None else True
                c["chk"].configure(state="normal" if inst else "disabled")
                c["hint"].configure(text="")
        if tk_restart_pkts:
            restart_var_tk.set(
                f"Restart required to unload already-imported modules from RAM: {', '.join(sorted(tk_restart_pkts))}."
            )
        else:
            restart_var_tk.set("")

    for spec in PACKET_CATALOG:
        pid = spec["id"]
        is_iface = spec.get("role") == "interface"
        card = tk.Frame(
            parent_page,
            bg=bg_input,
            highlightbackground="#2b2124",
            highlightthickness=1,
            padx=10,
            pady=8,
        )
        card.pack(fill="x", pady=(0, 6))

        row = tk.Frame(card, bg=bg_input)
        row.pack(fill="x")

        tk.Label(row, text=spec["title"], bg=bg_input, fg="#f4f4f6", font=("Sans", 10, "bold")).pack(side="left")
        tk.Label(
            row,
            text="Interface" if is_iface else "Feature",
            bg="#1f2937",
            fg="#d1d5db",
            padx=5,
            pady=1,
            font=("Monospace", 8),
        ).pack(side="left", padx=(6, 2))
        badge_lbl_tk = tk.Label(
            row, text="Installed" if tk_enabled[pid] else "Disabled",
            bg="#064e3b" if tk_enabled[pid] else "#78350f",
            fg="#6ee7b7" if tk_enabled[pid] else "#fde68a",
            padx=6, pady=1, font=("Monospace", 8, "bold"),
        )
        badge_lbl_tk.pack(side="left", padx=6)
        tk.Label(row, text=spec["short_desc"], bg=bg_input, fg=fg_muted, font=("Sans", 9)).pack(side="left", padx=4)

        if not is_iface:
            ttk.Button(
                row,
                text="Remove",
                style="Secondary.TButton",
                command=lambda p=spec["title"]: (
                    append_log(f"\n[PACKETS] Remove requested for '{p}' -- live packet key management will be wired next.\n"),
                    set_status(f"Remove placeholder triggered for {p}."),
                ),
            ).pack(side="right")

        en_var = tk.BooleanVar(value=tk_enabled[pid])
        hint_lbl = tk.Label(row, text="", bg=bg_input, fg="#fbbf24", font=("Sans", 8))
        hint_lbl.pack(side="right", padx=(0, 6))

        def _on_tk_en_toggle(p_id: str = pid, var: Any = en_var, b_lbl: Any = badge_lbl_tk) -> None:
            if tk_sync["active"]:
                return
            want = bool(var.get())
            if on_toggle_enabled is not None:
                res = on_toggle_enabled(p_id, want) or {}
                if res.get("locked_out"):
                    tk_enabled[p_id] = True
                    _tk_sync_lockout_and_banner()
                    return
                tk_enabled[p_id] = bool(res.get("enabled", want))
                if res.get("restart_required"):
                    tk_restart_pkts.add(p_id)
                elif tk_enabled[p_id]:
                    tk_restart_pkts.discard(p_id)
            elif packet_registry is not None and hasattr(packet_registry, "set_packet_enabled"):
                res = packet_registry.set_packet_enabled(p_id, want, raise_on_lockout=False)
                if res.get("locked_out"):
                    tk_enabled[p_id] = True
                    _tk_sync_lockout_and_banner()
                    set_status(res.get("message", _LOCKOUT_TOOLTIP))
                    return
                tk_enabled[p_id] = bool(res.get("enabled", want))
                if res.get("restart_required"):
                    tk_restart_pkts.add(p_id)
                elif tk_enabled[p_id]:
                    tk_restart_pkts.discard(p_id)
                if res.get("message"):
                    set_status(res["message"])
            else:
                tk_enabled[p_id] = want
            b_lbl.configure(
                text="Installed" if tk_enabled[p_id] else "Disabled",
                bg="#064e3b" if tk_enabled[p_id] else "#78350f",
                fg="#6ee7b7" if tk_enabled[p_id] else "#fde68a",
            )
            _tk_sync_lockout_and_banner()

        en_chk = ttk.Checkbutton(
            row,
            text="Enabled",
            style="Sub.TCheckbutton",
            variable=en_var,
            command=_on_tk_en_toggle,
        )
        en_chk.pack(side="right", padx=(0, 8))
        tk_cards[pid] = {"var": en_var, "chk": en_chk, "badge": badge_lbl_tk, "hint": hint_lbl}

        info_holder = tk.Frame(card, bg="#141418", padx=8, pady=6)
        tk.Label(
            info_holder,
            text=f"Overview: {spec['overview_text']}",
            bg="#141418",
            fg=fg_main,
            justify="left",
            wraplength=680,
            anchor="w",
            font=("Sans", 8),
        ).pack(anchor="w")

        open_flag = {"open": False}

        def _toggle_info(holder: Any = info_holder, flag: Dict[str, bool] = open_flag) -> None:
            flag["open"] = not flag["open"]
            if flag["open"]:
                holder.pack(fill="x", pady=(6, 0))
            else:
                holder.pack_forget()

        ttk.Button(card, text="> Information", style="Secondary.TButton", command=_toggle_info).pack(anchor="w", pady=(4, 0))

    _tk_sync_lockout_and_banner()

    return {
        "cards": tk_cards,
        "sync_prompt_pref": lambda: show_prompt_var.set(not bool(getter())),
        "sync_from_registry": lambda reg=None: _tk_sync_lockout_and_banner(),
        "get_state": lambda: {
            "packet_ids": [spec["id"] for spec in PACKET_CATALOG],
            "enabled_map": dict(tk_enabled),
            "restart_required_packets": sorted(tk_restart_pkts),
        },
    }
