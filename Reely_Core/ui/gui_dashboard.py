"""Reely Landing Dashboard (7-Button Tape-Spool Hub) for GTK 4.0."""

import math
import os
import sys
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

# Empirically measured spindle-pin center, opaque outer diameter, and native
# hub keyway notch angle inside `assets/Cass_spool_selector.png` (1269x1240).
SPOOL_CENTER_PX: Tuple[float, float] = (633.70, 598.93)
SPOOL_OPAQUE_DIAMETER_PX: float = 1104.0
SPOOL_NOTCH_NATIVE_RAD: float = math.radians(-134.15)

# (dest_key, title, subtitle, icon_key, side, row_idx)
DASHBOARD_DESTINATIONS: Tuple[Tuple[str, str, str, str, str, int], ...] = (
    ("video_encode", "Video Encoding", "NBSC+ analog encode & decode", "video", "left", 0),
    ("nbsc_live", "Live NBSC+ Video", "Real-time CRT receiver & sync", "system", "left", 1),
    ("music_trans", "Music Translator", "Audio -> MIDI -> 3-voice SID", "music", "left", 2),
    ("text_storage", "Data & Archival", "UTF-8 FSK blocks & vault export", "file", "right", 0),
    ("record", "Tape Transport", "Play, record, DCD squelch & I/O", "audio", "right", 1),
    ("sandbox", "Retro Sandbox", "Safe WAV header parser & games", "play_icon", "right", 2),
    ("calibration", "Calibration", "4-part deck sweep, speed & EQ", "cassette", "bottom", 0),
)


def resolve_startup_view(settings: Dict[str, Any], valid_views: Iterable[str]) -> str:
    """
    Determine initial GTK stack page name from persisted user settings.

    Returns `'last_active_view'` when `'open_last_view_on_launch'` is True and
    the saved view exists (excluding `'dashboard'`); otherwise returns `'dashboard'`.
    """
    if bool(settings.get("open_last_view_on_launch", False)):
        last_v = str(settings.get("last_active_view", "") or "").strip()
        valid_set = set(valid_views)
        if last_v and last_v != "dashboard" and last_v in valid_set:
            return last_v
    return "dashboard"


def _build_honeycomb_surface(
    width: int,
    height: int,
    cx: float,
    cy: float,
    hex_r: float = 16.0,
    fade_r: float = 130.0,
) -> Optional[Any]:
    """
    Pre-render a dark maroon hexagonal honeycomb grid centered on `(cx, cy)`
    and masked by a smooth radial gradient that reaches 0% opacity before
    the surrounding hub buttons (`fade_r < 133 px` closest button corner).
    """
    try:
        import cairo

        w = max(64, int(width))
        h = max(64, int(height))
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
        max_cols = int(math.ceil((fade_r + hex_r * 2.0) / dx)) + 1
        max_rows = int(math.ceil((fade_r + hex_r * 2.0) / dy)) + 1
        limit_r = float(fade_r) + float(hex_r) + 2.0

        for row_i in range(-max_rows, max_rows + 1):
            hy = cy + float(row_i) * dy
            x_off = (0.5 * dx) if (row_i & 1) else 0.0
            for col_i in range(-max_cols, max_cols + 1):
                hx = cx + float(col_i) * dx + x_off
                if math.hypot(hx - cx, hy - cy) > limit_r:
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
        mask = cairo.RadialGradient(cx, cy, 0.0, cx, cy, float(fade_r))
        mask.add_color_stop_rgba(0.00, 0.0, 0.0, 0.0, 0.65)
        mask.add_color_stop_rgba(0.53, 0.0, 0.0, 0.0, 0.65)
        mask.add_color_stop_rgba(0.76, 0.0, 0.0, 0.0, 0.34)
        mask.add_color_stop_rgba(0.92, 0.0, 0.0, 0.0, 0.09)
        mask.add_color_stop_rgba(1.00, 0.0, 0.0, 0.0, 0.00)

        cr.set_operator(cairo.OPERATOR_OVER)
        cr.set_source(grid_pattern)
        cr.mask(mask)
        surf.flush()
        return surf
    except Exception:
        return None


def _load_spool_surface(
    png_path: str,
    diameter_px: int = 184,
    hi_scale: int = 2,
) -> Optional[Any]:
    """
    Load `assets/Cass_spool_selector.png`, ensure transparent outer background,
    and center-render onto a square supersampled Cairo ImageSurface around its
    spindle pin (`SPOOL_CENTER_PX`) so rotation exhibits zero wobble.
    """
    if not png_path or not os.path.isfile(png_path):
        return None
    try:
        import cairo

        raw = cairo.ImageSurface.create_from_png(png_path)
        rw = int(raw.get_width())
        rh = int(raw.get_height())
        if rw <= 0 or rh <= 0:
            return None

        if raw.get_format() != cairo.FORMAT_ARGB32:
            argb_raw = cairo.ImageSurface(cairo.FORMAT_ARGB32, rw, rh)
            tmp_cr = cairo.Context(argb_raw)
            tmp_cr.set_operator(cairo.OPERATOR_SOURCE)
            tmp_cr.set_source_surface(raw, 0.0, 0.0)
            tmp_cr.paint()
            argb_raw.flush()
            raw = argb_raw

        # Defensive white-background strip only if the asset has opaque near-white corners
        raw.flush()
        data = raw.get_data()
        stride = int(raw.get_stride())
        corners = ((0, 0), (rw - 1, 0), (0, rh - 1), (rw - 1, rh - 1))
        has_white_corners = True
        for cx_i, cy_i in corners:
            off = cy_i * stride + cx_i * 4
            b, g, r, a = data[off], data[off + 1], data[off + 2], data[off + 3]
            if not (a > 200 and r > 240 and g > 240 and b > 240):
                has_white_corners = False
                break

        if has_white_corners:
            for py in range(rh):
                row_off = py * stride
                for px in range(rw):
                    off = row_off + px * 4
                    b, g, r, a = data[off], data[off + 1], data[off + 2], data[off + 3]
                    if a > 200 and r > 240 and g > 240 and b > 240:
                        data[off] = 0
                        data[off + 1] = 0
                        data[off + 2] = 0
                        data[off + 3] = 0
            raw.mark_dirty()

        out_sz = max(64, int(diameter_px) * max(1, int(hi_scale)))
        scale = float(out_sz) / (SPOOL_OPAQUE_DIAMETER_PX + 12.0)
        out = cairo.ImageSurface(cairo.FORMAT_ARGB32, out_sz, out_sz)
        cr = cairo.Context(out)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        cr.translate(out_sz * 0.5, out_sz * 0.5)
        cr.scale(scale, scale)
        cr.translate(-SPOOL_CENTER_PX[0], -SPOOL_CENTER_PX[1])
        cr.set_source_surface(raw, 0.0, 0.0)
        cr.get_source().set_filter(cairo.FILTER_BEST)
        cr.paint()
        out.flush()
        return out
    except Exception:
        return None


def build_gtk4_dashboard_page(
    *,
    app: Any,
    stack: Any,
    get_gtk_texture: Callable[[str], Optional[Any]],
    get_asset_icon_path: Callable[..., Optional[str]],
    switch_section: Callable[[str], Any],
    set_status: Callable[[str], None],
    alive_flag: Dict[str, bool],
    initial_edition_name: str = "Reely",
    is_dest_locked: Optional[Callable[[str], bool]] = None,
) -> Dict[str, Any]:
    """Build the GTK 4 Reely 7-Button Tape-Spool Hub Dashboard view."""
    import cairo
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk, Pango

    HUB_W = 820
    HUB_H = 438
    CX = 410.0
    CY = 178.0
    SPOOL_DIAM = 138
    SPOOL_R = float(SPOOL_DIAM) * 0.5
    HI_SCALE = 2

    root_dir = getattr(app, "root_dir", os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    spool_path = get_asset_icon_path("spool_selector", root_dir=root_dir, prefer_svg=False)
    if not spool_path:
        for cand in (
            os.path.join(root_dir, "Assets_n_Data", "assets", "Cass_spool_selector.png"),
            os.path.join(root_dir, "assets", "Cass_spool_selector.png"),
        ):
            if os.path.isfile(cand):
                spool_path = cand
                break
    spool_surf = _load_spool_surface(spool_path or "", diameter_px=SPOOL_DIAM, hi_scale=HI_SCALE)
    honeycomb_surf = _build_honeycomb_surface(HUB_W, HUB_H, CX, CY, hex_r=16.0, fade_r=130.0)

    dash_scroll = Gtk.ScrolledWindow()
    dash_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    dash_scroll.set_vexpand(True)
    dash_scroll.set_hexpand(True)

    dash_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    dash_page.add_css_class("dash-page")
    dash_page.set_hexpand(True)
    dash_page.set_vexpand(True)
    dash_scroll.set_child(dash_page)

    top_spacer = Gtk.Box()
    top_spacer.set_vexpand(True)
    dash_page.append(top_spacer)

    content_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    content_col.set_halign(Gtk.Align.CENTER)
    content_col.set_valign(Gtk.Align.CENTER)
    content_col.set_margin_top(10)
    content_col.set_margin_bottom(10)
    content_col.set_margin_start(16)
    content_col.set_margin_end(16)
    dash_page.append(content_col)

    bottom_spacer = Gtk.Box()
    bottom_spacer.set_vexpand(True)
    dash_page.append(bottom_spacer)

    # Top Center Brand Header (Logo + Reely Prompt)
    hdr_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    hdr_box.set_halign(Gtk.Align.CENTER)
    logo_tex = get_gtk_texture("reely_logo") or get_gtk_texture("system")
    if logo_tex is not None:
        logo_img = Gtk.Image.new_from_paintable(logo_tex)
        logo_img.set_pixel_size(92)
        logo_img.set_halign(Gtk.Align.CENTER)
        hdr_box._logo_tex = logo_tex
        hdr_box.append(logo_img)

    greeting_lbl = Gtk.Label(label="Ready to roll. Pick a deck or workspace.", xalign=0.5)
    greeting_lbl.add_css_class("dash-greeting")
    greeting_lbl.set_halign(Gtk.Align.CENTER)
    hdr_box.append(greeting_lbl)

    edition_state: Dict[str, str] = {"name": str(initial_edition_name or "Reely")}

    def _format_edition_prompt(ed_name: str) -> str:
        return f"{ed_name} Analog Tape Suite -- Choose a workspace below or use the sidebar anytime."

    prompt_lbl = Gtk.Label(
        label=_format_edition_prompt(edition_state["name"]),
        xalign=0.5,
    )
    prompt_lbl.add_css_class("muted-text")
    prompt_lbl.set_halign(Gtk.Align.CENTER)
    hdr_box.append(prompt_lbl)
    content_col.append(hdr_box)

    # Center Spool + 7-Button Hub Overlay
    hub_overlay = Gtk.Overlay()
    hub_overlay.set_halign(Gtk.Align.CENTER)
    hub_overlay.set_valign(Gtk.Align.CENTER)
    hub_overlay.set_hexpand(False)
    hub_overlay.set_vexpand(False)

    hub_canvas = Gtk.DrawingArea()
    hub_canvas.set_content_width(HUB_W)
    hub_canvas.set_content_height(HUB_H)
    hub_canvas.set_hexpand(False)
    hub_canvas.set_vexpand(False)
    hub_canvas.set_can_target(False)
    hub_overlay.set_child(hub_canvas)

    hub_fixed = Gtk.Fixed()
    hub_fixed.set_size_request(HUB_W, HUB_H)
    hub_fixed.set_hexpand(False)
    hub_fixed.set_vexpand(False)
    hub_overlay.add_overlay(hub_fixed)
    hub_overlay.set_measure_overlay(hub_fixed, True)
    content_col.append(hub_overlay)

    # Button placement geometry & connector anchor definitions (curved radial arc around 3/4 spool)
    node_specs: List[Dict[str, Any]] = []
    buttons: Dict[str, Any] = {}
    left_ys = (26.0, 147.0, 268.0)
    right_ys = (26.0, 147.0, 268.0)
    left_xs = (76.0, 24.0, 76.0)
    right_xs = (508.0, 560.0, 508.0)

    for idx, (dest_key, title, subtitle, icon_key, side, row_idx) in enumerate(DASHBOARD_DESTINATIONS):
        if side == "left":
            bx, by, bw, bh = left_xs[row_idx], left_ys[row_idx], 236, 62
            ix, iy = bx + float(bw), by + float(bh) * 0.5
            fx, fy = bx + 38.0, iy
        elif side == "right":
            bx, by, bw, bh = right_xs[row_idx], right_ys[row_idx], 236, 62
            ix, iy = bx, by + float(bh) * 0.5
            fx, fy = bx + float(bw) - 38.0, iy
        else:
            bx, by, bw, bh = 288.0, 358.0, 244, 62
            ix, iy = bx + float(bw) * 0.5, by
            fx, fy = ix, by + float(bh) - 8.0

        angle = math.atan2(iy - CY, ix - CX)
        node_specs.append(
            {
                "idx": idx,
                "key": dest_key,
                "title": title,
                "side": side,
                "bx": bx,
                "by": by,
                "bw": bw,
                "bh": bh,
                "ix": ix,
                "iy": iy,
                "fx": fx,
                "fy": fy,
                "angle": angle,
            }
        )

    anim_state: Dict[str, Any] = {
        "cur_angle": math.pi * 0.5,
        "target_angle": math.pi * 0.5,
        "hover_idx": None,
        "last_hover_idx": None,
        "hover_alpha": 0.0,
        "target_alpha": 0.0,
        "timer_id": None,
    }

    def _stop_timer() -> None:
        tid = anim_state.get("timer_id")
        if tid is not None:
            try:
                GLib.source_remove(tid)
            except Exception:
                pass
            anim_state["timer_id"] = None

    def _anim_tick() -> bool:
        if not alive_flag.get("ok", True):
            anim_state["timer_id"] = None
            return False
        diff = (float(anim_state["target_angle"]) - float(anim_state["cur_angle"]) + math.pi) % (2.0 * math.pi) - math.pi
        anim_state["cur_angle"] = float(anim_state["cur_angle"]) + diff * 0.22

        a_diff = float(anim_state["target_alpha"]) - float(anim_state["hover_alpha"])
        anim_state["hover_alpha"] = max(0.0, min(1.0, float(anim_state["hover_alpha"]) + a_diff * 0.24))

        hub_canvas.queue_draw()
        if abs(diff) < 0.002 and abs(a_diff) < 0.005:
            anim_state["cur_angle"] = float(anim_state["target_angle"])
            anim_state["hover_alpha"] = float(anim_state["target_alpha"])
            anim_state["timer_id"] = None
            hub_canvas.queue_draw()
            return False
        return True

    def _ensure_anim_running() -> None:
        if anim_state.get("timer_id") is None and alive_flag.get("ok", True):
            anim_state["timer_id"] = GLib.timeout_add(16, _anim_tick)

    def _set_hover_idx(idx: Optional[int]) -> None:
        if idx is None:
            anim_state["hover_idx"] = None
            anim_state["target_alpha"] = 0.0
        else:
            spec = node_specs[int(idx)]
            anim_state["hover_idx"] = int(idx)
            anim_state["last_hover_idx"] = int(idx)
            anim_state["target_angle"] = float(spec["angle"])
            anim_state["target_alpha"] = 1.0
        _ensure_anim_running()
        hub_canvas.queue_draw()

    def _clear_hover_idx(idx: int) -> None:
        if anim_state.get("hover_idx") == idx:
            _set_hover_idx(None)

    def set_hovered_key(dest_key: Optional[str]) -> None:
        """Programmatically aim the spool indicator at `dest_key` (or clear if None)."""
        if dest_key is None:
            _set_hover_idx(None)
            return
        for sp in node_specs:
            if sp["key"] == dest_key:
                _set_hover_idx(sp["idx"])
                return

    for idx, (dest_key, title, subtitle, icon_key, side, _row_idx) in enumerate(DASHBOARD_DESTINATIONS):
        spec = node_specs[idx]
        btn = Gtk.Button()
        btn.set_size_request(spec["bw"], spec["bh"])
        btn.add_css_class("dash-btn")
        if side == "left":
            btn.add_css_class("dash-btn-left")
        elif side == "right":
            btn.add_css_class("dash-btn-right")
        else:
            btn.add_css_class("dash-btn-cal")

        row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        row_box.set_valign(Gtk.Align.CENTER)
        ico_tex = get_gtk_texture(icon_key)
        if ico_tex is not None:
            ico_img = Gtk.Image.new_from_paintable(ico_tex)
            ico_img.set_pixel_size(20)
            btn._dash_icon_tex = ico_tex
            row_box.append(ico_img)

        txt_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        txt_col.set_valign(Gtk.Align.CENTER)
        txt_col.set_hexpand(True)

        t_lbl = Gtk.Label(label=title, xalign=0.0)
        t_lbl.add_css_class("dash-btn-title")
        t_lbl.set_single_line_mode(True)
        t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        txt_col.append(t_lbl)

        s_lbl = Gtk.Label(label=subtitle, xalign=0.0)
        s_lbl.add_css_class("dash-btn-sub")
        s_lbl.set_single_line_mode(True)
        s_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        txt_col.append(s_lbl)

        row_box.append(txt_col)
        btn.set_child(row_box)

        def _on_dash_btn_clicked(_b: Any, dk: str = dest_key, ttl: str = title) -> None:
            res = switch_section(dk)
            if res is False or (callable(is_dest_locked) and is_dest_locked(dk)):
                return
            set_status(f"Opened {ttl}")

        btn.connect("clicked", _on_dash_btn_clicked)

        motion_ctrl = Gtk.EventControllerMotion.new()
        motion_ctrl.connect("enter", lambda _c, _x, _y, i=idx: _set_hover_idx(i))
        motion_ctrl.connect("leave", lambda _c, i=idx: _clear_hover_idx(i))
        btn.add_controller(motion_ctrl)

        focus_ctrl = Gtk.EventControllerFocus.new()
        focus_ctrl.connect("enter", lambda _c, i=idx: _set_hover_idx(i))
        focus_ctrl.connect("leave", lambda _c, i=idx: _clear_hover_idx(i))
        btn.add_controller(focus_ctrl)

        hub_fixed.put(btn, float(spec["bx"]), float(spec["by"]))
        buttons[dest_key] = btn

    def _draw_hub(_area: Any, cr: Any, w: int, h: int) -> None:
        # 1. Matte charcoal background
        cr.set_source_rgb(0.086, 0.086, 0.094)
        cr.rectangle(0, 0, w, h)
        cr.fill()

        # 2. Center-out dark maroon honeycomb backdrop (fades to 0% before buttons)
        if honeycomb_surf is not None:
            cr.set_source_surface(honeycomb_surf, 0.0, 0.0)
            cr.paint()

        # 3. Subtle resting spoke hairlines + ambient spool halo
        amb = cairo.RadialGradient(CX, CY, 18.0, CX, CY, SPOOL_R + 36.0)
        amb.add_color_stop_rgba(0.0, 0.561, 0.098, 0.098, 0.14)
        amb.add_color_stop_rgba(0.65, 0.35, 0.06, 0.06, 0.06)
        amb.add_color_stop_rgba(1.0, 0.086, 0.086, 0.094, 0.0)
        cr.set_source(amb)
        cr.arc(CX, CY, SPOOL_R + 36.0, 0.0, 2.0 * math.pi)
        cr.fill()

        for sp in node_specs:
            ang = float(sp["angle"])
            ux, uy = math.cos(ang), math.sin(ang)
            sx = CX + ux * (SPOOL_R - 2.0)
            sy = CY + uy * (SPOOL_R - 2.0)
            ix, iy = float(sp["ix"]), float(sp["iy"])
            if sp["side"] == "bottom":
                cr.set_source_rgba(0.722, 0.125, 0.125, 0.22)
                cr.set_line_width(1.2)
            else:
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.045)
                cr.set_line_width(1.0)
            cr.move_to(sx, sy)
            cr.line_to(ix, iy)
            cr.stroke()

        # 3. Center-out fading crimson/scarlet hover connector & hub aura
        a = float(anim_state["hover_alpha"])
        active_idx = anim_state.get("hover_idx")
        if active_idx is None:
            active_idx = anim_state.get("last_hover_idx")

        if a > 0.005 and active_idx is not None:
            sp = node_specs[int(active_idx)]
            ang = float(sp["angle"])
            ux, uy = math.cos(ang), math.sin(ang)
            sx = CX + ux * (SPOOL_R - 4.0)
            sy = CY + uy * (SPOOL_R - 4.0)
            fx, fy = float(sp["fx"]), float(sp["fy"])

            # Radial crimson glow behind spool
            rg = cairo.RadialGradient(CX, CY, SPOOL_R * 0.4, CX, CY, SPOOL_R + 42.0)
            rg.add_color_stop_rgba(0.0, 0.902, 0.149, 0.149, 0.26 * a)
            rg.add_color_stop_rgba(0.55, 0.561, 0.098, 0.098, 0.14 * a)
            rg.add_color_stop_rgba(1.0, 0.561, 0.098, 0.098, 0.0)
            cr.set_source(rg)
            cr.arc(CX, CY, SPOOL_R + 42.0, 0.0, 2.0 * math.pi)
            cr.fill()

            # Soft outer beam fading linearly toward transparent before button outer edge
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            glow_grad = cairo.LinearGradient(sx, sy, fx, fy)
            glow_grad.add_color_stop_rgba(0.0, 0.902, 0.149, 0.149, 0.30 * a)
            glow_grad.add_color_stop_rgba(0.55, 0.561, 0.098, 0.098, 0.20 * a)
            glow_grad.add_color_stop_rgba(0.88, 0.561, 0.098, 0.098, 0.05 * a)
            glow_grad.add_color_stop_rgba(1.0, 0.561, 0.098, 0.098, 0.0)
            cr.set_source(glow_grad)
            cr.set_line_width(18.0)
            cr.move_to(sx, sy)
            cr.line_to(fx, fy)
            cr.stroke()

            # Crisp core crimson/scarlet connector line fading smoothly to 0 before outer edge
            line_grad = cairo.LinearGradient(sx, sy, fx, fy)
            line_grad.add_color_stop_rgba(0.0, 0.902, 0.149, 0.149, 0.95 * a)
            line_grad.add_color_stop_rgba(0.55, 0.722, 0.125, 0.125, 0.75 * a)
            line_grad.add_color_stop_rgba(0.86, 0.561, 0.098, 0.098, 0.18 * a)
            line_grad.add_color_stop_rgba(1.0, 0.561, 0.098, 0.098, 0.0)
            cr.set_source(line_grad)
            cr.set_line_width(2.5)
            cr.move_to(sx, sy)
            cr.line_to(fx, fy)
            cr.stroke()

            # Scarlet rim origin node
            cr.set_source_rgba(0.902, 0.149, 0.149, 0.92 * a)
            cr.arc(sx, sy, 3.6, 0.0, 2.0 * math.pi)
            cr.fill()

        # 4. Draw centered, smoothly rotating tape spool (or crisp fallback)
        cur_ang = float(anim_state["cur_angle"])
        if spool_surf is not None:
            cr.save()
            cr.translate(CX, CY)
            cr.rotate(cur_ang - SPOOL_NOTCH_NATIVE_RAD)
            inv = 1.0 / float(HI_SCALE)
            cr.scale(inv, inv)
            sw = float(spool_surf.get_width())
            sh = float(spool_surf.get_height())
            cr.set_source_surface(spool_surf, -sw * 0.5, -sh * 0.5)
            cr.get_source().set_filter(cairo.FILTER_BILINEAR)
            cr.paint()
            cr.restore()
        else:
            cr.save()
            cr.translate(CX, CY)
            cr.rotate(cur_ang)
            cr.set_source_rgb(0.20, 0.20, 0.23)
            cr.arc(0.0, 0.0, SPOOL_R - 2.0, 0.0, 2.0 * math.pi)
            cr.fill()
            cr.set_source_rgb(0.561, 0.098, 0.098)
            cr.arc(0.0, 0.0, SPOOL_R * 0.68, 0.0, 2.0 * math.pi)
            cr.fill()
            cr.set_source_rgb(0.14, 0.14, 0.16)
            cr.arc(0.0, 0.0, 26.0, 0.0, 2.0 * math.pi)
            cr.fill()
            cr.set_source_rgb(0.902, 0.149, 0.149)
            cr.set_line_width(4.0)
            cr.move_to(12.0, 0.0)
            cr.line_to(SPOOL_R - 10.0, 0.0)
            cr.stroke()
            cr.restore()

    hub_canvas.set_draw_func(_draw_hub)

    def _shutdown(*_a: Any) -> None:
        _stop_timer()

    dash_scroll.connect("destroy", _shutdown)
    stack.add_named(dash_scroll, "dashboard")

    def set_button_locked(dest_key: str, locked: bool) -> None:
        btn = buttons.get(dest_key)
        if btn is None:
            return
        if locked:
            btn.add_css_class("packet-locked")
        else:
            btn.remove_css_class("packet-locked")

    def set_edition_name(edition_name: str) -> None:
        edition_state["name"] = str(edition_name or "Reely")
        prompt_lbl.set_text(_format_edition_prompt(edition_state["name"]))

    return {
        "set_hovered_key": set_hovered_key,
        "set_button_locked": set_button_locked,
        "set_edition_name": set_edition_name,
        "shutdown": _shutdown,
        "buttons": buttons,
        "get_state": lambda: {
            "edition_name": edition_state["name"],
            "hover_idx": anim_state["hover_idx"],
            "hover_key": (
                node_specs[int(anim_state["hover_idx"])]["key"]
                if anim_state["hover_idx"] is not None
                else None
            ),
            "target_angle": float(anim_state["target_angle"]),
            "cur_angle": float(anim_state["cur_angle"]),
            "hover_alpha": float(anim_state["hover_alpha"]),
            "spool_loaded": bool(spool_surf is not None),
            "spool_diameter": SPOOL_DIAM,
            "honeycomb_ready": bool(honeycomb_surf is not None),
            "button_keys": list(buttons.keys()),
            "button_positions": {sp["key"]: (sp["bx"], sp["by"]) for sp in node_specs},
            "button_size_reqs": {k: b.get_size_request() for k, b in buttons.items()},
        },
    }


def show_gtk4_shortcut_prompt(
    on_yes: Optional[Callable[[], None]] = None,
    on_no: Optional[Callable[[], None]] = None,
    *,
    parent_window: Optional[Any] = None,
    present: bool = True,
) -> Any:
    """Display the first-run GTK 4 Yes/No confirmation asking to create a Reely shortcut."""
    import gi

    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, Gtk

    dlg = Gtk.Window()
    dlg.set_title("Desktop Shortcut")
    dlg.set_modal(True)
    dlg.set_resizable(False)
    dlg.set_default_size(400, -1)
    dlg.add_css_class("packet-modal-window")
    if parent_window is not None:
        try:
            dlg.set_transient_for(parent_window)
        except Exception:
            pass

    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
    card.add_css_class("packet-modal-card")
    dlg.set_child(card)

    prompt_lbl = Gtk.Label(label="Would you like a Reely shortcut?", xalign=0.5)
    prompt_lbl.set_halign(Gtk.Align.CENTER)
    prompt_lbl.set_wrap(True)
    prompt_lbl.add_css_class("packet-modal-title")
    card.append(prompt_lbl)

    btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    btn_row.set_halign(Gtk.Align.CENTER)

    btn_yes = Gtk.Button(label="Yes")
    btn_yes.add_css_class("action-btn")
    btn_yes.set_size_request(112, -1)

    btn_no = Gtk.Button(label="No")
    btn_no.add_css_class("secondary-btn")
    btn_no.set_size_request(112, -1)

    btn_row.append(btn_yes)
    btn_row.append(btn_no)
    card.append(btn_row)

    resolved = {"done": False}

    def _finish_yes(*_a: Any) -> None:
        if resolved["done"]:
            return
        resolved["done"] = True
        try:
            dlg.close()
        except Exception:
            pass
        if on_yes is not None:
            on_yes()

    def _finish_no(*_a: Any) -> None:
        if resolved["done"]:
            return
        resolved["done"] = True
        try:
            dlg.close()
        except Exception:
            pass
        if on_no is not None:
            on_no()

    btn_yes.connect("clicked", _finish_yes)
    btn_no.connect("clicked", _finish_no)
    dlg.connect("close-request", lambda *_a: (_finish_no(), False)[1])

    key_ctl = Gtk.EventControllerKey()

    def _on_key(_ctl: Any, keyval: int, _kc: int, _st: Any) -> bool:
        if keyval == Gdk.KEY_Escape:
            _finish_no()
            return True
        return False

    key_ctl.connect("key-pressed", _on_key)
    dlg.add_controller(key_ctl)

    dlg._prompt_lbl = prompt_lbl
    dlg._btn_yes = btn_yes
    dlg._btn_no = btn_no

    if present:
        dlg.present()
    return dlg


def build_tk_dashboard_page(
    *,
    app: Any,
    parent_page: Any,
    load_tk_icon: Callable[..., Optional[Any]],
    get_asset_icon_path: Callable[..., Optional[str]],
    show_page: Callable[[str], Any],
    set_status: Callable[[str], None],
    initial_edition_name: str = "Reely",
    is_dest_locked: Optional[Callable[[str], bool]] = None,
    bg_card: str = "#141418",
    bg_tile: str = "#101014",
    fg_main: str = "#f5f5f7",
    fg_muted: str = "#9ca3af",
    accent: str = "#991b1b",
    ui_font: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the Tkinter 7-Button Tape-Spool Hub Dashboard view."""
    import tkinter as tk
    from tkinter import ttk

    font_fam = ui_font or (
        "Segoe UI" if os.name == "nt" else ("Helvetica" if sys.platform == "darwin" else "Sans")
    )

    state: Dict[str, Any] = {
        "edition_name": str(initial_edition_name or "Reely"),
        "hover_key": None,
        "spool_loaded": False,
        "buttons": {},
        "locked": {},
    }

    hdr_row = tk.Frame(parent_page, bg=bg_card)
    hdr_row.pack(fill="x", pady=(0, 8))
    tk.Label(
        hdr_row,
        text="Reely Control Hub",
        bg=bg_card,
        fg="#ffffff",
        font=(font_fam, 14, "bold"),
        anchor="w",
    ).pack(side="left")
    edition_var = tk.StringVar(value=state["edition_name"])
    tk.Label(
        hdr_row,
        textvariable=edition_var,
        bg="#281116",
        fg="#fca5a5",
        font=(font_fam, 9, "bold"),
        padx=10,
        pady=3,
    ).pack(side="right")

    tk.Label(
        parent_page,
        text="Select a workspace around the cassette spool or jump straight to deck calibration.",
        bg=bg_card,
        fg=fg_muted,
        font=(font_fam, 9),
        anchor="w",
    ).pack(fill="x", pady=(0, 10))

    hub_grid = tk.Frame(parent_page, bg=bg_card)
    hub_grid.pack(fill="both", expand=True, pady=(0, 8))
    hub_grid.columnconfigure(0, weight=1, uniform="dash_col")
    hub_grid.columnconfigure(1, weight=0)
    hub_grid.columnconfigure(2, weight=1, uniform="dash_col")
    hub_grid.rowconfigure(0, weight=1)

    left_col = tk.Frame(hub_grid, bg=bg_card)
    left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
    center_col = tk.Frame(hub_grid, bg=bg_card)
    center_col.grid(row=0, column=1, sticky="n", padx=6)
    right_col = tk.Frame(hub_grid, bg=bg_card)
    right_col.grid(row=0, column=2, sticky="nsew", padx=(10, 0))

    spool_canvas = tk.Canvas(
        center_col,
        width=180,
        height=180,
        bg="#0b0b0e",
        highlightbackground="#3c181e",
        highlightthickness=1,
    )
    spool_canvas.pack(pady=(6, 6))

    root_dir = getattr(
        app,
        "root_dir",
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    )
    spool_path = get_asset_icon_path("spool_selector", root_dir=root_dir, prefer_svg=False)
    if not spool_path:
        for cand in (
            os.path.join(root_dir, "Assets_n_Data", "assets", "Cass_spool_selector.png"),
            os.path.join(root_dir, "assets", "Cass_spool_selector.png"),
        ):
            if os.path.isfile(cand):
                spool_path = cand
                break

    spool_photo = None
    if spool_path and os.path.isfile(spool_path):
        try:
            from PIL import Image, ImageTk  # type: ignore

            im = Image.open(spool_path).convert("RGBA")
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
            im = im.resize((142, 142), resample)
            spool_photo = ImageTk.PhotoImage(im)
        except Exception:
            try:
                raw = tk.PhotoImage(file=spool_path)
                w_px = max(1, int(raw.width()))
                sub = max(1, int(round(w_px / 142.0)))
                spool_photo = raw.subsample(sub, sub) if sub > 1 else raw
            except Exception:
                spool_photo = None

    if spool_photo is not None:
        spool_canvas._spool_photo_ref = spool_photo
        spool_canvas.create_image(90, 90, image=spool_photo, anchor="center", tags="spool")
        state["spool_loaded"] = True
    else:
        spool_canvas.create_oval(22, 22, 158, 158, outline="#b91c1c", width=3, fill="#151014")
        spool_canvas.create_oval(58, 58, 122, 122, outline="#7f1d1d", width=2, fill="#0b0b0e")
        for ang_deg in range(0, 360, 60):
            rad = math.radians(ang_deg)
            spool_canvas.create_line(
                90 + 26 * math.cos(rad),
                90 + 26 * math.sin(rad),
                90 + 34 * math.cos(rad),
                90 + 34 * math.sin(rad),
                fill="#fca5a5",
                width=2,
            )

    hover_lbl_var = tk.StringVar(value="Hover or click a hub tile")
    tk.Label(
        center_col,
        textvariable=hover_lbl_var,
        bg=bg_card,
        fg=fg_muted,
        font=(font_fam, 8),
        wraplength=175,
        justify="center",
    ).pack()

    bot_row = tk.Frame(parent_page, bg=bg_card)
    bot_row.pack(fill="x", pady=(4, 0))

    tile_widgets: Dict[str, Dict[str, Any]] = {}

    def _apply_tile_style(dest_key: str) -> None:
        info = tile_widgets.get(dest_key)
        if not info:
            return
        locked = bool(state["locked"].get(dest_key, False))
        hovered = state["hover_key"] == dest_key
        if locked:
            bg_now = "#121216"
            bd_now = "#27272a"
            fg_t = "#71717a"
            fg_s = "#52525b"
        elif hovered:
            bg_now = "#2b1318"
            bd_now = "#dc2626"
            fg_t = "#ffffff"
            fg_s = "#fecaca"
        else:
            bg_now = bg_tile
            bd_now = "#38181f"
            fg_t = fg_main
            fg_s = fg_muted
        tile = info["tile"]
        tile.configure(bg=bg_now, highlightbackground=bd_now, cursor="arrow" if locked else "hand2")
        for child in info["children"]:
            try:
                child.configure(bg=bg_now, cursor="arrow" if locked else "hand2")
            except Exception:
                pass
        info["title_lbl"].configure(fg=fg_t)
        info["sub_lbl"].configure(fg=fg_s)

    def _on_tile_enter(dest_key: str, title: str) -> None:
        state["hover_key"] = dest_key
        hover_lbl_var.set(title)
        _apply_tile_style(dest_key)

    def _on_tile_leave(dest_key: str) -> None:
        if state["hover_key"] == dest_key:
            state["hover_key"] = None
            hover_lbl_var.set("Hover or click a hub tile")
        _apply_tile_style(dest_key)

    def _on_tile_click(dest_key: str, title: str) -> None:
        if state["locked"].get(dest_key, False):
            set_status(f"'{title}' packet is currently disabled or uninstalled.")
            return
        show_page(dest_key)

    for dest_key, title, subtitle, icon_key, side, row_idx in DASHBOARD_DESTINATIONS:
        if side == "left":
            host = left_col
        elif side == "right":
            host = right_col
        else:
            host = bot_row

        tile = tk.Frame(
            host,
            bg=bg_tile,
            highlightbackground="#38181f",
            highlightthickness=1,
            padx=10,
            pady=8,
            cursor="hand2",
        )
        if side == "bottom":
            tile.pack(fill="x", padx=90, pady=(4, 2))
        else:
            tile.pack(fill="x", pady=5)

        children: List[Any] = []
        row_inner = tk.Frame(tile, bg=bg_tile, cursor="hand2")
        row_inner.pack(fill="x")
        children.append(row_inner)

        ico = load_tk_icon(icon_key, target_px=20)
        if ico is not None:
            ico_lbl = tk.Label(row_inner, image=ico, bg=bg_tile, cursor="hand2")
            ico_lbl._icon_ref = ico
            ico_lbl.pack(side="left", padx=(0, 8))
            children.append(ico_lbl)

        txt_box = tk.Frame(row_inner, bg=bg_tile, cursor="hand2")
        txt_box.pack(side="left", fill="x", expand=True)
        children.append(txt_box)

        title_lbl = tk.Label(
            txt_box,
            text=title,
            bg=bg_tile,
            fg=fg_main,
            font=(font_fam, 10, "bold"),
            anchor="w",
            cursor="hand2",
        )
        title_lbl.pack(fill="x")
        sub_lbl = tk.Label(
            txt_box,
            text=subtitle,
            bg=bg_tile,
            fg=fg_muted,
            font=(font_fam, 8),
            anchor="w",
            cursor="hand2",
        )
        sub_lbl.pack(fill="x")
        children.extend((title_lbl, sub_lbl))

        locked_init = bool(is_dest_locked(dest_key)) if is_dest_locked is not None else False
        state["locked"][dest_key] = locked_init
        tile_widgets[dest_key] = {
            "tile": tile,
            "children": children,
            "title_lbl": title_lbl,
            "sub_lbl": sub_lbl,
            "title": title,
        }
        state["buttons"][dest_key] = tile
        _apply_tile_style(dest_key)

        for target_w in (tile, *children):
            target_w.bind("<Button-1>", lambda _e, dk=dest_key, t=title: _on_tile_click(dk, t))
            target_w.bind("<Enter>", lambda _e, dk=dest_key, t=title: _on_tile_enter(dk, t))
            target_w.bind("<Leave>", lambda _e, dk=dest_key: _on_tile_leave(dk))

    def set_button_locked(dest_key: str, locked: bool) -> None:
        if dest_key in tile_widgets:
            state["locked"][dest_key] = bool(locked)
            _apply_tile_style(dest_key)

    def set_edition_name(name: str) -> None:
        clean = str(name or "Reely")
        state["edition_name"] = clean
        edition_var.set(clean)

    def set_hovered_key(dest_key: Optional[str]) -> None:
        prev = state["hover_key"]
        state["hover_key"] = dest_key
        if prev and prev in tile_widgets:
            _apply_tile_style(prev)
        if dest_key and dest_key in tile_widgets:
            hover_lbl_var.set(tile_widgets[dest_key]["title"])
            _apply_tile_style(dest_key)
        else:
            hover_lbl_var.set("Hover or click a hub tile")

    return {
        "buttons": state["buttons"],
        "set_button_locked": set_button_locked,
        "set_edition_name": set_edition_name,
        "set_hovered_key": set_hovered_key,
        "shutdown": lambda: None,
        "get_state": lambda: {
            "button_keys": [d[0] for d in DASHBOARD_DESTINATIONS],
            "spool_loaded": bool(state["spool_loaded"]),
            "edition_name": state["edition_name"],
            "hover_key": state["hover_key"],
            "locked": dict(state["locked"]),
        },
    }
