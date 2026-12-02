"""Pure-stdlib import/export file utilities shared across all Reely packets.

Zero numpy/scipy/GTK/Data_Archival imports so single-packet Reely-Lite builds remain
100% self-sufficient for importing source media and exporting clean deliverables.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import List, Optional, Sequence, Tuple, Union

VAULT_MARKER = ".wav.NBSC_plus"
_VAULT_MARKER_LOWER = VAULT_MARKER.lower()
_FPS_DEC_SUFFIX_RE = re.compile(r"^\d+fps$", re.IGNORECASE)

_VIDEO_EXTS = frozenset({
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v",
    ".flv", ".wmv", ".mpg", ".mpeg", ".ts", ".3gp",
})
_IMAGE_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif", ".tif", ".tiff",
})
_MUSIC_EXTS = frozenset({
    ".mid", ".midi", ".sid", ".mp3", ".flac", ".ogg", ".opus", ".m4a", ".aac",
})
_TEXT_DATA_EXTS = frozenset({
    ".txt", ".md", ".csv", ".json", ".log", ".xml", ".yaml", ".yml",
})


def default_external_export_dir() -> str:
    """Return the default external export destination (`~/Downloads`)."""
    return os.path.expanduser("~/Downloads")


def is_nbsc_vault_filename(path_or_name: str) -> bool:
    """Return True if *path_or_name* carries a `.wav.NBSC_plus` vault suffix."""
    bn = os.path.basename(str(path_or_name or ""))
    low = bn.lower()
    idx = low.find(_VAULT_MARKER_LOWER)
    if idx < 0:
        return False
    tail = low[idx + len(_VAULT_MARKER_LOWER) :]
    return tail == "" or tail.startswith(".")


def strip_vault_suffix(path_or_name: str) -> str:
    """Strip `.wav.NBSC_plus.*` or a single extension cleanly into a base stem."""
    bn = os.path.basename(str(path_or_name or ""))
    if not bn:
        return ""
    if is_nbsc_vault_filename(bn):
        idx = bn.lower().find(_VAULT_MARKER_LOWER)
        return bn[:idx] or "nbsc_clip"
    clean = bn[:-1] if bn.lower().endswith(".wav.") else bn
    root, ext = os.path.splitext(clean)
    if ext and re.match(r"^\.\d+fps(?:_|$)", ext, re.IGNORECASE):
        return clean
    return root


def _split_vault_tokens(raw_tail: str) -> List[str]:
    """Split vault metadata tags on `.` without splitting fractional FPS like `3.64fps`."""
    parts = [t for t in raw_tail.lstrip(".").split(".") if t]
    tokens: List[str] = []
    i = 0
    while i < len(parts):
        part = parts[i]
        if part.isdigit() and i + 1 < len(parts) and _FPS_DEC_SUFFIX_RE.match(parts[i + 1]):
            tokens.append(f"{part}.{parts[i + 1]}")
            i += 2
        else:
            tokens.append(part)
            i += 1
    return tokens


def build_clean_export_filename(path_or_name: str) -> str:
    """Convert internal vault/trailing-dot filenames into standard shareable filenames.

    Examples:
      - `clip.wav.NBSC_plus.t4.3.64fps.stereo.vbi` -> `clip_[NBSC+_t4_3.64fps_stereo_vbi].wav`
      - `clip.wav.` -> `clip.wav`
      - `track.sid` -> `track.sid`
    """
    bn = os.path.basename(str(path_or_name or ""))
    if not bn:
        return "reely_export"
    if is_nbsc_vault_filename(bn):
        low = bn.lower()
        idx = low.find(_VAULT_MARKER_LOWER)
        base = bn[:idx] or "nbsc_clip"
        tail = bn[idx + len(VAULT_MARKER) :].lstrip(".")
        tokens = _split_vault_tokens(tail)
        if tokens:
            return f"{base}_[NBSC+_{'_'.join(tokens)}].wav"
        return f"{base}_[NBSC+].wav"
    if bn.lower().endswith(".wav."):
        return bn[:-1]
    return bn


def _unique_dest_path(dest_dir: str, filename: str, *, overwrite: bool = False) -> str:
    """Compute a non-colliding destination path inside *dest_dir*."""
    cand = os.path.join(dest_dir, filename)
    if overwrite or not os.path.exists(cand):
        return cand

    idx = 1
    if is_nbsc_vault_filename(filename):
        low = filename.lower()
        pos = low.find(_VAULT_MARKER_LOWER)
        base, rest = filename[:pos], filename[pos:]
        while True:
            alt = os.path.join(dest_dir, f"{base}_{idx}{rest}")
            if not os.path.exists(alt):
                return alt
            idx += 1

    clean_name = filename[:-1] if filename.lower().endswith(".wav.") else filename
    stem, ext = os.path.splitext(clean_name)
    while True:
        alt = os.path.join(dest_dir, f"{stem}_{idx}{ext}")
        if not os.path.exists(alt):
            return alt
        idx += 1


def import_files_to_workspace(
    src_paths: Sequence[str],
    dest_dir: str,
    *,
    overwrite: bool = False,
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Copy user-selected files into *dest_dir* safely without overwriting by default.

    Returns ``(copied_paths, errors)`` where *errors* is ``[(src_path, reason), ...]``.
    """
    os.makedirs(dest_dir, exist_ok=True)
    copied: List[str] = []
    errors: List[Tuple[str, str]] = []

    for raw_src in src_paths or ():
        src = str(raw_src or "").strip()
        if not src or not os.path.isfile(src):
            errors.append((src or "<empty>", "Source file not found"))
            continue

        bn = os.path.basename(src)
        direct = os.path.join(dest_dir, bn)
        if os.path.exists(direct) and os.path.abspath(src) == os.path.abspath(direct):
            copied.append(direct)
            continue

        dst = _unique_dest_path(dest_dir, bn, overwrite=overwrite)
        try:
            shutil.copy2(src, dst)
            copied.append(dst)
        except OSError as exc:
            errors.append((src, str(exc)))

    return copied, errors


def resolve_import_subdir_for_file(
    path_or_name: str,
    allowed_categories: Optional[Sequence[str]] = None,
) -> str:
    """Return the designated `Convert/` subfolder for *path_or_name* (or `""` for root)."""
    bn = os.path.basename(str(path_or_name or ""))
    allowed = list(allowed_categories) if allowed_categories is not None else [
        "Video", "Images", "Music", "Loop_folder",
    ]

    if is_nbsc_vault_filename(bn):
        if "Loop_folder" in allowed:
            return "Loop_folder"
        return allowed[0] if allowed else ""

    norm_bn = bn[:-1] if bn.lower().endswith(".wav.") else bn
    _, ext = os.path.splitext(norm_bn)
    ext_l = ext.lower()

    if ext_l in _VIDEO_EXTS:
        if "Video" in allowed:
            return "Video"
        if "movies" in allowed:
            return "movies"
    if ext_l in _IMAGE_EXTS and "Images" in allowed:
        return "Images"
    if ext_l in _MUSIC_EXTS and "Music" in allowed:
        return "Music"
    if ext_l == ".wav":
        if "Loop_folder" in allowed and "Music" not in allowed:
            return "Loop_folder"
        if "Music" in allowed and "Loop_folder" not in allowed:
            return "Music"
        if "_nbsc" in norm_bn.lower() and "Loop_folder" in allowed:
            return "Loop_folder"
        if "Music" in allowed:
            return "Music"
        if "Loop_folder" in allowed:
            return "Loop_folder"
    if ext_l in _TEXT_DATA_EXTS and allowed == ["Loop_folder"]:
        return "Loop_folder"
    return ""


def import_media_smart(
    src_paths: Sequence[str],
    convert_root: str,
    *,
    allowed_subdirs: Optional[Sequence[str]] = None,
    fallback_subdir: str = "",
    overwrite: bool = False,
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Route each selected file into the matching subfolder under *convert_root*."""
    copied_all: List[str] = []
    errors_all: List[Tuple[str, str]] = []
    for raw_src in src_paths or ():
        src = str(raw_src or "").strip()
        if not src:
            continue
        sub = resolve_import_subdir_for_file(src, allowed_subdirs) or fallback_subdir
        target_dir = os.path.join(convert_root, sub) if sub else convert_root
        copied, errs = import_files_to_workspace([src], target_dir, overwrite=overwrite)
        copied_all.extend(copied)
        errors_all.extend(errs)
    return copied_all, errors_all


def export_file_to_destination(
    src_path: str,
    dest_path_or_dir: str,
    *,
    clean_nbsc_name: bool = True,
    overwrite: bool = False,
) -> str:
    """Export *src_path* to either a destination directory or explicit output file path."""
    if not src_path or not os.path.isfile(src_path):
        raise FileNotFoundError(f"Source file not found: {src_path}")

    dest_raw = os.path.expanduser(str(dest_path_or_dir or "").strip())
    if not dest_raw:
        dest_raw = default_external_export_dir()

    looks_like_dir = (
        os.path.isdir(dest_raw)
        or dest_raw.endswith(("/", "\\"))
        or os.path.normpath(dest_raw) == os.path.normpath(default_external_export_dir())
        or (not os.path.exists(dest_raw) and os.path.splitext(os.path.basename(dest_raw))[1] == "")
    )
    if looks_like_dir:
        os.makedirs(dest_raw, exist_ok=True)
        fname = build_clean_export_filename(src_path) if clean_nbsc_name else os.path.basename(src_path)
        dst = _unique_dest_path(dest_raw, fname, overwrite=overwrite)
    else:
        parent = os.path.dirname(os.path.abspath(dest_raw))
        if parent:
            os.makedirs(parent, exist_ok=True)
        dst = dest_raw

    if os.path.exists(dst) and os.path.abspath(src_path) == os.path.abspath(dst):
        return dst
    shutil.copy2(src_path, dst)
    return dst


def find_latest_file_in_dirs(
    dirs: Sequence[str],
    suffixes: Optional[Sequence[str]] = None,
    *,
    contains_any: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """Return the newest matching file across *dirs*, or ``None`` if none exist."""
    sfx_low = [s.lower() for s in suffixes] if suffixes else []
    needles = [n.lower() for n in contains_any] if contains_any else []
    best_path: Optional[str] = None
    best_mtime = -1.0

    for d in dirs or ():
        if not d or not os.path.isdir(d):
            continue
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for fn in entries:
            if fn.startswith("."):
                continue
            full = os.path.join(d, fn)
            if not os.path.isfile(full):
                continue
            low = fn.lower()
            if sfx_low:
                matched = any(low.endswith(s) for s in sfx_low)
                if not matched and ".wav" in sfx_low:
                    matched = is_nbsc_vault_filename(fn) or low.endswith(".wav.")
                if not matched:
                    continue
            if needles and not any(n in low for n in needles):
                continue
            try:
                mt = os.path.getmtime(full)
            except OSError:
                continue
            if mt > best_mtime:
                best_mtime = mt
                best_path = full

    return best_path


def open_in_file_manager(
    path: Union[str, os.PathLike[str]],
    *,
    platform_name: Optional[str] = None,
    create_dir: bool = True,
) -> Tuple[bool, str]:
    """Open a local folder or file in the host OS file manager cross-platform."""
    raw = (os.fspath(path) if isinstance(path, os.PathLike) else str(path or "")).strip()
    if not raw:
        return False, "No path specified."
    target = str(os.path.abspath(os.path.expanduser(raw)))
    if create_dir and not os.path.exists(target) and not os.path.splitext(target)[1]:
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as exc:
            return False, str(exc)
    if not os.path.exists(target):
        return False, f"Path not found: {target}"

    plat = (platform_name or sys.platform).lower()
    try:
        if plat == "win32" or plat.startswith("win"):
            startfile = getattr(os, "startfile", None)
            if callable(startfile):
                startfile(str(target))
                return True, target
            if shutil.which("explorer"):
                subprocess.Popen(["explorer", str(target)])
                return True, target
            webbrowser.open(Path(target).as_uri())
            return True, target
        if plat == "darwin":
            subprocess.Popen(["open", str(target)])
            return True, target
        try:
            subprocess.Popen(["xdg-open", str(target)])
            return True, target
        except FileNotFoundError:
            webbrowser.open(Path(target).as_uri())
            return True, target
    except Exception as exc:
        return False, str(exc)


open_path_in_os = open_in_file_manager
