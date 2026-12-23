#!/usr/bin/env python3
"""
Cross-OS Preflight Environment Auditor & Application Launcher (`launch.py`).

Pure-stdlib replacement for `launch.sh` supporting Linux and Windows:
  1. Detects an active or workspace virtual environment (`.venv` / `venv`) cleanly.
  2. Performs core binary, Python runtime/GUI toolkit, project file, asset icon,
     directory, and config JSON integrity checks without importing heavy libs.
  3. Enforces `PYTHONDONTWRITEBYTECODE=1` and `-B` to guarantee `PYCACHE_COUNT=0`.
  4. Forwards CLI arguments (such as `--cli` or subcommands) to `main.py`, or
     routes preflight failures directly into the Diagnostic Mode GUI.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple


ROOT_DIR: str = os.path.dirname(os.path.abspath(__file__))

CORE_REQUIRED_FILES: Tuple[str, ...] = (
    "main.py",
    "Reely_Core/__init__.py",
    "Reely_Core/core/__init__.py",
    "Reely_Core/core/paths.py",
    "Reely_Core/core/app.py",
    "Reely_Core/core/diagnostics.py",
    "Reely_Core/core/empirical_limits.py",
    "Reely_Core/core/file_io.py",
    "Reely_Core/core/packet_registry.py",
    "Reely_Core/core/shortcuts.py",
    "Reely_Core/core/video_crush.py",
    "Reely_Core/audio/__init__.py",
    "Reely_Core/audio/audio_hw.py",
    "Reely_Core/audio/deck_calibration.py",
    "Reely_Core/audio/voice.py",
    "Reely_Core/ui/__init__.py",
    "Reely_Core/ui/gui.py",
    "Reely_Core/ui/gui_dashboard.py",
    "Reely_Core/ui/gui_packets.py",
    "Reely_Core/ui/gui_file_io.py",
    "Reely_Core/ui/gui_nbsc_live.py",
    "Reely_Core/ui/gui_video_encoding.py",
    "Reely_Core/ui/gui_calibration.py",
    "Reely_Core/ui/gui_export_info.py",
)

CORE_WORKFLOW_DIRS: Tuple[str, ...] = (
    "Convert",
    "Convert/Loop_folder",
    "Export",
    "Export/Loop_folder",
    "Formatted",
    "Formatted/Loop_folder",
    "Reely_Core/User_data/Decks and affiliate",
    "Reely_Core/User_data/Settings and affiliate",
)

REQUIRED_ASSET_ICONS: Tuple[str, ...] = (
    "reely_logo.png",
    "Cass_spool_selector.png",
    "system_icon.png",
    "file_icon.png",
    "video_icon.png",
    "audio_icon.png",
    "settings_icon.png",
    "cassette_icon.png",
    "play_icon.png",
)

DEFAULT_GUI_SETTINGS: Dict[str, Any] = {
    "open_last_view_on_launch": False,
    "last_active_view": "",
    "force_automate": False,
    "enforce_gui": False,
    "simpler_gui": False,
    "auto_monochrome": False,
    "auto_strip_audio": False,
    "default_voice_intro": True,
    "show_pipeline": False,
    "override_empirical_limits": False,
    "suppress_packet_install_prompt": False,
    "shortcut_prompted": False,
}

CLI_SUBCOMMANDS = frozenset(
    {"encode", "decode", "play", "record", "crush", "text", "sandbox", "music", "nbsc", "test"}
)


def detect_venv_python(
    root_dir: str = ROOT_DIR,
    *,
    platform_name: Optional[str] = None,
) -> Optional[str]:
    """Detect a workspace or active virtual environment Python interpreter if present."""
    root = os.path.abspath(root_dir)
    parent = os.path.dirname(root)
    plat = (platform_name or sys.platform).lower()
    is_win = plat.startswith("win")

    def _py_in_venv(vdir: str) -> Optional[str]:
        if not vdir or not os.path.isdir(vdir):
            return None
        rels = (
            ("Scripts\\python.exe", "Scripts/python.exe")
            if is_win
            else ("bin/python3", "bin/python")
        )
        for rel in rels:
            cand = os.path.join(vdir, *rel.replace("\\", "/").split("/"))
            if os.path.isfile(cand):
                return os.path.abspath(cand)
        return None

    env_venv = os.environ.get("VIRTUAL_ENV", "").strip()
    if env_venv:
        found = _py_in_venv(env_venv)
        if found:
            return found

    for base in (root, parent):
        for name in (".venv", "venv"):
            found = _py_in_venv(os.path.join(base, name))
            if found:
                return found
    return None


def _resolve_venv_dir_from_python(py_exe: Optional[str]) -> Optional[str]:
    if not py_exe:
        return None
    bin_dir = os.path.dirname(os.path.abspath(py_exe))
    if os.path.basename(bin_dir).lower() in ("bin", "scripts"):
        venv_root = os.path.dirname(bin_dir)
        if os.path.isfile(os.path.join(venv_root, "pyvenv.cfg")):
            return venv_root
    return None


def _check_python_modules(python_exe: Optional[str] = None) -> List[str]:
    """Verify stdlib modules + tkinter/gi without eagerly importing heavy libraries."""
    issues: List[str] = []
    req_mods = ("zlib", "wave", "array", "hashlib", "struct", "json")
    cur_abs = os.path.abspath(sys.executable) if sys.executable else ""
    py_abs = os.path.abspath(python_exe) if python_exe else cur_abs

    if py_abs and cur_abs and os.path.normcase(py_abs) != os.path.normcase(cur_abs) and os.path.isfile(py_abs):
        probe_code = (
            "import importlib.util\n"
            "req = ('zlib', 'wave', 'array', 'hashlib', 'struct', 'json')\n"
            "missing = [m for m in req if importlib.util.find_spec(m) is None]\n"
            "has_gui = any(importlib.util.find_spec(g) is not None for g in ('tkinter', 'gi'))\n"
            "if missing: print('[FATAL] Missing Python standard modules: ' + ', '.join(missing))\n"
            "if not has_gui: print('[WARNING] No GUI toolkit module found (expected tkinter or PyGObject gi)')\n"
        )
        try:
            proc = subprocess.run(
                [py_abs, "-B", "-c", probe_code],
                capture_output=True,
                text=True,
                timeout=8.0,
            )
            for line in (proc.stdout or "").splitlines():
                clean = line.strip()
                if clean:
                    issues.append(clean)
            return issues
        except (OSError, subprocess.SubprocessError):
            pass

    missing = [m for m in req_mods if importlib.util.find_spec(m) is None]
    if missing:
        issues.append("[FATAL] Missing Python standard modules: " + ", ".join(missing))
    has_gui = any(importlib.util.find_spec(g) is not None for g in ("tkinter", "gi"))
    if not has_gui:
        issues.append("[WARNING] No GUI toolkit module found (expected tkinter or PyGObject gi)")
    return issues


def _has_python_module(mod_name: str, python_exe: Optional[str] = None) -> bool:
    """Check module availability in `python_exe` via pure-stdlib spec lookup."""
    cur_abs = os.path.abspath(sys.executable) if sys.executable else ""
    py_abs = os.path.abspath(python_exe) if python_exe else cur_abs
    if py_abs and cur_abs and os.path.normcase(py_abs) != os.path.normcase(cur_abs) and os.path.isfile(py_abs):
        try:
            proc = subprocess.run(
                [py_abs, "-B", "-c", f"import importlib.util,sys;sys.exit(0 if importlib.util.find_spec({mod_name!r}) else 1)"],
                capture_output=True,
                text=True,
                timeout=6.0,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            pass
    return importlib.util.find_spec(mod_name) is not None


def run_preflight_audit(
    root_dir: str = ROOT_DIR,
    *,
    simulate_issues: Sequence[str] = (),
    python_exe: Optional[str] = None,
    platform_name: Optional[str] = None,
) -> List[str]:
    """Run all cross-OS preflight binary, Python, file, asset, and config JSON audits."""
    root = os.path.abspath(root_dir)
    plat = (platform_name or sys.platform).lower()
    issues: List[str] = [str(item).strip() for item in simulate_issues if str(item).strip()]

    # 1. Core binaries
    for bin_name in ("ffmpeg", "ffprobe"):
        if not shutil.which(bin_name):
            issues.append(f"[FATAL] Missing core binary: '{bin_name}' (required for audio/video transcoding)")

    # Cross-platform audio backend check (`sounddevice`); Linux CLI tools only as fallback
    has_sounddevice = _has_python_module("sounddevice", python_exe)
    if not has_sounddevice:
        if plat.startswith("linux"):
            if not shutil.which("pactl"):
                issues.append("[WARNING] Missing 'sounddevice' and audio control binary: 'pactl' (install with: pip install sounddevice)")
            if not any(shutil.which(b) for b in ("pw-play", "paplay", "aplay")):
                issues.append("[WARNING] Missing 'sounddevice' and audio playback binary: expected 'pw-play', 'paplay', or 'aplay'")
            if not any(shutil.which(b) for b in ("pw-record", "parecord", "arecord")):
                issues.append("[WARNING] Missing 'sounddevice' and audio capture binary: expected 'pw-record', 'parecord', or 'arecord'")
        else:
            issues.append(
                "[WARNING] Missing Python audio backend: 'sounddevice' (install with: pip install sounddevice)"
            )

    # 2. Python runtime modules (pure-stdlib spec inspection)
    issues.extend(_check_python_modules(python_exe))

    # 3. Project modules & workflow folders
    for rel_py in CORE_REQUIRED_FILES:
        full_py = os.path.join(root, *rel_py.split("/"))
        if not os.path.isfile(full_py):
            issues.append(f"[FATAL] Missing core module: '{rel_py}'")

    for rel_dir in CORE_WORKFLOW_DIRS:
        full_dir = os.path.join(root, *rel_dir.split("/"))
        try:
            os.makedirs(full_dir, exist_ok=True)
        except OSError:
            issues.append(f"[WARNING] Could not create directory: '{rel_dir}/'")

    # 4. Assets check
    assets_path = os.path.join(root, "Assets_n_Data", "assets")
    if not os.path.isdir(assets_path):
        issues.append("[WARNING] Missing 'Assets_n_Data/assets/' directory")
    else:
        for icon in REQUIRED_ASSET_ICONS:
            if not os.path.isfile(os.path.join(assets_path, icon)):
                issues.append(f"[WARNING] Missing asset icon: 'Assets_n_Data/assets/{icon}'")

    # 5. Config integrity checks (auto-initialize gui_settings.json if missing)
    settings_dir = os.path.join(root, "Reely_Core", "User_data", "Settings and affiliate")
    decks_dir = os.path.join(root, "Reely_Core", "User_data", "Decks and affiliate")
    gui_cfg = os.path.join(settings_dir, "gui_settings.json")
    audio_cfg = os.path.join(settings_dir, "audio_config.json")
    pkt_cfg = os.path.join(settings_dir, "packet_config.json")
    decks_cfg = os.path.join(decks_dir, "decks.json")

    if not os.path.isfile(gui_cfg):
        try:
            os.makedirs(settings_dir, exist_ok=True)
            with open(gui_cfg, "w", encoding="utf-8") as fh:
                json.dump(DEFAULT_GUI_SETTINGS, fh, indent=2)
                fh.write("\n")
        except OSError:
            issues.append("[WARNING] Could not create 'Reely_Core/User_data/Settings and affiliate/gui_settings.json'")

    for label, cfg_path in (
        ("Reely_Core/User_data/Settings and affiliate/gui_settings.json", gui_cfg),
        ("Reely_Core/User_data/Settings and affiliate/audio_config.json", audio_cfg),
        ("Reely_Core/User_data/Settings and affiliate/packet_config.json", pkt_cfg),
        ("Reely_Core/User_data/Decks and affiliate/decks.json", decks_cfg),
    ):
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as fh:
                    json.load(fh)
            except Exception:
                issues.append(f"[WARNING] Corrupted configuration file: '{label}'")

    return issues


def parse_launch_args(argv: Optional[Sequence[str]] = None) -> Tuple[List[str], List[str], bool]:
    """Parse launcher flags (`--simulate-issue`, `--dry-run`) while preserving args for `main.py`."""
    raw = list(sys.argv[1:] if argv is None else argv)
    sim_issues: List[str] = []
    pass_args: List[str] = []
    dry_run = False

    i = 0
    while i < len(raw):
        arg = str(raw[i])
        if arg == "--simulate-issue":
            if i + 1 < len(raw) and not str(raw[i + 1]).startswith("--"):
                sim_issues.append(str(raw[i + 1]))
                i += 2
            else:
                sim_issues.append("[FATAL] Simulated preflight failure from command line.")
                i += 1
        elif arg == "--dry-run":
            dry_run = True
            pass_args.append(arg)
            i += 1
        else:
            pass_args.append(arg)
            i += 1
    return sim_issues, pass_args, dry_run


def detect_rust_frontend_binary(
    root_dir: str = ROOT_DIR,
    *,
    platform_name: Optional[str] = None,
) -> Optional[str]:
    """Detect the compiled Rust/Slint splash or main binary inside `Reely/frontend/`."""
    root = os.path.abspath(root_dir)
    is_win = (
        (platform_name.lower().startswith("win"))
        if platform_name is not None
        else (os.name == "nt")
    )
    exe_suffix = ".exe" if is_win else ""
    for rel in (
        ("frontend", "target", "release", f"reely-splash{exe_suffix}"),
        ("frontend", "target", "release", f"reely{exe_suffix}"),
    ):
        cand = os.path.join(root, *rel)
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def _resolve_ipc_worker_python(python_exe: str, *, platform_name: Optional[str] = None) -> str:
    """Resolve a console-capable Python interpreter for Rust -> Python NDJSON pipes."""
    raw = str(python_exe or "").strip()
    if not raw:
        return raw
    dirname, base = os.path.split(raw)
    low = base.lower()
    plat = (platform_name or sys.platform).lower()
    if low == "pythonw.exe":
        if dirname:
            sibling = os.path.join(dirname, "python.exe")
            if os.path.isfile(sibling):
                return os.path.abspath(sibling)
            sibling_plain = os.path.join(dirname, "python")
            if os.path.isfile(sibling_plain):
                return os.path.abspath(sibling_plain)
            return sibling if plat.startswith("win") else raw
        if plat.startswith("win"):
            return shutil.which("python.exe") or shutil.which("python") or "python.exe"
    return raw


def _is_hard_launch_blocker(issue_line: str) -> bool:
    """Return True only for structural runtime/module defects blocking the Rust UI."""
    low = str(issue_line or "").strip().lower()
    return (
        "missing core module:" in low
        or "missing python standard modules:" in low
        or "simulated" in low
    )


def build_launch_command(
    pass_args: Sequence[str],
    *,
    root_dir: str = ROOT_DIR,
    issues: Sequence[str] = (),
    dry_run: bool = False,
    python_exe: Optional[str] = None,
    base_env: Optional[Dict[str, str]] = None,
    platform_name: Optional[str] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """Construct the subprocess command + environment (`PYTHONDONTWRITEBYTECODE=1`, `-B`) cleanly."""
    root = os.path.abspath(root_dir)
    main_py = os.path.join(root, "main.py")
    use_py = os.path.abspath(python_exe or detect_venv_python(root, platform_name=platform_name) or sys.executable)
    plat = (platform_name or sys.platform).lower()

    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.setdefault("REELY_ROOT_DIR", root)
    env.setdefault("REELY_ROOT", root)
    worker_py = _resolve_ipc_worker_python(use_py, platform_name=plat)
    if worker_py:
        env.setdefault("REELY_PYTHON", worker_py)

    venv_dir = _resolve_venv_dir_from_python(use_py)
    if venv_dir:
        env["VIRTUAL_ENV"] = venv_dir
        bin_dir = os.path.dirname(use_py)
        cur_path = env.get("PATH", "")
        if bin_dir and bin_dir not in cur_path.split(os.pathsep):
            env["PATH"] = f"{bin_dir}{os.pathsep}{cur_path}" if cur_path else bin_dir

    args_list = [str(a) for a in pass_args]
    has_cli_flag = "--cli" in args_list
    has_subcmd = any((not a.startswith("-")) and (a in CLI_SUBCOMMANDS) for a in args_list)
    has_help = any(a in ("-h", "--help") for a in args_list)
    use_legacy_gui = "--legacy-gui" in args_list
    rust_bin = detect_rust_frontend_binary(root, platform_name=plat)
    hard_blockers = [item for item in issues if _is_hard_launch_blocker(item)]
    needs_diag = bool(hard_blockers) or (bool(issues) and (not rust_bin or use_legacy_gui))

    if has_cli_flag or has_subcmd or has_help:
        cmd = [use_py, "-B", main_py, *args_list]
    elif needs_diag:
        report = "\n".join(str(x) for x in issues)
        rest_args = [a for a in args_list if a not in ("--gui", "--legacy-gui")]
        cmd = [use_py, "-B", main_py, "--gui", "--preflight-issue", report, *rest_args]
    elif not use_legacy_gui and not dry_run and "--dry-run" not in args_list and rust_bin:
        fwd_args = [a for a in args_list if a != "--gui"]
        cmd = [rust_bin, *fwd_args]
    elif "--gui" in args_list:
        rest_args = [a for a in args_list if a != "--legacy-gui"]
        cmd = [use_py, "-B", main_py, *rest_args]
    else:
        rest_args = [a for a in args_list if a != "--legacy-gui"]
        cmd = [use_py, "-B", main_py, "--gui", *rest_args]

    return cmd, env


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    root_dir: Optional[str] = None,
    execute: bool = True,
) -> int:
    """Run cross-OS preflight checks and launch `main.py` with clean arg/env forwarding."""
    root = os.path.abspath(root_dir or os.environ.get("REELY_ROOT_DIR") or ROOT_DIR)
    sim_issues, pass_args, dry_run = parse_launch_args(argv)
    py_exe = detect_venv_python(root) or sys.executable
    issues = run_preflight_audit(root, simulate_issues=sim_issues, python_exe=py_exe)
    cmd, env = build_launch_command(
        pass_args,
        root_dir=root,
        issues=issues,
        dry_run=dry_run,
        python_exe=py_exe,
    )

    if issues:
        rust_bin = detect_rust_frontend_binary(root)
        hard_blockers = [item for item in issues if _is_hard_launch_blocker(item)]
        use_legacy_gui = "--legacy-gui" in pass_args
        if "--cli" in pass_args:
            print(
                f"[Preflight Auditor] Warning: {len(issues)} issue(s) noted; proceeding via '--cli'.",
                file=sys.stderr,
            )
        elif rust_bin and not use_legacy_gui and not hard_blockers:
            print(
                f"[Preflight Auditor] Non-blocking environment notice(s) ({len(issues)}): launching Reely UI.",
                file=sys.stderr,
            )
            for item in issues:
                print(f"  - {item}", file=sys.stderr)
        else:
            print(f"[Preflight Auditor] Detected {len(issues)} issue(s). Launching GUI in Diagnostic Mode...")
    elif dry_run and pass_args == ["--dry-run"]:
        print("[Preflight Auditor] All core binaries, Python packages, assets, and configs verified OK.")

    if not execute:
        return 0
    proc = subprocess.run(cmd, cwd=root, env=env)
    return int(proc.returncode)


__all__ = [
    "CORE_REQUIRED_FILES",
    "CORE_WORKFLOW_DIRS",
    "DEFAULT_GUI_SETTINGS",
    "REQUIRED_ASSET_ICONS",
    "build_launch_command",
    "detect_rust_frontend_binary",
    "detect_venv_python",
    "main",
    "parse_launch_args",
    "run_preflight_audit",
]


if __name__ == "__main__":
    raise SystemExit(main())
