"""GTK 4 & Tkinter Installed Packets management view, left-fade honeycomb backdrop & install modal."""

import math
from typing import Any, Callable, Dict, List, Optional, Tuple

PACKET_CATALOG: Tuple[Dict[str, Any], ...] = (
    {
        "id": "Data_Archival",
        "title": "Data_Archival",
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

    # 4 Packet Cards
    installed_state: Dict[str, bool] = {spec["id"]: True for spec in PACKET_CATALOG}
    cards: Dict[str, Dict[str, Any]] = {}
    cards_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    content_col.append(cards_box)

    def set_packet_installed(packet_id: str, installed: bool) -> None:
        installed_state[packet_id] = bool(installed)
        entry = cards.get(packet_id)
        if not entry:
            return
        badge_w = entry["badge"]
        btn_w = entry["action_btn"]
        if installed:
            badge_w.set_text("Installed")
            badge_w.remove_css_class("packet-badge-locked")
            badge_w.add_css_class("packet-badge-installed")
            btn_w._lbl.set_text("Remove")
            btn_w.remove_css_class("action-btn")
            btn_w.add_css_class("secondary-btn")
        else:
            badge_w.set_text("Not Installed")
            badge_w.remove_css_class("packet-badge-installed")
            badge_w.add_css_class("packet-badge-locked")
            btn_w._lbl.set_text("Install")
            btn_w.remove_css_class("secondary-btn")
            btn_w.add_css_class("action-btn")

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
        top_row.append(action_btn)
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
            "expander": info_exp,
            "overview_lbl": overview_lbl,
        }

    def sync_from_registry(reg: Optional[Any] = None) -> None:
        active_reg = reg if reg is not None else packet_registry
        if active_reg is None:
            return
        set_edition_badge(active_reg.edition_badge_text, is_lite=active_reg.is_lite)
        for spec in PACKET_CATALOG:
            pid = spec["id"]
            st = active_reg.get_status(pid) if hasattr(active_reg, "get_status") else None
            inst = bool(active_reg.is_installed(pid))
            set_packet_installed(pid, inst)
            entry = cards.get(pid)
            if entry is not None and st is not None:
                entry["action_btn"].set_tooltip_text(st.reason)

    if packet_registry is not None:
        sync_from_registry(packet_registry)

    stack.add_named(overlay, "packets")

    return {
        "overlay": overlay,
        "bg_canvas": bg_canvas,
        "rescan_btn": rescan_btn,
        "prompt_chk": prompt_chk,
        "edition_badge": edition_badge,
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
            "badge_texts": {k: v["badge"].get_text() for k, v in cards.items()},
            "action_labels": {k: v["action_btn"]._lbl.get_text() for k, v in cards.items()},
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

    for spec in PACKET_CATALOG:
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
            row, text="Installed", bg="#064e3b", fg="#6ee7b7", padx=6, pady=1, font=("Monospace", 8, "bold")
        ).pack(side="left", padx=8)
        tk.Label(row, text=spec["short_desc"], bg=bg_input, fg=fg_muted, font=("Sans", 9)).pack(side="left", padx=4)

        ttk.Button(
            row,
            text="Remove",
            style="Secondary.TButton",
            command=lambda p=spec["title"]: (
                append_log(f"\n[PACKETS] Remove requested for '{p}' -- live packet key management will be wired next.\n"),
                set_status(f"Remove placeholder triggered for {p}."),
            ),
        ).pack(side="right")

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

    return {
        "sync_prompt_pref": lambda: show_prompt_var.set(not bool(getter())),
    }
