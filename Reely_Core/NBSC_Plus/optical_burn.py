#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
optical_burn.py - Cross-Platform Optical Burn Hooks, Queue Tickets & Disc Swipe
===============================================================================
Zero-raw-SCSI optical burning adapter layer, in-progress encode queue tickets,
and local-tab Red Book Audio CD track probing/decoding:

  - Ranked OS burning hooks (never writes raw SCSI MMC laser commands directly):
      * Linux  : `cdrdao` > `cdrskin` > `cdrecord` > `wodim` > `.cue`/`.wav` export
      * Windows: Native IMAPIv2 COM (`IMAPI2.dll`) > `ImgBurn` CLI > portable CLI > `.cue`/`.wav`
  - Pure-stdlib Red Book preparation: resamples any PCM WAV to 44,100 Hz 16-bit
    stereo (`L=R` if mono), pads to exact 588-sample sectors (`2,352` bytes), and
    enforces the 300-sector (4.0s) Red Book Audio minimum track duration.
  - Queued `EncodeTicket` + `OpticalBurnQueue`: lets the user start an encode,
    move to the `Optical Disc` subsection, arm pending encode tickets, walk away,
    wait for encode completion + OS file-finalization settle (~10s), auto-release
    active `CDDAReader` / `gvfsd-cdda` holders, and burn cleanly.
  - Local-tab Full Disc Swipe (`probe_disc_track_type` + `decode_disc_tracks`):
    peeks at track headers first so only tracks matching `tab_scope` (`"nbsc"` or
    `"archival"`) are ripped & decoded, skipping mismatched and ordinary music tracks.

Strictly pure Python stdlib at module import time (never eagerly imports
`numpy`, `scipy`, `PIL`, or `gi`).
"""

from __future__ import annotations

import array
from dataclasses import dataclass, field
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import uuid
import wave

from .optical_cd import (
    CDDA_BYTES_PER_SEC,
    CDDA_SAMPLE_RATE,
    CDDA_SECTOR_BYTES,
    CDDA_SECTORS_PER_SEC,
    CDTrackInfo,
    get_optical_backend,
    read_optical_toc,
    stop_active_readers,
)

try:
    from .optical_cd import _release_gvfsd_cdda_holders
except ImportError:  # pragma: no cover
    def _release_gvfsd_cdda_holders(_device: str, wait_sec: float = 1.0) -> bool:
        return False


REDBOOK_SECTOR_SAMPLES: int = 588
REDBOOK_MIN_SECTORS: int = 300  # 4.00 seconds Red Book minimum track length
REDBOOK_MAX_SECTORS: int = 360000  # 80m 00s standard CD-R / CD-RW capacity
DEFAULT_BURN_SETTLE_SEC: float = 10.0

_TRACK_PROGRESS_FRAC_RE = re.compile(r"(\d+)\s+of\s+(\d+)\s+MB", re.IGNORECASE)
_PCT_PROGRESS_RE = re.compile(r"(?:REELY_PROGRESS:|Total:\s*|\b)(\d{1,3})\s*%?", re.IGNORECASE)


# ---------------------------------------------------------------------
# 1. Pure-Stdlib Red Book WAV Preparation & CUE / TOC Generation
# ---------------------------------------------------------------------

def _sanitize_cdtext(text: str, max_len: int = 60) -> str:
    cleaned = "".join(ch if (32 <= ord(ch) < 127 and ch not in '"\\') else " " for ch in str(text or ""))
    collapsed = " ".join(cleaned.split()).strip()
    return (collapsed or "REELY_TRACK")[:max_len]


def _extract_win_letter(device: str) -> str:
    raw = str(device or "").strip()
    m = re.match(r"^(?:\\\\\.\\)?([A-Za-z]):", raw)
    return m.group(1).upper() if m else ""


def _read_pcm_as_stereo_44k1(src_wav: str) -> Tuple[array.array, int, bool]:
    """Read an 8/16-bit PCM WAV as signed 16-bit little-endian stereo frames at 44,100 Hz."""
    with wave.open(src_wav, "rb") as wf:
        ch = int(wf.getnchannels())
        sw = int(wf.getsampwidth())
        sr = int(wf.getframerate())
        nf = int(wf.getnframes())
        comp = wf.getcomptype()
        if comp != "NONE":
            raise ValueError(f"Compressed WAV not supported for CD audio: {comp}")
        if ch < 1 or sw not in (1, 2):
            raise ValueError(f"Unsupported WAV format ({ch}ch, {sw * 8}-bit PCM)")
        raw = wf.readframes(nf)

    if sw == 1:
        pcm = array.array("h", ((int(b) - 128) << 8 for b in raw))
    else:
        pcm = array.array("h")
        pcm.frombytes(raw)
        if sys.byteorder != "little":
            pcm.byteswap()

    # Normalize to 2 channels
    if ch == 1:
        stereo = array.array("h")
        stereo.extend(0 for _ in range(len(pcm) * 2))
        stereo[0::2] = pcm
        stereo[1::2] = pcm
    elif ch == 2:
        stereo = pcm
    else:
        n_frames = len(pcm) // ch
        stereo = array.array("h")
        for i in range(n_frames):
            base = i * ch
            stereo.append(pcm[base])
            stereo.append(pcm[base + 1])

    resampled = False
    if sr != CDDA_SAMPLE_RATE and len(stereo) >= 2:
        resampled = True
        in_frames = len(stereo) // 2
        out_frames = max(1, int(round(float(in_frames) * float(CDDA_SAMPLE_RATE) / float(max(1, sr)))))
        ratio = float(in_frames - 1) / float(max(1, out_frames - 1)) if out_frames > 1 else 0.0
        out_arr = array.array("h")
        for idx in range(out_frames):
            pos = idx * ratio
            i0 = int(pos)
            frac = pos - i0
            i1 = min(in_frames - 1, i0 + 1)
            l0, r0 = stereo[2 * i0], stereo[2 * i0 + 1]
            l1, r1 = stereo[2 * i1], stereo[2 * i1 + 1]
            lv = int(round(l0 + (l1 - l0) * frac))
            rv = int(round(r0 + (r1 - r0) * frac))
            out_arr.append(max(-32768, min(32767, lv)))
            out_arr.append(max(-32768, min(32767, rv)))
        stereo = out_arr

    return stereo, sr, resampled


def prepare_redbook_wav(src_wav: str, dst_wav: str) -> Dict[str, Any]:
    """
    Convert any uncompressed PCM WAV into a sector-aligned Red Book CD-DA WAV:
      - `44,100 Hz`, 16-bit signed PCM, 2 channels (duplicating mono cleanly)
      - Padded with zero-silence to an exact multiple of `588` samples (2,352 bytes/sector)
      - Padded to at least `300` sectors (4.00 seconds) per Red Book specification
    """
    if not src_wav or not os.path.isfile(src_wav):
        raise FileNotFoundError(f"Source WAV not found: {src_wav}")

    stereo, orig_sr, resampled = _read_pcm_as_stereo_44k1(src_wav)
    in_frames = len(stereo) // 2
    min_frames = REDBOOK_MIN_SECTORS * REDBOOK_SECTOR_SAMPLES
    target_frames = max(in_frames, min_frames)
    rem = target_frames % REDBOOK_SECTOR_SAMPLES
    if rem != 0:
        target_frames += REDBOOK_SECTOR_SAMPLES - rem
    padded_frames = max(0, target_frames - in_frames)
    if padded_frames > 0:
        stereo.extend(0 for _ in range(padded_frames * 2))

    os.makedirs(os.path.dirname(os.path.abspath(dst_wav)), exist_ok=True)
    out_bytes = array.array("h", stereo)
    if sys.byteorder != "little":
        out_bytes.byteswap()
    with wave.open(dst_wav, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(CDDA_SAMPLE_RATE)
        wf.writeframes(out_bytes.tobytes())

    sectors = target_frames // REDBOOK_SECTOR_SAMPLES
    return {
        "src_path": os.path.abspath(src_wav),
        "path": os.path.abspath(dst_wav),
        "title": _sanitize_cdtext(os.path.splitext(os.path.basename(src_wav))[0]),
        "orig_sample_rate": int(orig_sr),
        "resampled": bool(resampled),
        "frames": int(target_frames),
        "sectors": int(sectors),
        "padded_samples": int(padded_frames),
        "duration_sec": float(sectors) / float(CDDA_SECTORS_PER_SEC),
        "bytes": int(sectors * CDDA_SECTOR_BYTES),
    }


def inspect_wav_redbook_estimate(wav_path: str) -> Tuple[int, float]:
    """Quickly estimate Red Book sector count & seconds for an existing WAV file."""
    try:
        with wave.open(wav_path, "rb") as wf:
            sr = max(1, int(wf.getframerate()))
            nf = max(0, int(wf.getnframes()))
        dur = max(4.0, float(nf) / float(sr))
        sectors = max(REDBOOK_MIN_SECTORS, int(math.ceil(dur * CDDA_SECTORS_PER_SEC)))
        return sectors, float(sectors) / float(CDDA_SECTORS_PER_SEC)
    except Exception:
        return REDBOOK_MIN_SECTORS, float(REDBOOK_MIN_SECTORS) / float(CDDA_SECTORS_PER_SEC)


def generate_cue_sheet(
    track_entries: Sequence[Dict[str, Any]],
    disc_title: str = "REELY_DISC",
    *,
    relative_paths: bool = True,
) -> str:
    """Build a standard Red Book DAO `.cue` sheet (zero-gap `PREGAP 00:00:00` + CD-TEXT)."""
    lines: List[str] = [
        f'TITLE "{_sanitize_cdtext(disc_title)}"',
        'PERFORMER "Reely NBSC+"',
    ]
    for idx, entry in enumerate(track_entries, 1):
        wav_ref = os.path.basename(str(entry["path"])) if relative_paths else str(entry["path"])
        t_title = _sanitize_cdtext(str(entry.get("title") or f"Track {idx:02d}"))
        lines.extend([
            f'FILE "{wav_ref}" WAVE',
            f"  TRACK {idx:02d} AUDIO",
            f'    TITLE "{t_title}"',
            "    INDEX 01 00:00:00",
        ])
    return "\n".join(lines) + "\n"


def generate_cdrdao_toc(
    track_entries: Sequence[Dict[str, Any]],
    disc_title: str = "REELY_DISC",
    *,
    relative_paths: bool = True,
) -> str:
    """Build a `cdrdao` Red Book `CD_DA` TOC file with CD-TEXT metadata."""
    lines: List[str] = [
        "CD_DA",
        "CD_TEXT {",
        "  LANGUAGE_MAP {",
        "    0 : EN",
        "  }",
        "  LANGUAGE 0 {",
        f'    TITLE "{_sanitize_cdtext(disc_title)}"',
        '    PERFORMER "Reely NBSC+"',
        "  }",
        "}",
        "",
    ]
    for idx, entry in enumerate(track_entries, 1):
        wav_ref = os.path.basename(str(entry["path"])) if relative_paths else str(entry["path"])
        t_title = _sanitize_cdtext(str(entry.get("title") or f"Track {idx:02d}"))
        lines.extend([
            "TRACK AUDIO",
            "CD_TEXT {",
            "  LANGUAGE 0 {",
            f'    TITLE "{t_title}"',
            "  }",
            "}",
            f'FILE "{wav_ref}" 0',
            "",
        ])
    return "\n".join(lines)


def export_cue_bundle(
    wav_paths: Sequence[str],
    dest_dir: str,
    *,
    bundle_name: str = "reely_audio_cd",
    disc_title: str = "REELY_DISC",
) -> Dict[str, Any]:
    """
    Prepare sector-aligned 44.1 kHz Red Book track WAVs + `disc.cue` + `disc.toc`
    inside `dest_dir/<bundle_name>` so users can burn with any desktop or CLI tool.
    """
    if not wav_paths:
        raise ValueError("No WAV files supplied for CUE/WAV bundle export.")
    clean_bundle = re.sub(r"[^A-Za-z0-9._-]+", "_", str(bundle_name or "reely_audio_cd")).strip("_") or "reely_audio_cd"
    bundle_dir = os.path.join(os.path.abspath(dest_dir), clean_bundle)
    os.makedirs(bundle_dir, exist_ok=True)

    prepared: List[Dict[str, Any]] = []
    total_sectors = 0
    for idx, src in enumerate(wav_paths, 1):
        base = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.splitext(os.path.basename(src))[0]).strip("_") or f"track_{idx:02d}"
        dst = os.path.join(bundle_dir, f"track_{idx:02d}_{base[:42]}.wav")
        prep = prepare_redbook_wav(src, dst)
        prepared.append(prep)
        total_sectors += int(prep["sectors"])

    cue_path = os.path.join(bundle_dir, "disc.cue")
    toc_path = os.path.join(bundle_dir, "disc.toc")
    with open(cue_path, "w", encoding="utf-8") as f_cue:
        f_cue.write(generate_cue_sheet(prepared, disc_title=disc_title, relative_paths=True))
    with open(toc_path, "w", encoding="utf-8") as f_toc:
        f_toc.write(generate_cdrdao_toc(prepared, disc_title=disc_title, relative_paths=True))

    return {
        "ok": True,
        "bundle_dir": bundle_dir,
        "cue_path": cue_path,
        "toc_path": toc_path,
        "tracks": prepared,
        "total_sectors": total_sectors,
        "total_duration_sec": float(total_sectors) / float(CDDA_SECTORS_PER_SEC),
    }


# ---------------------------------------------------------------------
# 2. Ranked Cross-Platform Optical Burn Backend Hooks
# ---------------------------------------------------------------------

@dataclass(frozen=True)
class BurnBackendInfo:
    """Descriptor for an OS optical disc burning backend adapter."""

    key: str
    name: str
    rank: int
    platform: str
    binary_path: str
    supports_dao: bool
    supports_cdtext: bool
    supports_blank_rw: bool
    supports_speed_cap: bool
    available: bool
    note: str = ""

    @property
    def display_label(self) -> str:
        avail_tag = "Ready" if self.available else "Not Installed"
        return f"{self.name} [{avail_tag}]"


def _run_monitored_subprocess(
    cmd: Sequence[str],
    *,
    cwd: Optional[str] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    cancel_evt: Optional[threading.Event] = None,
    phase_label: str = "Burning Audio CD...",
    timeout_sec: float = 1800.0,
) -> Tuple[int, str]:
    """Execute a CLI burner command while parsing live progress & honoring cancellation."""
    proc = subprocess.Popen(
        list(cmd),
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        errors="replace",
    )
    lines: List[str] = []
    start_t = time.monotonic()
    try:
        while True:
            if cancel_evt is not None and cancel_evt.is_set():
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                return -99, "Cancelled by user."
            if (time.monotonic() - start_t) > float(timeout_sec):
                try:
                    proc.kill()
                except Exception:
                    pass
                return -98, f"Timed out after {int(timeout_sec)}s."

            line = proc.stdout.readline() if proc.stdout is not None else ""
            if line:
                clean = line.strip()
                if clean:
                    lines.append(clean)
                    if len(lines) > 120:
                        del lines[:-80]
                    if progress_cb is not None:
                        m_mb = _TRACK_PROGRESS_FRAC_RE.search(clean)
                        m_pct = _PCT_PROGRESS_RE.search(clean) if "REELY_PROGRESS:" in clean or "%" in clean else None
                        if m_mb:
                            cur_mb, tot_mb = float(m_mb.group(1)), max(1.0, float(m_mb.group(2)))
                            progress_cb(max(0.0, min(1.0, cur_mb / tot_mb)), f"{phase_label} ({clean[:72]})")
                        elif m_pct:
                            pct = max(0, min(100, int(m_pct.group(1))))
                            progress_cb(float(pct) / 100.0, f"{phase_label} ({pct}%)")
                continue

            rc = proc.poll()
            if rc is not None:
                break
            time.sleep(0.05)

        if proc.stdout is not None:
            rem = proc.stdout.read()
            if rem:
                for ln in rem.splitlines():
                    s = ln.strip()
                    if s:
                        lines.append(s)
        return int(proc.returncode or 0), "\n".join(lines[-20:])
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass


class OpticalBurnBackend:
    """Base contract for OS-native and CLI optical Audio CD burn hooks."""

    def info(self) -> BurnBackendInfo:
        raise NotImplementedError

    def blank_rw(
        self,
        device: str,
        *,
        speed_x: Optional[int] = None,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        raise NotImplementedError

    def burn_audio_tracks(
        self,
        device: str,
        prepared_tracks: Sequence[Dict[str, Any]],
        *,
        speed_x: Optional[int] = None,
        disc_title: str = "REELY_DISC",
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        raise NotImplementedError


class CdrdaoBurnBackend(OpticalBurnBackend):
    """Tier-1 Linux Red Book DAO Audio CD burner (`cdrdao`) with zero-gap & CD-TEXT."""

    def __init__(self, binary_path: Optional[str] = None, platform_name: str = "linux") -> None:
        self._bin = binary_path if binary_path is not None else (shutil.which("cdrdao") or "")
        self._plat = platform_name

    def info(self) -> BurnBackendInfo:
        return BurnBackendInfo(
            key="cdrdao",
            name="cdrdao (DAO + CD-TEXT)",
            rank=1 if not self._plat.startswith("win") else 3,
            platform=self._plat,
            binary_path=self._bin,
            supports_dao=True,
            supports_cdtext=True,
            supports_blank_rw=True,
            supports_speed_cap=True,
            available=bool(self._bin),
            note="Best for zero-gap Disc-At-Once NBSC+ audio tracks with CD-TEXT.",
        )

    def blank_rw(
        self,
        device: str,
        *,
        speed_x: Optional[int] = None,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        if not self._bin:
            return False, "cdrdao binary not found on PATH."
        cmd = [self._bin, "blank", "--device", str(device), "--blank-mode", "minimal"]
        if speed_x and int(speed_x) > 0:
            cmd.extend(["--speed", str(int(speed_x))])
        if progress_cb:
            progress_cb(0.05, f"Quick-blanking CD-RW via cdrdao ({device})...")
        rc, out = _run_monitored_subprocess(cmd, progress_cb=progress_cb, cancel_evt=cancel_evt, phase_label="Blanking CD-RW")
        return (rc == 0), ("Quick-blanked CD-RW cleanly." if rc == 0 else f"cdrdao blank failed (rc={rc}): {out}")

    def burn_audio_tracks(
        self,
        device: str,
        prepared_tracks: Sequence[Dict[str, Any]],
        *,
        speed_x: Optional[int] = None,
        disc_title: str = "REELY_DISC",
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        if not self._bin:
            return False, "cdrdao binary not found on PATH."
        if not prepared_tracks:
            return False, "No tracks prepared to burn."
        work_dir = os.path.dirname(os.path.abspath(str(prepared_tracks[0]["path"])))
        toc_path = os.path.join(work_dir, "reely_burn.toc")
        with open(toc_path, "w", encoding="utf-8") as fh:
            fh.write(generate_cdrdao_toc(prepared_tracks, disc_title=disc_title, relative_paths=True))
        cmd = [self._bin, "write", "--device", str(device)]
        if speed_x and int(speed_x) > 0:
            cmd.extend(["--speed", str(int(speed_x))])
        cmd.append(os.path.basename(toc_path))
        if progress_cb:
            progress_cb(0.05, f"Writing {len(prepared_tracks)} DAO track(s) via cdrdao...")
        rc, out = _run_monitored_subprocess(cmd, cwd=work_dir, progress_cb=progress_cb, cancel_evt=cancel_evt, phase_label="Burning (cdrdao)")
        return (rc == 0), (f"Burned {len(prepared_tracks)} Red Book track(s) via cdrdao." if rc == 0 else f"cdrdao write failed (rc={rc}): {out}")


class _CdrecordStyleBurnBackend(OpticalBurnBackend):
    """Shared adapter for `cdrskin`, `cdrecord`, and `wodim` CLI burners."""

    def __init__(
        self,
        *,
        key: str,
        name: str,
        rank: int,
        note: str,
        binary_path: Optional[str] = None,
        platform_name: str = "linux",
    ) -> None:
        self._key = key
        self._name = name
        self._rank = rank
        self._note = note
        self._bin = binary_path if binary_path is not None else (shutil.which(key) or "")
        self._plat = platform_name

    def info(self) -> BurnBackendInfo:
        return BurnBackendInfo(
            key=self._key,
            name=self._name,
            rank=self._rank,
            platform=self._plat,
            binary_path=self._bin,
            supports_dao=True,
            supports_cdtext=False,
            supports_blank_rw=True,
            supports_speed_cap=True,
            available=bool(self._bin),
            note=self._note,
        )

    def blank_rw(
        self,
        device: str,
        *,
        speed_x: Optional[int] = None,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        if not self._bin:
            return False, f"{self._key} binary not found on PATH."
        cmd = [self._bin, "-v", f"dev={device}", "blank=fast"]
        if speed_x and int(speed_x) > 0:
            cmd.append(f"speed={int(speed_x)}")
        if progress_cb:
            progress_cb(0.05, f"Quick-blanking CD-RW via {self._key}...")
        rc, out = _run_monitored_subprocess(cmd, progress_cb=progress_cb, cancel_evt=cancel_evt, phase_label=f"Blanking ({self._key})")
        return (rc == 0), (f"Quick-blanked CD-RW via {self._key}." if rc == 0 else f"{self._key} blank failed (rc={rc}): {out}")

    def burn_audio_tracks(
        self,
        device: str,
        prepared_tracks: Sequence[Dict[str, Any]],
        *,
        speed_x: Optional[int] = None,
        disc_title: str = "REELY_DISC",
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        if not self._bin:
            return False, f"{self._key} binary not found on PATH."
        if not prepared_tracks:
            return False, "No tracks prepared to burn."
        cmd = [self._bin, "-v", f"dev={device}", "-dao", "-audio", "-pad"]
        if speed_x and int(speed_x) > 0:
            cmd.append(f"speed={int(speed_x)}")
        cmd.extend(str(t["path"]) for t in prepared_tracks)
        if progress_cb:
            progress_cb(0.05, f"Writing {len(prepared_tracks)} DAO track(s) via {self._key}...")
        rc, out = _run_monitored_subprocess(cmd, progress_cb=progress_cb, cancel_evt=cancel_evt, phase_label=f"Burning ({self._key})")
        return (rc == 0), (f"Burned {len(prepared_tracks)} Red Book track(s) via {self._key}." if rc == 0 else f"{self._key} burn failed (rc={rc}): {out}")


class WindowsImapi2BurnBackend(OpticalBurnBackend):
    """Tier-1 built-in Windows IMAPIv2 COM burner via hidden PowerShell (no extra install)."""

    def __init__(self, powershell_bin: Optional[str] = None, platform_name: Optional[str] = None) -> None:
        plat = (platform_name or sys.platform).lower()
        self._is_win = plat.startswith("win")
        self._ps = powershell_bin if powershell_bin is not None else (
            (shutil.which("powershell") or shutil.which("pwsh") or "") if self._is_win else ""
        )

    def info(self) -> BurnBackendInfo:
        return BurnBackendInfo(
            key="imapi2",
            name="Windows IMAPIv2 (Built-in Native)",
            rank=1,
            platform="win32",
            binary_path=self._ps,
            supports_dao=False,
            supports_cdtext=False,
            supports_blank_rw=True,
            supports_speed_cap=True,
            available=bool(self._is_win and self._ps),
            note="Built-in Windows IMAPI2 Track-At-Once Red Book PCM writer (zero third-party tools).",
        )

    def _run_ps(
        self,
        script: str,
        *,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
        phase_label: str = "Burning (IMAPIv2)",
    ) -> Tuple[bool, str]:
        if not self._ps:
            return False, "Windows PowerShell / IMAPI2 host not available."
        cmd = [
            self._ps,
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-Command",
            script,
        ]
        rc, out = _run_monitored_subprocess(cmd, progress_cb=progress_cb, cancel_evt=cancel_evt, phase_label=phase_label)
        return (rc == 0), out

    def blank_rw(
        self,
        device: str,
        *,
        speed_x: Optional[int] = None,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        drv = _extract_win_letter(device)
        if not drv:
            return False, f"Invalid Windows optical drive identifier: {device}"
        script = (
            "$ErrorActionPreference='Stop';"
            "$dm=New-Object -ComObject IMAPI2.MsftDiscMaster2;"
            "$rec=$null;"
            "foreach($id in $dm){$r=New-Object -ComObject IMAPI2.MsftDiscRecorder2;$r.InitializeDiscRecorder($id);"
            f"if(($r.VolumePathNames -join ',') -match '{drv}:'){{$rec=$r;break}}}};"
            "if(-not $rec){throw 'Optical recorder not found'};"
            "$er=New-Object -ComObject IMAPI2.MsftDiscFormat2Erase;"
            "$er.Recorder=$rec;$er.ClientName='Reely';$er.FullErase=$false;"
            "Write-Output 'REELY_PROGRESS:10';"
            "$er.EraseMedia();"
            "Write-Output 'REELY_PROGRESS:100';"
        )
        ok, out = self._run_ps(script, progress_cb=progress_cb, cancel_evt=cancel_evt, phase_label="Blanking CD-RW (IMAPIv2)")
        return ok, ("Quick-blanked CD-RW via Windows IMAPIv2." if ok else f"IMAPIv2 erase failed: {out}")

    def burn_audio_tracks(
        self,
        device: str,
        prepared_tracks: Sequence[Dict[str, Any]],
        *,
        speed_x: Optional[int] = None,
        disc_title: str = "REELY_DISC",
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        drv = _extract_win_letter(device)
        if not drv:
            return False, f"Invalid Windows optical drive identifier: {device}"
        if not prepared_tracks:
            return False, "No tracks prepared to burn."

        work_dir = os.path.dirname(os.path.abspath(str(prepared_tracks[0]["path"])))
        raw_paths: List[str] = []
        for idx, t in enumerate(prepared_tracks, 1):
            raw_p = os.path.join(work_dir, f"imapi_track_{idx:02d}.pcm")
            with wave.open(str(t["path"]), "rb") as wf:
                pcm_bytes = wf.readframes(wf.getnframes())
            with open(raw_p, "wb") as fp:
                fp.write(pcm_bytes)
            raw_paths.append(raw_p.replace("'", "''"))

        ps_arr = "@(" + ",".join(f"'{p}'" for p in raw_paths) + ")"
        spd_cmd = f"try{{$tao.SetWriteSpeed({int(speed_x) * 75},$false)}}catch{{}};" if (speed_x and int(speed_x) > 0) else ""
        script = (
            "$ErrorActionPreference='Stop';"
            "$dm=New-Object -ComObject IMAPI2.MsftDiscMaster2;"
            "$rec=$null;"
            "foreach($id in $dm){$r=New-Object -ComObject IMAPI2.MsftDiscRecorder2;$r.InitializeDiscRecorder($id);"
            f"if(($r.VolumePathNames -join ',') -match '{drv}:'){{$rec=$r;break}}}};"
            "if(-not $rec){throw 'Optical recorder not found'};"
            "$tao=New-Object -ComObject IMAPI2.MsftDiscFormat2TrackAtOnce;"
            "$tao.Recorder=$rec;$tao.ClientName='Reely';"
            "$tao.PrepareMedia();"
            f"{spd_cmd}"
            f"$tracks={ps_arr};$n=$tracks.Count;$i=0;"
            "foreach($tp in $tracks){"
            "$i++;$pct=[int]([math]::Round((($i-1)*100.0)/[math]::Max(1,$n)));Write-Output \"REELY_PROGRESS:$pct\";"
            "$stm=New-Object -ComObject ADODB.Stream;$stm.Type=1;$stm.Open();$stm.LoadFromFile($tp);$stm.Position=0;"
            "$tao.AddAudioTrack($stm);$stm.Close();"
            "};"
            "$tao.ReleaseMedia();Write-Output 'REELY_PROGRESS:100';"
        )
        ok, out = self._run_ps(script, progress_cb=progress_cb, cancel_evt=cancel_evt, phase_label="Burning (Windows IMAPIv2)")
        return ok, (f"Burned {len(prepared_tracks)} Red Book track(s) via Windows IMAPIv2." if ok else f"IMAPIv2 write failed: {out}")


class ImgBurnBackend(OpticalBurnBackend):
    """Tier-2 Windows ImgBurn CLI adapter (`/MODE WRITE /SRC <cue> /DEST <X:>`)."""

    def __init__(self, binary_path: Optional[str] = None, platform_name: Optional[str] = None) -> None:
        plat = (platform_name or sys.platform).lower()
        self._is_win = plat.startswith("win")
        self._bin = binary_path if binary_path is not None else self._find_imgburn()

    def _find_imgburn(self) -> str:
        if not self._is_win:
            return ""
        hit = shutil.which("ImgBurn") or shutil.which("ImgBurn.exe") or ""
        if hit:
            return hit
        for env_k in ("ProgramFiles(x86)", "ProgramFiles"):
            base = os.environ.get(env_k, "")
            if base:
                cand = os.path.join(base, "ImgBurn", "ImgBurn.exe")
                if os.path.isfile(cand):
                    return cand
        return ""

    def info(self) -> BurnBackendInfo:
        return BurnBackendInfo(
            key="imgburn",
            name="ImgBurn CLI (DAO + CUE)",
            rank=2,
            platform="win32",
            binary_path=self._bin,
            supports_dao=True,
            supports_cdtext=True,
            supports_blank_rw=True,
            supports_speed_cap=True,
            available=bool(self._is_win and self._bin),
            note="Windows GUI-automated DAO Audio CD writer using CUE sheets.",
        )

    def blank_rw(
        self,
        device: str,
        *,
        speed_x: Optional[int] = None,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        if not self._bin:
            return False, "ImgBurn.exe not found."
        drv = _extract_win_letter(device)
        if not drv:
            return False, f"Invalid Windows drive letter: {device}"
        cmd = [self._bin, "/MODE", "DISCOVERY", "/DEST", f"{drv}:", "/ERASE", "/START", "/CLOSE", "/NOIMAGEDETAILS"]
        if progress_cb:
            progress_cb(0.10, f"Erasing CD-RW via ImgBurn ({drv}:)...")
        rc, out = _run_monitored_subprocess(cmd, progress_cb=progress_cb, cancel_evt=cancel_evt, phase_label="Erasing (ImgBurn)")
        return (rc == 0), ("Erased CD-RW via ImgBurn." if rc == 0 else f"ImgBurn erase failed (rc={rc}): {out}")

    def burn_audio_tracks(
        self,
        device: str,
        prepared_tracks: Sequence[Dict[str, Any]],
        *,
        speed_x: Optional[int] = None,
        disc_title: str = "REELY_DISC",
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        if not self._bin:
            return False, "ImgBurn.exe not found."
        drv = _extract_win_letter(device)
        if not drv:
            return False, f"Invalid Windows drive letter: {device}"
        if not prepared_tracks:
            return False, "No tracks prepared to burn."
        work_dir = os.path.dirname(os.path.abspath(str(prepared_tracks[0]["path"])))
        cue_path = os.path.join(work_dir, "disc.cue")
        with open(cue_path, "w", encoding="utf-8") as fh:
            fh.write(generate_cue_sheet(prepared_tracks, disc_title=disc_title, relative_paths=True))
        cmd = [self._bin, "/MODE", "WRITE", "/SRC", cue_path, "/DEST", f"{drv}:", "/START", "/CLOSE", "/NOIMAGEDETAILS"]
        if speed_x and int(speed_x) > 0:
            cmd.extend(["/SPEED", f"{int(speed_x)}x"])
        if progress_cb:
            progress_cb(0.05, f"Burning CUE via ImgBurn ({drv}:)...")
        rc, out = _run_monitored_subprocess(cmd, cwd=work_dir, progress_cb=progress_cb, cancel_evt=cancel_evt, phase_label="Burning (ImgBurn)")
        return (rc == 0), (f"Burned {len(prepared_tracks)} Red Book track(s) via ImgBurn." if rc == 0 else f"ImgBurn write failed (rc={rc}): {out}")


class CueExportOnlyBackend(OpticalBurnBackend):
    """Universal zero-burner fallback exporting ready-to-burn Red Book `.cue` + `.toc` + WAVs."""

    def __init__(self, export_root: Optional[str] = None) -> None:
        self._export_root = export_root

    def info(self) -> BurnBackendInfo:
        return BurnBackendInfo(
            key="cue_only",
            name="CUE / WAV Bundle Export Only",
            rank=99,
            platform="all",
            binary_path="",
            supports_dao=True,
            supports_cdtext=True,
            supports_blank_rw=False,
            supports_speed_cap=False,
            available=True,
            note="Generates sector-aligned 44.1 kHz WAV tracks + disc.cue + disc.toc for any burner.",
        )

    def blank_rw(
        self,
        device: str,
        *,
        speed_x: Optional[int] = None,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        return True, "Skipped physical erase (CUE Export Only)."

    def burn_audio_tracks(
        self,
        device: str,
        prepared_tracks: Sequence[Dict[str, Any]],
        *,
        speed_x: Optional[int] = None,
        disc_title: str = "REELY_DISC",
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_evt: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        base_dir = self._export_root or os.path.expanduser("~/Downloads")
        ts = time.strftime("%Y%m%d_%H%M%S")
        res = export_cue_bundle(
            [str(t["src_path"] if "src_path" in t else t["path"]) for t in prepared_tracks],
            base_dir,
            bundle_name=f"Reely_AudioCD_{ts}",
            disc_title=disc_title,
        )
        if progress_cb:
            progress_cb(1.0, f"Exported CUE/WAV bundle -> {res['bundle_dir']}")
        return True, f"Exported CUE/WAV bundle ({len(res['tracks'])} track(s)) -> {res['bundle_dir']}"


def detect_burn_backends(platform_name: Optional[str] = None) -> List[OpticalBurnBackend]:
    """Return optical burn backends ordered by OS capability & reliability rank."""
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win"):
        candidates: List[OpticalBurnBackend] = [
            WindowsImapi2BurnBackend(platform_name=plat),
            ImgBurnBackend(platform_name=plat),
            CdrdaoBurnBackend(platform_name=plat),
            _CdrecordStyleBurnBackend(
                key="cdrskin",
                name="cdrskin (libburnia)",
                rank=4,
                note="Portable libburnia CLI DAO burner.",
                platform_name=plat,
            ),
            _CdrecordStyleBurnBackend(
                key="cdrecord",
                name="cdrecord (schilytools)",
                rank=5,
                note="Classic schilytools CLI Audio CD burner.",
                platform_name=plat,
            ),
            CueExportOnlyBackend(),
        ]
    else:
        candidates = [
            CdrdaoBurnBackend(platform_name=plat),
            _CdrecordStyleBurnBackend(
                key="cdrskin",
                name="cdrskin (libburnia)",
                rank=2,
                note="Modern kernel-friendly libburnia DAO Audio CD writer.",
                platform_name=plat,
            ),
            _CdrecordStyleBurnBackend(
                key="cdrecord",
                name="cdrecord (schilytools)",
                rank=3,
                note="Classic upstream Audio CD writer.",
                platform_name=plat,
            ),
            _CdrecordStyleBurnBackend(
                key="wodim",
                name="wodim (cdrkit legacy fallback)",
                rank=4,
                note="Legacy Linux CLI Audio CD writer fallback.",
                platform_name=plat,
            ),
            CueExportOnlyBackend(),
        ]
    candidates.sort(key=lambda b: int(b.info().rank))
    return candidates


def select_burn_backend(preferred: str = "auto", platform_name: Optional[str] = None) -> OpticalBurnBackend:
    """Resolve `"auto"` or an explicit burner key to the best available `OpticalBurnBackend`."""
    backends = detect_burn_backends(platform_name=platform_name)
    pref = str(preferred or "auto").strip().lower()
    if pref and pref != "auto":
        for be in backends:
            inf = be.info()
            if inf.key == pref and inf.available:
                return be
    for be in backends:
        if be.info().available:
            return be
    return CueExportOnlyBackend()


# ---------------------------------------------------------------------
# 3. Queued Encode Tickets & Auto-Burn Queue Engine
# ---------------------------------------------------------------------

class EncodeTicket:
    """
    Represents an in-progress NBSC+ or Data/Archival encode task whose finished
    WAV path can be armed on `Optical Disc` immediately while encoding runs.
    """

    def __init__(self, category: str, label: str, ticket_id: Optional[str] = None) -> None:
        self.ticket_id: str = ticket_id or uuid.uuid4().hex[:8]
        self.category: str = "nbsc" if str(category).lower() == "nbsc" else "archival"
        self.label: str = str(label or "Encoding WAV").strip()
        self.created_at: float = time.monotonic()
        self.done_event: threading.Event = threading.Event()
        self.ok: bool = False
        self.wav_path: str = ""
        self.error: str = ""

    def complete(self, wav_path: str) -> None:
        self.wav_path = str(wav_path or "")
        self.ok = bool(self.wav_path and os.path.isfile(self.wav_path))
        if not self.ok and not self.error:
            self.error = f"Encoded WAV missing on completion: {self.wav_path}"
        self.done_event.set()

    def fail(self, error: str) -> None:
        self.ok = False
        self.error = str(error or "Encode failed.")
        self.done_event.set()

    def is_pending(self) -> bool:
        return not self.done_event.is_set()

    @property
    def display_label(self) -> str:
        if self.is_pending():
            return f"[IN PROGRESS] {self.label}"
        if self.ok and self.wav_path:
            return f"[READY] {os.path.basename(self.wav_path)}"
        return f"[FAILED] {self.label}"


@dataclass
class OpticalBurnJob:
    """Queued optical disc burn (or CUE export) task supporting file paths and `EncodeTicket`s."""

    items: List[Dict[str, Any]]
    device: str
    category: str = "nbsc"
    backend_key: str = "auto"
    speed_x: int = 4
    blank_rw_confirmed: bool = False
    settle_sec: float = DEFAULT_BURN_SETTLE_SEC
    disc_title: str = "REELY_DISC"
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    state: str = "queued"
    progress: float = 0.0
    detail: str = "Queued..."
    ok: Optional[bool] = None
    message: str = ""
    export_dir: Optional[str] = None
    cancel_evt: threading.Event = field(default_factory=threading.Event, repr=False)


class OpticalBurnQueue:
    """
    Dedicated background optical burn queue that waits on armed `EncodeTicket`s,
    runs an OS file-finalization settle delay (~10s), prepares Red Book WAVs,
    releases active readers/GVFS locks, and burns tracks cleanly without blocking UI.
    """

    def __init__(
        self,
        *,
        on_update: Optional[Callable[[Dict[str, Any]], None]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
        burn_backend_resolver: Optional[Callable[[str], OpticalBurnBackend]] = None,
        optical_backend_provider: Optional[Callable[[], Any]] = None,
        activity_logger: Optional[Any] = None,
        release_holders_fn: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: List[OpticalBurnJob] = []
        self._current: Optional[OpticalBurnJob] = None
        self._last_finished: Optional[OpticalBurnJob] = None
        self._stop = False
        self._on_update = on_update
        self._log_cb = log_cb
        self._resolve_burner = burn_backend_resolver or (lambda k: select_burn_backend(k))
        self._get_optical = optical_backend_provider or get_optical_backend
        self._activity_logger = activity_logger
        self._release_holders = release_holders_fn or _release_gvfsd_cdda_holders
        self._worker = threading.Thread(target=self._run_loop, daemon=True, name="OpticalBurnQueue")
        self._worker.start()

    def _emit_log(self, text: str) -> None:
        if self._log_cb is not None:
            try:
                self._log_cb(text)
            except Exception:
                pass

    def _notify(self) -> None:
        if self._on_update is not None:
            try:
                self._on_update(self.snapshot())
            except Exception:
                pass

    def enqueue(self, job: OpticalBurnJob) -> str:
        with self._cond:
            self._pending.append(job)
            self._cond.notify_all()
        self._emit_log(f"\n[OPTICAL BURN QUEUE] Enqueued job {job.job_id} ({len(job.items)} item(s)) -> {job.device or 'auto'}\n")
        self._notify()
        return job.job_id

    def cancel_current(self) -> bool:
        with self._lock:
            cur = self._current
            if cur is None:
                return False
            cur.cancel_evt.set()
            cur.detail = "Cancelling..."
        self._notify()
        return True

    def cancel_all(self) -> int:
        count = 0
        with self._cond:
            for j in self._pending:
                j.cancel_evt.set()
                j.state = "cancelled"
                j.ok = False
                j.message = "Cancelled."
                count += 1
            self._pending.clear()
            if self._current is not None:
                self._current.cancel_evt.set()
                count += 1
            self._cond.notify_all()
        self._notify()
        return count

    def stop(self, timeout: float = 2.0) -> None:
        with self._cond:
            self._stop = True
            if self._current is not None:
                self._current.cancel_evt.set()
            self._cond.notify_all()
        if self._worker.is_alive():
            self._worker.join(timeout=timeout)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            cur = self._current
            fin = self._last_finished
            q_len = len(self._pending)
            active = cur is not None or q_len > 0
            ref = cur or fin
            return {
                "active": active,
                "queued_count": q_len,
                "current_job_id": ref.job_id if ref else "",
                "state": ref.state if ref else "idle",
                "progress": float(ref.progress) if ref else 0.0,
                "detail": ref.detail if ref else "Idle",
                "ok": ref.ok if ref else None,
                "message": ref.message if ref else "",
            }

    def _run_loop(self) -> None:
        while True:
            with self._cond:
                while (not self._stop) and (not self._pending):
                    self._cond.wait(timeout=0.5)
                if self._stop:
                    return
                job = self._pending.pop(0)
                self._current = job
            try:
                self._execute_job(job)
            except Exception as exc:
                job.ok = False
                job.state = "failed"
                job.message = f"Optical burn worker error: {exc}"
                job.detail = job.message
                self._emit_log(f"\n[OPTICAL BURN ERROR] {job.message}\n")
            finally:
                with self._lock:
                    self._last_finished = job
                    self._current = None
                self._notify()

    def _set_job_state(self, job: OpticalBurnJob, state: str, progress: float, detail: str) -> None:
        job.state = state
        job.progress = max(0.0, min(1.0, float(progress)))
        job.detail = detail
        self._notify()

    def _wait_encode_tickets(self, job: OpticalBurnJob) -> Tuple[Optional[List[str]], bool, str]:
        paths: List[str] = []
        waited_any = False
        for idx, item in enumerate(job.items, 1):
            tkt_obj = item.get("ticket")
            kind = str(item.get("kind") or ("ticket" if tkt_obj is not None else "file")).lower()
            if kind == "ticket" and tkt_obj is not None:
                tkt: EncodeTicket = tkt_obj
                if tkt.is_pending():
                    waited_any = True
                    self._set_job_state(
                        job,
                        "waiting_encode",
                        0.05,
                        f"Waiting for encode ticket ({idx}/{len(job.items)}): {tkt.label}...",
                    )
                    while not tkt.done_event.is_set():
                        if job.cancel_evt.is_set():
                            return None, waited_any, "Burn job cancelled while waiting for encode."
                        time.sleep(0.15)
                if not tkt.ok or not tkt.wav_path or not os.path.isfile(tkt.wav_path):
                    err_m = tkt.error or "Encode ticket failed or produced no WAV."
                    return None, waited_any, f"Aborted burn: {err_m}"
                paths.append(tkt.wav_path)
            else:
                p = str(item.get("path", "")).strip()
                if not p or not os.path.isfile(p):
                    return None, waited_any, f"Selected WAV file missing: {p}"
                paths.append(p)
        return paths, waited_any, ""

    def _settle_files(self, job: OpticalBurnJob, wav_paths: Sequence[str]) -> bool:
        settle_target = max(0.0, float(job.settle_sec))
        if settle_target <= 0.0:
            return True
        # Wait settle_target seconds while confirming OS file sizes have stabilized
        t_start = time.monotonic()
        last_sizes = [os.path.getsize(p) if os.path.isfile(p) else -1 for p in wav_paths]
        stable_checks = 0
        while True:
            if job.cancel_evt.is_set():
                return False
            elapsed = time.monotonic() - t_start
            cur_sizes = [os.path.getsize(p) if os.path.isfile(p) else -1 for p in wav_paths]
            if cur_sizes == last_sizes and all(s > 44 for s in cur_sizes):
                stable_checks += 1
            else:
                stable_checks = 0
                last_sizes = cur_sizes
            rem = max(0.0, settle_target - elapsed)
            self._set_job_state(
                job,
                "settling",
                0.08 + 0.07 * min(1.0, elapsed / max(0.1, settle_target)),
                f"Settling finalized WAV on OS disk ({rem:.0f}s remaining)...",
            )
            if elapsed >= settle_target and stable_checks >= 1:
                return True
            time.sleep(min(0.25, max(0.05, rem)))

    def _execute_job(self, job: OpticalBurnJob) -> None:
        wav_paths, waited_any, err_w = self._wait_encode_tickets(job)
        if wav_paths is None:
            job.ok = False
            job.state = "cancelled" if job.cancel_evt.is_set() else "failed"
            job.message = err_w
            job.detail = err_w
            self._emit_log(f"\n[OPTICAL BURN] {err_w}\n")
            return

        if waited_any or float(job.settle_sec) > 0.0:
            if not self._settle_files(job, wav_paths):
                job.ok = False
                job.state = "cancelled"
                job.message = "Burn job cancelled during OS file-finalization settle."
                job.detail = job.message
                return

        backend = self._resolve_burner(job.backend_key)
        b_info = backend.info()
        if b_info.key == "cue_only" and job.export_dir and isinstance(backend, CueExportOnlyBackend):
            backend = CueExportOnlyBackend(export_root=job.export_dir)

        with tempfile.TemporaryDirectory(prefix="reely_cdburn_") as tmp_dir:
            self._set_job_state(job, "preparing", 0.16, f"Preparing {len(wav_paths)} Red Book track(s) (44.1 kHz, 588-sample aligned)...")
            prepared: List[Dict[str, Any]] = []
            total_sectors = 0
            try:
                for idx, src_p in enumerate(wav_paths, 1):
                    if job.cancel_evt.is_set():
                        job.ok = False
                        job.state = "cancelled"
                        job.message = "Burn preparation cancelled."
                        job.detail = job.message
                        return
                    dst_p = os.path.join(tmp_dir, f"track_{idx:02d}.wav")
                    prep = prepare_redbook_wav(src_p, dst_p)
                    prepared.append(prep)
                    total_sectors += int(prep["sectors"])
            except Exception as exc:
                job.ok = False
                job.state = "failed"
                job.message = f"Red Book track prep failed: {exc}"
                job.detail = job.message
                self._emit_log(f"\n[OPTICAL BURN ERROR] {job.message}\n")
                return

            if total_sectors > REDBOOK_MAX_SECTORS:
                tot_m = int((total_sectors / CDDA_SECTORS_PER_SEC) // 60)
                job.ok = False
                job.state = "failed"
                job.message = f"Selection ({tot_m} min) exceeds 80-minute CD-R/CD-RW limit."
                job.detail = job.message
                return

            if b_info.key != "cue_only":
                dev = str(job.device or "").strip()
                if not dev:
                    drives = self._get_optical().enumerate_drives()
                    dev = drives[0].device if drives else ""
                if not dev:
                    job.ok = False
                    job.state = "failed"
                    job.message = "No optical burner drive detected."
                    job.detail = job.message
                    return

                self._set_job_state(job, "preflight", 0.22, f"Releasing drive locks on {dev}...")
                stop_active_readers(dev)
                try:
                    self._release_holders(dev)
                except Exception:
                    pass

                opt_be = self._get_optical()
                drv_info = opt_be.probe_drive_status(dev)
                if not drv_info.disc_present:
                    job.ok = False
                    job.state = "failed"
                    job.message = f"No disc detected in {dev} (status={drv_info.status})."
                    job.detail = job.message
                    return

                is_blank = str(drv_info.disc_type).lower() == "blank"
                if not is_blank:
                    if not job.blank_rw_confirmed:
                        job.ok = False
                        job.state = "failed"
                        job.message = f"Disc in {dev} is not blank (type={drv_info.disc_type}). Confirm quick-blanking CD-RW before burning."
                        job.detail = job.message
                        return
                    self._set_job_state(job, "blanking", 0.28, f"Quick-blanking CD-RW in {dev}...")
                    ok_blk, msg_blk = backend.blank_rw(
                        dev,
                        speed_x=job.speed_x,
                        progress_cb=lambda f, txt: self._set_job_state(job, "blanking", 0.25 + 0.20 * f, txt),
                        cancel_evt=job.cancel_evt,
                    )
                    if not ok_blk:
                        job.ok = False
                        job.state = "failed"
                        job.message = msg_blk
                        job.detail = msg_blk
                        self._emit_log(f"\n[OPTICAL BURN ERROR] {msg_blk}\n")
                        return
            else:
                dev = job.device or "CUE_EXPORT"

            def _burn_prog(frac: float, txt: str) -> None:
                base_p = 0.45 if (b_info.key != "cue_only" and job.blank_rw_confirmed) else 0.25
                self._set_job_state(job, "burning", base_p + (1.0 - base_p) * frac, txt)

            self._set_job_state(job, "burning", 0.45, f"Writing disc via {b_info.name}...")
            ok_burn, msg_burn = backend.burn_audio_tracks(
                dev,
                prepared,
                speed_x=job.speed_x,
                disc_title=job.disc_title,
                progress_cb=_burn_prog,
                cancel_evt=job.cancel_evt,
            )
            job.ok = bool(ok_burn)
            job.state = "complete" if ok_burn else ("cancelled" if job.cancel_evt.is_set() else "failed")
            job.progress = 1.0 if ok_burn else job.progress
            job.message = msg_burn
            job.detail = msg_burn
            self._emit_log(f"\n[OPTICAL BURN] {msg_burn}\n")
            if self._activity_logger is not None and hasattr(self._activity_logger, "log"):
                try:
                    self._activity_logger.log(
                        "OPTICAL_BURN",
                        "SUCCESS" if ok_burn else "FAILED",
                        {
                            "Device": dev,
                            "Backend": b_info.key,
                            "Tracks": len(prepared),
                            "Duration": f"{total_sectors / CDDA_SECTORS_PER_SEC:.1f}s",
                            "Message": msg_burn,
                        },
                    )
                except Exception:
                    pass


# ---------------------------------------------------------------------
# 4. Fast Track Header Probe & Local-Tab Full Disc Swipe
# ---------------------------------------------------------------------

def _read_track_sectors_raw(
    device: str,
    start_lba: int,
    n_sectors: int,
    *,
    optical_backend: Optional[Any] = None,
    cancel_evt: Optional[threading.Event] = None,
    batch_sectors: int = 32,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> bytes:
    be = optical_backend or get_optical_backend()
    stop_active_readers(device, timeout=1.5)
    handle = be.open_device(device)
    chunks: List[bytes] = []
    done = 0
    try:
        while done < n_sectors:
            if cancel_evt is not None and cancel_evt.is_set():
                break
            take = min(int(batch_sectors), n_sectors - done)
            chunks.append(be.read_audio_sectors(handle, int(start_lba) + done, take))
            done += take
            if progress_cb is not None:
                progress_cb(done, n_sectors)
    finally:
        try:
            be.close_device(handle)
        except Exception:
            pass
    return b"".join(chunks)


def _pcm_to_mono_int16(raw_cdda: bytes) -> array.array:
    pcm = array.array("h")
    pcm.frombytes(raw_cdda[: len(raw_cdda) - (len(raw_cdda) % 4)])
    if sys.byteorder != "little":
        pcm.byteswap()
    n_fr = len(pcm) // 2
    out = array.array("h")
    out.extend(((pcm[2 * i] + pcm[2 * i + 1]) >> 1) for i in range(n_fr))
    return out


def _detect_kcs_sync_in_samples(samples_i16: Sequence[int], sample_rate: int = CDDA_SAMPLE_RATE) -> bool:
    """Fast pure-Python probe checking whether samples carry a Data & Archival KCS pilot + `SYNC_HEADER`."""
    from Reely_Core.Data_Archival.modem import PROFILES, SYNC_HEADER, TapeModem

    n = len(samples_i16)
    if n < sample_rate // 2:
        return False

    for prof_name in ("standard", "turbo", "vintage"):
        if prof_name not in PROFILES:
            continue
        modem = TapeModem(profile_name=prof_name, sample_rate=sample_rate)
        spb = modem.spb
        if n <= spb * 40:
            continue
        idx = 0
        while idx < n - spb * 40:
            win_len = min(n - idx, sample_rate * 2)
            win_sl = samples_i16[idx : idx + win_len]
            pk = max(max(win_sl), -min(win_sl))
            squelch = min(2000.0, max(150.0, pk * 0.15))

            pilot_locked = -1
            consec = 0
            while idx < n - spb * 30:
                bit_sl = samples_i16[idx : idx + spb]
                if max(max(bit_sl), -min(bit_sl)) > squelch:
                    mp, sp, _ = modem.bit_powers(samples_i16, idx)
                    if (mp / (mp + sp + 1e-9)) > 0.82:
                        consec += 1
                        if consec >= 15:
                            pilot_locked = idx
                            break
                    else:
                        consec = 0
                else:
                    consec = 0
                idx += spb

            if pilot_locked < 0:
                break

            curr = pilot_locked
            while curr < n - spb * 12:
                if modem.bit_score(samples_i16, curr) < 0:
                    edge = modem.find_start_edge(samples_i16, curr)
                    if edge >= 0 and edge + spb * 90 < n:
                        sync_buf = bytearray()
                        p = edge
                        for _b in range(8):
                            bval = 0
                            for bit_i in range(8):
                                pos = int(p + (bit_i + 1) * spb)
                                if modem.bit_score(samples_i16, pos) >= 0:
                                    bval |= 1 << bit_i
                            sync_buf.append(bval)
                            p += int(11 * spb)
                        if bytes(sync_buf) == SYNC_HEADER:
                            return True
                        # Try exact modem track extraction fallback on first frame
                    curr += spb * 2
                    break
                curr += spb
    return False


def probe_disc_track_type(
    device: str,
    track: CDTrackInfo,
    *,
    optical_backend: Optional[Any] = None,
    peek_sec: float = 6.5,
    cancel_evt: Optional[threading.Event] = None,
) -> str:
    """
    Fast pre-probe reading up to `peek_sec` seconds from an Audio CD track to classify:
      - `"nbsc"`     : NBSC+ video/audio carrier (valid N2 CRC-16 leader verified)
      - `"archival"` : Data & Archival KCS/RARC/BlockText carrier (`SYNC_HEADER` verified)
      - `"other"`    : Non-Reely audio (ordinary music, silence, noise)
    """
    n_peek = min(int(track.sector_count), max(75, int(round(float(peek_sec) * CDDA_SECTORS_PER_SEC))))
    raw = _read_track_sectors_raw(
        device,
        track.start_lba,
        n_peek,
        optical_backend=optical_backend,
        cancel_evt=cancel_evt,
    )
    if (cancel_evt is not None and cancel_evt.is_set()) or len(raw) < CDDA_SECTOR_BYTES:
        return "other"

    pcm_st = array.array("h")
    pcm_st.frombytes(raw[: len(raw) - (len(raw) % 4)])
    if sys.byteorder != "little":
        pcm_st.byteswap()
    left_f = [float(pcm_st[2 * i]) / 32768.0 for i in range(len(pcm_st) // 2)]

    try:
        from Reely_Core.NBSC_Plus.nbsc_live import NBSCStreamVerifier

        ver = NBSCStreamVerifier(sample_rate=CDDA_SAMPLE_RATE, verify_timeout_sec=max(2.0, float(peek_sec) + 0.5))
        step = 4096
        for i in range(0, len(left_f), step):
            ver.feed(left_f[i : i + step])
            if ver.state == "VERIFIED" and ver.header is not None:
                return "nbsc"
        ver.finish_eof()
        if ver.state == "VERIFIED" and ver.header is not None:
            return "nbsc"
    except Exception:
        pass

    mono_i16 = _pcm_to_mono_int16(raw)
    try:
        if _detect_kcs_sync_in_samples(mono_i16, sample_rate=CDDA_SAMPLE_RATE):
            return "archival"
    except Exception:
        pass

    return "other"


def decode_disc_tracks(
    device: str,
    *,
    tab_scope: str,
    track_numbers: Optional[Sequence[int]] = None,
    output_dir: str,
    optical_backend: Optional[Any] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    cancel_evt: Optional[threading.Event] = None,
    nbsc_decoder_fn: Optional[Callable[[str, int, str], Dict[str, Any]]] = None,
    archival_decoder_fn: Optional[Callable[[str, int, str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Decode selected tracks (or Full Disc Swipe when `track_numbers is None`), scoped
    strictly to `tab_scope` (`"nbsc"` for Video Encoding, `"archival"` for Data & Archival).

    Mismatched Reely tracks and ordinary music tracks fail the fast header probe
    and are skipped without ripping the full track. Matching tracks are streamed
    to a temp 44.1 kHz WAV one at a time, decoded, and cleaned up immediately.
    """
    scope = "nbsc" if str(tab_scope).lower() == "nbsc" else "archival"
    be = optical_backend or get_optical_backend()
    toc = read_optical_toc(device, backend=be)
    aud_tracks = list(toc.audio_tracks or toc.tracks)
    if track_numbers is not None:
        wanted = set(int(n) for n in track_numbers)
        targets = [t for t in aud_tracks if int(t.track_number) in wanted]
    else:
        targets = aud_tracks

    os.makedirs(output_dir, exist_ok=True)
    decoded: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    cancelled = False

    if nbsc_decoder_fn is None:
        def _default_nbsc_dec(wav_p: str, trk_no: int, out_d: str) -> Dict[str, Any]:
            from Reely_Core.NBSC_Plus.nbsc_codec import NBSCVideoCodec

            mp4_out = os.path.join(out_d, f"disc_track_{trk_no:02d}_decoded_nbsc.mp4")
            return NBSCVideoCodec.decode_nbsc_wav_to_mp4(wav_p, mp4_out, movie_restore_dar=True)
        nbsc_decoder_fn = _default_nbsc_dec

    if archival_decoder_fn is None:
        def _default_arc_dec(wav_p: str, trk_no: int, out_d: str) -> Dict[str, Any]:
            from Reely_Core.Data_Archival.modem import TapeArchive, TapeModem

            trk_out = os.path.join(out_d, f"disc_track_{trk_no:02d}")
            os.makedirs(trk_out, exist_ok=True)
            with open(wav_p, "rb") as wf:
                raw_w = wf.read()
            last_err = None
            for pname in ("standard", "turbo", "vintage"):
                try:
                    m = TapeModem(profile_name=pname, sample_rate=CDDA_SAMPLE_RATE)
                    arcs = m.decode_from_wav_bytes(raw_w)
                    extracted: List[Dict[str, Any]] = []
                    for ab in arcs:
                        extracted.extend(TapeArchive.unpack(ab, output_dir=trk_out))
                    return {"ok": True, "profile": pname, "files": extracted, "output_dir": trk_out}
                except Exception as exc:
                    last_err = exc
            raise RuntimeError(f"Archival demodulation failed on Track {trk_no:02d}: {last_err}")
        archival_decoder_fn = _default_arc_dec

    n_total = max(1, len(targets))
    for idx, trk in enumerate(targets):
        if cancel_evt is not None and cancel_evt.is_set():
            cancelled = True
            break
        t_no = int(trk.track_number)
        if progress_cb:
            progress_cb(float(idx) / float(n_total), f"Probing Track {t_no:02d}/{len(targets)} on {device}...")

        detected = probe_disc_track_type(device, trk, optical_backend=be, cancel_evt=cancel_evt)
        if cancel_evt is not None and cancel_evt.is_set():
            cancelled = True
            break
        if track_numbers is None and detected != scope:
            skipped.append({"track": t_no, "detected_type": detected, "reason": f"Skipped ({detected} track; tab scope={scope})"})
            continue

        with tempfile.NamedTemporaryFile(prefix=f"reely_cd_t{t_no:02d}_", suffix=".wav", delete=False) as tf:
            tmp_wav = tf.name
        try:
            if progress_cb:
                progress_cb(
                    (float(idx) + 0.25) / float(n_total),
                    f"Ripping Track {t_no:02d} ({trk.sector_count} sectors)...",
                )
            raw = _read_track_sectors_raw(device, trk.start_lba, trk.sector_count, optical_backend=be, cancel_evt=cancel_evt)
            if cancel_evt is not None and cancel_evt.is_set():
                cancelled = True
                break
            with wave.open(tmp_wav, "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(CDDA_SAMPLE_RATE)
                wf.writeframes(raw)

            if progress_cb:
                progress_cb(
                    (float(idx) + 0.65) / float(n_total),
                    f"Decoding Track {t_no:02d} ({scope})...",
                )
            if scope == "nbsc":
                dec_res = nbsc_decoder_fn(tmp_wav, t_no, output_dir)
            else:
                dec_res = archival_decoder_fn(tmp_wav, t_no, output_dir)
            decoded.append({"track": t_no, "type": scope, "result": dec_res})
        except Exception as exc:
            failed.append({"track": t_no, "error": str(exc)})
        finally:
            try:
                if os.path.isfile(tmp_wav):
                    os.remove(tmp_wav)
            except OSError:
                pass

    if progress_cb and not cancelled:
        progress_cb(1.0, f"Disc swipe complete: {len(decoded)} decoded, {len(skipped)} skipped, {len(failed)} failed.")
    return {
        "ok": (len(failed) == 0 and not cancelled),
        "device": device,
        "tab_scope": scope,
        "decoded": decoded,
        "skipped": skipped,
        "failed": failed,
        "cancelled": cancelled,
    }
