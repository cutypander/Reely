"""
gui_export_info.py - Vault WAV Exporter (`export_file`) & Info Documentation (`info`) Pages
==========================================================================================
Provides both GTK 4.0 and standard-library Tkinter builders for:
  1. `Export File` (`export_file`): Flips internal `.wav.NBSC_plus.<tier>.<fps>fps.<ch>.<mode>`
     vault files into standard playable `<name>_[NBSC+_...].wav` filenames and copies
     them to `~/Downloads` by default (with an interactive destination folder picker).
  2. `Info` (`info`): Documents the `.wav.NBSC_plus` suffix specification and the
     manual fallback (removing everything after `.wav` to restore a standard WAV file).
"""

import os
from typing import Any, Callable, Dict, List, Optional

from Reely_Core.core.file_io import (
    build_clean_export_filename as _core_build_clean_export_filename,
    default_external_export_dir as _core_default_external_export_dir,
    export_file_to_destination as _core_export_file_to_destination,
    is_nbsc_vault_filename as _core_is_nbsc_vault_filename,
    open_in_file_manager,
)
from Reely_Core.ui.gui_file_io import open_tk_directory_dialog

from Reely_Core.core.packet_registry import is_packet_enabled_in_config

try:
    if not is_packet_enabled_in_config("Data_Archival"):
        raise ImportError("Data_Archival disabled in packet_config.json")
    from Reely_Core.Data_Archival.vault_tags import (
        build_export_wav_filename,
        default_export_dir,
        export_vault_file,
        format_vault_display_label,
        is_cassette_audio_file,
        is_nbsc_vault_file,
        parse_vault_filename,
    )
except ImportError:
    build_export_wav_filename = _core_build_clean_export_filename  # type: ignore[assignment]
    default_export_dir = _core_default_external_export_dir  # type: ignore[assignment]
    export_vault_file = _core_export_file_to_destination  # type: ignore[assignment]
    is_nbsc_vault_file = _core_is_nbsc_vault_filename  # type: ignore[assignment]

    def format_vault_display_label(path_or_name: str, *_args: Any, **_kwargs: Any) -> str:
        return os.path.basename(str(path_or_name or ""))

    def is_cassette_audio_file(path_or_name: str) -> bool:
        bn = os.path.basename(str(path_or_name or "")).lower()
        return bn.endswith(".wav") or bn.endswith(".wav.") or _core_is_nbsc_vault_filename(bn)

    def parse_vault_filename(_path_or_name: str) -> Optional[Any]:
        return None


INFO_DOC_SECTIONS: List[tuple] = [
    (
        "Why `.wav.NBSC_plus` Vault Tagging Exists",
        "NBSC+ encoded cassette audio uses custom FSK leader headers and scanline-modulated MAC waveforms. "
        "To keep OS media players, phone sync daemons, and music libraries from automatically indexing or "
        "playing raw data noise, Reely saves vault recordings with a metadata suffix after `.wav`.",
    ),
    (
        "Suffix Structure & Examples",
        "Format: <name>.wav.NBSC_plus.<tape_tier>.<fps_or_vfr>.<channels>.<audio_mode>\n"
        "Example: clip.wav.NBSC_plus.t4.15fps.stereo.vbi\n"
        "VFR CD : movie.wav.NBSC_plus.cd.vfr25.4fps.base8.5fps.auto.stereo.vbi\n\n"
        "Tag Tokens:\n"
        "  * <tape_tier>  : cd (CD Audio 44.1 kHz), t1 (Type I Ferric), t2 (Type II Chrome), t4 (Type IV Metal), worn (Worn Portable), hifi\n"
        "  * <fps_or_vfr> : Fixed rate (e.g., 15fps) or variable boosted rate (vfr<eff>fps.base<orig>fps.<method>)\n"
        "  * <channels>   : stereo (2-ch L+R) or mono (1-ch)\n"
        "  * <audio_mode> : vbi (Video-First VBI digital audio) or split (Music-First L=Video / R=Audio)",
    ),
    (
        "Using Export File (~/Downloads Default)",
        "Use `Data & Archival -> Export File` to safely copy any vault file to `~/Downloads` (or a custom folder). "
        "Exporting automatically flips the vault suffix into a clean standard WAV filename:\n"
        "  clip.wav.NBSC_plus.t4.15fps.stereo.vbi  -->  clip_[NBSC+_t4_15fps_stereo_vbi].wav\n"
        "Your original vault file inside the Reely workspace remains completely untouched.",
    ),
    (
        "Manual Fallback (Zero-Tool Recovery)",
        "Every `.wav.NBSC_plus.*` file is still a completely standard 48 kHz (44.1 kHz for CD Audio), 16-bit PCM RIFF WAV underneath.\n"
        "If you ever need to open a vault file outside Reely without using the Exporter, simply rename the file "
        "and delete everything after `.wav`:\n"
        "  clip.wav.NBSC_plus.t4.15fps.stereo.vbi  -->  clip.wav",
    ),
]


def _discover_exportable_vault_files(app: Any) -> List[str]:
    """Collect `.wav.NBSC_plus.*` vault files and `.wav` files sorted vault-first, newest-first."""
    dirs = [
        getattr(app, "export_dir", ""),
        getattr(app, "received_dir", ""),
        getattr(app, "cassette_text_dir", ""),
    ]
    seen = set()
    found: List[str] = []

    def _scan_dir(folder: str, include_subdirs: bool) -> None:
        if not folder or not os.path.isdir(folder):
            return
        try:
            names = os.listdir(folder)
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
            if not is_cassette_audio_file(fn) or not os.path.isfile(full):
                continue
            rp = os.path.realpath(full)
            if rp not in seen:
                seen.add(rp)
                found.append(full)

    for d in dirs:
        _scan_dir(d, True)

    def _sort_key(p: str) -> tuple:
        try:
            mt = -os.path.getmtime(p)
        except OSError:
            mt = 0.0
        return (0 if is_nbsc_vault_file(p) else 1, mt, os.path.basename(p).lower())

    found.sort(key=_sort_key)
    return found


def _format_selected_preview(path: str) -> tuple:
    """Return `(tags_summary, flipped_filename)` for a selected vault/WAV path."""
    if not path:
        return ("Select a vault `.wav.NBSC_plus.*` or `.wav` file above.", "--")
    info = parse_vault_filename(path)
    flipped = build_export_wav_filename(path)
    if info.is_vault:
        summary = (
            f"Base: {info.base_name} | Tags: {' | '.join(info.badges)} "
            f"| Vault File: {info.raw_filename}"
        )
    else:
        summary = f"Standard WAV: {info.raw_filename} (no `.wav.NBSC_plus` suffix)"
    return summary, flipped


# ---------------------------------------------------------------------
# GTK 4.0 Export File & Info Page Builders
# ---------------------------------------------------------------------

def build_gtk4_export_page(
    *,
    app: Any,
    stack: Any,
    parent_window: Any,
    make_gtk_section_header: Callable[[str, str], Any],
    make_gtk_action_button: Callable[[str, str, str], Any],
    append_gtk_ribbon: Callable[..., Any],
    set_status: Callable[[str], None],
    append_log: Callable[[str], None],
) -> Dict[str, Any]:
    """Build the GTK 4 `Export File` page (`export_file`)."""
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, Gtk

    state: Dict[str, Any] = {
        "files": [],
        "dest_dir": default_export_dir(),
    }

    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroll.set_vexpand(True)

    page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    page.add_css_class("card-panel")
    scroll.set_child(page)

    page.append(make_gtk_section_header("Export File -- Playable WAV Exporter", "export_file"))
    sub = Gtk.Label(
        label=(
            "Convert internal `.wav.NBSC_plus.*` vault recordings into standard playable `.wav` files "
            "(for example, `clip_[NBSC+_t4_15fps_stereo_vbi].wav`) while keeping workspace originals safe."
        ),
        xalign=0,
    )
    sub.add_css_class("muted-text")
    sub.set_wrap(True)
    page.append(sub)

    src_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    src_card.add_css_class("sub-card")
    src_hdr = Gtk.Label(label="SOURCE VAULT RECORDING", xalign=0)
    src_hdr.add_css_class("sub-card-title")
    src_card.append(src_hdr)
    src_card.append(Gtk.Label(label="Recent NBSC+ Vault & Cassette WAV Files:", xalign=0))
    file_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
    src_card.append(file_dd)

    preview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    preview_box.add_css_class("dev-panel")
    tags_lbl = Gtk.Label(label="", xalign=0)
    tags_lbl.add_css_class("muted-text")
    tags_lbl.add_css_class("telemetry-mono")
    tags_lbl.set_wrap(True)
    flipped_lbl = Gtk.Label(label="Export Filename Preview: --", xalign=0)
    flipped_lbl.add_css_class("telemetry-mono")
    flipped_lbl.set_wrap(True)
    preview_box.append(tags_lbl)
    preview_box.append(flipped_lbl)
    src_card.append(preview_box)
    page.append(src_card)

    dest_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    dest_card.add_css_class("sub-card")
    dest_hdr = Gtk.Label(label="DESTINATION & EXPORT", xalign=0)
    dest_hdr.add_css_class("sub-card-title")
    dest_card.append(dest_hdr)
    dest_lbl = Gtk.Label(label="Destination Folder (default ~/Downloads):", xalign=0)
    dest_card.append(dest_lbl)
    dest_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    dest_entry = Gtk.Entry()
    dest_entry.set_hexpand(True)
    dest_entry.add_css_class("telemetry-mono")
    dest_entry.set_text(state["dest_dir"])
    dest_row.append(dest_entry)

    btn_choose = Gtk.Button(label="Choose Folder...")
    btn_choose.add_css_class("secondary-btn")
    dest_row.append(btn_choose)

    btn_reset_dl = Gtk.Button(label="Reset ~/Downloads")
    btn_reset_dl.add_css_class("secondary-btn")
    dest_row.append(btn_reset_dl)
    dest_card.append(dest_row)

    btn_export = make_gtk_action_button("Export Playable .wav", "file", "action-btn")
    btn_refresh = make_gtk_action_button("Refresh Vault List", "circle_dots", "secondary-btn")
    append_gtk_ribbon(dest_card, btn_export, btn_refresh, sep=False)

    result_lbl = Gtk.Label(label="", xalign=0)
    result_lbl.add_css_class("muted-text")
    result_lbl.add_css_class("telemetry-mono")
    result_lbl.set_wrap(True)
    dest_card.append(result_lbl)
    page.append(dest_card)

    def _selected_file() -> str:
        idx = int(file_dd.get_selected())
        files = state.get("files", [])
        return files[idx] if 0 <= idx < len(files) else ""

    def _update_preview(*_a: Any) -> None:
        sel = _selected_file()
        tags_s, flipped = _format_selected_preview(sel)
        tags_lbl.set_text(tags_s)
        dest_dir = (dest_entry.get_text() or "").strip() or default_export_dir()
        if sel:
            flipped_lbl.set_text(f"Export Filename: {flipped}  ->  {os.path.join(os.path.expanduser(dest_dir), flipped)}")
        else:
            flipped_lbl.set_text("Export Filename Preview: --")

    def refresh_files() -> None:
        prev = _selected_file()
        files = _discover_exportable_vault_files(app)
        state["files"] = files
        labels = [format_vault_display_label(f) for f in files]
        file_dd.set_model(Gtk.StringList.new(labels))
        if prev and prev in files:
            file_dd.set_selected(files.index(prev))
        elif files:
            file_dd.set_selected(0)
        _update_preview()

    def _set_dest_dir(path_str: str) -> None:
        clean = os.path.abspath(os.path.expanduser(path_str or default_export_dir()))
        state["dest_dir"] = clean
        dest_entry.set_text(clean)
        _update_preview()

    def _on_choose_folder(*_a: Any) -> None:
        cur_dir = os.path.abspath(os.path.expanduser((dest_entry.get_text() or "").strip() or default_export_dir()))
        if hasattr(Gtk, "FileDialog"):
            dlg = Gtk.FileDialog.new()
            dlg.set_title("Select Export Destination Folder")
            if os.path.isdir(cur_dir):
                try:
                    dlg.set_initial_folder(Gio.File.new_for_path(cur_dir))
                except Exception:
                    pass

            def _done(d: Any, res: Any) -> None:
                try:
                    gf = d.select_folder_finish(res)
                    if gf is not None and gf.get_path():
                        _set_dest_dir(gf.get_path())
                        set_status(f"Export destination set to: {gf.get_path()}")
                except Exception:
                    pass

            dlg.select_folder(parent_window, None, _done)
            return

        chooser = Gtk.FileChooserNative.new(
            "Select Export Destination Folder",
            parent_window,
            Gtk.FileChooserAction.SELECT_FOLDER,
            "Select",
            "Cancel",
        )
        if os.path.isdir(cur_dir):
            try:
                chooser.set_current_folder(Gio.File.new_for_path(cur_dir))
            except Exception:
                pass

        def _resp(_dlg: Any, resp_id: int) -> None:
            if resp_id == Gtk.ResponseType.ACCEPT:
                gf = chooser.get_file()
                if gf is not None and gf.get_path():
                    _set_dest_dir(gf.get_path())
            chooser.destroy()

        chooser.connect("response", _resp)
        chooser.show()

    def export_selected(*_a: Any) -> Optional[Dict[str, Any]]:
        sel = _selected_file()
        if not sel or not os.path.isfile(sel):
            set_status("Select a vault WAV file to export first.")
            result_lbl.set_text("No vault `.wav.NBSC_plus.*` or `.wav` file selected.")
            return None
        dest_dir = (dest_entry.get_text() or "").strip() or default_export_dir()
        try:
            res = export_vault_file(sel, dest_dir=dest_dir, overwrite=False)
            app.logger.log("VAULT_EXPORT_GUI", "SUCCESS", {
                "Source Vault": os.path.basename(sel),
                "Exported WAV": res["dest_filename"],
                "Destination": res["dest_path"],
                "Size Bytes": res["size_bytes"],
            })
            msg = f"Exported playable WAV: {res['dest_path']} ({res['size_bytes']:,} B)"
            result_lbl.set_text(msg)
            append_log(f"\n[EXPORT] {msg}\n")
            set_status(f"Exported to {res['dest_filename']}")
            return res
        except Exception as e:
            err = f"Export failed: {e}"
            result_lbl.set_text(err)
            append_log(f"\n[ERROR] {err}\n")
            set_status(err)
            return None

    file_dd.connect("notify::selected", _update_preview)
    dest_entry.connect("changed", _update_preview)
    btn_choose.connect("clicked", _on_choose_folder)
    btn_reset_dl.connect("clicked", lambda *_: (_set_dest_dir(default_export_dir()), set_status("Export destination reset to ~/Downloads")))
    btn_export.connect("clicked", export_selected)
    btn_refresh.connect("clicked", lambda *_: refresh_files())

    refresh_files()
    stack.add_named(scroll, "export_file")

    return {
        "refresh_files": refresh_files,
        "get_dest_dir": lambda: (dest_entry.get_text() or "").strip() or default_export_dir(),
        "set_dest_dir": _set_dest_dir,
        "export_selected": export_selected,
    }


def build_gtk4_info_page(
    *,
    stack: Any,
    make_gtk_section_header: Callable[[str, str], Any],
) -> Dict[str, Any]:
    """Build the GTK 4 `Info` documentation tab (`info`)."""
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroll.set_vexpand(True)

    page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    page.add_css_class("card-panel")
    scroll.set_child(page)

    page.append(make_gtk_section_header("Info -- NBSC+ Vault Format & Manual Recovery", "info"))

    for title, body in INFO_DOC_SECTIONS:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.add_css_class("dev-panel")
        h_lbl = Gtk.Label(label=title, xalign=0)
        h_lbl.add_css_class("subsec-title")
        b_lbl = Gtk.Label(label=body, xalign=0)
        b_lbl.add_css_class("muted-text")
        b_lbl.add_css_class("telemetry-mono")
        b_lbl.set_wrap(True)
        b_lbl.set_selectable(True)
        card.append(h_lbl)
        card.append(b_lbl)
        page.append(card)

    stack.add_named(scroll, "info")
    return {}


# ---------------------------------------------------------------------
# Standard Library Tkinter Export File & Info Page Builders
# ---------------------------------------------------------------------

def build_tk_export_page(
    *,
    app: Any,
    parent_page: Any,
    make_tk_section_header: Callable[[Any, str, str], None],
    make_tk_ribbon: Callable[..., Any],
    set_status: Callable[[str], None],
    append_log: Callable[[str], None],
    parent_window: Any = None,
    bg_input: str = "#16161a",
    fg_main: str = "#f5f5f7",
    accent: str = "#b91c1c",
) -> Dict[str, Any]:
    """Build the Tkinter `Export File` page (`export_file`)."""
    import tkinter as tk
    from tkinter import ttk

    state: Dict[str, Any] = {
        "files": [],
    }

    make_tk_section_header(parent_page, "Export File -- Playable WAV Exporter", "export_file")
    ttk.Label(
        parent_page,
        text="Flip `.wav.NBSC_plus.*` vault files into standard playable `.wav` files in ~/Downloads or a chosen folder.",
        style="Muted.TLabel",
        wraplength=700,
    ).pack(anchor="w", pady=(0, 4))

    file_lb = tk.Listbox(
        parent_page, height=6, bg=bg_input, fg=fg_main,
        selectbackground=accent, selectforeground="#ffffff", relief="flat",
    )
    file_lb.pack(fill="x", pady=4)

    tags_var = tk.StringVar(value="")
    flipped_var = tk.StringVar(value="Export Filename Preview: --")
    ttk.Label(parent_page, textvariable=tags_var, style="Muted.TLabel", wraplength=700).pack(anchor="w")
    ttk.Label(parent_page, textvariable=flipped_var, style="Card.TLabel", wraplength=700).pack(anchor="w", pady=(2, 6))

    dest_row = ttk.Frame(parent_page, style="Card.TFrame")
    dest_row.pack(fill="x", pady=4)
    ttk.Label(dest_row, text="Destination:", style="Card.TLabel").pack(side="left", padx=(0, 6))
    dest_var = tk.StringVar(value=default_export_dir())
    dest_entry = tk.Entry(
        dest_row,
        textvariable=dest_var,
        bg=bg_input,
        fg=fg_main,
        insertbackground=fg_main,
        relief="flat",
        bd=0,
        highlightthickness=1,
        highlightbackground="#33333a",
        highlightcolor="#dc2626",
    )
    dest_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

    def _choose_dir() -> None:
        init_d = os.path.abspath(os.path.expanduser(dest_var.get().strip() or default_export_dir()))
        picked = open_tk_directory_dialog(
            parent_window or parent_page,
            title="Select Export Destination Folder",
            initial_dir=init_d,
            on_error=lambda err: (set_status(err), append_log(f"\n[ERROR] {err}\n")),
        )
        if picked:
            dest_var.set(os.path.abspath(picked))
            _update_preview()

    ttk.Button(dest_row, text="Choose Folder...", style="Secondary.TButton", command=_choose_dir).pack(side="left", padx=(0, 4))
    ttk.Button(dest_row, text="Reset ~/Downloads", style="Secondary.TButton", command=lambda: (dest_var.set(default_export_dir()), _update_preview())).pack(side="left")

    result_var = tk.StringVar(value="")

    def _selected_file() -> str:
        sel = file_lb.curselection()
        files = state.get("files", [])
        if sel and 0 <= sel[0] < len(files):
            return files[sel[0]]
        return files[0] if files else ""

    def _update_preview(*_a: Any) -> None:
        sel = _selected_file()
        t_s, fl = _format_selected_preview(sel)
        tags_var.set(t_s)
        d = os.path.expanduser(dest_var.get().strip() or default_export_dir())
        flipped_var.set(f"Export Filename: {fl} -> {os.path.join(d, fl)}" if sel else "Export Filename Preview: --")

    def refresh_files() -> None:
        prev = _selected_file() if file_lb.curselection() else ""
        files = _discover_exportable_vault_files(app)
        state["files"] = files
        file_lb.delete(0, "end")
        for f in files:
            file_lb.insert("end", format_vault_display_label(f))
        if prev and prev in files:
            file_lb.selection_set(files.index(prev))
        elif files:
            file_lb.selection_set(0)
        _update_preview()

    def export_selected() -> Optional[Dict[str, Any]]:
        sel = _selected_file()
        if not sel or not os.path.isfile(sel):
            set_status("Select a vault WAV file to export first.")
            return None
        try:
            res = export_vault_file(sel, dest_dir=dest_var.get().strip() or default_export_dir(), overwrite=False)
            app.logger.log("VAULT_EXPORT_GUI", "SUCCESS", {
                "Source Vault": os.path.basename(sel),
                "Exported WAV": res["dest_filename"],
                "Destination": res["dest_path"],
                "Size Bytes": res["size_bytes"],
            })
            msg = f"Exported playable WAV: {res['dest_path']} ({res['size_bytes']:,} B)"
            result_var.set(msg)
            append_log(f"\n[EXPORT] {msg}\n")
            set_status(f"Exported to {res['dest_filename']}")
            return res
        except Exception as e:
            err = f"Export failed: {e}"
            result_var.set(err)
            append_log(f"\n[ERROR] {err}\n")
            set_status(err)
            return None

    def _open_output_folder() -> bool:
        target_dir = dest_var.get().strip() or default_export_dir()
        ok, detail = open_in_file_manager(target_dir, create_dir=True)
        set_status(f"Opened output folder: {detail}" if ok else f"Could not open folder: {detail}")
        return ok

    file_lb.bind("<<ListboxSelect>>", _update_preview)
    dest_entry.bind("<KeyRelease>", _update_preview)
    dest_entry.bind("<FocusOut>", _update_preview)
    ribbon = make_tk_ribbon(parent_page)
    ttk.Button(ribbon, text="Export Playable .wav", command=export_selected).pack(side="left", padx=(0, 6))
    ttk.Button(ribbon, text="Refresh Vault List", style="Secondary.TButton", command=refresh_files).pack(side="left", padx=(0, 6))
    btn_open_out = ttk.Button(ribbon, text="Open Output Folder", style="Secondary.TButton", command=_open_output_folder)
    btn_open_out.pack(side="left")
    ttk.Label(parent_page, textvariable=result_var, style="Muted.TLabel", wraplength=700).pack(anchor="w", pady=4)

    refresh_files()
    return {
        "refresh_files": refresh_files,
        "get_dest_dir": lambda: dest_var.get().strip() or default_export_dir(),
        "set_dest_dir": lambda p: (dest_var.set(os.path.abspath(os.path.expanduser(p or default_export_dir()))), _update_preview()),
        "export_selected": export_selected,
        "open_output_folder": _open_output_folder,
        "widgets": {"btn_open_out": btn_open_out},
    }


def build_tk_info_page(
    *,
    parent_page: Any,
    make_tk_section_header: Callable[[Any, str, str], None],
) -> Dict[str, Any]:
    """Build the Tkinter `Info` documentation tab (`info`)."""
    from tkinter import ttk

    make_tk_section_header(parent_page, "Info -- NBSC+ Vault Format & Manual Recovery", "info")
    for title, body in INFO_DOC_SECTIONS:
        ttk.Label(parent_page, text=title, style="Card.TLabel").pack(anchor="w", pady=(8, 2))
        ttk.Label(parent_page, text=body, style="Muted.TLabel", wraplength=700, justify="left").pack(anchor="w", pady=(0, 4))
    return {}
