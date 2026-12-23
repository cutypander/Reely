"""
audio_hw.py - Audio Hardware Routing, Tape Deck I/O & Live Signal VU Meter
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Architectural Intent:
    Abstracts cross-platform audio I/O (Windows, Linux, and macOS via
    `sounddevice`, with optional Linux PipeWire/PulseAudio/ALSA CLI fallback)
    so users can explicitly choose which physical audio jack sends sound TO the
    cassette deck (Output Sink) and which physical jack receives sound FROM the
    cassette deck (Input Source).

    Why this exists:
    Many modern setups use USB microphones with built-in headphone jacks (like
    an AKG C44-USB) alongside motherboard 3.5mm Line-In / Line-Out jacks. Relying
    solely on the OS default device often routes cassette playback or recording
    to the wrong physical jack.

    Key Capabilities:
    1. `DeviceManager`:
       - Queries `sounddevice` across Windows/Linux/macOS (falling back to Linux
         `pactl` only if `sounddevice` is unavailable) to enumerate all physical
         and virtual Inputs and Outputs, automatically filtering internal loopback
         monitors when using `pactl` fallback.
       - Persists user-selected Input and Output devices to `audio_config.json`
         and gracefully falls back to OS defaults if a USB device is unplugged.
    2. `AudioHardware`:
       - Streams `.wav` files to the chosen Output device via `sounddevice` (or
         Linux `pw-play`/`paplay`/`aplay` fallback) after a configurable user
         countdown so the user has time to press RECORD + PLAY on the deck.
       - Captures 48 kHz 16-bit mono PCM audio from the chosen Input device via
         `sounddevice` (or Linux capture fallback) with guaranteed WAV header flush.
       - Renders a real-time ASCII VU meter (`live_signal_meter`) to verify cable
         continuity and recording volume levels before committing to a full tape pass.
"""

import os
import sys
sys.dont_write_bytecode = True

import array
import atexit
from collections import deque
import cmath
from contextlib import contextmanager
from datetime import datetime
import json
import math
import re
import signal
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import wave
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


# Track all spawned PipeWire / ALSA / Pulse child processes so clean shutdown or
# force-abort never leaks lingering background audio streams.
_CHILD_PROCS_LOCK = threading.Lock()
_ACTIVE_CHILD_PROCS: "set[subprocess.Popen]" = set()


def _register_child_proc(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    with _CHILD_PROCS_LOCK:
        dead = {p for p in _ACTIVE_CHILD_PROCS if p.poll() is not None}
        if dead:
            _ACTIVE_CHILD_PROCS.difference_update(dead)
        _ACTIVE_CHILD_PROCS.add(proc)


def _unregister_child_proc(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    with _CHILD_PROCS_LOCK:
        _ACTIVE_CHILD_PROCS.discard(proc)


def _safe_terminate_proc(
    proc: Optional[subprocess.Popen],
    timeout: float = 1.5,
    force_kill: bool = False,
) -> None:
    """Terminate or kill a subprocess and close its stdout pipe without hanging."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            if force_kill:
                proc.kill()
            else:
                proc.terminate()
        stdout = getattr(proc, "stdout", None)
        if stdout is not None:
            try:
                stdout.close()
            except Exception:
                pass
        if proc.poll() is None:
            proc.wait(timeout=max(0.05, float(timeout)))
    except Exception:
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=0.4)
        except Exception:
            pass
    finally:
        _unregister_child_proc(proc)


def _cleanup_all_child_procs() -> None:
    with _CHILD_PROCS_LOCK:
        procs = list(_ACTIVE_CHILD_PROCS)
        _ACTIVE_CHILD_PROCS.clear()
    for p in procs:
        _safe_terminate_proc(p, timeout=0.3, force_kill=True)


atexit.register(_cleanup_all_child_procs)


def _is_linux() -> bool:
    """Return True when running on Linux (enables PipeWire/Pulse/ALSA CLI fallbacks)."""
    return sys.platform.startswith("linux")


def _import_sounddevice() -> Tuple[Optional[Any], Optional[str]]:
    """Safely import `sounddevice` without raising on missing PortAudio/package."""
    try:
        import sounddevice as sd  # type: ignore

        return sd, None
    except Exception as exc:
        return None, str(exc)


def _resolve_sd_device_index(
    dev: Optional[Dict[str, Any]],
    *,
    is_input: bool,
    sd_mod: Any = None,
) -> Optional[int]:
    """Resolve a PortAudio device index for `sounddevice` (`None` uses OS default)."""
    if not isinstance(dev, dict):
        return None
    name = str(dev.get("name", "") or "").strip()
    dev_id = str(dev.get("id", "") or "").strip()
    if (name == "default" or dev_id == "default") and dev.get("sd_index") is None:
        return None

    sd = sd_mod
    if sd is None:
        sd, _ = _import_sounddevice()
    if sd is None:
        return None

    try:
        devices = list(sd.query_devices())
    except Exception:
        return None

    ch_key = "max_input_channels" if is_input else "max_output_channels"
    sd_idx = dev.get("sd_index")
    if sd_idx is not None:
        try:
            idx = int(sd_idx)
            if 0 <= idx < len(devices) and int(devices[idx].get(ch_key, 0) or 0) > 0:
                if not name or str(devices[idx].get("name", "")).strip() == name:
                    return idx
        except (TypeError, ValueError):
            pass

    if name:
        for idx, info in enumerate(devices):
            if int(info.get(ch_key, 0) or 0) > 0 and str(info.get("name", "")).strip() == name:
                return idx

    desc = str(dev.get("desc", "") or "").strip()
    if desc:
        for idx, info in enumerate(devices):
            if int(info.get(ch_key, 0) or 0) > 0:
                dn = str(info.get("name", "")).strip()
                if dn and (dn == desc or desc.startswith(dn + " (")):
                    return idx

    if dev.get("backend") == "sounddevice" and dev_id:
        try:
            idx = int(dev_id)
            if 0 <= idx < len(devices) and int(devices[idx].get(ch_key, 0) or 0) > 0:
                return idx
        except (TypeError, ValueError):
            pass

    return None


class _SoundDeviceStdinWriter:
    def __init__(self, adapter: "_SoundDeviceOutputAdapter") -> None:
        self._adapter = adapter

    def write(self, data: bytes) -> int:
        return self._adapter.write_bytes(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self._adapter.terminate()


class _SoundDeviceOutputAdapter:
    """File-like `.stdin` streaming output adapter backed by `sounddevice.OutputStream`."""

    def __init__(
        self,
        sample_rate: int,
        channels: int,
        output_device: Optional[Dict[str, Any]] = None,
        *,
        latency: float = 0.05,
        sd_mod: Any = None,
    ) -> None:
        import numpy as np

        self._np = np
        self.sample_rate = max(8000, int(sample_rate))
        self.channels = max(1, min(2, int(channels)))
        self._lock = threading.RLock()
        self._closed = False
        self._remainder = b""
        sd = sd_mod
        if sd is None:
            sd, err = _import_sounddevice()
            if sd is None:
                raise AudioHWError(
                    f"sounddevice unavailable: {err}. Install it with: pip install sounddevice"
                )
        dev_idx = _resolve_sd_device_index(output_device, is_input=False, sd_mod=sd)
        self._stream = sd.OutputStream(
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype="int16",
            device=dev_idx,
            latency=float(latency),
        )
        self._stream.start()
        self.stdin = _SoundDeviceStdinWriter(self)

    def write_bytes(self, pcm_bytes: bytes) -> int:
        if not pcm_bytes:
            return 0
        frame_bytes = 2 * self.channels
        with self._lock:
            if self._closed:
                raise BrokenPipeError("sounddevice OutputStream closed")
            buf = self._remainder + bytes(pcm_bytes)
            usable = (len(buf) // frame_bytes) * frame_bytes
            self._remainder = buf[usable:]
            stream = self._stream
        if usable <= 0:
            return len(pcm_bytes)
        arr = self._np.frombuffer(buf[:usable], dtype="<i2").astype(self._np.int16, copy=False)
        arr = arr.reshape(-1, self.channels)
        stream.write(arr)
        return len(pcm_bytes)

    def poll(self) -> Optional[int]:
        with self._lock:
            return 0 if self._closed else None

    def terminate(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            stream = self._stream
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def kill(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            stream = self._stream
        if stream is not None:
            try:
                stream.abort()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def wait(self, timeout: Optional[float] = None) -> int:
        return 0


class _SoundDeviceStdoutReader:
    def __init__(self, adapter: "_SoundDeviceInputAdapter") -> None:
        self._adapter = adapter

    def read(self, n_bytes: int) -> bytes:
        return self._adapter.read_bytes(n_bytes)

    def close(self) -> None:
        self._adapter.terminate()


class _SoundDeviceInputAdapter:
    """File-like `.stdout` blocking capture adapter backed by `sounddevice.InputStream`."""

    def __init__(
        self,
        sample_rate: int,
        channels: int,
        input_device: Optional[Dict[str, Any]] = None,
        *,
        blocksize: int = 1024,
        sd_mod: Any = None,
    ) -> None:
        import numpy as np

        self._np = np
        self.sample_rate = max(8000, int(sample_rate))
        self.channels = max(1, min(2, int(channels)))
        self._lock = threading.RLock()
        self._closed = False
        sd = sd_mod
        if sd is None:
            sd, err = _import_sounddevice()
            if sd is None:
                raise AudioHWError(
                    f"sounddevice unavailable: {err}. Install it with: pip install sounddevice"
                )
        dev_idx = _resolve_sd_device_index(input_device, is_input=True, sd_mod=sd)
        self._stream = sd.InputStream(
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype="int16",
            device=dev_idx,
            blocksize=max(64, int(blocksize)),
        )
        self._stream.start()
        self.stdout = _SoundDeviceStdoutReader(self)

    def read_bytes(self, n_bytes: int) -> bytes:
        with self._lock:
            if self._closed:
                return b""
            stream = self._stream
        n_frames = max(1, int(n_bytes) // (2 * self.channels))
        try:
            data, _overflowed = stream.read(n_frames)
        except Exception:
            return b""
        with self._lock:
            if self._closed:
                return b""
        if data is None or len(data) == 0:
            return b""
        arr = self._np.asarray(data, dtype="<i2")
        return arr.tobytes()

    def poll(self) -> Optional[int]:
        with self._lock:
            return 0 if self._closed else None

    def terminate(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            stream = self._stream
        if stream is not None:
            try:
                stream.abort()
            except Exception:
                try:
                    stream.stop()
                except Exception:
                    pass
            try:
                stream.close()
            except Exception:
                pass

    def kill(self) -> None:
        self.terminate()

    def wait(self, timeout: Optional[float] = None) -> int:
        return 0


def _build_gentle_cue_pcm(kind: str = "lock", sample_rate: int = 48000) -> bytes:
    """
    Synthesize a soft, non-startling 16-bit mono chime in pure Python.
    Used to warn the user gently when carrier lock engages or decoding finishes.
    """
    if kind == "done":
        notes = [(523.25, 0.085), (659.25, 0.085), (783.99, 0.14)]
    else:
        notes = [(523.25, 0.09), (659.25, 0.13)]
    out = array.array("h")
    two_pi = 2.0 * math.pi
    amp = 0.16 * 32767.0
    for freq, dur_sec in notes:
        n_samp = max(1, int(round(dur_sec * sample_rate)))
        edge = max(1, min(n_samp // 3, int(0.015 * sample_rate)))
        for i in range(n_samp):
            env = 1.0
            if i < edge:
                env = i / float(edge)
            elif i > (n_samp - edge):
                env = (n_samp - i) / float(edge)
            val = int(round(amp * env * math.sin(two_pi * freq * (i / float(sample_rate)))))
            out.append(max(-32767, min(32767, val)))
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def _resolve_pw_target(dev: Optional[Dict[str, Any]]) -> str:
    """
    Resolve a persistent PipeWire node target from a device dictionary.
    Prefer the stable node `name` (e.g. `alsa_input.pci-0000_09_00.6.analog-stereo`)
    over ephemeral numeric `id`, which changes across Pulse/PipeWire restarts.
    """
    if not isinstance(dev, dict):
        return "default"
    name = str(dev.get("name", "") or "").strip()
    if name and name != "default":
        return name
    dev_id = str(dev.get("id", "") or "").strip()
    return dev_id if dev_id else "default"


def _play_gentle_cue(kind: str = "lock", output_device: Optional[Dict[str, Any]] = None) -> None:
    """Play a gentle chime asynchronously via `sounddevice` (or Linux CLI fallback)."""
    sd, _ = _import_sounddevice()
    pw_play = paplay = aplay = None
    if sd is None:
        if not _is_linux():
            return
        pw_play = shutil.which("pw-play")
        paplay = shutil.which("paplay")
        aplay = shutil.which("aplay")
        if not (pw_play or paplay or aplay):
            return

    def _worker() -> None:
        tmp_path = ""
        proc: Optional[subprocess.Popen] = None
        try:
            pcm = _build_gentle_cue_pcm(kind=kind, sample_rate=48000)
            if sd is not None:
                import numpy as np

                arr = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                dev_idx = _resolve_sd_device_index(output_device, is_input=False, sd_mod=sd)
                sd.play(arr, samplerate=48000, device=dev_idx)
                sd.wait()
                return

            fd, tmp_path = tempfile.mkstemp(prefix=f"cassette_cue_{kind}_", suffix=".wav")
            os.close(fd)
            with wave.open(tmp_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(48000)
                wf.writeframes(pcm)
            out_name = (output_device or {}).get("name", "default")
            pw_target = _resolve_pw_target(output_device)
            if pw_play:
                cmd = (
                    ["pw-play", "--target", pw_target, tmp_path]
                    if pw_target != "default"
                    else ["pw-play", tmp_path]
                )
            elif paplay:
                cmd = ["paplay", "-d", out_name, tmp_path] if out_name != "default" else ["paplay", tmp_path]
            else:
                cmd = ["aplay", "-q", tmp_path]
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _register_child_proc(proc)
            proc.wait(timeout=2.0)
        except Exception:
            if proc is not None and proc.poll() is None:
                _safe_terminate_proc(proc, timeout=0.2, force_kill=True)
        finally:
            _unregister_child_proc(proc)
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    threading.Thread(target=_worker, daemon=True, name=f"GentleCue_{kind}").start()

from Reely_Core.core.paths import (
    PROJECT_ROOT as BASE_DIR,
    AUDIO_CONFIG_FILE as CONFIG_FILE,
    LEGACY_AUDIO_CONFIG_FILE as LEGACY_CONFIG_FILE,
    CONVERTED_DIR,
    RECEIVED_DIR,
)


class AudioHWError(Exception):
    """Raised when audio device enumeration, playback, recording, or conversion fails."""
    pass


class DeviceManager:
    """
    Discovers PipeWire / PulseAudio input sources and output sinks and manages
    persistent hardware selection in `logs/audio_config.json`.
    """

    _cache_ts: float = 0.0
    _cached_devices: Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]] = None
    _CACHE_TTL_SEC: float = 1.5

    @classmethod
    def get_devices(cls, force_refresh: bool = False) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Discovers all available audio inputs (sources) and outputs (sinks) with a
        short 1.5s TTL cache, using cross-platform `sounddevice` primarily and
        Linux `pactl` only as a fallback when `sounddevice` is unavailable.

        Returns:
            Tuple of `(input_sources, output_sinks)`, where each element is a
            dictionary containing `'id'`, `'name'`, `'desc'`, and `'is_default'`.

        Raises:
            AudioHWError: If device discovery fails across available backends.
        """
        now = time.monotonic()
        if not force_refresh and cls._cached_devices is not None and (now - cls._cache_ts) < cls._CACHE_TTL_SEC:
            src_copy = [dict(s) for s in cls._cached_devices[0]]
            snk_copy = [dict(s) for s in cls._cached_devices[1]]
            return src_copy, snk_copy

        sd, sd_err = _import_sounddevice()
        if sd is not None:
            try:
                devices = list(sd.query_devices())
                try:
                    hostapis = list(sd.query_hostapis())
                except Exception:
                    hostapis = []

                def_in_idx: Optional[int] = None
                def_out_idx: Optional[int] = None
                def_hostapi: Optional[int] = None
                try:
                    def_dev = getattr(getattr(sd, "default", None), "device", (None, None))
                    if isinstance(def_dev, (tuple, list)) and len(def_dev) >= 2:
                        def_in_idx = int(def_dev[0]) if def_dev[0] is not None and int(def_dev[0]) >= 0 else None
                        def_out_idx = int(def_dev[1]) if def_dev[1] is not None and int(def_dev[1]) >= 0 else None
                except Exception:
                    pass
                try:
                    dha = getattr(getattr(sd, "default", None), "hostapi", None)
                    if dha is not None and int(dha) >= 0:
                        def_hostapi = int(dha)
                except Exception:
                    pass

                # Deduplicate multi-API hosts (e.g. Windows MME/DirectSound/WASAPI) by preferring
                # default_hostapi whenever it exposes both capture inputs and playback outputs.
                if def_hostapi is not None:
                    has_in_dha = any(
                        int(d.get("hostapi", -1)) == def_hostapi and int(d.get("max_input_channels", 0) or 0) > 0
                        for d in devices
                    )
                    has_out_dha = any(
                        int(d.get("hostapi", -1)) == def_hostapi and int(d.get("max_output_channels", 0) or 0) > 0
                        for d in devices
                    )
                    filter_hostapi = def_hostapi if (has_in_dha and has_out_dha) else None
                else:
                    filter_hostapi = None

                sources: List[Dict[str, Any]] = []
                sinks: List[Dict[str, Any]] = []
                for idx, d in enumerate(devices):
                    ha_idx = int(d.get("hostapi", 0) or 0)
                    if filter_hostapi is not None and ha_idx != filter_hostapi:
                        continue
                    dev_name = str(d.get("name", f"Device {idx}") or f"Device {idx}").strip()
                    ha_name = ""
                    if 0 <= ha_idx < len(hostapis):
                        ha_name = str(hostapis[ha_idx].get("name", "") or "").strip()
                    desc = dev_name if (filter_hostapi is not None or not ha_name) else f"{dev_name} ({ha_name})"
                    in_ch = int(d.get("max_input_channels", 0) or 0)
                    out_ch = int(d.get("max_output_channels", 0) or 0)
                    sr_def = float(d.get("default_samplerate", 48000.0) or 48000.0)

                    base_meta = {
                        "id": str(idx),
                        "sd_index": idx,
                        "name": dev_name,
                        "desc": desc,
                        "backend": "sounddevice",
                        "hostapi": ha_name,
                        "max_input_channels": in_ch,
                        "max_output_channels": out_ch,
                        "default_samplerate": sr_def,
                    }
                    if in_ch > 0:
                        in_entry = dict(base_meta)
                        in_entry["is_default"] = (idx == def_in_idx)
                        sources.append(in_entry)
                    if out_ch > 0:
                        out_entry = dict(base_meta)
                        out_entry["is_default"] = (idx == def_out_idx)
                        sinks.append(out_entry)

                if sources and not any(s["is_default"] for s in sources):
                    sources[0]["is_default"] = True
                if sinks and not any(s["is_default"] for s in sinks):
                    sinks[0]["is_default"] = True

                cls._cached_devices = (sources, sinks)
                cls._cache_ts = time.monotonic()
                return [dict(s) for s in sources], [dict(s) for s in sinks]
            except Exception as e:
                if not _is_linux():
                    raise AudioHWError(f"Failed to query audio devices via sounddevice: {e}")

        if not _is_linux():
            raise AudioHWError(
                f"Python package 'sounddevice' is required for audio device discovery ({sd_err}). "
                "Install it with: pip install sounddevice"
            )

        def_source = ""
        def_sink = ""
        try:
            r_src = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True, timeout=3)
            if r_src.returncode == 0:
                def_source = r_src.stdout.strip()
            r_snk = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True, timeout=3)
            if r_snk.returncode == 0:
                def_sink = r_snk.stdout.strip()
        except Exception:
            pass

        # Enumerate input sources (Linux pactl fallback)
        sources = []
        try:
            res_src = subprocess.run(["pactl", "list", "sources"], capture_output=True, text=True, timeout=3)
            curr: Dict[str, Any] = {}
            for line in res_src.stdout.splitlines():
                line = line.strip()
                if line.startswith("Source #"):
                    if curr and "name" in curr:
                        sources.append(curr)
                    curr = {"id": line.split("#", 1)[1].strip()}
                elif line.startswith("Name:"):
                    curr["name"] = line.split(":", 1)[1].strip()
                elif line.startswith("Description:"):
                    curr["desc"] = line.split(":", 1)[1].strip()
            if curr and "name" in curr:
                sources.append(curr)
        except Exception as e:
            raise AudioHWError(f"Failed to query audio inputs: {e}")

        # Enumerate output sinks (Linux pactl fallback)
        sinks = []
        try:
            res_snk = subprocess.run(["pactl", "list", "sinks"], capture_output=True, text=True, timeout=3)
            curr = {}
            for line in res_snk.stdout.splitlines():
                line = line.strip()
                if line.startswith("Sink #"):
                    if curr and "name" in curr:
                        sinks.append(curr)
                    curr = {"id": line.split("#", 1)[1].strip()}
                elif line.startswith("Name:"):
                    curr["name"] = line.split(":", 1)[1].strip()
                elif line.startswith("Description:"):
                    curr["desc"] = line.split(":", 1)[1].strip()
            if curr and "name" in curr:
                sinks.append(curr)
        except Exception as e:
            raise AudioHWError(f"Failed to query audio outputs: {e}")

        # Filter out output-monitor loopback sources so only real capture inputs appear
        real_sources: List[Dict[str, Any]] = []
        for s in sources:
            if not s["name"].endswith(".monitor"):
                s["is_default"] = (s["name"] == def_source)
                real_sources.append(s)

        for snk in sinks:
            snk["is_default"] = (snk["name"] == def_sink)

        cls._cached_devices = (real_sources, sinks)
        cls._cache_ts = time.monotonic()
        return [dict(s) for s in real_sources], [dict(s) for s in sinks]

    @staticmethod
    def is_same_device(
        dev_a: Optional[Dict[str, Any]],
        dev_b: Optional[Dict[str, Any]],
    ) -> bool:
        """Return True when two device descriptors refer to the same audio endpoint."""
        if not dev_a or not dev_b:
            return False
        sdi_a = dev_a.get("sd_index")
        sdi_b = dev_b.get("sd_index")
        if sdi_a is not None and sdi_b is not None:
            try:
                if int(sdi_a) == int(sdi_b):
                    return True
            except (TypeError, ValueError):
                pass
        na = str(dev_a.get("name", "") or "").strip()
        nb = str(dev_b.get("name", "") or "").strip()
        if na and nb and na != "default" and nb != "default":
            return na == nb
        ida = str(dev_a.get("id", "") or "").strip()
        idb = str(dev_b.get("id", "") or "").strip()
        if ida and idb and ida != "default" and idb != "default":
            return ida == idb
        return na == nb and bool(na)

    @staticmethod
    def load_config() -> Dict[str, Any]:
        """Loads saved input/output and Reely Route monitor configuration from disk."""
        for path in (CONFIG_FILE, LEGACY_CONFIG_FILE):
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        data.setdefault("input", None)
                        data.setdefault("output", None)
                        data.setdefault("monitor_output", None)
                        data["monitor_enabled"] = bool(data.get("monitor_enabled", False))
                        return data
                except Exception:
                    pass
        return {
            "input": None,
            "output": None,
            "monitor_output": None,
            "monitor_enabled": False,
        }

    @staticmethod
    def save_config(
        input_device: Optional[Dict[str, str]],
        output_device: Optional[Dict[str, str]],
        monitor_output: Any = ...,
        monitor_enabled: Any = ...,
    ) -> None:
        """Atomically persists user-selected deck I/O and Reely Route monitor config."""
        prev = DeviceManager.load_config() if (monitor_output is ... or monitor_enabled is ...) else {}
        mon_dev = prev.get("monitor_output") if monitor_output is ... else monitor_output
        mon_on = bool(prev.get("monitor_enabled", False)) if monitor_enabled is ... else bool(monitor_enabled)
        data = {
            "input": input_device,
            "output": output_device,
            "monitor_output": mon_dev,
            "monitor_enabled": mon_on,
        }
        try:
            cfg_dir = os.path.dirname(CONFIG_FILE)
            os.makedirs(cfg_dir, exist_ok=True)
            tmp_path = os.path.join(cfg_dir, f".audio_config_{os.getpid()}.tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, CONFIG_FILE)
        except Exception:
            pass

    @staticmethod
    def get_monitor_config() -> Tuple[bool, Optional[Dict[str, str]]]:
        """Resolve saved `(monitor_enabled, matched_monitor_sink_or_None)` against live sinks."""
        cfg = DeviceManager.load_config()
        enabled = bool(cfg.get("monitor_enabled", False))
        saved_mon = cfg.get("monitor_output")
        if not saved_mon:
            return False, None
        try:
            _, sinks = DeviceManager.get_devices()
        except Exception:
            return enabled, dict(saved_mon)
        for snk in sinks:
            if snk["name"] == saved_mon.get("name") or snk["id"] == saved_mon.get("id"):
                return enabled, snk
        return False, None

    @staticmethod
    def get_active_devices() -> Tuple[Dict[str, str], Dict[str, str]]:
        """
        Resolves the currently active `(input_device, output_device)` pair by
        matching saved preferences against currently connected hardware, falling
        back to system defaults if a previously saved device was unplugged.
        """
        cfg = DeviceManager.load_config()
        sources, sinks = DeviceManager.get_devices()

        active_in = None
        if cfg.get("input"):
            for s in sources:
                if s["name"] == cfg["input"].get("name") or s["id"] == cfg["input"].get("id"):
                    active_in = s
                    break

        if not active_in:
            for s in sources:
                if s.get("is_default"):
                    active_in = s
                    break
            if not active_in and sources:
                active_in = sources[0]
            if not active_in:
                active_in = {"id": "default", "name": "default", "desc": "System Default Input"}

        active_out = None
        if cfg.get("output"):
            for snk in sinks:
                if snk["name"] == cfg["output"].get("name") or snk["id"] == cfg["output"].get("id"):
                    active_out = snk
                    break

        if not active_out:
            for snk in sinks:
                if snk.get("is_default"):
                    active_out = snk
                    break
            if not active_out and sinks:
                active_out = sinks[0]
            if not active_out:
                active_out = {"id": "default", "name": "default", "desc": "System Default Output"}

        return active_in, active_out


class PipeWireMixer:
    """Thin wrapper over `wpctl` to read and apply PipeWire sink/source gain levels."""

    @staticmethod
    def parse_wpctl_status_node_id(status_text: str, node_name: str) -> Optional[str]:
        if not status_text or not node_name or node_name == "default":
            return None
        pat = re.compile(r"\b(\d+)\.\s+" + re.escape(node_name) + r"\b")
        m = pat.search(status_text)
        return m.group(1) if m else None

    @classmethod
    def resolve_wpctl_id(
        cls,
        device: Optional[Dict[str, Any]],
        is_source: bool = False,
    ) -> str:
        fallback = "@DEFAULT_AUDIO_SOURCE@" if is_source else "@DEFAULT_AUDIO_SINK@"
        if not _is_linux():
            return fallback
        node_name = str((device or {}).get("name", "") or "").strip()
        if not node_name or node_name == "default" or not shutil.which("wpctl"):
            return fallback
        try:
            res = subprocess.run(["wpctl", "status", "-n"], capture_output=True, text=True, timeout=3)
            if res.returncode == 0 and res.stdout:
                matched = cls.parse_wpctl_status_node_id(res.stdout, node_name)
                if matched:
                    return matched
        except Exception:
            pass
        return fallback

    @staticmethod
    def parse_wpctl_volume(output_text: str) -> Optional[float]:
        if not output_text:
            return None
        m = re.search(r"Volume:\s*([0-9]+(?:\.[0-9]+)?)", output_text)
        if m:
            try:
                return round(float(m.group(1)), 3)
            except ValueError:
                return None
        return None

    @classmethod
    def get_volume(
        cls,
        device: Optional[Dict[str, Any]] = None,
        is_source: bool = False,
    ) -> Optional[float]:
        if not _is_linux() or not shutil.which("wpctl"):
            return None
        target = cls.resolve_wpctl_id(device, is_source=is_source)
        try:
            res = subprocess.run(["wpctl", "get-volume", target], capture_output=True, text=True, timeout=3)
            if res.returncode == 0:
                return cls.parse_wpctl_volume(res.stdout)
        except Exception:
            pass
        return None

    @classmethod
    def set_volume(
        cls,
        device: Optional[Dict[str, Any]],
        level: float,
        is_source: bool = False,
    ) -> bool:
        if not _is_linux() or not shutil.which("wpctl"):
            return False
        target = cls.resolve_wpctl_id(device, is_source=is_source)
        clamped = max(0.0, min(1.5, float(level)))
        try:
            res = subprocess.run(
                ["wpctl", "set-volume", target, f"{clamped:.3f}"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return res.returncode == 0
        except Exception:
            return False

    @classmethod
    def capture_baseline_levels(
        cls,
        input_device: Optional[Dict[str, Any]] = None,
        output_device: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Optional[float]]:
        return {
            "wpctl_source_volume": cls.get_volume(input_device, is_source=True),
            "wpctl_sink_volume": cls.get_volume(output_device, is_source=False),
        }


class ReelyRouteMonitor:
    """
    Built-in PipeWire audio monitoring router (`Reely Route`) replacing `pw-loopback`,
    with a hard Feedback Loop Guard (`monitor_output != deck_output`) and automatic
    TX/record muting whenever no separate listening sink is active.
    """

    STREAM_NAME: str = "Reely Route"
    _SINGLETON: Optional["ReelyRouteMonitor"] = None
    _SINGLETON_LOCK = threading.Lock()

    def __init__(self, sample_rate: int = 48000, channels: int = 2) -> None:
        self.sample_rate = max(8000, int(sample_rate))
        self.channels = max(1, min(2, int(channels)))
        self._lock = threading.RLock()
        self._enabled = False
        self._tx_mute_depth = 0
        self._standalone = False
        self._monitor_device: Optional[Dict[str, str]] = None
        self._deck_output_device: Optional[Dict[str, str]] = None
        self._input_device: Optional[Dict[str, str]] = None
        self._play_proc: Optional[subprocess.Popen] = None
        self._cap_proc: Optional[subprocess.Popen] = None
        self._pump_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    @classmethod
    def instance(cls) -> "ReelyRouteMonitor":
        with cls._SINGLETON_LOCK:
            if cls._SINGLETON is None:
                cls._SINGLETON = cls()
            return cls._SINGLETON

    @staticmethod
    def validate_route(
        deck_output_device: Optional[Dict[str, Any]],
        monitor_output_device: Optional[Dict[str, Any]],
    ) -> Tuple[bool, str]:
        if not monitor_output_device:
            return False, "No separate listening device selected for Reely Route monitoring."
        if DeviceManager.is_same_device(deck_output_device, monitor_output_device):
            return False, "Feedback Loop Guard: Monitor Output cannot match Deck Output."
        return True, "OK"

    @classmethod
    def _build_monitor_cmd(
        cls,
        monitor_output_device: Optional[Dict[str, Any]],
        sample_rate: int = 48000,
        channels: int = 2,
    ) -> Optional[List[str]]:
        if not _is_linux():
            return None
        pw_target = _resolve_pw_target(monitor_output_device)
        out_name = str((monitor_output_device or {}).get("name", "default") or "default")
        pw_play = shutil.which("pw-play")
        paplay = shutil.which("paplay")
        aplay = shutil.which("aplay")

        if pw_play:
            props = f'{{ node.name = "{cls.STREAM_NAME}" media.name = "{cls.STREAM_NAME}" application.name = "Reely" }}'
            cmd = [
                pw_play,
                "--raw",
                f"--rate={int(sample_rate)}",
                f"--channels={int(channels)}",
                "--format=s16",
                "--latency=40ms",
                f"--properties={props}",
            ]
            if pw_target != "default":
                cmd.extend(["--target", pw_target])
            cmd.append("-")
            return cmd

        if paplay:
            cmd = [
                paplay,
                "--raw",
                f"--rate={int(sample_rate)}",
                f"--channels={int(channels)}",
                "--format=s16le",
                f"--client-name={cls.STREAM_NAME}",
                f"--stream-name={cls.STREAM_NAME}",
            ]
            if out_name != "default":
                cmd.append(f"--device={out_name}")
            return cmd

        if aplay:
            return [
                aplay,
                "-t",
                "raw",
                "-f",
                "S16_LE",
                "-c",
                str(int(channels)),
                "-r",
                str(int(sample_rate)),
                "-q",
                "-",
            ]
        return None

    def _spawn_player(self, channels: Optional[int] = None) -> Optional[Any]:
        with self._lock:
            mon_dev = self._monitor_device
            ch = self.channels if channels is None else max(1, min(2, int(channels)))
            self.channels = ch
            sr = self.sample_rate
        sd, _ = _import_sounddevice()
        if sd is not None:
            try:
                proc: Any = _SoundDeviceOutputAdapter(
                    sr, ch, mon_dev, latency=0.04, sd_mod=sd
                )
                _register_child_proc(proc)
                with self._lock:
                    self._play_proc = proc
                return proc
            except Exception:
                pass

        cmd = self._build_monitor_cmd(mon_dev, sample_rate=sr, channels=ch)
        if not cmd:
            return None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _register_child_proc(proc)
            with self._lock:
                self._play_proc = proc
            return proc
        except Exception:
            return None

    def _stop_procs_only(self, force_kill: bool = False) -> None:
        with self._lock:
            self._stop_event.set()
            play_p = self._play_proc
            cap_p = self._cap_proc
            pump_t = self._pump_thread
            self._play_proc = None
            self._cap_proc = None
            self._pump_thread = None
        if cap_p is not None:
            _unregister_child_proc(cap_p)
            _safe_terminate_proc(cap_p, timeout=0.4, force_kill=force_kill)
        if play_p is not None:
            _unregister_child_proc(play_p)
            _safe_terminate_proc(play_p, timeout=0.4, force_kill=force_kill)
        if pump_t is not None and pump_t is not threading.current_thread():
            pump_t.join(timeout=0.5)

    def stop(self, force_kill: bool = False) -> None:
        with self._lock:
            self._enabled = False
            self._standalone = False
        self._stop_procs_only(force_kill=force_kill)

    def is_muted_for_guard(self) -> bool:
        with self._lock:
            if not self._enabled:
                return True
            ok, _ = self.validate_route(self._deck_output_device, self._monitor_device)
            return (not ok) or (self._tx_mute_depth > 0)

    def is_active(self) -> bool:
        with self._lock:
            return bool(self._enabled)

    def status_summary(self) -> Tuple[bool, str]:
        with self._lock:
            if not self._enabled:
                ok, reason = self.validate_route(self._deck_output_device, self._monitor_device)
                return False, ("Off" if ok else reason)
            if self._tx_mute_depth > 0:
                return True, f"Reely Route muted (TX/Record Guard on {self._monitor_device.get('desc', 'Monitor')})"
            return True, f"Reely Route active -> {self._monitor_device.get('desc', self._monitor_device.get('name', 'Monitor'))}"

    def _pump_standalone_loop(self) -> None:
        chunk_bytes = 2048 * 2 * self.channels
        while not self._stop_event.is_set():
            with self._lock:
                cap_p = self._cap_proc
            if cap_p is None or cap_p.stdout is None:
                break
            try:
                raw = cap_p.stdout.read(chunk_bytes)
            except Exception:
                break
            if not raw:
                break
            self.push_pcm(raw, channels=self.channels)

    def _start_standalone_capture(self) -> None:
        in_dev = self._input_device
        if not in_dev:
            try:
                in_dev, _ = DeviceManager.get_active_devices()
            except Exception:
                in_dev = {"id": "default", "name": "default"}

        sd, _ = _import_sounddevice()
        if sd is not None:
            try:
                self._stop_event.clear()
                cap_p: Any = _SoundDeviceInputAdapter(
                    self.sample_rate, self.channels, in_dev, blocksize=1024, sd_mod=sd
                )
                _register_child_proc(cap_p)
                with self._lock:
                    self._cap_proc = cap_p
                    self._pump_thread = threading.Thread(
                        target=self._pump_standalone_loop,
                        daemon=True,
                        name="ReelyRouteStandalonePump",
                    )
                    self._pump_thread.start()
                return
            except Exception:
                pass

        if not _is_linux():
            return
        pw_rec = shutil.which("pw-record")
        parec = shutil.which("parecord")
        in_target = _resolve_pw_target(in_dev)
        if pw_rec:
            cmd = [
                pw_rec,
                "--raw",
                f"--rate={self.sample_rate}",
                f"--channels={self.channels}",
                "--format=s16",
            ]
            if in_target != "default":
                cmd.extend(["--target", in_target])
            cmd.append("-")
        elif parec:
            cmd = [
                parec,
                "--raw",
                f"--rate={self.sample_rate}",
                f"--channels={self.channels}",
                "--format=s16le",
            ]
            if in_dev.get("name", "default") != "default":
                cmd.extend(["-d", in_dev["name"]])
        else:
            return
        try:
            self._stop_event.clear()
            cap_p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            _register_child_proc(cap_p)
            with self._lock:
                self._cap_proc = cap_p
                self._pump_thread = threading.Thread(
                    target=self._pump_standalone_loop,
                    daemon=True,
                    name="ReelyRouteStandalonePump",
                )
                self._pump_thread.start()
        except Exception:
            pass

    def configure(
        self,
        *,
        enabled: bool,
        monitor_output_device: Optional[Dict[str, Any]],
        deck_output_device: Optional[Dict[str, Any]],
        input_device: Optional[Dict[str, Any]] = None,
        standalone_capture: bool = False,
        channels: int = 2,
    ) -> Tuple[bool, str]:
        """Enable or disable `Reely Route` monitoring while enforcing Feedback Loop Guard."""
        self._stop_procs_only(force_kill=True)
        with self._lock:
            self._monitor_device = dict(monitor_output_device) if monitor_output_device else None
            self._deck_output_device = dict(deck_output_device) if deck_output_device else None
            self._input_device = dict(input_device) if input_device else None
            self.channels = max(1, min(2, int(channels)))
            if not enabled:
                self._enabled = False
                self._standalone = False
                return False, "Reely Route monitoring off."

            ok, reason = self.validate_route(self._deck_output_device, self._monitor_device)
            if not ok:
                self._enabled = False
                self._standalone = False
                return False, reason

            self._enabled = True
            self._standalone = bool(standalone_capture)

        if standalone_capture:
            self._start_standalone_capture()
        return True, f"Reely Route active -> {self._monitor_device.get('desc', self._monitor_device.get('name', 'Monitor'))}"

    def pause_standalone_capture(self) -> None:
        with self._lock:
            was_standalone = self._standalone
        if was_standalone:
            self._stop_procs_only(force_kill=True)

    def push_pcm(self, pcm_bytes: bytes, channels: int = 1) -> None:
        if not pcm_bytes:
            return
        with self._lock:
            if not self._enabled:
                return
            ok, _ = self.validate_route(self._deck_output_device, self._monitor_device)
            if not ok or self._tx_mute_depth > 0:
                return
            play_p = self._play_proc
            target_ch = self.channels
        if play_p is None or play_p.poll() is not None or play_p.stdin is None or int(channels) != target_ch:
            self._stop_play_only()
            play_p = self._spawn_player(channels=int(channels))
        if play_p is None or play_p.stdin is None:
            return
        try:
            play_p.stdin.write(pcm_bytes)
            play_p.stdin.flush()
        except Exception:
            self._stop_play_only()

    def _stop_play_only(self) -> None:
        with self._lock:
            play_p = self._play_proc
            self._play_proc = None
        if play_p is not None:
            _unregister_child_proc(play_p)
            _safe_terminate_proc(play_p, timeout=0.3, force_kill=True)

    @contextmanager
    def tx_guard(self, deck_output_device: Optional[Dict[str, Any]]):
        """
        Mute monitoring automatically during transmit/record whenever no valid
        separate listening device (`monitor_output != deck_output`) is configured.
        """
        needs_mute = False
        with self._lock:
            if not self._enabled:
                needs_mute = True
            else:
                ok, _ = self.validate_route(
                    deck_output_device or self._deck_output_device,
                    self._monitor_device,
                )
                if not ok:
                    needs_mute = True
            if needs_mute:
                self._tx_mute_depth += 1
                self._stop_play_only()
        try:
            yield needs_mute
        finally:
            if needs_mute:
                with self._lock:
                    self._tx_mute_depth = max(0, self._tx_mute_depth - 1)


def scale_pcm16_bytes(
    pcm_bytes: bytes,
    start_gain: float,
    end_gain: Optional[float] = None,
) -> bytes:
    """
    Scale little-endian mono/interleaved PCM16 bytes with a click-free linear
    gain ramp from start_gain to end_gain, clamped to [-32768, 32767].
    """
    if not pcm_bytes:
        return b""
    usable_len = (len(pcm_bytes) // 2) * 2
    if usable_len <= 0:
        return b""
    if usable_len != len(pcm_bytes):
        pcm_bytes = pcm_bytes[:usable_len]

    g0 = max(0.0, float(start_gain))
    g1 = g0 if end_gain is None else max(0.0, float(end_gain))

    if g0 <= 1e-6 and g1 <= 1e-6:
        return b"\x00" * usable_len
    if abs(g0 - 1.0) < 1e-4 and abs(g1 - 1.0) < 1e-4:
        return pcm_bytes

    n_samples = usable_len // 2
    try:
        import numpy as np  # optional fast path
    except Exception:
        np = None

    if np is not None:
        arr = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32)
        if abs(g1 - g0) < 1e-5 or n_samples == 1:
            arr *= g0
        else:
            ramp = np.linspace(g0, g1, num=n_samples, dtype=np.float32)
            arr *= ramp
        np.clip(arr, -32768.0, 32767.0, out=arr)
        return np.rint(arr).astype("<i2").tobytes()

    arr_h = array.array("h")
    arr_h.frombytes(pcm_bytes)
    out_h = array.array("h", [0] * n_samples)
    if abs(g1 - g0) < 1e-5 or n_samples == 1:
        for i, s in enumerate(arr_h):
            v = int(round(s * g0))
            out_h[i] = -32768 if v < -32768 else (32767 if v > 32767 else v)
    else:
        inv_den = 1.0 / float(n_samples - 1)
        span = g1 - g0
        for i, s in enumerate(arr_h):
            g = g0 + span * (i * inv_den)
            v = int(round(s * g))
            out_h[i] = -32768 if v < -32768 else (32767 if v > 32767 else v)
    return out_h.tobytes()


class LivePCMPlayer:
    """
    Bounded real-time PCM16 streaming player backed by PipeWire/Pulse/ALSA
    (`pw-play` -> `paplay` -> `aplay`), with smooth volume/mute gain ramping
    and immediate pause/stop drainage.
    """

    def __init__(
        self,
        sample_rate: int = 48000,
        channels: int = 1,
        initial_volume: float = 0.80,
        initial_muted: bool = False,
        output_device: Optional[Dict[str, str]] = None,
        max_queue_chunks: int = 24,
    ) -> None:
        self.sample_rate = max(8000, int(sample_rate))
        self.channels = max(1, min(2, int(channels)))
        self.output_device = dict(output_device) if output_device else None
        self.max_queue_chunks = max(4, int(max_queue_chunks))

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._volume = max(0.0, min(1.0, float(initial_volume)))
        self._muted = bool(initial_muted)
        self._last_gain = 0.0 if self._muted else self._volume
        self._queue: "deque[bytes]" = deque(maxlen=self.max_queue_chunks)
        self._running = False
        self._closed = False
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None

    def get_volume(self) -> float:
        with self._lock:
            return float(self._volume)

    def set_volume(self, volume: float) -> None:
        with self._cond:
            self._volume = max(0.0, min(1.0, float(volume)))

    def is_muted(self) -> bool:
        with self._lock:
            return bool(self._muted)

    def set_muted(self, muted: bool) -> None:
        with self._cond:
            self._muted = bool(muted)

    def _build_player_cmd(self) -> Optional[List[str]]:
        if not _is_linux():
            return None
        dev = self.output_device
        if not dev:
            try:
                _, dev = DeviceManager.get_active_devices()
            except Exception:
                dev = {"id": "default", "name": "default"}
        pw_target = _resolve_pw_target(dev)
        out_name = str((dev or {}).get("name", "default") or "default")

        pw_play = shutil.which("pw-play")
        paplay = shutil.which("paplay")
        aplay = shutil.which("aplay")

        if pw_play:
            cmd = [
                pw_play,
                "--raw",
                f"--rate={self.sample_rate}",
                f"--channels={self.channels}",
                "--format=s16",
                "--latency=60ms",
            ]
            if pw_target != "default":
                cmd.extend(["--target", pw_target])
            cmd.append("-")
            return cmd

        if paplay:
            cmd = [
                paplay,
                "--raw",
                f"--rate={self.sample_rate}",
                f"--channels={self.channels}",
                "--format=s16le",
            ]
            if out_name != "default":
                cmd.append(f"--device={out_name}")
            return cmd

        if aplay:
            return [
                aplay,
                "-t",
                "raw",
                "-f",
                "S16_LE",
                "-c",
                str(self.channels),
                "-r",
                str(self.sample_rate),
                "-q",
                "-",
            ]

        return None

    def _spawn_raw_player_proc(self) -> Optional[Any]:
        sd, _ = _import_sounddevice()
        if sd is not None:
            dev = self.output_device
            if not dev:
                try:
                    _, dev = DeviceManager.get_active_devices()
                except Exception:
                    dev = {"id": "default", "name": "default"}
            try:
                proc: Any = _SoundDeviceOutputAdapter(
                    self.sample_rate, self.channels, dev, latency=0.06, sd_mod=sd
                )
                _register_child_proc(proc)
                return proc
            except Exception:
                pass

        cmd = self._build_player_cmd()
        if not cmd:
            return None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _register_child_proc(proc)
            return proc
        except Exception:
            return None

    def _terminate_proc(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None:
            _unregister_child_proc(proc)
            _safe_terminate_proc(proc, timeout=0.6)

    def start(self) -> None:
        with self._cond:
            if self._closed or self._running:
                return
            self._running = True
            self._thread = threading.Thread(
                target=self._writer_loop,
                daemon=True,
                name="LivePCMPlayer",
            )
            self._thread.start()

    def push_pcm16(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        usable = (len(pcm_bytes) // (2 * self.channels)) * (2 * self.channels)
        if usable <= 0:
            return
        data = pcm_bytes[:usable]
        with self._cond:
            if self._closed:
                return
            if not self._running:
                self._running = True
                self._thread = threading.Thread(
                    target=self._writer_loop,
                    daemon=True,
                    name="LivePCMPlayer",
                )
                self._thread.start()
            # Slice large chunks so volume changes apply cleanly within ~50ms
            max_chunk_bytes = max(2 * self.channels, (self.sample_rate // 20) * 2 * self.channels)
            for off in range(0, len(data), max_chunk_bytes):
                self._queue.append(data[off : off + max_chunk_bytes])
            self._cond.notify()

    def flush_pause(self) -> None:
        with self._cond:
            self._queue.clear()
            self._last_gain = 0.0
            proc = self._proc
            self._proc = None
        if proc is not None:
            _unregister_child_proc(proc)
            _safe_terminate_proc(proc, timeout=0.4)

    def stop(self) -> None:
        with self._cond:
            self._closed = True
            self._running = False
            self._queue.clear()
            self._last_gain = 0.0
            proc = self._proc
            self._proc = None
            th = self._thread
            self._thread = None
            self._cond.notify_all()
        if proc is not None:
            _unregister_child_proc(proc)
            _safe_terminate_proc(proc, timeout=0.6)
        if th is not None and th is not threading.current_thread():
            th.join(timeout=0.5)

    def _writer_loop(self) -> None:
        while True:
            with self._cond:
                while self._running and not self._closed and not self._queue:
                    self._cond.wait(timeout=0.15)
                if not self._running or self._closed:
                    break
                chunk = self._queue.popleft()
                target_gain = 0.0 if self._muted else self._volume
                start_gain = self._last_gain
                self._last_gain = target_gain
                proc = self._proc

            scaled = scale_pcm16_bytes(chunk, start_gain, target_gain)
            if not scaled:
                continue

            if proc is None or proc.poll() is not None or proc.stdin is None:
                if proc is not None:
                    _unregister_child_proc(proc)
                proc = self._spawn_raw_player_proc()
                with self._cond:
                    if not self._running or self._closed:
                        if proc is not None:
                            _unregister_child_proc(proc)
                            _safe_terminate_proc(proc, timeout=0.3)
                        break
                    self._proc = proc

            if proc is None or proc.stdin is None:
                continue

            try:
                proc.stdin.write(scaled)
                proc.stdin.flush()
            except Exception:
                with self._cond:
                    if self._proc is proc:
                        self._proc = None
                _unregister_child_proc(proc)
                _safe_terminate_proc(proc, timeout=0.3)

        self._terminate_proc()


class AudioHardware:
    """
    Executes hardware audio playback, line-in recording, live VU signal metering,
    and format normalization via PipeWire/PulseAudio and FFmpeg.
    """

    @staticmethod
    def play_to_tape(
        wav_path: str,
        countdown_sec: int = 5,
        output_device: Optional[Dict[str, str]] = None,
        tx_gain: float = 1.0,
    ) -> bool:
        """
        Streams a `.wav` file to the specified output device after a visual countdown.

        Applies non-destructive software `tx_gain` scaling via a temporary WAV when
        `tx_gain != 1.0` and engages `ReelyRouteMonitor.tx_guard()` against feedback loops.
        """
        if not os.path.isfile(wav_path):
            raise AudioHWError(f"Audio file not found: {wav_path}")

        if not output_device:
            _, output_device = DeviceManager.get_active_devices()

        out_name = output_device.get("name", "default")
        out_desc = output_device.get("desc", out_name)
        out_id = output_device.get("id", "default")
        eff_gain = max(0.05, min(1.0, float(tx_gain)))

        print("\n" + "=" * 60)
        print("📼 CASSETTE TAPE PLAYBACK CUE")
        print("=" * 60)
        print(f"File to play : {os.path.basename(wav_path)}")
        print(f"Output Device: {out_desc} (ID: {out_id})")
        if eff_gain < 0.995:
            print(f"TX Auto-Gain : {eff_gain:.3f} (non-destructive calibrated staging)")
        print("\nGet ready to press RECORD + PLAY on your cassette deck...")

        for rem in range(countdown_sec, 0, -1):
            print(f"  ▶ Starting playback in: {rem} second(s)...", end="\r", flush=True)
            time.sleep(1.0)

        print("\n  🔴 [RECORD NOW! Audio is streaming to tape deck]...")

        sd, sd_err = _import_sounddevice()

        def _play_with_sounddevice(play_path: str, gain_scale: float) -> None:
            import numpy as np

            dev_idx = _resolve_sd_device_index(output_device, is_input=False, sd_mod=sd)
            with wave.open(play_path, "rb") as rf:
                nch = max(1, int(rf.getnchannels()))
                sw = int(rf.getsampwidth())
                fr = max(8000, int(rf.getframerate()))
                if sw != 2:
                    raise AudioHWError(f"Unsupported WAV sample width ({sw * 8}-bit) for playback.")
                with sd.OutputStream(
                    samplerate=fr,
                    channels=nch,
                    dtype="int16",
                    device=dev_idx,
                ) as stream:
                    while True:
                        raw = rf.readframes(4096)
                        if not raw:
                            break
                        if abs(gain_scale - 1.0) > 0.005:
                            raw = scale_pcm16_bytes(raw, gain_scale)
                        usable = (len(raw) // (2 * nch)) * (2 * nch)
                        if usable <= 0:
                            continue
                        arr = np.frombuffer(raw[:usable], dtype="<i2").astype(np.int16, copy=False)
                        arr = arr.reshape(-1, nch)
                        stream.write(arr)

        def _play_file_cli(play_path: str, vault_hint: bool) -> None:
            if not _is_linux():
                raise AudioHWError(
                    f"sounddevice backend unavailable ({sd_err}). Install it with: pip install sounddevice"
                )
            env = os.environ.copy()
            if out_name and out_name != "default":
                env["PULSE_SINK"] = out_name
            pw_play = shutil.which("pw-play")
            paplay = shutil.which("paplay")
            aplay = shutil.which("aplay")
            if pw_play:
                pw_target = _resolve_pw_target(output_device)
                cmd = ["pw-play"]
                if vault_hint:
                    cmd += ["--container", "wav"]
                if pw_target != "default":
                    cmd += ["--target", pw_target]
                cmd.append(play_path)
                subprocess.run(cmd, check=True)
            elif paplay:
                cmd = ["paplay"]
                if vault_hint:
                    cmd.append("--file-format=wav")
                if out_name != "default":
                    cmd += ["-d", out_name]
                cmd.append(play_path)
                subprocess.run(cmd, check=True)
            elif aplay:
                cmd = ["aplay", "-q"]
                if vault_hint:
                    cmd += ["-t", "wav"]
                cmd.append(play_path)
                subprocess.run(cmd, env=env, check=True)
            else:
                raise AudioHWError("No supported audio player (sounddevice, pw-play, paplay, or aplay) found on system.")

        try:
            with ReelyRouteMonitor.instance().tx_guard(output_device):
                if sd is not None:
                    _play_with_sounddevice(wav_path, eff_gain)
                else:
                    from Reely_Core.Data_Archival.vault_tags import is_nbsc_vault_file
                    is_vault = is_nbsc_vault_file(wav_path)
                    if abs(eff_gain - 1.0) > 0.005:
                        with tempfile.TemporaryDirectory(prefix="reely_txgain_") as td:
                            scaled_wav = os.path.join(td, "tx_scaled.wav")
                            with wave.open(wav_path, "rb") as rf:
                                nch = rf.getnchannels()
                                sw = rf.getsampwidth()
                                fr = rf.getframerate()
                                raw = rf.readframes(rf.getnframes())
                            if sw == 2 and raw:
                                scaled_raw = scale_pcm16_bytes(raw, eff_gain)
                                with wave.open(scaled_wav, "wb") as wf:
                                    wf.setnchannels(nch)
                                    wf.setsampwidth(2)
                                    wf.setframerate(fr)
                                    wf.writeframes(scaled_raw)
                                _play_file_cli(scaled_wav, False)
                            else:
                                _play_file_cli(wav_path, is_vault)
                    else:
                        _play_file_cli(wav_path, is_vault)

            print("  ✔ Playback finished successfully!\n")
            return True
        except KeyboardInterrupt:
            print("\n  ⏹ Playback stopped by user.")
            return False
        except subprocess.CalledProcessError as e:
            raise AudioHWError(f"Playback failed (code {e.returncode})")
        except AudioHWError:
            raise
        except Exception as e:
            raise AudioHWError(f"Playback failed: {e}")

    @staticmethod
    def record_from_tape(
        output_wav_path: str,
        duration_sec: Optional[int] = None,
        input_device: Optional[Dict[str, str]] = None
    ) -> str:
        """
        Captures 48 kHz 16-bit mono PCM audio from the specified input device.

        Uses `sounddevice` streaming directly with `numpy` arrays across
        Windows, Linux, and macOS (falling back to Linux CLI recorders only if
        `sounddevice` is unavailable), finalizing RIFF WAV headers cleanly.
        """
        if not input_device:
            input_device, _ = DeviceManager.get_active_devices()

        in_name = input_device.get("name", "default")
        in_desc = input_device.get("desc", in_name)
        in_id = input_device.get("id", "default")

        os.makedirs(os.path.dirname(os.path.abspath(output_wav_path)), exist_ok=True)

        print("\n" + "=" * 60)
        print("🎙️ RECORDING CASSETTE AUDIO")
        print("=" * 60)
        print(f"Target file : {output_wav_path}")
        print(f"Input Device: {in_desc} (ID: {in_id})")
        if duration_sec:
            print(f"Duration    : {duration_sec} seconds")
        else:
            print("Duration    : Manual (Press Ctrl+C when tape finishes)")
        print("\nStarting recording in 2 seconds... Press PLAY on your tape deck!")
        time.sleep(2.0)
        print("  🔴 RECORDING IN PROGRESS... (Press Ctrl+C when tape finishes)")

        try:
            _, deck_out = DeviceManager.get_active_devices()
        except Exception:
            deck_out = None

        sd, sd_err = _import_sounddevice()
        if sd is not None:
            try:
                import numpy as np

                dev_idx = _resolve_sd_device_index(input_device, is_input=True, sd_mod=sd)
                target_frames = int(round(float(duration_sec) * 48000)) if duration_sec else None
                recorded_frames = 0
                with ReelyRouteMonitor.instance().tx_guard(deck_out):
                    with wave.open(output_wav_path, "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(48000)
                        with sd.InputStream(
                            samplerate=48000,
                            channels=1,
                            dtype="int16",
                            device=dev_idx,
                            blocksize=2048,
                        ) as stream:
                            try:
                                while True:
                                    n_want = 2048
                                    if target_frames is not None:
                                        rem = target_frames - recorded_frames
                                        if rem <= 0:
                                            break
                                        n_want = min(n_want, rem)
                                    data, _overflow = stream.read(n_want)
                                    if data is None or len(data) == 0:
                                        break
                                    arr = np.asarray(data, dtype="<i2")
                                    wf.writeframes(arr.tobytes())
                                    recorded_frames += len(arr)
                            except KeyboardInterrupt:
                                print("\n  ⏹ Stopping recording and finalizing WAV header...")
                print(f"  ✔ Recording saved: {output_wav_path}\n")
                return output_wav_path
            except AudioHWError:
                raise
            except Exception as e:
                raise AudioHWError(f"Recording failed: {e}")

        if not _is_linux():
            raise AudioHWError(
                f"sounddevice backend unavailable ({sd_err}). Install it with: pip install sounddevice"
            )

        pw_record = shutil.which("pw-record")
        ffmpeg = shutil.which("ffmpeg")
        parecord = shutil.which("parecord")

        if pw_record:
            pw_target = _resolve_pw_target(input_device)
            cmd = (
                ["pw-record", "--target", pw_target, "--format=s16", "--rate=48000", "--channels=1", output_wav_path]
                if pw_target != "default"
                else ["pw-record", "--format=s16", "--rate=48000", "--channels=1", output_wav_path]
            )
        elif ffmpeg:
            src_arg = in_name if in_name != "default" else "default"
            cmd = [
                "ffmpeg", "-y", "-f", "pulse", "-i", src_arg,
                "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", output_wav_path
            ]
        elif parecord:
            cmd = (
                ["parecord", "-d", in_name, "--format=s16le", "--rate=48000", "--channels=1", output_wav_path]
                if in_name != "default"
                else ["parecord", "--format=s16le", "--rate=48000", "--channels=1", output_wav_path]
            )
        else:
            raise AudioHWError("No supported audio recorder (sounddevice, pw-record, ffmpeg, or parecord) found on system.")

        try:
            with ReelyRouteMonitor.instance().tx_guard(deck_out):
                proc = subprocess.Popen(cmd)
                try:
                    if duration_sec:
                        proc.wait(timeout=duration_sec)
                    else:
                        proc.wait()
                except (subprocess.TimeoutExpired, KeyboardInterrupt):
                    print("\n  ⏹ Stopping recording and finalizing WAV header...")
                    proc.send_signal(signal.SIGINT)
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        proc.wait()

            print(f"  ✔ Recording saved: {output_wav_path}\n")
            return output_wav_path
        except Exception as e:
            raise AudioHWError(f"Recording failed: {e}")

    @staticmethod
    def live_signal_meter(
        input_device: Optional[Dict[str, str]] = None,
        duration_sec: float = 12.0
    ) -> None:
        """
        Renders a real-time ASCII VU volume bar from the selected input source
        so the user can verify physical cable continuity and tape output levels.
        """
        if not input_device:
            input_device, _ = DeviceManager.get_active_devices()

        in_name = input_device.get("name", "default")
        in_desc = input_device.get("desc", in_name)

        print(f"\nMonitoring audio signal from: {in_desc}")
        print("Play your cassette tape (or make sound) to see the level meter:")
        print("Press Ctrl+C anytime to stop.\n")

        def _render_peak_bar(peak_val: int) -> None:
            pct = min(100, int((peak_val / 32767.0) * 100))
            bars = int(pct / 5)
            meter = "█" * bars + "░" * (20 - bars)
            if pct > 40:
                status = "🔊 Strong Signal (Good)"
            elif pct > 10:
                status = "🔉 Moderate Signal"
            elif pct > 1:
                status = "🔈 Weak Signal (Turn volume up)"
            else:
                status = "🔇 Silence / No Input Detected"
            print(f"\r  Level: [{meter}] {pct:3d}% | {status}    ", end="", flush=True)

        sd, sd_err = _import_sounddevice()
        start_time = time.time()
        max_seen = 0

        if sd is not None:
            import numpy as np

            dev_idx = _resolve_sd_device_index(input_device, is_input=True, sd_mod=sd)
            try:
                with sd.InputStream(
                    samplerate=48000,
                    channels=1,
                    dtype="int16",
                    device=dev_idx,
                    blocksize=4800,
                ) as stream:
                    while time.time() - start_time < duration_sec:
                        data, _overflow = stream.read(4800)
                        if data is None or len(data) == 0:
                            break
                        peak = int(np.max(np.abs(np.asarray(data, dtype=np.int32))))
                        if peak > max_seen:
                            max_seen = peak
                        _render_peak_bar(peak)
            except KeyboardInterrupt:
                pass
        else:
            if not _is_linux():
                raise AudioHWError(
                    f"sounddevice backend unavailable ({sd_err}). Install it with: pip install sounddevice"
                )
            pw_target = _resolve_pw_target(input_device)
            pw_record = shutil.which("pw-record")
            ffmpeg = shutil.which("ffmpeg")
            if pw_record and pw_target != "default":
                cmd = ["pw-record", "--raw", "--target", pw_target, "--format=s16", "--rate=48000", "--channels=1", "-"]
            elif ffmpeg and in_name != "default":
                cmd = ["ffmpeg", "-f", "pulse", "-i", in_name, "-ac", "1", "-ar", "48000", "-f", "s16le", "-"]
            elif pw_record:
                cmd = ["pw-record", "--raw", "--format=s16", "--rate=48000", "--channels=1", "-"]
            else:
                cmd = ["parecord", "--raw", "--format=s16le", "--rate=48000", "--channels=1"]

            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            chunk_size = 4800 * 2  # 0.1-second window (9,600 bytes at 48 kHz 16-bit mono)
            try:
                while time.time() - start_time < duration_sec:
                    if proc.stdout is None:
                        break
                    raw = proc.stdout.read(chunk_size)
                    if not raw or len(raw) < 2:
                        break
                    usable = len(raw) - (len(raw) % 2)
                    pcm_arr = array.array("h")
                    pcm_arr.frombytes(raw[:usable])
                    if sys.byteorder != "little":
                        pcm_arr.byteswap()
                    peak = max(max(pcm_arr), -min(pcm_arr)) if pcm_arr else 0
                    if peak > max_seen:
                        max_seen = peak
                    _render_peak_bar(peak)
            except KeyboardInterrupt:
                pass
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()

        print("\n\nTest Finished.")
        if max_seen > 3000:
            print("✔ Success: Cable connection confirmed! Audio is reaching this input device.")
        else:
            print("⚠️ Warning: Very low or no audio detected. Check your cable, volume knob, or input device selection.")

    @staticmethod
    def convert_to_wav(input_path: str, output_path: Optional[str] = None) -> str:
        """
        Converts compressed or non-standard audio formats (`.mp3`, `.flac`, `.ogg`,
        `.m4a`) into a 48 kHz 16-bit mono PCM `.wav` file ready for demodulation.
        """
        if not os.path.isfile(input_path):
            raise AudioHWError(f"File not found: {input_path}")

        if not output_path:
            base, _ = os.path.splitext(input_path)
            output_path = base + "_converted.wav"

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise AudioHWError("ffmpeg is required to convert non-WAV audio.")

        cmd = [
            ffmpeg, "-y", "-i", input_path,
            "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le",
            output_path
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if res.returncode != 0:
            raise AudioHWError(f"Conversion failed: {res.stderr.decode('utf-8', errors='replace')}")

        return output_path


# =====================================================================
# CARRIER DETECT (DCD) FFT PILOT ANALYZER & AUTO-DECODE SQUELCH DAEMON
# =====================================================================


class PilotToneDetector:
    """
    Lightweight windowed-FFT carrier & pilot tone analyzer for retro tape DCD.
    Detects sustained narrowband cassette leaders (e.g. KCS 2400 Hz / 1200 Hz,
    Commodore 64 ~1400-2840 Hz, ZX ~806 Hz) inside a rolling audio buffer.
    Uses vectorized `numpy.fft.rfft` when NumPy is already loaded and falls back
    cleanly to a pure-Python radix-2 Cooley-Tukey FFT with zero external deps.
    """

    DEFAULT_SAMPLE_RATE = 48000
    DEFAULT_FFT_SIZE = 4096
    DEFAULT_PILOT_BAND_HZ = (600.0, 3200.0)
    KNOWN_STANDARDS: Tuple[Tuple[float, float, str], ...] = (
        (807.0, 65.0, "ZX Spectrum 48K/128K Pilot (~807 Hz)"),
        (1050.0, 70.0, "Amstrad CPC Tape Pilot (~1050 Hz)"),
        (1200.0, 75.0, "KCS / MSX Low Carrier (1200 Hz)"),
        (1500.0, 75.0, "NBSC Analog Video Pilot (1500 Hz)"),
        (1420.0, 65.0, "Commodore 64 Datasette Leader (~1.4 kHz)"),
        (2400.0, 95.0, "KCS / Acorn BBC / MSX Pilot (2400 Hz)"),
        (2840.0, 150.0, "Commodore 64 Turbo Leader (~2.8 kHz)"),
    )
    _hann_cache: Dict[int, List[float]] = {}
    _bitrev_cache: Dict[int, List[int]] = {}
    _twiddle_cache: Dict[int, List[complex]] = {}

    @classmethod
    def _get_hann(cls, n: int) -> List[float]:
        w = cls._hann_cache.get(n)
        if w is None:
            if n <= 1:
                w = [1.0] * max(1, n)
            else:
                two_pi_inv = (2.0 * math.pi) / (n - 1)
                w = [0.5 * (1.0 - math.cos(two_pi_inv * i)) for i in range(n)]
            cls._hann_cache[n] = w
        return w

    @classmethod
    def _get_radix2_tables(cls, n: int) -> Tuple[List[int], List[complex]]:
        bitrev = cls._bitrev_cache.get(n)
        twiddles = cls._twiddle_cache.get(n)
        if bitrev is None or twiddles is None:
            bits = int(round(math.log2(n)))
            bitrev = [0] * n
            for i in range(n):
                r = 0
                v = i
                for _ in range(bits):
                    r = (r << 1) | (v & 1)
                    v >>= 1
                bitrev[i] = r
            twiddles = [cmath.exp(-2j * math.pi * k / n) for k in range(n // 2)]
            cls._bitrev_cache[n] = bitrev
            cls._twiddle_cache[n] = twiddles
        return bitrev, twiddles

    @classmethod
    def _pure_rfft_magnitudes(cls, windowed: List[float]) -> List[float]:
        n = len(windowed)
        bitrev, twiddles = cls._get_radix2_tables(n)
        buf = [complex(windowed[bitrev[i]], 0.0) for i in range(n)]
        step = 1
        while step < n:
            half = step
            step <<= 1
            stride = n // step
            for group in range(0, n, step):
                for j in range(half):
                    w = twiddles[j * stride]
                    u = buf[group + j]
                    t = w * buf[group + j + half]
                    buf[group + j] = u + t
                    buf[group + j + half] = u - t
        return [abs(buf[k]) for k in range((n // 2) + 1)]

    @classmethod
    def compute_rfft_magnitudes(cls, samples: Sequence[float]) -> List[float]:
        """Compute Hann-windowed real FFT magnitudes for a power-of-2 frame."""
        n = len(samples)
        if n == 0 or (n & (n - 1)) != 0:
            raise ValueError(f"FFT frame size must be a power of 2, got {n}")
        hann = cls._get_hann(n)
        np_mod = sys.modules.get("numpy")
        if np_mod is not None:
            arr = np_mod.asarray(samples, dtype=np_mod.float64) * np_mod.asarray(hann, dtype=np_mod.float64)
            return np_mod.abs(np_mod.fft.rfft(arr)).tolist()
        windowed = [float(s) * h for s, h in zip(samples, hann)]
        return cls._pure_rfft_magnitudes(windowed)

    @classmethod
    def classify_standard(cls, freq_hz: float) -> str:
        """Identify known retro computer tape pilot standards from peak Hz."""
        for center, tol, name in cls.KNOWN_STANDARDS:
            if abs(freq_hz - center) <= tol:
                return name
        if cls.DEFAULT_PILOT_BAND_HZ[0] <= freq_hz <= cls.DEFAULT_PILOT_BAND_HZ[1]:
            return f"Continuous Retro Tape Carrier ({freq_hz:.0f} Hz)"
        return f"Non-Pilot Peak ({freq_hz:.0f} Hz)"

    @staticmethod
    def _downsample_waveform(norm_samples: Sequence[float], num_pts: int = 48) -> List[float]:
        """Downsample normalized float samples into peak-preserving points in [-1.0, 1.0]."""
        n = len(norm_samples)
        if n == 0 or num_pts <= 0:
            return [0.0] * max(0, num_pts)
        step = max(1.0, n / float(num_pts))
        pts: List[float] = []
        for idx in range(num_pts):
            lo = int(idx * step)
            hi = min(n, max(lo + 1, int((idx + 1) * step)))
            best = 0.0
            best_abs = -1.0
            for v in norm_samples[lo:hi]:
                av = abs(v)
                if av > best_abs:
                    best_abs = av
                    best = v
            pts.append(round(max(-1.0, min(1.0, float(best))), 3))
        return pts

    @staticmethod
    def _extract_spectrum_bars(
        mags: Sequence[float],
        fft_len: int,
        sample_rate: int,
        num_bars: int = 24,
        min_hz: float = 30.0,
        max_hz: float = 12000.0,
    ) -> List[float]:
        """Map FFT magnitudes into log-spaced 0..1 spectrum bars across 30 Hz - 12 kHz."""
        if not mags or fft_len <= 0 or num_bars <= 0:
            return [0.0] * max(0, num_bars)
        bin_hz = float(sample_rate) / float(fft_len)
        max_bin = len(mags) - 1
        nyq_limit = min(max_hz, 0.5 * float(sample_rate))
        if nyq_limit <= min_hz:
            return [0.0] * num_bars
        ratio = nyq_limit / min_hz
        ref_scale = max(1e-9, 0.25 * float(fft_len))
        bars: List[float] = []
        for b in range(num_bars):
            f_lo = min_hz * (ratio ** (b / float(num_bars)))
            f_hi = min_hz * (ratio ** ((b + 1) / float(num_bars)))
            k_lo = max(1, min(max_bin, int(math.floor(f_lo / bin_hz))))
            k_hi = max(k_lo, min(max_bin, int(math.ceil(f_hi / bin_hz))))
            peak_mag = max(mags[k_lo : k_hi + 1])
            db = 20.0 * math.log10(max(peak_mag / ref_scale, 1e-6))
            norm_bar = max(0.0, min(1.0, (db + 66.0) / 63.0))
            bars.append(round(norm_bar, 3))
        return bars

    @classmethod
    def analyze_window(
        cls,
        pcm_samples: Sequence[int],
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        pilot_band_hz: Tuple[float, float] = DEFAULT_PILOT_BAND_HZ,
        min_rms_db: float = -42.0,
        min_tonality: float = 0.30,
        min_snr_db: float = 10.0,
        demuffle_eq: bool = True,
    ) -> Dict[str, Any]:
        """
        Inspect a PCM window (`N` 16-bit signed samples) and return spectral + visualizer metrics:
          rms_db, peak_hz, tonality, snr_db, has_signal, is_pilot_candidate, standard,
          waveform_pts (48 floats), spectrum_bars (24 floats covering 30 Hz - 12 kHz)
        """
        n = len(pcm_samples)
        if n < 256:
            return {
                "rms_db": -96.0,
                "peak_hz": 0.0,
                "tonality": 0.0,
                "snr_db": 0.0,
                "has_signal": False,
                "is_pilot_candidate": False,
                "standard": "Idle",
                "waveform_pts": [0.0] * 48,
                "spectrum_bars": [0.0] * 24,
            }
        # Ensure exact power-of-2 slice (trim oldest samples if needed)
        pow2 = 1 << (n.bit_length() - 1)
        tail = pcm_samples[-pow2:]
        inv_scale = 1.0 / 32768.0
        norm = [float(s) * inv_scale for s in tail]
        waveform_pts = cls._downsample_waveform(norm, 48)

        sq_sum = sum(x * x for x in norm)
        rms = math.sqrt(max(0.0, sq_sum / pow2))
        rms_db = 20.0 * math.log10(max(rms, 1e-6))

        if rms_db < -68.0:
            return {
                "rms_db": rms_db,
                "peak_hz": 0.0,
                "tonality": 0.0,
                "snr_db": 0.0,
                "has_signal": False,
                "is_pilot_candidate": False,
                "standard": "Silence",
                "waveform_pts": waveform_pts,
                "spectrum_bars": [0.0] * 24,
            }

        mags = cls.compute_rfft_magnitudes(norm)
        spectrum_bars = cls._extract_spectrum_bars(mags, pow2, sample_rate, num_bars=24)
        det_mags = mags
        if demuffle_eq and pow2 >= 4:
            eq_norm = [norm[0]] + [norm[i] - 0.55 * norm[i - 1] for i in range(1, pow2)]
            det_mags = cls.compute_rfft_magnitudes(eq_norm)
        bin_hz = float(sample_rate) / float(pow2)
        k_low = max(1, int(math.floor(360.0 / bin_hz)))
        k_high = min(len(det_mags) - 2, int(math.ceil(5800.0 / bin_hz)))
        if k_high <= k_low:
            return {
                "rms_db": rms_db,
                "peak_hz": 0.0,
                "tonality": 0.0,
                "snr_db": 0.0,
                "has_signal": False,
                "is_pilot_candidate": False,
                "standard": "Out of Band",
                "waveform_pts": waveform_pts,
                "spectrum_bars": spectrum_bars,
            }

        powers = [det_mags[k] * det_mags[k] for k in range(k_low, k_high + 1)]
        total_band_power = sum(powers)
        best_rel = max(range(len(powers)), key=lambda idx: powers[idx])
        best_bin = k_low + best_rel

        # Parabolic spectral peak interpolation across +/- 1 FFT bins
        alpha = det_mags[best_bin - 1]
        beta = det_mags[best_bin]
        gamma = det_mags[best_bin + 1]
        denom = alpha - 2.0 * beta + gamma
        delta = 0.0
        if abs(denom) > 1e-12:
            delta = max(-0.5, min(0.5, 0.5 * (alpha - gamma) / denom))
        peak_hz = (best_bin + delta) * bin_hz

        # Local peak concentration (+/- 2 bins) vs total [360..5800 Hz] band power
        lo_k = max(k_low, best_bin - 2)
        hi_k = min(k_high, best_bin + 2)
        local_power = sum(det_mags[k] * det_mags[k] for k in range(lo_k, hi_k + 1))
        tonality = local_power / max(total_band_power, 1e-12)

        sorted_p = sorted(powers)
        median_p = sorted_p[len(sorted_p) // 2]
        snr_db = 10.0 * math.log10(max(powers[best_rel], 1e-12) / max(median_p, 1e-12))

        in_pilot_band = pilot_band_hz[0] <= peak_hz <= pilot_band_hz[1]
        has_signal = rms_db >= (min_rms_db - 4.0)
        is_pilot = (
            rms_db >= min_rms_db
            and in_pilot_band
            and tonality >= min_tonality
            and snr_db >= min_snr_db
        )
        return {
            "rms_db": rms_db,
            "peak_hz": peak_hz,
            "tonality": tonality,
            "snr_db": snr_db,
            "has_signal": has_signal,
            "is_pilot_candidate": is_pilot,
            "standard": cls.classify_standard(peak_hz) if is_pilot else "Scanning",
            "waveform_pts": waveform_pts,
            "spectrum_bars": spectrum_bars,
        }

    @staticmethod
    def snip_signal_pcm(
        captured_pcm: Sequence[int],
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        min_rms_db: float = -42.0,
        lead_pad_ms: float = 60.0,
        trail_pad_ms: float = 100.0,
    ) -> Tuple[array.array, Dict[str, Any]]:
        """
        Precisely trim leading pre-roll silence/noise and trailing post-carrier
        squelch silence down to the exact active tape signal envelope with small
        safety pads so pilot leaders and trailer stop bits are never clipped.
        """
        raw_len = len(captured_pcm)
        if raw_len == 0:
            return array.array("h"), {
                "raw_duration_sec": 0.0,
                "snipped_duration_sec": 0.0,
                "trimmed_lead_sec": 0.0,
                "trimmed_trail_sec": 0.0,
                "gate_db": -96.0,
            }

        win_len = max(240, int(round(0.020 * sample_rate)))  # 20ms RMS envelope blocks
        win_rms_db: List[float] = []
        inv_scale_sq = 1.0 / (32768.0 * 32768.0)

        for off in range(0, raw_len, win_len):
            block = captured_pcm[off : off + win_len]
            if not block:
                continue
            mean_sq = (sum(int(s) * int(s) for s in block) / float(len(block))) * inv_scale_sq
            db = 10.0 * math.log10(max(mean_sq, 1e-12))
            win_rms_db.append(db)

        if not win_rms_db:
            arr = array.array("h", captured_pcm)
            dur = raw_len / float(sample_rate)
            return arr, {
                "raw_duration_sec": round(dur, 3),
                "snipped_duration_sec": round(dur, 3),
                "trimmed_lead_sec": 0.0,
                "trimmed_trail_sec": 0.0,
                "gate_db": -96.0,
            }

        peak_db = max(win_rms_db)
        if peak_db < -68.0:
            # Pure silence: keep original short slice cleanly without inventing active bounds
            arr = array.array("h", captured_pcm)
            dur = raw_len / float(sample_rate)
            return arr, {
                "raw_duration_sec": round(dur, 3),
                "snipped_duration_sec": round(dur, 3),
                "trimmed_lead_sec": 0.0,
                "trimmed_trail_sec": 0.0,
                "gate_db": -68.0,
            }

        # Dynamic gate sits safely above tape hiss/noise floor yet catches quiet FSK stop bits
        min_active_floor = max(-54.0, float(min_rms_db) - 6.0)
        rel_gate = min(-26.0, peak_db - 26.0)
        gate_db = max(min_active_floor, rel_gate)

        first_win: Optional[int] = None
        last_win: Optional[int] = None
        for idx, db in enumerate(win_rms_db):
            if db >= gate_db:
                if first_win is None:
                    first_win = idx
                last_win = idx

        if first_win is None or last_win is None:
            first_win = 0
            last_win = len(win_rms_db) - 1

        lead_pad = int(round((lead_pad_ms / 1000.0) * sample_rate))
        trail_pad = int(round((trail_pad_ms / 1000.0) * sample_rate))

        start_idx = max(0, (first_win * win_len) - lead_pad)
        end_idx = min(raw_len, ((last_win + 1) * win_len) + trail_pad)
        if end_idx <= start_idx:
            start_idx = 0
            end_idx = raw_len

        snipped = array.array("h", captured_pcm[start_idx:end_idx])
        meta = {
            "raw_duration_sec": round(raw_len / float(sample_rate), 3),
            "snipped_duration_sec": round(len(snipped) / float(sample_rate), 3),
            "trimmed_lead_sec": round(start_idx / float(sample_rate), 3),
            "trimmed_trail_sec": round((raw_len - end_idx) / float(sample_rate), 3),
            "gate_db": round(gate_db, 1),
        }
        return snipped, meta


class AutoDecodeSquelchDaemon:
    """
    Modern Carrier Detect (DCD) background daemon for retro tape decks.

    Maintains a rolling 5-second audio ring buffer from the selected input
    device, runs periodic lightweight FFT pilot checks, automatically locks the
    pre-roll + incoming FSK audio stream when a sustained tape leader tone is
    detected, and dispatches finished captures directly into the tape decode
    pipeline (`TapeModem`, `TapeArchive`, `BlockTextCodec`, `MysteryCassetteSandbox`).
    """

    def __init__(
        self,
        output_dir: Optional[str] = None,
        converted_dir: Optional[str] = None,
        input_device: Optional[Dict[str, str]] = None,
        profile_name: str = "standard",
        buffer_seconds: float = 5.0,
        sample_rate: int = 48000,
        fft_size: int = 4096,
        hop_samples: int = 2048,
        sustain_sec: float = 0.45,
        post_silence_sec: float = 1.6,
        min_capture_sec: float = 0.8,
        max_capture_sec: float = 300.0,
        min_rms_db: float = -42.0,
        min_tonality: float = 0.30,
        min_snr_db: float = 10.0,
        demuffle_eq: bool = True,
        pilot_band_hz: Tuple[float, float] = PilotToneDetector.DEFAULT_PILOT_BAND_HZ,
        status_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        decode_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        capture_mode: str = "live",
        enable_loopback: bool = False,
        min_status_interval_sec: float = 0.08,
        monitor_only: bool = False,
        enable_audio_cue: bool = True,
        auto_play_retro: bool = False,
        live_video_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        live_buffer_mode: str = "auto",
        calibration_compensation: Optional[Any] = None,
        live_realtime: Optional[bool] = None,
        monitor_output_device: Optional[Dict[str, str]] = None,
        deck_output_device: Optional[Dict[str, str]] = None,
        nbsc_only: bool = False,
        lock_mode: str = "auto",
        soft_stepdown_sec: float = 1.5,
        force_stepdown_sec: float = 1.5,
        idle_shutoff_sec: float = 60.0,
        live_monitor_continuous: bool = False,
        fallback_header: Optional[Any] = None,
        enable_live_audio_output: bool = True,
    ) -> None:
        self.output_dir = output_dir or RECEIVED_DIR
        self.converted_dir = converted_dir or CONVERTED_DIR
        self.input_device = input_device
        self.monitor_output_device = dict(monitor_output_device) if monitor_output_device else None
        self.deck_output_device = dict(deck_output_device) if deck_output_device else None
        self.profile_name = profile_name if profile_name in ("vintage", "standard", "turbo") else "standard"
        self.buffer_seconds = max(5.0, float(buffer_seconds))
        self.sample_rate = int(sample_rate)
        self.fft_size = int(fft_size)
        self.hop_samples = max(512, min(self.fft_size, int(hop_samples)))
        self.sustain_sec = max(0.15, float(sustain_sec))
        self.post_silence_sec = max(0.4, float(post_silence_sec))
        self.min_capture_sec = max(0.25, float(min_capture_sec))
        self.max_capture_sec = max(10.0, float(max_capture_sec))
        self._explicit_min_rms_db = float(min_rms_db)
        self.min_rms_db = float(min_rms_db)
        self.min_tonality = float(min_tonality)
        self.min_snr_db = float(min_snr_db)
        self.demuffle_eq = bool(demuffle_eq)
        self.pilot_band_hz = pilot_band_hz
        self.status_callback = status_callback
        self.decode_callback = decode_callback
        self.capture_mode = capture_mode  # "live" (subprocess) or "manual_feed" (in-memory injection)
        self.enable_loopback = bool(enable_loopback)
        self.min_status_interval_sec = max(0.05, float(min_status_interval_sec))
        self.monitor_only = bool(monitor_only)
        self.enable_audio_cue = bool(enable_audio_cue)
        self.auto_play_retro = bool(auto_play_retro)
        self.live_video_callback = live_video_callback
        self.live_buffer_mode = str(live_buffer_mode or "auto")
        self.calibration_compensation = calibration_compensation
        self.nbsc_only = bool(nbsc_only)
        lm_norm = str(lock_mode or "auto").strip().lower()
        self.lock_mode: str = lm_norm if lm_norm in ("auto", "hard", "soft", "force") else "auto"
        self.soft_stepdown_sec: float = max(0.2, float(soft_stepdown_sec))
        self.force_stepdown_sec: float = max(0.2, float(force_stepdown_sec))
        self.idle_shutoff_sec: float = max(0.0, float(idle_shutoff_sec))
        self.live_monitor_continuous: bool = bool(live_monitor_continuous)
        self.fallback_header = fallback_header
        self.enable_live_audio_output: bool = bool(enable_live_audio_output)
        self.live_realtime = (
            (self.capture_mode != "manual_feed")
            if live_realtime is None
            else bool(live_realtime)
        )
        self._route_mon: Optional[ReelyRouteMonitor] = None

        self.max_buffer_samples = int(round(self.buffer_seconds * self.sample_rate))
        self._lock = threading.RLock()
        self._ring: "deque[int]" = deque(maxlen=self.max_buffer_samples)
        self._ring_r: "deque[int]" = deque(maxlen=self.max_buffer_samples)
        self._locked_pcm = array.array("h")
        self._locked_pcm_r = array.array("h")
        self._capture_channels = 2 if getattr(self, "live_video_callback", None) is not None else 1
        self._active_capture_channels = self._capture_channels
        self._live_session_channels = 1
        self._feed_r_remainder = array.array("h")
        self._recent_r_snapshots: "deque" = deque(maxlen=4)
        self._r_snapshot_taken = False
        self._use_right_for_mono = False
        self._live_volume = 0.80
        self._live_muted = False

        self._state = "STOPPED"
        self._running = False
        self._stop_event = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._loopback_proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._decode_threads: List[threading.Thread] = []
        self._last_status_emit_ts: float = 0.0
        self._last_emitted_state: str = ""

        self._live_session_seq: int = 0
        self._live_nbsc_session: Optional[Any] = None
        self._live_nbsc_state: str = "STANDBY"
        self._live_nbsc_verified: bool = False
        self._live_nbsc_label: str = ""

        self._samples_since_fft = 0
        self._pilot_hits = 0
        self._pilot_misses = 0
        self._pilot_freq_ema = 0.0
        self._pilot_standard = ""
        self._silence_samples = 0
        self._decode_count = 0
        self._active_lock_mode: str = "standby"
        self._unrecovered_sec: float = 0.0
        self._idle_silence_sec: float = 0.0
        self._mono_fallback_warn: bool = False
        self._last_telemetry: Dict[str, Any] = {
            "state": "STOPPED",
            "dcd_locked": False,
            "monitor_only": self.monitor_only,
            "peak_hz": 0.0,
            "rms_db": -96.0,
            "tonality": 0.0,
            "snr_db": 0.0,
            "buffered_sec": 0.0,
            "captured_sec": 0.0,
            "tail_countdown_sec": None,
            "standard": "Stopped",
            "signal_warning": "",
            "waveform_pts": [0.0] * 48,
            "spectrum_bars": [0.0] * 24,
            "decode_count": 0,
            "last_event": "Daemon stopped.",
            "live_nbsc_state": "STANDBY",
            "live_nbsc_verified": False,
            "live_nbsc_label": "",
            "lock_mode": self.lock_mode,
            "active_lock_mode": self._active_lock_mode,
            "mono_fallback": False,
        }

    def is_running(self) -> bool:
        """Return True while the daemon capture/monitor loop is active."""
        with self._lock:
            return bool(self._running)

    def get_live_nbsc_session(self) -> Optional[Any]:
        """Return the current or most recent `NBSCLiveSession`, if any."""
        with self._lock:
            return self._live_nbsc_session

    def get_rolling_buffer_snapshot(self) -> array.array:
        """Return a thread-safe snapshot of the rolling <=5-second 16-bit mono PCM buffer."""
        with self._lock:
            return array.array("h", self._ring)

    def get_status(self) -> Dict[str, Any]:
        """Return the latest thread-safe telemetry snapshot."""
        with self._lock:
            snap = dict(self._last_telemetry)
            snap["buffered_sec"] = round(len(self._ring) / float(self.sample_rate), 2)
            snap["captured_sec"] = round(len(self._locked_pcm) / float(self.sample_rate), 2)
            snap["live_nbsc_state"] = self._live_nbsc_state
            snap["live_nbsc_verified"] = self._live_nbsc_verified
            snap["live_nbsc_label"] = self._live_nbsc_label
            snap["lock_mode"] = self.lock_mode
            snap["active_lock_mode"] = self._active_lock_mode
            snap["mono_fallback"] = bool(self._mono_fallback_warn)
            return snap

    def _emit_status(self, force: bool = False, **updates: Any) -> None:
        now = time.monotonic()
        should_notify = False
        with self._lock:
            self._last_telemetry.update(updates)
            self._last_telemetry["buffered_sec"] = round(len(self._ring) / float(self.sample_rate), 2)
            self._last_telemetry["captured_sec"] = round(len(self._locked_pcm) / float(self.sample_rate), 2)
            self._last_telemetry["decode_count"] = self._decode_count
            self._last_telemetry["live_nbsc_state"] = self._live_nbsc_state
            self._last_telemetry["live_nbsc_verified"] = self._live_nbsc_verified
            self._last_telemetry["live_nbsc_label"] = self._live_nbsc_label
            self._last_telemetry["lock_mode"] = self.lock_mode
            self._last_telemetry["active_lock_mode"] = self._active_lock_mode
            self._last_telemetry["mono_fallback"] = bool(self._mono_fallback_warn)
            snap = dict(self._last_telemetry)
            cur_state = snap.get("state", "")
            if (
                force
                or cur_state != self._last_emitted_state
                or (now - self._last_status_emit_ts) >= self.min_status_interval_sec
            ):
                self._last_emitted_state = cur_state
                self._last_status_emit_ts = now
                should_notify = True
        if should_notify and self.status_callback is not None:
            try:
                self.status_callback(snap)
            except Exception:
                pass

    def set_lock_mode(
        self,
        lock_mode: str,
        idle_shutoff_sec: Optional[float] = None,
    ) -> None:
        """Update requested lock mode (`auto` | `hard` | `soft` | `force`) and/or idle shutoff live."""
        norm = str(lock_mode or "auto").strip().lower()
        if norm not in ("auto", "hard", "soft", "force"):
            norm = "auto"
        start_mode: Optional[str] = None
        sess_to_update: Optional[Any] = None
        target_sess_mode: Optional[str] = None
        with self._lock:
            self.lock_mode = norm
            if idle_shutoff_sec is not None:
                self.idle_shutoff_sec = max(0.0, float(idle_shutoff_sec))
            self._unrecovered_sec = 0.0
            sess = self._live_nbsc_session
            running_live = bool(self._running and self.live_monitor_continuous and not self.monitor_only)
            if sess is not None:
                sess_to_update = sess
                if norm in ("soft", "force"):
                    target_sess_mode = norm
                elif norm == "hard":
                    target_sess_mode = "hard"
                else:
                    target_sess_mode = "hard" if sess.verified else sess.lock_mode
            elif norm in ("soft", "force"):
                self._active_lock_mode = norm
                if running_live:
                    start_mode = norm
            else:
                self._active_lock_mode = "standby"
        if sess_to_update is not None and target_sess_mode is not None:
            sess_to_update.set_lock_mode(target_sess_mode)
            with self._lock:
                self._active_lock_mode = sess_to_update.lock_mode
        elif start_mode is not None:
            self._start_live_nbsc_session(
                self.get_rolling_buffer_snapshot(),
                1500.0,
                initial_lock_mode=start_mode,
                bypass_pilot_check=True,
            )
        self._emit_status(force=True)

    def _resolve_calibration_compensation(self) -> Optional[Any]:
        """Return explicit calibration override or lazily load active disk profile compensation."""
        if self.calibration_compensation is not None:
            return self.calibration_compensation
        try:
            from Reely_Core.audio.deck_calibration import CalibrationManager
            return CalibrationManager.get_active_compensation()
        except Exception:
            return None

    def _start_live_nbsc_session(
        self,
        preroll_pcm: array.array,
        pilot_hz: float,
        *,
        initial_lock_mode: str = "hard",
        bypass_pilot_check: bool = False,
    ) -> None:
        """Start a streaming NBSC verifier/decoder session on verified pilot or Soft/Force fallback."""
        if self.live_video_callback is None or self.monitor_only:
            return
        comp = self._resolve_calibration_compensation()
        if not bypass_pilot_check:
            if comp is not None and getattr(comp, "active", False):
                min_p, max_p = 675.0, 3450.0
            else:
                min_p, max_p = 1320.0, 1680.0
            if not (min_p <= float(pilot_hz) <= max_p):
                return
        try:
            from Reely_Core.NBSC_Plus.nbsc_live import NBSCLiveSession
        except Exception:
            return

        eff_init_mode = initial_lock_mode if initial_lock_mode in ("hard", "soft", "force") else "hard"
        prev_sess = None
        with self._lock:
            prev_sess = self._live_nbsc_session
            self._live_session_seq += 1
            sid = self._live_session_seq
            self._active_lock_mode = eff_init_mode
            if eff_init_mode == "hard":
                self._live_nbsc_state = "VERIFYING"
                self._live_nbsc_verified = False
                self._live_nbsc_label = f"Verifying {pilot_hz:.0f} Hz carrier..."
            else:
                self._live_nbsc_state = "SOFT LOCK" if eff_init_mode == "soft" else "FORCE MON"
                self._live_nbsc_verified = False
                self._live_nbsc_label = (
                    "Soft Lock (sync-only)"
                    if eff_init_mode == "soft"
                    else "Force Monitor (raw CRT)"
                )

        if prev_sess is not None:
            try:
                prev_sess.abort()
            except Exception:
                pass

        def _on_live_evt(ev: Dict[str, Any]) -> None:
            kind = ev.get("kind", "")
            should_emit = False
            with self._lock:
                if sid != self._live_session_seq:
                    return
                if kind == "verified":
                    self._live_nbsc_state = "VERIFIED"
                    self._live_nbsc_verified = True
                    self._live_nbsc_label = ev.get("summary", "NBSC Video")
                    self._active_lock_mode = "hard"
                    self._unrecovered_sec = 0.0
                    self._idle_silence_sec = 0.0
                    should_emit = True
                elif kind == "lock_mode_changed":
                    new_lm = str(ev.get("lock_mode") or "hard")
                    self._active_lock_mode = new_lm
                    if new_lm == "hard":
                        self._live_nbsc_label = ev.get("summary", self._live_nbsc_label or "Hard Lock")
                    elif new_lm == "soft":
                        self._live_nbsc_label = "Soft Lock (sync-only)"
                    elif new_lm == "force":
                        self._live_nbsc_label = "Force Monitor (raw CRT)"
                    if bool(ev.get("recovered", False)):
                        self._unrecovered_sec = 0.0
                        self._idle_silence_sec = 0.0
                    should_emit = True
                elif kind == "rejected":
                    self._live_nbsc_state = "REJECTED"
                    self._live_nbsc_verified = False
                    if self.lock_mode == "hard" or not self.live_monitor_continuous:
                        self._live_nbsc_label = ""
                    should_emit = True
                elif kind in ("signal_lost", "ended", "error"):
                    self._live_nbsc_state = ev.get("state", self._live_nbsc_state)
                    should_emit = True
            if should_emit:
                self._emit_status(force=True)
            if self.live_video_callback is not None:
                try:
                    self.live_video_callback(ev)
                except Exception:
                    pass

        comp = self._resolve_calibration_compensation()
        with self._lock:
            init_vol = float(getattr(self, "_live_volume", 0.80))
            init_muted = bool(getattr(self, "_live_muted", False))
            allow_audio = bool(getattr(self, "enable_live_audio_output", True))
        src_lbl = (
            f"DCD Input ({pilot_hz:.0f} Hz)"
            if eff_init_mode == "hard"
            else ("Line-In (Soft Lock)" if eff_init_mode == "soft" else "Line-In (Force Monitor)")
        )
        sess = NBSCLiveSession(
            session_id=sid,
            source_label=src_lbl,
            pilot_hz=pilot_hz,
            buffer_mode=self.live_buffer_mode,
            event_callback=_on_live_evt,
            compensation=comp,
            live_realtime=self.live_realtime,
            enable_audio_output=allow_audio,
            initial_volume=init_vol,
            initial_muted=init_muted,
            sample_rate=self.sample_rate,
            lock_mode=eff_init_mode,
            fallback_header=self.fallback_header,
        )
        preroll_inter: Optional[array.array] = None
        with self._lock:
            if sid != self._live_session_seq:
                sess.abort()
                return
            self._live_nbsc_session = sess
            live_ch = 1 if getattr(self, "_use_right_for_mono", False) else max(1, int(getattr(self, "_live_session_channels", 1)))
            if live_ch >= 2 and preroll_pcm and len(self._ring_r) >= len(preroll_pcm):
                n_p = len(preroll_pcm)
                r_slice = list(self._ring_r)[-n_p:]
                l_arr = (
                    preroll_pcm
                    if isinstance(preroll_pcm, array.array) and preroll_pcm.typecode == "h"
                    else array.array("h", preroll_pcm)
                )
                preroll_inter = array.array("h", [0] * (n_p * 2))
                preroll_inter[0::2] = l_arr
                preroll_inter[1::2] = array.array("h", r_slice)
        if preroll_inter is not None:
            sess.feed_pcm(preroll_inter, channels=2, sample_rate=self.sample_rate)
        elif preroll_pcm:
            sess.feed_pcm(preroll_pcm, channels=1, sample_rate=self.sample_rate)

    def _feed_live_nbsc_pcm(self, samples: Sequence[int]) -> None:
        with self._lock:
            sess = self._live_nbsc_session
            live_ch = (
                1
                if getattr(self, "_use_right_for_mono", False)
                else max(1, int(getattr(self, "_live_session_channels", 1)))
            )
        if sess is not None and samples:
            feed_ch = 2 if (live_ch >= 2 and len(samples) % 2 == 0) else 1
            sess.feed_pcm(samples, channels=feed_ch, sample_rate=self.sample_rate)

    def set_live_audio_controls(self, volume: float, muted: bool) -> None:
        with self._lock:
            self._live_volume = max(0.0, min(1.0, float(volume)))
            self._live_muted = bool(muted)
            sess = self._live_nbsc_session
        if sess is not None:
            try:
                sess.set_volume(self._live_volume)
                sess.set_muted(self._live_muted)
            except Exception:
                pass

    def _finish_live_nbsc_session(self, abort: bool = False) -> None:
        with self._lock:
            sess = self._live_nbsc_session
            if abort:
                self._live_session_seq += 1
                self._live_nbsc_session = None
                self._live_nbsc_state = "STANDBY"
                self._live_nbsc_verified = False
                self._live_nbsc_label = ""
                self._active_lock_mode = "standby"
        if sess is not None:
            try:
                if abort:
                    sess.abort()
                else:
                    sess.mark_eof()
            except Exception:
                pass

    def _start_loopback_nonblocking(self) -> None:
        """
        Route monitored tape input via built-in `Reely Route` PipeWire stream,
        subject to the Feedback Loop Guard (`monitor_output != deck_output`).
        """
        if not self.enable_loopback or self.capture_mode == "manual_feed":
            return
        mon_dev = self.monitor_output_device
        deck_out = self.deck_output_device
        if mon_dev is None or deck_out is None:
            try:
                _en, saved_mon = DeviceManager.get_monitor_config()
                if mon_dev is None:
                    mon_dev = saved_mon
                if deck_out is None:
                    _, deck_out = DeviceManager.get_active_devices()
            except Exception:
                pass
        ok, reason = ReelyRouteMonitor.validate_route(deck_out, mon_dev)
        if not ok:
            self._emit_status(last_event=reason)
            return
        mon = ReelyRouteMonitor.instance()
        started, msg = mon.configure(
            enabled=True,
            monitor_output_device=mon_dev,
            deck_output_device=deck_out,
            input_device=self.input_device,
            standalone_capture=False,
            channels=max(1, int(getattr(self, "_active_capture_channels", 1))),
        )
        with self._lock:
            self._route_mon = mon if started else None
        if started:
            self._emit_status(last_event=msg)

    def _stop_loopback_proc(self, force_kill: bool = False) -> None:
        with self._lock:
            mon = self._route_mon
            self._route_mon = None
            lb_proc = self._loopback_proc
            self._loopback_proc = None
        if mon is not None:
            mon.stop(force_kill=force_kill)
        if lb_proc is not None:
            _safe_terminate_proc(lb_proc, timeout=0.6 if force_kill else 1.5, force_kill=force_kill)

    def _dispatch_decode_async(
        self,
        captured_pcm: array.array,
        pilot_hz: float,
        resume_listening: bool = True,
    ) -> threading.Thread:
        """Always run WAV snip/save + decoding payload inside a detached background thread."""
        t = threading.Thread(
            target=self._finalize_and_decode,
            args=(captured_pcm, pilot_hz, resume_listening),
            daemon=True,
            name="AutoDecodePipelineWorker",
        )
        with self._lock:
            self._decode_threads = [th for th in self._decode_threads if th.is_alive()]
            self._decode_threads.append(t)
        t.start()
        return t

    def wait_for_pending_decodes(self, timeout: float = 15.0) -> None:
        """Wait for any in-flight background decode worker threads to finish (for CLI/tests)."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                alive = [th for th in self._decode_threads if th.is_alive()]
                self._decode_threads = alive
            if not alive or time.monotonic() >= deadline:
                return
            remaining = max(0.01, deadline - time.monotonic())
            alive[0].join(timeout=remaining)

    def _reset_lock_state(self) -> None:
        with self._lock:
            r_cur = getattr(self, "_locked_pcm_r", None)
            l_cur = getattr(self, "_locked_pcm", None)
            if (
                not getattr(self, "_r_snapshot_taken", False)
                and r_cur
                and l_cur
                and len(r_cur) == len(l_cur)
                and len(r_cur) > 0
            ):
                if hasattr(self, "_recent_r_snapshots"):
                    self._recent_r_snapshots.append((len(l_cur), array.array("h", r_cur)))
            self._r_snapshot_taken = False
            self._locked_pcm = array.array("h")
            self._locked_pcm_r = array.array("h")
        self._pilot_hits = 0
        self._pilot_misses = 0
        self._pilot_freq_ema = 0.0
        self._pilot_standard = ""
        self._silence_samples = 0
        self._use_right_for_mono = False

    def _build_capture_cmd(self) -> List[str]:
        if not _is_linux():
            raise AudioHWError(
                "Linux CLI capture tools are unavailable on this platform; install 'sounddevice' (pip install sounddevice)."
            )
        dev = self.input_device
        if not dev:
            dev, _ = DeviceManager.get_active_devices()
        in_name = dev.get("name", "default")
        pw_target = _resolve_pw_target(dev)
        cap_ch = max(1, int(getattr(self, "_active_capture_channels", 1)))

        pw_record = shutil.which("pw-record")
        ffmpeg = shutil.which("ffmpeg")
        parecord = shutil.which("parecord")
        arecord = shutil.which("arecord")

        if pw_record:
            # Always pass --raw when streaming to '-' so PipeWire emits native
            # s16le PCM instead of a big-endian .snd/.au container.
            return (
                ["pw-record", "--raw", "--target", pw_target, "--format=s16", f"--rate={self.sample_rate}", f"--channels={cap_ch}", "-"]
                if pw_target != "default"
                else ["pw-record", "--raw", "--format=s16", f"--rate={self.sample_rate}", f"--channels={cap_ch}", "-"]
            )
        if ffmpeg:
            src_arg = in_name if in_name != "default" else "default"
            return ["ffmpeg", "-f", "pulse", "-i", src_arg, "-ac", str(cap_ch), "-ar", str(self.sample_rate), "-f", "s16le", "-"]
        if parecord:
            return (
                ["parecord", "--raw", "-d", in_name, "--format=s16le", f"--rate={self.sample_rate}", f"--channels={cap_ch}"]
                if in_name != "default"
                else ["parecord", "--raw", "--format=s16le", f"--rate={self.sample_rate}", f"--channels={cap_ch}"]
            )
        if arecord:
            return ["arecord", "-f", "S16_LE", "-r", str(self.sample_rate), "-c", str(cap_ch), "-t", "raw", "-"]
        raise AudioHWError("No supported PCM capture tool found (sounddevice, pw-record, ffmpeg, parecord, or arecord).")

    def _open_capture_handle(self, cap_ch: int) -> Any:
        sd, sd_err = _import_sounddevice()
        if sd is not None:
            dev = self.input_device
            if not dev:
                try:
                    dev, _ = DeviceManager.get_active_devices()
                except Exception:
                    dev = {"id": "default", "name": "default"}
            blk = max(64, int(self.hop_samples // max(1, cap_ch)))
            return _SoundDeviceInputAdapter(
                self.sample_rate, cap_ch, dev, blocksize=blk, sd_mod=sd
            )
        if not _is_linux():
            raise AudioHWError(
                f"sounddevice backend unavailable ({sd_err}). Install it with: pip install sounddevice"
            )
        cmd = self._build_capture_cmd()
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def start(self) -> None:
        """Start the rolling buffer listener and Carrier Detect / Live Scope daemon thread."""
        init_state = "MONITORING" if self.monitor_only else "LISTENING"
        init_std = "Live Audio Scope (Monitor Only)" if self.monitor_only else "Scanning 5s Rolling Buffer..."
        init_evt = (
            "Live Audio Scope active (monitor only - no capture/decode)."
            if self.monitor_only
            else "Auto-Decode Squelch (DCD) armed on input device."
        )
        with self._lock:
            if self._running:
                return
            comp = self._resolve_calibration_compensation()
            if (
                abs(self._explicit_min_rms_db - (-42.0)) < 0.05
                and comp is not None
                and getattr(comp, "active", False)
            ):
                self.min_rms_db = float(getattr(comp, "dcd_squelch_dbfs", -42.0))
            self._running = True
            self._stop_event.clear()
            self._ring.clear()
            self._ring_r.clear()
            self._feed_r_remainder = array.array("h")
            self._reset_lock_state()
            self._samples_since_fft = 0
            self._unrecovered_sec = 0.0
            self._idle_silence_sec = 0.0
            self._mono_fallback_warn = False
            self._active_lock_mode = (
                self.lock_mode
                if (self.live_monitor_continuous and not self.monitor_only and self.lock_mode in ("soft", "force"))
                else "standby"
            )
            self._state = init_state

        if self.enable_loopback and self.capture_mode != "manual_feed":
            ReelyRouteMonitor.instance().pause_standalone_capture()
            self._start_loopback_nonblocking()

        self._emit_status(
            force=True,
            state=init_state,
            dcd_locked=False,
            monitor_only=self.monitor_only,
            tail_countdown_sec=None,
            signal_warning="",
            waveform_pts=[0.0] * 48,
            spectrum_bars=[0.0] * 24,
            standard=init_std,
            last_event=init_evt,
        )

        if self.live_monitor_continuous and not self.monitor_only and self.lock_mode in ("soft", "force"):
            self._start_live_nbsc_session(
                array.array("h"),
                1500.0,
                initial_lock_mode=self.lock_mode,
                bypass_pilot_check=True,
            )

        if self.capture_mode == "manual_feed":
            return

        try:
            cap_ch = max(1, int(getattr(self, "_active_capture_channels", 1)))
            proc = self._open_capture_handle(cap_ch)
            self._proc = proc
            _register_child_proc(proc)
        except Exception as exc:
            with self._lock:
                self._running = False
                self._state = "STOPPED"
            raise AudioHWError(f"Failed starting Auto-Decode input capture: {exc}")

        self._thread = threading.Thread(target=self._capture_loop, daemon=True, name="AutoDecodeDCD")
        self._thread.start()

    def finish_captured_now(self) -> bool:
        """
        Fail-safe manual cut: immediately snip and decode the currently locked capture
        buffer without waiting for the end-of-tape trailing silence timeout or aborting.
        Returns True if a decode job was dispatched.
        """
        cap_pcm: Optional[array.array] = None
        locked_hz = 0.0
        with self._lock:
            if not self._running or self._state != "CARRIER_LOCKED":
                return False
            min_samples = max(int(0.20 * self.sample_rate), min(int(self.min_capture_sec * self.sample_rate), len(self._locked_pcm)))
            if len(self._locked_pcm) < int(0.20 * self.sample_rate) or len(self._locked_pcm) < min_samples:
                self._state = "LISTENING"
                self._reset_lock_state()
                self._emit_status(
                    force=True,
                    state="LISTENING",
                    dcd_locked=False,
                    tail_countdown_sec=None,
                    signal_warning="",
                    last_event="Capture discarded (<0.2s) -- returning to listening.",
                )
                return False
            cap_pcm = array.array("h", self._locked_pcm)
            locked_hz = self._pilot_freq_ema
            self._state = "DECODING"
            self._reset_lock_state()

        self._emit_status(
            force=True,
            state="DECODING",
            dcd_locked=False,
            tail_countdown_sec=None,
            signal_warning="",
            standard="Manual End-of-Tape Cut -- Decoding...",
            last_event="Manual Finish triggered -- snipping and decoding captured audio now.",
        )
        self._finish_live_nbsc_session(abort=False)
        self._dispatch_decode_async(cap_pcm, locked_hz, resume_listening=True)
        return True

    def force_abort(self) -> None:
        """
        Instant emergency abort & safe reset: kills PipeWire capture/loopback subprocesses
        and unblocks `_capture_loop` pipes immediately without decoding or blocking GUI.
        """
        with self._lock:
            self._running = False
            self._stop_event.set()
            proc = self._proc
            self._proc = None
            lb_proc = self._loopback_proc
            self._loopback_proc = None
            self._reset_lock_state()
            self._state = "STOPPED"

        self._finish_live_nbsc_session(abort=True)
        # Immediately kill & close pipes in daemon or fast timeout so caller never blocks
        _safe_terminate_proc(lb_proc, timeout=0.3, force_kill=True)
        _safe_terminate_proc(proc, timeout=0.3, force_kill=True)

        self._emit_status(
            force=True,
            state="STOPPED",
            dcd_locked=False,
            tail_countdown_sec=None,
            signal_warning="",
            waveform_pts=[0.0] * 48,
            spectrum_bars=[0.0] * 24,
            standard="Aborted / Reset",
            last_event="FORCE ABORT: Audio stream & buffers reset safely (no decode).",
        )

    def stop(self, flush_locked: bool = True, wait_workers: bool = True) -> None:
        """
        Stop capturing cleanly without blocking any caller on decoding work.
        When `wait_workers=False` (used by GUI shutdown/disarm), subprocess teardown
        and optional flush decode execute asynchronously in a detached thread.
        """
        with self._lock:
            if not self._running and self._state == "STOPPED":
                return
            self._running = False
            self._stop_event.set()
            proc = self._proc
            self._proc = None

        def _teardown_worker() -> None:
            _safe_terminate_proc(proc, timeout=1.5, force_kill=False)
            self._stop_loopback_proc(force_kill=not flush_locked)

            worker = self._thread
            self._thread = None
            if worker is not None and worker is not threading.current_thread():
                worker.join(timeout=2.5)

            captured_tail: Optional[array.array] = None
            locked_hz = 0.0
            with self._lock:
                if flush_locked and self._state == "CARRIER_LOCKED":
                    min_samples = int(round(self.min_capture_sec * self.sample_rate))
                    if len(self._locked_pcm) >= min_samples:
                        captured_tail = array.array("h", self._locked_pcm)
                        locked_hz = self._pilot_freq_ema
                self._reset_lock_state()
                self._state = "STOPPED"

            self._finish_live_nbsc_session(abort=(not flush_locked or captured_tail is None))
            if captured_tail is not None:
                self._dispatch_decode_async(captured_tail, locked_hz, resume_listening=False)

            self._emit_status(
                force=True,
                state="STOPPED",
                dcd_locked=False,
                tail_countdown_sec=None,
                signal_warning="",
                waveform_pts=[0.0] * 48,
                spectrum_bars=[0.0] * 24,
                standard="Stopped",
                last_event="Auto-Decode Squelch (DCD) stopped.",
            )

        if wait_workers:
            _teardown_worker()
        else:
            threading.Thread(
                target=_teardown_worker,
                daemon=True,
                name="AutoDecodeDCDStop",
            ).start()

    def _capture_loop(self) -> None:
        while not self._stop_event.is_set() and self._running:
            cap_ch = max(1, int(getattr(self, "_active_capture_channels", 1)))
            frames_per_read = max(1, self.hop_samples // cap_ch)
            chunk_bytes = frames_per_read * 2 * cap_ch
            reads_ok = 0
            try:
                while not self._stop_event.is_set():
                    proc = self._proc
                    if proc is None or proc.stdout is None:
                        break
                    try:
                        raw = proc.stdout.read(chunk_bytes)
                    except (ValueError, BrokenPipeError, OSError):
                        break
                    if not raw:
                        break
                    usable = len(raw) - (len(raw) % 2)
                    if usable <= 0:
                        continue
                    arr = array.array("h")
                    arr.frombytes(raw[:usable])
                    if sys.byteorder != "little":
                        arr.byteswap()
                    reads_ok += 1
                    with self._lock:
                        mon = self._route_mon
                    if mon is not None and not mon.is_muted_for_guard():
                        mon.push_pcm(raw[:usable], channels=cap_ch)
                    self.feed_pcm_samples(arr, channels=cap_ch)
            except Exception as exc:
                if not self._stop_event.is_set():
                    self._emit_status(last_event=f"Audio stream warning: {exc}")

            if reads_ok == 0 and cap_ch > 1 and not self._stop_event.is_set() and self._running:
                old_proc = self._proc
                self._proc = None
                if old_proc is not None:
                    _unregister_child_proc(old_proc)
                    _safe_terminate_proc(old_proc, timeout=0.5)
                self._active_capture_channels = 1
                self._mono_fallback_warn = True
                self._emit_status(
                    force=True,
                    signal_warning="2-ch capture unsupported on input — degraded to 1-ch mono",
                    last_event="Input device rejected 2-ch capture; falling back to mono capture.",
                )
                try:
                    proc = self._open_capture_handle(1)
                    self._proc = proc
                    _register_child_proc(proc)
                    continue
                except Exception as exc:
                    if not self._stop_event.is_set():
                        self._emit_status(last_event=f"Mono capture fallback error: {exc}")
            break

    def feed_pcm_samples(self, samples: Sequence[int], channels: int = 1) -> None:
        """
        Ingest 16-bit mono (or interleaved stereo Track L+R) PCM samples into the
        rolling 5s ring buffer, run FFT pilot detection once sufficient hop samples
        arrive, and manage DCD lock -> continuous capture -> automatic tape decode.
        """
        ch = max(1, int(channels or 1))
        samples_r: Optional[array.array] = None
        if ch >= 2:
            raw_h = samples if isinstance(samples, array.array) and samples.typecode == "h" else array.array("h", samples)
            with self._lock:
                if len(self._feed_r_remainder) > 0:
                    joined = array.array("h", self._feed_r_remainder)
                    joined.extend(raw_h)
                    raw_h = joined
                    self._feed_r_remainder = array.array("h")
                n_frames = len(raw_h) // ch
                rem = len(raw_h) % ch
                if rem:
                    self._feed_r_remainder.extend(raw_h[n_frames * ch :])
                self._live_session_channels = 2
            if n_frames <= 0:
                return
            samples = array.array("h", raw_h[0 : n_frames * ch : ch])
            samples_r = array.array("h", raw_h[1 : n_frames * ch : ch])
        else:
            with self._lock:
                self._live_session_channels = 1
        if not samples:
            return

        to_decode: Optional[Tuple[array.array, float]] = None
        emit_payload: Optional[Dict[str, Any]] = None
        force_emit = False
        just_locked = False
        locked_preroll: Optional[array.array] = None
        locked_hz_start = 0.0
        locked_init_mode = "hard"
        locked_bypass_pilot = False
        switch_sess_mode: Optional[str] = None
        switch_sess_target: Optional[Any] = None
        idle_shutoff_reason: Optional[str] = None
        feed_live_chunk: Optional[Sequence[int]] = None
        finish_live_mode: Optional[str] = None

        with self._lock:
            if not self._running:
                return

            self._ring.extend(samples)
            if samples_r is not None:
                self._ring_r.extend(samples_r[: len(samples)])
            elif len(self._ring_r) > 0:
                self._ring_r.extend([0] * len(samples))
            self._samples_since_fft += len(samples)

            was_locked = self._state == "CARRIER_LOCKED"
            should_feed_live = bool(
                self._live_nbsc_session is not None and (was_locked or self.live_monitor_continuous)
            )
            if was_locked and not self.live_monitor_continuous:
                if self._use_right_for_mono and samples_r is not None:
                    self._locked_pcm.extend(samples_r[: len(samples)])
                else:
                    self._locked_pcm.extend(samples)
                    if samples_r is not None:
                        self._locked_pcm_r.extend(samples_r[: len(samples)])
                    elif len(self._locked_pcm_r) > 0:
                        self._locked_pcm_r.extend([0] * len(samples))

            if should_feed_live:
                if self._use_right_for_mono and samples_r is not None:
                    feed_live_chunk = samples_r[: len(samples)]
                elif samples_r is not None:
                    n_s = min(len(samples), len(samples_r))
                    l_arr = (
                        samples[:n_s]
                        if isinstance(samples, array.array) and samples.typecode == "h"
                        else array.array("h", samples[:n_s])
                    )
                    inter = array.array("h", [0] * (n_s * 2))
                    inter[0::2] = l_arr
                    inter[1::2] = samples_r[:n_s]
                    feed_live_chunk = inter
                else:
                    feed_live_chunk = samples

            # Evaluate FFT when hop_samples accumulated and at least fft_size buffered
            if self._samples_since_fft >= self.hop_samples and len(self._ring) >= self.fft_size:
                self._samples_since_fft = 0
                tail = list(self._ring)[-self.fft_size:]
                metrics = PilotToneDetector.analyze_window(
                    tail,
                    sample_rate=self.sample_rate,
                    pilot_band_hz=self.pilot_band_hz,
                    min_rms_db=self.min_rms_db,
                    min_tonality=self.min_tonality,
                    min_snr_db=self.min_snr_db,
                    demuffle_eq=self.demuffle_eq,
                )
                if (
                    self._state == "CARRIER_LOCKED"
                    and self._use_right_for_mono
                    and len(self._ring_r) >= self.fft_size
                ):
                    metrics = PilotToneDetector.analyze_window(
                        list(self._ring_r)[-self.fft_size:],
                        sample_rate=self.sample_rate,
                        pilot_band_hz=self.pilot_band_hz,
                        min_rms_db=self.min_rms_db,
                        min_tonality=self.min_tonality,
                        min_snr_db=self.min_snr_db,
                        demuffle_eq=self.demuffle_eq,
                    )
                vis_fields = {
                    "monitor_only": self.monitor_only,
                    "waveform_pts": metrics.get("waveform_pts", [0.0] * 48),
                    "spectrum_bars": metrics.get("spectrum_bars", [0.0] * 24),
                }

                if self.monitor_only:
                    sig_warn = (
                        f"PILOT SEEN ({metrics['peak_hz']:.0f} Hz) -- MONITOR ONLY"
                        if metrics["is_pilot_candidate"]
                        else ("LIVE AUDIO PRESENT -- MONITOR ONLY" if metrics["has_signal"] else "")
                    )
                    emit_payload = {
                        **vis_fields,
                        "state": "MONITORING",
                        "dcd_locked": False,
                        "peak_hz": round(metrics["peak_hz"], 1),
                        "rms_db": round(metrics["rms_db"], 1),
                        "tonality": round(metrics["tonality"], 3),
                        "snr_db": round(metrics["snr_db"], 1),
                        "tail_countdown_sec": None,
                        "signal_warning": sig_warn,
                        "standard": (
                            metrics["standard"]
                            if metrics["is_pilot_candidate"]
                            else "Live Audio Scope (Monitor Only)"
                        ),
                    }
                elif self.live_monitor_continuous:
                    required_hits = max(
                        3,
                        int(round((self.sustain_sec * self.sample_rate) / float(self.hop_samples))),
                    )
                    hop_sec = float(self.hop_samples) / float(self.sample_rate)
                    if not metrics["is_pilot_candidate"] and len(self._ring_r) >= self.fft_size:
                        metrics_r = PilotToneDetector.analyze_window(
                            list(self._ring_r)[-self.fft_size:],
                            sample_rate=self.sample_rate,
                            pilot_band_hz=self.pilot_band_hz,
                            min_rms_db=self.min_rms_db,
                            min_tonality=self.min_tonality,
                            min_snr_db=self.min_snr_db,
                            demuffle_eq=self.demuffle_eq,
                        )
                        if metrics_r["is_pilot_candidate"] and (
                            metrics["rms_db"] < -36.0 or metrics_r["rms_db"] > metrics["rms_db"] + 6.0
                        ):
                            metrics = metrics_r
                            vis_fields["waveform_pts"] = metrics.get("waveform_pts", vis_fields["waveform_pts"])
                            vis_fields["spectrum_bars"] = metrics.get("spectrum_bars", vis_fields["spectrum_bars"])
                            self._use_right_for_mono = True
                        elif self._pilot_hits == 0 and self._live_nbsc_session is None:
                            self._use_right_for_mono = False
                    elif metrics["is_pilot_candidate"] and self._pilot_hits == 0 and self._live_nbsc_session is None:
                        self._use_right_for_mono = False

                    if metrics["is_pilot_candidate"]:
                        freq = metrics["peak_hz"]
                        if self._pilot_hits == 0:
                            self._pilot_freq_ema = freq
                            self._pilot_hits = 1
                            self._pilot_misses = 0
                        elif abs(freq - self._pilot_freq_ema) <= max(65.0, 0.08 * self._pilot_freq_ema):
                            self._pilot_freq_ema = 0.7 * self._pilot_freq_ema + 0.3 * freq
                            self._pilot_hits += 1
                            self._pilot_misses = 0
                        else:
                            self._pilot_freq_ema = freq
                            self._pilot_hits = 1
                            self._pilot_misses = 0
                        self._pilot_standard = metrics["standard"]
                    elif self._pilot_hits > 0:
                        self._pilot_misses += 1
                        if self._pilot_misses > 2:
                            self._pilot_hits = 0
                            self._pilot_misses = 0
                            self._pilot_freq_ema = 0.0

                    sess = self._live_nbsc_session
                    sess_verified = bool(sess is not None and sess.verified)
                    sess_sync = bool(sess is not None and sess.has_sync_lock)
                    sess_done = bool(sess is not None and sess._done_evt.is_set())
                    if sess_done and self._live_nbsc_state == "REJECTED":
                        self._live_nbsc_session = None
                        sess = None

                    if self.lock_mode in ("soft", "force"):
                        if sess is None:
                            preroll_n = min(len(self._ring), int(0.45 * self.sample_rate))
                            ring_src = self._ring_r if (self._use_right_for_mono and len(self._ring_r) >= preroll_n) else self._ring
                            locked_preroll = array.array("h", list(ring_src)[-preroll_n:]) if preroll_n > 0 else array.array("h")
                            locked_hz_start = self._pilot_freq_ema if self._pilot_freq_ema > 0.0 else 1500.0
                            locked_init_mode = self.lock_mode
                            locked_bypass_pilot = True
                            just_locked = True
                            self._active_lock_mode = self.lock_mode
                            self._state = "CARRIER_LOCKED"
                            force_emit = True
                        elif sess.lock_mode != self.lock_mode and not sess_verified:
                            switch_sess_mode = self.lock_mode
                            switch_sess_target = sess
                            self._active_lock_mode = self.lock_mode
                        else:
                            self._active_lock_mode = sess.lock_mode
                            self._state = "CARRIER_LOCKED"
                    elif self.lock_mode == "hard":
                        if sess is None:
                            if self._pilot_hits >= required_hits:
                                preroll_n = min(
                                    len(self._ring),
                                    self._pilot_hits * self.hop_samples + int(0.35 * self.sample_rate),
                                )
                                ring_src = self._ring_r if (self._use_right_for_mono and len(self._ring_r) >= preroll_n) else self._ring
                                locked_preroll = array.array("h", list(ring_src)[-preroll_n:])
                                locked_hz_start = self._pilot_freq_ema
                                locked_init_mode = "hard"
                                locked_bypass_pilot = False
                                just_locked = True
                                self._silence_samples = 0
                                self._active_lock_mode = "hard"
                                self._state = "CARRIER_LOCKED"
                                force_emit = True
                            else:
                                self._active_lock_mode = "standby"
                                self._state = "LISTENING"
                        else:
                            if metrics["has_signal"] or sess_sync:
                                self._silence_samples = 0
                            else:
                                self._silence_samples += self.hop_samples
                            post_sil_samples = int(round(self.post_silence_sec * self.sample_rate))
                            if self._silence_samples >= post_sil_samples:
                                self._state = "LISTENING"
                                self._active_lock_mode = "standby"
                                self._reset_lock_state()
                                finish_live_mode = "abort"
                                force_emit = True
                            else:
                                self._active_lock_mode = sess.lock_mode
                    else:
                        # Auto Fallback: instant Hard on pilot + N2 -> Soft (soft_stepdown_sec) -> Force (force_stepdown_sec)
                        if sess is None:
                            if self._pilot_hits >= required_hits:
                                preroll_n = min(
                                    len(self._ring),
                                    self._pilot_hits * self.hop_samples + int(0.35 * self.sample_rate),
                                )
                                ring_src = self._ring_r if (self._use_right_for_mono and len(self._ring_r) >= preroll_n) else self._ring
                                locked_preroll = array.array("h", list(ring_src)[-preroll_n:])
                                locked_hz_start = self._pilot_freq_ema
                                locked_init_mode = "hard"
                                locked_bypass_pilot = False
                                just_locked = True
                                self._unrecovered_sec = 0.0
                                self._active_lock_mode = "hard"
                                self._state = "CARRIER_LOCKED"
                                force_emit = True
                            else:
                                self._unrecovered_sec += hop_sec
                                if self._unrecovered_sec >= self.soft_stepdown_sec:
                                    preroll_n = min(len(self._ring), int(0.45 * self.sample_rate))
                                    ring_src = self._ring_r if (self._use_right_for_mono and len(self._ring_r) >= preroll_n) else self._ring
                                    locked_preroll = array.array("h", list(ring_src)[-preroll_n:]) if preroll_n > 0 else array.array("h")
                                    locked_hz_start = self._pilot_freq_ema if self._pilot_freq_ema > 0.0 else 1500.0
                                    locked_init_mode = "soft"
                                    locked_bypass_pilot = True
                                    just_locked = True
                                    self._unrecovered_sec = 0.0
                                    self._active_lock_mode = "soft"
                                    self._state = "CARRIER_LOCKED"
                                    force_emit = True
                        else:
                            cur_m = sess.lock_mode
                            self._active_lock_mode = cur_m
                            if cur_m == "hard":
                                if sess_verified and sess_sync:
                                    self._unrecovered_sec = 0.0
                                else:
                                    self._unrecovered_sec += hop_sec
                                    if self._unrecovered_sec >= self.soft_stepdown_sec:
                                        switch_sess_mode = "soft"
                                        switch_sess_target = sess
                                        self._unrecovered_sec = 0.0
                                        self._active_lock_mode = "soft"
                                        force_emit = True
                            elif cur_m == "soft":
                                if sess_sync:
                                    self._unrecovered_sec = 0.0
                                else:
                                    self._unrecovered_sec += hop_sec
                                    if self._unrecovered_sec >= self.force_stepdown_sec:
                                        switch_sess_mode = "force"
                                        switch_sess_target = sess
                                        self._unrecovered_sec = 0.0
                                        self._active_lock_mode = "force"
                                        force_emit = True
                            else:
                                # Force Monitor stays alive until background N2 sniffer hot-snaps back to Hard or idle shutoff fires
                                self._unrecovered_sec = 0.0

                    # Idle/no-signal auto-shutoff across continuous modes (when > 0)
                    if not metrics["has_signal"] and not sess_sync:
                        self._idle_silence_sec += hop_sec
                        if self.idle_shutoff_sec > 0.0 and self._idle_silence_sec >= self.idle_shutoff_sec:
                            idle_shutoff_reason = f"Auto-shutoff after {int(round(self.idle_shutoff_sec))}s idle silence"
                    else:
                        self._idle_silence_sec = 0.0

                    if idle_shutoff_reason is None:
                        eff_lm = self._active_lock_mode
                        dcd_locked_flag = bool(
                            eff_lm == "hard" and sess_verified
                        ) or bool(eff_lm in ("soft", "force") and (sess_sync or sess is not None))
                        warn_txt = (
                            "2-ch capture degraded to 1-ch mono"
                            if self._mono_fallback_warn
                            else (
                                f"AUTO FALLBACK · FORCE MONITOR ({metrics['rms_db']:.1f} dBFS)"
                                if eff_lm == "force"
                                else (
                                    f"SOFT LOCK · SYNC-ONLY ({metrics['rms_db']:.1f} dBFS)"
                                    if eff_lm == "soft"
                                    else (
                                        f"HARD LOCK VERIFIED ({self._pilot_freq_ema:.0f} Hz)"
                                        if eff_lm == "hard" and sess_verified
                                        else (
                                            f"Detecting Pilot Tone ({metrics['peak_hz']:.0f} Hz)..."
                                            if metrics["is_pilot_candidate"]
                                            else ""
                                        )
                                    )
                                )
                            )
                        )
                        std_txt = {
                            "hard": self._pilot_standard or f"Hard Lock ({self._pilot_freq_ema or 1500.0:.0f} Hz)",
                            "soft": "Soft Lock (Sync-Only Fallback)",
                            "force": "Force Monitor (Raw Decode / Squelch Off)",
                        }.get(eff_lm, "Scanning 5s Rolling Buffer...")
                        emit_payload = {
                            **vis_fields,
                            "state": self._state,
                            "dcd_locked": dcd_locked_flag,
                            "peak_hz": round(metrics["peak_hz"], 1),
                            "rms_db": round(metrics["rms_db"], 1),
                            "tonality": round(metrics["tonality"], 3),
                            "snr_db": round(metrics["snr_db"], 1),
                            "tail_countdown_sec": None,
                            "signal_warning": warn_txt,
                            "standard": std_txt,
                        }

                elif self._state == "LISTENING":
                    required_hits = max(
                        3,
                        int(round((self.sustain_sec * self.sample_rate) / float(self.hop_samples))),
                    )
                    if not metrics["is_pilot_candidate"] and len(self._ring_r) >= self.fft_size:
                        metrics_r = PilotToneDetector.analyze_window(
                            list(self._ring_r)[-self.fft_size:],
                            sample_rate=self.sample_rate,
                            pilot_band_hz=self.pilot_band_hz,
                            min_rms_db=self.min_rms_db,
                            min_tonality=self.min_tonality,
                            min_snr_db=self.min_snr_db,
                            demuffle_eq=self.demuffle_eq,
                        )
                        if metrics_r["is_pilot_candidate"] and (
                            metrics["rms_db"] < -36.0 or metrics_r["rms_db"] > metrics["rms_db"] + 6.0
                        ):
                            metrics = metrics_r
                            vis_fields["waveform_pts"] = metrics.get("waveform_pts", vis_fields["waveform_pts"])
                            vis_fields["spectrum_bars"] = metrics.get("spectrum_bars", vis_fields["spectrum_bars"])
                            self._use_right_for_mono = True
                        elif self._pilot_hits == 0:
                            self._use_right_for_mono = False
                    elif metrics["is_pilot_candidate"] and self._pilot_hits == 0:
                        self._use_right_for_mono = False

                    if metrics["is_pilot_candidate"]:
                        freq = metrics["peak_hz"]
                        if self._pilot_hits == 0:
                            self._pilot_freq_ema = freq
                            self._pilot_hits = 1
                            self._pilot_misses = 0
                        elif abs(freq - self._pilot_freq_ema) <= max(65.0, 0.08 * self._pilot_freq_ema):
                            self._pilot_freq_ema = 0.7 * self._pilot_freq_ema + 0.3 * freq
                            self._pilot_hits += 1
                            self._pilot_misses = 0
                        else:
                            # Reset to new candidate frequency
                            self._pilot_freq_ema = freq
                            self._pilot_hits = 1
                            self._pilot_misses = 0
                        self._pilot_standard = metrics["standard"]

                        if self._pilot_hits >= required_hits:
                            # CARRIER LOCK: copy pre-roll cleanly from rolling 5s buffer so leader + sync header aren't lost
                            preroll_samples = min(
                                len(self._ring),
                                self._pilot_hits * self.hop_samples + int(0.35 * self.sample_rate),
                            )
                            ring_src = self._ring_r if (self._use_right_for_mono and len(self._ring_r) >= preroll_samples) else self._ring
                            ring_list = list(ring_src)
                            self._locked_pcm = array.array("h", ring_list[-preroll_samples:])
                            if (not self._use_right_for_mono) and (samples_r is not None or len(self._ring_r) > 0):
                                r_tail = list(self._ring_r)[-preroll_samples:]
                                if len(r_tail) < preroll_samples:
                                    r_tail = ([0] * (preroll_samples - len(r_tail))) + r_tail
                                self._locked_pcm_r = array.array("h", r_tail)
                            else:
                                self._locked_pcm_r = array.array("h")
                            self._state = "CARRIER_LOCKED"
                            self._silence_samples = 0
                            force_emit = True
                            just_locked = True
                            locked_preroll = array.array("h", self._locked_pcm)
                            locked_hz_start = self._pilot_freq_ema
                            emit_payload = {
                                **vis_fields,
                                "state": "CARRIER_LOCKED",
                                "dcd_locked": True,
                                "peak_hz": round(self._pilot_freq_ema, 1),
                                "rms_db": round(metrics["rms_db"], 1),
                                "tonality": round(metrics["tonality"], 3),
                                "snr_db": round(metrics["snr_db"], 1),
                                "tail_countdown_sec": None,
                                "signal_warning": f"SIGNAL DETECTED -- RECORDING DATA ({self._pilot_freq_ema:.0f} Hz)",
                                "standard": self._pilot_standard,
                                "last_event": (
                                    f"CARRIER LOCKED ({self._pilot_freq_ema:.0f} Hz | {self._pilot_standard}) "
                                    "-- streaming incoming tape signal..."
                                ),
                            }
                        else:
                            emit_payload = {
                                **vis_fields,
                                "state": "LISTENING",
                                "dcd_locked": False,
                                "peak_hz": round(metrics["peak_hz"], 1),
                                "rms_db": round(metrics["rms_db"], 1),
                                "tonality": round(metrics["tonality"], 3),
                                "snr_db": round(metrics["snr_db"], 1),
                                "tail_countdown_sec": None,
                                "signal_warning": f"Detecting Pilot Tone ({metrics['peak_hz']:.0f} Hz)...",
                                "standard": f"Pilot Candidate {metrics['peak_hz']:.0f} Hz ({self._pilot_hits}/{required_hits})",
                            }
                    else:
                        if self._pilot_hits > 0:
                            self._pilot_misses += 1
                            if self._pilot_misses > 2:
                                self._pilot_hits = 0
                                self._pilot_misses = 0
                                self._pilot_freq_ema = 0.0
                                self._use_right_for_mono = False
                        emit_payload = {
                            **vis_fields,
                            "state": "LISTENING",
                            "dcd_locked": False,
                            "peak_hz": round(metrics["peak_hz"], 1),
                            "rms_db": round(metrics["rms_db"], 1),
                            "tonality": round(metrics["tonality"], 3),
                            "snr_db": round(metrics["snr_db"], 1),
                            "tail_countdown_sec": None,
                            "signal_warning": "",
                            "standard": "Scanning 5s Rolling Buffer...",
                        }

                elif self._state == "CARRIER_LOCKED":
                    if metrics["has_signal"]:
                        self._silence_samples = 0
                    else:
                        self._silence_samples += self.hop_samples

                    max_cap_samples = int(round(self.max_capture_sec * self.sample_rate))
                    post_sil_samples = int(round(self.post_silence_sec * self.sample_rate))
                    min_cap_samples = int(round(self.min_capture_sec * self.sample_rate))

                    if (
                        self._silence_samples >= post_sil_samples
                        or len(self._locked_pcm) >= max_cap_samples
                    ):
                        locked_hz = self._pilot_freq_ema
                        if len(self._locked_pcm) >= min_cap_samples:
                            to_decode = (array.array("h", self._locked_pcm), locked_hz)
                            if len(self._locked_pcm_r) == len(self._locked_pcm) > 0:
                                self._recent_r_snapshots.append((len(self._locked_pcm), array.array("h", self._locked_pcm_r)))
                                self._r_snapshot_taken = True
                            self._state = "DECODING"
                            force_emit = True
                            finish_live_mode = "eof"
                        else:
                            self._state = "LISTENING"
                            force_emit = True
                            finish_live_mode = "abort"
                        self._reset_lock_state()
                    else:
                        tail_rem = None
                        if self._silence_samples > 0 and not metrics["has_signal"]:
                            tail_rem = round(
                                max(0.0, self.post_silence_sec - (self._silence_samples / float(self.sample_rate))),
                                2,
                            )
                        sig_warn = (
                            f"END SILENCE -- FINISHING IN {tail_rem:.1f}s"
                            if tail_rem is not None
                            else f"SIGNAL DETECTED -- RECORDING DATA ({self._pilot_freq_ema:.0f} Hz)"
                        )
                        emit_payload = {
                            **vis_fields,
                            "state": "CARRIER_LOCKED",
                            "dcd_locked": True,
                            "peak_hz": round(metrics["peak_hz"], 1),
                            "rms_db": round(metrics["rms_db"], 1),
                            "tonality": round(metrics["tonality"], 3),
                            "snr_db": round(metrics["snr_db"], 1),
                            "tail_countdown_sec": tail_rem,
                            "signal_warning": sig_warn,
                            "standard": self._pilot_standard or f"Locked ({self._pilot_freq_ema:.0f} Hz)",
                        }

        if idle_shutoff_reason is not None:
            self._emit_status(
                force=True,
                state="STOPPED",
                dcd_locked=False,
                signal_warning=idle_shutoff_reason,
                standard="Idle Auto-Shutoff",
                last_event=idle_shutoff_reason,
            )
            if self.live_video_callback is not None:
                try:
                    self.live_video_callback({"kind": "idle_timeout", "summary": idle_shutoff_reason})
                except Exception:
                    pass
            self.stop(flush_locked=False, wait_workers=False)
            return

        if just_locked:
            if locked_preroll is not None:
                self._start_live_nbsc_session(
                    locked_preroll,
                    locked_hz_start,
                    initial_lock_mode=locked_init_mode,
                    bypass_pilot_check=locked_bypass_pilot,
                )
            if self.enable_audio_cue and self.capture_mode != "manual_feed" and locked_init_mode == "hard":
                _play_gentle_cue("lock")
        else:
            if switch_sess_target is not None and switch_sess_mode is not None:
                switch_sess_target.set_lock_mode(switch_sess_mode)
            if feed_live_chunk is not None:
                self._feed_live_nbsc_pcm(feed_live_chunk)

        if finish_live_mode is not None:
            self._finish_live_nbsc_session(abort=(finish_live_mode == "abort"))

        if emit_payload is not None:
            self._emit_status(force=force_emit, **emit_payload)

        if to_decode is not None:
            cap_pcm, locked_hz = to_decode
            self._dispatch_decode_async(cap_pcm, locked_hz, resume_listening=True)

    def _finalize_and_decode(
        self,
        captured_pcm: array.array,
        pilot_hz: float,
        resume_listening: bool = True,
    ) -> Dict[str, Any]:
        """
        Stop any active loopback monitor, precisely snip the captured PCM stream to
        the active signal envelope, save WAV, and run the decoding pipeline off-thread.
        """
        if self._stop_event.is_set():
            return {"ok": False, "mode": "aborted", "summary": "Auto-decode aborted."}
        if not resume_listening:
            self._stop_loopback_proc()

        raw_n = len(captured_pcm)
        r_match: Optional[array.array] = None
        with self._lock:
            snaps = getattr(self, "_recent_r_snapshots", None)
            if snaps:
                for idx in range(len(snaps) - 1, -1, -1):
                    s_len, s_arr = snaps[idx]
                    if s_len == raw_n:
                        r_match = s_arr
                        del snaps[idx]
                        break

        snipped_pcm, snip_meta = PilotToneDetector.snip_signal_pcm(
            captured_pcm,
            sample_rate=self.sample_rate,
            min_rms_db=self.min_rms_db,
        )
        if self._stop_event.is_set():
            return {"ok": False, "mode": "aborted", "summary": "Auto-decode aborted."}
        r_snip: Optional[array.array] = None
        if r_match is not None and len(snipped_pcm) > 0:
            lead_idx = max(0, int(round(float(snip_meta.get("trimmed_lead_sec", 0.0)) * self.sample_rate)))
            r_slice = r_match[lead_idx : lead_idx + len(snipped_pcm)]
            r_snip = array.array("h", r_slice)
            if len(r_snip) < len(snipped_pcm):
                r_snip.extend([0] * (len(snipped_pcm) - len(r_snip)))

        self._emit_status(
            force=True,
            state="DECODING",
            dcd_locked=False,
            tail_countdown_sec=None,
            signal_warning="DECODING CAPTURED SIGNAL...",
            standard=f"Decoding Snipped Capture ({pilot_hz:.0f} Hz | {snip_meta['snipped_duration_sec']:.2f}s)...",
            last_event=(
                f"Snipped capture {snip_meta['raw_duration_sec']:.2f}s -> "
                f"{snip_meta['snipped_duration_sec']:.2f}s "
                f"(trimmed {snip_meta['trimmed_lead_sec']:.2f}s lead, {snip_meta['trimmed_trail_sec']:.2f}s trail). "
                "Running tape decoder..."
            ),
        )

        os.makedirs(self.output_dir, exist_ok=True)
        os.makedirs(self.converted_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        wav_path = os.path.join(self.output_dir, f"dcd_autolock_{ts}.wav")

        has_r_audio = (
            r_snip is not None
            and len(r_snip) == len(snipped_pcm)
            and len(r_snip) > 0
            and (max(r_snip) != 0 or min(r_snip) != 0)
        )
        if has_r_audio and r_snip is not None:
            inter_pcm = array.array("h", [0] * (len(snipped_pcm) * 2))
            inter_pcm[0::2] = snipped_pcm
            inter_pcm[1::2] = r_snip
            if sys.byteorder != "little":
                inter_pcm.byteswap()
            pcm_bytes = inter_pcm.tobytes()
            wav_ch = 2
        else:
            if sys.byteorder != "little":
                write_arr = array.array("h", snipped_pcm)
                write_arr.byteswap()
                pcm_bytes = write_arr.tobytes()
            else:
                pcm_bytes = snipped_pcm.tobytes()
            wav_ch = 1

        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(wav_ch)
            wf.setsampwidth(2)
            wf.setframerate(self.sample_rate)
            wf.writeframes(pcm_bytes)

        result = self._run_decode_pipeline(wav_path, pilot_hz, len(snipped_pcm) / float(self.sample_rate))
        result.update(snip_meta)
        trimmed_total = snip_meta["trimmed_lead_sec"] + snip_meta["trimmed_trail_sec"]
        if trimmed_total >= 0.04:
            result["summary"] = (
                f"{result.get('summary', '')} "
                f"[Snipped {snip_meta['raw_duration_sec']:.2f}s -> {snip_meta['snipped_duration_sec']:.2f}s]"
            ).strip()
        with self._lock:
            self._decode_count += 1
            if not self._stop_event.is_set() and resume_listening and self._running:
                self._state = "MONITORING" if self.monitor_only else "LISTENING"
            else:
                self._state = "STOPPED"

        self._emit_status(
            force=True,
            state=self._state,
            dcd_locked=False,
            tail_countdown_sec=None,
            signal_warning="",
            standard="Scanning 5s Rolling Buffer..." if self._state == "LISTENING" else "Stopped",
            last_event=result.get("summary", "Auto-decode cycle completed."),
        )
        if result.get("ok") and self.enable_audio_cue and self.capture_mode != "manual_feed":
            _play_gentle_cue("done")
        if self.decode_callback is not None:
            try:
                self.decode_callback(result)
            except Exception:
                pass
        return result

    def _run_decode_pipeline(
        self,
        wav_path: str,
        pilot_hz: float,
        duration_sec: float,
    ) -> Dict[str, Any]:
        """Execute automated demodulation (TapeArchive -> BlockTextCodec -> Sandbox fallback)."""
        result: Dict[str, Any] = {
            "ok": False,
            "mode": "none",
            "wav_path": wav_path,
            "pilot_hz": round(pilot_hz, 2),
            "duration_sec": round(duration_sec, 2),
            "restored_files": [],
            "decoded_text": "",
            "matched_profile": self.profile_name,
            "summary": "",
        }

        def _aborted() -> bool:
            return bool(self._stop_event.is_set() or (not os.path.isfile(wav_path)))

        def _abort_res() -> Dict[str, Any]:
            result["ok"] = False
            result["mode"] = "aborted"
            result["summary"] = "Auto-decode aborted."
            return result

        try:
            if _aborted():
                return _abort_res()
            with open(wav_path, "rb") as f:
                wav_bytes = f.read()

            def _try_decode_nbsc():
                """Attempt NBSC analog video decode; return populated result dict or None."""
                if _aborted():
                    return None
                try:
                    vc_mod = importlib.import_module("Reely_Core.core.video_crush")
                    NBSCVideoCodec = getattr(vc_mod, "NBSCVideoCodec", None)
                    if NBSCVideoCodec is not None and NBSCVideoCodec.is_nbsc_wav(wav_path):
                        batch_dir = os.path.join(
                            self.converted_dir,
                            f"dcd_{os.path.splitext(os.path.basename(wav_path))[0]}",
                        )
                        os.makedirs(batch_dir, exist_ok=True)
                        out_mp4 = os.path.join(batch_dir, "decoded_nbsc_video.mp4")
                        comp = self._resolve_calibration_compensation()
                        nbsc_meta = NBSCVideoCodec.decode_nbsc_wav_to_mp4(
                            wav_path, out_mp4, compensation=comp
                        )
                        if nbsc_meta.get("ok") and os.path.isfile(out_mp4):
                            res = dict(result)
                            res["ok"] = True
                            res["mode"] = "nbsc_video"
                            res["matched_profile"] = nbsc_meta.get("preset", "r10_standard")
                            res["restored_files"] = [
                                {"path": out_mp4, "size": os.path.getsize(out_mp4)}
                            ]
                            res["meta"] = nbsc_meta
                            res["summary"] = (
                                f"[AUTO-DECODED NBSC VIDEO ({nbsc_meta.get('width')}x{nbsc_meta.get('height')}) | {pilot_hz:.0f} Hz] "
                                f"Recovered {nbsc_meta.get('frames_decoded', 0)} frame(s) -> {out_mp4}"
                            )
                            return res
                except Exception:
                    pass
                return None

            if self.nbsc_only:
                nbsc_res = _try_decode_nbsc()
                if _aborted():
                    return _abort_res()
                if nbsc_res is not None:
                    return nbsc_res
                result["summary"] = (
                    f"[CD-DA DCD] Saved '{os.path.basename(wav_path)}' (no valid NBSC+ frames decoded)."
                )
                return result

            import importlib
            modem_mod = importlib.import_module("Reely_Core.Data_Archival.modem")
            TapeModem = getattr(modem_mod, "TapeModem")
            TapeArchive = getattr(modem_mod, "TapeArchive")
            BlockTextCodec = getattr(modem_mod, "BlockTextCodec")

            nbsc_checked = False
            # Fast-path: 1500 Hz NBSC pilot tone skips slow 6-sweep KCS probing
            if 1360.0 <= pilot_hz <= 1640.0:
                nbsc_checked = True
                nbsc_res = _try_decode_nbsc()
                if _aborted():
                    return _abort_res()
                if nbsc_res is not None:
                    return nbsc_res

            profiles_to_try = [self.profile_name] + [
                p for p in ("standard", "vintage", "turbo") if p != self.profile_name
            ]
            # 1. Try binary TapeModem + TapeArchive across profiles
            for prof in profiles_to_try:
                if _aborted():
                    return _abort_res()
                try:
                    tm = TapeModem(profile_name=prof)
                    tracks = tm.decode_from_wav_bytes(wav_bytes)
                    if not tracks:
                        continue
                    batch_dir = os.path.join(
                        self.converted_dir,
                        f"dcd_{os.path.splitext(os.path.basename(wav_path))[0]}",
                    )
                    os.makedirs(batch_dir, exist_ok=True)
                    restored: List[Dict[str, Any]] = []
                    for arc in tracks:
                        restored.extend(TapeArchive.unpack(arc, output_dir=batch_dir))
                    if restored:
                        result["ok"] = True
                        result["mode"] = "archive"
                        result["matched_profile"] = prof
                        result["restored_files"] = restored
                        if (
                            len(restored) == 1
                            and restored[0]["path"].lower().endswith((".txt", ".md"))
                            and restored[0].get("size", 0) <= 8192
                        ):
                            try:
                                with open(restored[0]["path"], "r", encoding="utf-8", errors="replace") as tf:
                                    result["decoded_text"] = tf.read()
                            except OSError:
                                pass
                        names = ", ".join(os.path.basename(x["path"]) for x in restored)
                        result["summary"] = (
                            f"[AUTO-DECODED ARCHIVE ({prof}) | {pilot_hz:.0f} Hz] "
                            f"Restored {len(restored)} file(s): {names} -> {batch_dir}"
                        )
                        return result
                except Exception:
                    continue

            # 2. Try BlockTextCodec (offline FSK plain-text storage)
            for prof in profiles_to_try:
                if _aborted():
                    return _abort_res()
                try:
                    decoded_text, meta = BlockTextCodec.decode_wav_to_text(wav_bytes, profile_name=prof)
                    if meta.get("blocks_recovered", 0) > 0 and decoded_text:
                        result["ok"] = True
                        result["mode"] = "text"
                        result["matched_profile"] = prof
                        result["decoded_text"] = decoded_text
                        result["meta"] = meta
                        result["summary"] = (
                            f"[AUTO-DECODED TEXT ({prof}) | {pilot_hz:.0f} Hz] "
                            f"Recovered {meta.get('blocks_recovered')} block(s), "
                            f"SHA-256={meta.get('verified')}"
                        )
                        return result
                except Exception:
                    continue

            if _aborted():
                return _abort_res()

            # 3. Try NBSC (NTSC By Sound) Analog Video Codec (1500 Hz pilot, 30 Hz - 12 kHz)
            if not nbsc_checked:
                nbsc_res = _try_decode_nbsc()
                if _aborted():
                    return _abort_res()
                if nbsc_res is not None:
                    return nbsc_res

            if _aborted():
                return _abort_res()

            # 4. Try Retro Computer Cassette Codec (ZX Spectrum, C64 Datasette, KCS MSX/BBC)
            try:
                sand_mod = importlib.import_module("Reely_Core.Retro_Emu.sid_emulator")
                RetroCassetteCodec = getattr(sand_mod, "RetroCassetteCodec", None)
                if RetroCassetteCodec is not None:
                    batch_dir = os.path.join(
                        self.converted_dir,
                        f"dcd_{os.path.splitext(os.path.basename(wav_path))[0]}",
                    )
                    os.makedirs(batch_dir, exist_ok=True)
                    retro_res = RetroCassetteCodec.decode_wav_to_retro(
                        wav_path,
                        batch_dir,
                        pilot_hz_hint=pilot_hz,
                    )
                    if retro_res and retro_res.get("ok"):
                        out_files = retro_res.get("restored_files", [])
                        result["ok"] = True
                        result["mode"] = "retro_cassette"
                        result["matched_profile"] = retro_res.get("platform", "retro")
                        result["restored_files"] = out_files
                        result["meta"] = retro_res
                        names = ", ".join(os.path.basename(x["path"]) for x in out_files) or "retro_stream"
                        play_note = ""
                        if self.auto_play_retro and out_files:
                            RetroGameManager = getattr(sand_mod, "RetroGameManager", None)
                            if RetroGameManager is not None:
                                ok_p, _msg_p, _ = RetroGameManager.emulate_retro_file(
                                    out_files[0]["path"],
                                    play_audio=(self.capture_mode != "manual_feed"),
                                    export_dir=batch_dir,
                                )
                                if ok_p:
                                    play_note = " + Retro Playback Triggered"
                        result["summary"] = (
                            f"[AUTO-DECODED RETRO CASSETTE ({retro_res.get('platform_label', 'Retro')}) | {pilot_hz:.0f} Hz] "
                            f"Recovered {names} ({retro_res.get('blocks_recovered', 0)} block(s)){play_note} -> {batch_dir}"
                        )
                        return result
            except Exception:
                pass

            if _aborted():
                return _abort_res()

            # 5. Fallback: MysteryCassetteSandbox inspection report
            try:
                sand_mod = importlib.import_module("Reely_Core.Retro_Emu.sid_emulator")
                MysteryCassetteSandbox = getattr(sand_mod, "MysteryCassetteSandbox")
                insp = MysteryCassetteSandbox.inspect_wav(wav_path, profile_key=self.profile_name)
                result["mode"] = "sandbox_inspected"
                result["inspection"] = insp
                result["summary"] = (
                    f"[AUTO-CAPTURED ({pilot_hz:.0f} Hz, {duration_sec:.1f}s)] "
                    f"Saved '{os.path.basename(wav_path)}' (unrecognized format; sandbox report generated)."
                )
            except Exception:
                result["summary"] = (
                    f"[AUTO-CAPTURED ({pilot_hz:.0f} Hz, {duration_sec:.1f}s)] "
                    f"Saved '{os.path.basename(wav_path)}' (no valid archive/text blocks decoded)."
                )
        except Exception as exc:
            result["summary"] = f"[!] Auto-Decode error: {exc}"
        return result
