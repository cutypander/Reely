"""Pure-stdlib modular packet key scanner & Reely / Reely-Lite edition registry.

Scans `Reely_Core/<PacketID>/packet.json` manifests, verifies all declared
`.py` module files are present inside each packet directory, computes the live
edition (`"Reely"` vs `"Reely-Lite"`), gates packet-owned `workspace_dirs`, and
exposes an `install_packet()` extensibility hook for future packet downloads.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from typing import Any, Callable, Dict, Optional, Tuple

from Reely_Core.core.paths import PROJECT_ROOT


KNOWN_PACKET_IDS: Tuple[str, ...] = (
    "Data_Archival",
    "Music",
    "NBSC_Plus",
    "Retro_Emu",
)

BUILTIN_PACKET_CATALOG: Tuple[Dict[str, Any], ...] = (
    {
        "id": "Data_Archival",
        "name": "Data_Archival",
        "required_files": ("__init__.py", "modem.py", "vault_tags.py"),
        "views": ("text_storage", "convert", "export_file", "decode"),
        "categories": ("cat_data",),
        "workspace_dirs": ("Convert", "Export", "Formatted"),
    },
    {
        "id": "Music",
        "name": "Music",
        "required_files": ("__init__.py", "sid_converter.py"),
        "views": ("music_trans",),
        "categories": (),
        "workspace_dirs": ("Convert/Music", "Export/Music", "Formatted/Music"),
    },
    {
        "id": "NBSC_Plus",
        "name": "NBSC_Plus",
        "required_files": ("__init__.py", "nbsc_protocol.py", "nbsc_codec.py", "nbsc_live.py"),
        "views": ("video_encode", "nbsc_live"),
        "categories": (),
        "workspace_dirs": ("Convert/Video", "Convert/Images", "Export/Videos", "Formatted/Video"),
    },
    {
        "id": "Retro_Emu",
        "name": "Retro_Emu",
        "required_files": ("__init__.py", "sid_emulator.py"),
        "views": ("sandbox", "games"),
        "categories": ("cat_retro",),
        "workspace_dirs": ("Export/Retro",),
    },
)

_BUILTIN_BY_ID: Dict[str, Dict[str, Any]] = {
    str(item["id"]): item for item in BUILTIN_PACKET_CATALOG
}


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


@dataclass(frozen=True)
class PacketStatus:
    """Validation snapshot for a single Reely feature packet."""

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

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.packet_id,
            "name": self.name,
            "status": self.status,
            "installed": self.installed,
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
    """Pure-stdlib key scanner and Reely / Reely-Lite actuation coordinator."""

    def __init__(self, root_dir: str = PROJECT_ROOT, *, create_dirs: bool = False) -> None:
        self.root_dir: str = os.path.abspath(root_dir or PROJECT_ROOT)
        self.core_dir: str = os.path.join(self.root_dir, "Reely_Core")
        self._statuses: Dict[str, PacketStatus] = {}
        self._view_to_packet: Dict[str, str] = {}
        self._category_to_packet: Dict[str, str] = {}
        self.rescan(create_dirs=create_dirs)

    def _scan_one(self, spec: Dict[str, Any]) -> PacketStatus:
        pid = str(spec["id"])
        default_name = str(spec["name"])
        default_req = tuple(str(x) for x in spec["required_files"])
        default_views = tuple(str(x) for x in spec["views"])
        default_cats = tuple(str(x) for x in spec.get("categories", ()))
        default_dirs = tuple(str(x) for x in spec["workspace_dirs"])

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
        reason = (
            f"Validated {len(req_files)} required file(s) via packet.json."
            if installed
            else f"Missing required file(s): {', '.join(missing)}"
        )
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
        )

    def rescan(self, create_dirs: bool = True) -> Dict[str, PacketStatus]:
        """Re-scan all known packet keys on disk and refresh view/edition mappings."""
        new_statuses: Dict[str, PacketStatus] = {}
        new_view_map: Dict[str, str] = {}
        new_cat_map: Dict[str, str] = {}

        for pid in KNOWN_PACKET_IDS:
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
        return tuple(self._statuses[pid] for pid in KNOWN_PACKET_IDS if pid in self._statuses)

    def installed_packet_ids(self) -> Tuple[str, ...]:
        return tuple(pid for pid in KNOWN_PACKET_IDS if self.is_installed(pid))

    def missing_packet_ids(self) -> Tuple[str, ...]:
        return tuple(pid for pid in KNOWN_PACKET_IDS if not self.is_installed(pid))

    def is_installed(self, packet_id: str) -> bool:
        st = self._statuses.get(str(packet_id))
        return bool(st and st.installed)

    @property
    def installed_count(self) -> int:
        return sum(1 for pid in KNOWN_PACKET_IDS if self.is_installed(pid))

    @property
    def total_count(self) -> int:
        return len(KNOWN_PACKET_IDS)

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
        """Return workspace folder paths belonging only to verified installed packets."""
        seen: list[str] = []
        for pid in KNOWN_PACKET_IDS:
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

    def ensure_installed_workspace_dirs(self) -> Tuple[str, ...]:
        """Create workspace directories owned by verified installed packets."""
        dirs = self.installed_workspace_dirs()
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
        return bool(pid and not self.is_installed(pid))

    def is_category_locked(self, category_key: str) -> bool:
        pid = self.packet_for_category(category_key)
        return bool(pid and not self.is_installed(pid))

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

    def summary_dict(self) -> Dict[str, Any]:
        return {
            "root_dir": self.root_dir,
            "edition_name": self.edition_name,
            "is_lite": self.is_lite,
            "edition_badge_text": self.edition_badge_text,
            "installed_count": self.installed_count,
            "total_count": self.total_count,
            "installed_packets": list(self.installed_packet_ids()),
            "missing_packets": list(self.missing_packet_ids()),
            "packets": {pid: st.to_dict() for pid, st in self._statuses.items()},
        }


__all__ = [
    "KNOWN_PACKET_IDS",
    "BUILTIN_PACKET_CATALOG",
    "PacketStatus",
    "PacketRegistry",
]
