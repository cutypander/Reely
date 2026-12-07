#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
optical_cd.py - Pure-Stdlib Red Book Optical CD-DA Reader, Eject & Ring Buffer
=============================================================================
Zero-dependency Red Book Audio (CD-DA) module using native OS ioctls:
  - Linux: `fcntl.ioctl` + `ctypes`/`struct` against `/dev/sr*`
  - Windows: `ctypes.windll.kernel32.DeviceIoControl` against `\\\\.\\X:`

Audio CDs are never filesystem-mounted. Pulls raw 2,352-byte Red Book frames
(588 stereo int16 samples/frame, 75 frames/s = 176.4 KB/s) into a bounded
high/low watermark RAM ring buffer with three power/resilience profiles:
  - `live` ("True Live"): ~1 MB cap, 0 retries, immediate silence dropout on read error/timeout
  - `quiet_cruise` ("Quiet Cruise"): 2x speed cap, ~3 MB cap, gentle trickle reads
  - `eco_burst` ("Discman ESP"): 6x speed cap, ~15 MB cap, burst-and-spin-down

Strictly pure Python stdlib at import time (never imports numpy/scipy/PIL).
"""

from __future__ import annotations

import array
from collections import deque
import ctypes
from dataclasses import dataclass
import glob
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

try:
    import fcntl as _fcntl
except ImportError:  # Windows
    _fcntl = None  # type: ignore[assignment]


# ---------------------------------------------------------------------
# 1. Red Book Audio & OS IOCTL Constants
# ---------------------------------------------------------------------

CDDA_SAMPLE_RATE: int = 44100
CDDA_CHANNELS: int = 2
CDDA_SAMPLE_WIDTH: int = 2
CDDA_SECTOR_SAMPLES: int = 588
CDDA_SECTOR_BYTES: int = CDDA_SECTOR_SAMPLES * CDDA_CHANNELS * CDDA_SAMPLE_WIDTH  # 2352 bytes
CDDA_SECTORS_PER_SEC: int = 75
CDDA_BYTES_PER_SEC: int = CDDA_SECTOR_BYTES * CDDA_SECTORS_PER_SEC  # 176400 B/s
CDDA_1X_KBPS: float = float(CDDA_BYTES_PER_SEC) / 1024.0  # ~172.2656 KiB/s (176.4 KB/s SI)

# Linux <linux/cdrom.h> ioctl request codes
CDROMREADTOCHDR: int = 0x5305
CDROMREADTOCENTRY: int = 0x5306
CDROMEJECT: int = 0x5309
CDROMREADAUDIO: int = 0x530E
CDROM_SELECT_SPEED: int = 0x5322
CDROM_DRIVE_STATUS: int = 0x5326
CDROM_DISC_STATUS: int = 0x5327
CDROM_LOCKDOOR: int = 0x5329

CDROM_LBA: int = 0x01
CDROM_MSF: int = 0x02
CDROM_LEADOUT: int = 0xAA

CDS_NO_INFO: int = 0
CDS_NO_DISC: int = 1
CDS_TRAY_OPEN: int = 2
CDS_DRIVE_NOT_READY: int = 3
CDS_DISC_OK: int = 4

CDS_AUDIO: int = 100
CDS_DATA_1: int = 101
CDS_DATA_2: int = 102
CDS_XA_2_1: int = 103
CDS_XA_2_2: int = 104
CDS_MIXED: int = 105

# Windows Win32 DeviceIoControl codes
DRIVE_CDROM: int = 5
GENERIC_READ: int = 0x80000000
GENERIC_WRITE: int = 0x40000000
FILE_SHARE_READ: int = 0x00000001
FILE_SHARE_WRITE: int = 0x00000002
OPEN_EXISTING: int = 3
INVALID_HANDLE_VALUE: int = ctypes.c_void_p(-1).value or -1
CREATE_NO_WINDOW: int = 0x08000000

FSCTL_LOCK_VOLUME: int = 0x00090018
FSCTL_DISMOUNT_VOLUME: int = 0x00090020
IOCTL_STORAGE_CHECK_VERIFY: int = 0x002D4800
IOCTL_STORAGE_MEDIA_REMOVAL: int = 0x002D4804
IOCTL_STORAGE_EJECT_MEDIA: int = 0x002D4808
IOCTL_CDROM_READ_TOC: int = 0x00024000
IOCTL_CDROM_RAW_READ: int = 0x0002403E
IOCTL_CDROM_SET_SPEED: int = 0x00024060
WIN_TRACK_MODE_CDDA: int = 2


def _extract_win_drive_letter(device: str) -> str:
    """Return validated uppercase ASCII drive letter (`A`..`Z`) from Windows drive path."""
    s = str(device or "").strip()
    if s.startswith("\\\\.\\") or s.startswith("\\\\?\\"):
        s = s[4:]
    if len(s) >= 2 and s[1] == ":" and ("A" <= s[0].upper() <= "Z"):
        if len(s) == 2 or s[2] in ("\\", "/"):
            return s[0].upper()
    return ""


# ---------------------------------------------------------------------
# 2. Data Models & Playback Buffer Profiles
# ---------------------------------------------------------------------

@dataclass(frozen=True)
class OpticalDriveInfo:
    """Detected optical drive and current tray/disc state."""

    device: str
    label: str
    status: str  # "disc_ok" | "no_disc" | "tray_open" | "not_ready" | "unknown"
    disc_present: bool
    audio_disc: bool = False
    vendor: str = ""
    model: str = ""
    disc_type: str = "none"  # "audio" | "mixed" | "data" | "blank" | "none"


@dataclass(frozen=True)
class CDTrackInfo:
    """Single Red Book TOC track entry with LBA extents."""

    track_number: int
    start_lba: int
    end_lba: int
    is_audio: bool = True

    @property
    def sector_count(self) -> int:
        return max(0, int(self.end_lba) - int(self.start_lba))

    @property
    def duration_sec(self) -> float:
        return float(self.sector_count) / float(CDDA_SECTORS_PER_SEC)

    @property
    def byte_length(self) -> int:
        return int(self.sector_count) * CDDA_SECTOR_BYTES

    @property
    def display_label(self) -> str:
        tot = int(round(self.duration_sec))
        mm, ss = divmod(tot, 60)
        kind = "CD-DA" if self.is_audio else "DATA"
        return f"Track {self.track_number:02d} [{kind}] ({mm:02d}:{ss:02d}, {self.sector_count} sec)"


@dataclass(frozen=True)
class CDTOCTable:
    """Parsed Red Book Table of Contents for a disc."""

    device: str
    first_track: int
    last_track: int
    leadout_lba: int
    tracks: Tuple[CDTrackInfo, ...]

    @property
    def audio_tracks(self) -> Tuple[CDTrackInfo, ...]:
        return tuple(t for t in self.tracks if t.is_audio)


@dataclass(frozen=True)
class CDBufferProfile:
    """Bounded RAM ring buffer & spindle policy for CD-DA streaming."""

    key: str
    label: str
    description: str
    max_bytes: int
    high_watermark_bytes: int
    low_watermark_bytes: int
    batch_sectors: int
    speed_x: int
    read_timeout_sec: float
    max_retries: int
    dropout_on_error: bool


CD_BUFFER_PROFILE_ORDER: Tuple[str, ...] = ("live", "quiet_cruise", "eco_burst")

CD_BUFFER_PROFILES: Dict[str, CDBufferProfile] = {
    "live": CDBufferProfile(
        key="live",
        label="True Live (~1 MB | 0 Retries)",
        description="Immediate dropout glitching on scratches/bumps without freezing; ~5.8s buffer.",
        max_bytes=1024 * 1024,
        high_watermark_bytes=768 * 1024,
        low_watermark_bytes=256 * 1024,
        batch_sectors=16,
        speed_x=2,
        read_timeout_sec=0.35,
        max_retries=0,
        dropout_on_error=True,
    ),
    "quiet_cruise": CDBufferProfile(
        key="quiet_cruise",
        label="Quiet Cruise (2x | ~3 MB)",
        description="2x gentle speed cap (~17s buffer) to minimize acoustic noise & 5V spin-up spikes.",
        max_bytes=3 * 1024 * 1024,
        high_watermark_bytes=int(2.5 * 1024 * 1024),
        low_watermark_bytes=1024 * 1024,
        batch_sectors=24,
        speed_x=2,
        read_timeout_sec=1.50,
        max_retries=2,
        dropout_on_error=False,
    ),
    "eco_burst": CDBufferProfile(
        key="eco_burst",
        label="Discman ESP (6x | ~15 MB)",
        description="4x-8x burst read (~85s buffer) so drive spins down between refills.",
        max_bytes=15 * 1024 * 1024,
        high_watermark_bytes=12 * 1024 * 1024,
        low_watermark_bytes=3 * 1024 * 1024,
        batch_sectors=32,
        speed_x=6,
        read_timeout_sec=2.00,
        max_retries=2,
        dropout_on_error=False,
    ),
}


def normalize_cd_buffer_profile(profile_key: Any) -> str:
    """Normalize a CD buffer profile key to one of `CD_BUFFER_PROFILE_ORDER`."""
    k = str(profile_key or "live").strip().lower()
    if k in CD_BUFFER_PROFILES:
        return k
    if "quiet" in k or "cruise" in k:
        return "quiet_cruise"
    if "eco" in k or "esp" in k or "burst" in k:
        return "eco_burst"
    return "live"


# ---------------------------------------------------------------------
# 3. C Struct Definitions (Linux ABI & Windows Win32 ABI)
# ---------------------------------------------------------------------

class _LinuxCdromAddr(ctypes.Union):
    _fields_ = [
        ("msf", ctypes.c_ubyte * 3),
        ("lba", ctypes.c_int),
    ]


class _LinuxCdromTocEntry(ctypes.Structure):
    _fields_ = [
        ("cdte_track", ctypes.c_ubyte),
        ("cdte_adr", ctypes.c_ubyte, 4),
        ("cdte_ctrl", ctypes.c_ubyte, 4),
        ("cdte_format", ctypes.c_ubyte),
        ("cdte_addr", _LinuxCdromAddr),
        ("cdte_datamode", ctypes.c_ubyte),
    ]


class _LinuxCdromReadAudio(ctypes.Structure):
    _fields_ = [
        ("addr", _LinuxCdromAddr),
        ("addr_format", ctypes.c_ubyte),
        ("nframes", ctypes.c_int),
        ("buf", ctypes.c_void_p),
    ]


class _WinTrackData(ctypes.Structure):
    _fields_ = [
        ("Reserved", ctypes.c_ubyte),
        ("Control", ctypes.c_ubyte, 4),
        ("Adr", ctypes.c_ubyte, 4),
        ("TrackNumber", ctypes.c_ubyte),
        ("Reserved1", ctypes.c_ubyte),
        ("Address", ctypes.c_ubyte * 4),
    ]


class _WinCdromToc(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ubyte * 2),
        ("FirstTrack", ctypes.c_ubyte),
        ("LastTrack", ctypes.c_ubyte),
        ("TrackData", _WinTrackData * 100),
    ]


class _WinRawReadInfo(ctypes.Structure):
    _fields_ = [
        ("DiskOffset", ctypes.c_int64),
        ("SectorCount", ctypes.c_uint32),
        ("TrackMode", ctypes.c_uint32),
    ]


class _WinCdromSetSpeed(ctypes.Structure):
    _fields_ = [
        ("RequestType", ctypes.c_uint32),
        ("ReadSpeed", ctypes.c_uint16),
        ("WriteSpeed", ctypes.c_uint16),
        ("RotationControl", ctypes.c_uint32),
    ]


def _win_msf_to_lba(addr_bytes: Any) -> int:
    """Convert Windows CDROM_TOC 4-byte `[0, M, S, F]` address into LBA."""
    m = int(addr_bytes[1])
    s = int(addr_bytes[2])
    f = int(addr_bytes[3])
    return ((m * 60 + s) * CDDA_SECTORS_PER_SEC + f) - 150


# ---------------------------------------------------------------------
# 4. OS Optical Backends (Linux fcntl + Windows ctypes DeviceIoControl)
# ---------------------------------------------------------------------

class OpticalBackend:
    """Abstract OS optical CD-DA transport backend."""

    def enumerate_drives(self) -> List[OpticalDriveInfo]:
        raise NotImplementedError

    def probe_drive_status(self, device: str) -> OpticalDriveInfo:
        raise NotImplementedError

    def read_toc(self, device: str) -> CDTOCTable:
        raise NotImplementedError

    def open_device(self, device: str) -> Any:
        raise NotImplementedError

    def close_device(self, handle: Any) -> None:
        raise NotImplementedError

    def set_speed(self, handle: Any, speed_x: int) -> bool:
        raise NotImplementedError

    def read_audio_sectors(self, handle: Any, start_lba: int, n_sectors: int) -> bytes:
        raise NotImplementedError

    def unlock_and_eject(self, device: str) -> Tuple[bool, str]:
        raise NotImplementedError


def _find_gvfsd_cdda_holders(device: str) -> List[int]:
    """
    Return sorted current-user PIDs of `gvfsd-cdda` processes holding an open
    file descriptor on `device` (or its resolved realpath). Strictly scoped to
    current UID and process name `gvfsd-cdda`.
    """
    dev_str = str(device or "").strip()
    if not dev_str:
        return []
    try:
        target_real = os.path.realpath(dev_str)
    except OSError:
        target_real = dev_str
    targets = {t for t in (dev_str, target_real) if t}
    if not targets:
        return []

    try:
        my_uid: Optional[int] = os.getuid()
    except AttributeError:
        my_uid = None
    my_pid = os.getpid()
    holders: List[int] = []

    try:
        proc_entries = os.listdir("/proc")
    except OSError:
        return []

    for entry in proc_entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        proc_dir = f"/proc/{pid}"
        if my_uid is not None:
            try:
                if os.stat(proc_dir).st_uid != my_uid:
                    continue
            except OSError:
                continue

        proc_name = ""
        try:
            with open(f"{proc_dir}/comm", "r", encoding="utf-8", errors="replace") as f_comm:
                proc_name = f_comm.read().strip()
        except OSError:
            proc_name = ""
        if not proc_name:
            try:
                with open(f"{proc_dir}/cmdline", "rb") as f_cmd:
                    first_arg = f_cmd.read().split(b"\x00", 1)[0].decode("utf-8", errors="replace")
                    proc_name = os.path.basename(first_arg.strip())
            except OSError:
                proc_name = ""
        if proc_name != "gvfsd-cdda":
            continue

        fd_dir = f"{proc_dir}/fd"
        try:
            fd_names = os.listdir(fd_dir)
        except OSError:
            continue
        for fd_name in fd_names:
            try:
                link_target = os.readlink(f"{fd_dir}/{fd_name}")
            except OSError:
                continue
            if link_target in targets:
                holders.append(pid)
                break

    holders.sort()
    return holders


def _release_gvfsd_cdda_holders(device: str, wait_sec: float = 1.0) -> bool:
    """
    Send `SIGTERM` to current-user `gvfsd-cdda` processes holding `device` and
    wait briefly until they release their open file descriptors.
    """
    pids = _find_gvfsd_cdda_holders(device)
    if not pids:
        return False
    sig_term = getattr(signal, "SIGTERM", 15)
    for pid in pids:
        try:
            os.kill(pid, sig_term)
        except OSError:
            pass
    deadline = time.monotonic() + max(0.0, float(wait_sec))
    while _find_gvfsd_cdda_holders(device) and time.monotonic() < deadline:
        time.sleep(0.10)
    return True


def _map_linux_drive_status(code: int) -> Tuple[str, bool]:
    if code == CDS_DISC_OK:
        return "disc_ok", True
    if code == CDS_NO_DISC:
        return "no_disc", False
    if code == CDS_TRAY_OPEN:
        return "tray_open", False
    if code == CDS_DRIVE_NOT_READY:
        return "not_ready", False
    return "unknown", False


def _read_sysfs_attr(dev_name: str, attr: str) -> str:
    p = f"/sys/block/{dev_name}/device/{attr}"
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            return " ".join(f.read().split())
    except OSError:
        return ""


def _map_linux_disc_type(disc_code: int, disc_present: bool) -> Tuple[str, bool]:
    """Map Linux `CDROM_DISC_STATUS` result into `(disc_type, is_audio_disc)`."""
    if not disc_present:
        return "none", False
    if disc_code == CDS_AUDIO:
        return "audio", True
    if disc_code == CDS_MIXED:
        return "mixed", True
    if disc_code in (CDS_DATA_1, CDS_DATA_2, CDS_XA_2_1, CDS_XA_2_2):
        return "data", False
    if disc_code == CDS_NO_INFO:
        return "blank", False
    return "unknown", False


class LinuxOpticalBackend(OpticalBackend):
    """Linux CD-DA backend via `/dev/sr*` and `<linux/cdrom.h>` `fcntl.ioctl`."""

    def _require_fcntl(self) -> Any:
        if _fcntl is None:
            raise RuntimeError("fcntl module is not available on this platform.")
        return _fcntl

    def _candidate_devices(self) -> List[str]:
        candidates = sorted(glob.glob("/dev/sr*"))
        seen_real = set(os.path.realpath(c) for c in candidates if os.path.exists(c))
        if os.path.exists("/dev/cdrom") and os.path.realpath("/dev/cdrom") not in seen_real:
            candidates.append("/dev/cdrom")
        out: List[str] = []
        for dev in candidates:
            # Skip partition nodes if any unexpected suffix exists
            bn = os.path.basename(dev)
            if bn.startswith("sr") and not bn[2:].isdigit():
                continue
            out.append(dev)
        return out

    def enumerate_drives(self) -> List[OpticalDriveInfo]:
        out: List[OpticalDriveInfo] = []
        for dev in self._candidate_devices():
            out.append(self.probe_drive_status(dev))
        return out

    def open_device(self, device: str) -> int:
        return os.open(device, os.O_RDONLY | os.O_NONBLOCK)

    def close_device(self, handle: Any) -> None:
        if handle is None:
            return
        try:
            fd = int(handle)
        except (TypeError, ValueError):
            return
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def probe_drive_status(self, device: str) -> OpticalDriveInfo:
        fcntl_mod = self._require_fcntl()
        dev_name = os.path.basename(os.path.realpath(device))
        vendor = _read_sysfs_attr(dev_name, "vendor")
        model = _read_sysfs_attr(dev_name, "model")
        model_tag = " ".join(x for x in (vendor, model) if x).strip()
        label = f"{device} ({model_tag})" if model_tag else device

        status = "unknown"
        disc_present = False
        audio_disc = False
        disc_type = "none"
        fd = -1
        try:
            fd = self.open_device(device)
            rc = int(fcntl_mod.ioctl(fd, CDROM_DRIVE_STATUS, 0))
            status, disc_present = _map_linux_drive_status(rc)
            if disc_present:
                try:
                    d_rc = int(fcntl_mod.ioctl(fd, CDROM_DISC_STATUS, 0))
                    disc_type, audio_disc = _map_linux_disc_type(d_rc, True)
                except OSError:
                    disc_type = "unknown"
                    audio_disc = False
        except OSError:
            status = "unknown"
            disc_present = False
            disc_type = "none"
        finally:
            if fd >= 0:
                self.close_device(fd)

        return OpticalDriveInfo(
            device=device,
            label=label,
            status=status,
            disc_present=disc_present,
            audio_disc=audio_disc,
            vendor=vendor,
            model=model,
            disc_type=disc_type,
        )

    def read_toc(self, device: str) -> CDTOCTable:
        fcntl_mod = self._require_fcntl()
        fd = self.open_device(device)
        try:
            hdr_buf = bytearray(2)
            try:
                fcntl_mod.ioctl(fd, CDROMREADTOCHDR, hdr_buf, True)
            except OSError as exc:
                try:
                    drv_rc = int(fcntl_mod.ioctl(fd, CDROM_DRIVE_STATUS, 0))
                    d_rc = int(fcntl_mod.ioctl(fd, CDROM_DISC_STATUS, 0)) if drv_rc == CDS_DISC_OK else CDS_NO_DISC
                except OSError:
                    drv_rc, d_rc = CDS_NO_INFO, CDS_NO_INFO
                if drv_rc == CDS_DISC_OK and d_rc == CDS_NO_INFO:
                    raise RuntimeError(
                        f"Disc in {device} is blank (no Red Book Audio TOC yet). Burn a CD_AUDIO track first."
                    ) from exc
                if drv_rc in (CDS_NO_DISC, CDS_TRAY_OPEN):
                    raise RuntimeError(f"No disc present in {device}.") from exc
                raise
            first_trk, last_trk = struct.unpack("BB", bytes(hdr_buf))
            if first_trk == 0 or last_trk < first_trk:
                raise RuntimeError(f"Empty or unreadable TOC on {device}")

            def _read_entry(trk_id: int) -> Tuple[int, bool]:
                entry = _LinuxCdromTocEntry()
                entry.cdte_track = int(trk_id) & 0xFF
                entry.cdte_format = CDROM_LBA
                fcntl_mod.ioctl(fd, CDROMREADTOCENTRY, entry, True)
                is_aud = (int(entry.cdte_ctrl) & 0x04) == 0
                return int(entry.cdte_addr.lba), is_aud

            raw_entries: List[Tuple[int, int, bool]] = []
            for trk in range(first_trk, last_trk + 1):
                lba, is_aud = _read_entry(trk)
                raw_entries.append((trk, lba, is_aud))
            leadout_lba, _ = _read_entry(CDROM_LEADOUT)

            tracks: List[CDTrackInfo] = []
            for idx, (trk, s_lba, is_aud) in enumerate(raw_entries):
                e_lba = raw_entries[idx + 1][1] if idx + 1 < len(raw_entries) else leadout_lba
                tracks.append(
                    CDTrackInfo(
                        track_number=trk,
                        start_lba=max(0, s_lba),
                        end_lba=max(s_lba, e_lba),
                        is_audio=is_aud,
                    )
                )
            return CDTOCTable(
                device=device,
                first_track=first_trk,
                last_track=last_trk,
                leadout_lba=max(0, leadout_lba),
                tracks=tuple(tracks),
            )
        finally:
            self.close_device(fd)

    def set_speed(self, handle: Any, speed_x: int) -> bool:
        fcntl_mod = self._require_fcntl()
        spd = max(0, int(speed_x))
        try:
            fcntl_mod.ioctl(int(handle), CDROM_SELECT_SPEED, spd)
            return True
        except OSError:
            return False

    def read_audio_sectors(self, handle: Any, start_lba: int, n_sectors: int) -> bytes:
        fcntl_mod = self._require_fcntl()
        n_sec = max(1, int(n_sectors))
        out_buf = ctypes.create_string_buffer(n_sec * CDDA_SECTOR_BYTES)
        req = _LinuxCdromReadAudio()
        req.addr.lba = int(start_lba)
        req.addr_format = CDROM_LBA
        req.nframes = n_sec
        req.buf = ctypes.addressof(out_buf)
        fcntl_mod.ioctl(int(handle), CDROMREADAUDIO, req, True)
        return bytes(out_buf.raw)

    def unlock_and_eject(self, device: str) -> Tuple[bool, str]:
        fcntl_mod = self._require_fcntl()
        last_err: Optional[str] = None
        stage_notes: List[str] = []

        def _record_note(note: str) -> None:
            nonlocal last_err
            cleaned = str(note or "").strip()
            if not cleaned:
                return
            last_err = cleaned
            if cleaned not in stage_notes:
                stage_notes.append(cleaned)

        def _read_drive_status() -> int:
            fd = -1
            try:
                fd = self.open_device(device)
                return int(fcntl_mod.ioctl(fd, CDROM_DRIVE_STATUS, 0))
            except OSError:
                return CDS_NO_INFO
            finally:
                if fd >= 0:
                    self.close_device(fd)

        was_disc_ok = _read_drive_status() == CDS_DISC_OK

        def _tray_opened_ok(wait_sec: float = 0.6) -> bool:
            if not was_disc_ok:
                return True
            checks = 4
            step_sleep = max(0.0, float(wait_sec)) / max(1, checks)
            for idx in range(checks):
                st = _read_drive_status()
                if st != CDS_DISC_OK:
                    return True
                if idx + 1 < checks and step_sleep > 0.0:
                    time.sleep(step_sleep)
            return _read_drive_status() != CDS_DISC_OK

        def _try_ioctl_eject() -> Optional[str]:
            fd = -1
            try:
                fd = self.open_device(device)
                try:
                    fcntl_mod.ioctl(fd, CDROM_LOCKDOOR, 0)
                except OSError:
                    pass
                fcntl_mod.ioctl(fd, CDROMEJECT, 0)
                return None
            except OSError as exc:
                return str(exc)
            finally:
                if fd >= 0:
                    self.close_device(fd)

        # Stage 1: Direct kernel CDROMEJECT ioctl
        err1 = _try_ioctl_eject()
        if err1 is None and _tray_opened_ok():
            return True, f"Ejected optical disc cleanly ({device})."
        _record_note(err1 if err1 is not None else "Stage 1 tray still closed (CDS_DISC_OK)")

        # Stage 2: Atomic desktop eject on GVFS `cdda://<dev>/` URI, or forced unmount + poll retry
        try:
            dev_name = os.path.basename(os.path.realpath(device))
        except OSError:
            dev_name = os.path.basename(str(device or ""))
        safe_dev = dev_name if (dev_name and re.match(r"^[A-Za-z0-9._-]+$", dev_name)) else ""

        u_ok = False
        gio_bin = shutil.which("gio")
        if gio_bin and safe_dev:
            cdda_uri = f"cdda://{safe_dev}/"
            try:
                e_res = subprocess.run(
                    [gio_bin, "mount", "-e", cdda_uri],
                    capture_output=True,
                    text=True,
                    timeout=6.0,
                )
                if e_res.returncode == 0 and _tray_opened_ok():
                    return True, f"Ejected optical disc via desktop volume manager ({device})."
                if e_res.returncode == 0:
                    _record_note("Stage 2 gio -e reported 0 but tray still closed (CDS_DISC_OK)")
                else:
                    e_err = (e_res.stderr or e_res.stdout or "").strip()
                    if e_err:
                        _record_note(e_err)
            except Exception as exc:
                _record_note(f"gio mount -e error: {exc}")

            for u_cmd in (
                [gio_bin, "mount", "-u", "-f", cdda_uri],
                [gio_bin, "mount", "-u", cdda_uri],
                [gio_bin, "mount", "-s", "cdda"],
            ):
                try:
                    u_res = subprocess.run(u_cmd, capture_output=True, text=True, timeout=3.0)
                    if u_res.returncode == 0:
                        u_ok = True
                        break
                    u_err = (u_res.stderr or u_res.stdout or "").strip()
                    if u_err:
                        _record_note(u_err)
                except Exception as exc:
                    _record_note(f"gio unmount error: {exc}")

            if u_ok:
                wait_dl = time.monotonic() + 0.6
                while _find_gvfsd_cdda_holders(device) and time.monotonic() < wait_dl:
                    time.sleep(0.10)

        # Fallback: release any lingering current-user `gvfsd-cdda` FD holder on `device`
        released_gvfs = _release_gvfsd_cdda_holders(device, wait_sec=1.0)
        if u_ok or released_gvfs:
            for attempt in range(5):
                err_retry = _try_ioctl_eject()
                if err_retry is None and _tray_opened_ok():
                    return True, f"Ejected optical disc after releasing GVFS audio mount ({device})."
                _record_note(
                    err_retry if err_retry is not None else "GVFS retry tray still closed (CDS_DISC_OK)"
                )
                if attempt < 4:
                    time.sleep(0.20)

        # Stage 3: Rootless UDisks2 D-Bus `Drive.Eject` (handles desktop-locked optical trays cleanly)
        gdbus_bin = shutil.which("gdbus")
        if gdbus_bin and safe_dev:
            try:
                g_prop = subprocess.run(
                    [
                        gdbus_bin,
                        "call",
                        "--system",
                        "--dest",
                        "org.freedesktop.UDisks2",
                        "--object-path",
                        f"/org/freedesktop/UDisks2/block_devices/{safe_dev}",
                        "--method",
                        "org.freedesktop.DBus.Properties.Get",
                        "org.freedesktop.UDisks2.Block",
                        "Drive",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
                if g_prop.returncode == 0:
                    m_drv = re.search(
                        r"'(/org/freedesktop/UDisks2/drives/[A-Za-z0-9_.-]+)'",
                        g_prop.stdout or "",
                    )
                    if m_drv:
                        drive_obj = m_drv.group(1)
                        g_ej = subprocess.run(
                            [
                                gdbus_bin,
                                "call",
                                "--system",
                                "--dest",
                                "org.freedesktop.UDisks2",
                                "--object-path",
                                drive_obj,
                                "--method",
                                "org.freedesktop.UDisks2.Drive.Eject",
                                "{}",
                            ],
                            capture_output=True,
                            text=True,
                            timeout=6.0,
                        )
                        if g_ej.returncode == 0 and _tray_opened_ok():
                            return True, f"Ejected optical disc via UDisks2 ({device})."
                        if g_ej.returncode == 0:
                            _record_note("UDisks2 reported 0 but tray still closed (CDS_DISC_OK)")
                        else:
                            g_err = (g_ej.stderr or g_ej.stdout or "").strip()
                            if g_err:
                                _record_note(g_err)
            except Exception as exc:
                _record_note(f"UDisks2 error: {exc}")

        # Stage 4: udisksctl unmount + native `eject` (`-s` SCSI, auto-probe, and `-i off` unlock retry)
        udisks_bin = shutil.which("udisksctl")
        if udisks_bin:
            try:
                subprocess.run(
                    [udisks_bin, "unmount", "-b", device],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
            except Exception:
                pass

        eject_bin = shutil.which("eject")
        if eject_bin:
            try:
                res_s = subprocess.run(
                    [eject_bin, "-s", device],
                    capture_output=True,
                    text=True,
                    timeout=6.0,
                )
                if res_s.returncode == 0 and _tray_opened_ok():
                    return True, f"Ejected optical disc via SCSI fallback ({device})."
                if res_s.returncode == 0:
                    _record_note("eject -s reported 0 but tray still closed (CDS_DISC_OK)")
                res_a = subprocess.run(
                    [eject_bin, device],
                    capture_output=True,
                    text=True,
                    timeout=6.0,
                )
                if res_a.returncode == 0 and _tray_opened_ok():
                    return True, f"Ejected optical disc via eject fallback ({device})."
                if res_a.returncode == 0:
                    _record_note("eject reported 0 but tray still closed (CDS_DISC_OK)")
                # Best-effort manual-eject unlock (`eject -i off`) + retry only if `eject` itself failed
                if res_a.returncode != 0 or was_disc_ok:
                    try:
                        subprocess.run(
                            [eject_bin, "-i", "off", device],
                            capture_output=True,
                            text=True,
                            timeout=3.0,
                        )
                    except Exception:
                        pass
                    res_retry = subprocess.run(
                        [eject_bin, device],
                        capture_output=True,
                        text=True,
                        timeout=6.0,
                    )
                    if res_retry.returncode == 0 and _tray_opened_ok():
                        return True, f"Ejected optical disc via eject fallback ({device})."
                err_txt = (res_a.stderr or res_a.stdout or res_s.stderr or res_s.stdout or "").strip()
                if err_txt:
                    _record_note(err_txt)
                elif last_err is None:
                    _record_note(f"exit {res_a.returncode}")
            except Exception as exc:
                return False, f"Eject failed on {device}: {exc}"

        detail = last_err or "unknown error"
        if len(stage_notes) > 1:
            joined = "; ".join(stage_notes[-3:])
            if detail not in joined:
                detail = f"{detail} ({joined})"
            else:
                detail = joined
        return False, f"Eject failed on {device}: {detail}"


class WindowsOpticalBackend(OpticalBackend):
    """Windows CD-DA backend using `kernel32.DeviceIoControl` via `ctypes`."""

    def __init__(self, kernel32: Optional[Any] = None, winmm: Optional[Any] = None) -> None:
        if kernel32 is not None:
            self._k32 = kernel32
        elif hasattr(ctypes, "windll") and hasattr(ctypes.windll, "kernel32"):
            self._k32 = ctypes.windll.kernel32
        else:
            self._k32 = None
        if winmm is not None:
            self._winmm = winmm
        elif hasattr(ctypes, "windll") and hasattr(ctypes.windll, "winmm"):
            self._winmm = ctypes.windll.winmm
        else:
            self._winmm = None

    def _require_k32(self) -> Any:
        if self._k32 is None:
            raise RuntimeError("Windows kernel32 API is not available on this host.")
        return self._k32

    def enumerate_drives(self) -> List[OpticalDriveInfo]:
        k32 = self._require_k32()
        mask = int(k32.GetLogicalDrives())
        drives: List[OpticalDriveInfo] = []
        for idx in range(26):
            if not (mask & (1 << idx)):
                continue
            letter = chr(ord("A") + idx)
            root = f"{letter}:\\"
            if int(k32.GetDriveTypeW(root)) == DRIVE_CDROM:
                dev = f"\\\\.\\{letter}:"
                drives.append(self.probe_drive_status(dev))
        return drives

    def open_device(self, device: str, *, writable: bool = False) -> Any:
        k32 = self._require_k32()
        share = FILE_SHARE_READ | FILE_SHARE_WRITE
        if writable:
            handle = k32.CreateFileW(device, GENERIC_READ | GENERIC_WRITE, share, None, OPEN_EXISTING, 0, None)
            if handle and int(handle) != INVALID_HANDLE_VALUE:
                return handle
        handle = k32.CreateFileW(device, GENERIC_READ, share, None, OPEN_EXISTING, 0, None)
        if not handle or int(handle) == INVALID_HANDLE_VALUE:
            raise OSError(f"Failed to open optical drive {device}")
        return handle

    def close_device(self, handle: Any) -> None:
        if not handle or int(handle) == INVALID_HANDLE_VALUE:
            return
        try:
            k32 = self._require_k32()
            k32.CloseHandle(handle)
        except Exception:
            pass

    def _dev_ioctl(
        self,
        handle: Any,
        code: int,
        in_buf: Any = None,
        in_size: int = 0,
        out_buf: Any = None,
        out_size: int = 0,
    ) -> int:
        k32 = self._require_k32()
        returned = ctypes.c_uint32(0)
        ok = k32.DeviceIoControl(
            handle,
            code,
            in_buf,
            in_size,
            out_buf,
            out_size,
            ctypes.byref(returned),
            None,
        )
        if not ok:
            raise OSError(f"DeviceIoControl(0x{code:08X}) failed")
        return int(returned.value)

    def probe_drive_status(self, device: str) -> OpticalDriveInfo:
        handle = None
        disc_present = False
        audio_disc = False
        status = "no_disc"
        try:
            handle = self.open_device(device)
            self._dev_ioctl(handle, IOCTL_STORAGE_CHECK_VERIFY)
            disc_present = True
            status = "disc_ok"
            try:
                toc = self._read_toc_from_handle(device, handle)
                audio_disc = len(toc.audio_tracks) > 0
            except Exception:
                audio_disc = False
        except OSError:
            status = "no_disc"
            disc_present = False
        finally:
            if handle is not None:
                self.close_device(handle)
        disc_type = "audio" if audio_disc else ("data" if disc_present else "none")
        return OpticalDriveInfo(
            device=device,
            label=device,
            status=status,
            disc_present=disc_present,
            audio_disc=audio_disc,
            disc_type=disc_type,
        )

    def _read_toc_from_handle(self, device: str, handle: Any) -> CDTOCTable:
        toc = _WinCdromToc()
        self._dev_ioctl(
            handle,
            IOCTL_CDROM_READ_TOC,
            None,
            0,
            ctypes.byref(toc),
            ctypes.sizeof(toc),
        )
        first_trk = int(toc.FirstTrack)
        last_trk = int(toc.LastTrack)
        n_entries = max(0, (last_trk - first_trk) + 2)
        raw_entries: List[Tuple[int, int, bool]] = []
        leadout_lba = 0
        for i in range(min(n_entries, 100)):
            td = toc.TrackData[i]
            trk_num = int(td.TrackNumber)
            lba = _win_msf_to_lba(td.Address)
            is_aud = (int(td.Control) & 0x04) == 0
            if trk_num == CDROM_LEADOUT:
                leadout_lba = lba
            else:
                raw_entries.append((trk_num, lba, is_aud))

        tracks: List[CDTrackInfo] = []
        for idx, (trk, s_lba, is_aud) in enumerate(raw_entries):
            e_lba = raw_entries[idx + 1][1] if idx + 1 < len(raw_entries) else leadout_lba
            tracks.append(
                CDTrackInfo(
                    track_number=trk,
                    start_lba=max(0, s_lba),
                    end_lba=max(s_lba, e_lba),
                    is_audio=is_aud,
                )
            )
        return CDTOCTable(
            device=device,
            first_track=first_trk,
            last_track=last_trk,
            leadout_lba=max(0, leadout_lba),
            tracks=tuple(tracks),
        )

    def read_toc(self, device: str) -> CDTOCTable:
        handle = self.open_device(device)
        try:
            return self._read_toc_from_handle(device, handle)
        finally:
            self.close_device(handle)

    def set_speed(self, handle: Any, speed_x: int) -> bool:
        req = _WinCdromSetSpeed()
        req.RequestType = 0
        req.ReadSpeed = max(0, int(speed_x)) * 176 if int(speed_x) > 0 else 0xFFFF
        req.WriteSpeed = 0
        req.RotationControl = 0
        try:
            self._dev_ioctl(handle, IOCTL_CDROM_SET_SPEED, ctypes.byref(req), ctypes.sizeof(req))
            return True
        except OSError:
            return False

    def read_audio_sectors(self, handle: Any, start_lba: int, n_sectors: int) -> bytes:
        n_sec = max(1, int(n_sectors))
        req = _WinRawReadInfo()
        req.DiskOffset = int(start_lba) * 2048
        req.SectorCount = n_sec
        req.TrackMode = WIN_TRACK_MODE_CDDA
        out_buf = ctypes.create_string_buffer(n_sec * CDDA_SECTOR_BYTES)
        self._dev_ioctl(
            handle,
            IOCTL_CDROM_RAW_READ,
            ctypes.byref(req),
            ctypes.sizeof(req),
            out_buf,
            n_sec * CDDA_SECTOR_BYTES,
        )
        return bytes(out_buf.raw)

    def unlock_and_eject(self, device: str) -> Tuple[bool, str]:
        handle = None
        last_err: Optional[str] = None
        # Stage 1: Kernel DeviceIoControl (lock + dismount + media unlock + eject)
        try:
            handle = self.open_device(device, writable=True)
            for attempt in range(3):
                try:
                    self._dev_ioctl(handle, FSCTL_LOCK_VOLUME)
                    break
                except OSError:
                    if attempt < 2:
                        time.sleep(0.08)
            try:
                self._dev_ioctl(handle, FSCTL_DISMOUNT_VOLUME)
            except OSError:
                pass
            unlock_flag = ctypes.c_ubyte(0)
            try:
                self._dev_ioctl(handle, IOCTL_STORAGE_MEDIA_REMOVAL, ctypes.byref(unlock_flag), 1)
            except OSError:
                pass
            self._dev_ioctl(handle, IOCTL_STORAGE_EJECT_MEDIA)
            return True, f"Ejected optical disc cleanly ({device})."
        except Exception as exc:
            last_err = str(exc)
        finally:
            if handle is not None:
                self.close_device(handle)

        # Stage 2: Non-admin Win32 MCI cdaudio door open
        letter = _extract_win_drive_letter(device)
        if letter and self._winmm is not None and hasattr(self._winmm, "mciSendStringW"):
            alias = "reely_cd_eject"
            opened = False
            try:
                rc_open = int(
                    self._winmm.mciSendStringW(
                        f"open {letter}: type cdaudio alias {alias} shareable", None, 0, 0
                    )
                )
                if rc_open == 0:
                    opened = True
                    rc_eject = int(self._winmm.mciSendStringW(f"set {alias} door open", None, 0, 0))
                    if rc_eject == 0:
                        return True, f"Ejected optical disc via Windows MCI ({device})."
                    last_err = f"mciSendStringW door open error {rc_eject}"
                else:
                    last_err = f"mciSendStringW open error {rc_open}"
            except Exception as exc:
                last_err = str(exc)
            finally:
                if opened:
                    try:
                        self._winmm.mciSendStringW(f"close {alias}", None, 0, 0)
                    except Exception:
                        pass

        # Stage 3: Non-admin Windows Explorer Shell COM InvokeVerb('Eject')
        if letter:
            ps_bin = shutil.which("powershell") or shutil.which("powershell.exe")
            if ps_bin:
                try:
                    ps_cmd = (
                        f"(New-Object -ComObject Shell.Application).Namespace(17)"
                        f".ParseName('{letter}:').InvokeVerb('Eject')"
                    )
                    run_kw: Dict[str, Any] = {
                        "capture_output": True,
                        "text": True,
                        "timeout": 6.0,
                    }
                    if sys.platform == "win32":
                        run_kw["creationflags"] = CREATE_NO_WINDOW
                    res_ps = subprocess.run(
                        [ps_bin, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                        **run_kw,
                    )
                    if res_ps.returncode == 0:
                        return True, f"Ejected optical disc via Windows Shell ({device})."
                    ps_err = (res_ps.stderr or res_ps.stdout or "").strip()
                    if ps_err:
                        last_err = ps_err
                except Exception as exc:
                    last_err = str(exc)

        return False, f"Eject failed on {device}: {last_err}"


def get_optical_backend(platform_name: Optional[str] = None) -> OpticalBackend:
    """Return the native `OpticalBackend` for the active or specified OS."""
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win"):
        return WindowsOpticalBackend()
    return LinuxOpticalBackend()


# ---------------------------------------------------------------------
# 5. Active Reader Registry & Stream-Safe Global Eject
# ---------------------------------------------------------------------

_ACTIVE_READERS_LOCK = threading.Lock()
_ACTIVE_READERS: List["CDDAReader"] = []


def _register_active_reader(reader: "CDDAReader") -> None:
    with _ACTIVE_READERS_LOCK:
        if reader not in _ACTIVE_READERS:
            _ACTIVE_READERS.append(reader)


def _unregister_active_reader(reader: "CDDAReader") -> None:
    with _ACTIVE_READERS_LOCK:
        while reader in _ACTIVE_READERS:
            _ACTIVE_READERS.remove(reader)


def _same_device(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except OSError:
        return False


def stop_active_readers(device: Optional[str] = None, timeout: float = 2.0) -> int:
    """
    Stop all active `CDDAReader` streams (or those matching `device`) and wait until
    their OS drive handles are closed so kernel eject will not fail with `EBUSY`.
    """
    with _ACTIVE_READERS_LOCK:
        targets = [
            r for r in _ACTIVE_READERS
            if (device is None or _same_device(r.device, device))
        ]
    for r in targets:
        r.stop(timeout=timeout)
    return len(targets)


def enumerate_optical_drives(backend: Optional[OpticalBackend] = None) -> List[OpticalDriveInfo]:
    """List optical drives with non-mounting disc/audio status."""
    be = backend or get_optical_backend()
    return be.enumerate_drives()


def read_optical_toc(device: str, backend: Optional[OpticalBackend] = None) -> CDTOCTable:
    """Read Red Book Audio TOC entries from `device`."""
    be = backend or get_optical_backend()
    return be.read_toc(device)


def eject_drive(
    device: Optional[str] = None,
    *,
    backend: Optional[OpticalBackend] = None,
    timeout: float = 2.0,
) -> Tuple[bool, str]:
    """
    Stream-safe optical eject:
      1. Stop any active CDDA reader thread on `device` and close its drive FD/handle.
      2. Unlock door and issue native eject (with SCSI `eject -s` fallback on Linux).
    """
    be = backend or get_optical_backend()
    target = (device or "").strip()
    if not target:
        with _ACTIVE_READERS_LOCK:
            if _ACTIVE_READERS:
                target = _ACTIVE_READERS[-1].device
    if not target:
        drives = be.enumerate_drives()
        if drives:
            target = drives[0].device
    if not target:
        return False, "No optical drive detected to eject."

    stop_active_readers(target, timeout=timeout)
    return be.unlock_and_eject(target)


# ---------------------------------------------------------------------
# 6. Bounded High/Low Watermark CDDA Ring Buffer & Pull Reader
# ---------------------------------------------------------------------

class CDDARingBuffer:
    """
    Bounded PCM16 byte ring buffer with high/low watermark producer hysteresis.
    When buffered bytes reach `high_watermark_bytes`, producer pauses until consumer
    drains down to `low_watermark_bytes` (or stream stops), preventing 1 GB RPi RAM
    exhaustion and minimizing unnecessary optical spindle spin-ups.
    """

    def __init__(
        self,
        max_bytes: int,
        high_watermark_bytes: int,
        low_watermark_bytes: int,
    ) -> None:
        self.max_bytes = max(CDDA_SECTOR_BYTES, int(max_bytes))
        self.high_watermark_bytes = max(
            CDDA_SECTOR_BYTES, min(self.max_bytes, int(high_watermark_bytes))
        )
        self.low_watermark_bytes = max(
            0, min(self.high_watermark_bytes - 1, int(low_watermark_bytes))
        )
        self._cond = threading.Condition()
        self._chunks: Deque[bytes] = deque()
        self._head_off: int = 0
        self._buffered: int = 0
        self._paused_for_watermark: bool = False
        self._eof: bool = False
        self._closed: bool = False

        self.total_bytes_written: int = 0
        self.total_bytes_read: int = 0
        self.dropout_chunks_injected: int = 0
        self.high_watermark_hits: int = 0
        self.low_watermark_resumes: int = 0

    def wait_until_writable(
        self,
        stop_evt: threading.Event,
        timeout: Optional[float] = None,
    ) -> bool:
        """
        Block producer when at/above `high_watermark_bytes` until drained to `<= low_watermark_bytes`.
        Returns False if `stop_evt` is set or buffer is closed.
        """
        deadline = None if timeout is None else (time.monotonic() + float(timeout))
        with self._cond:
            while not self._closed and not stop_evt.is_set():
                if self._paused_for_watermark:
                    if self._buffered <= self.low_watermark_bytes:
                        self._paused_for_watermark = False
                        self.low_watermark_resumes += 1
                        return True
                else:
                    if self._buffered < self.high_watermark_bytes:
                        return True
                    self._paused_for_watermark = True
                    self.high_watermark_hits += 1

                rem = 0.05 if deadline is None else min(0.05, deadline - time.monotonic())
                if rem <= 0.0:
                    return False
                self._cond.wait(timeout=rem)
            return False

    def push(self, data: bytes, *, is_dropout: bool = False) -> int:
        """Append PCM16 bytes respecting `max_bytes`; returns number of bytes written."""
        if not data:
            return 0
        with self._cond:
            if self._closed or self._eof:
                return 0
            avail = max(0, self.max_bytes - self._buffered)
            if avail <= 0:
                return 0
            chunk = data[:avail] if len(data) > avail else data
            self._chunks.append(chunk)
            n = len(chunk)
            self._buffered += n
            self.total_bytes_written += n
            if is_dropout:
                self.dropout_chunks_injected += 1
            if self._buffered >= self.high_watermark_bytes and not self._paused_for_watermark:
                self._paused_for_watermark = True
                self.high_watermark_hits += 1
            self._cond.notify_all()
            return n

    def read(self, n_bytes: int, timeout: float = 0.25) -> bytes:
        """Pull up to `n_bytes` PCM16 bytes from the ring buffer."""
        want = max(1, int(n_bytes))
        deadline = time.monotonic() + max(0.0, float(timeout))
        out = bytearray()
        with self._cond:
            while len(out) < want:
                while self._buffered == 0:
                    if self._closed or self._eof:
                        return bytes(out)
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        return bytes(out)
                    self._cond.wait(timeout=rem)

                while self._chunks and len(out) < want:
                    head = self._chunks[0]
                    avail = len(head) - self._head_off
                    take = min(avail, want - len(out))
                    out.extend(head[self._head_off : self._head_off + take])
                    self._head_off += take
                    self._buffered -= take
                    self.total_bytes_read += take
                    if self._head_off >= len(head):
                        self._chunks.popleft()
                        self._head_off = 0

                if self._paused_for_watermark and self._buffered <= self.low_watermark_bytes:
                    self._paused_for_watermark = False
                    self.low_watermark_resumes += 1
                    self._cond.notify_all()
                else:
                    self._cond.notify_all()

                if len(out) >= want or (self._buffered == 0 and (self._eof or self._closed)):
                    break
        return bytes(out)

    def mark_eof(self) -> None:
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._paused_for_watermark = False
            self._chunks.clear()
            self._head_off = 0
            self._buffered = 0
            self._cond.notify_all()

    def stats(self) -> Dict[str, Any]:
        with self._cond:
            return {
                "buffered_bytes": int(self._buffered),
                "max_bytes": int(self.max_bytes),
                "high_watermark_bytes": int(self.high_watermark_bytes),
                "low_watermark_bytes": int(self.low_watermark_bytes),
                "paused_for_watermark": bool(self._paused_for_watermark),
                "eof": bool(self._eof),
                "closed": bool(self._closed),
                "total_bytes_written": int(self.total_bytes_written),
                "total_bytes_read": int(self.total_bytes_read),
                "dropout_chunks_injected": int(self.dropout_chunks_injected),
                "high_watermark_hits": int(self.high_watermark_hits),
                "low_watermark_resumes": int(self.low_watermark_resumes),
            }


class CDDAReader:
    """
    Pull-based sector reader populating a `CDDARingBuffer` from an optical disc track.
    """

    def __init__(
        self,
        device: str,
        start_lba: int,
        end_lba: int,
        *,
        profile: str = "live",
        profile_override: Optional[CDBufferProfile] = None,
        backend: Optional[OpticalBackend] = None,
        on_dropout: Optional[Callable[[int, str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.device = str(device)
        self.start_lba = max(0, int(start_lba))
        self.end_lba = max(self.start_lba, int(end_lba))
        if profile_override is not None:
            self.profile = profile_override
            self.profile_key = profile_override.key
        else:
            self.profile_key = normalize_cd_buffer_profile(profile)
            self.profile = CD_BUFFER_PROFILES[self.profile_key]
        self.backend = backend or get_optical_backend()
        self.on_dropout = on_dropout
        self.on_error = on_error

        self.ring = CDDARingBuffer(
            max_bytes=self.profile.max_bytes,
            high_watermark_bytes=self.profile.high_watermark_bytes,
            low_watermark_bytes=self.profile.low_watermark_bytes,
        )
        self._stop_evt = threading.Event()
        self._handle_lock = threading.Lock()
        self._handle: Any = None
        self.handle_closed: bool = False
        self.sectors_read: int = 0
        self.read_errors: int = 0
        self.read_attempts: int = 0
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Open drive handle, configure spindle speed, and start reader thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self.handle_closed = False
        handle = self.backend.open_device(self.device)
        with self._handle_lock:
            self._handle = handle
        try:
            self.backend.set_speed(handle, self.profile.speed_x)
        except Exception:
            pass
        _register_active_reader(self)
        self._thread = threading.Thread(
            target=self._run,
            args=(handle,),
            daemon=True,
            name=f"CDDAReader-{self.profile_key}",
        )
        self._thread.start()

    def _close_handle(self) -> None:
        with self._handle_lock:
            h = self._handle
            self._handle = None
        if h is not None:
            try:
                self.backend.close_device(h)
            finally:
                self.handle_closed = True
        else:
            self.handle_closed = True

    def stop(self, timeout: float = 2.0) -> None:
        """Signal reader to stop, close handle cleanly, and unregister."""
        self._stop_evt.set()
        self.ring.mark_eof()
        # Wake any waiting watermark Waiters
        with self.ring._cond:
            self.ring._cond.notify_all()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=timeout)
        self._close_handle()
        _unregister_active_reader(self)

    def _read_batch_timed(self, handle: Any, lba: int, n_sec: int, timeout_sec: float) -> bytes:
        """Execute `read_audio_sectors` enforcing per-batch timeout in `live` mode."""
        res_holder: Dict[str, Any] = {}
        done_evt = threading.Event()

        def _call() -> None:
            try:
                res_holder["data"] = self.backend.read_audio_sectors(handle, lba, n_sec)
            except BaseException as exc:
                res_holder["exc"] = exc
            finally:
                done_evt.set()

        w = threading.Thread(target=_call, daemon=True, name="CDDABatchIO")
        w.start()
        if not done_evt.wait(timeout=max(0.02, float(timeout_sec))):
            raise TimeoutError(
                f"CDDA batch read timed out after {timeout_sec:.2f}s at LBA {lba}"
            )
        if "exc" in res_holder:
            raise res_holder["exc"]
        return res_holder.get("data", b"")

    def _run(self, handle: Any) -> None:
        cur_lba = self.start_lba
        batch_sz = max(1, int(self.profile.batch_sectors))
        retries_max = max(0, int(self.profile.max_retries))
        use_timed = bool(self.profile.dropout_on_error and self.profile.read_timeout_sec > 0.0)
        try:
            while not self._stop_evt.is_set() and cur_lba < self.end_lba:
                hw_before = self.ring.high_watermark_hits
                if not self.ring.wait_until_writable(self._stop_evt):
                    break
                resumed_from_pause = self.ring.high_watermark_hits > hw_before
                is_cold_seek = (cur_lba == self.start_lba) or resumed_from_pause
                # Allow cold spindle spin-up (up to 6s) on initial track seek or post-idle resume when using production timeouts
                eff_timeout = (
                    max(self.profile.read_timeout_sec, 6.0)
                    if (is_cold_seek and self.profile.read_timeout_sec >= 0.25)
                    else self.profile.read_timeout_sec
                )
                n_sec = min(batch_sz, self.end_lba - cur_lba)
                expected_bytes = n_sec * CDDA_SECTOR_BYTES
                data: Optional[bytes] = None
                last_err: str = ""
                attempts = 1 + retries_max
                for att in range(attempts):
                    if self._stop_evt.is_set():
                        break
                    self.read_attempts += 1
                    try:
                        if use_timed:
                            raw = self._read_batch_timed(
                                handle, cur_lba, n_sec, eff_timeout
                            )
                        else:
                            raw = self.backend.read_audio_sectors(handle, cur_lba, n_sec)
                        if len(raw) < expected_bytes:
                            raw = raw + (b"\x00" * (expected_bytes - len(raw)))
                        elif len(raw) > expected_bytes:
                            raw = raw[:expected_bytes]
                        data = raw
                        break
                    except Exception as exc:
                        self.read_errors += 1
                        last_err = str(exc)
                        if self.profile.dropout_on_error or att + 1 >= attempts:
                            break
                        self._stop_evt.wait(timeout=0.02)

                if self._stop_evt.is_set():
                    break

                if data is None:
                    # Push exact silence/dropout chunk immediately so live video glides/tears instead of hanging
                    dropout_bytes = b"\x00" * expected_bytes
                    self.ring.push(dropout_bytes, is_dropout=True)
                    if self.on_dropout is not None:
                        try:
                            self.on_dropout(cur_lba, last_err or "read error")
                        except Exception:
                            pass
                else:
                    self.ring.push(data, is_dropout=False)
                    self.sectors_read += n_sec
                cur_lba += n_sec
        except Exception as exc:
            if self.on_error is not None:
                try:
                    self.on_error(str(exc))
                except Exception:
                    pass
        finally:
            self.ring.mark_eof()
            self._close_handle()
            _unregister_active_reader(self)


# ---------------------------------------------------------------------
# 7. Live NBSC+ Session Feeder (44.1 kHz Stereo CD-DA Stream)
# ---------------------------------------------------------------------

class NBSCCDLiveFeeder:
    """
    Streams 44.1 kHz Red Book stereo CD-DA sectors from `CDDAReader` at real-time pace
    directly into an `NBSCLiveSession(sample_rate=44100)` without resampling.
    """

    def __init__(
        self,
        device: str,
        track: CDTrackInfo,
        *,
        buffer_profile: str = "live",
        realtime_pace: float = 1.0,
        chunk_sectors: int = 2,
        backend: Optional[OpticalBackend] = None,
        on_dropout: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        self.device = str(device)
        self.track = track
        self.buffer_profile = normalize_cd_buffer_profile(buffer_profile)
        self.realtime_pace = max(0.0, float(realtime_pace))
        self.chunk_bytes = max(1, int(chunk_sectors)) * CDDA_SECTOR_BYTES
        self.backend = backend or get_optical_backend()
        self.reader = CDDAReader(
            self.device,
            track.start_lba,
            track.end_lba,
            profile=self.buffer_profile,
            backend=self.backend,
            on_dropout=on_dropout,
        )
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start_into_session(self, session: Any) -> None:
        """Start background CDDA reader and real-time pump into `session`."""
        self._stop_evt.clear()
        self.reader.start()
        self._thread = threading.Thread(
            target=self._run_pump,
            args=(session,),
            daemon=True,
            name="NBSCCDLiveFeeder",
        )
        self._thread.start()

    def start_into_dcd(
        self,
        daemon: Any,
        lead_silence_sec: float = 0.35,
        trail_silence_sec: float = 2.0,
    ) -> None:
        """
        Stream Red Book 44.1 kHz stereo PCM16 sectors from the optical drive into
        `AutoDecodeSquelchDaemon(capture_mode="manual_feed")` so live DCD pilot lock
        and post-tail WAV/MP4 export execute automatically.
        """
        self._stop_evt.clear()
        self.reader.start()
        self._thread = threading.Thread(
            target=self._run_dcd_pump,
            args=(daemon, float(lead_silence_sec), float(trail_silence_sec)),
            daemon=True,
            name="NBSCCDDCDFeeder",
        )
        self._thread.start()

    def _pace_wait(self, t0: float, emitted_samples: int, session: Optional[Any] = None) -> float:
        was_paused = False
        while (
            session is not None
            and getattr(session, "is_paused", False)
            and not self._stop_evt.is_set()
            and not session._abort_evt.is_set()
        ):
            was_paused = True
            self._stop_evt.wait(timeout=0.025)
        if was_paused and self.realtime_pace > 0.0:
            t0 = time.monotonic() - (emitted_samples / float(CDDA_SAMPLE_RATE)) / self.realtime_pace

        if self.realtime_pace <= 0.0:
            return t0

        target_ts = t0 + (emitted_samples / float(CDDA_SAMPLE_RATE)) / self.realtime_pace
        now = time.monotonic()
        if (now - target_ts) > 0.25:
            return now - (emitted_samples / float(CDDA_SAMPLE_RATE)) / self.realtime_pace

        while not self._stop_evt.is_set():
            if session is not None and (session._abort_evt.is_set() or getattr(session, "is_paused", False)):
                return t0
            rem = target_ts - time.monotonic()
            if rem <= 0.0:
                break
            if self._stop_evt.wait(timeout=min(0.05, rem)):
                break
        return t0

    def _run_dcd_pump(self, daemon: Any, lead_silence_sec: float, trail_silence_sec: float) -> None:
        try:
            t0 = time.monotonic()
            emitted_samples = 0
            chunk_frames = max(1, self.chunk_bytes // (CDDA_CHANNELS * CDDA_SAMPLE_WIDTH))
            z_blk = array.array("h", [0] * (chunk_frames * CDDA_CHANNELS))

            lead_rem = max(0, int(round(lead_silence_sec * CDDA_SAMPLE_RATE)))
            while lead_rem > 0 and not self._stop_evt.is_set():
                if hasattr(daemon, "is_running") and not daemon.is_running():
                    return
                take = min(chunk_frames, lead_rem)
                daemon.feed_pcm_samples(z_blk[: take * CDDA_CHANNELS], channels=CDDA_CHANNELS)
                lead_rem -= take
                emitted_samples += take
                t0 = self._pace_wait(t0, emitted_samples, session=None)

            while not self._stop_evt.is_set():
                if hasattr(daemon, "is_running") and not daemon.is_running():
                    return
                t0 = self._pace_wait(t0, emitted_samples, session=None)
                if self._stop_evt.is_set():
                    break
                raw = self.reader.ring.read(self.chunk_bytes, timeout=0.25)
                if not raw:
                    st = self.reader.ring.stats()
                    if st["eof"] or st["closed"]:
                        break
                    continue
                n_frames = len(raw) // (CDDA_CHANNELS * CDDA_SAMPLE_WIDTH)
                if n_frames > 0:
                    arr_c = array.array("h")
                    arr_c.frombytes(raw[: n_frames * CDDA_CHANNELS * CDDA_SAMPLE_WIDTH])
                    if sys.byteorder != "little":
                        arr_c.byteswap()
                    daemon.feed_pcm_samples(arr_c, channels=CDDA_CHANNELS)
                    emitted_samples += n_frames
                    t0 = self._pace_wait(t0, emitted_samples, session=None)

            trail_rem = max(0, int(round(trail_silence_sec * CDDA_SAMPLE_RATE)))
            while trail_rem > 0 and not self._stop_evt.is_set():
                if hasattr(daemon, "is_running") and not daemon.is_running():
                    return
                take = min(chunk_frames, trail_rem)
                daemon.feed_pcm_samples(z_blk[: take * CDDA_CHANNELS], channels=CDDA_CHANNELS)
                trail_rem -= take
                emitted_samples += take
                t0 = self._pace_wait(t0, emitted_samples, session=None)
        except Exception:
            pass

    def _run_pump(self, session: Any) -> None:
        try:
            t0 = time.monotonic()
            emitted_samples = 0
            while not self._stop_evt.is_set() and not session._abort_evt.is_set():
                t0 = self._pace_wait(t0, emitted_samples, session)
                if self._stop_evt.is_set() or session._abort_evt.is_set():
                    break
                raw = self.reader.ring.read(self.chunk_bytes, timeout=0.25)
                if not raw:
                    st = self.reader.ring.stats()
                    if st["eof"] or st["closed"]:
                        break
                    continue
                n_frames = len(raw) // (CDDA_CHANNELS * CDDA_SAMPLE_WIDTH)
                if n_frames > 0:
                    session.feed_pcm(
                        raw[: n_frames * CDDA_CHANNELS * CDDA_SAMPLE_WIDTH],
                        channels=CDDA_CHANNELS,
                        sample_rate=CDDA_SAMPLE_RATE,
                    )
                    emitted_samples += n_frames
                    t0 = self._pace_wait(t0, emitted_samples, session)
            if not self._stop_evt.is_set() and not session._abort_evt.is_set():
                session.mark_eof()
        except Exception:
            if not self._stop_evt.is_set():
                try:
                    session.mark_eof()
                except Exception:
                    pass

    def stop(self, timeout: float = 2.0) -> None:
        """Stop feeder pump and underlying `CDDAReader` so drive FD closes cleanly."""
        self._stop_evt.set()
        self.reader.stop(timeout=timeout)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout)

    def get_buffer_stats(self) -> Dict[str, Any]:
        st = self.reader.ring.stats()
        st["profile_key"] = self.buffer_profile
        st["speed_x"] = int(self.reader.profile.speed_x)
        st["sectors_read"] = int(self.reader.sectors_read)
        st["read_errors"] = int(self.reader.read_errors)
        return st
