#!/usr/bin/env python3
"""
Standalone Cross-OS Pure-Stdlib Installer & Repair Tool for Reely.

Users can download just `install_reely.py` and run it with stock Python 3 on
Linux or Windows — zero `git` binary and zero third-party packages required:
  - Fresh install into `~/Reely` (or `--dir <path>`) via GitHub zipball.
  - Automatic Repair mode when an existing install is detected: restores core
    files, `launch.py`, and assets while strictly preserving `Reely_Core/User_data/`,
    `Convert/`, `Export/`, and `Formatted/`.
  - Writes `.reely_version` with the installed upstream commit SHA.
  - Applies custom folder icon via Reely's `apply_folder_icon()` helper.
  - Launches `launch.py` (`PYTHONDONTWRITEBYTECODE=1`, `-B`, `pythonw.exe` on
    Windows) straight to the Dashboard unless `--no-launch` is passed.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.error
import urllib.request
import zipfile


DEFAULT_REPO_URL: str = "https://github.com/cutypander/Reely"
DEFAULT_BRANCH: str = "main"
VERSION_FILE_NAME: str = ".reely_version"
_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_EXECUTABLES_POSIX: Tuple[str, ...] = ("launch.py", "launch.sh", "main.py", "install_reely.py")
PROTECTED_REPAIR_PREFIXES: Tuple[str, ...] = (
    "Reely_Core/User_data",
    "Convert",
    "Export",
    "Formatted",
    ".git",
    VERSION_FILE_NAME,
)
BASE_WORKFLOW_DIRS: Tuple[str, ...] = (
    "Convert",
    "Export",
    "Formatted",
    "Reely_Core/User_data/Settings and affiliate",
    "Reely_Core/User_data/Decks and affiliate",
)


def default_install_dir() -> Path:
    """Return the default installation path (`~/Reely`)."""
    return Path.home() / "Reely"


def parse_github_repo(repo_url: str = DEFAULT_REPO_URL) -> Tuple[str, str]:
    """Parse `(owner, repo)` from `owner/repo` or a GitHub HTTPS/SSH URL."""
    raw = str(repo_url or "").strip()
    if re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", raw):
        owner, repo = raw.split("/", 1)
        return owner, repo[:-4] if repo.endswith(".git") else repo
    m = re.match(
        r"^(?:https?://(?:www\.)?github\.com/|ssh://git@github\.com/|git@github\.com:)([^/\s]+)/([^/\s]+?)(?:\.git)?/?$",
        raw,
        flags=re.IGNORECASE,
    )
    if not m:
        raise ValueError(f"Unsupported GitHub repository specification: {repo_url!r}")
    return m.group(1).strip(), m.group(2).strip()


def is_existing_install(install_dir: Path) -> bool:
    """Return True when `install_dir` already contains a Reely installation."""
    return (
        (install_dir / "launch.py").is_file()
        or (install_dir / "Reely_Core").is_dir()
        or (install_dir / "main.py").is_file()
    )


def fetch_latest_commit_sha(
    owner: str,
    repo: str,
    branch: str = DEFAULT_BRANCH,
    *,
    timeout: float = 10.0,
    urlopen_fn: Optional[Callable[..., Any]] = None,
) -> Tuple[Optional[str], str]:
    """Fetch latest upstream commit SHA + summary line from GitHub's commits API."""
    api_url = f"https://api.github.com/repos/{owner}/{repo}/commits/{branch}"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Reely-Installer",
        },
    )
    opener = urlopen_fn or urllib.request.urlopen
    try:
        with opener(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        sha = str(payload.get("sha") or "").strip().lower() if isinstance(payload, dict) else ""
        if not _SHA_HEX_RE.match(sha):
            return None, ""
        c_obj = payload.get("commit") if isinstance(payload.get("commit"), dict) else {}
        c_msg = str(c_obj.get("message") or "").strip()
        first_line = c_msg.splitlines()[0].strip() if c_msg else ""
        return sha, first_line
    except Exception:
        return None, ""


def download_zipball(
    owner: str,
    repo: str,
    branch: str = DEFAULT_BRANCH,
    *,
    timeout: float = 30.0,
    urlopen_fn: Optional[Callable[..., Any]] = None,
) -> bytes:
    """Download the GitHub zipball archive for `owner/repo@branch` using pure stdlib."""
    zip_url = f"https://api.github.com/repos/{owner}/{repo}/zipball/{branch}"
    req = urllib.request.Request(
        zip_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Reely-Installer",
        },
    )
    opener = urlopen_fn or urllib.request.urlopen
    with opener(req, timeout=timeout) as resp:
        return bytes(resp.read())


def _is_protected_rel_path(rel_posix: str) -> bool:
    norm = rel_posix.strip("/")
    if not norm:
        return False
    for pref in PROTECTED_REPAIR_PREFIXES:
        if norm == pref or norm.startswith(pref + "/"):
            return True
    return False


def _is_safe_rel_parts(rel_posix: str) -> Optional[Tuple[str, ...]]:
    raw = str(rel_posix or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return None
    parts = [p for p in raw.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    return tuple(parts)


def extract_archive_safely(
    zip_bytes: bytes,
    install_dir: Path,
    *,
    repair: bool = False,
) -> Dict[str, Any]:
    """
    Safely extract a GitHub zipball into `install_dir` with zip-slip/symlink protection.

    In repair mode (`repair=True`), overwrites/restores all core modules, assets,
    and launchers while strictly preserving existing `Reely_Core/User_data/`,
    `Convert/`, `Export/`, and `Formatted/` contents.
    """
    install_dir = install_dir.resolve()
    install_dir.mkdir(parents=True, exist_ok=True)
    real_root = os.path.realpath(str(install_dir))

    written_files = 0
    preserved_skipped = 0
    rejected_unsafe = 0
    archive_sha_hint: Optional[str] = None

    with tempfile.TemporaryDirectory(prefix="reely_inst_zip_") as tmp_dir:
        zip_path = os.path.join(tmp_dir, "reely.zip")
        with open(zip_path, "wb") as zfh:
            zfh.write(zip_bytes)

        with zipfile.ZipFile(zip_path, "r") as zf:
            file_infos = [info for info in zf.infolist() if not info.is_dir()]
            if not file_infos:
                raise ValueError("Downloaded Reely archive contains no files.")

            top_names = {
                info.filename.replace("\\", "/").split("/", 1)[0]
                for info in file_infos
                if "/" in info.filename.replace("\\", "/")
            }
            strip_prefix = ""
            if len(top_names) == 1:
                only_top = next(iter(top_names))
                strip_prefix = only_top + "/"
                m_sha = re.search(r"-([0-9a-fA-F]{7,40})$", only_top)
                if m_sha:
                    archive_sha_hint = m_sha.group(1).lower()

            for info in file_infos:
                raw_name = info.filename.replace("\\", "/")
                rel_posix = (
                    raw_name[len(strip_prefix):]
                    if (strip_prefix and raw_name.startswith(strip_prefix))
                    else raw_name
                ).lstrip("/")
                if not rel_posix:
                    continue

                # Block symlink entries inside zipball
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == stat.S_IFLNK:
                    rejected_unsafe += 1
                    continue

                parts = _is_safe_rel_parts(rel_posix)
                if parts is None:
                    rejected_unsafe += 1
                    continue
                norm_rel = "/".join(parts)

                dest_path = os.path.abspath(os.path.join(real_root, *parts))
                if dest_path != real_root and not dest_path.startswith(real_root + os.sep):
                    rejected_unsafe += 1
                    continue

                if repair and _is_protected_rel_path(norm_rel):
                    preserved_skipped += 1
                    continue

                dest_parent = os.path.dirname(dest_path)
                os.makedirs(dest_parent, exist_ok=True)
                real_parent = os.path.realpath(dest_parent)
                if real_parent != real_root and not real_parent.startswith(real_root + os.sep):
                    rejected_unsafe += 1
                    continue
                if os.path.islink(dest_path):
                    rejected_unsafe += 1
                    continue

                with zf.open(info, "r") as src_f, open(dest_path, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f)
                written_files += 1

                if os.name == "posix":
                    is_exec = bool((info.external_attr >> 16) & 0o111) or norm_rel in _EXECUTABLES_POSIX
                    if is_exec:
                        try:
                            cur_m = os.stat(dest_path).st_mode
                            os.chmod(dest_path, cur_m | 0o755)
                        except OSError:
                            pass

    for rel_dir in BASE_WORKFLOW_DIRS:
        (install_dir / rel_dir).mkdir(parents=True, exist_ok=True)

    return {
        "written_files": written_files,
        "preserved_skipped": preserved_skipped,
        "rejected_unsafe": rejected_unsafe,
        "archive_sha_hint": archive_sha_hint,
    }


def apply_installed_folder_icon(
    install_dir: Path,
    *,
    platform_name: Optional[str] = None,
    command_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Best-effort invocation of Reely's `apply_folder_icon()` helper (never fatal)."""
    prev_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    install_root = install_dir.resolve()
    paths_file = install_root / "Reely_Core" / "core" / "paths.py"
    shortcuts_file = install_root / "Reely_Core" / "core" / "shortcuts.py"
    if not shortcuts_file.is_file():
        sys.dont_write_bytecode = prev_dont_write
        return {"ok": False, "supported": False, "message": "shortcuts.py not found in install directory."}

    mod_keys = ("Reely_Core", "Reely_Core.core", "Reely_Core.core.paths", "Reely_Core.core.shortcuts")
    saved_mods = {k: sys.modules.get(k) for k in mod_keys if k in sys.modules}
    try:
        pkg_reely = types.ModuleType("Reely_Core")
        pkg_reely.__path__ = [str(install_root / "Reely_Core")]
        pkg_core = types.ModuleType("Reely_Core.core")
        pkg_core.__path__ = [str(install_root / "Reely_Core" / "core")]
        sys.modules["Reely_Core"] = pkg_reely
        sys.modules["Reely_Core.core"] = pkg_core

        if paths_file.is_file():
            p_spec = importlib.util.spec_from_file_location("Reely_Core.core.paths", str(paths_file))
            if p_spec and p_spec.loader:
                p_mod = importlib.util.module_from_spec(p_spec)
                sys.modules["Reely_Core.core.paths"] = p_mod
                p_spec.loader.exec_module(p_mod)

        s_spec = importlib.util.spec_from_file_location("Reely_Core.core.shortcuts", str(shortcuts_file))
        if not s_spec or not s_spec.loader:
            return {"ok": False, "supported": False, "message": "Unable to load shortcuts.py spec."}
        s_mod = importlib.util.module_from_spec(s_spec)
        sys.modules["Reely_Core.core.shortcuts"] = s_mod
        s_spec.loader.exec_module(s_mod)

        return s_mod.apply_folder_icon(
            folder_path=str(install_root),
            root_dir=str(install_root),
            platform_name=platform_name,
            command_runner=command_runner,
        )
    except Exception as exc:
        return {"ok": False, "supported": False, "message": str(exc)}
    finally:
        for k in mod_keys:
            if k in saved_mods:
                sys.modules[k] = saved_mods[k]
            else:
                sys.modules.pop(k, None)
        sys.dont_write_bytecode = prev_dont_write


def _resolve_windows_pythonw(python_exe: Optional[str] = None) -> str:
    raw = str(python_exe or sys.executable or "pythonw.exe").strip()
    if not raw:
        return "pythonw.exe"
    dirname, base = os.path.split(raw)
    low = base.lower()
    if low == "pythonw.exe":
        return raw
    if low.startswith("python") and low.endswith(".exe"):
        cand = os.path.join(dirname, "pythonw.exe") if dirname else "pythonw.exe"
        return cand
    return os.path.join(dirname, "pythonw.exe") if dirname else "pythonw.exe"


def build_post_install_launch_command(
    install_dir: Path,
    *,
    python_exe: Optional[str] = None,
    platform_name: Optional[str] = None,
    base_env: Optional[Dict[str, str]] = None,
) -> Tuple[List[str], Dict[str, str]]:
    """Build `(cmd, env)` to launch `launch.py` cleanly without writing bytecode."""
    root = str(install_dir.resolve())
    launch_py = os.path.join(root, "launch.py")
    plat = (platform_name or sys.platform).lower()
    use_py = (
        _resolve_windows_pythonw(python_exe)
        if plat.startswith("win")
        else str(python_exe or sys.executable or "python3")
    )
    if plat.startswith("win") and not os.path.isfile(use_py) and os.path.isfile(str(python_exe or sys.executable)):
        # Keep existing test/fallback interpreter if synthetic path doesn't exist
        use_py = _resolve_windows_pythonw(python_exe)

    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["REELY_ROOT_DIR"] = root
    return [use_py, "-B", launch_py, "--gui"], env


def launch_installed_reely(
    install_dir: Path,
    *,
    python_exe: Optional[str] = None,
    platform_name: Optional[str] = None,
    popen_fn: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Auto-launch `launch.py --gui` detached so Reely opens cleanly to Dashboard."""
    cmd, env = build_post_install_launch_command(
        install_dir,
        python_exe=python_exe,
        platform_name=platform_name,
    )
    plat = (platform_name or sys.platform).lower()
    popen_kwargs: Dict[str, Any] = {
        "cwd": str(install_dir.resolve()),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if plat.startswith("win"):
        detached = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
        new_grp = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
        popen_kwargs["creationflags"] = detached | new_grp
    else:
        popen_kwargs["start_new_session"] = True

    spawner = popen_fn or subprocess.Popen
    proc = spawner(cmd, **popen_kwargs)
    return {
        "ok": True,
        "launched": True,
        "cmd": cmd,
        "pid": getattr(proc, "pid", None),
    }


def install_or_repair(
    *,
    install_dir: Optional[Path] = None,
    repo_url: str = DEFAULT_REPO_URL,
    branch: str = DEFAULT_BRANCH,
    no_launch: bool = False,
    apply_icon: bool = True,
    timeout: float = 25.0,
    urlopen_fn: Optional[Callable[..., Any]] = None,
    command_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    popen_fn: Optional[Callable[..., Any]] = None,
    platform_name: Optional[str] = None,
    python_exe: Optional[str] = None,
) -> Dict[str, Any]:
    """Perform a Fresh Install or non-destructive Repair of Reely into `install_dir`."""
    target_dir = Path(install_dir or default_install_dir()).expanduser().resolve()
    owner, repo = parse_github_repo(repo_url)
    repair = is_existing_install(target_dir)
    mode = "repair" if repair else "install"

    if repair:
        print(
            f"[Reely Installer] Existing installation detected at {target_dir}.\n"
            "  -> Repairing Reely core files while strictly preserving "
            "User_data/, Convert/, Export/, and Formatted/..."
        )
    else:
        print(f"[Reely Installer] Fresh installing Reely into {target_dir}...")

    sha, commit_msg = fetch_latest_commit_sha(
        owner,
        repo,
        branch,
        timeout=min(10.0, timeout),
        urlopen_fn=urlopen_fn,
    )
    zip_bytes = download_zipball(
        owner,
        repo,
        branch,
        timeout=timeout,
        urlopen_fn=urlopen_fn,
    )
    ext_res = extract_archive_safely(zip_bytes, target_dir, repair=repair)
    final_sha = sha or ext_res.get("archive_sha_hint") or ""

    ver_path = target_dir / VERSION_FILE_NAME
    if final_sha:
        ver_path.write_text(final_sha + "\n", encoding="utf-8")

    icon_res = (
        apply_installed_folder_icon(
            target_dir,
            platform_name=platform_name,
            command_runner=command_runner,
        )
        if apply_icon
        else {"ok": False, "supported": False, "message": "Skipped by flag."}
    )

    launch_res: Dict[str, Any] = {"ok": True, "launched": False, "cmd": None}
    if not no_launch:
        launch_res = launch_installed_reely(
            target_dir,
            python_exe=python_exe,
            platform_name=platform_name,
            popen_fn=popen_fn,
        )

    short_sha = final_sha[:7] if final_sha else "unknown"
    summary_msg = (
        f"Reely {'repaired' if repair else 'installed'} cleanly at {target_dir} "
        f"(commit {short_sha}; {ext_res['written_files']} files written"
        + (f", {ext_res['preserved_skipped']} user files preserved" if repair else "")
        + ")."
    )
    print(f"[Reely Installer] {summary_msg}")
    return {
        "ok": True,
        "mode": mode,
        "repair": repair,
        "install_dir": str(target_dir),
        "commit_sha": final_sha or None,
        "commit_short": short_sha,
        "commit_message": commit_msg,
        "version_file": str(ver_path) if final_sha else None,
        "written_files": ext_res["written_files"],
        "preserved_skipped": ext_res["preserved_skipped"],
        "rejected_unsafe": ext_res["rejected_unsafe"],
        "folder_icon": icon_res,
        "launch": launch_res,
        "message": summary_msg,
    }


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    urlopen_fn: Optional[Callable[..., Any]] = None,
    command_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    popen_fn: Optional[Callable[..., Any]] = None,
    platform_name: Optional[str] = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Standalone pure-stdlib installer & repair utility for Reely.",
    )
    parser.add_argument(
        "--dir",
        dest="install_dir",
        default=None,
        help="Target installation directory (default: ~/Reely)",
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_REPO_URL,
        help=f"GitHub repository URL or owner/repo (default: {DEFAULT_REPO_URL})",
    )
    parser.add_argument(
        "--branch",
        default=DEFAULT_BRANCH,
        help=f"Upstream branch to install (default: {DEFAULT_BRANCH})",
    )
    parser.add_argument(
        "--no-launch",
        action="store_true",
        help="Install/repair without auto-launching launch.py afterward",
    )
    parser.add_argument(
        "--no-folder-icon",
        action="store_true",
        help="Skip best-effort custom folder icon assignment",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=25.0,
        help="Network timeout in seconds (default: 25)",
    )
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))

    try:
        install_or_repair(
            install_dir=Path(args.install_dir) if args.install_dir else None,
            repo_url=args.repo,
            branch=args.branch,
            no_launch=bool(args.no_launch),
            apply_icon=(not bool(args.no_folder_icon)),
            timeout=float(args.timeout),
            urlopen_fn=urlopen_fn,
            command_runner=command_runner,
            popen_fn=popen_fn,
            platform_name=platform_name,
        )
        return 0
    except (urllib.error.URLError, OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"[Reely Installer ERROR] {exc}", file=sys.stderr)
        return 1


__all__ = [
    "DEFAULT_BRANCH",
    "DEFAULT_REPO_URL",
    "PROTECTED_REPAIR_PREFIXES",
    "VERSION_FILE_NAME",
    "apply_installed_folder_icon",
    "build_post_install_launch_command",
    "default_install_dir",
    "download_zipball",
    "extract_archive_safely",
    "fetch_latest_commit_sha",
    "install_or_repair",
    "is_existing_install",
    "launch_installed_reely",
    "main",
    "parse_github_repo",
]


if __name__ == "__main__":
    raise SystemExit(main())
