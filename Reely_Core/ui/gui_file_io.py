"""Lazy GTK 4.0 file picker and import/export flow helpers for Reely packets.

Pure stdlib at import time: PyGObject/GTK 4 is imported strictly inside callables so
CLI, headless tests, and pure-stdlib startup checks never incur GTK initialization.
"""

from __future__ import annotations

import os
from typing import Any, Callable, List, Optional, Sequence, Tuple

from Reely_Core.core.file_io import (
    build_clean_export_filename,
    default_external_export_dir,
    export_file_to_destination,
    import_files_to_workspace,
    import_media_smart,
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
