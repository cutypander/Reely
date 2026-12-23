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
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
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
    ".venv",
    "venv",
    "frontend/target",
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


def _resolve_console_python(python_exe: Optional[str] = None, *, platform_name: Optional[str] = None) -> str:
    raw = str(python_exe or sys.executable or "").strip()
    plat = (platform_name or sys.platform).lower()
    if not raw:
        return "python.exe" if plat.startswith("win") else "python3"
    dirname, base = os.path.split(raw)
    if base.lower() == "pythonw.exe":
        cand = os.path.join(dirname, "python.exe") if dirname else "python.exe"
        if os.path.isfile(cand) or not dirname:
            return cand
    return raw


def detect_frontend_asset_name(
    platform_name: Optional[str] = None,
    machine_name: Optional[str] = None,
) -> Optional[str]:
    """Return the GitHub Release asset archive name matching OS + CPU architecture."""
    plat = (platform_name or sys.platform).lower()
    mach = (machine_name or platform.machine() or "").lower()
    is_x64 = mach in ("amd64", "x86_64", "x64")
    if not is_x64:
        return None
    if plat.startswith("win"):
        return "reely-frontend-windows-x86_64.zip"
    if plat.startswith("linux"):
        return "reely-frontend-linux-x86_64.tar.gz"
    return None


def _download_bytes(
    url: str,
    *,
    accept: str = "application/octet-stream",
    timeout: float = 30.0,
    urlopen_fn: Optional[Callable[..., Any]] = None,
) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": "Reely-Installer",
        },
    )
    opener = urlopen_fn or urllib.request.urlopen
    with opener(req, timeout=timeout) as resp:
        return bytes(resp.read())


def fetch_release_metadata(
    owner: str,
    repo: str,
    release_tag: Optional[str] = None,
    *,
    timeout: float = 15.0,
    urlopen_fn: Optional[Callable[..., Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch release JSON metadata (by exact tag or latest release) cleanly."""
    clean_tag = str(release_tag or "").strip()
    urls: List[str] = (
        [f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{clean_tag}"]
        if clean_tag
        else [
            f"https://api.github.com/repos/{owner}/{repo}/releases/latest",
            f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=5",
        ]
    )
    for url in urls:
        try:
            raw = _download_bytes(
                url,
                accept="application/vnd.github+json",
                timeout=timeout,
                urlopen_fn=urlopen_fn,
            )
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict) and isinstance(parsed.get("assets"), list):
                return parsed
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and not item.get("draft", False) and isinstance(item.get("assets"), list):
                        return item
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and not clean_tag:
                continue
            return None
        except Exception:
            return None
    return None


def _parse_sha256sums(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in str(text or "").splitlines():
        clean = line.strip()
        if not clean:
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$", clean)
        if m:
            digest = m.group(1).lower()
            fname = os.path.basename(m.group(2).strip().replace("\\", "/"))
            if fname:
                out[fname] = digest
    return out


def _atomic_write_stream(src_stream: Any, dest_path: Path, make_exec: bool) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_path.name}.", dir=str(dest_path.parent))
    try:
        with os.fdopen(fd, "wb") as dst_f:
            shutil.copyfileobj(src_stream, dst_f)
        if make_exec:
            try:
                cur_m = os.stat(tmp_name).st_mode
                os.chmod(tmp_name, cur_m | 0o755)
            except OSError:
                pass
        os.replace(tmp_name, str(dest_path))
    except Exception:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _extract_frontend_archive_safely(
    archive_bytes: bytes,
    asset_name: str,
    release_dir: Path,
    expected_names: Sequence[str],
    *,
    is_posix: bool,
) -> List[str]:
    release_dir.mkdir(parents=True, exist_ok=True)
    allowed = set(expected_names)
    extracted: List[str] = []

    with tempfile.TemporaryDirectory(prefix="reely_bin_ext_") as tmp_dir:
        arch_path = Path(tmp_dir) / asset_name
        arch_path.write_bytes(archive_bytes)

        if asset_name.lower().endswith(".zip"):
            with zipfile.ZipFile(arch_path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    unix_mode = (info.external_attr >> 16) & 0o170000
                    if unix_mode == stat.S_IFLNK:
                        continue
                    parts = _is_safe_rel_parts(info.filename)
                    if not parts:
                        continue
                    base = parts[-1]
                    if base not in allowed:
                        continue
                    with zf.open(info, "r") as src_f:
                        _atomic_write_stream(src_f, release_dir / base, make_exec=is_posix)
                    extracted.append(base)
        else:
            with tarfile.open(arch_path, "r:gz") as tf:
                for member in tf.getmembers():
                    if not member.isreg():
                        continue
                    parts = _is_safe_rel_parts(member.name)
                    if not parts:
                        continue
                    base = parts[-1]
                    if base not in allowed:
                        continue
                    src_f = tf.extractfile(member)
                    if src_f is None:
                        continue
                    try:
                        _atomic_write_stream(src_f, release_dir / base, make_exec=is_posix)
                    finally:
                        src_f.close()
                    extracted.append(base)

    return extracted


def _run_install_command(
    cmd: List[str],
    *,
    cwd: Path,
    command_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Tuple[int, str, str]:
    if command_runner is not None:
        return command_runner(cmd)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
        )
        return int(proc.returncode), str(proc.stdout or ""), str(proc.stderr or "")
    except OSError as exc:
        return 1, "", str(exc)


def install_prebuilt_frontend(
    install_dir: Path,
    owner: str,
    repo: str,
    *,
    release_tag: Optional[str] = None,
    build_from_source: bool = False,
    platform_name: Optional[str] = None,
    machine_name: Optional[str] = None,
    timeout: float = 60.0,
    urlopen_fn: Optional[Callable[..., Any]] = None,
    command_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Download & verify prebuilt `reely` + `reely-splash` release binaries, or optionally build."""
    install_root = install_dir.resolve()
    plat = (platform_name or sys.platform).lower()
    is_win = plat.startswith("win")
    is_posix = not is_win
    release_dir = install_root / "frontend" / "target" / "release"
    expected_names = ("reely.exe", "reely-splash.exe") if is_win else ("reely", "reely-splash")

    asset_name = detect_frontend_asset_name(platform_name=plat, machine_name=machine_name)
    if asset_name is None:
        msg = "No prebuilt Rust frontend binary is published for this OS/CPU architecture."
        return {"ok": False, "installed": False, "source": "unsupported_arch", "message": msg}

    meta = fetch_release_metadata(
        owner,
        repo,
        release_tag=release_tag,
        timeout=min(15.0, timeout),
        urlopen_fn=urlopen_fn,
    )
    if meta is not None:
        assets = [a for a in meta.get("assets", []) if isinstance(a, dict)]
        target_asset = next((a for a in assets if a.get("name") == asset_name), None)
        if target_asset and target_asset.get("browser_download_url"):
            tag_label = str(meta.get("tag_name") or release_tag or "latest").strip()
            arch_bytes = _download_bytes(
                str(target_asset["browser_download_url"]),
                timeout=timeout,
                urlopen_fn=urlopen_fn,
            )
            checksum_verified = False
            sums_asset = next((a for a in assets if a.get("name") == "SHA256SUMS.txt"), None)
            if sums_asset and sums_asset.get("browser_download_url"):
                sums_raw = _download_bytes(
                    str(sums_asset["browser_download_url"]),
                    accept="text/plain",
                    timeout=min(15.0, timeout),
                    urlopen_fn=urlopen_fn,
                )
                sums_map = _parse_sha256sums(sums_raw.decode("utf-8", errors="replace"))
                expected_digest = sums_map.get(asset_name)
                if expected_digest:
                    actual_digest = hashlib.sha256(arch_bytes).hexdigest().lower()
                    if actual_digest != expected_digest:
                        return {
                            "ok": False,
                            "installed": False,
                            "source": "checksum_mismatch",
                            "checksum_verified": False,
                            "expected_sha256": expected_digest,
                            "actual_sha256": actual_digest,
                            "message": f"SHA-256 mismatch for {asset_name} (expected {expected_digest[:12]}..., got {actual_digest[:12]}...).",
                        }
                    checksum_verified = True

            extracted = _extract_frontend_archive_safely(
                arch_bytes,
                asset_name,
                release_dir,
                expected_names,
                is_posix=is_posix,
            )
            if extracted:
                return {
                    "ok": True,
                    "installed": True,
                    "source": "release",
                    "tag": tag_label,
                    "asset": asset_name,
                    "files": extracted,
                    "checksum_verified": checksum_verified,
                    "message": f"Installed prebuilt {tag_label} Rust UI binaries ({', '.join(extracted)}).",
                }

    if build_from_source:
        frontend_dir = install_root / "frontend"
        cargo_exe = shutil.which("cargo")
        if cargo_exe and (frontend_dir / "Cargo.toml").is_file():
            rc, _out, err = _run_install_command(
                [cargo_exe, "build", "--release", "--bins"],
                cwd=frontend_dir,
                command_runner=command_runner,
            )
            if rc == 0:
                return {
                    "ok": True,
                    "installed": True,
                    "source": "cargo",
                    "files": list(expected_names),
                    "checksum_verified": False,
                    "message": "Compiled Rust UI release binaries locally with Cargo.",
                }
            return {
                "ok": False,
                "installed": False,
                "source": "cargo_failed",
                "message": f"Cargo build failed cleanly (fallback to Python GUI): {err.strip() or f'exit {rc}'}",
            }

    return {
        "ok": False,
        "installed": False,
        "source": "none",
        "message": "No matching GitHub Release UI binary published yet; Reely will launch via Python GUI (or build locally with --build-from-source).",
    }


def setup_python_venv(
    install_dir: Path,
    *,
    python_exe: Optional[str] = None,
    platform_name: Optional[str] = None,
    command_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Create `<install_dir>/.venv` and install Reely Python dependencies cleanly."""
    install_root = install_dir.resolve()
    plat = (platform_name or sys.platform).lower()
    is_win = plat.startswith("win")
    base_py = _resolve_console_python(python_exe, platform_name=plat)
    venv_dir = install_root / ".venv"
    venv_py = venv_dir / ("Scripts" if is_win else "bin") / ("python.exe" if is_win else "python3")
    venv_py_alt = venv_dir / ("Scripts" if is_win else "bin") / ("python.exe" if is_win else "python")

    if not venv_py.is_file() and not venv_py_alt.is_file():
        rc, _out, err = _run_install_command(
            [base_py, "-m", "venv", str(venv_dir)],
            cwd=install_root,
            command_runner=command_runner,
        )
        if rc != 0:
            return {
                "ok": False,
                "venv_python": None,
                "packages_installed": False,
                "message": f"Could not create .venv ({err.strip() or f'exit {rc}'}); using system Python.",
            }

    active_venv_py = venv_py if venv_py.is_file() else (venv_py_alt if venv_py_alt.is_file() else venv_py)
    req_file = install_root / "requirements.txt"
    pip_cmd: List[str] = [str(active_venv_py), "-m", "pip", "install", "--disable-pip-version-check"]
    if req_file.is_file():
        pip_cmd.extend(["-r", str(req_file), "Pillow"])
    else:
        pip_cmd.extend(["sounddevice", "numpy", "scipy", "Pillow"])

    rc_pip, _out_pip, err_pip = _run_install_command(
        pip_cmd,
        cwd=install_root,
        command_runner=command_runner,
    )
    if rc_pip != 0:
        return {
            "ok": False,
            "venv_python": str(active_venv_py),
            "packages_installed": False,
            "message": f".venv created, but pip install failed cleanly ({err_pip.strip() or f'exit {rc_pip}'}).",
        }

    return {
        "ok": True,
        "venv_python": str(active_venv_py),
        "packages_installed": True,
        "message": f"Prepared .venv dependencies at {venv_dir}.",
    }


def check_ffmpeg_runtime(
    *,
    platform_name: Optional[str] = None,
    install_ffmpeg: bool = False,
    command_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Detect `ffmpeg`/`ffprobe` and optionally install via `winget` on Windows."""
    plat = (platform_name or sys.platform).lower()
    is_win = plat.startswith("win")
    lookup = which_fn or shutil.which

    ffmpeg_path = lookup("ffmpeg")
    ffprobe_path = lookup("ffprobe")
    if is_win and (not ffmpeg_path or not ffprobe_path):
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            winget_links = Path(local_app) / "Microsoft" / "WinGet" / "Links"
            if not ffmpeg_path and (winget_links / "ffmpeg.exe").is_file():
                ffmpeg_path = str(winget_links / "ffmpeg.exe")
            if not ffprobe_path and (winget_links / "ffprobe.exe").is_file():
                ffprobe_path = str(winget_links / "ffprobe.exe")

    if ffmpeg_path and ffprobe_path:
        return {
            "ok": True,
            "available": True,
            "ffmpeg_path": ffmpeg_path,
            "ffprobe_path": ffprobe_path,
            "installed_now": False,
            "message": f"FFmpeg detected ({ffmpeg_path}).",
        }

    if is_win and install_ffmpeg:
        winget = lookup("winget")
        if winget:
            cmd = [
                winget,
                "install",
                "--id",
                "Gyan.FFmpeg",
                "-e",
                "--accept-source-agreements",
                "--accept-package-agreements",
            ]
            rc, _out, err = _run_install_command(
                cmd,
                cwd=Path.home(),
                command_runner=command_runner,
            )
            if rc == 0:
                return {
                    "ok": True,
                    "available": True,
                    "ffmpeg_path": "winget:Gyan.FFmpeg",
                    "ffprobe_path": "winget:Gyan.FFmpeg",
                    "installed_now": True,
                    "message": "Installed FFmpeg via winget (Gyan.FFmpeg).",
                }
            return {
                "ok": False,
                "available": False,
                "ffmpeg_path": ffmpeg_path,
                "ffprobe_path": ffprobe_path,
                "installed_now": False,
                "message": f"winget FFmpeg install failed ({err.strip() or f'exit {rc}'}); install manually with: winget install Gyan.FFmpeg",
            }

    tip = (
        "Install FFmpeg on Windows cleanly via: winget install Gyan.FFmpeg"
        if is_win
        else "Install FFmpeg via your system package manager (e.g. apt/dnf/pacman install ffmpeg)."
    )
    return {
        "ok": False,
        "available": False,
        "ffmpeg_path": ffmpeg_path,
        "ffprobe_path": ffprobe_path,
        "installed_now": False,
        "message": f"FFmpeg/ffprobe not found on PATH. {tip}",
    }


def _detect_venv_python_for_install(install_dir: Path, *, platform_name: Optional[str] = None) -> Optional[str]:
    plat = (platform_name or sys.platform).lower()
    is_win = plat.startswith("win")
    candidates = (
        ("Scripts/pythonw.exe", "Scripts/python.exe")
        if is_win
        else ("bin/python3", "bin/python")
    )
    venv_root = install_dir.resolve() / ".venv"
    for rel in candidates:
        cand = venv_root.joinpath(*rel.split("/"))
        if cand.is_file():
            return str(cand)
    return None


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
    detected_venv = None if python_exe else _detect_venv_python_for_install(install_dir, platform_name=plat)
    chosen_py = python_exe or detected_venv or sys.executable
    use_py = (
        _resolve_windows_pythonw(chosen_py)
        if plat.startswith("win")
        else str(chosen_py or "python3")
    )
    if plat.startswith("win") and not os.path.isfile(use_py) and os.path.isfile(str(chosen_py or "")):
        # Keep existing test/fallback interpreter if synthetic path doesn't exist
        use_py = _resolve_windows_pythonw(chosen_py)

    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["REELY_ROOT_DIR"] = root
    env.setdefault("REELY_ROOT", root)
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
    release_tag: Optional[str] = None,
    skip_frontend_binary: bool = False,
    build_from_source: bool = False,
    skip_venv: bool = False,
    install_ffmpeg: bool = False,
    timeout: float = 25.0,
    urlopen_fn: Optional[Callable[..., Any]] = None,
    command_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    popen_fn: Optional[Callable[..., Any]] = None,
    platform_name: Optional[str] = None,
    machine_name: Optional[str] = None,
    python_exe: Optional[str] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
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
            "User_data/, Convert/, Export/, Formatted/, .venv/, and frontend/target/..."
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

    frontend_res: Dict[str, Any] = {"ok": False, "installed": False, "source": "skipped", "message": "Skipped by flag."}
    if not skip_frontend_binary:
        print("[Reely Installer] Checking prebuilt Rust/Slint UI binaries...")
        frontend_res = install_prebuilt_frontend(
            target_dir,
            owner,
            repo,
            release_tag=release_tag,
            build_from_source=build_from_source,
            platform_name=platform_name,
            machine_name=machine_name,
            timeout=max(timeout, 60.0),
            urlopen_fn=urlopen_fn,
            command_runner=command_runner,
        )
        print(f"[Reely Installer] {frontend_res['message']}")

    venv_res: Dict[str, Any] = {"ok": False, "venv_python": None, "packages_installed": False, "message": "Skipped by flag."}
    if not skip_venv:
        print("[Reely Installer] Setting up Python .venv and runtime dependencies...")
        venv_res = setup_python_venv(
            target_dir,
            python_exe=python_exe,
            platform_name=platform_name,
            command_runner=command_runner,
        )
        print(f"[Reely Installer] {venv_res['message']}")

    ffmpeg_res = check_ffmpeg_runtime(
        platform_name=platform_name,
        install_ffmpeg=install_ffmpeg,
        command_runner=command_runner,
        which_fn=which_fn,
    )
    if not ffmpeg_res.get("available"):
        print(f"[Reely Installer] Notice: {ffmpeg_res['message']}")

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
        "frontend": frontend_res,
        "venv": venv_res,
        "ffmpeg": ffmpeg_res,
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
        "--release-tag",
        default=None,
        help="Specific GitHub Release tag for prebuilt Rust UI binaries (default: latest)",
    )
    parser.add_argument(
        "--skip-frontend-binary",
        action="store_true",
        help="Skip downloading prebuilt Rust/Slint UI binaries from GitHub Releases",
    )
    parser.add_argument(
        "--build-from-source",
        action="store_true",
        help="Fallback to local Cargo compilation if no matching prebuilt release binary is found",
    )
    parser.add_argument(
        "--skip-venv",
        action="store_true",
        help="Skip creating .venv and installing requirements.txt packages",
    )
    parser.add_argument(
        "--install-ffmpeg",
        action="store_true",
        help="On Windows, attempt `winget install Gyan.FFmpeg` if ffmpeg/ffprobe are missing",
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
            release_tag=args.release_tag,
            skip_frontend_binary=bool(args.skip_frontend_binary),
            build_from_source=bool(args.build_from_source),
            skip_venv=bool(args.skip_venv),
            install_ffmpeg=bool(args.install_ffmpeg),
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
    "check_ffmpeg_runtime",
    "default_install_dir",
    "detect_frontend_asset_name",
    "download_zipball",
    "extract_archive_safely",
    "fetch_latest_commit_sha",
    "fetch_release_metadata",
    "install_or_repair",
    "install_prebuilt_frontend",
    "is_existing_install",
    "launch_installed_reely",
    "main",
    "parse_github_repo",
    "setup_python_venv",
]


if __name__ == "__main__":
    raise SystemExit(main())
