"""Lazy GTK 4.0 file picker and import/export flow helpers for Reely packets.

Pure stdlib at import time: PyGObject/GTK 4 is imported strictly inside callables so
CLI, headless tests, and pure-stdlib startup checks never incur GTK initialization.
"""

from __future__ import annotations

import os
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from Reely_Core.core.file_io import (
    build_clean_export_filename,
    default_external_export_dir,
    export_file_to_destination,
    import_files_to_workspace,
    import_media_smart,
    open_in_file_manager,
    open_path_in_os,
)


def _load_gtk4():
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, Gtk

    return Gio, Gtk


def _build_filter_store(Gtk: Any, Gio: Any, filters: Optional[Sequence[Tuple[str, Sequence[str]]]]):
    if not filters:
        return None
    store = Gio.ListStore.new(Gtk.FileFilter)
    for label, patterns in filters:
        flt = Gtk.FileFilter()
        flt.set_name(str(label))
        for pat in patterns:
            flt.add_pattern(str(pat))
        store.append(flt)
    all_flt = Gtk.FileFilter()
    all_flt.set_name("All Files")
    all_flt.add_pattern("*")
    store.append(all_flt)
    return store


def open_gtk4_import_dialog(
    parent_window: Any,
    *,
    title: str = "Import Files",
    initial_dir: Optional[str] = None,
    multiple: bool = True,
    filters: Optional[Sequence[Tuple[str, Sequence[str]]]] = None,
    on_selected: Optional[Callable[[List[str]], None]] = None,
) -> None:
    """Open a native GTK 4 open dialog and pass selected local paths to *on_selected*."""
    Gio, Gtk = _load_gtk4()

    def _emit(paths: List[str]) -> None:
        clean = [p for p in paths if p and os.path.isfile(p)]
        if clean and on_selected is not None:
            on_selected(clean)

    if hasattr(Gtk, "FileDialog"):
        dlg = Gtk.FileDialog()
        dlg.set_title(title)
        try:
            dlg.set_modal(True)
        except Exception:
            pass
        if initial_dir and os.path.isdir(initial_dir):
            try:
                dlg.set_initial_folder(Gio.File.new_for_path(initial_dir))
            except Exception:
                pass
        fstore = _build_filter_store(Gtk, Gio, filters)
        if fstore is not None:
            try:
                dlg.set_filters(fstore)
                dlg.set_default_filter(fstore.get_item(0))
            except Exception:
                pass

        if multiple and hasattr(dlg, "open_multiple"):
            def _on_multi_done(dialog_obj, res):
                try:
                    gfiles = dialog_obj.open_multiple_finish(res)
                except Exception:
                    return
                if not gfiles:
                    return
                paths = []
                for idx in range(gfiles.get_n_items()):
                    item = gfiles.get_item(idx)
                    if item is not None:
                        p = item.get_path()
                        if p:
                            paths.append(p)
                _emit(paths)

            dlg.open_multiple(parent_window, None, _on_multi_done)
            return

        def _on_single_done(dialog_obj, res):
            try:
                gfile = dialog_obj.open_finish(res)
            except Exception:
                return
            if gfile is not None and gfile.get_path():
                _emit([gfile.get_path()])

        dlg.open(parent_window, None, _on_single_done)
        return

    # Fallback for GTK < 4.10
    native = Gtk.FileChooserNative.new(
        title,
        parent_window,
        Gtk.FileChooserAction.OPEN,
        "Import",
        "Cancel",
    )
    try:
        native.set_modal(True)
        native.set_select_multiple(bool(multiple))
        if initial_dir and os.path.isdir(initial_dir):
            native.set_current_folder(Gio.File.new_for_path(initial_dir))
    except Exception:
        pass
    if filters:
        for label, patterns in filters:
            flt = Gtk.FileFilter()
            flt.set_name(str(label))
            for pat in patterns:
                flt.add_pattern(str(pat))
            native.add_filter(flt)

    def _on_resp(dlg, resp):
        try:
            if resp == Gtk.ResponseType.ACCEPT:
                paths: List[str] = []
                if multiple and hasattr(dlg, "get_files"):
                    gfiles = dlg.get_files()
                    for idx in range(gfiles.get_n_items()):
                        item = gfiles.get_item(idx)
                        if item is not None and item.get_path():
                            paths.append(item.get_path())
                elif dlg.get_file() is not None and dlg.get_file().get_path():
                    paths.append(dlg.get_file().get_path())
                _emit(paths)
        finally:
            try:
                dlg.destroy()
            except Exception:
                pass

    native.connect("response", _on_resp)
    native.show()


def open_gtk4_export_dialog(
    parent_window: Any,
    *,
    src_path: str,
    title: str = "Export File",
    suggested_name: Optional[str] = None,
    initial_dir: Optional[str] = None,
    clean_nbsc_name: bool = True,
    filters: Optional[Sequence[Tuple[str, Sequence[str]]]] = None,
    on_exported: Optional[Callable[[str], None]] = None,
    on_error: Optional[Callable[[str], None]] = None,
) -> None:
    """Open a native GTK 4 save dialog and export *src_path* to the chosen path."""
    if not src_path or not os.path.isfile(src_path):
        if on_error is not None:
            on_error(f"Source file not found: {src_path}")
        return

    Gio, Gtk = _load_gtk4()
    target_name = suggested_name or (
        build_clean_export_filename(src_path) if clean_nbsc_name else os.path.basename(src_path)
    )
    start_dir = (
        initial_dir
        if (initial_dir and os.path.isdir(initial_dir))
        else (
            default_external_export_dir()
            if os.path.isdir(default_external_export_dir())
            else os.path.expanduser("~")
        )
    )

    def _write_out(dest_path: str) -> None:
        try:
            written = export_file_to_destination(
                src_path,
                dest_path,
                clean_nbsc_name=False,
                overwrite=True,
            )
        except Exception as exc:
            if on_error is not None:
                on_error(str(exc))
            return
        if on_exported is not None:
            on_exported(written)

    if hasattr(Gtk, "FileDialog"):
        dlg = Gtk.FileDialog()
        dlg.set_title(title)
        try:
            dlg.set_modal(True)
        except Exception:
            pass
        try:
            dlg.set_initial_name(target_name)
        except Exception:
            pass
        if start_dir and os.path.isdir(start_dir):
            try:
                dlg.set_initial_folder(Gio.File.new_for_path(start_dir))
            except Exception:
                pass
        fstore = _build_filter_store(Gtk, Gio, filters)
        if fstore is not None:
            try:
                dlg.set_filters(fstore)
                dlg.set_default_filter(fstore.get_item(0))
            except Exception:
                pass

        def _on_save_done(dialog_obj, res):
            try:
                gfile = dialog_obj.save_finish(res)
            except Exception:
                return
            if gfile is not None and gfile.get_path():
                _write_out(gfile.get_path())

        dlg.save(parent_window, None, _on_save_done)
        return

    native = Gtk.FileChooserNative.new(
        title,
        parent_window,
        Gtk.FileChooserAction.SAVE,
        "Export",
        "Cancel",
    )
    try:
        native.set_modal(True)
        native.set_current_name(target_name)
        if start_dir and os.path.isdir(start_dir):
            native.set_current_folder(Gio.File.new_for_path(start_dir))
    except Exception:
        pass

    def _on_resp(dlg, resp):
        try:
            if resp == Gtk.ResponseType.ACCEPT and dlg.get_file() is not None:
                dest = dlg.get_file().get_path()
                if dest:
                    _write_out(dest)
        finally:
            try:
                dlg.destroy()
            except Exception:
                pass

    native.connect("response", _on_resp)
    native.show()


def run_packet_import_flow(
    parent_window: Any,
    *,
    title: str = "Import Files",
    dest_dir: Optional[str] = None,
    convert_root: Optional[str] = None,
    allowed_subdirs: Optional[Sequence[str]] = None,
    fallback_subdir: str = "",
    initial_dir: Optional[str] = None,
    filters: Optional[Sequence[Tuple[str, Sequence[str]]]] = None,
    multiple: bool = True,
    on_done: Optional[Callable[[List[str], List[Tuple[str, str]]], None]] = None,
) -> None:
    """Open an import dialog, copy chosen files into a packet workspace, and notify *on_done*."""
    def _after_pick(paths: List[str]) -> None:
        if dest_dir:
            copied, errors = import_files_to_workspace(paths, dest_dir)
        elif convert_root:
            copied, errors = import_media_smart(
                paths,
                convert_root,
                allowed_subdirs=allowed_subdirs,
                fallback_subdir=fallback_subdir,
            )
        else:
            copied, errors = [], [(p, "No destination directory configured") for p in paths]
        if on_done is not None:
            on_done(copied, errors)

    open_gtk4_import_dialog(
        parent_window,
        title=title,
        initial_dir=initial_dir,
        multiple=multiple,
        filters=filters,
        on_selected=_after_pick,
    )


_VALID_TK_EXT_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _sanitize_tk_glob_pattern(raw_pat: Any) -> Optional[str]:
    """Normalize a pattern to Windows-Tk-compatible `*.ext` or `*.*` syntax."""
    s = str(raw_pat or "").strip()
    if not s:
        return None
    if s in ("*", "*.*"):
        return "*.*"
    # Reject invalid multi-wildcard Windows patterns like '*.wav.*' or '*.NBSC_plus*'
    core = s.lstrip("*")
    if core.endswith(".*"):
        core = core[:-2]
    core = core.lstrip(".").rstrip("*")
    if not core:
        return "*.*" if "*" in s else None
    if "." in core:
        # Take the base token before extra wildcards/dots
        core = core.split(".")[0]
    if _VALID_TK_EXT_RE.match(core):
        return f"*.{core}"
    return None


def format_tk_filetypes(filters: Optional[Sequence[Tuple[str, Sequence[str]]]]) -> List[Tuple[str, str]]:
    """Convert filter tuples `(label, patterns)` into Windows-safe Tkinter `filetypes`."""
    out: List[Tuple[str, str]] = []
    has_all = False
    for label, patterns in filters or ():
        norm_pats: List[str] = []
        seen: set[str] = set()
        for pat in (patterns or ()):
            clean_pat = _sanitize_tk_glob_pattern(pat)
            if clean_pat and clean_pat not in seen:
                seen.add(clean_pat)
                norm_pats.append(clean_pat)
        if not norm_pats:
            continue
        joined = " ".join(norm_pats)
        if joined == "*.*":
            has_all = True
        out.append((str(label), joined))
    if not has_all:
        out.append(("All files", "*.*"))
    return out


_to_tk_filetypes = format_tk_filetypes


def _ensure_tk_initialdir(
    initial_dir: Optional[Any] = None,
    fallback_dir: Optional[Any] = None,
) -> str:
    """Resolve and create an existing string directory path suitable for Tk dialogs."""
    candidates: List[str] = []
    for raw in (initial_dir, fallback_dir, default_external_export_dir(), os.path.expanduser("~")):
        if raw is None:
            continue
        s = (os.fspath(raw) if isinstance(raw, os.PathLike) else str(raw)).strip()
        if s:
            candidates.append(str(os.path.abspath(os.path.expanduser(s))))

    for cand in candidates:
        try:
            os.makedirs(cand, exist_ok=True)
        except OSError:
            pass
        if os.path.isdir(cand):
            return cand
    return str(os.path.expanduser("~"))


def _resolve_tk_parent(parent_window: Any = None) -> Any:
    """Return the active toplevel Tk window so dialogs never open behind it on Windows."""
    if parent_window is not None:
        if hasattr(parent_window, "winfo_toplevel"):
            try:
                top = parent_window.winfo_toplevel()
                if top is not None:
                    return top
            except Exception:
                pass
        return parent_window
    try:
        import tkinter as tk

        return getattr(tk, "_default_root", None)
    except Exception:
        return None


def _surface_tk_io_error(
    title: str,
    message: str,
    *,
    parent: Any = None,
    on_error: Optional[Callable[[str], None]] = None,
    show_dialog: bool = False,
) -> None:
    """Report a file I/O or dialog failure via callback and optional native error dialog."""
    if on_error is not None:
        try:
            on_error(message)
        except Exception:
            pass
    if show_dialog or on_error is None:
        try:
            from tkinter import messagebox

            kw: Dict[str, Any] = {}
            if parent is not None:
                kw["parent"] = parent
            messagebox.showerror(title, message, **kw)
        except Exception:
            pass


def _split_tk_paths(raw_sel: Any, *, multiple: bool, active_parent: Any = None) -> List[str]:
    """Normalize `askopenfilename` / `askopenfilenames` return values across Linux, macOS, and Windows."""
    if isinstance(raw_sel, (tuple, list)):
        return [str(p) for p in raw_sel if p]
    if not isinstance(raw_sel, str) or not raw_sel.strip():
        return []
    if not multiple:
        return [raw_sel.strip()]
    if active_parent is not None and hasattr(active_parent, "tk") and hasattr(active_parent.tk, "splitlist"):
        try:
            return [str(p) for p in active_parent.tk.splitlist(raw_sel) if p]
        except Exception:
            pass
    if "{" in raw_sel:
        return [a or b for a, b in re.findall(r"\{([^}]*)\}|(\S+)", raw_sel) if (a or b)]
    return [raw_sel.strip()]


def open_tk_import_dialog(
    parent_window: Any = None,
    *,
    title: str = "Import Files",
    initial_dir: Optional[Any] = None,
    multiple: bool = True,
    filters: Optional[Sequence[Tuple[str, Sequence[str]]]] = None,
    on_selected: Optional[Callable[[List[str]], None]] = None,
    on_error: Optional[Callable[[str], None]] = None,
) -> List[str]:
    """Open a native Tkinter open dialog and pass selected local paths to *on_selected*."""
    from tkinter import filedialog

    active_parent = _resolve_tk_parent(parent_window)
    start_dir = _ensure_tk_initialdir(initial_dir)
    kwargs: Dict[str, Any] = {
        "title": title,
        "initialdir": str(start_dir),
        "filetypes": format_tk_filetypes(filters),
    }
    if active_parent is not None:
        kwargs["parent"] = active_parent

    try:
        fn = filedialog.askopenfilenames if multiple else filedialog.askopenfilename
        try:
            raw_sel = fn(**kwargs)
        except Exception:
            fallback_kw: Dict[str, Any] = {"title": title}
            if active_parent is not None:
                fallback_kw["parent"] = active_parent
            raw_sel = fn(**fallback_kw)
        raw_paths = _split_tk_paths(raw_sel, multiple=multiple, active_parent=active_parent)
        clean = [p for p in raw_paths if p and os.path.isfile(p)]
        if clean and on_selected is not None:
            on_selected(clean)
        return clean
    except Exception as exc:
        _surface_tk_io_error(
            "Import Error",
            f"{title} failed: {exc}",
            parent=active_parent,
            on_error=on_error,
            show_dialog=(on_error is None or hasattr(active_parent, "winfo_exists")),
        )
        return []


def open_tk_export_dialog(
    parent_window: Any = None,
    *,
    src_path: str,
    title: str = "Export File",
    suggested_name: Optional[str] = None,
    initial_dir: Optional[Any] = None,
    clean_nbsc_name: bool = True,
    filters: Optional[Sequence[Tuple[str, Sequence[str]]]] = None,
    on_exported: Optional[Callable[[str], None]] = None,
    on_error: Optional[Callable[[str], None]] = None,
) -> Optional[str]:
    """Open a native Tkinter save dialog and export *src_path* to the chosen path."""
    active_parent = _resolve_tk_parent(parent_window)
    if not src_path or not os.path.isfile(src_path):
        _surface_tk_io_error(
            "Export Error",
            f"Source file not found: {src_path}",
            parent=active_parent,
            on_error=on_error,
        )
        return None

    from tkinter import filedialog

    target_name = suggested_name or (
        build_clean_export_filename(src_path) if clean_nbsc_name else os.path.basename(src_path)
    )
    start_dir = _ensure_tk_initialdir(initial_dir, fallback_dir=default_external_export_dir())
    kwargs: Dict[str, Any] = {
        "title": title,
        "initialfile": str(target_name),
        "initialdir": str(start_dir),
        "filetypes": format_tk_filetypes(filters),
    }
    if active_parent is not None:
        kwargs["parent"] = active_parent

    try:
        try:
            dest = str(filedialog.asksaveasfilename(**kwargs) or "").strip()
        except Exception:
            fallback_kw: Dict[str, Any] = {"title": title, "initialfile": str(target_name)}
            if active_parent is not None:
                fallback_kw["parent"] = active_parent
            dest = str(filedialog.asksaveasfilename(**fallback_kw) or "").strip()
        if not dest:
            return None
        written = export_file_to_destination(
            src_path,
            dest,
            clean_nbsc_name=False,
            overwrite=True,
        )
        if on_exported is not None:
            on_exported(written)
        return written
    except Exception as exc:
        _surface_tk_io_error(
            "Export Error",
            f"{title} failed: {exc}",
            parent=active_parent,
            on_error=on_error,
            show_dialog=(on_error is None or hasattr(active_parent, "winfo_exists")),
        )
        return None


def open_tk_directory_dialog(
    parent_window: Any = None,
    *,
    title: str = "Select Folder",
    initial_dir: Optional[Any] = None,
    on_selected: Optional[Callable[[str], None]] = None,
    on_error: Optional[Callable[[str], None]] = None,
) -> str:
    """Open a native Tkinter folder picker with parent binding and ensured initialdir."""
    from tkinter import filedialog

    active_parent = _resolve_tk_parent(parent_window)
    start_dir = _ensure_tk_initialdir(initial_dir)
    kwargs: Dict[str, Any] = {
        "title": title,
        "initialdir": str(start_dir),
    }
    if active_parent is not None:
        kwargs["parent"] = active_parent

    try:
        picked = str(filedialog.askdirectory(**kwargs) or "").strip()
        if picked:
            abs_dir = str(os.path.abspath(picked))
            if on_selected is not None:
                on_selected(abs_dir)
            return abs_dir
        return ""
    except Exception as exc:
        _surface_tk_io_error(
            "Folder Picker Error",
            f"{title} failed: {exc}",
            parent=active_parent,
            on_error=on_error,
            show_dialog=(on_error is None),
        )
        return ""


def run_tk_packet_import_flow(
    parent_window: Any = None,
    *,
    title: str = "Import Files",
    dest_dir: Optional[str] = None,
    convert_root: Optional[str] = None,
    allowed_subdirs: Optional[Sequence[str]] = None,
    fallback_subdir: str = "",
    routed_exts: Optional[Dict[Sequence[str], str]] = None,
    initial_dir: Optional[Any] = None,
    filters: Optional[Sequence[Tuple[str, Sequence[str]]]] = None,
    multiple: bool = True,
    on_done: Optional[Callable[[List[str], List[Tuple[str, str]]], None]] = None,
    on_error: Optional[Callable[[str], None]] = None,
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Open a Tkinter import dialog, copy chosen files into a workspace, and notify *on_done*."""
    active_parent = _resolve_tk_parent(parent_window)
    start_dir = _ensure_tk_initialdir(initial_dir, fallback_dir=dest_dir or convert_root)
    result: Dict[str, Any] = {"copied": [], "errors": []}

    def _after_pick(paths: List[str]) -> None:
        copied_all: List[str] = []
        errors_all: List[Tuple[str, str]] = []
        try:
            if routed_exts:
                buckets: Dict[str, List[str]] = {}
                for p in paths:
                    low = p.lower()
                    tgt = dest_dir or ""
                    for exts, alt_dir in routed_exts.items():
                        if any(low.endswith(ext.lower()) for ext in exts):
                            tgt = alt_dir
                            break
                    if tgt:
                        buckets.setdefault(tgt, []).append(p)
                    else:
                        errors_all.append((p, "No destination directory configured"))
                for tgt_dir, b_paths in buckets.items():
                    c_part, e_part = import_files_to_workspace(b_paths, tgt_dir)
                    copied_all.extend(c_part)
                    errors_all.extend(e_part)
            elif dest_dir:
                copied_all, errors_all = import_files_to_workspace(paths, dest_dir)
            elif convert_root:
                copied_all, errors_all = import_media_smart(
                    paths,
                    convert_root,
                    allowed_subdirs=allowed_subdirs,
                    fallback_subdir=fallback_subdir,
                )
            else:
                errors_all = [(p, "No destination directory configured") for p in paths]

            result["copied"] = copied_all
            result["errors"] = errors_all
            if on_done is not None:
                on_done(copied_all, errors_all)
        except Exception as exc:
            msg = f"{title} failed: {exc}"
            errors_all.append((title, str(exc)))
            result["errors"] = errors_all
            _surface_tk_io_error(
                "Import Error",
                msg,
                parent=active_parent,
                on_error=on_error,
                show_dialog=True,
            )

    open_tk_import_dialog(
        active_parent,
        title=title,
        initial_dir=start_dir,
        multiple=multiple,
        filters=filters,
        on_selected=_after_pick,
        on_error=on_error,
    )
    return list(result["copied"]), list(result["errors"])
