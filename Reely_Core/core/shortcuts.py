"""Pure-stdlib cross-OS desktop shortcut & folder icon helpers for Reely."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

from Reely_Core.core.paths import PROJECT_ROOT


CommandRunner = Callable[[List[str]], Tuple[int, str, str]]


def _default_cmd_runner(cmd: List[str], *, timeout: float = 8.0) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def resolve_launch_script_path(root_dir: Optional[str] = None) -> str:
    """Return the canonical path to `launch.py` inside `root_dir`."""
    root = os.path.abspath(root_dir or PROJECT_ROOT)
    return os.path.abspath(os.path.join(root, "launch.py"))


def resolve_shortcut_icon_path(
    root_dir: Optional[str] = None,
    *,
    platform_name: Optional[str] = None,
) -> str:
    """Resolve Reely's existing icon asset path for desktop shortcuts."""
    root = os.path.abspath(root_dir or PROJECT_ROOT)
    plat = (platform_name or sys.platform).lower()
    assets_dir = os.path.join(root, "Assets_n_Data", "assets")
    candidates: Tuple[str, ...] = (
        ("reely_logo.ico", "reely_logo.png", "system_icon.png", "Cass_spool_selector.png")
        if plat.startswith("win")
        else ("reely_logo.png", "system_icon.png", "Cass_spool_selector.png")
    )
    for fname in candidates:
        cand = os.path.join(assets_dir, fname)
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return os.path.abspath(os.path.join(assets_dir, "reely_logo.png"))


def resolve_desktop_dir(
    *,
    home_dir: Optional[str] = None,
    desktop_dir: Optional[str] = None,
    platform_name: Optional[str] = None,
) -> str:
    """Resolve the user's Desktop directory (isolatable via `home_dir`/`desktop_dir`)."""
    if desktop_dir:
        return os.path.abspath(desktop_dir)
    home = os.path.abspath(home_dir) if home_dir else os.path.expanduser("~")
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("linux") and home_dir is None:
        env_desk = os.environ.get("XDG_DESKTOP_DIR", "").strip()
        if env_desk:
            return os.path.abspath(os.path.expanduser(env_desk))
        user_dirs = os.path.join(home, ".config", "user-dirs.dirs")
        if os.path.isfile(user_dirs):
            try:
                with open(user_dirs, "r", encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        line = raw_line.strip()
                        if line.startswith("XDG_DESKTOP_DIR="):
                            val = line.split("=", 1)[1].strip().strip('"').strip("'")
                            val = val.replace("$HOME", home)
                            if val:
                                return os.path.abspath(val)
            except OSError:
                pass
    return os.path.abspath(os.path.join(home, "Desktop"))


def resolve_applications_dir(
    *,
    home_dir: Optional[str] = None,
    applications_dir: Optional[str] = None,
) -> str:
    """Resolve `~/.local/share/applications` (or isolated override)."""
    if applications_dir:
        return os.path.abspath(applications_dir)
    home = os.path.abspath(home_dir) if home_dir else os.path.expanduser("~")
    return os.path.abspath(os.path.join(home, ".local", "share", "applications"))


def resolve_windows_pythonw(python_exe: Optional[str] = None) -> str:
    """Prefer console-less `pythonw.exe` sibling for Windows `.lnk` shortcuts."""
    raw = str(python_exe or sys.executable or "pythonw.exe").strip()
    if not raw:
        return "pythonw.exe"
    dirname, base = os.path.split(raw)
    low = base.lower()
    if low == "pythonw.exe":
        return raw
    if low.startswith("python") and low.endswith(".exe"):
        cand_name = "pythonw.exe"
        cand = os.path.join(dirname, cand_name) if dirname else cand_name
        if os.path.isfile(cand) or not os.path.isfile(raw):
            return cand
        return cand
    return os.path.join(dirname, "pythonw.exe") if dirname else "pythonw.exe"


def _desktop_entry_matches_launch(desktop_file: str, launch_py: str) -> bool:
    """Return True if a `.desktop` file's `Exec=` line invokes `launch_py`."""
    if not os.path.isfile(desktop_file):
        return False
    target_norm = os.path.normpath(os.path.abspath(launch_py))
    try:
        with open(desktop_file, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line.startswith("Exec="):
                    continue
                exec_val = line.split("=", 1)[1].strip()
                try:
                    tokens = shlex.split(exec_val)
                except ValueError:
                    tokens = exec_val.split()
                for tok in tokens:
                    if os.path.normpath(os.path.abspath(tok)) == target_norm:
                        return True
                    if os.path.normpath(tok) == target_norm:
                        return True
                return target_norm in exec_val
    except OSError:
        return False
    return False


def _windows_lnk_matches_launch(
    lnk_path: str,
    launch_py: str,
    *,
    command_runner: Optional[CommandRunner] = None,
) -> bool:
    """Inspect a Windows `.lnk` file to confirm it points at `launch_py`."""
    if not os.path.isfile(lnk_path):
        return False
    norm_target = os.path.normcase(os.path.normpath(os.path.abspath(launch_py)))

    if command_runner is not None or (sys.platform == "win32" and shutil.which("powershell")):
        esc_lnk = lnk_path.replace("'", "''")
        ps_cmd = (
            "$ws = New-Object -ComObject WScript.Shell; "
            f"$sc = $ws.CreateShortcut('{esc_lnk}'); "
            "Write-Output ($sc.TargetPath + '|' + $sc.Arguments)"
        )
        runner = command_runner or _default_cmd_runner
        rc, out, _err = runner(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd]
        )
        if rc == 0 and out:
            low_out = os.path.normcase(out)
            if norm_target in low_out or "launch.py" in low_out and os.path.normcase(os.path.dirname(norm_target)) in low_out:
                return True

    # Byte fallback for offline inspection without PowerShell
    try:
        with open(lnk_path, "rb") as fh:
            raw = fh.read()
        for enc in ("utf-16-le", "latin-1"):
            decoded = os.path.normcase(raw.decode(enc, errors="ignore"))
            if norm_target in decoded:
                return True
    except OSError:
        pass
    return False


def shortcut_exists(
    root_dir: Optional[str] = None,
    *,
    home_dir: Optional[str] = None,
    desktop_dir: Optional[str] = None,
    applications_dir: Optional[str] = None,
    platform_name: Optional[str] = None,
    command_runner: Optional[CommandRunner] = None,
) -> bool:
    """Verify whether Reely's desktop/app shortcut exists and points to current `launch.py`."""
    root = os.path.abspath(root_dir or PROJECT_ROOT)
    launch_py = resolve_launch_script_path(root)
    plat = (platform_name or sys.platform).lower()
    desk_dir = resolve_desktop_dir(home_dir=home_dir, desktop_dir=desktop_dir, platform_name=plat)

    if plat.startswith("win"):
        lnk_path = os.path.join(desk_dir, "Reely.lnk")
        return _windows_lnk_matches_launch(lnk_path, launch_py, command_runner=command_runner)

    desk_file = os.path.join(desk_dir, "Reely.desktop")
    if os.path.isdir(desk_dir):
        return _desktop_entry_matches_launch(desk_file, launch_py)
    apps_file = os.path.join(
        resolve_applications_dir(home_dir=home_dir, applications_dir=applications_dir),
        "reely.desktop",
    )
    return _desktop_entry_matches_launch(apps_file, launch_py)


def _format_linux_desktop_entry(root_dir: str, python_exe: str, launch_py: str, icon_path: str) -> str:
    q_py = shlex.quote(python_exe)
    q_launch = shlex.quote(launch_py)
    return "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            "Version=1.0",
            "Name=Reely",
            "GenericName=Analog Tape Data & Video Suite",
            "Comment=Encode and decode data, music, and NBSC+ video over analog cassettes",
            f"Exec=/usr/bin/env PYTHONDONTWRITEBYTECODE=1 {q_py} -B {q_launch}",
            f"Path={os.path.abspath(root_dir)}",
            f"Icon={icon_path}",
            "Terminal=false",
            "Categories=AudioVideo;Audio;Video;Utility;",
            "StartupNotify=true",
            "",
        ]
    )


def create_shortcut(
    root_dir: Optional[str] = None,
    *,
    home_dir: Optional[str] = None,
    desktop_dir: Optional[str] = None,
    applications_dir: Optional[str] = None,
    python_exe: Optional[str] = None,
    platform_name: Optional[str] = None,
    command_runner: Optional[CommandRunner] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Create or repair Reely's desktop shortcut (and Linux desktop application entry).

    - Linux: writes `~/Desktop/Reely.desktop` (executable `0755`) and
      `~/.local/share/applications/reely.desktop`.
    - Windows: writes `Desktop\\Reely.lnk` targeting `pythonw.exe -B launch.py`
      via pure-stdlib PowerShell `WScript.Shell`.
    """
    root = os.path.abspath(root_dir or PROJECT_ROOT)
    launch_py = resolve_launch_script_path(root)
    plat = (platform_name or sys.platform).lower()
    icon_path = resolve_shortcut_icon_path(root, platform_name=plat)
    desk_dir = resolve_desktop_dir(home_dir=home_dir, desktop_dir=desktop_dir, platform_name=plat)
    apps_dir = resolve_applications_dir(home_dir=home_dir, applications_dir=applications_dir)

    if not os.path.isfile(launch_py):
        return {
            "ok": False,
            "created": False,
            "already_exists": False,
            "repaired": False,
            "paths": [],
            "message": f"Cannot create shortcut: missing entrypoint '{launch_py}'.",
        }

    already = shortcut_exists(
        root,
        home_dir=home_dir,
        desktop_dir=desktop_dir,
        applications_dir=applications_dir,
        platform_name=plat,
        command_runner=command_runner,
    )
    if already and not force:
        existing_paths: List[str] = []
        if plat.startswith("win"):
            existing_paths.append(os.path.join(desk_dir, "Reely.lnk"))
        else:
            for p in (os.path.join(desk_dir, "Reely.desktop"), os.path.join(apps_dir, "reely.desktop")):
                if os.path.isfile(p):
                    existing_paths.append(p)
        return {
            "ok": True,
            "created": False,
            "already_exists": True,
            "repaired": False,
            "paths": existing_paths,
            "icon_path": icon_path,
            "launch_py": launch_py,
            "message": "Desktop shortcut already exists and points to current launch.py.",
        }

    if plat.startswith("win"):
        os.makedirs(desk_dir, exist_ok=True)
        lnk_path = os.path.join(desk_dir, "Reely.lnk")
        stale_existed = os.path.exists(lnk_path)
        pyw = resolve_windows_pythonw(python_exe)
        esc_lnk = lnk_path.replace("'", "''")
        esc_pyw = pyw.replace("'", "''")
        esc_root = root.replace("'", "''")
        esc_icon = icon_path.replace("'", "''")
        esc_args = f'-B "{launch_py}"'.replace("'", "''")
        ps_script = (
            "$ws = New-Object -ComObject WScript.Shell; "
            f"$sc = $ws.CreateShortcut('{esc_lnk}'); "
            f"$sc.TargetPath = '{esc_pyw}'; "
            f"$sc.Arguments = '{esc_args}'; "
            f"$sc.WorkingDirectory = '{esc_root}'; "
            f"$sc.IconLocation = '{esc_icon},0'; "
            "$sc.Description = 'Reely Analog Tape Suite'; "
            "$sc.Save()"
        )
        runner = command_runner or _default_cmd_runner
        rc, _out, err = runner(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script]
        )
        if rc != 0:
            return {
                "ok": False,
                "created": False,
                "already_exists": False,
                "repaired": False,
                "paths": [lnk_path],
                "icon_path": icon_path,
                "launch_py": launch_py,
                "message": f"Failed to create Windows shortcut: {err or 'PowerShell unavailable'}",
            }
        repaired = bool(stale_existed and not already)
        return {
            "ok": True,
            "created": True,
            "already_exists": False,
            "repaired": repaired,
            "paths": [lnk_path],
            "icon_path": icon_path,
            "launch_py": launch_py,
            "message": f"Windows desktop shortcut {'repaired' if repaired else 'created'} at {lnk_path}.",
        }

    # Linux / POSIX `.desktop` creation
    py_bin = str(python_exe or sys.executable or "python3")
    content = _format_linux_desktop_entry(root, py_bin, launch_py, icon_path)
    desk_file = os.path.join(desk_dir, "Reely.desktop")
    apps_file = os.path.join(apps_dir, "reely.desktop")
    stale_existed = os.path.exists(desk_file) or os.path.exists(apps_file)

    written: List[str] = []
    try:
        os.makedirs(desk_dir, exist_ok=True)
        with open(desk_file, "w", encoding="utf-8") as fh:
            fh.write(content)
        mode = os.stat(desk_file).st_mode
        os.chmod(desk_file, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH | stat.S_IRUSR | stat.S_IWUSR)
        written.append(desk_file)

        os.makedirs(apps_dir, exist_ok=True)
        with open(apps_file, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(apps_file, 0o644)
        written.append(apps_file)
    except OSError as exc:
        return {
            "ok": False,
            "created": False,
            "already_exists": False,
            "repaired": False,
            "paths": written,
            "icon_path": icon_path,
            "launch_py": launch_py,
            "message": f"Failed to write .desktop shortcut: {exc}",
        }

    # Mark trusted on GNOME/Nautilus best-effort without raising
    if command_runner is None and shutil.which("gio"):
        _default_cmd_runner(["gio", "set", desk_file, "metadata::trusted", "true"])

    repaired = bool(stale_existed and not already)
    action_word = "repaired" if repaired else "created"
    return {
        "ok": True,
        "created": True,
        "already_exists": False,
        "repaired": repaired,
        "paths": written,
        "icon_path": icon_path,
        "launch_py": launch_py,
        "message": f"Desktop shortcut {action_word} ({desk_file}).",
    }


def apply_folder_icon(
    folder_path: Optional[str] = None,
    icon_path: Optional[str] = None,
    *,
    root_dir: Optional[str] = None,
    platform_name: Optional[str] = None,
    command_runner: Optional[CommandRunner] = None,
) -> Dict[str, Any]:
    """Best-effort custom folder icon assignment (Linux `gio`, Windows `desktop.ini`)."""
    target_dir = os.path.abspath(folder_path or root_dir or PROJECT_ROOT)
    if not os.path.isdir(target_dir):
        return {"ok": False, "supported": False, "message": "Target directory does not exist."}

    use_root = root_dir or target_dir
    plat = (platform_name or sys.platform).lower()
    use_icon = os.path.abspath(icon_path) if icon_path else resolve_shortcut_icon_path(use_root, platform_name=plat)
    if not os.path.isfile(use_icon):
        return {"ok": False, "supported": False, "message": "Icon asset not found."}

    if plat.startswith("win"):
        ini_path = os.path.join(target_dir, "desktop.ini")
        try:
            with open(ini_path, "w", encoding="utf-8") as fh:
                fh.write("[.ShellClassInfo]\r\n")
                fh.write(f"IconResource={use_icon},0\r\n")
            runner = command_runner or _default_cmd_runner
            runner(["attrib", "+s", target_dir])
            runner(["attrib", "+h", "+s", ini_path])
            return {"ok": True, "supported": True, "path": ini_path, "message": "Applied Windows folder icon."}
        except Exception as exc:
            return {"ok": False, "supported": False, "message": str(exc)}

    if plat.startswith("linux"):
        if command_runner is None and not shutil.which("gio"):
            return {"ok": False, "supported": False, "message": "gio not available."}
        runner = command_runner or _default_cmd_runner
        uri = "file://" + use_icon
        rc, _out, err = runner(["gio", "set", target_dir, "metadata::custom-icon", uri])
        if rc == 0:
            return {"ok": True, "supported": True, "path": target_dir, "message": "Applied GNOME folder icon."}
        return {"ok": False, "supported": False, "message": err or "gio set failed."}

    return {"ok": False, "supported": False, "message": f"Unsupported platform: {plat}"}


__all__ = [
    "apply_folder_icon",
    "create_shortcut",
    "resolve_applications_dir",
    "resolve_desktop_dir",
    "resolve_launch_script_path",
    "resolve_shortcut_icon_path",
    "resolve_windows_pythonw",
    "shortcut_exists",
]
