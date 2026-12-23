"""
Optical Disc Burning & Swipe Subsection UI (GTK4 + Tkinter `clam` parity).

Pure-stdlib eager imports only; all optical inspection/burning helpers and GUI
toolkit modules are imported lazily inside functions and builders.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple


_NONE_LABEL = "— None —"


def _format_mmss(sec: float) -> str:
    total = max(0, int(round(float(sec))))
    return f"{total // 60:02d}:{total % 60:02d}"


def _classify_export_wav(path: str, export_videos_dir: str) -> str:
    """Classify an archive/video WAV into ``nbsc`` or ``archival``."""
    try:
        ap = os.path.abspath(path)
        if export_videos_dir and ap.startswith(os.path.abspath(export_videos_dir) + os.sep):
            return "nbsc"
    except Exception:
        pass
    lower = os.path.basename(path).lower()
    if "_nbsc" in lower or "nbsc_" in lower:
        return "nbsc"
    return "archival"


def discover_burnable_wavs(
    app: Any,
    bridge: Optional[Any] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Collect WAV files and active/pending encode tickets split cleanly into
    ``nbsc`` and ``archival`` buckets.
    """
    from Reely_Core.NBSC_Plus.optical_burn import inspect_wav_redbook_estimate

    buckets: Dict[str, List[Dict[str, Any]]] = {"nbsc": [], "archival": []}
    seen_paths: Set[str] = set()

    if bridge is not None and hasattr(bridge, "list_encode_tickets"):
        try:
            for tkt in bridge.list_encode_tickets(include_ready=True):
                cat = "nbsc" if getattr(tkt, "category", "archival") == "nbsc" else "archival"
                if tkt.is_pending():
                    buckets[cat].append({
                        "key": f"ticket:{tkt.ticket_id}",
                        "kind": "ticket",
                        "category": cat,
                        "label": f"[IN PROGRESS] {tkt.label} (waiting...)",
                        "path": "",
                        "ticket": tkt,
                        "duration_sec": 0.0,
                        "pending": True,
                        "mtime": time.time() + 1000.0,
                    })
                elif tkt.ok and tkt.wav_path and os.path.isfile(tkt.wav_path):
                    ap = os.path.abspath(tkt.wav_path)
                    if ap not in seen_paths:
                        seen_paths.add(ap)
                        _sec_est, dur = inspect_wav_redbook_estimate(ap)
                        buckets[cat].append({
                            "key": f"path:{ap}",
                            "kind": "wav",
                            "category": cat,
                            "label": f"{os.path.basename(ap)} ({_format_mmss(dur)})",
                            "path": ap,
                            "ticket": tkt,
                            "duration_sec": dur,
                            "pending": False,
                            "mtime": os.path.getmtime(ap),
                        })
        except Exception:
            pass

    export_videos_dir = str(getattr(app, "export_videos_dir", "") or "")
    export_dir = str(getattr(app, "export_dir", "") or "")
    cassette_text_dir = str(getattr(app, "cassette_text_dir", "") or "")

    scan_dirs: List[Tuple[str, Optional[str]]] = []
    if export_videos_dir:
        scan_dirs.append((export_videos_dir, "nbsc"))
    if export_dir:
        scan_dirs.append((export_dir, None))
    if cassette_text_dir:
        scan_dirs.append((cassette_text_dir, "archival"))

    disk_entries: Dict[str, List[Dict[str, Any]]] = {"nbsc": [], "archival": []}
    for folder, forced_cat in scan_dirs:
        if not folder or not os.path.isdir(folder):
            continue
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for fname in names:
            if not fname.lower().endswith(".wav"):
                continue
            fpath = os.path.abspath(os.path.join(folder, fname))
            if not os.path.isfile(fpath) or fpath in seen_paths:
                continue
            seen_paths.add(fpath)
            cat = forced_cat or _classify_export_wav(fpath, export_videos_dir)
            _sec_est, dur = inspect_wav_redbook_estimate(fpath)
            try:
                mtime = os.path.getmtime(fpath)
            except OSError:
                mtime = 0.0
            disk_entries[cat].append({
                "key": f"path:{fpath}",
                "kind": "wav",
                "category": cat,
                "label": f"{fname} ({_format_mmss(dur)})",
                "path": fpath,
                "ticket": None,
                "duration_sec": dur,
                "pending": False,
                "mtime": mtime,
            })

    for cat in ("nbsc", "archival"):
        disk_entries[cat].sort(key=lambda item: float(item.get("mtime", 0.0)), reverse=True)
        buckets[cat].extend(disk_entries[cat])

    return buckets


class _OpticalDiscState:
    """Shared controller state for Single File and Multi-Track Disc selection rules."""

    def __init__(self) -> None:
        self.mode: str = "single"  # "single" | "multi"
        self.single_keys: Dict[str, str] = {"nbsc": "", "archival": ""}
        self.multi_keys: Dict[str, Set[str]] = {"nbsc": set(), "archival": set()}

    def set_mode(self, mode: str) -> None:
        self.mode = "multi" if str(mode) == "multi" else "single"

    def select_single(self, category: str, key: str) -> None:
        cat = "nbsc" if category == "nbsc" else "archival"
        other = "archival" if cat == "nbsc" else "nbsc"
        cleaned = str(key or "").strip()
        self.single_keys[cat] = cleaned
        if cleaned:
            self.single_keys[other] = ""

    def toggle_multi(self, category: str, key: str, checked: bool) -> None:
        cat = "nbsc" if category == "nbsc" else "archival"
        other = "archival" if cat == "nbsc" else "nbsc"
        cleaned = str(key or "").strip()
        if not cleaned:
            return
        if checked:
            self.multi_keys[cat].add(cleaned)
            self.multi_keys[other].clear()
        else:
            self.multi_keys[cat].discard(cleaned)

    def clear_all(self) -> None:
        self.single_keys["nbsc"] = ""
        self.single_keys["archival"] = ""
        self.multi_keys["nbsc"].clear()
        self.multi_keys["archival"].clear()

    def hidden_multi_category(self) -> str:
        """Return category currently hidden in Multi-Track mode (or ``""``)."""
        if self.multi_keys["nbsc"]:
            return "archival"
        if self.multi_keys["archival"]:
            return "nbsc"
        return ""

    def prune_missing(self, catalog: Dict[str, List[Dict[str, Any]]]) -> None:
        valid_nbsc = {item["key"] for item in catalog.get("nbsc", [])}
        valid_arch = {item["key"] for item in catalog.get("archival", [])}
        if self.single_keys["nbsc"] and self.single_keys["nbsc"] not in valid_nbsc:
            self.single_keys["nbsc"] = ""
        if self.single_keys["archival"] and self.single_keys["archival"] not in valid_arch:
            self.single_keys["archival"] = ""
        self.multi_keys["nbsc"] &= valid_nbsc
        self.multi_keys["archival"] &= valid_arch

    def get_armed_entries(
        self,
        catalog: Dict[str, List[Dict[str, Any]]],
    ) -> Tuple[str, List[Dict[str, Any]], str]:
        by_key: Dict[str, Dict[str, Any]] = {}
        for cat in ("nbsc", "archival"):
            for item in catalog.get(cat, []):
                by_key[item["key"]] = item

        entries: List[Dict[str, Any]] = []
        armed_cat = ""
        if self.mode == "single":
            for cat in ("nbsc", "archival"):
                k = self.single_keys.get(cat, "")
                if k and k in by_key:
                    entries = [by_key[k]]
                    armed_cat = cat
                    break
        else:
            for cat in ("nbsc", "archival"):
                keys = self.multi_keys.get(cat, set())
                if keys:
                    armed_cat = cat
                    for item in catalog.get(cat, []):
                        if item["key"] in keys:
                            entries.append(item)
                    break

        if not entries:
            return "", [], "No tracks armed | 00:00 / 80:00 CD-R"

        total_sec = sum(float(item.get("duration_sec", 0.0)) for item in entries)
        pending_n = sum(1 for item in entries if item.get("pending"))
        pend_tag = f" ({pending_n} awaiting encode)" if pending_n else ""
        cat_lbl = "NBSC+ Video" if armed_cat == "nbsc" else "Data & Archival"
        summary = (
            f"{len(entries)} track(s) [{cat_lbl}]{pend_tag} | "
            f"{_format_mmss(total_sec)} / 80:00 CD-R"
        )
        return armed_cat, entries, summary


def _build_burn_confirm_summary(
    armed_cat: str,
    entries: List[Dict[str, Any]],
    device: str,
    backend_label: str,
    speed_x: int,
    settle_sec: int,
    media_status: Optional[Dict[str, Any]],
) -> Tuple[str, bool, bool]:
    """
    Build human-readable confirmation text and detect if disc blanking or
    non-empty CD-R warning applies.
    Returns ``(message, rw_needs_blank, non_empty_cdr)``.
    """
    total_sec = sum(float(item.get("duration_sec", 0.0)) for item in entries)
    lines = [
        f"Category     : {'NBSC+ Video Disc' if armed_cat == 'nbsc' else 'Data & Archival Disc'}",
        f"Tracks ({len(entries)})   :",
    ]
    for idx, item in enumerate(entries[:8], 1):
        pending_tag = " [Awaiting Encode]" if item.get("pending") else ""
        lines.append(f"  {idx}. {item['label']}{pending_tag}")
    if len(entries) > 8:
        lines.append(f"  ... +{len(entries) - 8} more track(s)")
    lines.extend([
        f"Est. Runtime : {_format_mmss(total_sec)} / 80:00 CD-R",
        f"Target Drive : {device or 'Auto-detect'}",
        f"Burner Engine: {backend_label} @ {speed_x}x",
        f"OS Settle    : {int(settle_sec)}s safety delay after encoding finishes",
    ])

    rw_needs_blank = False
    non_empty_cdr = False
    if media_status:
        has_disc = bool(media_status.get("has_disc", False))
        needs_blank = bool(media_status.get("needs_blank", False))
        disc_type = str(media_status.get("disc_type", "") or "").lower()
        if has_disc and needs_blank:
            rw_needs_blank = True
            lines.append("")
            lines.append(
                f"[!] Disc in drive is not blank (type={disc_type or 'recorded'}). "
                "Quick-blanking (CD-RW) is required before burning."
            )

    return "\n".join(lines), rw_needs_blank, non_empty_cdr


def _probe_drive_and_media(device: str) -> Tuple[List[str], Optional[Dict[str, Any]]]:
    drives: List[str] = []
    media: Optional[Dict[str, Any]] = None
    try:
        from Reely_Core.NBSC_Plus.optical_cd import enumerate_optical_drives, get_optical_backend

        be = get_optical_backend()
        for item in enumerate_optical_drives(backend=be):
            dev = str(getattr(item, "device", "") or "").strip()
            if dev and dev not in drives:
                drives.append(dev)
        target = device or (drives[0] if drives else "")
        if target:
            drv_info = be.probe_drive_status(target)
            has_disc = bool(getattr(drv_info, "disc_present", False))
            dtype = str(getattr(drv_info, "disc_type", "none") or "none").lower()
            is_blank = dtype == "blank"
            media = {
                "has_disc": has_disc,
                "disc_type": dtype,
                "empty_disc": is_blank,
                "needs_blank": bool(has_disc and not is_blank),
            }
    except Exception:
        pass
    return drives, media


def _describe_backends() -> Tuple[List[str], List[str], Dict[str, str]]:
    """Return ``(backend_keys, backend_labels, key_to_label)`` for settings & UI."""
    from Reely_Core.NBSC_Plus.optical_burn import detect_burn_backends

    keys = ["auto"]
    labels = ["Auto (Best Installed)"]
    k2l = {"auto": "Auto (Best Installed)"}
    for be in detect_burn_backends():
        info = be.info()
        status = "Ready" if info.available else "Not Installed"
        lbl = f"{info.name} [{status}]"
        keys.append(info.key)
        labels.append(lbl)
        k2l[info.key] = lbl
    return keys, labels, k2l


def _make_burn_items(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in entries:
        if item.get("ticket") is not None and item.get("pending"):
            out.append({
                "ticket": item["ticket"],
                "label": item.get("label", "Queued Encode"),
                "category": item.get("category", "nbsc"),
            })
        elif item.get("path"):
            out.append({
                "path": item["path"],
                "label": os.path.basename(item["path"]),
                "category": item.get("category", "nbsc"),
            })
    return out


# =====================================================================
# Shared Action Dispatcher (confirm, queue burn, export CUE)
# =====================================================================


def _execute_armed_burn(
    bridge: Any,
    state: _OpticalDiscState,
    catalog: Dict[str, List[Dict[str, Any]]],
    *,
    confirm_fn: Callable[[str, str, bool, bool], Tuple[bool, bool]],
    on_queued_clear: Callable[[], None],
    on_status: Callable[[str], None],
) -> Dict[str, Any]:
    armed_cat, entries, _summary = state.get_armed_entries(catalog)
    if not entries:
        on_status("Select at least one WAV or pending ticket first.")
        return {"ok": False, "message": "No tracks armed."}

    device = str(bridge.settings.get("cd_device", "") or "").strip()
    backend_key = str(bridge.settings.get("cd_burner_backend", "auto") or "auto").strip().lower()
    speed_x = int(bridge.settings.get("cd_write_speed", 4) or 4)
    settle_sec = int(bridge.settings.get("cd_burn_settle_sec", 10) or 10)
    _, _, k2l = _describe_backends()
    backend_label = k2l.get(backend_key, backend_key)

    _drives, media_status = _probe_drive_and_media(device)
    msg, rw_needs_blank, non_empty_cdr = _build_burn_confirm_summary(
        armed_cat=armed_cat,
        entries=entries,
        device=device,
        backend_label=backend_label,
        speed_x=speed_x,
        settle_sec=settle_sec,
        media_status=media_status,
    )
    ok, blank_rw_confirmed = confirm_fn("Confirm Optical Disc Burn", msg, rw_needs_blank, non_empty_cdr)
    if not ok:
        on_status("Burn cancelled before queueing.")
        return {"ok": False, "cancelled": True, "message": "Cancelled by user."}
    if rw_needs_blank and not blank_rw_confirmed:
        on_status("CD-RW blanking not confirmed — burn aborted.")
        return {"ok": False, "message": "CD-RW blanking not confirmed."}

    res = bridge.queue_optical_burn(
        _make_burn_items(entries),
        device=device,
        category=armed_cat or "nbsc",
        backend_key=backend_key,
        speed_x=speed_x,
        blank_rw_confirmed=bool(blank_rw_confirmed),
        settle_sec=float(settle_sec),
    )
    if res.get("ok"):
        state.clear_all()
        on_queued_clear()
        on_status(str(res.get("message") or "Burn job queued."))
    else:
        on_status(str(res.get("message") or "Failed to queue optical burn."))
    return res


def _execute_export_cue(
    bridge: Any,
    state: _OpticalDiscState,
    catalog: Dict[str, List[Dict[str, Any]]],
    on_status: Callable[[str], None],
) -> Dict[str, Any]:
    armed_cat, entries, _summary = state.get_armed_entries(catalog)
    ready_paths = [str(e["path"]) for e in entries if e.get("path") and os.path.isfile(str(e["path"]))]
    if not ready_paths:
        on_status("Export .CUE / WAV requires at least one finished WAV selection.")
        return {"ok": False, "message": "No ready WAVs selected."}
    bridge.export_optical_cue_bundle(
        ready_paths,
        bundle_name=f"reely_{(armed_cat or 'disc').lower()}",
    )
    on_status("Exporting Red Book .CUE / WAV bundle in background...")
    return {"ok": True, "count": len(ready_paths)}


# =====================================================================
# GTK4 Optical Disc Page Builder
# =====================================================================


def build_gtk4_optical_disc_page(
    bridge: Any,
    app: Any,
    page_box: Any,
    main_window: Optional[Any] = None,
) -> Dict[str, Any]:
    """Build the Optical Disc Burn & Queue subsection inside a GTK4 page box."""
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk

    state = _OpticalDiscState()
    catalog: Dict[str, List[Dict[str, Any]]] = {"nbsc": [], "archival": []}
    ui_syncing = {"active": False}
    multi_chk_widgets: Dict[str, Dict[str, Any]] = {"nbsc": {}, "archival": {}}

    hdr = Gtk.Label(label="Optical Disc (Red Book CD-R / CD-RW)")
    hdr.set_xalign(0)
    hdr.add_css_class("section-title")
    page_box.append(hdr)

    sub = Gtk.Label(
        label="Burn encoded NBSC+ Video WAVs or Data & Archival WAVs (including live in-progress encode tickets with 10s OS settle)."
    )
    sub.set_xalign(0)
    sub.set_wrap(True)
    sub.add_css_class("section-sub")
    page_box.append(sub)

    # Top Row: Segmented Mode Switcher Pills
    mode_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    mode_card.add_css_class("card")
    mode_lbl = Gtk.Label(label="Burn Mode:")
    mode_lbl.add_css_class("section-sub")
    mode_card.append(mode_lbl)

    btn_single_mode = Gtk.Button(label="Single File")
    btn_single_mode.add_css_class("cat-pill")
    btn_single_mode.add_css_class("cat-pill-active")
    btn_multi_mode = Gtk.Button(label="Multi-Track Disc")
    btn_multi_mode.add_css_class("cat-pill")
    mode_card.append(btn_single_mode)
    mode_card.append(btn_multi_mode)

    btn_refresh_sources = Gtk.Button(label="Refresh WAVs")
    btn_refresh_sources.add_css_class("secondary-btn")
    btn_refresh_sources.set_hexpand(False)
    spacer = Gtk.Box()
    spacer.set_hexpand(True)
    mode_card.append(spacer)
    mode_card.append(btn_refresh_sources)
    page_box.append(mode_card)

    # Middle Swappable Selection Panel (Gtk.Stack -> fixed slot height)
    mid_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    mid_card.add_css_class("card")
    mid_stack = Gtk.Stack()
    mid_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
    mid_card.append(mid_stack)

    # Panel A: Single File (Two Side-by-Side Dropdowns defaulting to — None —)
    single_pane = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    single_nbsc_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    single_nbsc_box.set_hexpand(True)
    l_sn = Gtk.Label(label="NBSC+ Video WAVs")
    l_sn.set_xalign(0)
    l_sn.add_css_class("progress-stage-label")
    single_nbsc_dd = Gtk.DropDown(model=Gtk.StringList.new([_NONE_LABEL]))
    single_nbsc_dd.set_hexpand(True)
    single_nbsc_box.append(l_sn)
    single_nbsc_box.append(single_nbsc_dd)

    single_arch_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    single_arch_box.set_hexpand(True)
    l_sa = Gtk.Label(label="Data & Archival WAVs")
    l_sa.set_xalign(0)
    l_sa.add_css_class("progress-stage-label")
    single_arch_dd = Gtk.DropDown(model=Gtk.StringList.new([_NONE_LABEL]))
    single_arch_dd.set_hexpand(True)
    single_arch_box.append(l_sa)
    single_arch_box.append(single_arch_dd)

    single_pane.append(single_nbsc_box)
    single_pane.append(single_arch_box)
    mid_stack.add_named(single_pane, "single")

    # Panel B: Multi-Track Checklist Dropdowns (MenuButton + Popover with CheckButtons)
    multi_pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    multi_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)

    multi_nbsc_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    multi_nbsc_box.set_hexpand(True)
    l_mn = Gtk.Label(label="NBSC+ Video Checklist")
    l_mn.set_xalign(0)
    l_mn.add_css_class("progress-stage-label")
    multi_nbsc_btn = Gtk.MenuButton(label="NBSC+ Videos (0 selected)")
    multi_nbsc_btn.add_css_class("secondary-btn")
    multi_nbsc_btn.set_hexpand(True)
    pop_nbsc = Gtk.Popover()
    scr_nbsc = Gtk.ScrolledWindow()
    scr_nbsc.set_min_content_height(180)
    scr_nbsc.set_min_content_width(340)
    list_nbsc_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    scr_nbsc.set_child(list_nbsc_box)
    pop_nbsc.set_child(scr_nbsc)
    multi_nbsc_btn.set_popover(pop_nbsc)
    multi_nbsc_box.append(l_mn)
    multi_nbsc_box.append(multi_nbsc_btn)

    multi_arch_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    multi_arch_box.set_hexpand(True)
    l_ma = Gtk.Label(label="Data & Archival Checklist")
    l_ma.set_xalign(0)
    l_ma.add_css_class("progress-stage-label")
    multi_arch_btn = Gtk.MenuButton(label="Data Archives (0 selected)")
    multi_arch_btn.add_css_class("secondary-btn")
    multi_arch_btn.set_hexpand(True)
    pop_arch = Gtk.Popover()
    scr_arch = Gtk.ScrolledWindow()
    scr_arch.set_min_content_height(180)
    scr_arch.set_min_content_width(340)
    list_arch_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    scr_arch.set_child(list_arch_box)
    pop_arch.set_child(scr_arch)
    multi_arch_btn.set_popover(pop_arch)
    multi_arch_box.append(l_ma)
    multi_arch_box.append(multi_arch_btn)

    multi_row.append(multi_nbsc_box)
    multi_row.append(multi_arch_box)
    multi_pane.append(multi_row)

    mid_stack.add_named(multi_pane, "multi")
    mid_stack.set_visible_child_name("single")

    armed_summary_lbl = Gtk.Label(label="No tracks armed | 00:00 / 80:00 CD-R")
    armed_summary_lbl.set_xalign(0)
    armed_summary_lbl.add_css_class("section-sub")
    mid_card.append(armed_summary_lbl)
    page_box.append(mid_card)

    # Anchored Contextual Actions Row (never shifts)
    action_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    action_card.add_css_class("card")
    btn_burn = Gtk.Button(label="Burn to Disc")
    btn_burn.add_css_class("action-btn")
    btn_burn.set_sensitive(False)
    btn_export_cue = Gtk.Button(label="Export .CUE / WAV")
    btn_export_cue.add_css_class("secondary-btn")
    btn_export_cue.set_sensitive(False)
    btn_cancel_job = Gtk.Button(label="Cancel Active Job")
    btn_cancel_job.add_css_class("secondary-btn")
    btn_cancel_job.set_sensitive(False)
    action_card.append(btn_burn)
    action_card.append(btn_export_cue)
    action_card.append(btn_cancel_job)
    page_box.append(action_card)

    # Anchored Live Progress & Telemetry Card
    prog_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    prog_card.add_css_class("progress-card")
    stage_lbl = Gtk.Label(label="Optical Queue: Idle")
    stage_lbl.set_xalign(0)
    stage_lbl.add_css_class("progress-stage-label")
    prog_bar = Gtk.ProgressBar()
    prog_bar.set_fraction(0.0)
    detail_lbl = Gtk.Label(label="Select a WAV or active encode ticket above to arm a disc burn.")
    detail_lbl.set_xalign(0)
    detail_lbl.set_wrap(True)
    detail_lbl.add_css_class("section-sub")
    prog_card.append(stage_lbl)
    prog_card.append(prog_bar)
    prog_card.append(detail_lbl)
    page_box.append(prog_card)

    # Bottom-most Hardware & Burner Settings Card
    cfg_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    cfg_card.add_css_class("card")
    cfg_title = Gtk.Label(label="Burner Hardware & Safety Settings")
    cfg_title.set_xalign(0)
    cfg_title.add_css_class("progress-stage-label")
    cfg_card.append(cfg_title)

    cfg_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    cfg_row.set_hexpand(True)

    drive_vals: List[str] = [""]
    drive_dd = Gtk.DropDown(model=Gtk.StringList.new(["Auto-detect Drive"]))
    drive_dd.set_hexpand(True)

    be_keys, be_labels, _k2l = _describe_backends()
    be_dd = Gtk.DropDown(model=Gtk.StringList.new(be_labels))
    be_dd.set_hexpand(True)

    spd_vals = [1, 2, 4, 8, 16, 24]
    spd_dd = Gtk.DropDown(model=Gtk.StringList.new([f"{s}x" for s in spd_vals]))

    settle_vals = [0, 5, 10, 15, 20, 30]
    settle_dd = Gtk.DropDown(
        model=Gtk.StringList.new(["0s", "5s", "10s (Default)", "15s", "20s", "30s"])
    )

    btn_refresh_drives = Gtk.Button(label="Scan Drives")
    btn_refresh_drives.add_css_class("secondary-btn")

    for lbl_txt, widget in (
        ("Drive:", drive_dd),
        ("Burner:", be_dd),
        ("Speed:", spd_dd),
        ("Settle:", settle_dd),
    ):
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        col.set_hexpand(widget in (drive_dd, be_dd))
        lb = Gtk.Label(label=lbl_txt)
        lb.set_xalign(0)
        lb.add_css_class("section-sub")
        col.append(lb)
        col.append(widget)
        cfg_row.append(col)
    cfg_row.append(btn_refresh_drives)
    cfg_card.append(cfg_row)
    page_box.append(cfg_card)

    # ---- Sync & Refresh Helpers ----
    def _sync_armed_ui() -> None:
        _cat, entries, summary = state.get_armed_entries(catalog)
        armed_summary_lbl.set_text(summary)
        has_entries = bool(entries)
        has_ready = any(bool(e.get("path") and not e.get("pending")) for e in entries)
        btn_burn.set_sensitive(has_entries)
        btn_export_cue.set_sensitive(has_ready)

        multi_nbsc_btn.set_label(f"NBSC+ Videos ({len(state.multi_keys['nbsc'])} selected)")
        multi_arch_btn.set_label(f"Data Archives ({len(state.multi_keys['archival'])} selected)")

        hidden = state.hidden_multi_category()
        multi_nbsc_box.set_visible(hidden != "nbsc")
        multi_arch_box.set_visible(hidden != "archival")

    def _populate_single_dropdowns() -> None:
        ui_syncing["active"] = True
        try:
            for cat, dd in (("nbsc", single_nbsc_dd), ("archival", single_arch_dd)):
                items = [_NONE_LABEL] + [it["label"] for it in catalog.get(cat, [])]
                dd.set_model(Gtk.StringList.new(items))
                cur_key = state.single_keys.get(cat, "")
                sel_idx = 0
                for idx, it in enumerate(catalog.get(cat, []), 1):
                    if it["key"] == cur_key:
                        sel_idx = idx
                        break
                dd.set_selected(sel_idx)
        finally:
            ui_syncing["active"] = False

    def _populate_multi_checklists() -> None:
        ui_syncing["active"] = True
        try:
            for cat, box in (("nbsc", list_nbsc_box), ("archival", list_arch_box)):
                child = box.get_first_child()
                while child is not None:
                    nxt = child.get_next_sibling()
                    box.remove(child)
                    child = nxt
                multi_chk_widgets[cat] = {}
                cat_items = catalog.get(cat, [])
                if not cat_items:
                    empty_lbl = Gtk.Label(label="(No WAVs or active tickets in this category)")
                    empty_lbl.set_xalign(0)
                    empty_lbl.add_css_class("section-sub")
                    box.append(empty_lbl)
                    continue
                for it in cat_items:
                    k = it["key"]
                    chk = Gtk.CheckButton(label=it["label"])
                    chk.set_active(k in state.multi_keys[cat])

                    def _on_toggled(btn, category_name=cat, key_val=k):
                        if ui_syncing["active"]:
                            return
                        state.toggle_multi(category_name, key_val, bool(btn.get_active()))
                        other = "archival" if category_name == "nbsc" else "nbsc"
                        ui_syncing["active"] = True
                        try:
                            for ow in multi_chk_widgets[other].values():
                                ow.set_active(False)
                        finally:
                            ui_syncing["active"] = False
                        _sync_armed_ui()

                    chk.connect("toggled", _on_toggled)
                    multi_chk_widgets[cat][k] = chk
                    box.append(chk)
        finally:
            ui_syncing["active"] = False

    def refresh_sources() -> None:
        nonlocal catalog
        catalog = discover_burnable_wavs(app, bridge)
        state.prune_missing(catalog)
        _populate_single_dropdowns()
        _populate_multi_checklists()
        _sync_armed_ui()

    def clear_all_arming() -> None:
        state.clear_all()
        pop_nbsc.popdown()
        pop_arch.popdown()
        ui_syncing["active"] = True
        try:
            single_nbsc_dd.set_selected(0)
            single_arch_dd.set_selected(0)
            for cat in ("nbsc", "archival"):
                for w in multi_chk_widgets[cat].values():
                    w.set_active(False)
        finally:
            ui_syncing["active"] = False
        _sync_armed_ui()

    def on_leave_page() -> None:
        clear_all_arming()

    def sync_hardware_settings() -> None:
        nonlocal drive_vals
        ui_syncing["active"] = True
        try:
            drives, _m = _probe_drive_and_media("")
            cur_dev = str(bridge.settings.get("cd_device", "") or "").strip()
            drive_vals = [""] + drives
            if cur_dev and cur_dev not in drive_vals:
                drive_vals.append(cur_dev)
            drive_lbls = ["Auto-detect Drive"] + drive_vals[1:]
            drive_dd.set_model(Gtk.StringList.new(drive_lbls))
            drive_dd.set_selected(drive_vals.index(cur_dev) if cur_dev in drive_vals else 0)

            cur_be = str(bridge.settings.get("cd_burner_backend", "auto") or "auto").strip().lower()
            be_dd.set_selected(be_keys.index(cur_be) if cur_be in be_keys else 0)

            cur_spd = int(bridge.settings.get("cd_write_speed", 4) or 4)
            spd_dd.set_selected(spd_vals.index(cur_spd) if cur_spd in spd_vals else spd_vals.index(4))

            cur_settle = int(bridge.settings.get("cd_burn_settle_sec", 10) or 10)
            settle_dd.set_selected(
                settle_vals.index(cur_settle) if cur_settle in settle_vals else settle_vals.index(10)
            )
        finally:
            ui_syncing["active"] = False

    def _on_mode_click(mode_name: str) -> None:
        state.set_mode(mode_name)
        mid_stack.set_visible_child_name(state.mode)
        if state.mode == "single":
            btn_single_mode.add_css_class("cat-pill-active")
            btn_multi_mode.remove_css_class("cat-pill-active")
        else:
            btn_multi_mode.add_css_class("cat-pill-active")
            btn_single_mode.remove_css_class("cat-pill-active")
        _sync_armed_ui()

    btn_single_mode.connect("clicked", lambda _b: _on_mode_click("single"))
    btn_multi_mode.connect("clicked", lambda _b: _on_mode_click("multi"))
    btn_refresh_sources.connect("clicked", lambda _b: refresh_sources())
    btn_refresh_drives.connect("clicked", lambda _b: sync_hardware_settings())

    def _on_single_changed(cat: str) -> None:
        if ui_syncing["active"]:
            return
        dd = single_nbsc_dd if cat == "nbsc" else single_arch_dd
        other_dd = single_arch_dd if cat == "nbsc" else single_nbsc_dd
        idx = int(dd.get_selected())
        items = catalog.get(cat, [])
        key = items[idx - 1]["key"] if 0 < idx <= len(items) else ""
        state.select_single(cat, key)
        if key:
            ui_syncing["active"] = True
            try:
                other_dd.set_selected(0)
            finally:
                ui_syncing["active"] = False
        _sync_armed_ui()

    single_nbsc_dd.connect("notify::selected", lambda *_a: _on_single_changed("nbsc"))
    single_arch_dd.connect("notify::selected", lambda *_a: _on_single_changed("archival"))

    def _on_hw_changed(*_a) -> None:
        if ui_syncing["active"]:
            return
        d_idx = int(drive_dd.get_selected())
        if 0 <= d_idx < len(drive_vals):
            bridge.update_setting("cd_device", drive_vals[d_idx])
        b_idx = int(be_dd.get_selected())
        if 0 <= b_idx < len(be_keys):
            bridge.update_setting("cd_burner_backend", be_keys[b_idx])
        s_idx = int(spd_dd.get_selected())
        if 0 <= s_idx < len(spd_vals):
            bridge.update_setting("cd_write_speed", spd_vals[s_idx])
        t_idx = int(settle_dd.get_selected())
        if 0 <= t_idx < len(settle_vals):
            bridge.update_setting("cd_burn_settle_sec", settle_vals[t_idx])

    drive_dd.connect("notify::selected", _on_hw_changed)
    be_dd.connect("notify::selected", _on_hw_changed)
    spd_dd.connect("notify::selected", _on_hw_changed)
    settle_dd.connect("notify::selected", _on_hw_changed)

    def _gtk_confirm_async() -> None:
        armed_cat, entries, _sum = state.get_armed_entries(catalog)
        if not entries:
            return
        device = str(bridge.settings.get("cd_device", "") or "").strip()
        backend_key = str(bridge.settings.get("cd_burner_backend", "auto") or "auto").strip().lower()
        speed_x = int(bridge.settings.get("cd_write_speed", 4) or 4)
        settle_sec = int(bridge.settings.get("cd_burn_settle_sec", 10) or 10)
        _, _, k2l = _describe_backends()
        backend_label = k2l.get(backend_key, backend_key)
        _drives, media_status = _probe_drive_and_media(device)
        msg, rw_needs_blank, _non_empty_cdr = _build_burn_confirm_summary(
            armed_cat=armed_cat,
            entries=entries,
            device=device,
            backend_label=backend_label,
            speed_x=speed_x,
            settle_sec=settle_sec,
            media_status=media_status,
        )

        dlg = Gtk.Window(
            title="Confirm Optical Disc Burn",
            transient_for=main_window,
            modal=True,
        )
        dlg.set_default_size(480, 320)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(14)
        box.set_margin_bottom(14)
        box.set_margin_start(14)
        box.set_margin_end(14)
        lbl = Gtk.Label(label=msg)
        lbl.set_xalign(0)
        lbl.set_wrap(True)
        box.append(lbl)

        rw_chk = Gtk.CheckButton(
            label="Confirm quick-blank CD-RW before burning (erases existing tracks)"
        )
        rw_chk.set_visible(rw_needs_blank)
        box.append(rw_chk)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_row.set_halign(Gtk.Align.END)
        c_btn = Gtk.Button(label="Cancel")
        c_btn.add_css_class("secondary-btn")
        ok_btn = Gtk.Button(label="Confirm & Queue Burn")
        ok_btn.add_css_class("action-btn")
        ok_btn.set_sensitive(not rw_needs_blank)
        if rw_needs_blank:
            rw_chk.connect("toggled", lambda b: ok_btn.set_sensitive(bool(b.get_active())))

        c_btn.connect("clicked", lambda _b: dlg.close())

        def _commit(_b) -> None:
            blank_ok = bool(rw_chk.get_active()) if rw_needs_blank else False
            dlg.close()
            res = bridge.queue_optical_burn(
                _make_burn_items(entries),
                device=device,
                category=armed_cat or "nbsc",
                backend_key=backend_key,
                speed_x=speed_x,
                blank_rw_confirmed=blank_ok,
                settle_sec=float(settle_sec),
            )
            if res.get("ok"):
                clear_all_arming()
                detail_lbl.set_text(str(res.get("message") or "Burn job queued."))
            else:
                detail_lbl.set_text(str(res.get("message") or "Burn failed to queue."))

        ok_btn.connect("clicked", _commit)
        btn_row.append(c_btn)
        btn_row.append(ok_btn)
        box.append(btn_row)
        dlg.set_child(box)
        dlg.present()

    btn_burn.connect("clicked", lambda _b: _gtk_confirm_async())
    btn_export_cue.connect(
        "clicked",
        lambda _b: _execute_export_cue(bridge, state, catalog, detail_lbl.set_text),
    )
    btn_cancel_job.connect("clicked", lambda _b: bridge.get_burn_queue().cancel_all())

    def _on_queue_update(snap: Dict[str, Any]) -> None:
        def _apply() -> bool:
            st = str(snap.get("state") or "idle").replace("_", " ").title()
            frac = max(0.0, min(1.0, float(snap.get("progress", 0.0))))
            rem = int(snap.get("queued_count", 0))
            stage_lbl.set_text(f"Optical Queue: {st}" + (f" ({rem} waiting)" if rem else ""))
            prog_bar.set_fraction(frac)
            if snap.get("detail"):
                detail_lbl.set_text(str(snap["detail"]))
            active = bool(snap.get("active", False) or rem > 0)
            btn_cancel_job.set_sensitive(active)
            return False

        GLib.idle_add(_apply)

    bridge.add_burn_queue_listener(_on_queue_update)
    bridge.add_ticket_listener(lambda: GLib.idle_add(lambda: (refresh_sources(), False)[1]))

    sync_hardware_settings()
    refresh_sources()

    return {
        "page": page_box,
        "state": state,
        "refresh_sources": refresh_sources,
        "sync_hardware": sync_hardware_settings,
        "clear_all": clear_all_arming,
        "on_leave_page": on_leave_page,
        "set_optical_mode": lambda enabled: page_box.set_sensitive(bool(enabled)),
    }


# =====================================================================
# Tkinter Optical Disc Page Builder (`clam` dark parity)
# =====================================================================


def build_tk_optical_disc_page(
    bridge: Any,
    app: Any,
    parent: Any,
    *,
    confirm_fn: Optional[Callable[[str, str, bool, bool], Tuple[bool, bool]]] = None,
) -> Dict[str, Any]:
    """Build the Optical Disc Burn & Queue subsection in Tkinter (`clam`)."""
    import tkinter as tk
    from tkinter import messagebox, ttk

    state = _OpticalDiscState()
    catalog: Dict[str, List[Dict[str, Any]]] = {"nbsc": [], "archival": []}
    ui_syncing = {"active": False}
    key_maps: Dict[str, List[str]] = {"nbsc": [""], "archival": [""]}
    multi_vars: Dict[str, Dict[str, tk.BooleanVar]] = {"nbsc": {}, "archival": {}}
    popup_ref: Dict[str, Any] = {"win": None}

    if confirm_fn is None:
        def _default_confirm(title: str, msg: str, rw_blank: bool, _non_empty: bool) -> Tuple[bool, bool]:
            ok = bool(messagebox.askyesno(title, msg))
            if not ok:
                return False, False
            if rw_blank:
                rw_ok = bool(
                    messagebox.askyesno(
                        "Confirm CD-RW Quick Blank",
                        "This will ERASE existing tracks on the CD-RW before burning. Proceed?",
                    )
                )
                return rw_ok, rw_ok
            return True, False
        confirm_fn = _default_confirm

    # Header
    hdr_box = ttk.Frame(parent)
    hdr_box.pack(fill="x", padx=12, pady=(10, 6))
    ttk.Label(hdr_box, text="Optical Disc (Red Book CD-R / CD-RW)", font=("TkDefaultFont", 13, "bold")).pack(anchor="w")
    ttk.Label(
        hdr_box,
        text="Burn NBSC+ Video or Data & Archival WAVs (including active [IN PROGRESS] tickets + 10s OS settle).",
        foreground="#a1a1aa",
    ).pack(anchor="w", pady=(2, 0))

    # Top Mode Switcher Row
    mode_row = ttk.Frame(parent)
    mode_row.pack(fill="x", padx=12, pady=4)
    ttk.Label(mode_row, text="Burn Mode:").pack(side="left", padx=(0, 8))

    btn_single = ttk.Button(mode_row, text="Single File")
    btn_multi = ttk.Button(mode_row, text="Multi-Track Disc")
    btn_refresh = ttk.Button(mode_row, text="Refresh WAVs")
    btn_single.pack(side="left", padx=(0, 4))
    btn_multi.pack(side="left", padx=4)
    btn_refresh.pack(side="right")

    # Swappable Middle Container (keeps Burn Actions + Progress + Hardware anchored)
    mid_frame = ttk.LabelFrame(parent, text="Disc Source Selection")
    mid_frame.pack(fill="x", padx=12, pady=6)
    swap_slot = ttk.Frame(mid_frame)
    swap_slot.pack(fill="x", padx=8, pady=6)

    # Panel A: Single File
    single_frame = ttk.Frame(swap_slot)
    single_left = ttk.Frame(single_frame)
    single_left.pack(side="left", fill="x", expand=True, padx=(0, 6))
    ttk.Label(single_left, text="NBSC+ Video WAVs").pack(anchor="w")
    single_nbsc_var = tk.StringVar(value=_NONE_LABEL)
    single_nbsc_cb = ttk.Combobox(single_left, textvariable=single_nbsc_var, state="readonly", width=34)
    single_nbsc_cb.pack(fill="x", pady=(2, 0))

    single_right = ttk.Frame(single_frame)
    single_right.pack(side="left", fill="x", expand=True, padx=(6, 0))
    ttk.Label(single_right, text="Data & Archival WAVs").pack(anchor="w")
    single_arch_var = tk.StringVar(value=_NONE_LABEL)
    single_arch_cb = ttk.Combobox(single_right, textvariable=single_arch_var, state="readonly", width=34)
    single_arch_cb.pack(fill="x", pady=(2, 0))
    single_frame.pack(fill="x")

    # Panel B: Multi-Track Checklist Dropdowns
    multi_frame = ttk.Frame(swap_slot)
    multi_left = ttk.Frame(multi_frame)
    multi_left.pack(side="left", fill="x", expand=True, padx=(0, 6))
    ttk.Label(multi_left, text="NBSC+ Video Checklist").pack(anchor="w")
    multi_nbsc_btn = ttk.Button(multi_left, text="NBSC+ Videos (0 selected)")
    multi_nbsc_btn.pack(fill="x", pady=(2, 0))

    multi_right = ttk.Frame(multi_frame)
    multi_right.pack(side="left", fill="x", expand=True, padx=(6, 0))
    ttk.Label(multi_right, text="Data & Archival Checklist").pack(anchor="w")
    multi_arch_btn = ttk.Button(multi_right, text="Data Archives (0 selected)")
    multi_arch_btn.pack(fill="x", pady=(2, 0))

    armed_var = tk.StringVar(value="No tracks armed | 00:00 / 80:00 CD-R")
    ttk.Label(mid_frame, textvariable=armed_var, foreground="#fca5a5").pack(anchor="w", padx=8, pady=(0, 6))

    # Anchored Contextual Actions
    act_row = ttk.Frame(parent)
    act_row.pack(fill="x", padx=12, pady=6)
    btn_burn = ttk.Button(act_row, text="Burn to Disc", state="disabled")
    btn_export_cue = ttk.Button(act_row, text="Export .CUE / WAV", state="disabled")
    btn_cancel = ttk.Button(act_row, text="Cancel Active Job", state="disabled")
    btn_burn.pack(side="left", padx=(0, 6))
    btn_export_cue.pack(side="left", padx=6)
    btn_cancel.pack(side="left", padx=6)

    # Anchored Progress Telemetry Card
    prog_frame = ttk.LabelFrame(parent, text="Optical Queue Telemetry")
    prog_frame.pack(fill="x", padx=12, pady=6)
    stage_var = tk.StringVar(value="Optical Queue: Idle")
    detail_var = tk.StringVar(value="Select a WAV or active encode ticket above to arm a disc burn.")
    ttk.Label(prog_frame, textvariable=stage_var, foreground="#fca5a5").pack(anchor="w", padx=8, pady=(4, 2))
    prog_var = tk.DoubleVar(value=0.0)
    ttk.Progressbar(prog_frame, variable=prog_var, maximum=100.0).pack(fill="x", padx=8, pady=2)
    ttk.Label(prog_frame, textvariable=detail_var, wraplength=640).pack(anchor="w", padx=8, pady=(2, 6))

    # Bottom Hardware & Burner Settings Row
    hw_frame = ttk.LabelFrame(parent, text="Burner Hardware & Safety Settings")
    hw_frame.pack(fill="x", padx=12, pady=(6, 12))

    drive_vals: List[str] = [""]
    drive_var = tk.StringVar(value="Auto-detect Drive")
    drive_cb = ttk.Combobox(hw_frame, textvariable=drive_var, state="readonly", width=22)

    be_keys, be_labels, k2l = _describe_backends()
    be_var = tk.StringVar(value=k2l.get("auto", be_labels[0]))
    be_cb = ttk.Combobox(hw_frame, textvariable=be_var, values=be_labels, state="readonly", width=26)

    spd_vals = [1, 2, 4, 8, 16, 24]
    spd_var = tk.StringVar(value="4x")
    spd_cb = ttk.Combobox(hw_frame, textvariable=spd_var, values=[f"{s}x" for s in spd_vals], state="readonly", width=6)

    settle_vals = [0, 5, 10, 15, 20, 30]
    settle_lbls = ["0s", "5s", "10s (Default)", "15s", "20s", "30s"]
    settle_var = tk.StringVar(value="10s (Default)")
    settle_cb = ttk.Combobox(hw_frame, textvariable=settle_var, values=settle_lbls, state="readonly", width=13)

    hw_inner = ttk.Frame(hw_frame)
    hw_inner.pack(fill="x", padx=8, pady=6)
    for txt, w in (("Drive:", drive_cb), ("Burner:", be_cb), ("Speed:", spd_cb), ("Settle:", settle_cb)):
        col = ttk.Frame(hw_inner)
        col.pack(side="left", padx=(0, 8))
        ttk.Label(col, text=txt).pack(anchor="w")
        w.pack(anchor="w")
    ttk.Button(hw_inner, text="Scan Drives", command=lambda: sync_hardware()).pack(side="right", anchor="s")

    def _close_popup() -> None:
        win = popup_ref.get("win")
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
            popup_ref["win"] = None

    def _sync_armed_ui() -> None:
        _cat, entries, summary = state.get_armed_entries(catalog)
        armed_var.set(summary)
        btn_burn.configure(state="normal" if entries else "disabled")
        has_ready = any(bool(e.get("path") and not e.get("pending")) for e in entries)
        btn_export_cue.configure(state="normal" if has_ready else "disabled")
        multi_nbsc_btn.configure(text=f"NBSC+ Videos ({len(state.multi_keys['nbsc'])} selected)")
        multi_arch_btn.configure(text=f"Data Archives ({len(state.multi_keys['archival'])} selected)")

        hidden = state.hidden_multi_category()
        if state.mode == "multi":
            multi_left.pack_forget()
            multi_right.pack_forget()
            if hidden != "nbsc":
                multi_left.pack(side="left", fill="x", expand=True, padx=(0, 6))
            if hidden != "archival":
                multi_right.pack(side="left", fill="x", expand=True, padx=(6, 0))

    def _rebuild_multi_vars() -> None:
        for cat in ("nbsc", "archival"):
            old_vars = multi_vars[cat]
            new_vars: Dict[str, tk.BooleanVar] = {}
            for it in catalog.get(cat, []):
                k = it["key"]
                var = old_vars.get(k) or tk.BooleanVar(value=False)
                var.set(k in state.multi_keys[cat])
                new_vars[k] = var
            multi_vars[cat] = new_vars

    def _populate_single() -> None:
        ui_syncing["active"] = True
        try:
            for cat, cb, var in (
                ("nbsc", single_nbsc_cb, single_nbsc_var),
                ("archival", single_arch_cb, single_arch_var),
            ):
                items = catalog.get(cat, [])
                key_maps[cat] = [""] + [it["key"] for it in items]
                labels = [_NONE_LABEL] + [it["label"] for it in items]
                cb.configure(values=labels)
                cur = state.single_keys.get(cat, "")
                if cur in key_maps[cat]:
                    var.set(labels[key_maps[cat].index(cur)])
                else:
                    var.set(_NONE_LABEL)
        finally:
            ui_syncing["active"] = False

    def refresh_sources() -> None:
        nonlocal catalog
        catalog = discover_burnable_wavs(app, bridge)
        state.prune_missing(catalog)
        _populate_single()
        _rebuild_multi_vars()
        _sync_armed_ui()

    def clear_all_arming() -> None:
        _close_popup()
        state.clear_all()
        ui_syncing["active"] = True
        try:
            single_nbsc_var.set(_NONE_LABEL)
            single_arch_var.set(_NONE_LABEL)
            for cat in ("nbsc", "archival"):
                for var in multi_vars[cat].values():
                    var.set(False)
        finally:
            ui_syncing["active"] = False
        _sync_armed_ui()

    def on_leave_page() -> None:
        clear_all_arming()

    def sync_hardware() -> None:
        nonlocal drive_vals
        ui_syncing["active"] = True
        try:
            drives, _m = _probe_drive_and_media("")
            cur_dev = str(bridge.settings.get("cd_device", "") or "").strip()
            drive_vals = [""] + drives
            if cur_dev and cur_dev not in drive_vals:
                drive_vals.append(cur_dev)
            d_lbls = ["Auto-detect Drive"] + drive_vals[1:]
            drive_cb.configure(values=d_lbls)
            drive_var.set(cur_dev if cur_dev in drive_vals and cur_dev else "Auto-detect Drive")

            cur_be = str(bridge.settings.get("cd_burner_backend", "auto") or "auto").strip().lower()
            be_var.set(k2l.get(cur_be, be_labels[0]))

            cur_spd = int(bridge.settings.get("cd_write_speed", 4) or 4)
            spd_var.set(f"{cur_spd if cur_spd in spd_vals else 4}x")

            cur_settle = int(bridge.settings.get("cd_burn_settle_sec", 10) or 10)
            s_idx = settle_vals.index(cur_settle) if cur_settle in settle_vals else settle_vals.index(10)
            settle_var.set(settle_lbls[s_idx])
        finally:
            ui_syncing["active"] = False

    def set_mode(mode_name: str) -> None:
        _close_popup()
        state.set_mode(mode_name)
        single_frame.pack_forget()
        multi_frame.pack_forget()
        if state.mode == "single":
            single_frame.pack(fill="x")
        else:
            multi_frame.pack(fill="x")
        _sync_armed_ui()

    def set_multi_checked(category: str, key: str, checked: bool) -> None:
        state.toggle_multi(category, key, bool(checked))
        other = "archival" if category == "nbsc" else "nbsc"
        if key in multi_vars[category]:
            multi_vars[category][key].set(bool(checked))
        for ov in multi_vars[other].values():
            ov.set(False)
        _sync_armed_ui()

    def _open_multi_popup(category: str, anchor_btn: Any) -> None:
        _close_popup()
        items = catalog.get(category, [])
        win = tk.Toplevel(parent)
        win.wm_overrideredirect(True)
        popup_ref["win"] = win
        try:
            x = anchor_btn.winfo_rootx()
            y = anchor_btn.winfo_rooty() + anchor_btn.winfo_height()
            win.geometry(f"+{x}+{y}")
        except Exception:
            pass
        box = ttk.LabelFrame(
            win,
            text="NBSC+ Video WAVs" if category == "nbsc" else "Data & Archival WAVs",
        )
        box.pack(fill="both", expand=True)
        if not items:
            ttk.Label(box, text="(No WAVs or active tickets)").pack(padx=10, pady=8)
        for it in items:
            k = it["key"]
            var = multi_vars[category].get(k) or tk.BooleanVar(value=k in state.multi_keys[category])
            multi_vars[category][k] = var

            def _on_chk(cat_name=category, key_val=k, v=var) -> None:
                set_multi_checked(cat_name, key_val, bool(v.get()))

            ttk.Checkbutton(box, text=it["label"], variable=var, command=_on_chk).pack(
                anchor="w", padx=8, pady=2
            )
        ttk.Button(box, text="Done", command=_close_popup).pack(anchor="e", padx=8, pady=6)

    def _on_single_select(category: str) -> None:
        if ui_syncing["active"]:
            return
        cb = single_nbsc_cb if category == "nbsc" else single_arch_cb
        other_var = single_arch_var if category == "nbsc" else single_nbsc_var
        idx = cb.current()
        keys = key_maps[category]
        sel_key = keys[idx] if 0 <= idx < len(keys) else ""
        state.select_single(category, sel_key)
        if sel_key:
            ui_syncing["active"] = True
            try:
                other_var.set(_NONE_LABEL)
            finally:
                ui_syncing["active"] = False
        _sync_armed_ui()

    def _on_hw_selected(*_a) -> None:
        if ui_syncing["active"]:
            return
        d_idx = drive_cb.current()
        if 0 <= d_idx < len(drive_vals):
            bridge.update_setting("cd_device", drive_vals[d_idx])
        b_idx = be_cb.current()
        if 0 <= b_idx < len(be_keys):
            bridge.update_setting("cd_burner_backend", be_keys[b_idx])
        s_idx = spd_cb.current()
        if 0 <= s_idx < len(spd_vals):
            bridge.update_setting("cd_write_speed", spd_vals[s_idx])
        t_idx = settle_cb.current()
        if 0 <= t_idx < len(settle_vals):
            bridge.update_setting("cd_burn_settle_sec", settle_vals[t_idx])

    btn_single.configure(command=lambda: set_mode("single"))
    btn_multi.configure(command=lambda: set_mode("multi"))
    btn_refresh.configure(command=refresh_sources)
    multi_nbsc_btn.configure(command=lambda: _open_multi_popup("nbsc", multi_nbsc_btn))
    multi_arch_btn.configure(command=lambda: _open_multi_popup("archival", multi_arch_btn))

    single_nbsc_cb.bind("<<ComboboxSelected>>", lambda _e: _on_single_select("nbsc"))
    single_arch_cb.bind("<<ComboboxSelected>>", lambda _e: _on_single_select("archival"))
    for w in (drive_cb, be_cb, spd_cb, settle_cb):
        w.bind("<<ComboboxSelected>>", _on_hw_selected)

    def trigger_burn() -> Dict[str, Any]:
        return _execute_armed_burn(
            bridge,
            state,
            catalog,
            confirm_fn=confirm_fn,
            on_queued_clear=clear_all_arming,
            on_status=detail_var.set,
        )

    btn_burn.configure(command=trigger_burn)
    btn_export_cue.configure(
        command=lambda: _execute_export_cue(bridge, state, catalog, detail_var.set)
    )
    btn_cancel.configure(command=lambda: bridge.get_burn_queue().cancel_all())

    def _on_queue_update(snap: Dict[str, Any]) -> None:
        def _apply() -> None:
            st = str(snap.get("state") or "idle").replace("_", " ").title()
            rem = int(snap.get("queued_count", 0))
            stage_var.set(f"Optical Queue: {st}" + (f" ({rem} waiting)" if rem else ""))
            prog_var.set(max(0.0, min(100.0, float(snap.get("progress", 0.0)) * 100.0)))
            if snap.get("detail"):
                detail_var.set(str(snap["detail"]))
            active = bool(snap.get("active", False) or rem > 0)
            btn_cancel.configure(state="normal" if active else "disabled")

        try:
            parent.after(0, _apply)
        except Exception:
            pass

    def _on_ticket_event() -> None:
        try:
            parent.after(0, refresh_sources)
        except Exception:
            pass

    bridge.add_burn_queue_listener(_on_queue_update)
    bridge.add_ticket_listener(_on_ticket_event)

    sync_hardware()
    refresh_sources()

    return {
        "page": parent,
        "state": state,
        "refresh_sources": refresh_sources,
        "sync_hardware": sync_hardware,
        "set_mode": set_mode,
        "set_multi_checked": set_multi_checked,
        "trigger_burn": trigger_burn,
        "clear_all": clear_all_arming,
        "on_leave_page": on_leave_page,
        "set_optical_mode": lambda _enabled: None,
        "widgets": {
            "single_nbsc_cb": single_nbsc_cb,
            "single_arch_cb": single_arch_cb,
            "single_nbsc_var": single_nbsc_var,
            "single_arch_var": single_arch_var,
            "multi_nbsc_btn": multi_nbsc_btn,
            "multi_arch_btn": multi_arch_btn,
            "btn_burn": btn_burn,
            "btn_export_cue": btn_export_cue,
            "armed_var": armed_var,
            "detail_var": detail_var,
        },
    }


__all__ = [
    "discover_burnable_wavs",
    "build_gtk4_optical_disc_page",
    "build_tk_optical_disc_page",
]
