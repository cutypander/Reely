"""GTK 4 & Tkinter Installed Packets management view, custom vector toggles, updates bar & install modal."""

import math
import threading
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


def _polygon_track_points(
    width: float,
    height: float,
    pad: float = 2.0,
    chamfer: float = 5.5,
) -> List[Tuple[float, float]]:
    """Compute an 8-vertex beveled/chamfered octagon track matching Reely geometric styling."""
    x0 = float(pad)
    y0 = float(pad)
    x1 = max(x0 + 8.0, float(width) - float(pad))
    y1 = max(y0 + 8.0, float(height) - float(pad))
    c = min(float(chamfer), (x1 - x0) * 0.28, (y1 - y0) * 0.45)
    return [
        (x0 + c, y0),
        (x1 - c, y0),
        (x1, y0 + c),
        (x1, y1 - c),
        (x1 - c, y1),
        (x0 + c, y1),
        (x0, y1 - c),
        (x0, y0 + c),
    ]


def _polygon_thumb_points(
    cx: float,
    cy: float,
    radius: float,
    sides: int = 6,
) -> List[Tuple[float, float]]:
    """Compute crisp pointed-top polygon vertices for the sliding switch thumb."""
    pts: List[Tuple[float, float]] = []
    n = max(5, int(sides))
    start_deg = -90.0 if (n % 2 == 1) else -30.0
    step_deg = 360.0 / float(n)
    for k in range(n):
        ang = math.radians(start_deg + step_deg * float(k))
        pts.append((float(cx) + float(radius) * math.cos(ang), float(cy) + float(radius) * math.sin(ang)))
    return pts


def _hex_to_rgba(hex_color: str, alpha: float = 1.0) -> Tuple[float, float, float, float]:
    hx = str(hex_color).lstrip("#")
    r = int(hx[0:2], 16) / 255.0
    g = int(hx[2:4], 16) / 255.0
    b = int(hx[4:6], 16) / 255.0
    return (r, g, b, float(alpha))


def _polygon_toggle_palette(active: bool, hovered: bool, sensitive: bool) -> Dict[str, Any]:
    """Return consistent RGBA + hex palette for Enabled, Disabled, Hover & Locked states."""
    if not sensitive:
        if active:
            t_fill, t_out, th_fill, th_out, th_acc = "#251416", "#5c272b", "#3d1b1f", "#7a353a", "#94494f"
        else:
            t_fill, t_out, th_fill, th_out, th_acc = "#17181d", "#343640", "#22242c", "#454854", "#565a69"
        return {
            "state": "locked",
            "alpha_mul": 0.48,
            "track_fill_hex": t_fill,
            "track_outline_hex": t_out,
            "thumb_fill_hex": th_fill,
            "thumb_outline_hex": th_out,
            "thumb_accent_hex": th_acc,
            "track_fill": _hex_to_rgba(t_fill, 0.92),
            "track_glow": (0.0, 0.0, 0.0, 0.0),
            "track_outline": _hex_to_rgba(t_out, 0.85),
            "thumb_fill": _hex_to_rgba(th_fill, 0.95),
            "thumb_outline": _hex_to_rgba(th_out, 0.90),
            "thumb_accent": _hex_to_rgba(th_acc, 0.55),
        }

    if active:
        t_fill = "#6e1313" if hovered else "#590F0F"
        t_out = "#ff4242" if hovered else "#e62626"
        th_fill = "#991b1b" if hovered else "#7d1616"
        th_out = "#fecaca" if hovered else "#ff4d4d"
        th_acc = "#fee2e2" if hovered else "#fca5a5"
        glow_a = 0.36 if hovered else 0.22
        return {
            "state": "enabled_hover" if hovered else "enabled",
            "alpha_mul": 1.0,
            "track_fill_hex": t_fill,
            "track_outline_hex": t_out,
            "thumb_fill_hex": th_fill,
            "thumb_outline_hex": th_out,
            "thumb_accent_hex": th_acc,
            "track_fill": _hex_to_rgba(t_fill, 0.96),
            "track_glow": _hex_to_rgba("#e62626", glow_a),
            "track_outline": _hex_to_rgba(t_out, 1.0),
            "thumb_fill": _hex_to_rgba(th_fill, 1.0),
            "thumb_outline": _hex_to_rgba(th_out, 1.0),
            "thumb_accent": _hex_to_rgba(th_acc, 0.85),
        }

    t_fill = "#24262f" if hovered else "#1c1e25"
    t_out = "#9e3339" if hovered else "#523539"
    th_fill = "#343744" if hovered else "#292b35"
    th_out = "#d6454e" if hovered else "#78484f"
    th_acc = "#f87171" if hovered else "#8c5b62"
    glow_a = 0.14 if hovered else 0.0
    return {
        "state": "disabled_hover" if hovered else "disabled",
        "alpha_mul": 1.0,
        "track_fill_hex": t_fill,
        "track_outline_hex": t_out,
        "thumb_fill_hex": th_fill,
        "thumb_outline_hex": th_out,
        "thumb_accent_hex": th_acc,
        "track_fill": _hex_to_rgba(t_fill, 0.96),
        "track_glow": _hex_to_rgba("#dc2626", glow_a),
        "track_outline": _hex_to_rgba(t_out, 0.95),
        "thumb_fill": _hex_to_rgba(th_fill, 1.0),
        "thumb_outline": _hex_to_rgba(th_out, 0.98),
        "thumb_accent": _hex_to_rgba(th_acc, 0.72),
    }


def _create_gtk4_polygon_toggle(
    *,
    active: bool = True,
    width: int = 50,
    height: int = 24,
    alive_flag: Optional[Dict[str, bool]] = None,
) -> Any:
    """Lazily construct an anti-aliased Cairo polygon toggle switch wrapping Gtk.DrawingArea."""
    import cairo
    import gi

    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, Gtk

    def _trace_poly(cr: Any, pts: List[Tuple[float, float]]) -> None:
        if not pts:
            return
        cr.move_to(pts[0][0], pts[0][1])
        for px, py in pts[1:]:
            cr.line_to(px, py)
        cr.close_path()

    class GtkPolygonToggle(Gtk.DrawingArea):
        """Custom anti-aliased beveled-track + hexagonal-thumb GTK 4 vector toggle."""

        def __init__(self, init_active: bool, w: int, h: int) -> None:
            super().__init__()
            self._active: bool = bool(init_active)
            self._hovered: bool = False
            self._w: int = max(44, int(w))
            self._h: int = max(22, int(h))
            self._toggled_cbs: List[Callable[[Any], Any]] = []
            self.set_content_width(self._w)
            self.set_content_height(self._h)
            self.set_size_request(self._w, self._h)
            self.set_focusable(True)
            self.set_valign(Gtk.Align.CENTER)
            self.add_css_class("packet-polygon-toggle")
            self.set_cursor_from_name("pointer")
            self.set_draw_func(self._on_draw)

            motion = Gtk.EventControllerMotion()
            motion.connect("enter", lambda *_a: self.set_hovered(True))
            motion.connect("leave", lambda *_a: self.set_hovered(False))
            self.add_controller(motion)

            click = Gtk.GestureClick()

            def _on_released(_g: Any, _n_press: int, _x: float, _y: float) -> None:
                if not self.get_sensitive():
                    return
                self.set_active(not self._active)

            click.connect("released", _on_released)
            self.add_controller(click)

            key_ctl = Gtk.EventControllerKey()

            def _on_key(_ctl: Any, keyval: int, _kc: int, _st: Any) -> bool:
                if not self.get_sensitive():
                    return False
                if keyval in (Gdk.KEY_space, Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                    self.set_active(not self._active)
                    return True
                return False

            key_ctl.connect("key-pressed", _on_key)
            self.add_controller(key_ctl)

        def get_active(self) -> bool:
            return bool(self._active)

        def set_active(self, value: bool, *, emit: bool = True) -> None:
            new_val = bool(value)
            changed = new_val != self._active
            self._active = new_val
            self.queue_draw()
            if emit and changed:
                self._emit_toggled()

        def set_hovered(self, hovered: bool) -> None:
            h_val = bool(hovered) and bool(self.get_sensitive())
            if h_val != self._hovered:
                self._hovered = h_val
                self.queue_draw()

        def is_hovered(self) -> bool:
            return bool(self._hovered)

        def set_sensitive(self, sensitive: bool) -> None:
            sens = bool(sensitive)
            if not sens:
                self._hovered = False
            super().set_sensitive(sens)
            self.set_cursor_from_name("pointer" if sens else "not-allowed")
            set_widget_packet_locked(self, not sens)
            self.queue_draw()

        def get_visual_state(self) -> str:
            return str(_polygon_toggle_palette(self._active, self._hovered, bool(self.get_sensitive()))["state"])

        def connect_toggled(self, cb: Callable[..., Any]) -> None:
            if cb not in self._toggled_cbs:
                self._toggled_cbs.append(cb)

        def connect(self, detailed_signal: str, handler: Callable[..., Any], *args: Any) -> int:
            if detailed_signal == "notify::active":
                def _compat_cb(_w: Any) -> None:
                    handler(self, None, *args)

                self.connect_toggled(_compat_cb)
                return len(self._toggled_cbs)
            return super().connect(detailed_signal, handler, *args)

        def _emit_toggled(self) -> None:
            for cb in list(self._toggled_cbs):
                cb(self)

        def draw_cairo(self, cr: Any, width: float, height: float) -> None:
            w = max(36.0, float(width))
            h = max(18.0, float(height))
            pal = _polygon_toggle_palette(self._active, self._hovered, bool(self.get_sensitive()))

            cr.save()
            cr.set_antialias(cairo.ANTIALIAS_BEST)
            cr.set_line_join(cairo.LINE_JOIN_MITER)
            if pal["alpha_mul"] < 1.0:
                cr.push_group()

            # Beveled octagonal track
            track_pts = _polygon_track_points(w, h, pad=2.0, chamfer=min(6.0, h * 0.25))
            if pal["track_glow"][3] > 0.0:
                _trace_poly(cr, _polygon_track_points(w, h, pad=1.0, chamfer=min(6.5, h * 0.26)))
                cr.set_source_rgba(*pal["track_glow"])
                cr.set_line_width(2.6)
                cr.stroke()

            _trace_poly(cr, track_pts)
            cr.set_source_rgba(*pal["track_fill"])
            cr.fill_preserve()
            cr.set_source_rgba(*pal["track_outline"])
            cr.set_line_width(1.45 if self._hovered else 1.25)
            cr.stroke()

            # Subtle inner geometric spine line inside track
            inset = h * 0.5
            cr.move_to(inset, h * 0.5)
            cr.line_to(w - inset, h * 0.5)
            cr.set_source_rgba(
                pal["track_outline"][0],
                pal["track_outline"][1],
                pal["track_outline"][2],
                0.30 if self._active else 0.18,
            )
            cr.set_line_width(1.0)
            cr.stroke()

            # Sliding hexagonal thumb
            thumb_r = max(5.5, (h - 8.5) * 0.5)
            cx = (w - (h * 0.5)) if self._active else (h * 0.5)
            cy = h * 0.5
            thumb_pts = _polygon_thumb_points(cx, cy, thumb_r, sides=6)
            _trace_poly(cr, thumb_pts)
            cr.set_source_rgba(*pal["thumb_fill"])
            cr.fill_preserve()
            cr.set_source_rgba(*pal["thumb_outline"])
            cr.set_line_width(1.5)
            cr.stroke()

            # Crisp inner polygon facet accent
            inner_pts = _polygon_thumb_points(cx, cy, thumb_r * 0.44, sides=6)
            _trace_poly(cr, inner_pts)
            cr.set_source_rgba(*pal["thumb_accent"])
            cr.fill()

            if pal["alpha_mul"] < 1.0:
                grp = cr.pop_group()
                cr.set_source(grp)
                cr.paint_with_alpha(pal["alpha_mul"])
            cr.restore()

        def _on_draw(self, _area: Any, cr: Any, width: int, height: int) -> None:
            if alive_flag is not None and not alive_flag.get("ok", True):
                return
            self.draw_cairo(cr, float(width), float(height))

        def render_to_surface(self, width: Optional[int] = None, height: Optional[int] = None) -> Any:
            w = int(width or self._w)
            h = int(height or self._h)
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
            cr = cairo.Context(surf)
            cr.set_operator(cairo.OPERATOR_SOURCE)
            cr.set_source_rgba(0.0, 0.0, 0.0, 0.0)
            cr.paint()
            cr.set_operator(cairo.OPERATOR_OVER)
            self.draw_cairo(cr, float(w), float(h))
            surf.flush()
            return surf

    return GtkPolygonToggle(active, width, height)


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
    enable_auto_update_boot: bool = False,
    check_updates_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    apply_update_fn: Optional[Callable[[bool], Dict[str, Any]]] = None,
    get_auto_update_flag: Optional[Callable[[], bool]] = None,
    set_auto_update_flag: Optional[Callable[[bool], Any]] = None,
    on_update_applied: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> Dict[str, Any]:
    """Build the clean GTK 4 Installed Packets view with left-to-center honeycomb backdrop."""
    import cairo
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk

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

    # Updates & Auto-Update bar (Commit-SHA based, pure stdlib, dirty-tree guarded)
    fallback_auto_upd = {"enabled": True}

    def _get_auto_upd() -> bool:
        if get_auto_update_flag is not None:
            return bool(get_auto_update_flag())
        if packet_registry is not None and hasattr(packet_registry, "is_auto_update_enabled"):
            return bool(packet_registry.is_auto_update_enabled())
        return bool(fallback_auto_upd["enabled"])

    def _set_auto_upd(val: bool) -> None:
        enabled_val = bool(val)
        fallback_auto_upd["enabled"] = enabled_val
        if set_auto_update_flag is not None:
            set_auto_update_flag(enabled_val)
            return
        if packet_registry is not None and hasattr(packet_registry, "set_auto_update_enabled"):
            res = packet_registry.set_auto_update_enabled(enabled_val)
            msg = str(res.get("message") or "")
            if msg:
                append_log(f"\n[UPDATES] {msg}\n")
                set_status(msg)
            return
        set_status(f"Auto-update check {'enabled' if enabled_val else 'disabled'}.")

    def _default_check_updates() -> Dict[str, Any]:
        if packet_registry is not None and hasattr(packet_registry, "check_for_updates"):
            return packet_registry.check_for_updates()
        from Reely_Core.core.packet_registry import check_for_updates as _core_check

        return _core_check()

    def _default_apply_update(force: bool = False) -> Dict[str, Any]:
        if packet_registry is not None and hasattr(packet_registry, "apply_update"):
            return packet_registry.apply_update(force=bool(force))
        from Reely_Core.core.packet_registry import apply_update as _core_apply

        return _core_apply(force=bool(force))

    _do_check_updates = check_updates_fn or _default_check_updates
    _do_apply_update = apply_update_fn or _default_apply_update

    try:
        from Reely_Core.core.packet_registry import get_local_commit_sha as _get_local_sha

        _root_for_sha = getattr(packet_registry, "root_dir", None)
        _init_sha = _get_local_sha(_root_for_sha) if (packet_registry is not None or _root_for_sha) else None
    except Exception:
        _init_sha = None

    update_state: Dict[str, Any] = {
        "available": False,
        "busy": False,
        "local_sha": _init_sha,
        "remote_sha": None,
        "threads": [],
        "restart_updated": False,
    }
    auto_sync_guard = {"active": False}

    updates_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    updates_bar.add_css_class("packet-updates-bar")

    upd_left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    upd_left.set_hexpand(True)

    upd_hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    upd_hdr_lbl = Gtk.Label(label="UPDATES", xalign=0.0)
    upd_hdr_lbl.add_css_class("packet-info-heading")
    upd_hdr_row.append(upd_hdr_lbl)

    update_ver_lbl = Gtk.Label(
        label=(f"Local: {_init_sha[:7]}" if _init_sha else "Local: Release"),
        xalign=0.0,
    )
    update_ver_lbl.add_css_class("packet-ws-chip")
    update_ver_lbl.add_css_class("telemetry-mono")
    upd_hdr_row.append(update_ver_lbl)
    upd_left.append(upd_hdr_row)

    update_status_lbl = Gtk.Label(
        label="Compare local commit SHA with upstream GitHub repository.",
        xalign=0.0,
    )
    update_status_lbl.add_css_class("muted-text")
    update_status_lbl.set_wrap(True)
    upd_left.append(update_status_lbl)
    updates_bar.append(upd_left)

    upd_right = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    upd_right.set_valign(Gtk.Align.CENTER)

    auto_upd_lbl = Gtk.Label(label="Auto-Update", xalign=1.0)
    auto_upd_lbl.add_css_class("muted-text")
    auto_upd_lbl.add_css_class("telemetry-mono")
    auto_update_toggle = _create_gtk4_polygon_toggle(
        active=_get_auto_upd(),
        width=50,
        height=24,
        alive_flag=alive_flag,
    )
    auto_update_toggle.set_tooltip_text("Automatically check GitHub commit SHA on startup (non-blocking).")

    def _on_auto_update_toggled(sw: Any) -> None:
        if auto_sync_guard["active"]:
            return
        _set_auto_upd(bool(sw.get_active()))

    auto_update_toggle.connect_toggled(_on_auto_update_toggled)
    upd_right.append(auto_upd_lbl)
    upd_right.append(auto_update_toggle)

    check_update_btn = make_gtk_action_button("Check for Updates", "circle_dots", "secondary-btn")
    check_update_btn.set_valign(Gtk.Align.CENTER)
    force_update_btn = make_gtk_action_button("Force Update", "play_icon", "secondary-btn")
    force_update_btn.set_valign(Gtk.Align.CENTER)
    force_update_btn.set_tooltip_text(
        "Update to upstream HEAD even if local commit matches (refuses if git working tree has uncommitted edits)."
    )
    upd_right.append(check_update_btn)
    upd_right.append(force_update_btn)
    updates_bar.append(upd_right)
    content_col.append(updates_bar)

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
        banner_parts: List[str] = []
        if restart_required_packets:
            names = ", ".join(sorted(restart_required_packets))
            banner_parts.append(
                f"Restart required to unload already-imported module(s) from RAM: {names} "
                f"(skipped automatically on next launch)."
            )
        if update_state["restart_updated"]:
            banner_parts.append("Update installed: restart Reely to load the updated codebase.")
        if banner_parts:
            restart_banner_lbl.set_text(" | ".join(banner_parts))
            restart_banner_lbl.set_visible(True)
        else:
            restart_banner_lbl.set_visible(False)

    def _set_update_busy(busy: bool) -> None:
        update_state["busy"] = bool(busy)
        check_update_btn.set_sensitive(not busy)
        force_update_btn.set_sensitive(not busy)

    def _handle_check_result(res: Dict[str, Any], *, silent_offline: bool = False) -> None:
        _set_update_busy(False)
        loc_s = str(res.get("local_short") or (res.get("local_sha") or "")[:7] or "Release")
        update_state["local_sha"] = res.get("local_sha")
        update_state["remote_sha"] = res.get("remote_sha")
        update_ver_lbl.set_text(f"Local: {loc_s}")

        if res.get("ok") and res.get("update_available"):
            update_state["available"] = True
            check_update_btn._lbl.set_text("Update")
            check_update_btn.remove_css_class("secondary-btn")
            check_update_btn.add_css_class("action-btn")
            rem_s = str(res.get("remote_short") or (res.get("remote_sha") or "")[:7] or "latest")
            cmsg = str(res.get("commit_message") or "").strip()
            msg = f"Update available: {loc_s} -> {rem_s}" + (f" ({cmsg})" if cmsg else "")
            update_status_lbl.set_text(msg)
            append_log(f"\n[UPDATES] {msg}\n")
            set_status(msg)
            return

        update_state["available"] = False
        check_update_btn._lbl.set_text("Check for Updates")
        check_update_btn.remove_css_class("action-btn")
        check_update_btn.add_css_class("secondary-btn")

        if res.get("ok"):
            msg = str(res.get("message") or f"Up to date ({loc_s}).")
            update_status_lbl.set_text(msg)
            if not silent_offline:
                append_log(f"\n[UPDATES] {msg}\n")
                set_status(msg)
            return

        if res.get("offline"):
            if not silent_offline:
                msg = str(res.get("message") or "Offline: unable to reach GitHub.")
                update_status_lbl.set_text(msg)
                append_log(f"\n[UPDATES] {msg}\n")
                set_status("Offline: GitHub update check skipped.")
            return

        msg = str(res.get("message") or "Update check error.")
        update_status_lbl.set_text(msg)
        if not silent_offline:
            append_log(f"\n[UPDATES] {msg}\n")
            set_status(msg)

    def _handle_apply_result(res: Dict[str, Any]) -> None:
        _set_update_busy(False)
        loc_s = str(res.get("local_short") or (res.get("local_sha") or "")[:7] or "Release")
        update_state["local_sha"] = res.get("local_sha")
        update_state["remote_sha"] = res.get("remote_sha")
        update_ver_lbl.set_text(f"Local: {loc_s}")
        msg = str(res.get("message") or "Update completed.")

        if res.get("dirty"):
            update_status_lbl.set_text(msg)
            append_log(f"\n[UPDATES] {msg}\n")
            set_status(msg)
            return

        if res.get("updated"):
            update_state["available"] = False
            update_state["restart_updated"] = True
            check_update_btn._lbl.set_text("Check for Updates")
            check_update_btn.remove_css_class("action-btn")
            check_update_btn.add_css_class("secondary-btn")
            update_status_lbl.set_text(msg)
            append_log(f"\n[UPDATES] {msg}\n")
            set_status(msg)
            if packet_registry is not None and hasattr(packet_registry, "rescan"):
                packet_registry.rescan(create_dirs=False)
                sync_from_registry(packet_registry)
            else:
                _refresh_all_lockout_and_banner(reg=packet_registry)
            if on_update_applied is not None:
                on_update_applied(res)
            return

        update_status_lbl.set_text(msg)
        append_log(f"\n[UPDATES] {msg}\n")
        set_status(msg)

    def trigger_update_check(*, silent_offline: bool = False, sync: bool = False) -> Optional[Dict[str, Any]]:
        if update_state["busy"]:
            return None
        _set_update_busy(True)
        if not silent_offline:
            update_status_lbl.set_text("Checking GitHub for latest commit SHA...")

        def _worker() -> Dict[str, Any]:
            try:
                res = _do_check_updates()
            except Exception as exc:
                res = {"ok": False, "offline": False, "status": "error", "message": f"Update check failed: {exc}"}
            if sync:
                _handle_check_result(res, silent_offline=silent_offline)
                return res
            if alive_flag is None or alive_flag.get("ok", True):
                GLib.idle_add(lambda r=res, s=silent_offline: (_handle_check_result(r, silent_offline=s), False)[1])
            return res

        if sync:
            return _worker()
        th = threading.Thread(target=_worker, name="ReelyUpdateCheck", daemon=True)
        update_state["threads"].append(th)
        th.start()
        return None

    def trigger_apply_update(*, force: bool = False, sync: bool = False) -> Optional[Dict[str, Any]]:
        if update_state["busy"]:
            return None
        _set_update_busy(True)
        update_status_lbl.set_text(
            "Applying forced update from upstream..." if force else "Applying update from upstream..."
        )

        def _worker() -> Dict[str, Any]:
            try:
                res = _do_apply_update(bool(force))
            except Exception as exc:
                res = {"ok": False, "updated": False, "status": "error", "message": f"Update failed: {exc}"}
            if sync:
                _handle_apply_result(res)
                return res
            if alive_flag is None or alive_flag.get("ok", True):
                GLib.idle_add(lambda r=res: (_handle_apply_result(r), False)[1])
            return res

        if sync:
            return _worker()
        th = threading.Thread(target=_worker, name="ReelyApplyUpdate", daemon=True)
        update_state["threads"].append(th)
        th.start()
        return None

    def _on_check_or_update_clicked(*_a: Any) -> None:
        if update_state["available"]:
            trigger_apply_update(force=False, sync=False)
        else:
            trigger_update_check(silent_offline=False, sync=False)

    check_update_btn.connect("clicked", _on_check_or_update_clicked)
    force_update_btn.connect("clicked", lambda *_a: trigger_apply_update(force=True, sync=False))

    def wait_pending_update_tasks(timeout: float = 2.0) -> None:
        for th in list(update_state["threads"]):
            th.join(timeout=timeout)
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)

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
        enable_sw = _create_gtk4_polygon_toggle(active=True, width=50, height=24, alive_flag=alive_flag)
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
        auto_sync_guard["active"] = True
        try:
            auto_update_toggle.set_active(_get_auto_upd(), emit=False)
        finally:
            auto_sync_guard["active"] = False
        _refresh_all_lockout_and_banner(reg=active_reg)

    sync_from_registry(packet_registry)

    if enable_auto_update_boot and _get_auto_upd():
        trigger_update_check(silent_offline=True, sync=False)

    stack.add_named(overlay, "packets")

    return {
        "overlay": overlay,
        "bg_canvas": bg_canvas,
        "rescan_btn": rescan_btn,
        "prompt_chk": prompt_chk,
        "edition_badge": edition_badge,
        "restart_banner_lbl": restart_banner_lbl,
        "updates_bar": updates_bar,
        "auto_update_toggle": auto_update_toggle,
        "check_update_btn": check_update_btn,
        "force_update_btn": force_update_btn,
        "update_status_lbl": update_status_lbl,
        "update_ver_lbl": update_ver_lbl,
        "trigger_update_check": trigger_update_check,
        "trigger_apply_update": trigger_apply_update,
        "wait_pending_update_tasks": wait_pending_update_tasks,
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
            "auto_update_enabled": bool(auto_update_toggle.get_active()),
            "update_available": bool(update_state["available"]),
            "update_status_text": update_status_lbl.get_text(),
            "check_update_label": check_update_btn._lbl.get_text(),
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
            "toggle_visual_states": {k: v["enable_switch"].get_visual_state() for k, v in cards.items()},
            "toggle_widget_types": {k: type(v["enable_switch"]).__name__ for k, v in cards.items()},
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
    enable_auto_update_boot: bool = False,
    check_updates_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    apply_update_fn: Optional[Callable[[bool], Dict[str, Any]]] = None,
    get_auto_update_flag: Optional[Callable[[], bool]] = None,
    set_auto_update_flag: Optional[Callable[[bool], Any]] = None,
    on_update_applied: Optional[Callable[[Dict[str, Any]], Any]] = None,
    dispatch_tk: Optional[Callable[[Callable[[], None]], None]] = None,
) -> Dict[str, Any]:
    """Build the Tkinter fallback Installed Packets view with polygon toggles & updates bar."""
    import tkinter as tk
    from tkinter import ttk

    class TkPolygonToggle(tk.Canvas):
        """Custom geometric beveled-track + hexagonal-thumb Tkinter Canvas toggle."""

        def __init__(
            self,
            master: Any,
            *,
            active: bool = True,
            width: int = 50,
            height: int = 24,
            bg_color: str = bg_input,
        ) -> None:
            self._toggle_w = max(44, int(width))
            self._toggle_h = max(22, int(height))
            super().__init__(
                master,
                width=self._toggle_w,
                height=self._toggle_h,
                bg=bg_color,
                highlightthickness=0,
                bd=0,
                cursor="hand2",
            )
            self._active: bool = bool(active)
            self._hovered: bool = False
            self._sensitive: bool = True
            self._tooltip_text: str = ""
            self._toggled_cbs: List[Callable[[Any], Any]] = []
            try:
                self.configure(cursor="hand2")
            except Exception:
                pass
            self.bind("<Button-1>", self._on_click)
            self.bind("<Enter>", lambda _e: self.set_hovered(True))
            self.bind("<Leave>", lambda _e: self.set_hovered(False))
            self._redraw()

        def _on_click(self, _event: Any = None) -> None:
            if not self._sensitive:
                return
            self.set_active(not self._active)

        def get_active(self) -> bool:
            return bool(self._active)

        def set_active(self, value: bool, *, emit: bool = True) -> None:
            new_val = bool(value)
            changed = new_val != self._active
            self._active = new_val
            self._redraw()
            if emit and changed:
                for cb in list(self._toggled_cbs):
                    cb(self)

        def get_sensitive(self) -> bool:
            return bool(self._sensitive)

        def set_sensitive(self, sensitive: bool) -> None:
            self._sensitive = bool(sensitive)
            if not self._sensitive:
                self._hovered = False
            try:
                self.configure(cursor="hand2" if self._sensitive else "arrow")
            except Exception:
                pass
            self._redraw()

        def set_hovered(self, hovered: bool) -> None:
            new_h = bool(hovered) and self._sensitive
            if new_h != self._hovered:
                self._hovered = new_h
                self._redraw()

        def set_tooltip_text(self, text: Optional[str]) -> None:
            self._tooltip_text = str(text or "")

        def get_tooltip_text(self) -> str:
            return self._tooltip_text

        def get_visual_state(self) -> str:
            return str(_polygon_toggle_palette(self._active, self._hovered, self._sensitive)["state"])

        def connect_toggled(self, cb: Callable[[Any], Any]) -> None:
            if cb not in self._toggled_cbs:
                self._toggled_cbs.append(cb)

        def _redraw(self) -> None:
            self.delete("all")
            pal = _polygon_toggle_palette(self._active, self._hovered, self._sensitive)
            track_pts = [c for pt in _polygon_track_points(self._toggle_w, self._toggle_h, pad=2.0, chamfer=5.5) for c in pt]
            self.create_polygon(
                *track_pts,
                fill=pal["track_fill_hex"],
                outline=pal["track_outline_hex"],
                width=2 if self._hovered else 1.5,
            )
            thumb_r = max(5.5, (self._toggle_h - 8.5) * 0.5)
            cx = (self._toggle_w - (self._toggle_h * 0.5)) if self._active else (self._toggle_h * 0.5)
            cy = self._toggle_h * 0.5
            thumb_pts = [c for pt in _polygon_thumb_points(cx, cy, thumb_r, sides=6) for c in pt]
            self.create_polygon(
                *thumb_pts,
                fill=pal["thumb_fill_hex"],
                outline=pal["thumb_outline_hex"],
                width=1.5,
            )
            inner_pts = [c for pt in _polygon_thumb_points(cx, cy, thumb_r * 0.42, sides=6) for c in pt]
            self.create_polygon(*inner_pts, fill=pal["thumb_accent_hex"], outline="")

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
            for s in PACKET_CATALOG:
                p_id = s["id"]
                if hasattr(packet_registry, "is_installed"):
                    tk_installed[p_id] = bool(packet_registry.is_installed(p_id))
                if hasattr(packet_registry, "is_enabled"):
                    tk_enabled[p_id] = bool(packet_registry.is_enabled(p_id))
            ed_lbl.configure(
                text=packet_registry.edition_badge_text,
                bg="#78350f" if packet_registry.is_lite else "#064e3b",
                fg="#fde68a" if packet_registry.is_lite else "#6ee7b7",
            )
            _tk_sync_lockout_and_banner()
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

    # Updates & Auto-Update bar (Commit-SHA based, pure stdlib)
    tk_auto_upd_fallback = {"enabled": True}

    def _tk_get_auto_upd() -> bool:
        if get_auto_update_flag is not None:
            return bool(get_auto_update_flag())
        if packet_registry is not None and hasattr(packet_registry, "is_auto_update_enabled"):
            return bool(packet_registry.is_auto_update_enabled())
        return bool(tk_auto_upd_fallback["enabled"])

    def _tk_set_auto_upd(val: bool) -> None:
        en = bool(val)
        tk_auto_upd_fallback["enabled"] = en
        if set_auto_update_flag is not None:
            set_auto_update_flag(en)
            return
        if packet_registry is not None and hasattr(packet_registry, "set_auto_update_enabled"):
            res = packet_registry.set_auto_update_enabled(en)
            if res.get("message"):
                append_log(f"\n[UPDATES] {res['message']}\n")
                set_status(res["message"])
            return
        set_status(f"Auto-update check {'enabled' if en else 'disabled'}.")

    def _tk_def_check() -> Dict[str, Any]:
        if packet_registry is not None and hasattr(packet_registry, "check_for_updates"):
            return packet_registry.check_for_updates()
        from Reely_Core.core.packet_registry import check_for_updates as _core_check

        return _core_check()

    def _tk_def_apply(force: bool = False) -> Dict[str, Any]:
        if packet_registry is not None and hasattr(packet_registry, "apply_update"):
            return packet_registry.apply_update(force=bool(force))
        from Reely_Core.core.packet_registry import apply_update as _core_apply

        return _core_apply(force=bool(force))

    _tk_do_check = check_updates_fn or _tk_def_check
    _tk_do_apply = apply_update_fn or _tk_def_apply

    try:
        from Reely_Core.core.packet_registry import get_local_commit_sha as _tk_get_sha

        _tk_root = getattr(packet_registry, "root_dir", None)
        _tk_init_sha = _tk_get_sha(_tk_root) if (packet_registry is not None or _tk_root) else None
    except Exception:
        _tk_init_sha = None

    tk_upd_state: Dict[str, Any] = {
        "available": False,
        "busy": False,
        "local_sha": _tk_init_sha,
        "remote_sha": None,
        "restart_updated": False,
        "threads": [],
    }
    tk_auto_sync = {"active": False}

    upd_card = tk.Frame(
        parent_page,
        bg=bg_input,
        highlightbackground="#991b1b",
        highlightthickness=1,
        padx=10,
        pady=8,
    )
    upd_card.pack(fill="x", pady=(0, 8))

    upd_row = tk.Frame(upd_card, bg=bg_input)
    upd_row.pack(fill="x")
    tk.Label(
        upd_row,
        text="UPDATES",
        bg=bg_input,
        fg="#f87171",
        font=("Monospace", 9, "bold"),
    ).pack(side="left")
    tk_ver_lbl = tk.Label(
        upd_row,
        text=(f"Local: {_tk_init_sha[:7]}" if _tk_init_sha else "Local: Release"),
        bg="#1f2937",
        fg="#d1d5db",
        padx=6,
        pady=1,
        font=("Monospace", 8),
    )
    tk_ver_lbl.pack(side="left", padx=(8, 4))

    tk_upd_status_var = tk.StringVar(value="Compare local commit SHA with upstream GitHub repository.")
    tk.Label(
        upd_card,
        textvariable=tk_upd_status_var,
        bg=bg_input,
        fg=fg_muted,
        anchor="w",
        wraplength=680,
        font=("Sans", 8),
    ).pack(fill="x", pady=(4, 0))

    tk_force_btn = ttk.Button(upd_row, text="Force Update", style="Secondary.TButton")
    tk_force_btn.pack(side="right", padx=(6, 0))
    tk_check_btn = ttk.Button(upd_row, text="Check for Updates", style="Secondary.TButton")
    tk_check_btn.pack(side="right", padx=(6, 0))

    tk_auto_toggle = TkPolygonToggle(upd_row, active=_tk_get_auto_upd(), width=50, height=24, bg_color=bg_input)
    tk_auto_toggle.pack(side="right", padx=(4, 8))
    tk.Label(upd_row, text="Auto-Update", bg=bg_input, fg=fg_muted, font=("Monospace", 8)).pack(side="right")

    def _tk_on_auto_upd(_w: Any) -> None:
        if tk_auto_sync["active"]:
            return
        _tk_set_auto_upd(tk_auto_toggle.get_active())

    tk_auto_toggle.connect_toggled(_tk_on_auto_upd)

    ttk.Label(
        parent_page,
        text="Disabled packets skip loading at boot (0 bytes RAM). Disabling an already-loaded packet requires a restart to unload.",
        style="Muted.TLabel",
        wraplength=680,
    ).pack(anchor="w", pady=(0, 4))

    restart_var_tk = tk.StringVar(value="")
    ttk.Label(parent_page, textvariable=restart_var_tk, style="Muted.TLabel", wraplength=680).pack(anchor="w", pady=(0, 4))

    tk_installed: Dict[str, bool] = {
        spec["id"]: (
            bool(packet_registry.is_installed(spec["id"]))
            if packet_registry is not None and hasattr(packet_registry, "is_installed")
            else True
        )
        for spec in PACKET_CATALOG
    }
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
        tk_auto_sync["active"] = True
        try:
            tk_auto_toggle.set_active(_tk_get_auto_upd(), emit=False)
        finally:
            tk_auto_sync["active"] = False
        for s in PACKET_CATALOG:
            pid = s["id"]
            c = tk_cards.get(pid)
            if not c:
                continue
            inst = bool(tk_installed.get(pid, True))
            en = bool(tk_enabled.get(pid, True))
            tk_sync["active"] = True
            try:
                c["enable_switch"].set_active(en, emit=False)
            finally:
                tk_sync["active"] = False

            b_lbl = c["badge"]
            if not inst:
                b_lbl.configure(text="Not Installed", bg="#2a1215", fg="#fca5a5")
            elif en:
                b_lbl.configure(text="Installed", bg="#064e3b", fg="#6ee7b7")
            else:
                b_lbl.configure(text="Disabled", bg="#78350f", fg="#fde68a")

            act_btn = c.get("action_btn")
            if act_btn is not None:
                act_btn.configure(
                    text="Remove" if inst else "Install",
                    style="Secondary.TButton" if inst else "TButton",
                )

            if s.get("role") == "interface":
                others = [
                    x["id"] for x in PACKET_CATALOG
                    if x.get("role") == "interface" and x["id"] != pid and tk_enabled.get(x["id"], True)
                ]
                locked = en and (not others)
                c["enable_switch"].set_sensitive(not locked)
                c["enable_switch"].set_tooltip_text(_LOCKOUT_TOOLTIP if locked else "")
                c["hint"].configure(text="(Required: last interface)" if locked else "")
            else:
                c["enable_switch"].set_sensitive(inst)
                c["enable_switch"].set_tooltip_text("" if inst else "Packet is not installed locally.")
                c["hint"].configure(text="")
        parts: List[str] = []
        if tk_restart_pkts:
            parts.append(f"Restart required to unload already-imported modules from RAM: {', '.join(sorted(tk_restart_pkts))}.")
        if tk_upd_state["restart_updated"]:
            parts.append("Update installed: restart Reely to load the updated codebase.")
        restart_var_tk.set(" | ".join(parts))

    def _tk_finish_check(res: Dict[str, Any], *, silent_offline: bool = False) -> None:
        tk_upd_state["busy"] = False
        tk_check_btn.configure(state="normal")
        tk_force_btn.configure(state="normal")
        loc_s = str(res.get("local_short") or (res.get("local_sha") or "")[:7] or "Release")
        tk_ver_lbl.configure(text=f"Local: {loc_s}")
        if res.get("ok") and res.get("update_available"):
            tk_upd_state["available"] = True
            tk_check_btn.configure(text="Update")
            rem_s = str(res.get("remote_short") or (res.get("remote_sha") or "")[:7] or "latest")
            msg = f"Update available: {loc_s} -> {rem_s}"
            tk_upd_status_var.set(msg)
            append_log(f"\n[UPDATES] {msg}\n")
            set_status(msg)
            return
        tk_upd_state["available"] = False
        tk_check_btn.configure(text="Check for Updates")
        if res.get("ok"):
            msg = str(res.get("message") or f"Up to date ({loc_s}).")
            tk_upd_status_var.set(msg)
            if not silent_offline:
                append_log(f"\n[UPDATES] {msg}\n")
                set_status(msg)
            return
        if res.get("offline"):
            if not silent_offline:
                msg = str(res.get("message") or "Offline: unable to reach GitHub.")
                tk_upd_status_var.set(msg)
                append_log(f"\n[UPDATES] {msg}\n")
                set_status("Offline: GitHub update check skipped.")
            return
        tk_upd_status_var.set(str(res.get("message") or "Update check error."))

    def _tk_finish_apply(res: Dict[str, Any]) -> None:
        tk_upd_state["busy"] = False
        tk_check_btn.configure(state="normal")
        tk_force_btn.configure(state="normal")
        loc_s = str(res.get("local_short") or (res.get("local_sha") or "")[:7] or "Release")
        tk_ver_lbl.configure(text=f"Local: {loc_s}")
        msg = str(res.get("message") or "Update completed.")
        tk_upd_status_var.set(msg)
        append_log(f"\n[UPDATES] {msg}\n")
        set_status(msg)
        if res.get("updated"):
            tk_upd_state["available"] = False
            tk_upd_state["restart_updated"] = True
            tk_check_btn.configure(text="Check for Updates")
            _tk_sync_lockout_and_banner()
            if on_update_applied is not None:
                on_update_applied(res)

    def _tk_trigger_check(*, silent_offline: bool = False, sync: bool = False) -> Optional[Dict[str, Any]]:
        if tk_upd_state["busy"]:
            return None
        tk_upd_state["busy"] = True
        tk_check_btn.configure(state="disabled")
        tk_force_btn.configure(state="disabled")
        if not silent_offline:
            tk_upd_status_var.set("Checking GitHub for latest commit SHA...")

        def _worker() -> Dict[str, Any]:
            try:
                res = _tk_do_check()
            except Exception as exc:
                res = {"ok": False, "offline": False, "status": "error", "message": str(exc)}
            if sync:
                _tk_finish_check(res, silent_offline=silent_offline)
                return res
            cb = lambda r=res, s=silent_offline: _tk_finish_check(r, silent_offline=s)
            if dispatch_tk is not None:
                try:
                    dispatch_tk(cb)
                except Exception:
                    pass
            else:
                try:
                    parent_page.after(0, cb)
                except Exception:
                    pass
            return res

        if sync:
            return _worker()
        th = threading.Thread(target=_worker, name="ReelyTkUpdateCheck", daemon=True)
        tk_upd_state["threads"].append(th)
        th.start()
        return None

    def _tk_trigger_apply(*, force: bool = False, sync: bool = False) -> Optional[Dict[str, Any]]:
        if tk_upd_state["busy"]:
            return None
        tk_upd_state["busy"] = True
        tk_check_btn.configure(state="disabled")
        tk_force_btn.configure(state="disabled")
        tk_upd_status_var.set("Applying forced update..." if force else "Applying update...")

        def _worker() -> Dict[str, Any]:
            try:
                res = _tk_do_apply(bool(force))
            except Exception as exc:
                res = {"ok": False, "updated": False, "status": "error", "message": str(exc)}
            if sync:
                _tk_finish_apply(res)
                return res
            cb = lambda r=res: _tk_finish_apply(r)
            if dispatch_tk is not None:
                try:
                    dispatch_tk(cb)
                except Exception:
                    pass
            else:
                try:
                    parent_page.after(0, cb)
                except Exception:
                    pass
            return res

        if sync:
            return _worker()
        th = threading.Thread(target=_worker, name="ReelyTkApplyUpdate", daemon=True)
        tk_upd_state["threads"].append(th)
        th.start()
        return None

    tk_check_btn.configure(
        command=lambda: _tk_trigger_apply(force=False) if tk_upd_state["available"] else _tk_trigger_check(silent_offline=False)
    )
    tk_force_btn.configure(command=lambda: _tk_trigger_apply(force=True))

    for spec in PACKET_CATALOG:
        pid = spec["id"]
        is_iface = spec.get("role") == "interface"
        inst_now = bool(tk_installed.get(pid, True))
        en_now = bool(tk_enabled.get(pid, True))
        card = tk.Frame(
            parent_page,
            bg=bg_input,
            highlightbackground="#33333a",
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
            row,
            text=("Installed" if en_now else "Disabled") if inst_now else "Not Installed",
            bg=("#064e3b" if en_now else "#78350f") if inst_now else "#2a1215",
            fg=("#6ee7b7" if en_now else "#fde68a") if inst_now else "#fca5a5",
            padx=6,
            pady=1,
            font=("Monospace", 8, "bold"),
        )
        badge_lbl_tk.pack(side="left", padx=6)
        tk.Label(row, text=spec["short_desc"], bg=bg_input, fg=fg_muted, font=("Sans", 9)).pack(side="left", padx=4)

        action_btn_tk: Any = None
        if not is_iface:
            def _on_tk_action(p_id: str = pid, p_title: str = spec["title"]) -> None:
                if tk_installed.get(p_id, True):
                    append_log(
                        f"\n[PACKETS] Remove requested for '{p_title}' -- remove or move Reely_Core/{p_id}/packet.json "
                        f"and click Rescan Keys to switch manually.\n"
                    )
                    set_status(f"Packet '{p_title}' is currently active (verified via packet.json key).")
                else:
                    append_log(
                        f"\n[PACKETS] Install requested for '{p_title}' -- run install_reely.py or click Check for Updates "
                        f"with upstream archive, then click Rescan Keys.\n"
                    )
                    set_status(f"Install '{p_title}' by restoring Reely_Core/{p_id}/ and clicking Rescan Keys.")

            action_btn_tk = ttk.Button(
                row,
                text="Remove" if inst_now else "Install",
                style="Secondary.TButton" if inst_now else "TButton",
                command=_on_tk_action,
            )
            action_btn_tk.pack(side="right")

        hint_lbl = tk.Label(row, text="", bg=bg_input, fg="#fbbf24", font=("Sans", 8))
        hint_lbl.pack(side="right", padx=(0, 6))

        en_sw_tk = TkPolygonToggle(row, active=en_now, width=50, height=24, bg_color=bg_input)

        def _on_tk_en_toggle(sw: Any, p_id: str = pid, b_lbl: Any = badge_lbl_tk) -> None:
            if tk_sync["active"]:
                return
            want = bool(sw.get_active())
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

        en_sw_tk.connect_toggled(_on_tk_en_toggle)
        en_sw_tk.pack(side="right", padx=(0, 8))
        tk.Label(row, text="Enabled", bg=bg_input, fg=fg_muted, font=("Monospace", 8)).pack(side="right", padx=(4, 4))
        tk_cards[pid] = {
            "enable_switch": en_sw_tk,
            "badge": badge_lbl_tk,
            "hint": hint_lbl,
            "action_btn": action_btn_tk,
        }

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
    if enable_auto_update_boot and _tk_get_auto_upd():
        _tk_trigger_check(silent_offline=True, sync=False)

    return {
        "cards": tk_cards,
        "updates_card": upd_card,
        "auto_update_toggle": tk_auto_toggle,
        "check_update_btn": tk_check_btn,
        "force_update_btn": tk_force_btn,
        "trigger_update_check": _tk_trigger_check,
        "trigger_apply_update": _tk_trigger_apply,
        "sync_prompt_pref": lambda: show_prompt_var.set(not bool(getter())),
        "sync_from_registry": lambda reg=None: _tk_sync_lockout_and_banner(),
        "get_state": lambda: {
            "packet_ids": [spec["id"] for spec in PACKET_CATALOG],
            "installed_map": dict(tk_installed),
            "enabled_map": dict(tk_enabled),
            "auto_update_enabled": bool(tk_auto_toggle.get_active()),
            "update_status_text": tk_upd_status_var.get(),
            "toggle_widget_types": {k: type(v["enable_switch"]).__name__ for k, v in tk_cards.items()},
            "restart_required_packets": sorted(tk_restart_pkts),
        },
    }
