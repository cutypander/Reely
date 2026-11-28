"""Pure-stdlib modular packet key scanner, persistent enable config & Reely / Reely-Lite registry.

Scans `Reely_Core/<PacketID>/packet.json` manifests (plus built-in interface
packets `"GUI"` and `"CLI"`), manages persistent user enable/disable states in
`Reely_Core/User_data/Settings and affiliate/packet_config.json` (auto-initialized
from tracked `Assets_n_Data/defaults/packet_config.defaults.json`), enforces
last-interface lockout protection, provides pure-stdlib pre-flight RAM probing,
and computes the live edition (`"Reely"` vs `"Reely-Lite"`).
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.request
import zipfile

from Reely_Core.core.paths import (
    PROJECT_ROOT,
    packet_config_path_for,
    packet_defaults_path_for,
)


DEFAULT_MIN_GUI_RAM_MB: float = 250.0
DEFAULT_REPO_URL: str = "https://github.com/cutypander/Reely"
DEFAULT_REPO_BRANCH: str = "main"
VERSION_FILE_NAME: str = ".reely_version"
_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_PROTECTED_UPDATE_PREFIXES: Tuple[str, ...] = (
    "Reely_Core/User_data",
    "Convert",
    "Export",
    "Formatted",
    ".git",
    VERSION_FILE_NAME,
)

INTERFACE_PACKET_IDS: Tuple[str, ...] = (
    "GUI",
    "CLI",
)

FEATURE_PACKET_IDS: Tuple[str, ...] = (
    "Data_Archival",
    "Music",
    "NBSC_Plus",
    "Retro_Emu",
)

# Preserved for backward compatibility with feature manifest scanners
KNOWN_PACKET_IDS: Tuple[str, ...] = FEATURE_PACKET_IDS

ALL_PACKET_IDS: Tuple[str, ...] = INTERFACE_PACKET_IDS + FEATURE_PACKET_IDS

BUILTIN_PACKET_CATALOG: Tuple[Dict[str, Any], ...] = (
    {
        "id": "GUI",
        "name": "GUI",
        "role": "interface",
        "builtin_core": True,
        "required_files": ("ui/gui.py",),
        "module_prefixes": ("Reely_Core.ui.gui",),
        "views": (),
        "categories": (),
        "workspace_dirs": (),
    },
    {
        "id": "CLI",
        "name": "CLI",
        "role": "interface",
        "builtin_core": True,
        "required_files": ("core/app.py",),
        "module_prefixes": ("Reely_Core.core.app",),
        "views": (),
        "categories": (),
        "workspace_dirs": (),
    },
    {
        "id": "Data_Archival",
        "name": "Data_Archival",
        "role": "feature",
        "builtin_core": False,
        "required_files": ("__init__.py", "modem.py", "vault_tags.py"),
        "module_prefixes": ("Reely_Core.Data_Archival",),
        "views": ("text_storage", "convert", "export_file", "decode"),
        "categories": ("cat_data",),
        "workspace_dirs": ("Convert", "Export", "Formatted"),
    },
    {
        "id": "Music",
        "name": "Music",
        "role": "feature",
        "builtin_core": False,
        "required_files": ("__init__.py", "sid_converter.py"),
        "module_prefixes": ("Reely_Core.Music",),
        "views": ("music_trans",),
        "categories": (),
        "workspace_dirs": ("Convert/Music", "Export/Music", "Formatted/Music"),
    },
    {
        "id": "NBSC_Plus",
        "name": "NBSC_Plus",
        "role": "feature",
        "builtin_core": False,
        "required_files": ("__init__.py", "nbsc_protocol.py", "nbsc_codec.py", "nbsc_live.py"),
        "module_prefixes": (
            "Reely_Core.NBSC_Plus",
            "Reely_Core.ui.gui_video_encoding",
            "Reely_Core.ui.gui_nbsc_live",
        ),
        "views": ("video_encode", "nbsc_live"),
        "categories": (),
        "workspace_dirs": ("Convert/Video", "Convert/Images", "Convert/movies", "Export/Videos", "Formatted/Video"),
    },
    {
        "id": "Retro_Emu",
        "name": "Retro_Emu",
        "role": "feature",
        "builtin_core": False,
        "required_files": ("__init__.py", "sid_emulator.py"),
        "module_prefixes": ("Reely_Core.Retro_Emu",),
        "views": ("sandbox", "games"),
        "categories": ("cat_retro",),
        "workspace_dirs": ("Export/Retro",),
    },
)

_BUILTIN_BY_ID: Dict[str, Dict[str, Any]] = {
    str(item["id"]): item for item in BUILTIN_PACKET_CATALOG
}

_ACTIVE_ROOT_DIR: Optional[str] = None


class PacketLockoutError(ValueError):
    """Raised when an operation would disable the last enabled interface packet."""


def set_active_root_dir(root_dir: Optional[str]) -> None:
    """Bind the active Reely workspace root used by pure-stdlib boot import guards."""
    global _ACTIVE_ROOT_DIR
    _ACTIVE_ROOT_DIR = os.path.abspath(root_dir) if root_dir else None


def get_active_root_dir(root_dir: Optional[str] = None) -> str:
    """Resolve the active Reely workspace root directory cleanly."""
    if root_dir:
        return os.path.abspath(root_dir)
    env_root = os.environ.get("REELY_ROOT_DIR")
    if env_root:
        return os.path.abspath(env_root)
    if _ACTIVE_ROOT_DIR:
        return _ACTIVE_ROOT_DIR
    return PROJECT_ROOT


def _safe_rel_path(rel_path: str) -> Optional[str]:
    """Normalize a relative workspace/file path and reject absolute or escaping paths."""
    raw = str(rel_path or "").strip().replace("\\", "/")
    if not raw or os.path.isabs(raw) or raw.startswith("/"):
        return None
    parts = [p for p in raw.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    return os.path.join(*parts)


def _str_tuple(raw: Any, fallback: Tuple[str, ...]) -> Tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return fallback
    out = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return tuple(out) if out else fallback


def _fallback_default_packet_config() -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "min_gui_ram_mb": DEFAULT_MIN_GUI_RAM_MB,
        "auto_update_check": True,
        "repo_url": DEFAULT_REPO_URL,
        "repo_branch": DEFAULT_REPO_BRANCH,
        "packets": {pid: {"enabled": True} for pid in ALL_PACKET_IDS},
    }


def _normalize_packet_config(raw: Any, defaults: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Normalize loaded config against defaults and guarantee >=1 interface enabled."""
    changed = False
    out: Dict[str, Any] = {
        "schema_version": int(defaults.get("schema_version", 1) or 1),
        "min_gui_ram_mb": float(defaults.get("min_gui_ram_mb", DEFAULT_MIN_GUI_RAM_MB) or DEFAULT_MIN_GUI_RAM_MB),
        "auto_update_check": bool(defaults.get("auto_update_check", True)),
        "repo_url": str(defaults.get("repo_url") or DEFAULT_REPO_URL).strip() or DEFAULT_REPO_URL,
        "repo_branch": str(defaults.get("repo_branch") or DEFAULT_REPO_BRANCH).strip() or DEFAULT_REPO_BRANCH,
        "packets": {},
    }
    raw_dict = raw if isinstance(raw, dict) else {}
    if not isinstance(raw, dict):
        changed = True

    if "min_gui_ram_mb" in raw_dict:
        try:
            thr = float(raw_dict["min_gui_ram_mb"])
            if thr > 0.0:
                out["min_gui_ram_mb"] = thr
        except (TypeError, ValueError):
            changed = True

    if "auto_update_check" in raw_dict:
        out["auto_update_check"] = bool(raw_dict["auto_update_check"])
    else:
        changed = True

    if "repo_url" in raw_dict and isinstance(raw_dict["repo_url"], str) and raw_dict["repo_url"].strip():
        out["repo_url"] = raw_dict["repo_url"].strip()
    elif "repo_url" in raw_dict:
        changed = True

    if "repo_branch" in raw_dict and isinstance(raw_dict["repo_branch"], str) and raw_dict["repo_branch"].strip():
        out["repo_branch"] = raw_dict["repo_branch"].strip()
    elif "repo_branch" in raw_dict:
        changed = True

    raw_pkts = raw_dict.get("packets")
    if not isinstance(raw_pkts, dict):
        raw_pkts = {}
        changed = True

    def_pkts = defaults.get("packets", {})
    for pid in ALL_PACKET_IDS:
        def_en = bool((def_pkts.get(pid) or {}).get("enabled", True))
        entry = raw_pkts.get(pid)
        if isinstance(entry, dict) and "enabled" in entry:
            en = bool(entry["enabled"])
        elif isinstance(entry, bool):
            en = bool(entry)
            changed = True
        else:
            en = def_en
            changed = True
        out["packets"][pid] = {"enabled": en}

    # Never allow zero enabled interfaces even on hand-edited JSON files.
    if not any(bool(out["packets"][iid]["enabled"]) for iid in INTERFACE_PACKET_IDS):
        fallback_iface = "CLI" if "CLI" in INTERFACE_PACKET_IDS else INTERFACE_PACKET_IDS[0]
        out["packets"][fallback_iface]["enabled"] = True
        changed = True

    return out, changed


def load_default_packet_config(root_dir: Optional[str] = None) -> Dict[str, Any]:
    """Load the tracked read-only `packet_config.defaults.json` template (pure stdlib)."""
    root = get_active_root_dir(root_dir)
    fallback = _fallback_default_packet_config()
    tmpl_path = packet_defaults_path_for(root)
    if not os.path.isfile(tmpl_path) and root != PROJECT_ROOT:
        proj_tmpl = packet_defaults_path_for(PROJECT_ROOT)
        if os.path.isfile(proj_tmpl):
            tmpl_path = proj_tmpl
    if os.path.isfile(tmpl_path):
        try:
            with open(tmpl_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            norm, _ = _normalize_packet_config(data, fallback)
            return norm
        except Exception:
            pass
    return fallback


def save_packet_config(cfg: Dict[str, Any], root_dir: Optional[str] = None) -> str:
    """Atomically write user `packet_config.json` outside tracked repo defaults."""
    root = get_active_root_dir(root_dir)
    defaults = load_default_packet_config(root)
    norm, _ = _normalize_packet_config(cfg, defaults)
    cfg_path = packet_config_path_for(root)
    cfg_dir = os.path.dirname(cfg_path)
    os.makedirs(cfg_dir, exist_ok=True)
    tmp_path = os.path.join(cfg_dir, f".packet_config_{os.getpid()}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(norm, fh, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, cfg_path)
    return cfg_path


def load_packet_config(root_dir: Optional[str] = None, *, create_if_missing: bool = True) -> Dict[str, Any]:
    """
    Load user `packet_config.json`, auto-initializing from the read-only defaults
    template when missing or corrupt.
    """
    root = get_active_root_dir(root_dir)
    defaults = load_default_packet_config(root)
    cfg_path = packet_config_path_for(root)
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            norm, changed = _normalize_packet_config(raw, defaults)
            if changed and create_if_missing:
                try:
                    save_packet_config(norm, root)
                except OSError:
                    pass
            return norm
        except Exception:
            pass

    if create_if_missing:
        try:
            save_packet_config(defaults, root)
        except OSError:
            pass
    return defaults


def is_packet_enabled_in_config(packet_id: str, root_dir: Optional[str] = None) -> bool:
    """Pure-stdlib check used at import/boot time before importing any packet module."""
    pid = str(packet_id or "").strip()
    if not pid:
        return False
    cfg = load_packet_config(root_dir, create_if_missing=False)
    pkts = cfg.get("packets", {})
    entry = pkts.get(pid)
    if isinstance(entry, dict):
        return bool(entry.get("enabled", True))
    return True


def is_packet_loaded_in_ram(packet_id: str) -> bool:
    """Return True if any module belonging to `packet_id` is currently imported in `sys.modules`."""
    spec = _BUILTIN_BY_ID.get(str(packet_id or "").strip())
    if not spec:
        return False
    prefixes = tuple(str(p) for p in spec.get("module_prefixes", ()) if p)
    if not prefixes:
        return False
    loaded = tuple(sys.modules.keys())
    for mod_name in loaded:
        for pref in prefixes:
            if mod_name == pref or mod_name.startswith(pref + "."):
                return True
    return False


def get_available_ram_mb(
    *,
    simulated_mb: Optional[float] = None,
    meminfo_path: str = "/proc/meminfo",
) -> Optional[float]:
    """
    Probe available physical RAM in MiB using pure stdlib:
      - Simulated override parameter or `REELY_SIMULATE_AVAIL_RAM_MB` env var (testing)
      - Linux `/proc/meminfo` (`MemAvailable`, fallback `MemFree + Buffers + Cached`)
      - Windows `ctypes` `GlobalMemoryStatusEx` (`ullAvailPhys`)
    """
    if simulated_mb is not None:
        return max(0.0, float(simulated_mb))

    env_sim = os.environ.get("REELY_SIMULATE_AVAIL_RAM_MB", "").strip()
    if env_sim:
        try:
            return max(0.0, float(env_sim))
        except ValueError:
            pass

    if sys.platform.startswith("linux") and os.path.isfile(meminfo_path):
        try:
            vals_kb: Dict[str, float] = {}
            with open(meminfo_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if ":" not in line:
                        continue
                    key, rest = line.split(":", 1)
                    parts = rest.strip().split()
                    if not parts:
                        continue
                    try:
                        vals_kb[key.strip()] = float(parts[0])
                    except ValueError:
                        continue
            if "MemAvailable" in vals_kb:
                return round(vals_kb["MemAvailable"] / 1024.0, 2)
            if "MemFree" in vals_kb:
                total_kb = (
                    vals_kb.get("MemFree", 0.0)
                    + vals_kb.get("Buffers", 0.0)
                    + vals_kb.get("Cached", 0.0)
                )
                return round(total_kb / 1024.0, 2)
        except OSError:
            pass

    if sys.platform == "win32":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            windll = getattr(ctypes, "windll", None)
            if windll is not None and windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return round(float(stat.ullAvailPhys) / (1024.0 * 1024.0), 2)
        except Exception:
            pass

    return None


def check_gui_ram_preflight(
    *,
    root_dir: Optional[str] = None,
    min_ram_mb: Optional[float] = None,
    available_ram_mb: Optional[float] = None,
    meminfo_path: str = "/proc/meminfo",
) -> Tuple[bool, Optional[float], float, str]:
    """
    Pure-stdlib pre-flight check deciding whether enough RAM is free to import/launch GUI.

    Returns `(ok, available_mb, threshold_mb, message)`.
    """
    threshold = DEFAULT_MIN_GUI_RAM_MB
    if min_ram_mb is not None:
        threshold = max(1.0, float(min_ram_mb))
    else:
        env_min = os.environ.get("REELY_MIN_GUI_RAM_MB", "").strip()
        if env_min:
            try:
                threshold = max(1.0, float(env_min))
            except ValueError:
                pass
        else:
            cfg = load_packet_config(root_dir, create_if_missing=False)
            try:
                threshold = max(1.0, float(cfg.get("min_gui_ram_mb", DEFAULT_MIN_GUI_RAM_MB)))
            except (TypeError, ValueError):
                threshold = DEFAULT_MIN_GUI_RAM_MB

    avail = get_available_ram_mb(simulated_mb=available_ram_mb, meminfo_path=meminfo_path)
    if avail is None:
        return True, None, threshold, f"Available RAM unknown; proceeding with GUI check (threshold {threshold:.0f} MB)."
    if avail < threshold:
        return (
            False,
            avail,
            threshold,
            f"Low available RAM detected ({avail:.1f} MB free < {threshold:.0f} MB GUI minimum).",
        )
    return True, avail, threshold, f"RAM pre-flight OK ({avail:.1f} MB free >= {threshold:.0f} MB GUI minimum)."


@dataclass(frozen=True)
class PacketStatus:
    """Validation and runtime enable/load snapshot for a single Reely packet."""

    packet_id: str
    name: str
    status: str  # "installed" | "missing"
    installed: bool
    key_path: str
    key_present: bool
    key_valid: bool
    required_files: Tuple[str, ...]
    missing_files: Tuple[str, ...]
    views: Tuple[str, ...]
    categories: Tuple[str, ...]
    workspace_dirs: Tuple[str, ...]
    reason: str
    role: str = "feature"  # "feature" | "interface"
    enabled: bool = True
    active: bool = True
    module_prefixes: Tuple[str, ...] = ()
    loaded_in_ram: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.packet_id,
            "name": self.name,
            "role": self.role,
            "status": self.status,
            "installed": self.installed,
            "enabled": self.enabled,
            "active": self.active,
            "loaded_in_ram": self.loaded_in_ram,
            "module_prefixes": list(self.module_prefixes),
            "key_path": self.key_path,
            "key_present": self.key_present,
            "key_valid": self.key_valid,
            "required_files": list(self.required_files),
            "missing_files": list(self.missing_files),
            "views": list(self.views),
            "categories": list(self.categories),
            "workspace_dirs": list(self.workspace_dirs),
            "reason": self.reason,
        }


class PacketRegistry:
    """Pure-stdlib key scanner, enable/disable coordinator & Reely / Reely-Lite actuation."""

    def __init__(self, root_dir: str = PROJECT_ROOT, *, create_dirs: bool = False) -> None:
        self.root_dir: str = os.path.abspath(root_dir or PROJECT_ROOT)
        self.core_dir: str = os.path.join(self.root_dir, "Reely_Core")
        self._config: Dict[str, Any] = load_packet_config(self.root_dir, create_if_missing=True)
        self._statuses: Dict[str, PacketStatus] = {}
        self._view_to_packet: Dict[str, str] = {}
        self._category_to_packet: Dict[str, str] = {}
        self.rescan(create_dirs=create_dirs)

    def _scan_one(self, spec: Dict[str, Any]) -> PacketStatus:
        pid = str(spec["id"])
        role = str(spec.get("role", "feature"))
        builtin_core = bool(spec.get("builtin_core", False))
        default_name = str(spec["name"])
        default_req = tuple(str(x) for x in spec["required_files"])
        default_views = tuple(str(x) for x in spec["views"])
        default_cats = tuple(str(x) for x in spec.get("categories", ()))
        default_dirs = tuple(str(x) for x in spec["workspace_dirs"])
        mod_prefixes = tuple(str(x) for x in spec.get("module_prefixes", ()))
        enabled = bool(((self._config.get("packets") or {}).get(pid) or {}).get("enabled", True))
        loaded_in_ram = is_packet_loaded_in_ram(pid)

        if builtin_core:
            missing_core: list[str] = []
            for rel in default_req:
                safe_rel = _safe_rel_path(rel)
                if not safe_rel or not os.path.isfile(os.path.join(self.core_dir, safe_rel)):
                    missing_core.append(rel)
            installed = len(missing_core) == 0
            active = installed and enabled
            reason = (
                f"Built-in {role} packet ({'enabled' if enabled else 'disabled'})."
                if installed
                else f"Missing core {role} file(s): {', '.join(missing_core)}"
            )
            return PacketStatus(
                packet_id=pid,
                name=default_name,
                status="installed" if installed else "missing",
                installed=installed,
                key_path=packet_config_path_for(self.root_dir),
                key_present=True,
                key_valid=True,
                required_files=default_req,
                missing_files=tuple(missing_core),
                views=default_views,
                categories=default_cats,
                workspace_dirs=default_dirs,
                reason=reason,
                role=role,
                enabled=enabled,
                active=active,
                module_prefixes=mod_prefixes,
                loaded_in_ram=loaded_in_ram,
            )

        pkt_dir = os.path.join(self.core_dir, pid)
        key_path = os.path.join(pkt_dir, "packet.json")

        if not os.path.isdir(pkt_dir):
            return PacketStatus(
                packet_id=pid,
                name=default_name,
                status="missing",
                installed=False,
                key_path=key_path,
                key_present=False,
                key_valid=False,
                required_files=default_req,
                missing_files=default_req,
                views=default_views,
                categories=default_cats,
                workspace_dirs=default_dirs,
                reason=f"Packet folder 'Reely_Core/{pid}/' is missing.",
                role=role,
                enabled=enabled,
                active=False,
                module_prefixes=mod_prefixes,
                loaded_in_ram=loaded_in_ram,
            )

        if not os.path.isfile(key_path):
            return PacketStatus(
                packet_id=pid,
                name=default_name,
                status="missing",
                installed=False,
                key_path=key_path,
                key_present=False,
                key_valid=False,
                required_files=default_req,
                missing_files=default_req,
                views=default_views,
                categories=default_cats,
                workspace_dirs=default_dirs,
                reason=f"Missing packet key 'Reely_Core/{pid}/packet.json'.",
                role=role,
                enabled=enabled,
                active=False,
                module_prefixes=mod_prefixes,
                loaded_in_ram=loaded_in_ram,
            )

        try:
            with open(key_path, "r", encoding="utf-8") as fh:
                manifest = json.load(fh)
        except Exception as exc:
            return PacketStatus(
                packet_id=pid,
                name=default_name,
                status="missing",
                installed=False,
                key_path=key_path,
                key_present=True,
                key_valid=False,
                required_files=default_req,
                missing_files=default_req,
                views=default_views,
                categories=default_cats,
                workspace_dirs=default_dirs,
                reason=f"Unreadable packet.json ({exc}).",
                role=role,
                enabled=enabled,
                active=False,
                module_prefixes=mod_prefixes,
                loaded_in_ram=loaded_in_ram,
            )

        if not isinstance(manifest, dict) or str(manifest.get("id") or "").strip() != pid:
            return PacketStatus(
                packet_id=pid,
                name=default_name,
                status="missing",
                installed=False,
                key_path=key_path,
                key_present=True,
                key_valid=False,
                required_files=default_req,
                missing_files=default_req,
                views=default_views,
                categories=default_cats,
                workspace_dirs=default_dirs,
                reason=f"Invalid packet.json id (expected '{pid}').",
                role=role,
                enabled=enabled,
                active=False,
                module_prefixes=mod_prefixes,
                loaded_in_ram=loaded_in_ram,
            )

        name = str(manifest.get("name") or default_name).strip() or default_name
        raw_req = manifest.get("required_files")
        if not isinstance(raw_req, (list, tuple)) or not raw_req:
            return PacketStatus(
                packet_id=pid,
                name=name,
                status="missing",
                installed=False,
                key_path=key_path,
                key_present=True,
                key_valid=False,
                required_files=default_req,
                missing_files=default_req,
                views=default_views,
                categories=default_cats,
                workspace_dirs=default_dirs,
                reason="Invalid packet.json: 'required_files' must be a non-empty list.",
                role=role,
                enabled=enabled,
                active=False,
                module_prefixes=mod_prefixes,
                loaded_in_ram=loaded_in_ram,
            )

        req_files = tuple(str(x).strip() for x in raw_req if str(x or "").strip())
        if not req_files:
            return PacketStatus(
                packet_id=pid,
                name=name,
                status="missing",
                installed=False,
                key_path=key_path,
                key_present=True,
                key_valid=False,
                required_files=default_req,
                missing_files=default_req,
                views=default_views,
                categories=default_cats,
                workspace_dirs=default_dirs,
                reason="Invalid packet.json: no valid entries in 'required_files'.",
                role=role,
                enabled=enabled,
                active=False,
                module_prefixes=mod_prefixes,
                loaded_in_ram=loaded_in_ram,
            )

        views = _str_tuple(manifest.get("views"), default_views)
        categories = _str_tuple(manifest.get("categories"), default_cats) if "categories" in manifest else default_cats
        ws_dirs = _str_tuple(manifest.get("workspace_dirs"), ()) if isinstance(manifest.get("workspace_dirs"), (list, tuple)) else default_dirs

        missing: list[str] = []
        for rel in req_files:
            safe_rel = _safe_rel_path(rel)
            if not safe_rel or not os.path.isfile(os.path.join(pkt_dir, safe_rel)):
                missing.append(rel)

        installed = len(missing) == 0
        active = installed and enabled
        if not installed:
            reason = f"Missing required file(s): {', '.join(missing)}"
        elif enabled:
            reason = f"Validated {len(req_files)} required file(s) via packet.json (enabled)."
        else:
            reason = f"Installed via packet.json, currently disabled in packet_config.json."
        return PacketStatus(
            packet_id=pid,
            name=name,
            status="installed" if installed else "missing",
            installed=installed,
            key_path=key_path,
            key_present=True,
            key_valid=True,
            required_files=req_files,
            missing_files=tuple(missing),
            views=views,
            categories=categories,
            workspace_dirs=ws_dirs,
            reason=reason,
            role=role,
            enabled=enabled,
            active=active,
            module_prefixes=mod_prefixes,
            loaded_in_ram=loaded_in_ram,
        )

    def rescan(self, create_dirs: bool = True) -> Dict[str, PacketStatus]:
        """Re-scan all packet keys + user config on disk and refresh view/edition mappings."""
        self._config = load_packet_config(self.root_dir, create_if_missing=True)
        new_statuses: Dict[str, PacketStatus] = {}
        new_view_map: Dict[str, str] = {}
        new_cat_map: Dict[str, str] = {}

        for pid in ALL_PACKET_IDS:
            spec = _BUILTIN_BY_ID[pid]
            st = self._scan_one(spec)
            new_statuses[pid] = st
            for view_key in st.views:
                new_view_map[view_key] = pid
            for cat_key in st.categories:
                new_cat_map[cat_key] = pid

        self._statuses = new_statuses
        self._view_to_packet = new_view_map
        self._category_to_packet = new_cat_map

        if create_dirs:
            self.ensure_installed_workspace_dirs()

        return dict(self._statuses)

    def get_status(self, packet_id: str) -> Optional[PacketStatus]:
        return self._statuses.get(str(packet_id))

    def all_statuses(self) -> Tuple[PacketStatus, ...]:
        return tuple(self._statuses[pid] for pid in ALL_PACKET_IDS if pid in self._statuses)

    def interface_statuses(self) -> Tuple[PacketStatus, ...]:
        return tuple(self._statuses[pid] for pid in INTERFACE_PACKET_IDS if pid in self._statuses)

    def feature_statuses(self) -> Tuple[PacketStatus, ...]:
        return tuple(self._statuses[pid] for pid in FEATURE_PACKET_IDS if pid in self._statuses)

    def installed_packet_ids(self) -> Tuple[str, ...]:
        return tuple(pid for pid in FEATURE_PACKET_IDS if self.is_installed(pid))

    def missing_packet_ids(self) -> Tuple[str, ...]:
        return tuple(pid for pid in FEATURE_PACKET_IDS if not self.is_installed(pid))

    def active_packet_ids(self) -> Tuple[str, ...]:
        return tuple(pid for pid in FEATURE_PACKET_IDS if self.is_active(pid))

    def disabled_packet_ids(self) -> Tuple[str, ...]:
        return tuple(pid for pid in ALL_PACKET_IDS if not self.is_enabled(pid))

    def enabled_interface_ids(self) -> Tuple[str, ...]:
        return tuple(pid for pid in INTERFACE_PACKET_IDS if self.is_enabled(pid) and self.is_installed(pid))

    def is_installed(self, packet_id: str) -> bool:
        st = self._statuses.get(str(packet_id))
        return bool(st and st.installed)

    def is_enabled(self, packet_id: str) -> bool:
        st = self._statuses.get(str(packet_id))
        return bool(st and st.enabled)

    def is_active(self, packet_id: str) -> bool:
        """Return True iff `packet_id` is both installed on disk and enabled in config."""
        st = self._statuses.get(str(packet_id))
        return bool(st and st.installed and st.enabled)

    def can_disable_packet(self, packet_id: str) -> Tuple[bool, str]:
        """
        Enforce interface lockout guard: refuse disabling any `role="interface"`
        packet if it is the last remaining enabled interface.
        """
        pid = str(packet_id or "").strip()
        st = self._statuses.get(pid)
        if st is None:
            return False, f"Unknown packet '{pid}'."
        if st.role != "interface":
            return True, ""
        if not st.enabled:
            return True, ""
        other_enabled = [
            iid
            for iid in INTERFACE_PACKET_IDS
            if iid != pid and self.is_enabled(iid) and self.is_installed(iid)
        ]
        if not other_enabled:
            return (
                False,
                f"Cannot disable '{pid}': at least one interface packet (GUI or CLI) must remain enabled.",
            )
        return True, ""

    def set_packet_enabled(
        self,
        packet_id: str,
        enabled: bool,
        *,
        save: bool = True,
        raise_on_lockout: bool = True,
    ) -> Dict[str, Any]:
        """Enable or disable `packet_id`, persisting user config and enforcing interface lockout."""
        pid = str(packet_id or "").strip()
        if pid not in _BUILTIN_BY_ID:
            raise ValueError(f"Unknown packet '{pid}'.")

        target_enabled = bool(enabled)
        if not target_enabled:
            allowed, lockout_reason = self.can_disable_packet(pid)
            if not allowed:
                if raise_on_lockout:
                    raise PacketLockoutError(lockout_reason)
                return {
                    "ok": False,
                    "locked_out": True,
                    "packet_id": pid,
                    "enabled": self.is_enabled(pid),
                    "active": self.is_active(pid),
                    "restart_required": False,
                    "loaded_in_ram": is_packet_loaded_in_ram(pid),
                    "message": lockout_reason,
                }

        cfg = dict(self._config)
        pkts = dict(cfg.get("packets") or {})
        pkts[pid] = {"enabled": target_enabled}
        cfg["packets"] = pkts
        if save:
            save_packet_config(cfg, self.root_dir)
        self._config = cfg
        self.rescan(create_dirs=bool(target_enabled))

        loaded_ram = is_packet_loaded_in_ram(pid)
        restart_required = bool((not target_enabled) and loaded_ram)
        state_word = "enabled" if target_enabled else "disabled"
        msg = f"Packet '{pid}' {state_word}."
        if restart_required:
            msg += " Restart Reely to unload already-imported modules from RAM."
        elif not target_enabled:
            msg += " Zero modules will load at next boot (0 bytes RAM)."

        return {
            "ok": True,
            "locked_out": False,
            "packet_id": pid,
            "enabled": self.is_enabled(pid),
            "active": self.is_active(pid),
            "restart_required": restart_required,
            "loaded_in_ram": loaded_ram,
            "message": msg,
        }

    @property
    def installed_count(self) -> int:
        return sum(1 for pid in FEATURE_PACKET_IDS if self.is_installed(pid))

    @property
    def active_count(self) -> int:
        return sum(1 for pid in FEATURE_PACKET_IDS if self.is_active(pid))

    @property
    def total_count(self) -> int:
        return len(FEATURE_PACKET_IDS)

    @property
    def all_installed(self) -> bool:
        return self.total_count > 0 and self.installed_count == self.total_count

    @property
    def is_lite(self) -> bool:
        return not self.all_installed

    @property
    def edition_name(self) -> str:
        return "Reely" if self.all_installed else "Reely-Lite"

    @property
    def edition_badge_text(self) -> str:
        if self.all_installed:
            return "Edition: Reely (All Packets Active)"
        return f"Edition: Reely-Lite ({self.installed_count}/{self.total_count} Packets Active)"

    def installed_workspace_dirs(self) -> Tuple[str, ...]:
        """Return workspace folder paths belonging to verified installed feature packets."""
        seen: list[str] = []
        for pid in FEATURE_PACKET_IDS:
            st = self._statuses.get(pid)
            if not st or not st.installed:
                continue
            for rel in st.workspace_dirs:
                safe_rel = _safe_rel_path(rel)
                if not safe_rel:
                    continue
                full = os.path.join(self.root_dir, safe_rel)
                if full not in seen:
                    seen.append(full)
        return tuple(seen)

    def active_workspace_dirs(self) -> Tuple[str, ...]:
        """Return workspace folder paths belonging to installed AND enabled feature packets."""
        seen: list[str] = []
        for pid in FEATURE_PACKET_IDS:
            st = self._statuses.get(pid)
            if not st or not (st.installed and st.enabled):
                continue
            for rel in st.workspace_dirs:
                safe_rel = _safe_rel_path(rel)
                if not safe_rel:
                    continue
                full = os.path.join(self.root_dir, safe_rel)
                if full not in seen:
                    seen.append(full)
        return tuple(seen)

    def ensure_installed_workspace_dirs(self) -> Tuple[str, ...]:
        """Create workspace directories owned by active (installed + enabled) packets."""
        dirs = self.active_workspace_dirs()
        for path in dirs:
            try:
                os.makedirs(path, exist_ok=True)
            except OSError:
                pass
        return dirs

    def packet_for_view(self, view_key: str) -> Optional[str]:
        return self._view_to_packet.get(str(view_key or "").strip())

    def packet_for_category(self, category_key: str) -> Optional[str]:
        return self._category_to_packet.get(str(category_key or "").strip())

    def is_view_locked(self, view_key: str) -> bool:
        pid = self.packet_for_view(view_key)
        return bool(pid and not self.is_active(pid))

    def is_category_locked(self, category_key: str) -> bool:
        pid = self.packet_for_category(category_key)
        return bool(pid and not self.is_active(pid))

    def install_packet(
        self,
        packet_id: str,
        handler: Optional[Callable[[str], Any]] = None,
    ) -> Dict[str, Any]:
        """Extensibility hook to install/verify a packet and rescan active keys."""
        pid = str(packet_id or "").strip()
        if pid not in _BUILTIN_BY_ID:
            return {
                "ok": False,
                "deferred": False,
                "installed": False,
                "packet_id": pid,
                "status": "missing",
                "edition_name": self.edition_name,
                "message": f"Unknown packet '{pid}'.",
            }

        self.rescan(create_dirs=True)
        if self.is_installed(pid):
            return {
                "ok": True,
                "deferred": False,
                "installed": True,
                "packet_id": pid,
                "status": "installed",
                "edition_name": self.edition_name,
                "message": f"Packet '{pid}' key validated and active.",
            }

        if handler is not None:
            handler_res = handler(pid)
            self.rescan(create_dirs=True)
            now_installed = self.is_installed(pid)
            return {
                "ok": bool(now_installed),
                "deferred": not now_installed,
                "installed": now_installed,
                "packet_id": pid,
                "status": "installed" if now_installed else "missing",
                "edition_name": self.edition_name,
                "handler_result": handler_res,
                "message": (
                    f"Packet '{pid}' installed and unlocked."
                    if now_installed
                    else f"Packet '{pid}' install handler finished, but key is still missing."
                ),
            }

        return {
            "ok": False,
            "deferred": True,
            "installed": False,
            "packet_id": pid,
            "status": "missing",
            "edition_name": self.edition_name,
            "message": (
                f"Packet '{pid}' key is missing locally; remote GitHub packet installation "
                "will be connected in the next update."
            ),
        }

    def is_auto_update_enabled(self) -> bool:
        """Return whether startup commit-SHA update checking is enabled in user config."""
        return bool(self._config.get("auto_update_check", True))

    def set_auto_update_enabled(self, enabled: bool, *, save: bool = True) -> Dict[str, Any]:
        """Persist the user's Auto-Update toggle setting into `packet_config.json`."""
        cfg = dict(self._config)
        cfg["auto_update_check"] = bool(enabled)
        if save:
            save_packet_config(cfg, self.root_dir)
            self._config = load_packet_config(self.root_dir, create_if_missing=False)
        else:
            self._config = cfg
        state = self.is_auto_update_enabled()
        return {
            "ok": True,
            "auto_update_check": state,
            "message": f"Auto-update check {'enabled' if state else 'disabled'}.",
        }

    def get_update_settings(self) -> Dict[str, Any]:
        """Return persisted update settings and resolved local repository metadata."""
        return {
            "auto_update_check": self.is_auto_update_enabled(),
            "repo_url": str(self._config.get("repo_url") or DEFAULT_REPO_URL),
            "repo_branch": str(self._config.get("repo_branch") or DEFAULT_REPO_BRANCH),
            "resolved_repo_url": resolve_repo_url(self.root_dir),
            "local_sha": get_local_commit_sha(self.root_dir),
            "is_git_repo": os.path.exists(os.path.join(self.root_dir, ".git")),
        }

    def check_for_updates(
        self,
        *,
        branch: Optional[str] = None,
        timeout: float = 4.0,
        urlopen_fn: Optional[Callable[..., Any]] = None,
        git_runner: Optional[Callable[..., Any]] = None,
    ) -> Dict[str, Any]:
        """Check GitHub commit SHA against this installation using pure stdlib."""
        return check_for_updates(
            self.root_dir,
            branch=branch,
            timeout=timeout,
            urlopen_fn=urlopen_fn,
            git_runner=git_runner,
        )

    def apply_update(
        self,
        *,
        force: bool = False,
        branch: Optional[str] = None,
        timeout: float = 15.0,
        urlopen_fn: Optional[Callable[..., Any]] = None,
        git_runner: Optional[Callable[..., Any]] = None,
    ) -> Dict[str, Any]:
        """Apply a commit-SHA verified update (refusing if the git tree is dirty)."""
        res = apply_update(
            self.root_dir,
            force=force,
            branch=branch,
            timeout=timeout,
            urlopen_fn=urlopen_fn,
            git_runner=git_runner,
        )
        if res.get("updated"):
            self.rescan(create_dirs=False)
        return res

    def summary_dict(self) -> Dict[str, Any]:
        return {
            "root_dir": self.root_dir,
            "config_path": packet_config_path_for(self.root_dir),
            "min_gui_ram_mb": float(self._config.get("min_gui_ram_mb", DEFAULT_MIN_GUI_RAM_MB)),
            "auto_update_check": self.is_auto_update_enabled(),
            "repo_url": str(self._config.get("repo_url") or DEFAULT_REPO_URL),
            "repo_branch": str(self._config.get("repo_branch") or DEFAULT_REPO_BRANCH),
            "edition_name": self.edition_name,
            "is_lite": self.is_lite,
            "edition_badge_text": self.edition_badge_text,
            "installed_count": self.installed_count,
            "active_count": self.active_count,
            "total_count": self.total_count,
            "installed_packets": list(self.installed_packet_ids()),
            "missing_packets": list(self.missing_packet_ids()),
            "active_packets": list(self.active_packet_ids()),
            "disabled_packets": list(self.disabled_packet_ids()),
            "enabled_interfaces": list(self.enabled_interface_ids()),
            "packets": {pid: st.to_dict() for pid, st in self._statuses.items()},
        }


def _run_git_cmd(
    args: List[str],
    cwd: str,
    *,
    git_runner: Optional[Callable[[List[str], str], Tuple[int, str, str]]] = None,
    timeout: float = 15.0,
) -> Tuple[int, str, str]:
    """Run a git command cleanly via optional test runner or subprocess."""
    cmd = ["git", "-C", cwd, *args]
    if git_runner is not None:
        return git_runner(cmd, cwd)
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


def parse_github_owner_repo(repo_url: str) -> Optional[Tuple[str, str]]:
    """Extract `(owner, repo)` from HTTPS or SSH GitHub URLs."""
    raw = str(repo_url or "").strip()
    if not raw:
        return None
    m = re.match(
        r"^(?:https?://(?:www\.)?github\.com/|ssh://git@github\.com/|git@github\.com:)([^/\s]+)/([^/\s]+?)(?:\.git)?/?$",
        raw,
        flags=re.IGNORECASE,
    )
    if not m:
        return None
    owner, repo = m.group(1).strip(), m.group(2).strip()
    if not owner or not repo or owner in (".", "..") or repo in (".", ".."):
        return None
    return owner, repo


def resolve_repo_url(
    root_dir: Optional[str] = None,
    *,
    git_runner: Optional[Callable[[List[str], str], Tuple[int, str, str]]] = None,
) -> str:
    """Resolve upstream repository URL from `git remote`, user config, or default URL."""
    root = get_active_root_dir(root_dir)
    if os.path.exists(os.path.join(root, ".git")):
        rc, out, _err = _run_git_cmd(["remote", "get-url", "origin"], root, git_runner=git_runner, timeout=4.0)
        if rc == 0 and out.strip():
            return out.strip()
    cfg = load_packet_config(root, create_if_missing=False)
    cfg_url = str(cfg.get("repo_url") or "").strip()
    return cfg_url or DEFAULT_REPO_URL


def get_local_commit_sha(
    root_dir: Optional[str] = None,
    *,
    git_runner: Optional[Callable[[List[str], str], Tuple[int, str, str]]] = None,
) -> Optional[str]:
    """Read local commit SHA from `git rev-parse HEAD` or standalone `.reely_version` (never mtimes)."""
    root = get_active_root_dir(root_dir)
    if os.path.exists(os.path.join(root, ".git")):
        rc, out, _err = _run_git_cmd(["rev-parse", "HEAD"], root, git_runner=git_runner, timeout=4.0)
        cand = out.strip().splitlines()[0].strip() if rc == 0 and out.strip() else ""
        if _SHA_HEX_RE.match(cand):
            return cand.lower()

    ver_path = os.path.join(root, VERSION_FILE_NAME)
    if os.path.isfile(ver_path):
        try:
            with open(ver_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    cand = line.strip()
                    if cand and _SHA_HEX_RE.match(cand):
                        return cand.lower()
        except OSError:
            pass
    return None


def is_git_working_tree_dirty(
    root_dir: Optional[str] = None,
    *,
    git_runner: Optional[Callable[[List[str], str], Tuple[int, str, str]]] = None,
) -> Tuple[bool, List[str]]:
    """Return `(is_dirty, changed_entries)` for git checkouts (ignoring `.reely_version`)."""
    root = get_active_root_dir(root_dir)
    if not os.path.exists(os.path.join(root, ".git")):
        return False, []
    cmd = ["git", "-C", root, "status", "--porcelain"]
    if git_runner is not None:
        rc, stdout_raw, stderr_raw = git_runner(cmd, root)
    else:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=8.0)
            rc, stdout_raw, stderr_raw = proc.returncode, (proc.stdout or ""), (proc.stderr or "")
        except (OSError, subprocess.SubprocessError) as exc:
            return True, [f"git status failed: {exc}"]
    if rc != 0:
        detail = stderr_raw.strip() or "git status failed"
        return True, [detail]
    entries: List[str] = []
    for raw_line in stdout_raw.splitlines():
        if not raw_line.strip():
            continue
        rel = raw_line[3:].strip().strip('"') if len(raw_line) > 3 else raw_line.strip()
        if rel == VERSION_FILE_NAME:
            continue
        entries.append(raw_line.rstrip())
    return (len(entries) > 0), entries


def fetch_remote_latest_commit(
    repo_url: str,
    branch: str = DEFAULT_REPO_BRANCH,
    *,
    timeout: float = 4.0,
    urlopen_fn: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Query the GitHub commits API for the latest commit SHA on `branch` (pure stdlib)."""
    parsed = parse_github_owner_repo(repo_url)
    use_branch = str(branch or DEFAULT_REPO_BRANCH).strip() or DEFAULT_REPO_BRANCH
    if parsed is None:
        return {
            "ok": False,
            "offline": False,
            "status": "error",
            "repo_url": repo_url,
            "branch": use_branch,
            "message": f"Unsupported or non-GitHub repository URL: {repo_url!r}",
        }

    owner, repo = parsed
    api_url = f"https://api.github.com/repos/{owner}/{repo}/commits/{use_branch}"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Reely-PacketManager",
        },
    )
    opener = urlopen_fn or urllib.request.urlopen
    try:
        with opener(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "offline": False,
            "status": "error",
            "http_status": int(getattr(exc, "code", 0) or 0),
            "repo_url": repo_url,
            "branch": use_branch,
            "message": f"GitHub API HTTP {getattr(exc, 'code', '?')}: {getattr(exc, 'reason', exc)}",
        }
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {
            "ok": False,
            "offline": True,
            "status": "offline",
            "repo_url": repo_url,
            "branch": use_branch,
            "message": f"Offline or remote unreachable ({exc}).",
        }
    except Exception as exc:
        return {
            "ok": False,
            "offline": False,
            "status": "error",
            "repo_url": repo_url,
            "branch": use_branch,
            "message": f"Failed to parse GitHub API commit response: {exc}",
        }

    sha = str(payload.get("sha") or "").strip().lower() if isinstance(payload, dict) else ""
    if not _SHA_HEX_RE.match(sha):
        return {
            "ok": False,
            "offline": False,
            "status": "error",
            "repo_url": repo_url,
            "branch": use_branch,
            "message": "GitHub API response did not include a valid commit SHA.",
        }

    commit_obj = payload.get("commit") if isinstance(payload.get("commit"), dict) else {}
    raw_msg = str(commit_obj.get("message") or "").strip()
    first_line = raw_msg.splitlines()[0].strip() if raw_msg else ""
    committer = commit_obj.get("committer") if isinstance(commit_obj.get("committer"), dict) else {}
    author = commit_obj.get("author") if isinstance(commit_obj.get("author"), dict) else {}
    commit_date = str(committer.get("date") or author.get("date") or "").strip()

    return {
        "ok": True,
        "offline": False,
        "status": "fetched",
        "owner": owner,
        "repo": repo,
        "repo_url": repo_url,
        "branch": use_branch,
        "sha": sha,
        "short_sha": sha[:7],
        "commit_message": first_line,
        "commit_date": commit_date,
        "html_url": str(payload.get("html_url") or ""),
        "message": f"Latest upstream commit {sha[:7]} on {use_branch}.",
    }


def _shas_match(local_sha: Optional[str], remote_sha: Optional[str]) -> bool:
    """Compare commit SHAs (allowing 7+ char prefix match for standalone version files)."""
    loc = str(local_sha or "").strip().lower()
    rem = str(remote_sha or "").strip().lower()
    if not loc or not rem:
        return False
    if loc == rem:
        return True
    if len(loc) >= 7 and rem.startswith(loc):
        return True
    if len(rem) >= 7 and loc.startswith(rem):
        return True
    return False


def check_for_updates(
    root_dir: Optional[str] = None,
    *,
    branch: Optional[str] = None,
    timeout: float = 4.0,
    urlopen_fn: Optional[Callable[..., Any]] = None,
    git_runner: Optional[Callable[[List[str], str], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Compare local commit SHA against upstream GitHub commit SHA without touching mtimes."""
    root = get_active_root_dir(root_dir)
    cfg = load_packet_config(root, create_if_missing=False)
    use_branch = str(branch or cfg.get("repo_branch") or DEFAULT_REPO_BRANCH).strip() or DEFAULT_REPO_BRANCH
    repo_url = resolve_repo_url(root, git_runner=git_runner)
    is_git = os.path.exists(os.path.join(root, ".git"))
    local_sha = get_local_commit_sha(root, git_runner=git_runner)
    dirty, dirty_files = is_git_working_tree_dirty(root, git_runner=git_runner) if is_git else (False, [])

    remote = fetch_remote_latest_commit(
        repo_url,
        use_branch,
        timeout=timeout,
        urlopen_fn=urlopen_fn,
    )
    local_short = local_sha[:7] if local_sha else "unknown"
    if not remote.get("ok"):
        return {
            "ok": False,
            "offline": bool(remote.get("offline", False)),
            "status": str(remote.get("status") or "error"),
            "update_available": False,
            "local_sha": local_sha,
            "remote_sha": None,
            "local_short": local_short,
            "remote_short": None,
            "commit_message": "",
            "repo_url": repo_url,
            "branch": use_branch,
            "dirty": dirty,
            "dirty_files": dirty_files,
            "is_git_repo": is_git,
            "message": str(remote.get("message") or "Update check failed."),
        }

    remote_sha = str(remote["sha"])
    remote_short = remote_sha[:7]
    same = _shas_match(local_sha, remote_sha)
    status = "up_to_date" if same else "update_available"
    if same:
        msg = f"Up to date ({remote_short} on {use_branch})."
    elif local_sha:
        msg = f"Update available: {local_short} -> {remote_short} ({remote.get('commit_message') or use_branch})."
    else:
        msg = f"Update available: upstream {remote_short} ({remote.get('commit_message') or use_branch})."

    return {
        "ok": True,
        "offline": False,
        "status": status,
        "update_available": not same,
        "local_sha": local_sha,
        "remote_sha": remote_sha,
        "local_short": local_short,
        "remote_short": remote_short,
        "commit_message": str(remote.get("commit_message") or ""),
        "commit_date": str(remote.get("commit_date") or ""),
        "repo_url": repo_url,
        "branch": use_branch,
        "dirty": dirty,
        "dirty_files": dirty_files,
        "is_git_repo": is_git,
        "message": msg,
    }


def _is_protected_rel_path(rel_posix: str) -> bool:
    norm = rel_posix.strip("/")
    if not norm:
        return False
    for pref in _PROTECTED_UPDATE_PREFIXES:
        if norm == pref or norm.startswith(pref + "/"):
            return True
    return False


def apply_update(
    root_dir: Optional[str] = None,
    *,
    force: bool = False,
    branch: Optional[str] = None,
    timeout: float = 15.0,
    urlopen_fn: Optional[Callable[..., Any]] = None,
    git_runner: Optional[Callable[[List[str], str], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """
    Update Reely to upstream commit SHA using `git pull`/`reset` (for clean git repos)
    or a pure-stdlib zipball download (for standalone installs).

    Refuses immediately (even with `force=True`) if the git working tree has
    uncommitted local edits.
    """
    root = get_active_root_dir(root_dir)
    is_git = os.path.exists(os.path.join(root, ".git"))
    cfg = load_packet_config(root, create_if_missing=False)
    use_branch = str(branch or cfg.get("repo_branch") or DEFAULT_REPO_BRANCH).strip() or DEFAULT_REPO_BRANCH
    repo_url = resolve_repo_url(root, git_runner=git_runner)

    if is_git:
        dirty, dirty_files = is_git_working_tree_dirty(root, git_runner=git_runner)
        if dirty:
            return {
                "ok": False,
                "updated": False,
                "offline": False,
                "status": "dirty",
                "dirty": True,
                "dirty_files": dirty_files,
                "local_sha": get_local_commit_sha(root, git_runner=git_runner),
                "remote_sha": None,
                "is_git_repo": True,
                "restart_required": False,
                "message": (
                    "Update refused: uncommitted local changes detected in working tree. "
                    "Commit or stash your changes before updating."
                ),
            }

    chk = check_for_updates(
        root,
        branch=use_branch,
        timeout=timeout,
        urlopen_fn=urlopen_fn,
        git_runner=git_runner,
    )
    if not chk.get("ok"):
        out = dict(chk)
        out["updated"] = False
        out["restart_required"] = False
        return out

    remote_sha = str(chk["remote_sha"])
    if not force and not chk.get("update_available"):
        out = dict(chk)
        out["updated"] = False
        out["restart_required"] = False
        return out

    if is_git:
        rc_fetch, _out_f, err_f = _run_git_cmd(
            ["fetch", "origin", use_branch],
            root,
            git_runner=git_runner,
            timeout=timeout,
        )
        if rc_fetch != 0:
            return {
                "ok": False,
                "updated": False,
                "offline": False,
                "status": "error",
                "dirty": False,
                "dirty_files": [],
                "local_sha": chk.get("local_sha"),
                "remote_sha": remote_sha,
                "is_git_repo": True,
                "restart_required": False,
                "message": f"git fetch origin {use_branch} failed: {err_f or 'unknown error'}",
            }
        git_op = ["reset", "--hard", f"origin/{use_branch}"] if force else ["pull", "--ff-only", "origin", use_branch]
        rc_up, _out_u, err_u = _run_git_cmd(
            git_op,
            root,
            git_runner=git_runner,
            timeout=timeout,
        )
        if rc_up != 0:
            return {
                "ok": False,
                "updated": False,
                "offline": False,
                "status": "error",
                "dirty": False,
                "dirty_files": [],
                "local_sha": get_local_commit_sha(root, git_runner=git_runner),
                "remote_sha": remote_sha,
                "is_git_repo": True,
                "restart_required": False,
                "message": f"git {'reset' if force else 'pull'} failed: {err_u or 'unknown error'}",
            }
        new_sha = get_local_commit_sha(root, git_runner=git_runner) or remote_sha
        return {
            "ok": True,
            "updated": True,
            "offline": False,
            "status": "updated",
            "dirty": False,
            "dirty_files": [],
            "local_sha": new_sha,
            "remote_sha": remote_sha,
            "local_short": new_sha[:7],
            "remote_short": remote_sha[:7],
            "repo_url": repo_url,
            "branch": use_branch,
            "is_git_repo": True,
            "restart_required": True,
            "message": f"Updated repository to {new_sha[:7]}. Restart Reely to reload updated modules.",
        }

    # Standalone (non-git) install: download zipball safely preserving user data
    parsed = parse_github_owner_repo(repo_url)
    if parsed is None:
        return {
            "ok": False,
            "updated": False,
            "offline": False,
            "status": "error",
            "dirty": False,
            "dirty_files": [],
            "local_sha": chk.get("local_sha"),
            "remote_sha": remote_sha,
            "is_git_repo": False,
            "restart_required": False,
            "message": f"Cannot download standalone update for non-GitHub URL: {repo_url!r}",
        }
    owner, repo = parsed
    zip_url = f"https://api.github.com/repos/{owner}/{repo}/zipball/{use_branch}"
    req = urllib.request.Request(
        zip_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Reely-PacketManager",
        },
    )
    opener = urlopen_fn or urllib.request.urlopen
    try:
        with opener(req, timeout=timeout) as resp:
            zip_bytes = resp.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {
            "ok": False,
            "updated": False,
            "offline": True,
            "status": "offline",
            "dirty": False,
            "dirty_files": [],
            "local_sha": chk.get("local_sha"),
            "remote_sha": remote_sha,
            "is_git_repo": False,
            "restart_required": False,
            "message": f"Offline or archive download failed ({exc}).",
        }

    with tempfile.TemporaryDirectory(prefix="reely_update_") as tmp_dir:
        zip_path = os.path.join(tmp_dir, "update.zip")
        with open(zip_path, "wb") as zfh:
            zfh.write(zip_bytes)
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = [info for info in zf.infolist() if not info.is_dir()]
            if not members:
                return {
                    "ok": False,
                    "updated": False,
                    "offline": False,
                    "status": "error",
                    "dirty": False,
                    "dirty_files": [],
                    "local_sha": chk.get("local_sha"),
                    "remote_sha": remote_sha,
                    "is_git_repo": False,
                    "restart_required": False,
                    "message": "Downloaded update archive is empty.",
                }
            first_parts = {m.filename.replace("\\", "/").split("/", 1)[0] for m in members if "/" in m.filename}
            strip_prefix = next(iter(first_parts)) + "/" if len(first_parts) == 1 else ""
            root_abs = os.path.abspath(root)
            real_root = os.path.realpath(root_abs)
            for info in members:
                raw_name = info.filename.replace("\\", "/")
                rel_posix = raw_name[len(strip_prefix):] if (strip_prefix and raw_name.startswith(strip_prefix)) else raw_name
                rel_posix = rel_posix.lstrip("/")
                if not rel_posix or _is_protected_rel_path(rel_posix):
                    continue
                safe_rel = _safe_rel_path(rel_posix)
                if not safe_rel:
                    continue
                dest = os.path.abspath(os.path.join(root_abs, safe_rel))
                if dest != root_abs and not dest.startswith(root_abs + os.sep):
                    continue
                dest_parent = os.path.dirname(dest)
                real_parent = os.path.realpath(dest_parent)
                if real_parent != real_root and not real_parent.startswith(real_root + os.sep):
                    continue
                if os.path.islink(dest):
                    continue
                os.makedirs(dest_parent, exist_ok=True)
                with zf.open(info, "r") as src_f, open(dest, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f)

    ver_path = os.path.join(root, VERSION_FILE_NAME)
    with open(ver_path, "w", encoding="utf-8") as vfh:
        vfh.write(remote_sha + "\n")

    return {
        "ok": True,
        "updated": True,
        "offline": False,
        "status": "updated",
        "dirty": False,
        "dirty_files": [],
        "local_sha": remote_sha,
        "remote_sha": remote_sha,
        "local_short": remote_sha[:7],
        "remote_short": remote_sha[:7],
        "repo_url": repo_url,
        "branch": use_branch,
        "is_git_repo": False,
        "restart_required": True,
        "message": f"Updated standalone install to {remote_sha[:7]}. Restart Reely to reload updated modules.",
    }


__all__ = [
    "ALL_PACKET_IDS",
    "BUILTIN_PACKET_CATALOG",
    "DEFAULT_MIN_GUI_RAM_MB",
    "DEFAULT_REPO_BRANCH",
    "DEFAULT_REPO_URL",
    "FEATURE_PACKET_IDS",
    "INTERFACE_PACKET_IDS",
    "KNOWN_PACKET_IDS",
    "PacketLockoutError",
    "PacketRegistry",
    "PacketStatus",
    "VERSION_FILE_NAME",
    "apply_update",
    "check_for_updates",
    "check_gui_ram_preflight",
    "fetch_remote_latest_commit",
    "get_active_root_dir",
    "get_available_ram_mb",
    "get_local_commit_sha",
    "is_git_working_tree_dirty",
    "is_packet_enabled_in_config",
    "is_packet_loaded_in_ram",
    "load_default_packet_config",
    "load_packet_config",
    "parse_github_owner_repo",
    "resolve_repo_url",
    "save_packet_config",
    "set_active_root_dir",
]
