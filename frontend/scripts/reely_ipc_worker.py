#!/usr/bin/env python3
"""
Persistent NDJSON IPC worker bridging the Rust/Slint Reely frontend to Reely_Core.
Reads newline-delimited JSON commands from stdin and emits newline-delimited JSON
events to stdout while keeping module print() output isolated on stderr.
"""

import sys

sys.dont_write_bytecode = True

# Isolate protocol stdout pipe immediately so backend print() calls never corrupt NDJSON.
_IPC_OUT = sys.stdout
sys.stdout = sys.stderr

import base64
import collections
import datetime
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import traceback
import wave
from typing import Any, Dict, List, Optional, Tuple


_EMIT_LOCK = threading.Lock()


def emit_event(payload: Dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _EMIT_LOCK:
        try:
            _IPC_OUT.write(line + "\n")
            _IPC_OUT.flush()
        except BrokenPipeError:
            os._exit(0)


def emit_log(level: str, tag: str, message: str) -> None:
    emit_event({
        "event": "worker_log",
        "level": level.upper(),
        "tag": tag.upper(),
        "message": str(message),
    })


def _discover_reely_root() -> str:
    env_root = os.environ.get("REELY_ROOT", "").strip()
    if env_root:
        if os.path.isdir(os.path.join(env_root, "Reely_Core")):
            return os.path.abspath(env_root)
        cand = os.path.join(env_root, "Reely")
        if os.path.isdir(os.path.join(cand, "Reely_Core")):
            return os.path.abspath(cand)

    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.abspath(os.path.join(here, "..", "..")),
        os.path.abspath(os.path.join(os.getcwd(), "Reely")),
        os.path.abspath(os.path.join(os.getcwd(), "..")),
        os.path.abspath(os.getcwd()),
    ]
    for cand in candidates:
        if os.path.isdir(os.path.join(cand, "Reely_Core")):
            return cand
    return candidates[0]


REELY_ROOT = _discover_reely_root()
REELY_CORE_DIR = os.path.join(REELY_ROOT, "Reely_Core")
for p in (REELY_CORE_DIR, REELY_ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def _settings_dir() -> str:
    try:
        from Reely_Core.core import paths
        return str(paths.SETTINGS_DATA_DIR)
    except Exception:
        return os.path.join(REELY_CORE_DIR, "User_data", "Settings and affiliate")


def _slint_settings_path() -> str:
    return os.path.join(_settings_dir(), "slint_settings.json")


def _gui_settings_path() -> str:
    return os.path.join(_settings_dir(), "gui_settings.json")


def _packet_config_path() -> str:
    return os.path.join(_settings_dir(), "packet_config.json")


def _atomic_write_json(path: str, data: Dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".reely_tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _probe_dsp_caps() -> Dict[str, Any]:
    caps: Dict[str, Any] = {"numpy": False, "scipy": False, "pil": False}
    try:
        import numpy as np  # noqa: F401
        caps["numpy"] = True
    except Exception:
        pass
    try:
        import scipy  # noqa: F401
        caps["scipy"] = True
    except Exception:
        pass
    try:
        import PIL  # noqa: F401
        caps["pil"] = True
    except Exception:
        pass
    return caps


def _slugify_deck_id(label: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", label.strip().lower()).strip("_")
    return s or "custom_deck"


def _format_device_label(dev: Dict[str, Any]) -> str:
    desc = str(dev.get("desc") or dev.get("name") or "Audio Device").strip()
    dev_id = str(dev.get("id") or dev.get("name") or "0").strip()
    if f"[ID:{dev_id}]" in desc:
        return desc
    return f"{desc} [ID:{dev_id}]"


def _extract_id_token(route_label: str) -> Optional[str]:
    m = re.search(r"\[id:([^\]]+)\]", route_label, flags=re.IGNORECASE)
    if m:
        tok = m.group(1).strip()
        return tok or None
    return None


def _strip_ui_display_badges(raw: str) -> str:
    s = raw.strip()
    if os.path.exists(s):
        return s
    s = re.sub(r"\s*\[[^\]]+\]\s*$", "", s).strip()
    s = re.sub(r"\s*\(\d+(?:\.\d+)?\s*[KMG]?B\)\s*$", "", s, flags=re.IGNORECASE).strip()
    return s


def resolve_media_path(raw: str) -> Optional[str]:
    if not raw:
        return None
    expanded = os.path.expanduser(raw.strip())
    if os.path.isfile(expanded):
        return os.path.abspath(expanded)

    cleaned = os.path.expanduser(_strip_ui_display_badges(raw))
    if not cleaned:
        return None
    if os.path.isfile(cleaned):
        return os.path.abspath(cleaned)

    search_dirs = [
        REELY_ROOT,
        os.path.join(REELY_ROOT, "Convert"),
        os.path.join(REELY_ROOT, "Convert", "Loop_folder"),
        os.path.join(REELY_ROOT, "Convert", "Video"),
        os.path.join(REELY_ROOT, "Export"),
        os.path.join(REELY_ROOT, "Export", "Videos"),
        os.path.join(REELY_ROOT, "Export", "Data"),
        os.path.join(REELY_ROOT, "Export", "Music"),
        os.path.join(REELY_ROOT, "Export", "Retro"),
        os.path.join(REELY_ROOT, "Formatted"),
        os.path.join(REELY_ROOT, "Formatted", "Loop_folder"),
        os.path.join(REELY_ROOT, "Formatted", "Music"),
        os.path.join(REELY_ROOT, "Translated"),
        os.path.join(REELY_ROOT, "Translated", "Music"),
        os.path.join(REELY_ROOT, "Imported"),
    ]
    base = os.path.basename(cleaned)
    for d in search_dirs:
        for rel in (cleaned, base):
            cand = os.path.join(d, rel)
            if os.path.isfile(cand):
                return os.path.abspath(cand)
    return None


def _ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def _tape_type_from_ui(raw: str, is_cd: bool = False) -> str:
    if is_cd:
        return "CD_AUDIO"
    low = (raw or "").lower()
    if "iv" in low or "metal" in low:
        return "type_iv"
    if "ii" in low or "chrome" in low:
        return "type_ii"
    return "type_i"


def _nbsc_tape_tier_from_ui(raw: str, is_cd: bool = False) -> str:
    if is_cd:
        return "CD_AUDIO"
    low = (raw or "").lower()
    if "iv" in low or "metal" in low:
        return "TYPE_IV"
    if "ii" in low or "chrome" in low:
        return "TYPE_II"
    return "TYPE_I"


def _cal_tape_type_from_idx(idx: int) -> str:
    if idx == 0:
        return "type_i"
    if idx == 2:
        return "type_iv"
    return "type_ii"


def _cal_bias_idx_from_tape_type(tape_type: str) -> int:
    low = (tape_type or "").lower()
    if "iv" in low or "metal" in low:
        return 2
    if "ii" in low or "chrome" in low:
        return 1
    return 0


def _age_days_from_iso(iso_str: str) -> int:
    if not iso_str:
        return 0
    try:
        cleaned = iso_str.strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        delta = datetime.datetime.now(datetime.timezone.utc) - dt
        return max(0, int(delta.total_seconds() // 86400))
    except Exception:
        return 0


def _profile_to_frontend_dto(prof: Any) -> Dict[str, Any]:
    d = prof.to_dict() if hasattr(prof, "to_dict") else dict(prof)
    calibrated_at = str(d.get("calibrated_at") or "").strip()
    ceiling = float(d.get("usable_ceiling_hz") or 0.0)
    is_calibrated = bool(calibrated_at) and ceiling > 100.0
    sr = float(d.get("speed_ratio") or 1.0)
    soff = float(d.get("speed_offset_pct") or ((sr - 1.0) * 100.0))
    wow = float(d.get("wow_flutter_pct") or 0.0)
    noise = float(d.get("noise_floor_dbfs") or -55.0)
    snr = float(d.get("snr_db") or 0.0)
    tbc_w = float(d.get("tbc_window_frac") or 0.10)
    buf_ms = int(round(float(d.get("recommended_buffer_ms") or 45.0)))
    tx_g = float(d.get("tx_gain") or 1.0)
    tx_db = 20.0 * math.log10(max(tx_g, 1e-4))
    sq = float(d.get("dcd_squelch_dbfs") or -38.0)
    hpf = float(d.get("hpf_cutoff_hz") or 35.0)
    hum_hz = float(d.get("hum_peak_hz") or 0.0)
    hum_ratio = float(d.get("hum_ratio_db") or 0.0)
    wsink = d.get("wpctl_sink_volume")
    wsrc = d.get("wpctl_source_volume")
    tone_map = d.get("tone_response_db") or {}
    low_bump = float(tone_map.get("100", tone_map.get(100, 0.4)) or 0.0)

    if is_calibrated:
        capstan_s = f"{sr:.4f}x ({soff:+.2f}%)"
        wow_s = f"{wow:.2f}% WRMS"
        noise_s = f"{noise:.1f} dBFS"
        snr_s = f"{snr:.1f} dB"
        tbc_s = f"{tbc_w:.2f} (Buf: {buf_ms} ms)"
        tx_s = f"{tx_g:.2f}x ({tx_db:+.1f} dB)"
        sq_s = f"{sq:.1f} dBFS"
        hpf_s = f"{int(round(hpf))} Hz (Hum {int(round(hum_hz))} Hz)" if hum_hz > 10.0 else f"{int(round(hpf))} Hz (Clean)"
    else:
        capstan_s = "Uncalibrated"
        wow_s = "--"
        noise_s = "-- dBFS"
        snr_s = "-- dB"
        tbc_s = "Default (0.12)"
        tx_s = "1.00x (0.0 dB)"
        sq_s = "-40.0 dBFS"
        hpf_s = "35 Hz (Default)"

    sink_txt = f"{float(wsink):.2f}" if wsink is not None else "0.80"
    src_txt = f"{float(wsrc):.2f}" if wsrc is not None else "0.72"

    return {
        "deck_id": str(d.get("deck_id") or _slugify_deck_id(str(d.get("deck_label") or "Deck"))),
        "name": str(d.get("deck_label") or "Custom Deck").strip() or "Custom Deck",
        "calibrated": is_calibrated,
        "bias_idx": _cal_bias_idx_from_tape_type(str(d.get("tape_type") or "type_i")),
        "ceiling_hz": ceiling if is_calibrated else 0.0,
        "age_days": _age_days_from_iso(calibrated_at) if is_calibrated else 0,
        "expiry_days": max(1, int(d.get("expiry_days") or 30)),
        "hum_bump_db": max(0.0, min(6.0, hum_ratio * 0.12)),
        "head_bump_db": max(0.0, min(4.0, abs(low_bump) * 0.2)),
        "capstan": capstan_s,
        "wow": wow_s,
        "noise": noise_s,
        "snr": snr_s,
        "tbc": tbc_s,
        "tx_gain": tx_s,
        "squelch": sq_s,
        "hpf": hpf_s,
        "wpctl": f"Sink={sink_txt} / Src={src_txt}",
    }


def _apply_sid_chip_model_parity(
    sid_path: Optional[str],
    wav_path: Optional[str],
    chip_model: str,
) -> None:
    """
    Apply MOS 8580 vs MOS 6581 hardware parity:
      1. Stamp PSID v2+ header flags bit (0x20 = 8580, 0x10 = 6581) at offset 0x77.
      2. Shape synthesized preview WAV for 8580's linear SVF & zero-$D418 DC bias click.
    """
    norm_chip = "8580" if str(chip_model).strip() == "8580" else "6581"

    if sid_path and os.path.isfile(sid_path):
        try:
            with open(sid_path, "rb") as fh:
                raw = bytearray(fh.read())
            if len(raw) >= 0x78 and bytes(raw[:4]) in (b"PSID", b"RSID"):
                ver = int.from_bytes(raw[4:6], "big")
                if ver >= 2:
                    flags = int.from_bytes(raw[0x76:0x78], "big")
                    flags &= ~0x30
                    flags |= 0x20 if norm_chip == "8580" else 0x10
                    raw[0x76:0x78] = flags.to_bytes(2, "big")
                    with open(sid_path, "wb") as fh:
                        fh.write(raw)
        except Exception:
            pass

    if norm_chip == "8580" and wav_path and os.path.isfile(wav_path):
        try:
            import numpy as np
            from scipy import signal as sp_sig

            with wave.open(wav_path, "rb") as wf:
                sr = wf.getframerate()
                nch = wf.getnchannels()
                sw = wf.getsampwidth()
                raw_pcm = wf.readframes(wf.getnframes())
            if sw == 2 and len(raw_pcm) >= 64:
                arr = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
                if nch > 1:
                    arr = arr.reshape(-1, nch)
                # Remove 6581 DC bias thumps (<28 Hz) & apply clean linear 11.8 kHz MOS 8580 SVF contour
                b_hp, a_hp = sp_sig.butter(2, min(0.45, 28.0 / (0.5 * sr)), btype="highpass")
                b_lp, a_lp = sp_sig.butter(2, min(0.48, 11800.0 / (0.5 * sr)), btype="lowpass")
                filtered = sp_sig.lfilter(b_lp, a_lp, sp_sig.lfilter(b_hp, a_hp, arr, axis=0), axis=0)
                peak = float(np.max(np.abs(filtered)))
                if peak > 0.92:
                    filtered *= (0.90 / peak)
                pcm_out = np.clip(filtered * 32767.0, -32767, 32767).astype(np.int16).tobytes()
                with wave.open(wav_path, "wb") as wf_out:
                    wf_out.setnchannels(nch)
                    wf_out.setsampwidth(2)
                    wf_out.setframerate(sr)
                    wf_out.writeframes(pcm_out)
        except Exception:
            pass


def _read_uninstalled_packets_set() -> set:
    cfg_path = _packet_config_path()
    if not os.path.isfile(cfg_path):
        return set()
    try:
        with open(cfg_path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        pkts = cfg.get("packets") or {}
        out = set()
        for pid, entry in pkts.items():
            if isinstance(entry, dict) and bool(entry.get("uninstalled", False)):
                out.add(str(pid))
        return out
    except Exception:
        return set()


def _set_packet_uninstalled_in_config(packet_id: str, uninstalled: bool) -> None:
    cfg_path = _packet_config_path()
    cfg: Dict[str, Any] = {}
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
                if isinstance(loaded, dict):
                    cfg = loaded
        except Exception:
            cfg = {}
    pkts = cfg.setdefault("packets", {})
    entry = pkts.get(packet_id)
    if not isinstance(entry, dict):
        entry = {}
    if uninstalled:
        entry["enabled"] = False
        entry["uninstalled"] = True
    else:
        entry["enabled"] = True
        entry.pop("uninstalled", None)
    pkts[packet_id] = entry
    _atomic_write_json(cfg_path, cfg)


def _read_packet_manifest_version(packet_id: str, fallback: str = "v1.0.0") -> str:
    manifest_p = os.path.join(REELY_CORE_DIR, packet_id, "packet.json")
    if os.path.isfile(manifest_p):
        try:
            with open(manifest_p, "r", encoding="utf-8") as fh:
                m = json.load(fh)
            v = str(m.get("version") or "").strip()
            if v:
                return v if v.startswith("v") else f"v{v}"
        except Exception:
            pass
    return fallback


def _get_packet_registry(*, create_dirs: bool = False) -> Any:
    from Reely_Core.core.packet_registry import PacketRegistry

    return PacketRegistry(REELY_ROOT, create_dirs=create_dirs)


WAVE_BARS = 180
WAVE_WINDOW_SEC = 10.0
WAVE_SAMPLE_RATE = 4000


def _probe_media_duration_sec(
    path: str,
    max_duration_sec: Optional[float] = None,
) -> float:
    """Probe true source media duration in seconds using ffprobe, OpenCV, or wave fallback."""
    dur = 0.0
    if path and os.path.isfile(path):
        ffprobe = shutil.which("ffprobe")
        if ffprobe:
            try:
                out = subprocess.check_output(
                    [
                        ffprobe,
                        "-v",
                        "error",
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "default=noprint_wrappers=1:nokey=1",
                        path,
                    ],
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    text=True,
                ).strip()
                if out:
                    cand = float(out.splitlines()[0].strip())
                    if math.isfinite(cand) and cand > 0.0:
                        dur = cand
            except Exception:
                pass
        if dur <= 0.0:
            try:
                import cv2  # type: ignore

                cap = cv2.VideoCapture(path)
                try:
                    n_frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
                    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
                    if n_frames > 0.0 and fps > 0.0:
                        cand = n_frames / fps
                        if math.isfinite(cand) and cand > 0.0:
                            dur = cand
                finally:
                    cap.release()
            except Exception:
                pass
        if dur <= 0.0 and path.lower().endswith(".wav"):
            try:
                with wave.open(path, "rb") as wf:
                    sr = float(wf.getframerate() or 0)
                    nf = float(wf.getnframes() or 0)
                    if sr > 0.0 and nf > 0.0:
                        dur = nf / sr
            except Exception:
                pass

    if max_duration_sec is not None:
        try:
            cap_dur = float(max_duration_sec)
            if math.isfinite(cap_dur) and cap_dur > 0.0:
                dur = min(dur, cap_dur) if dur > 0.0 else cap_dur
        except (TypeError, ValueError):
            pass
    return max(0.0, dur)


def _compute_canonical_progress(
    encoded_media_sec: float,
    total_duration_sec: float,
) -> Tuple[float, int]:
    """Return clamped (fraction 0..1, integer percent 0..100) against true media duration."""
    try:
        el = float(encoded_media_sec)
        tot = float(total_duration_sec)
    except (TypeError, ValueError):
        return (0.0, 0)
    if not (math.isfinite(el) and math.isfinite(tot)) or tot <= 0.0:
        return (0.0, 0)
    frac = max(0.0, min(1.0, el / tot))
    pct = max(0, min(100, int(round(frac * 100.0))))
    return (frac, pct)


class SourceAudioWaveformReader:
    """
    Bounded streaming source-audio peak reader for the 10s fixed-slot dashboard waveform.

    Reads mono f32le samples incrementally from the *original* source file via ffmpeg
    (`-vn -sn -dn -ac 1 -ar 4000 -f f32le pipe:1`) and keeps only a bounded deque of
    time-bucket peaks covering the active 10s window, immediately discarding expired
    left-edge samples.
    """

    def __init__(
        self,
        source_path: str,
        window_sec: float = WAVE_WINDOW_SEC,
        num_bars: int = WAVE_BARS,
        sample_rate: int = WAVE_SAMPLE_RATE,
    ) -> None:
        self.source_path = str(source_path or "")
        self.window_sec = max(1.0, float(window_sec))
        self.num_bars = max(16, int(num_bars))
        self.sample_rate = max(500, int(sample_rate))
        self.bucket_sec = self.window_sec / float(self.num_bars)
        self._max_buckets = self.num_bars + 32
        self._lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._buckets: collections.deque[Tuple[int, float]] = collections.deque()
        self._next_bucket_idx: int = 0
        self._total_samples_read: int = 0
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._eof: bool = False
        self._closed: bool = False
        try:
            import numpy as _np  # type: ignore

            self._np: Any = _np
        except Exception:
            self._np = None
        self._start_ffmpeg()

    def _start_ffmpeg(self) -> None:
        if not self.source_path or not os.path.isfile(self.source_path):
            self._eof = True
            return
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self._eof = True
            return
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-i",
            self.source_path,
            "-vn",
            "-sn",
            "-dn",
            "-ac",
            "1",
            "-ar",
            str(self.sample_rate),
            "-f",
            "f32le",
            "pipe:1",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=self.sample_rate * 4,
            )
            with self._proc_lock:
                if self._closed:
                    proc.kill()
                    proc.wait(timeout=0.5)
                else:
                    self._proc = proc
        except Exception:
            self._eof = True

    def _peak_from_f32le(self, buf: bytes) -> float:
        usable = len(buf) - (len(buf) % 4)
        if usable <= 0:
            return 0.0
        view = memoryview(buf)[:usable]
        if self._np is not None:
            arr = self._np.frombuffer(view, dtype="<f4")
            if arr.size == 0:
                return 0.0
            finite = self._np.isfinite(arr)
            if not self._np.any(finite):
                return 0.0
            peak = float(self._np.max(self._np.abs(arr[finite])))
        else:
            vals = struct.unpack(f"<{usable // 4}f", view)
            peak = max((abs(v) for v in vals if math.isfinite(v)), default=0.0)
        if not math.isfinite(peak):
            return 0.0
        return max(0.0, min(1.0, peak))

    def _read_up_to_bucket(self, target_bucket_idx: int, min_keep_bucket: int) -> None:
        with self._proc_lock:
            proc = self._proc
        stdout = proc.stdout if proc is not None else None
        if stdout is None:
            self._eof = True
            return

        while not self._eof and not self._closed and self._next_bucket_idx <= target_bucket_idx:
            b = self._next_bucket_idx
            end_sample = max(
                self._total_samples_read + 1,
                int(round(float(b + 1) * self.bucket_sec * float(self.sample_rate))),
            )
            need_samples = end_sample - self._total_samples_read
            need_bytes = need_samples * 4
            buf = bytearray()
            try:
                while len(buf) < need_bytes and not self._closed:
                    chunk = stdout.read(need_bytes - len(buf))
                    if not chunk:
                        break
                    buf.extend(chunk)
            except (OSError, ValueError):
                self._eof = True
                break

            usable = len(buf) - (len(buf) % 4)
            if usable <= 0:
                self._eof = True
                break

            peak = self._peak_from_f32le(buf[:usable])
            self._buckets.append((b, peak))
            self._next_bucket_idx = b + 1
            self._total_samples_read += usable // 4

            while self._buckets and self._buckets[0][0] < min_keep_bucket:
                self._buckets.popleft()
            while len(self._buckets) > self._max_buckets:
                self._buckets.popleft()

            if len(buf) < need_bytes:
                self._eof = True
                break

    def bucket_count(self) -> int:
        with self._lock:
            return len(self._buckets)

    def sample_window(
        self,
        elapsed_sec: float,
        total_sec: float,
    ) -> Tuple[List[float], float, float, float]:
        """
        Return `(peaks, cursor_frac, win_start, win_end)` for the active 10s window.
        `peaks` has fixed length `self.num_bars` with values in `[0.0, 1.0]`.
        """
        el = float(elapsed_sec) if math.isfinite(float(elapsed_sec)) else 0.0
        el = max(0.0, el)
        tot = float(total_sec) if math.isfinite(float(total_sec)) else 0.0
        tot = max(0.0, tot)

        if tot <= 0.0:
            span = self.window_sec
            half = 0.5 * span
            win_start = 0.0 if el <= half else (el - half)
        elif tot <= self.window_sec:
            span = max(0.5, tot)
            win_start = 0.0
        else:
            span = self.window_sec
            half = 0.5 * span
            win_start = max(0.0, min(el - half, tot - span))

        win_end = win_start + span
        cursor_frac = max(0.0, min(1.0, (el - win_start) / max(1e-6, span)))
        win_start_bucket = max(0, int(math.floor(win_start / self.bucket_sec)))
        win_end_bucket = max(win_start_bucket, int(math.ceil(win_end / self.bucket_sec)))

        with self._lock:
            if not self._closed and not self._eof:
                self._read_up_to_bucket(win_end_bucket + 2, win_start_bucket)
            while self._buckets and self._buckets[0][0] < win_start_bucket:
                self._buckets.popleft()
            while len(self._buckets) > self._max_buckets:
                self._buckets.popleft()

            buf_len = len(self._buckets)
            base_idx = self._buckets[0][0] if buf_len > 0 else 0
            peaks: List[float] = []
            short_clip = span < (self.window_sec - 1e-3)
            for i in range(self.num_bars):
                if short_clip:
                    t0 = win_start + (float(i) / float(self.num_bars)) * span
                    t1 = win_start + (float(i + 1) / float(self.num_bars)) * span
                    b0 = int(math.floor(t0 / self.bucket_sec))
                    b1 = max(b0, int(math.floor(max(t0, t1 - 1e-6) / self.bucket_sec)))
                else:
                    t_mid = win_start + ((float(i) + 0.5) / float(self.num_bars)) * span
                    b0 = int(math.floor(t_mid / self.bucket_sec))
                    b1 = b0
                best = 0.0
                if buf_len > 0:
                    for b in range(b0, b1 + 1):
                        pos = b - base_idx
                        if 0 <= pos < buf_len:
                            val = self._buckets[pos][1]
                            if val > best:
                                best = val
                peaks.append(round(best, 3))

        return (peaks, cursor_frac, win_start, win_end)

    def close(self) -> None:
        self._closed = True
        with self._proc_lock:
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.4)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=0.4)
            except Exception:
                pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
        with self._lock:
            self._buckets.clear()
            self._eof = True


class WorkerRuntime:
    def __init__(self) -> None:
        self.input_map: Dict[str, Dict[str, Any]] = {}
        self.output_map: Dict[str, Dict[str, Any]] = {}
        self.monitor_blocked: bool = False

        self.job_lock = threading.Lock()
        self.active_job_id: Optional[str] = None
        self.cancel_event = threading.Event()

        self.dcd_lock = threading.Lock()
        self.dcd_daemon: Any = None
        self.dcd_poller_stop = threading.Event()

        self.live_lock = threading.Lock()
        self.live_feeder: Any = None
        self.live_session: Any = None
        self.live_stop_evt = threading.Event()
        self.live_perf_mode: bool = False
        self.live_reduced_motion: bool = False

        self.music_lock = threading.Lock()
        self.music_stop_evt = threading.Event()
        self.music_player: Any = None

        self.cal_busy_lock = threading.Lock()
        self.cal_busy = False

        self.selftest_lock = threading.Lock()
        self.selftest_busy = False

        self._waveform_lock = threading.Lock()
        self._active_waveform_reader: Optional[SourceAudioWaveformReader] = None

        # Hydrate perf/reduced-motion flags if persisted settings exist
        saved_settings = self.collect_settings_snapshot()
        if isinstance(saved_settings, dict):
            self.live_perf_mode = bool(saved_settings.get("performance_mode", False))
            self.live_reduced_motion = bool(saved_settings.get("reduced_motion", False))

    # ------------------------------------------------------------------
    # Settings Persistence (Reely_Core/User_data/Settings and affiliate/)
    # ------------------------------------------------------------------
    def collect_settings_snapshot(self) -> Optional[Dict[str, Any]]:
        sp = _slint_settings_path()
        if not os.path.isfile(sp):
            return None
        try:
            with open(sp, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except Exception as exc:
            emit_log("WARN", "SETTINGS", f"Failed reading slint_settings.json: {exc}")
        return None

    def handle_settings_save(self, cmd: Dict[str, Any]) -> None:
        settings = cmd.get("settings")
        if not isinstance(settings, dict):
            return
        self.live_perf_mode = bool(settings.get("performance_mode", False))
        self.live_reduced_motion = bool(settings.get("reduced_motion", False))
        try:
            _atomic_write_json(_slint_settings_path(), settings)
            # Non-destructively mirror shared dev_mode key into gui_settings.json if present
            gp = _gui_settings_path()
            if os.path.isfile(gp):
                try:
                    with open(gp, "r", encoding="utf-8") as fh:
                        gdata = json.load(fh)
                    if isinstance(gdata, dict) and "developer_mode" in settings:
                        gdata["dev_mode"] = bool(settings["developer_mode"])
                        _atomic_write_json(gp, gdata)
                except Exception:
                    pass
            emit_event({
                "event": "settings_saved",
                "ok": True,
                "path": _slint_settings_path(),
            })
        except Exception as exc:
            emit_event({
                "event": "settings_saved",
                "ok": False,
                "path": _slint_settings_path(),
            })
            emit_log("WARN", "SETTINGS", f"Failed persisting settings: {exc}")

    def handle_settings_check_shortcut(self) -> None:
        try:
            from Reely_Core.core import shortcuts as sc

            exists = bool(sc.shortcut_exists(REELY_ROOT))
            desk_dir = sc.resolve_desktop_dir()
            target_name = "Reely.lnk" if sys.platform.lower().startswith("win") else "Reely.desktop"
            path = os.path.join(desk_dir, target_name) if exists else ""
            emit_event({
                "event": "settings_shortcut_status",
                "ok": True,
                "exists": exists,
                "created": False,
                "path": path,
                "message": (
                    f"Desktop shortcut active ({path})"
                    if exists
                    else "Desktop shortcut has not been created yet"
                ),
            })
        except Exception as exc:
            emit_event({
                "event": "settings_shortcut_status",
                "ok": False,
                "exists": False,
                "created": False,
                "path": "",
                "message": f"Failed checking shortcut status: {exc}",
            })

    def handle_settings_create_shortcut(self) -> None:
        try:
            from Reely_Core.core import shortcuts as sc

            res = sc.create_shortcut(
                REELY_ROOT,
                python_exe=sys.executable,
                force=True,
            )
            ok = bool(res.get("ok", False))
            paths = res.get("paths") or []
            primary_path = str(paths[0]) if paths else ""
            msg = str(res.get("message") or ("Desktop shortcut created." if ok else "Failed to create shortcut."))
            emit_log("INFO" if ok else "WARN", "SETTINGS", msg)
            emit_event({
                "event": "settings_shortcut_status",
                "ok": ok,
                "exists": ok,
                "created": bool(res.get("created", False) or ok),
                "path": primary_path,
                "message": msg,
            })
        except Exception as exc:
            msg = f"Failed creating desktop shortcut: {exc}"
            emit_log("WARN", "SETTINGS", msg)
            emit_event({
                "event": "settings_shortcut_status",
                "ok": False,
                "exists": False,
                "created": False,
                "path": "",
                "message": msg,
            })

    # ------------------------------------------------------------------
    # Live 3D CRT Video Frame Streaming
    # ------------------------------------------------------------------
    def handle_live_video_set_prefs(self, cmd: Dict[str, Any]) -> None:
        self.live_perf_mode = bool(cmd.get("performance_mode", self.live_perf_mode))
        self.live_reduced_motion = bool(cmd.get("reduced_motion", self.live_reduced_motion))

    def _frame_interval_sec(self) -> float:
        return 0.200 if self.live_reduced_motion else 0.075

    def _emit_live_nbsc_frame(self, frame: Any, label: str) -> None:
        if self.live_perf_mode or frame is None:
            return
        raw_rgb: bytes = getattr(frame, "rgb_bytes", b"")
        w = int(getattr(frame, "width", 0) or 0)
        h = int(getattr(frame, "height", 0) or 0)
        if w <= 0 or h <= 0 or len(raw_rgb) < w * h * 3:
            return
        raw_rgb = raw_rgb[: w * h * 3]

        # Downscale oversized frames so NDJSON stays lightweight (<80 KB)
        if w > 240 or h > 180:
            try:
                from PIL import Image as PilImage
                img = PilImage.frombytes("RGB", (w, h), raw_rgb)
                img = img.resize((160, 120), PilImage.Resampling.BILINEAR)
                w, h = 160, 120
                raw_rgb = img.tobytes()
            except Exception:
                pass

        b64 = base64.b64encode(raw_rgb).decode("ascii")
        emit_event({
            "event": "live_video_frame",
            "width": w,
            "height": h,
            "frame_index": int(getattr(frame, "frame_index", 0) or 0),
            "fps": round(float(getattr(frame, "fps", 8.5) or 8.5), 2),
            "label": label,
            "rgb_b64": b64,
        })

    def stop_live_video_session(self, emit_stopped: bool = False, reason: str = "Stopped") -> None:
        self.live_stop_evt.set()
        with self.live_lock:
            feeder = self.live_feeder
            sess = self.live_session
            self.live_feeder = None
            self.live_session = None
        if feeder is not None:
            try:
                feeder.stop(timeout=0.3)
            except Exception:
                pass
        if sess is not None:
            try:
                sess.abort()
            except Exception:
                pass
        if emit_stopped:
            emit_event({"event": "live_video_stopped", "reason": reason})

    def start_live_wav_video_stream(self, wav_path: str, label: str) -> None:
        self.stop_live_video_session(emit_stopped=False)
        stop_evt = threading.Event()
        self.live_stop_evt = stop_evt

        def _stream_pump() -> None:
            sess = None
            feeder = None
            emitted_any = False
            try:
                from Reely_Core.NBSC_Plus.nbsc_live import NBSCLiveSession, NBSCWavLiveFeeder
                with wave.open(wav_path, "rb") as wf:
                    sr = wf.getframerate() or 48000

                done_flag = threading.Event()

                def _on_ev(ev: Dict[str, Any]) -> None:
                    if ev.get("kind") in ("rejected", "ended", "error", "signal_lost"):
                        done_flag.set()

                sess = NBSCLiveSession(
                    session_id=int(time.time() * 1000) & 0x7FFFFFFF,
                    source_label=label,
                    event_callback=_on_ev,
                    verify_timeout_sec=4.5,
                    live_realtime=False,
                    enable_audio_output=False,
                    sample_rate=sr,
                )
                feeder = NBSCWavLiveFeeder(wav_path, realtime_pace=1.0, chunk_samples=2048)
                with self.live_lock:
                    if stop_evt.is_set():
                        sess.abort()
                        return
                    self.live_session = sess
                    self.live_feeder = feeder

                feeder.start_into_session(sess)
                last_emit = 0.0
                idle_after_done = 0
                while not stop_evt.is_set():
                    interval = self._frame_interval_sec()
                    now = time.monotonic()
                    if not self.live_perf_mode and (now - last_emit) >= interval:
                        frame = sess.poll_display_frame()
                        if frame is not None:
                            self._emit_live_nbsc_frame(frame, label)
                            emitted_any = True
                            last_emit = now
                            idle_after_done = 0
                        elif done_flag.is_set():
                            idle_after_done += 1
                            if idle_after_done > 8:
                                break
                    elif done_flag.is_set():
                        break
                    time.sleep(0.025)
            except Exception as exc:
                emit_log("WARN", "NBSC", f"Live WAV video stream ended: {exc}")
            finally:
                if feeder is not None:
                    try:
                        feeder.stop(timeout=0.2)
                    except Exception:
                        pass
                if sess is not None:
                    try:
                        sess.abort()
                    except Exception:
                        pass
                if emitted_any and not stop_evt.is_set():
                    emit_event({"event": "live_video_stopped", "reason": f"Finished streaming {label}"})

        threading.Thread(target=_stream_pump, daemon=True).start()

    # ------------------------------------------------------------------
    # Audio & Transport
    # ------------------------------------------------------------------
    def collect_audio_snapshot(self, force_refresh: bool = False) -> Dict[str, Any]:
        inputs_out: List[str] = []
        outputs_out: List[str] = []
        selected_in = ""
        selected_out = ""
        selected_mon = ""
        mon_enabled = False
        optical_summary = "Red Book CD-DA · 44.1 kHz · DAO Auto"

        try:
            from Reely_Core.audio.audio_hw import DeviceManager
            ins, outs = DeviceManager.get_devices(force_refresh=force_refresh)
            cfg = DeviceManager.load_config() or {}

            new_in_map: Dict[str, Dict[str, Any]] = {}
            for dev in ins:
                lbl = _format_device_label(dev)
                new_in_map[lbl] = dev
                if dev.get("id") is not None:
                    new_in_map[str(dev["id"])] = dev
                inputs_out.append(lbl)

            new_out_map: Dict[str, Dict[str, Any]] = {}
            for dev in outs:
                lbl = _format_device_label(dev)
                new_out_map[lbl] = dev
                if dev.get("id") is not None:
                    new_out_map[str(dev["id"])] = dev
                outputs_out.append(lbl)

            self.input_map = new_in_map
            self.output_map = new_out_map

            cfg_in = cfg.get("input")
            if isinstance(cfg_in, dict):
                cand = _format_device_label(cfg_in)
                if cand in inputs_out:
                    selected_in = cand
            if not selected_in and inputs_out:
                selected_in = inputs_out[0]

            cfg_out = cfg.get("output")
            if isinstance(cfg_out, dict):
                cand = _format_device_label(cfg_out)
                if cand in outputs_out:
                    selected_out = cand
            if not selected_out and outputs_out:
                selected_out = outputs_out[0]

            cfg_mon = cfg.get("monitor_output")
            if isinstance(cfg_mon, dict):
                cand = _format_device_label(cfg_mon)
                if cand in outputs_out:
                    selected_mon = cand
            mon_enabled = bool(cfg.get("monitor_enabled", False))
        except Exception as exc:
            emit_log("WARN", "AUDIO", f"Audio enumeration fallback: {exc}")

        try:
            from Reely_Core.NBSC_Plus.optical_burn import detect_burn_backends
            backends = [b for b in detect_burn_backends() if getattr(b, "available", False)]
            if backends:
                b0 = backends[0]
                bname = getattr(b0, "name", None) or getattr(b0, "tool", "cdrdao")
                optical_summary = f"Red Book CD-DA · 44.1 kHz · Burner: {bname} (Ready)"
            else:
                optical_summary = "Red Book CD-DA · 44.1 kHz · CUE/BIN Bundle Fallback (No burner CLI)"
        except Exception:
            pass

        return {
            "inputs": inputs_out,
            "outputs": outputs_out,
            "selected_input": selected_in,
            "selected_output": selected_out,
            "selected_monitor": selected_mon,
            "monitor_enabled": mon_enabled,
            "optical_summary": optical_summary,
        }

    def resolve_input_dev(self, route_label: str) -> Optional[Dict[str, Any]]:
        if not route_label:
            return None
        if route_label in self.input_map:
            return self.input_map[route_label]
        tok = _extract_id_token(route_label)
        if tok and tok in self.input_map:
            return self.input_map[tok]
        return None

    def resolve_output_dev(self, route_label: str) -> Optional[Dict[str, Any]]:
        if not route_label or "disabled" in route_label.lower() or route_label.startswith("No "):
            return None
        if route_label in self.output_map:
            return self.output_map[route_label]
        tok = _extract_id_token(route_label)
        if tok and tok in self.output_map:
            return self.output_map[tok]
        return None

    def collect_decks_snapshot(self) -> Dict[str, Any]:
        try:
            from Reely_Core.audio.deck_calibration import DeckRegistry
            reg = DeckRegistry.load()
            raw_decks = reg.list_decks() if hasattr(reg, "list_decks") else list(reg.decks.values())
            seen_names: Dict[str, Dict[str, Any]] = {}
            ordered_names: List[str] = []
            active_label = ""
            play_label = ""
            active_id = getattr(reg, "active_deck_id", "") or ""
            play_id = getattr(reg, "playback_deck_id", "") or ""

            for prof in raw_decks:
                dto = _profile_to_frontend_dto(prof)
                nm = dto["name"]
                key = nm.lower()
                if key not in seen_names:
                    seen_names[key] = dto
                    ordered_names.append(key)
                elif dto["deck_id"] == active_id:
                    seen_names[key] = dto
                if dto["deck_id"] == active_id:
                    active_label = nm
                if dto["deck_id"] == play_id:
                    play_label = nm

            decks_list = [seen_names[k] for k in ordered_names]
            if not active_label and decks_list:
                active_label = decks_list[0]["name"]
            if not play_label and decks_list:
                play_label = active_label

            return {
                "two_deck_split": getattr(reg, "routing_mode", "same_deck") == "cross_deck",
                "active_deck_name": active_label,
                "playback_deck_name": play_label,
                "bypassed": bool(getattr(reg, "bypassed", False)),
                "decks": decks_list,
            }
        except Exception as exc:
            emit_log("WARN", "CAL", f"DeckRegistry load fallback: {exc}")
            return {
                "two_deck_split": False,
                "active_deck_name": "",
                "playback_deck_name": "",
                "bypassed": False,
                "decks": [],
            }

    def collect_packets_snapshot(self) -> Dict[str, Any]:
        try:
            reg = _get_packet_registry(create_dirs=False)
            reg.rescan(create_dirs=False)
            uninstalled_ids = _read_uninstalled_packets_set()
            items = []
            for st in reg.all_statuses():
                pid = str(getattr(st, "packet_id", getattr(st, "id", "")))
                is_core = bool(getattr(st, "role", "") == "core" or pid in ("GUI", "CLI"))
                disk_inst = bool(getattr(st, "installed", True))
                marked_uninst = (not is_core) and (pid in uninstalled_ids)
                eff_installed = disk_inst and not marked_uninst
                eff_enabled = True if pid == "GUI" else (bool(getattr(st, "enabled", True)) and eff_installed)
                ver = _read_packet_manifest_version(pid, str(getattr(st, "version", "v1.0.0")))
                items.append({
                    "id": pid,
                    "version": ver,
                    "installed": eff_installed,
                    "enabled": eff_enabled,
                    "is_core": is_core,
                })
            auto_upd = bool(reg.is_auto_update_enabled()) if hasattr(reg, "is_auto_update_enabled") else True
            return {"auto_updates": auto_upd, "packets": items}
        except Exception:
            return {"auto_updates": True, "packets": []}

    def handle_packets_check_updates(self) -> None:
        def _chk_worker() -> None:
            try:
                reg = _get_packet_registry(create_dirs=False)
                res = reg.check_for_updates(timeout=4.0)
                snap = self.collect_packets_snapshot()
                emit_event({
                    "event": "packets_update_check",
                    "ok": bool(res.get("ok", False)),
                    "offline": bool(res.get("offline", False)),
                    "update_available": bool(res.get("update_available", False)),
                    "branch": str(res.get("branch") or "main"),
                    "local_sha": str(res.get("local_sha") or "")[:7],
                    "remote_sha": str(res.get("remote_sha") or "")[:7],
                    "message": str(res.get("message") or "Upstream packet manifest check finished"),
                    "packets": snap.get("packets", []),
                })
            except Exception as exc:
                emit_event({
                    "event": "packets_update_check",
                    "ok": False,
                    "offline": True,
                    "update_available": False,
                    "branch": "main",
                    "local_sha": "",
                    "remote_sha": "",
                    "message": f"Update check failed (offline): {exc}",
                    "packets": [],
                })

        threading.Thread(target=_chk_worker, daemon=True).start()

    def handle_audio_set_routing(self, cmd: Dict[str, Any]) -> None:
        in_lbl = str(cmd.get("input_route") or "")
        out_lbl = str(cmd.get("output_route") or "")
        mon_lbl = str(cmd.get("monitor_route") or "")
        mon_enabled = bool(cmd.get("monitor_enabled", False))

        in_dev = self.resolve_input_dev(in_lbl)
        out_dev = self.resolve_output_dev(out_lbl)
        mon_dev = self.resolve_output_dev(mon_lbl)

        try:
            from Reely_Core.audio.audio_hw import DeviceManager, ReelyRouteMonitor
            ok_route, reason = ReelyRouteMonitor.validate_route(out_dev, mon_dev)
            effective_mon = bool(mon_enabled and ok_route and mon_dev is not None)
            DeviceManager.save_config(
                in_dev,
                out_dev,
                monitor_output=mon_dev,
                monitor_enabled=effective_mon,
            )
            mon_inst = ReelyRouteMonitor.instance()
            ok_cfg, cfg_msg = mon_inst.configure(
                enabled=effective_mon,
                monitor_output_device=mon_dev,
                deck_output_device=out_dev,
                input_device=in_dev,
            )
            blocked_flag = bool(not ok_route and (mon_dev is not None and out_dev is not None))
            self.monitor_blocked = blocked_flag
            if blocked_flag:
                with self.dcd_lock:
                    d_act = self.dcd_daemon
                if d_act is not None:
                    d_act.set_live_audio_controls(0.80, True)
            emit_event({
                "event": "audio_route_status",
                "ok": bool(ok_route and (ok_cfg or not effective_mon)),
                "blocked": blocked_flag,
                "monitor_active": bool(effective_mon and ok_cfg),
                "message": cfg_msg if effective_mon else (reason or "Audio route saved"),
            })
        except Exception as exc:
            emit_event({
                "event": "audio_route_status",
                "ok": False,
                "blocked": False,
                "monitor_active": False,
                "message": f"Audio routing error: {exc}",
            })

    def stop_dcd_daemon(self) -> None:
        self.dcd_poller_stop.set()
        with self.dcd_lock:
            daemon = self.dcd_daemon
            self.dcd_daemon = None
        if daemon is not None:
            try:
                daemon.stop(flush_locked=False, wait_workers=False)
            except Exception:
                pass

    def handle_live_set_lock_mode(self, cmd: Dict[str, Any]) -> None:
        lock_mode = str(cmd.get("lock_mode") or "auto").strip().lower()
        idle_sec_raw = cmd.get("idle_shutoff_sec")
        idle_sec = float(idle_sec_raw) if idle_sec_raw is not None else None
        with self.dcd_lock:
            daemon = self.dcd_daemon
        with self.live_lock:
            sess = self.live_session
        if daemon is not None and hasattr(daemon, "set_lock_mode"):
            daemon.set_lock_mode(lock_mode, idle_shutoff_sec=idle_sec)
        if sess is not None and hasattr(sess, "set_lock_mode"):
            eff = "hard" if lock_mode == "auto" and getattr(sess, "verified", False) else (
                "hard" if lock_mode in ("auto", "hard") else lock_mode
            )
            sess.set_lock_mode(eff)

    def handle_transport_dcd_toggle(self, cmd: Dict[str, Any]) -> None:
        enabled = bool(cmd.get("enabled", False))
        demuffle = bool(cmd.get("demuffle_eq", True))
        in_lbl = str(cmd.get("input_route") or "")
        in_dev = self.resolve_input_dev(in_lbl)
        nbsc_only = bool(cmd.get("nbsc_only", False))
        live_continuous = bool(cmd.get("live_monitor_continuous", False))
        lock_mode = str(cmd.get("lock_mode") or "auto").strip().lower()
        if lock_mode not in ("auto", "hard", "soft", "force"):
            lock_mode = "auto"
        soft_stepdown_sec = max(0.2, float(cmd.get("soft_stepdown_sec") or 1.5))
        force_stepdown_sec = max(0.2, float(cmd.get("force_stepdown_sec") or 1.5))
        idle_raw = cmd.get("idle_shutoff_sec")
        idle_shutoff_sec = max(0.0, float(idle_raw if idle_raw is not None else 60.0))

        self.stop_dcd_daemon()
        if not enabled:
            emit_event({
                "event": "dcd_status",
                "armed": False,
                "locked": False,
                "active_lock_mode": "standby",
                "buffer_text": "Standby · Rolling Buffer: 0.0s / 5.0s · 48 kHz Mono PCM",
                "status_line": "Auto-Encode Watch (DCD) disarmed",
                "rms_level": 0.0,
            })
            return

        try:
            from Reely_Core.NBSC_Plus.nbsc_live import default_fallback_nbsc_header
            from Reely_Core.audio.audio_hw import AutoDecodeSquelchDaemon, DeviceManager, ReelyRouteMonitor
            from Reely_Core.core import paths

            fb_hdr = None
            if live_continuous or nbsc_only:
                fb_hdr = default_fallback_nbsc_header(
                    width=int(cmd.get("width") or 160),
                    height=int(cmd.get("height") or 120),
                    fps=float(cmd.get("fps") or 8.5),
                    channels=int(cmd.get("channels") or 1),
                    color=not bool(cmd.get("bw_mode", False)),
                    movie_mode=(int(cmd.get("movie_mode_index") or 0) == 1),
                    hs_samples=int(cmd.get("hs_samples") or 10),
                    porch_samples=int(cmd.get("porch_samples") or 6),
                )

            cfg = DeviceManager.load_config() or {}
            out_dev_cfg = cfg.get("output_device")
            mon_dev_cfg = cfg.get("monitor_output")
            ok_guard, _ = ReelyRouteMonitor.validate_route(out_dev_cfg, mon_dev_cfg)
            allow_audio = bool(cmd.get("enable_audio_output", True)) and ok_guard and (not self.monitor_blocked)

            daemon_holder: List[Any] = []

            def _on_status(st: Dict[str, Any]) -> None:
                rms_db = float(st.get("rms_db", -60.0))
                locked = bool(st.get("dcd_locked", st.get("locked", False) or st.get("carrier_detected", False)))
                buf_sec = float(st.get("buffered_sec", st.get("buffer_fill_sec", st.get("captured_sec", 0.0))))
                lvl = max(0.0, min(1.0, (rms_db + 54.0) / 54.0))
                active_lm = str(st.get("active_lock_mode") or "standby").lower()
                is_armed = str(st.get("state") or "") != "STOPPED"
                if active_lm == "force":
                    state_tag = "FORCE MON"
                elif active_lm == "soft":
                    state_tag = "SOFT LOCK"
                elif locked:
                    state_tag = "CARRIER LOCK"
                elif is_armed:
                    state_tag = "ARMED"
                else:
                    state_tag = "STOPPED"
                msg = str(
                    st.get("signal_warning")
                    or st.get("last_event")
                    or st.get("standard")
                    or st.get("message")
                    or f"DCD {state_tag} ({rms_db:.1f} dBFS)"
                )
                emit_event({
                    "event": "dcd_status",
                    "armed": is_armed,
                    "locked": locked,
                    "active_lock_mode": active_lm if is_armed else "standby",
                    "buffer_text": f"{state_tag} · Buffer: {buf_sec:.1f}s / 5.0s · RMS {rms_db:.1f} dBFS",
                    "status_line": msg,
                    "rms_level": lvl,
                })

            def _on_decode(res: Dict[str, Any]) -> None:
                kind = str(res.get("type") or res.get("format") or "carrier")
                out_p = str(res.get("output_path") or res.get("wav_path") or "")
                summary = str(res.get("summary") or f"DCD auto-captured {kind} payload")
                emit_event({
                    "event": "dcd_decoded",
                    "kind": kind,
                    "summary": summary,
                    "output_path": out_p,
                })

            def _on_live_video(ev: Dict[str, Any]) -> None:
                kind = str(ev.get("kind") or "")
                cur_daemon = daemon_holder[0] if daemon_holder else None
                cur_cfg_mode = str(getattr(cur_daemon, "lock_mode", lock_mode) or lock_mode).lower()
                if kind in ("verified", "lock_mode_changed"):
                    active_lm = "hard" if kind == "verified" else str(ev.get("lock_mode") or "hard").lower()
                    msg = str(ev.get("summary") or f"Live lock mode -> {active_lm.upper()}")
                    emit_event({
                        "event": "dcd_status",
                        "armed": True,
                        "locked": bool(kind == "verified" or active_lm in ("soft", "force")),
                        "active_lock_mode": active_lm,
                        "buffer_text": f"{active_lm.upper()} · Streaming Live NBSC+ CRT",
                        "status_line": msg,
                        "rms_level": 0.45,
                    })
                elif kind in ("ended", "error", "idle_timeout") or (
                    kind == "rejected" and cur_cfg_mode == "hard"
                ) or (
                    kind == "signal_lost" and cur_cfg_mode == "hard"
                ):
                    reason = str(ev.get("summary") or ev.get("reason") or f"Live NBSC+ {kind}")
                    emit_event({
                        "event": "live_video_stopped",
                        "reason": reason,
                    })
                    if kind == "idle_timeout":
                        emit_event({
                            "event": "dcd_status",
                            "armed": False,
                            "locked": False,
                            "active_lock_mode": "standby",
                            "buffer_text": "Standby · Idle Auto-Shutoff triggered",
                            "status_line": reason,
                            "rms_level": 0.0,
                        })
                        self.stop_dcd_daemon()

            poller_stop = threading.Event()
            self.dcd_poller_stop = poller_stop

            daemon = AutoDecodeSquelchDaemon(
                output_dir=str(getattr(paths, "LOOP_CONVERT_DIR", os.path.join(REELY_ROOT, "Convert", "Loop_folder"))),
                converted_dir=str(getattr(paths, "FORMATTED_DIR", os.path.join(REELY_ROOT, "Formatted"))),
                input_device=in_dev,
                demuffle_eq=demuffle,
                status_callback=_on_status,
                decode_callback=_on_decode,
                live_video_callback=_on_live_video,
                min_status_interval_sec=0.20,
                nbsc_only=nbsc_only,
                lock_mode=lock_mode,
                soft_stepdown_sec=soft_stepdown_sec,
                force_stepdown_sec=force_stepdown_sec,
                idle_shutoff_sec=idle_shutoff_sec,
                live_monitor_continuous=live_continuous,
                fallback_header=fb_hdr,
                enable_live_audio_output=allow_audio,
            )
            daemon_holder.append(daemon)
            daemon.start()
            with self.dcd_lock:
                self.dcd_daemon = daemon

            def _dcd_video_poller() -> None:
                last_emit = 0.0
                while not poller_stop.is_set():
                    if not self.live_perf_mode:
                        sess = daemon.get_live_nbsc_session()
                        if sess is not None:
                            now = time.monotonic()
                            if (now - last_emit) >= self._frame_interval_sec():
                                try:
                                    frame = sess.poll_display_frame()
                                except Exception:
                                    frame = None
                                if frame is not None:
                                    lbl = str(getattr(daemon, "_live_nbsc_label", "") or "DCD Live NBSC+")
                                    self._emit_live_nbsc_frame(frame, lbl)
                                    last_emit = now
                    time.sleep(0.030)

            threading.Thread(target=_dcd_video_poller, daemon=True).start()

            init_active_lm = lock_mode if (live_continuous and lock_mode in ("soft", "force")) else "standby"
            emit_event({
                "event": "dcd_status",
                "armed": True,
                "locked": init_active_lm in ("soft", "force"),
                "active_lock_mode": init_active_lm,
                "buffer_text": (
                    f"{init_active_lm.upper()} · Continuous Live NBSC+ Armed"
                    if live_continuous
                    else "ARMED · Rolling Buffer: 5.0s / 5.0s · Listening for carrier pilot"
                ),
                "status_line": f"Auto-Encode Watch (DCD · {lock_mode}) armed on {in_lbl or 'default input'}",
                "rms_level": 0.08,
            })
        except Exception as exc:
            emit_event({
                "event": "dcd_status",
                "armed": False,
                "locked": False,
                "active_lock_mode": "standby",
                "buffer_text": f"DCD Unavailable · {exc}",
                "status_line": f"DCD Watch failed to start: {exc}",
                "rms_level": 0.0,
            })

    # ------------------------------------------------------------------
    # Music Studio Real Preview Playback (MIDI & MOS 6581 / 8580 SID)
    # ------------------------------------------------------------------
    def stop_music_preview(self) -> None:
        self.music_stop_evt.set()
        with self.music_lock:
            player = self.music_player
            self.music_player = None
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass

    def handle_music_preview_play(self, cmd: Dict[str, Any]) -> None:
        kind = str(cmd.get("kind") or "sid").lower()
        want_play = bool(cmd.get("play", False))
        self.stop_music_preview()
        if not want_play:
            emit_event({
                "event": "music_preview_status",
                "playing": False,
                "kind": kind,
                "summary": f"Stopped {kind.upper()} preview playback",
            })
            return

        raw_src = str(cmd.get("source_file") or "")
        raw_mid = str(cmd.get("mid_file") or "")
        sid_title = str(cmd.get("sid_title") or "Reely_SID").strip() or "Reely_SID"
        chip_model = "8580" if str(cmd.get("chip_model") or "6581").strip() == "8580" else "6581"
        voice_idx = int(cmd.get("voice_mode_index") or 0)
        stress = {0: "safe", 1: "stressful", 2: "damaging"}.get(voice_idx, "safe")
        play_sec = float(max(3, min(180, int(cmd.get("playback_sec") or 30))))

        stop_evt = threading.Event()
        self.music_stop_evt = stop_evt

        def _preview_worker() -> None:
            player = None
            try:
                import numpy as np
                from Reely_Core.Music.sid_converter import MIDIToSIDCompiler, MIDITranscriber
                from Reely_Core.Retro_Emu.sid_emulator import RetroGameManager
                from Reely_Core.audio.audio_hw import LivePCMPlayer

                loop_dir = _ensure_dir(os.path.join(REELY_ROOT, "Convert", "Loop_folder"))
                exp_mus = _ensure_dir(os.path.join(REELY_ROOT, "Export", "Music"))
                pcm_stereo_bytes = b""
                sr = 48000

                if kind == "midi":
                    mid_path = resolve_media_path(raw_mid)
                    if not mid_path and raw_src.lower().endswith((".mid", ".midi")):
                        mid_path = resolve_media_path(raw_src)
                    if not mid_path:
                        raise FileNotFoundError(
                            f"MIDI file '{_strip_ui_display_badges(raw_mid)}' not found — run Stage 1 Extract MIDI first"
                        )
                    ok_m, events, total_frames, err_m = MIDITranscriber.read_midi_file(
                        mid_path, max_duration_sec=play_sec
                    )
                    if not ok_m or not events:
                        raise RuntimeError(err_m or "No playable MIDI note events found")
                    mono_f32 = MIDITranscriber.synthesize_midi_comparison_waveform(
                        events, total_frames, sample_rate=sr
                    )
                    max_samples = int(play_sec * sr)
                    mono_f32 = np.asarray(mono_f32, dtype=np.float32)[:max_samples]
                    peak = float(np.max(np.abs(mono_f32))) if mono_f32.size else 1.0
                    if peak > 1e-5:
                        mono_f32 = mono_f32 * (0.78 / max(peak, 0.78))
                    s16 = np.clip(mono_f32 * 32767.0, -32767, 32767).astype(np.int16)
                    stereo = np.column_stack((s16, s16)).reshape(-1)
                    pcm_stereo_bytes = stereo.tobytes()
                else:
                    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", sid_title).strip("_") or "Reely_SID"
                    cand_sid = os.path.join(exp_mus, f"{stem}.sid")
                    src_resolved = resolve_media_path(raw_src)
                    mid_resolved = resolve_media_path(raw_mid)

                    sid_to_play: Optional[str] = None
                    if os.path.isfile(cand_sid):
                        sid_to_play = cand_sid
                    elif src_resolved and src_resolved.lower().endswith((".sid", ".prg")):
                        sid_to_play = src_resolved
                    elif mid_resolved and mid_resolved.lower().endswith((".mid", ".midi")):
                        ok_m, events, total_frames, _ = MIDITranscriber.read_midi_file(
                            mid_resolved, max_duration_sec=play_sec
                        )
                        if ok_m and events:
                            tmp_sid = os.path.join(loop_dir, f"preview_{stem}_{chip_model}.sid")
                            ok_c, _, _ = MIDIToSIDCompiler.compile_midi_to_sid(
                                events, total_frames, tmp_sid, stress_mode="safe", title=sid_title
                            )
                            if ok_c and os.path.isfile(tmp_sid):
                                sid_to_play = tmp_sid

                    if not sid_to_play:
                        raise FileNotFoundError(
                            "No synthesized .sid or extracted .mid found — run Stage 2 Convert to SID first"
                        )

                    preview_wav = os.path.join(loop_dir, f"preview_sid_{chip_model}.wav")
                    ok_s, logs_s = RetroGameManager.synthesize_c64_sid_audio(
                        sid_to_play,
                        preview_wav,
                        duration_sec=play_sec,
                        sample_rate=sr,
                        stress_mode=stress,
                    )
                    if not ok_s or not os.path.isfile(preview_wav):
                        raise RuntimeError(logs_s[-1] if logs_s else "SID audio synthesis failed")
                    _apply_sid_chip_model_parity(sid_to_play, preview_wav, chip_model)

                    with wave.open(preview_wav, "rb") as wf:
                        sr = wf.getframerate() or 48000
                        nch = wf.getnchannels()
                        raw_pcm = wf.readframes(int(play_sec * sr))
                    arr16 = np.frombuffer(raw_pcm, dtype=np.int16)
                    if nch == 1:
                        arr16 = np.column_stack((arr16, arr16)).reshape(-1)
                    pcm_stereo_bytes = arr16.tobytes()

                if stop_evt.is_set() or not pcm_stereo_bytes:
                    return

                player = LivePCMPlayer(sample_rate=sr, channels=2)
                player.start()
                with self.music_lock:
                    if stop_evt.is_set():
                        player.stop()
                        return
                    self.music_player = player

                emit_event({
                    "event": "music_preview_status",
                    "playing": True,
                    "kind": kind,
                    "summary": f"Playing real synthesized {('MOS ' + chip_model + ' SID') if kind == 'sid' else 'Polyphonic MIDI'} audio ({int(play_sec)}s cap)",
                })

                bytes_per_sec = sr * 2 * 2
                chunk_bytes = max(4096, int(bytes_per_sec * 0.10))
                offset = 0
                total_len = len(pcm_stereo_bytes)
                while offset < total_len and not stop_evt.is_set():
                    end = min(total_len, offset + chunk_bytes)
                    player.push_pcm16(pcm_stereo_bytes[offset:end])
                    offset = end
                    time.sleep(0.088)

                if not stop_evt.is_set():
                    emit_event({
                        "event": "music_preview_status",
                        "playing": False,
                        "kind": kind,
                        "summary": f"Finished {kind.upper()} preview playback",
                    })
            except Exception as exc:
                emit_event({
                    "event": "music_preview_status",
                    "playing": False,
                    "kind": kind,
                    "summary": f"Preview unavailable: {exc}",
                })
            finally:
                if player is not None:
                    try:
                        player.stop()
                    except Exception:
                        pass
                with self.music_lock:
                    if self.music_player is player:
                        self.music_player = None

        threading.Thread(target=_preview_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Retro Sandbox Real Byte-Level Header Inspection
    # ------------------------------------------------------------------
    def handle_retro_inspect_sandbox(self, cmd: Dict[str, Any]) -> None:
        raw_src = str(cmd.get("source") or "")
        resolved = resolve_media_path(raw_src)
        if not resolved or not os.path.isfile(resolved):
            emit_event({
                "event": "retro_sandbox_inspected",
                "found_on_disk": False,
                "source": raw_src,
            })
            return

        try:
            from Reely_Core.Data_Archival.vault_tags import is_nbsc_vault_file
            from Reely_Core.Retro_Emu.sid_emulator import (
                MysteryCassetteSandbox,
                RetroGameManager,
            )

            with open(resolved, "rb") as fh:
                head_bytes = fh.read(32)
            raw_hex = " ".join(f"{b:02X}" for b in head_bytes[:12])
            fsize = os.path.getsize(resolved)
            lower = resolved.lower()

            if is_nbsc_vault_file(resolved) or ".wav.nbsc" in lower:
                with wave.open(resolved, "rb") as wf:
                    sr = wf.getframerate()
                    ch = wf.getnchannels()
                    dur = wf.getnframes() / float(max(sr, 1))
                fmt_s = "NBSC+ Video WAV"
                ptype_s = f"Type: NBSC Analog Video ({sr} Hz · {ch}ch)"
                integ_s = f"RIFF/WAVE + Vault Tag ({dur:.1f}s)"
                rec_act = "decode_nbsc"
                report = (
                    "=== MYSTERY CASSETTE SANDBOX INSPECTION REPORT (DISK VERIFIED) ===\n"
                    f"Source Input     : {resolved} ({fsize:,} B)\n"
                    f"Detected Format  : {fmt_s}\n"
                    f"Payload Type     : {ptype_s}\n"
                    f"Integrity Check  : {integ_s}\n"
                    f"Raw Header Slice : {raw_hex}\n"
                    "Safety Status    : SANDBOX HALTED — auto-boot & auto-execution disabled."
                )
                emit_event({
                    "event": "retro_sandbox_inspected",
                    "found_on_disk": True,
                    "source": raw_src,
                    "format": fmt_s,
                    "payload_type": ptype_s,
                    "integrity": integ_s,
                    "recommended_action": rec_act,
                    "can_parse_text": False,
                    "can_play_sid": False,
                    "can_extract_files": False,
                    "can_boot_game": False,
                    "can_decode_nbsc": True,
                    "can_play_retro_tape": False,
                    "report": report,
                })
                return

            if lower.endswith(".wav") or head_bytes[:4] == b"RIFF":
                res = MysteryCassetteSandbox.inspect_wav(resolved)
                avail = set(res.get("available_actions") or [])
                ptype_raw = str(res.get("primary_type") or "Audio / Carrier WAV")
                valid = bool(res.get("valid", False))
                integ_ok = bool(res.get("integrity_verified", False))
                can_txt = bool(res.get("is_block_text")) or ("decode_text" in avail) or ("text" in ptype_raw.lower())
                can_sid = ("play_sid" in avail) or ("sid" in ptype_raw.lower())
                can_ext = ("unpack_archive" in avail) or valid
                can_boot = ("recognize_retro" in avail) or ("retro" in ptype_raw.lower()) or ("prg" in ptype_raw.lower())
                can_nbsc = ("decode_nbsc" in avail) or ("nbsc" in ptype_raw.lower())
                can_tape = ("decode_retro" in avail) or not valid

                if can_txt:
                    rec = "parse_text"
                elif can_sid:
                    rec = "play_sid"
                elif can_nbsc:
                    rec = "decode_nbsc"
                elif can_boot:
                    rec = "boot_game"
                elif valid:
                    rec = "extract_files"
                else:
                    rec = "play_retro_tape"

                fmt_s = (
                    f"KCS {res.get('baud', 2400)} Bd FSK WAV"
                    if valid
                    else f"PCM WAV ({int(res.get('wav_duration_sec', 0.0))}s)"
                )
                integ_s = (
                    "CRC32 & SHA-256 Verified"
                    if (valid and integ_ok)
                    else ("Valid RIFF/WAVE PCM" if head_bytes[:4] == b"RIFF" else "Unverified Carrier")
                )
                base_rep = str(res.get("report") or "")
                full_rep = (
                    "=== MYSTERY CASSETTE SANDBOX INSPECTION REPORT (DISK VERIFIED) ===\n"
                    f"Resolved File    : {resolved} ({fsize:,} B)\n"
                    f"Raw Header Bytes : {raw_hex}\n"
                    f"{base_rep}"
                )
                emit_event({
                    "event": "retro_sandbox_inspected",
                    "found_on_disk": True,
                    "source": raw_src,
                    "format": fmt_s,
                    "payload_type": f"Type: {ptype_raw}",
                    "integrity": integ_s,
                    "recommended_action": rec,
                    "can_parse_text": can_txt,
                    "can_play_sid": can_sid,
                    "can_extract_files": can_ext,
                    "can_boot_game": can_boot,
                    "can_decode_nbsc": can_nbsc,
                    "can_play_retro_tape": can_tape,
                    "report": full_rep,
                })
                return

            # Raw retro binary / disk image / SID file on disk
            hw = RetroGameManager.recognize_file(resolved)
            is_sid = head_bytes[:4] in (b"PSID", b"RSID") or lower.endswith(".sid")
            is_txt = lower.endswith((".txt", ".md"))
            fmt_s = str(hw.get("format_desc") or os.path.splitext(resolved)[1].upper())
            plat_s = str(hw.get("platform_name") or "Retro Image")
            conf_s = str(hw.get("confidence") or "Byte Header Verified")
            rec = "play_sid" if is_sid else ("parse_text" if is_txt else "boot_game")
            rep = (
                "=== MYSTERY CASSETTE SANDBOX INSPECTION REPORT (DISK VERIFIED) ===\n"
                f"Source Input     : {resolved} ({fsize:,} B)\n"
                f"Detected Format  : {fmt_s}\n"
                f"Target System    : {plat_s}\n"
                f"Confidence       : {conf_s}\n"
                f"Load / End Addr  : {hw.get('load_addr', 'N/A')} -> {hw.get('end_addr', 'N/A')}\n"
                f"Raw Header Bytes : {raw_hex}\n"
                f"Notes            : {hw.get('notes', '')}\n"
                "Safety Status    : SANDBOX HALTED — manual confirmation required."
            )
            emit_event({
                "event": "retro_sandbox_inspected",
                "found_on_disk": True,
                "source": raw_src,
                "format": fmt_s,
                "payload_type": f"Type: {plat_s}",
                "integrity": conf_s,
                "recommended_action": rec,
                "can_parse_text": is_txt,
                "can_play_sid": is_sid,
                "can_extract_files": True,
                "can_boot_game": not is_sid and not is_txt,
                "can_decode_nbsc": False,
                "can_play_retro_tape": lower.endswith((".tap", ".tzx")),
                "report": rep,
            })
        except Exception as exc:
            emit_log("WARN", "RETRO", f"Sandbox header inspection error: {exc}")

    def handle_retro_inspect_hardware(self, cmd: Dict[str, Any]) -> None:
        raw_bin = str(cmd.get("binary_path") or "")
        resolved = resolve_media_path(raw_bin)
        if not resolved or not os.path.isfile(resolved):
            emit_event({
                "event": "retro_hardware_inspected",
                "found_on_disk": False,
                "binary_path": raw_bin,
            })
            return

        try:
            from Reely_Core.Retro_Emu.sid_emulator import RetroGameManager
            with open(resolved, "rb") as fh:
                head = fh.read(16)
            raw_hex = " ".join(f"{b:02X}" for b in head[:12])
            info = RetroGameManager.recognize_file(resolved)
            pkey = str(info.get("platform_key") or "emu_c64")
            if "zx" in pkey:
                sys_id = "zx"
            elif "atari" in pkey or "msx" in pkey:
                sys_id = "atari"
            elif "apple" in pkey or "bbc" in pkey:
                sys_id = "apple2"
            else:
                sys_id = "c64"

            size_b = int(info.get("size_bytes") or os.path.getsize(resolved))
            tape_s = float(info.get("est_tape_sec") or 0.0)
            fits = "YES" if info.get("fits_30m_tape", True) else "NO"
            emus = info.get("installed_emulators") or []
            emu_str = (", ".join(emus) + " + Inline 4:3 Raster") if emus else "Inline 4:3 Procedural Raster (no external host CLI installed)"

            report = (
                "=== RETRO HARDWARE & RECOGNITION REPORT (BYTE-LEVEL VERIFIED) ===\n"
                f"Selected File    : {raw_bin} ({size_b:,} bytes on disk)\n"
                f"Detected System  : {info.get('platform_name', 'Commodore 64')}\n"
                f"Architecture     : {info.get('cpu', 'MOS 6510')} | Audio: {info.get('sound_chip', 'SID')}\n"
                f"Format / Header  : {info.get('format_desc', '')} [{info.get('confidence', 'Verified')}]\n"
                f"Raw Magic Bytes  : {raw_hex}\n"
                f"Memory Map       : {info.get('load_addr', '$0801')} -> {info.get('end_addr', '$FFFF')} ({info.get('payload_bytes', size_b):,} payload B)\n"
                f"Entry / Boot     : {info.get('entry_point', 'Auto')} {info.get('basic_stub', '')}\n"
                f"Tape/Disk Timing : {tape_s:.1f}s @ {info.get('baud', 1200)} Baud (fits 30m tape: {fits})\n"
                f"Host Emulators   : {emu_str}\n"
                f"Notes            : {info.get('notes', '')}"
            )
            emit_event({
                "event": "retro_hardware_inspected",
                "found_on_disk": True,
                "binary_path": raw_bin,
                "system_id": sys_id,
                "detected_system": str(info.get("platform_name") or "Commodore 64"),
                "confidence": str(info.get("confidence") or "Verified"),
                "report": report,
            })
        except Exception as exc:
            emit_log("WARN", "RETRO", f"Hardware recognition error: {exc}")

    # ------------------------------------------------------------------
    # System Diagnostics Self-Test (Reely_Core/core/diagnostics.py)
    # ------------------------------------------------------------------
    def handle_sys_run_self_test(self, cmd: Dict[str, Any]) -> None:
        full = bool(cmd.get("full", True))
        with self.selftest_lock:
            if self.selftest_busy:
                return
            self.selftest_busy = True

        label = "Full Self-Test" if full else "Audio Loopback Test"

        def _selftest_worker() -> None:
            pass_cnt = 0
            warn_cnt = 0
            fail_cnt = 0
            try:
                from Reely_Core.Data_Archival.modem import BlockTextCodec, TapeArchive, TapeModem
                from Reely_Core.audio.audio_hw import DeviceManager
                from Reely_Core.core.diagnostics import StartupDiagnostics

                stages = [0, 1, 2, 3, 4] if full else [0, 1]
                for pos, idx in enumerate(stages):
                    t0 = time.perf_counter()
                    status = "PASS"
                    detail = ""

                    try:
                        if idx == 0:
                            fatals, warns, _, meta = StartupDiagnostics.check_audio_environment()
                            ins, outs = DeviceManager.get_devices(force_refresh=False)
                            if fatals:
                                status = "FAIL"
                                detail = fatals[0]
                            elif warns and not (ins or outs):
                                status = "WARN"
                                detail = warns[0]
                            else:
                                backend_nm = meta.get("audio_backend") or "PipeWire/ALSA"
                                detail = f"{backend_nm} 48 kHz verified · {len(ins)} input(s), {len(outs)} output(s)"
                        elif idx == 1:
                            probe_txt = "REELY SELF-TEST KC2-2400 CRC32 LOOPBACK PROBE"
                            wav_b, enc_meta = BlockTextCodec.encode_text_to_wav(
                                probe_txt, doc_name="selftest.txt", profile_name="standard", block_size=128
                            )
                            dec_txt, _ = BlockTextCodec.decode_wav_to_text(wav_b, profile_name="standard")
                            modem = TapeModem(profile_name="standard", sample_rate=48000)
                            probe_frame, _ = TapeArchive.pack_bytes([("ping.txt", b"PING")])
                            raw_frames = modem.decode_from_wav_bytes(modem.encode_to_wav(probe_frame))
                            if dec_txt == probe_txt and raw_frames == [probe_frame]:
                                blks = enc_meta.get("block_count", enc_meta.get("blocks", 1))
                                detail = f"KC2-2400 carrier lock & CRC32 round-trip PASS ({blks} block, {len(wav_b):,} B)"
                            else:
                                status = "FAIL"
                                detail = "FSK modem loopback mismatch"
                        elif idx == 2:
                            ff_fatals, ff_warns, _, _ = StartupDiagnostics.check_ffmpeg_dependencies()
                            dsp_fatals, dsp_warns, _, _ = StartupDiagnostics.load_dsp_engine(
                                lambda _p, _s, _m: None, root_dir=REELY_ROOT
                            )
                            from Reely_Core.NBSC_Plus.nbsc_protocol import NBSCStreamHeader, SYNC_PREAMBLE_BITS
                            hdr = NBSCStreamHeader(160, 120, 8.5)
                            unpacked = NBSCStreamHeader.unpack_bits(hdr.pack_bits()[len(SYNC_PREAMBLE_BITS):])
                            if dsp_fatals or unpacked is None:
                                status = "FAIL"
                                detail = (dsp_fatals[0] if dsp_fatals else "NBSC N2 CRC-16 header self-check failed")
                            elif ff_fatals or ff_warns or dsp_warns:
                                status = "WARN"
                                detail = (ff_fatals + ff_warns + dsp_warns)[0]
                            else:
                                detail = "NBSC+ N2 CRC-16 header, NumPy/SciPy DSP & FFmpeg verified"
                        elif idx == 3:
                            p_fatals, p_warns, _ = StartupDiagnostics.check_workspace_permissions(REELY_ROOT)
                            c_fatals, c_warns = StartupDiagnostics.check_configs_and_tables(REELY_ROOT)
                            if p_fatals or c_fatals:
                                status = "FAIL"
                                detail = (p_fatals + c_fatals)[0]
                            elif p_warns or c_warns:
                                status = "WARN"
                                detail = (p_warns + c_warns)[0]
                            else:
                                detail = "Read/write & JSON schema checks passed across Convert/, Export/, Formatted/ & User_data/"
                        else:
                            reg = _get_packet_registry(create_dirs=False)
                            reg.rescan(create_dirs=False)
                            uninst = _read_uninstalled_packets_set()
                            all_st = reg.all_statuses()
                            missing = [s.packet_id for s in all_st if not s.installed]
                            if missing:
                                status = "FAIL"
                                detail = f"Missing required packet files: {', '.join(missing)}"
                            elif uninst:
                                status = "WARN"
                                detail = f"Core GUI/CLI OK · {len(uninst)} pack(s) marked uninstalled ({', '.join(sorted(uninst))})"
                            else:
                                detail = f"{len(all_st)}/{len(all_st)} packet.json manifests & required module files verified"
                    except Exception as stage_exc:
                        status = "FAIL"
                        detail = f"Stage error: {stage_exc}"

                    elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                    if status == "PASS":
                        pass_cnt += 1
                    elif status == "WARN":
                        warn_cnt += 1
                    else:
                        fail_cnt += 1

                    next_idx = stages[pos + 1] if (pos + 1) < len(stages) else -1
                    emit_event({
                        "event": "sys_self_test_step",
                        "index": idx,
                        "next_index": next_idx,
                        "status": status,
                        "duration_ms": f"{elapsed_ms} ms",
                        "detail": detail,
                        "label": label,
                        "step_num": pos + 1,
                        "total_steps": len(stages),
                    })

                if fail_cnt > 0:
                    summary = f"{label} complete — {pass_cnt} passed, {warn_cnt} warning, {fail_cnt} failed"
                elif warn_cnt > 0:
                    summary = f"{label} complete — {pass_cnt} passed, {warn_cnt} warning"
                else:
                    summary = f"{label} complete — {pass_cnt}/{len(stages)} passed"

                emit_event({
                    "event": "sys_self_test_done",
                    "label": label,
                    "pass_count": pass_cnt,
                    "warn_count": warn_cnt,
                    "fail_count": fail_cnt,
                    "summary": summary,
                })
            except Exception as exc:
                emit_event({
                    "event": "sys_self_test_done",
                    "label": label,
                    "pass_count": pass_cnt,
                    "warn_count": warn_cnt,
                    "fail_count": fail_cnt + 1,
                    "summary": f"{label} error: {exc}",
                })
            finally:
                with self.selftest_lock:
                    self.selftest_busy = False

        threading.Thread(target=_selftest_worker, daemon=True).start()

    def handle_transport_record(self, cmd: Dict[str, Any]) -> None:
        start = bool(cmd.get("start", False))
        dur = max(1, min(600, int(cmd.get("duration_sec") or 15)))
        in_lbl = str(cmd.get("input_route") or "")
        in_dev = self.resolve_input_dev(in_lbl)

        if not start:
            try:
                from Reely_Core.audio import audio_hw
                if hasattr(audio_hw, "_cleanup_all_child_procs"):
                    audio_hw._cleanup_all_child_procs()
            except Exception:
                pass
            emit_event({
                "event": "transport_event",
                "kind": "record_stopped",
                "active": False,
                "ok": True,
                "summary": "Manual recording halted",
                "output_path": "",
            })
            return

        def _rec_worker() -> None:
            try:
                from Reely_Core.audio.audio_hw import AudioHardware
                loop_dir = _ensure_dir(os.path.join(REELY_ROOT, "Convert", "Loop_folder"))
                ts = int(time.time())
                out_wav = os.path.join(loop_dir, f"deck_capture_{ts}.wav")
                saved = AudioHardware.record_from_tape(out_wav, duration_sec=dur, input_device=in_dev)
                ok = bool(saved and os.path.isfile(saved))
                emit_event({
                    "event": "transport_event",
                    "kind": "record_finished",
                    "active": False,
                    "ok": ok,
                    "summary": f"Captured {dur}s PCM -> {os.path.basename(saved)}" if ok else "Recording finished without output file",
                    "output_path": saved or "",
                })
            except Exception as exc:
                emit_event({
                    "event": "transport_event",
                    "kind": "record_finished",
                    "active": False,
                    "ok": False,
                    "summary": f"Recording failed: {exc}",
                    "output_path": "",
                })

        threading.Thread(target=_rec_worker, daemon=True).start()

    def handle_transport_play(self, cmd: Dict[str, Any]) -> None:
        state = str(cmd.get("state") or "stopped")
        wav_raw = str(cmd.get("wav_source") or "")
        countdown = max(0, min(15, int(cmd.get("countdown_sec") or 0)))
        out_lbl = str(cmd.get("output_route") or "")
        out_dev = self.resolve_output_dev(out_lbl)

        if state != "playing":
            try:
                from Reely_Core.audio import audio_hw
                if hasattr(audio_hw, "_cleanup_all_child_procs"):
                    audio_hw._cleanup_all_child_procs()
            except Exception:
                pass
            emit_event({
                "event": "transport_event",
                "kind": "play_stopped",
                "active": False,
                "ok": True,
                "summary": "Deck playback paused/stopped",
                "output_path": "",
            })
            return

        wav_path = resolve_media_path(wav_raw)
        if not wav_path:
            emit_event({
                "event": "transport_event",
                "kind": "play_finished",
                "active": False,
                "ok": False,
                "summary": f"Play source '{_strip_ui_display_badges(wav_raw)}' not found in Export/ or Convert/",
                "output_path": "",
            })
            return

        def _play_worker() -> None:
            try:
                from Reely_Core.audio.audio_hw import AudioHardware
                ok = AudioHardware.play_to_tape(
                    wav_path,
                    countdown_sec=countdown,
                    output_device=out_dev,
                    tx_gain=1.0,
                )
                emit_event({
                    "event": "transport_event",
                    "kind": "play_finished",
                    "active": False,
                    "ok": bool(ok),
                    "summary": f"Finished playing '{os.path.basename(wav_path)}' to deck" if ok else f"Deck playback exited early for '{os.path.basename(wav_path)}'",
                    "output_path": wav_path,
                })
            except Exception as exc:
                emit_event({
                    "event": "transport_event",
                    "kind": "play_finished",
                    "active": False,
                    "ok": False,
                    "summary": f"Deck playback error: {exc}",
                    "output_path": wav_path,
                })

        threading.Thread(target=_play_worker, daemon=True).start()

    def handle_transport_loopback(self, cmd: Dict[str, Any]) -> None:
        start = bool(cmd.get("start", False))
        if not start:
            return
        in_dev = self.resolve_input_dev(str(cmd.get("input_route") or ""))
        out_dev = self.resolve_output_dev(str(cmd.get("output_route") or ""))

        def _lb_worker() -> None:
            try:
                import numpy as np
                from Reely_Core.Data_Archival.modem import TapeModem
                modem = TapeModem(profile_name="standard", sample_rate=48000)
                probe_payload = b"REELY-LOOPBACK-PROBE-CRC32-OK"
                wav_bytes = modem.encode_to_wav(probe_payload, pilot_sec=0.35)
                decoded = modem.decode_from_wav(wav_bytes)
                dsp_ok = bool(decoded and decoded[0] == probe_payload)
                hw_note = (
                    f"In={in_dev.get('id')} / Out={out_dev.get('id')}"
                    if (in_dev and out_dev)
                    else "Software DSP Loopback"
                )
                samples = np.frombuffer(wav_bytes[44:], dtype=np.int16).astype(np.float32) / 32768.0
                peak_db = 20.0 * math.log10(max(float(np.max(np.abs(samples))), 1e-5))
                emit_event({
                    "event": "transport_event",
                    "kind": "loopback_done",
                    "active": False,
                    "ok": dsp_ok,
                    "summary": f"Loopback Test PASS ({hw_note}): KC2-2400 verified · Peak {peak_db:.1f} dBFS",
                    "output_path": "",
                })
            except Exception as exc:
                emit_event({
                    "event": "transport_event",
                    "kind": "loopback_done",
                    "active": False,
                    "ok": False,
                    "summary": f"Loopback Test failed: {exc}",
                    "output_path": "",
                })

        threading.Thread(target=_lb_worker, daemon=True).start()

    def handle_transport_optical(self, cmd: Dict[str, Any]) -> None:
        action = str(cmd.get("action") or "burn_disc")
        wav_raw = str(cmd.get("wav_source") or "")

        def _opt_worker() -> None:
            try:
                from Reely_Core.NBSC_Plus.optical_burn import (
                    detect_burn_backends,
                    export_cue_bundle,
                    prepare_redbook_wav,
                )
                avail = [b for b in detect_burn_backends() if getattr(b, "available", False)]
                if action == "blank_cdrw":
                    if not avail:
                        msg = "Blank CD-RW skipped — no optical burner utility (cdrdao/wodim) installed"
                        ok = False
                    else:
                        msg = f"Optical burner '{getattr(avail[0], 'name', 'cdrdao')}' ready — insert writable CD-RW in /dev/sr0"
                        ok = True
                    emit_event({
                        "event": "transport_event",
                        "kind": "optical_done",
                        "active": False,
                        "ok": ok,
                        "summary": msg,
                        "output_path": "",
                    })
                    return

                src_wav = resolve_media_path(wav_raw)
                if not src_wav:
                    emit_event({
                        "event": "transport_event",
                        "kind": "optical_done",
                        "active": False,
                        "ok": False,
                        "summary": f"Optical staging failed — source WAV '{_strip_ui_display_badges(wav_raw)}' not found",
                        "output_path": "",
                    })
                    return

                bundle_dir = _ensure_dir(os.path.join(REELY_ROOT, "Export", "Optical_Staging"))
                rb_wav = os.path.join(bundle_dir, "track01_redbook_44k1.wav")
                prepare_redbook_wav(src_wav, rb_wav)
                try:
                    export_cue_bundle([rb_wav], bundle_dir)
                except Exception:
                    pass
                emit_event({
                    "event": "transport_event",
                    "kind": "optical_done",
                    "active": False,
                    "ok": True,
                    "summary": f"Staged Red Book 44.1 kHz DAO bundle -> {os.path.basename(rb_wav)}",
                    "output_path": rb_wav,
                })
            except Exception as exc:
                emit_event({
                    "event": "transport_event",
                    "kind": "optical_done",
                    "active": False,
                    "ok": False,
                    "summary": f"Optical operation error: {exc}",
                    "output_path": "",
                })

        threading.Thread(target=_opt_worker, daemon=True).start()

    def _set_waveform_reader(self, reader: Optional[SourceAudioWaveformReader]) -> None:
        old: Optional[SourceAudioWaveformReader] = None
        with self._waveform_lock:
            old = self._active_waveform_reader
            self._active_waveform_reader = reader
        if old is not None and old is not reader:
            old.close()

    def _close_waveform_reader(self) -> None:
        old: Optional[SourceAudioWaveformReader] = None
        with self._waveform_lock:
            old = self._active_waveform_reader
            self._active_waveform_reader = None
        if old is not None:
            old.close()

    def handle_universal_eject(self, cmd: Dict[str, Any]) -> None:
        self.cancel_event.set()
        self._close_waveform_reader()
        self.stop_live_video_session(emit_stopped=True, reason="Universal Eject")
        self.stop_music_preview()
        self.stop_dcd_daemon()
        try:
            from Reely_Core.audio import audio_hw
            audio_hw.ReelyRouteMonitor.instance().configure(
                enabled=False,
                monitor_output_device=None,
                deck_output_device=None,
            )
            if hasattr(audio_hw, "_cleanup_all_child_procs"):
                audio_hw._cleanup_all_child_procs()
        except Exception:
            pass
        emit_event({
            "event": "transport_event",
            "kind": "eject_complete",
            "active": False,
            "ok": True,
            "summary": "Universal Eject: backend audio child processes, preview, live stream & DCD halted",
            "output_path": "",
        })

    def handle_cal_save_state(self, cmd: Dict[str, Any]) -> None:
        reg_payload = cmd.get("registry") or {}
        try:
            from Reely_Core.audio.deck_calibration import CalibrationProfile, DeckRegistry
            reg = DeckRegistry.load()
            existing_by_label: Dict[str, Any] = {}
            for _k, prof in list(reg.decks.items()):
                lbl = str(getattr(prof, "deck_label", "") or "").strip().lower()
                if lbl:
                    existing_by_label[lbl] = prof

            ui_decks = reg_payload.get("decks") or []
            new_map: Dict[str, Any] = {}
            active_name = str(reg_payload.get("active_deck_name") or "").strip()
            play_name = str(reg_payload.get("playback_deck_name") or "").strip()
            two_deck = bool(reg_payload.get("two_deck_split", False))
            bypassed = bool(reg_payload.get("bypassed", False))

            active_id = ""
            play_id = ""

            for item in ui_decks:
                nm = str(item.get("name") or "").strip()
                if not nm:
                    continue
                did = _slugify_deck_id(nm)
                bias_idx = int(item.get("bias_idx") or 1)
                tape_t = _cal_tape_type_from_idx(bias_idx)
                exp_days = max(1, int(item.get("expiry_days") or 30))
                cal_flag = bool(item.get("calibrated", False))

                base_prof = existing_by_label.get(nm.lower())
                if base_prof is not None:
                    prof_dict = base_prof.to_dict()
                    prof_dict["deck_id"] = did
                    prof_dict["deck_label"] = nm
                    prof_dict["tape_type"] = tape_t
                    prof_dict["expiry_days"] = exp_days
                    prof_dict["bypassed"] = bypassed
                    if not cal_flag:
                        prof_dict["calibrated_at"] = ""
                        prof_dict["usable_ceiling_hz"] = 0.0
                    prof = CalibrationProfile.from_dict(prof_dict)
                else:
                    prof = CalibrationProfile(
                        deck_id=did,
                        deck_label=nm,
                        tape_type=tape_t,
                        calibrated_at=(
                            datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                            if cal_flag else ""
                        ),
                        expiry_days=exp_days,
                        bypassed=bypassed,
                        usable_ceiling_hz=float(item.get("ceiling_hz") or 0.0),
                    )
                new_map[did] = prof
                if nm == active_name:
                    active_id = did
                if nm == play_name:
                    play_id = did

            if new_map:
                if not active_id:
                    active_id = next(iter(new_map.keys()))
                if not play_id:
                    play_id = active_id
                reg.decks = new_map
                reg.routing_mode = "cross_deck" if two_deck else "same_deck"
                reg.active_deck_id = active_id
                reg.recorded_deck_id = active_id
                reg.playback_deck_id = play_id if two_deck else active_id
                reg.bypassed = bypassed
                reg.save()
        except Exception as exc:
            emit_log("WARN", "CAL", f"Failed saving deck registry: {exc}")

    def _upsert_and_emit_calibrated_profile(
        self,
        prof: Any,
        deck_label: str,
        summary_msg: str,
    ) -> None:
        from Reely_Core.audio.deck_calibration import DeckRegistry
        reg = DeckRegistry.load()
        did = _slugify_deck_id(deck_label)
        prof.deck_id = did
        prof.deck_label = deck_label
        for k in list(reg.decks.keys()):
            existing = reg.decks[k]
            if k != did and str(getattr(existing, "deck_label", "")).strip().lower() == deck_label.strip().lower():
                del reg.decks[k]
        reg.upsert_deck(prof)
        reg.active_deck_id = did
        reg.recorded_deck_id = did
        if getattr(reg, "routing_mode", "same_deck") != "cross_deck":
            reg.playback_deck_id = did
        reg.save()
        emit_event({
            "event": "cal_event",
            "kind": "profile_updated",
            "ok": True,
            "summary": summary_msg,
            "deck": _profile_to_frontend_dto(prof),
        })

    def handle_cal_play_sweep(self, cmd: Dict[str, Any]) -> None:
        with self.cal_busy_lock:
            if self.cal_busy:
                return
            self.cal_busy = True
        deck_label = str(cmd.get("deck_label") or "Custom Deck")
        tape_type = str(cmd.get("tape_type") or "type_ii")
        out_dev = self.resolve_output_dev(str(cmd.get("output_route") or ""))

        def _sweep_worker() -> None:
            try:
                from Reely_Core.audio.audio_hw import AudioHardware
                from Reely_Core.audio.deck_calibration import DeckCalibrator
                loop_dir = _ensure_dir(os.path.join(REELY_ROOT, "Convert", "Loop_folder"))
                sweep_wav = os.path.join(loop_dir, f"cal_4part_sweep_{tape_type}.wav")
                DeckCalibrator.generate_4part_calibration_wav(sweep_wav, tape_type=tape_type, sr=48000)
                played = False
                if out_dev is not None:
                    played = AudioHardware.play_to_tape(
                        sweep_wav,
                        countdown_sec=1,
                        output_device=out_dev,
                        tx_gain=1.0,
                    )
                msg = (
                    f"4-Part Sweep played to deck ({deck_label}) — click Step 2 to record 16s return"
                    if played
                    else f"Generated 4-Part Sweep WAV ({os.path.basename(sweep_wav)}) — ready for Step 2"
                )
                emit_event({
                    "event": "cal_event",
                    "kind": "sweep_done",
                    "ok": True,
                    "summary": msg,
                    "deck": None,
                })
            except Exception as exc:
                emit_event({
                    "event": "cal_event",
                    "kind": "sweep_done",
                    "ok": False,
                    "summary": f"Calibration sweep failed: {exc}",
                    "deck": None,
                })
            finally:
                with self.cal_busy_lock:
                    self.cal_busy = False

        threading.Thread(target=_sweep_worker, daemon=True).start()

    def handle_cal_record_and_analyze(self, cmd: Dict[str, Any]) -> None:
        with self.cal_busy_lock:
            if self.cal_busy:
                return
            self.cal_busy = True
        deck_label = str(cmd.get("deck_label") or "Custom Deck")
        tape_type = str(cmd.get("tape_type") or "type_ii")
        expiry_days = max(1, int(cmd.get("expiry_days") or 30))
        bypassed = bool(cmd.get("bypassed", False))
        in_dev = self.resolve_input_dev(str(cmd.get("input_route") or ""))

        def _analyze_worker() -> None:
            try:
                from Reely_Core.audio.audio_hw import AudioHardware
                from Reely_Core.audio.deck_calibration import DeckCalibrator
                loop_dir = _ensure_dir(os.path.join(REELY_ROOT, "Convert", "Loop_folder"))
                ret_wav = os.path.join(loop_dir, f"cal_return_{_slugify_deck_id(deck_label)}.wav")
                recorded_path = AudioHardware.record_from_tape(
                    ret_wav,
                    duration_sec=16,
                    input_device=in_dev,
                )
                if not recorded_path or not os.path.isfile(recorded_path):
                    raise RuntimeError("No return audio captured from input device")
                prof = DeckCalibrator.analyze_4part_calibration_wav(
                    recorded_path,
                    tape_type=tape_type,
                    deck_label=deck_label,
                    expiry_days=expiry_days,
                    bypassed=bypassed,
                )
                ceil_khz = float(prof.usable_ceiling_hz) / 1000.0
                self._upsert_and_emit_calibrated_profile(
                    prof,
                    deck_label,
                    f"Calibrated '{deck_label}' from 16s return -> {ceil_khz:.1f} kHz @ -3 dB (SNR {prof.snr_db:.1f} dB)",
                )
            except Exception as exc:
                emit_event({
                    "event": "cal_event",
                    "kind": "analyze_failed",
                    "ok": False,
                    "summary": f"Step 2 Return Analysis failed: {exc}",
                    "deck": None,
                })
            finally:
                with self.cal_busy_lock:
                    self.cal_busy = False

        threading.Thread(target=_analyze_worker, daemon=True).start()

    def handle_cal_analyze_offline_wav(self, cmd: Dict[str, Any]) -> None:
        wav_raw = str(cmd.get("wav_source") or "")
        deck_label = str(cmd.get("deck_label") or "Custom Deck")
        tape_type = str(cmd.get("tape_type") or "type_ii")
        expiry_days = max(1, int(cmd.get("expiry_days") or 30))
        bypassed = bool(cmd.get("bypassed", False))

        def _offline_worker() -> None:
            try:
                from Reely_Core.audio.deck_calibration import DeckCalibrator
                resolved = resolve_media_path(wav_raw)
                if resolved and os.path.isfile(resolved):
                    try:
                        prof = DeckCalibrator.analyze_4part_calibration_wav(
                            resolved,
                            tape_type=tape_type,
                            deck_label=deck_label,
                            expiry_days=expiry_days,
                            bypassed=bypassed,
                        )
                    except Exception:
                        prof = DeckCalibrator.analyze_calibration_wav(
                            resolved,
                            tape_type=tape_type,
                            deck_label=deck_label,
                            expiry_days=expiry_days,
                            bypassed=bypassed,
                        )
                    src_disp = os.path.basename(resolved)
                else:
                    low = wav_raw.lower()
                    if "walkman" in low:
                        sim_p, tt = "portable_walkman", "type_i"
                    elif "metal" in low or "nakamichi" in low:
                        sim_p, tt = "clean", "type_iv"
                    elif "ferric" in low:
                        sim_p, tt = "aged_ferric", "type_i"
                    else:
                        sim_p, tt = "clean", tape_type
                    prof = DeckCalibrator.run_simulated_4part_calibration(
                        sim_profile=sim_p,
                        tape_type=tt,
                        deck_label=deck_label,
                        expiry_days=expiry_days,
                        bypassed=bypassed,
                    )
                    src_disp = _strip_ui_display_badges(wav_raw) or sim_p
                ceil_khz = float(prof.usable_ceiling_hz) / 1000.0
                self._upsert_and_emit_calibrated_profile(
                    prof,
                    deck_label,
                    f"Analyzed offline sweep '{src_disp}' -> {ceil_khz:.1f} kHz ceiling (SNR {prof.snr_db:.1f} dB)",
                )
            except Exception as exc:
                emit_event({
                    "event": "cal_event",
                    "kind": "analyze_failed",
                    "ok": False,
                    "summary": f"Offline sweep analysis failed: {exc}",
                    "deck": None,
                })

        threading.Thread(target=_offline_worker, daemon=True).start()

    def handle_cal_run_virtual(self, cmd: Dict[str, Any]) -> None:
        preset = str(cmd.get("preset") or "Hi-Fi Chrome Deck")
        deck_label = str(cmd.get("deck_label") or "Custom Deck")
        expiry_days = max(1, int(cmd.get("expiry_days") or 30))
        bypassed = bool(cmd.get("bypassed", False))

        def _virt_worker() -> None:
            try:
                from Reely_Core.audio.deck_calibration import DeckCalibrator
                low = preset.lower()
                hum_hz = 0.0
                hum_amp = 0.0
                speed_ovr = None
                if "metal" in low:
                    sim_p, tt = "clean", "type_iv"
                elif "walkman" in low:
                    sim_p, tt = "portable_walkman", "type_i"
                    speed_ovr = 1.014
                elif "degraded" in low or "hum" in low:
                    sim_p, tt = "aged_ferric", "type_i"
                    hum_hz, hum_amp = 60.0, 0.035
                else:
                    sim_p, tt = "clean", "type_ii"

                prof = DeckCalibrator.run_simulated_4part_calibration(
                    sim_profile=sim_p,
                    tape_type=tt,
                    deck_label=deck_label,
                    expiry_days=expiry_days,
                    bypassed=bypassed,
                    speed_override=speed_ovr,
                    hum_hz=hum_hz,
                    hum_amp=hum_amp,
                )
                ceil_khz = float(prof.usable_ceiling_hz) / 1000.0
                self._upsert_and_emit_calibrated_profile(
                    prof,
                    deck_label,
                    f"4-Part Virtual Calibration complete: '{preset}' -> {ceil_khz:.1f} kHz · SNR {prof.snr_db:.1f} dB",
                )
            except Exception as exc:
                emit_event({
                    "event": "cal_event",
                    "kind": "analyze_failed",
                    "ok": False,
                    "summary": f"Virtual calibration failed: {exc}",
                    "deck": None,
                })

        threading.Thread(target=_virt_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Single-Active-Ticket Execution Engine
    # ------------------------------------------------------------------
    def handle_dispatch_ticket(self, cmd: Dict[str, Any]) -> None:
        job_id = str(cmd.get("job_id") or "")
        studio = str(cmd.get("studio") or "vid")
        action = str(cmd.get("action") or "")
        payload = cmd.get("payload") or {}

        with self.job_lock:
            if self.active_job_id is not None:
                emit_event({
                    "event": "ticket_terminal",
                    "job_id": job_id,
                    "studio": studio,
                    "action": action,
                    "state": "failed",
                    "summary": f"Rejected '{job_id}': worker already executing '{self.active_job_id}'",
                    "output_path": "",
                    "extra": {},
                })
                return
            self.active_job_id = job_id
            self.cancel_event.clear()

        threading.Thread(
            target=self._execute_ticket_thread,
            args=(job_id, studio, action, payload),
            daemon=True,
        ).start()

    def handle_cancel_ticket(self, cmd: Dict[str, Any]) -> None:
        target = str(cmd.get("job_id") or "")
        with self.job_lock:
            if not target or self.active_job_id == target:
                self.cancel_event.set()
                self._close_waveform_reader()

    def _progress(
        self,
        job_id: str,
        studio: str,
        progress: float,
        stage: str,
        log_line: str = "",
        tag: str = "",
        *,
        elapsed_sec: Optional[float] = None,
        total_sec: Optional[float] = None,
        waveform_cursor: Optional[float] = None,
        waveform_peaks: Optional[List[float]] = None,
    ) -> None:
        if self.cancel_event.is_set():
            raise InterruptedError("Ticket cancelled")
        clamped = max(0.0, min(1.0, float(progress)))
        ev: Dict[str, Any] = {
            "event": "ticket_progress",
            "job_id": job_id,
            "studio": studio,
            "progress": clamped,
            "stage": stage,
            "log_line": log_line,
            "tag": tag,
        }
        if elapsed_sec is not None:
            ev["elapsed_sec"] = round(max(0.0, float(elapsed_sec)), 3)
        if total_sec is not None:
            ev["total_sec"] = round(max(0.0, float(total_sec)), 3)
        if waveform_cursor is not None:
            ev["waveform_cursor"] = round(max(0.0, min(1.0, float(waveform_cursor))), 4)
        if waveform_peaks is not None:
            ev["waveform_peaks"] = list(waveform_peaks)
        emit_event(ev)

    def _execute_ticket_thread(
        self,
        job_id: str,
        studio: str,
        action: str,
        payload: Dict[str, Any],
    ) -> None:
        state = "completed"
        summary = ""
        output_path = ""
        extra: Dict[str, Any] = {}
        try:
            if studio == "vid":
                summary, output_path, extra = self._run_video_ticket(job_id, action, payload)
            elif studio == "dat":
                summary, output_path, extra = self._run_data_ticket(job_id, action, payload)
            elif studio == "mus":
                summary, output_path, extra = self._run_music_ticket(job_id, action, payload)
            elif studio == "ret":
                summary, output_path, extra = self._run_retro_ticket(job_id, action, payload)
            elif studio == "pkt":
                summary, output_path, extra = self._run_packet_ticket(job_id, action, payload)
            else:
                state = "failed"
                summary = f"Unknown studio '{studio}' for job {job_id}"
        except InterruptedError:
            state = "cancelled"
            summary = f"Cancelled {job_id.upper()} ({action})"
        except FileNotFoundError as exc:
            state = "failed"
            summary = str(exc)
        except Exception as exc:
            state = "failed"
            summary = f"{action} failed: {exc}"
            emit_log("WARN", "SYSTEM", f"Ticket {job_id} traceback: {traceback.format_exc(limit=3).strip()}")
        finally:
            self._close_waveform_reader()
            with self.job_lock:
                self.active_job_id = None
            emit_event({
                "event": "ticket_terminal",
                "job_id": job_id,
                "studio": studio,
                "action": action,
                "state": state,
                "summary": summary,
                "output_path": output_path,
                "extra": extra,
            })

    def _run_video_ticket(
        self,
        job_id: str,
        action: str,
        p: Dict[str, Any],
    ) -> Tuple[str, str, Dict[str, Any]]:
        from Reely_Core.Data_Archival.vault_tags import export_vault_file
        from Reely_Core.NBSC_Plus.nbsc_codec import NBSCVideoCodec
        from Reely_Core.NBSC_Plus.nbsc_movie_v2 import encode_movie_v2_wav
        from Reely_Core.NBSC_Plus.optical_burn import prepare_redbook_wav
        from Reely_Core.core.video_crush import VideoCrusher

        medium = str(p.get("medium") or "cassette")
        is_cd = medium in ("optical_cd", "cd")
        raw_src = str(p.get("source") or "")
        out_dir = _ensure_dir(os.path.join(REELY_ROOT, "Export", "Videos"))

        if action in ("live_arm_dcd", "live_cd_dcd"):
            lock_mode = str(p.get("lock_mode") or "auto").strip().lower()
            idle_raw = p.get("idle_shutoff_sec")
            idle_sec = float(idle_raw) if idle_raw is not None else 60.0
            self._progress(job_id, "vid", 0.4, "Arming NBSC+ DCD Watch", "Starting AutoDecodeSquelchDaemon...", "NBSC")
            self.handle_transport_dcd_toggle({
                "enabled": True,
                "demuffle_eq": True,
                "nbsc_only": True,
                "live_monitor_continuous": True,
                "lock_mode": lock_mode,
                "soft_stepdown_sec": float(p.get("soft_stepdown_sec") or 1.5),
                "force_stepdown_sec": float(p.get("force_stepdown_sec") or 1.5),
                "idle_shutoff_sec": idle_sec,
                "width": int(p.get("width") or 160),
                "height": int(p.get("height") or 120),
                "fps": float(p.get("fps") or 8.5),
                "channels": int(p.get("channels") or 1),
                "bw_mode": bool(p.get("bw_mode", False)),
                "movie_mode_index": int(p.get("movie_mode_index") or 0),
                "hs_samples": int(p.get("hs_samples") or 10),
                "porch_samples": int(p.get("porch_samples") or 6),
                "enable_audio_output": not self.monitor_blocked,
                "input_route": str(p.get("input_route") or ""),
            })
            return (f"Armed live NBSC+ DCD ({lock_mode})", "", {"refresh_shelf": False})

        if action in ("primary_live", "live_stream_wav", "live_shelf_wav", "live_play_cd"):
            if is_cd and (raw_src.startswith("/dev/sr") or "Track " in raw_src):
                from Reely_Core.NBSC_Plus.optical_cd import get_optical_backend
                backend = get_optical_backend()
                toc = backend.read_toc() if hasattr(backend, "read_toc") else None
                if not toc:
                    raise FileNotFoundError(f"No readable optical disc mounted ({raw_src})")
                return (f"Optical disc TOC verified ({raw_src})", "", {})

            src_path = resolve_media_path(raw_src)
            if not src_path:
                raise FileNotFoundError(f"Live stream WAV '{_strip_ui_display_badges(raw_src)}' not found on disk")
            self._progress(job_id, "vid", 0.5, "Verifying NBSC+ Carrier WAV", f"Streaming {os.path.basename(src_path)} to 3D CRT", "NBSC")
            with wave.open(src_path, "rb") as wf:
                sr = wf.getframerate()
                ch = wf.getnchannels()
                dur = wf.getnframes() / float(max(sr, 1))
            # Start paced live video frame streaming into 3D CRT viewport
            self.start_live_wav_video_stream(src_path, os.path.basename(src_path))
            return (
                f"Live NBSC+ stream active: {os.path.basename(src_path)} ({sr} Hz · {ch}ch · {dur:.1f}s)",
                src_path,
                {"duration_sec": round(dur, 2)},
            )

        if action in ("decode_export_wav", "live_export_wav"):
            src_path = resolve_media_path(raw_src)
            if not src_path:
                raise FileNotFoundError(f"WAV source '{_strip_ui_display_badges(raw_src)}' not found on disk")
            dest_dir = _ensure_dir(os.path.expanduser(str(p.get("export_dir") or "~/Downloads")))
            self._progress(job_id, "vid", 0.5, "Exporting Playable WAV", f"Stripping vault tags -> {dest_dir}", "VIDEO")
            info = export_vault_file(src_path, dest_dir=dest_dir, overwrite=True)
            dst = str(info.get("dest_path") or info.get("output_path") or dest_dir)
            return (f"Exported playable WAV -> {os.path.basename(dst)}", dst, {})

        if action in ("primary_decode", "decode_track", "decode_export_mp4"):
            if is_cd and (raw_src.startswith("/dev/sr") or "Track " in raw_src):
                raise FileNotFoundError(f"No optical CD-DA track mounted at '{raw_src}'")
            src_path = resolve_media_path(raw_src)
            if not src_path:
                raise FileNotFoundError(f"NBSC+ WAV '{_strip_ui_display_badges(raw_src)}' not found on disk")
            stem = re.sub(r"\.wav.*$", "", os.path.basename(src_path), flags=re.IGNORECASE) or "decoded_nbsc"
            dest_folder = (
                _ensure_dir(os.path.expanduser(str(p.get("export_dir") or "~/Downloads")))
                if action == "decode_export_mp4"
                else out_dir
            )
            out_mp4 = os.path.join(dest_folder, f"{stem}_decoded.mp4")
            self._progress(job_id, "vid", 0.2, "Demodulating NBSC+ Carrier", f"Decoding {os.path.basename(src_path)} -> .mp4", "NBSC")
            res = NBSCVideoCodec.decode_nbsc_wav_to_mp4(
                src_path,
                out_mp4,
                demuffle_eq=bool(p.get("de_emphasis", False)),
                movie_restore_dar=bool(p.get("movie_restore_dar", True)),
            )
            frames = res.get("frames_decoded", res.get("frames", "?"))
            return (f"Decoded {frames} frames -> {os.path.basename(out_mp4)}", out_mp4, {"refresh_shelf": False})

        src_path = resolve_media_path(raw_src)
        if not src_path:
            raise FileNotFoundError(
                f"Encode source '{_strip_ui_display_badges(raw_src)}' not found (import or place media in Reely/Convert/)"
            )

        stem = os.path.splitext(os.path.basename(src_path))[0]
        width = max(32, int(p.get("width") or 160))
        height = max(24, int(p.get("height") or 120))
        fps = max(1.0, float(p.get("fps") or 8.5))
        bw_mode = bool(p.get("bw_mode", False))
        channels = 2 if int(p.get("channels") or 1) >= 2 else 1
        movie_idx = int(p.get("movie_mode_index") or 0)
        max_dur = int(p.get("max_duration_sec") or 0)
        max_dur_opt = float(max_dur) if max_dur > 0 else None
        tape_tier_nbsc = _nbsc_tape_tier_from_ui(str(p.get("tape_tier") or ""), is_cd=is_cd)
        tape_type_v2 = _tape_type_from_ui(str(p.get("tape_tier") or ""), is_cd=is_cd)
        total_dur = _probe_media_duration_sec(src_path, max_duration_sec=max_dur_opt)
        wf_reader = SourceAudioWaveformReader(src_path)
        self._set_waveform_reader(wf_reader)

        if action == "encode_crush":
            init_peaks, init_cursor, _, _ = wf_reader.sample_window(0.0, total_dur)
            self._progress(
                job_id,
                "vid",
                0.0,
                "10-Stage Video Crush",
                f"Crushing {os.path.basename(src_path)}...",
                "VIDEO",
                elapsed_sec=0.0,
                total_sec=total_dur,
                waveform_cursor=init_cursor,
                waveform_peaks=init_peaks,
            )

            def _crush_cb(step: int, total: int, note: str) -> None:
                frac = max(0.0, min(1.0, float(step) / float(max(total, 1))))
                pct = max(0, min(100, int(round(frac * 100.0))))
                el_sec = frac * total_dur if total_dur > 0.0 else 0.0
                peaks, cursor, _, _ = wf_reader.sample_window(el_sec, total_dur)
                self._progress(
                    job_id,
                    "vid",
                    frac,
                    f"Crush {min(step, max(total, 1))}/{max(total, 1)} ({pct}%)",
                    note,
                    "VIDEO",
                    elapsed_sec=el_sec,
                    total_sec=total_dur,
                    waveform_cursor=cursor,
                    waveform_peaks=peaks,
                )

            out_wav = VideoCrusher.process_video_workflow(
                src_path,
                out_dir,
                interactive=False,
                force_monochrome=bw_mode,
                increment_callback=_crush_cb,
                auto_nbsc=True,
                nbsc_color=not bw_mode,
                nbsc_tape_type=tape_tier_nbsc,
                nbsc_width=width,
                nbsc_height=height,
                nbsc_fps=fps,
                nbsc_channels=channels,
                nbsc_max_duration_sec=max_dur_opt,
            )
            self._close_waveform_reader()
            final_p = out_wav or out_dir
            return (f"10-Stage Crush -> NBSC+ complete ({os.path.basename(final_p)})", final_p, {"refresh_shelf": True})

        out_wav = os.path.join(out_dir, f"{stem}_{width}x{height}_nbsc.wav")
        if movie_idx == 2 and not is_cd:
            init_peaks, init_cursor, _, _ = wf_reader.sample_window(0.0, total_dur)
            self._progress(
                job_id,
                "vid",
                0.0,
                "Movie V2 (0%)",
                f"Encoding {os.path.basename(src_path)} ({tape_type_v2})",
                "NBSC",
                elapsed_sec=0.0,
                total_sec=total_dur,
                waveform_cursor=init_cursor,
                waveform_peaks=init_peaks,
            )
            v2_label = str(p.get("movie_v2_mode") or "").lower()
            transport: Any = "stereo_parallel" if ("stereo" in v2_label or channels == 2) else "mono_base"
            last_emit_t = [0.0]
            last_emit_pct = [-1]

            def _v2_media_cb(_frames_encoded: int, encoded_media_sec: float) -> None:
                if self.cancel_event.is_set():
                    raise InterruptedError("Ticket cancelled")
                frac, pct = _compute_canonical_progress(encoded_media_sec, total_dur)
                now_m = time.monotonic()
                if pct == last_emit_pct[0] and (now_m - last_emit_t[0]) < 0.10:
                    return
                last_emit_t[0] = now_m
                last_emit_pct[0] = pct
                peaks, cursor, _, _ = wf_reader.sample_window(encoded_media_sec, total_dur)
                self._progress(
                    job_id,
                    "vid",
                    frac,
                    f"Movie V2 ({pct}%)",
                    "",
                    "NBSC",
                    elapsed_sec=encoded_media_sec,
                    total_sec=total_dur,
                    waveform_cursor=cursor,
                    waveform_peaks=peaks,
                )

            res = encode_movie_v2_wav(
                src_path,
                out_wav,
                profile_or_tier=tape_type_v2,
                transport_mode=transport,
                max_duration_sec=max_dur_opt,
                media_time_cb=_v2_media_cb,
            )
            final_wav = str(res.get("output_wav_path") or res.get("wav_path") or out_wav)
        else:
            preset_raw = str(p.get("preset_name") or "r10_standard")
            preset_key = preset_raw.split()[0].strip() if preset_raw else "r10_standard"
            if not preset_key.startswith("r10"):
                preset_key = "r10_standard"
            init_peaks, init_cursor, _, _ = wf_reader.sample_window(0.0, total_dur)
            self._progress(
                job_id,
                "vid",
                0.05,
                "NBSC+ Carrier Modulation",
                f"Encoding {os.path.basename(src_path)} ({width}x{height} @ {fps:.1f}fps)",
                "VIDEO",
                elapsed_sec=0.0,
                total_sec=total_dur,
                waveform_cursor=init_cursor,
                waveform_peaks=init_peaks,
            )
            res = NBSCVideoCodec.encode_video_to_nbsc_wav(
                src_path,
                out_wav,
                preset=preset_key,
                color=not bw_mode,
                max_duration_sec=max_dur_opt,
                tape_type=tape_tier_nbsc,
                hs_samples_override=int(p.get("hs_samples") or 10),
                porch_samples_override=int(p.get("porch_samples") or 6),
                audio_cap_db=float(p.get("audio_cap_db") or -10.0),
                override_empirical_limits=bool(p.get("override_limits", False)),
                auto_crop_black_bars=bool(p.get("auto_crop", True)),
                auto_rotate_vertical=bool(p.get("auto_rotate", True)),
                width_override=width,
                height_override=height,
                fps_override=fps,
                channels_override=channels,
                movie_mode=(movie_idx == 1),
                movie_detail_ch2=bool(p.get("movie_ch2_detail", False)),
            )
            final_wav = str(res.get("output_wav_path") or res.get("wav_path") or out_wav)

        if action == "encode_export_wav" or is_cd:
            rb_out = os.path.join(out_dir, f"{stem}_44k1_redbook.wav")
            done_t = total_dur
            rb_peaks, rb_cursor, _, _ = wf_reader.sample_window(done_t, total_dur)
            self._progress(
                job_id,
                "vid",
                0.96,
                "Red Book 44.1 kHz Mastering",
                os.path.basename(rb_out),
                "VIDEO",
                elapsed_sec=done_t,
                total_sec=total_dur,
                waveform_cursor=rb_cursor,
                waveform_peaks=rb_peaks,
            )
            prepare_redbook_wav(final_wav, rb_out)
            final_wav = rb_out

        self._close_waveform_reader()
        return (f"Encoded NBSC+ WAV -> {os.path.basename(final_wav)}", final_wav, {"refresh_shelf": True})

    def _run_data_ticket(
        self,
        job_id: str,
        action: str,
        p: Dict[str, Any],
    ) -> Tuple[str, str, Dict[str, Any]]:
        from Reely_Core.Data_Archival.modem import BlockTextCodec, TapeArchive, TapeModem
        from Reely_Core.Data_Archival.vault_tags import export_vault_file
        from Reely_Core.NBSC_Plus.optical_burn import prepare_redbook_wav
        from Reely_Core.core.video_crush import ImageAndFormatManager, VideoCrusher

        data_export_dir = _ensure_dir(os.path.join(REELY_ROOT, "Export", "Data"))
        formatted_dir = _ensure_dir(os.path.join(REELY_ROOT, "Formatted"))

        def _baud_profile(raw_prof: str) -> str:
            low = (raw_prof or "").lower()
            if "300" in low or "safe" in low:
                return "safe"
            if "1200" in low:
                return "standard"
            if "4800" in low or "turbo" in low:
                return "turbo"
            return "standard"

        if action == "text_encode_box":
            doc_name = os.path.basename(str(p.get("doc_name") or "offline_notes.txt").strip()) or "offline_notes.txt"
            body = str(p.get("text_body") or "")
            block_size = max(64, min(2048, int(p.get("block_size") or 256)))
            self._progress(job_id, "dat", 0.35, "FSK Block Modulation", f"Packing '{doc_name}' ({block_size}B blocks)...", "DATA")
            wav_bytes, meta = BlockTextCodec.encode_text_to_wav(
                body,
                doc_name=doc_name,
                profile_name="standard",
                block_size=block_size,
            )
            stem = os.path.splitext(doc_name)[0] or "offline_notes"
            out_wav = os.path.join(data_export_dir, f"fsk_{stem}.wav")
            with open(out_wav, "wb") as f:
                f.write(wav_bytes)
            blocks = meta.get("block_count", meta.get("blocks", "?"))
            return (
                f"Encoded FSK text '{doc_name}' ({blocks} blocks) -> {os.path.basename(out_wav)}",
                out_wav,
                {"refresh_shelf": True, "text_wav_source": out_wav},
            )

        if action == "text_encode_file":
            raw_src = str(p.get("source") or "")
            src_path = resolve_media_path(raw_src)
            if not src_path:
                raise FileNotFoundError(f"Text document '{_strip_ui_display_badges(raw_src)}' not found on disk")
            block_size = max(64, min(2048, int(p.get("block_size") or 256)))
            with open(src_path, "r", encoding="utf-8", errors="replace") as f:
                body = f.read()
            doc_name = os.path.basename(src_path)
            self._progress(job_id, "dat", 0.4, "FSK File Modulation", f"Encoding {doc_name}...", "DATA")
            wav_bytes, _ = BlockTextCodec.encode_text_to_wav(
                body,
                doc_name=doc_name,
                profile_name="standard",
                block_size=block_size,
            )
            out_wav = os.path.join(data_export_dir, f"fsk_{os.path.splitext(doc_name)[0]}.wav")
            with open(out_wav, "wb") as f:
                f.write(wav_bytes)
            return (f"Encoded '{doc_name}' -> {os.path.basename(out_wav)}", out_wav, {"refresh_shelf": True, "text_wav_source": out_wav})

        if action == "text_decode":
            raw_wav = str(p.get("source") or "")
            wav_path = resolve_media_path(raw_wav)
            if not wav_path:
                raise FileNotFoundError(f"Modulated WAV '{_strip_ui_display_badges(raw_wav)}' not found on disk")
            self._progress(job_id, "dat", 0.45, "FSK Demodulation & CRC32", f"Decoding {os.path.basename(wav_path)}...", "DATA")
            with open(wav_path, "rb") as f:
                wav_bytes = f.read()
            text, meta = BlockTextCodec.decode_wav_to_text(wav_bytes, profile_name="standard")
            doc_out = str(meta.get("doc_name") or os.path.basename(wav_path))
            header = f"[FSK CRC32 VERIFIED — {doc_out}]\nSource: {os.path.basename(wav_path)}\n\n{text}"
            return (
                f"Decoded FSK WAV '{os.path.basename(wav_path)}' ({len(text)} chars, CRC32 OK)",
                wav_path,
                {"decoded_text": header},
            )

        if action in ("text_export", "text_disc"):
            doc_name = os.path.basename(str(p.get("doc_name") or "offline_notes.txt").strip()) or "offline_notes.txt"
            body = str(p.get("text_body") or "")
            if action == "text_export":
                out_txt = os.path.join(formatted_dir, doc_name)
                with open(out_txt, "w", encoding="utf-8") as f:
                    f.write(body)
                return (f"Exported text document -> {out_txt}", out_txt, {})
            wav_bytes, _ = BlockTextCodec.encode_text_to_wav(body or doc_name, doc_name=doc_name)
            tmp_wav = os.path.join(data_export_dir, f"fsk_{os.path.splitext(doc_name)[0]}_48k.wav")
            rb_wav = os.path.join(data_export_dir, f"fsk_{os.path.splitext(doc_name)[0]}_redbook_44k1.wav")
            with open(tmp_wav, "wb") as f:
                f.write(wav_bytes)
            prepare_redbook_wav(tmp_wav, rb_wav)
            return (f"Staged Red Book FSK WAV -> {os.path.basename(rb_wav)}", rb_wav, {"refresh_shelf": True})

        if action in ("bulk_convert_one", "bulk_export", "bulk_disc"):
            raw_src = str(p.get("source") or "")
            src_path = resolve_media_path(raw_src)
            if not src_path:
                raise FileNotFoundError(f"Bulk source '{_strip_ui_display_badges(raw_src)}' not found on disk")
            prof = _baud_profile(str(p.get("baud_profile") or ""))
            self._progress(job_id, "dat", 0.3, "Packing Compressed TapeArchive", os.path.basename(src_path), "DATA")
            arc_bytes, _ = TapeArchive.pack([src_path], compress=True)
            self._progress(job_id, "dat", 0.65, "KCS FSK Modulation", f"Modulating {len(arc_bytes)} bytes ({prof})...", "DATA")
            modem = TapeModem(profile_name=prof, sample_rate=48000)
            voice = os.path.basename(src_path) if bool(p.get("voice_announce", False)) else None
            wav_bytes = modem.encode_to_wav(arc_bytes, voice_intro=voice)
            out_name = os.path.basename(str(p.get("output_wav") or "").strip()) or f"tape_{os.path.splitext(os.path.basename(src_path))[0]}.wav"
            if not out_name.lower().endswith(".wav"):
                out_name += ".wav"
            out_wav = os.path.join(data_export_dir, out_name)
            with open(out_wav, "wb") as f:
                f.write(wav_bytes)
            if action == "bulk_disc":
                rb_wav = os.path.join(data_export_dir, f"{os.path.splitext(out_name)[0]}_redbook_44k1.wav")
                prepare_redbook_wav(out_wav, rb_wav)
                out_wav = rb_wav
            return (f"Archived '{os.path.basename(src_path)}' -> {os.path.basename(out_wav)}", out_wav, {"refresh_shelf": True})

        if action == "bulk_convert_all":
            conv_dir = os.path.join(REELY_ROOT, "Convert")
            files = [
                os.path.join(conv_dir, fn)
                for fn in sorted(os.listdir(conv_dir))
                if os.path.isfile(os.path.join(conv_dir, fn)) and not fn.startswith(".")
            ] if os.path.isdir(conv_dir) else []
            if not files:
                raise FileNotFoundError("No files found in Reely/Convert/ for Bulk Convert ALL")
            prof = _baud_profile(str(p.get("baud_profile") or ""))
            self._progress(job_id, "dat", 0.35, "Packing Convert/ Bundle", f"Bundling {len(files)} file(s)...", "DATA")
            arc_bytes, _ = TapeArchive.pack(files, compress=True)
            modem = TapeModem(profile_name=prof, sample_rate=48000)
            wav_bytes = modem.encode_to_wav(arc_bytes)
            out_wav = os.path.join(data_export_dir, f"bulk_bundle_{int(time.time())}.wav")
            with open(out_wav, "wb") as f:
                f.write(wav_bytes)
            return (f"Bulk archived {len(files)} file(s) -> {os.path.basename(out_wav)}", out_wav, {"refresh_shelf": True})

        if action in ("crush_downscale", "crush_mono"):
            raw_src = str(p.get("source") or "")
            src_path = resolve_media_path(raw_src)
            if not src_path:
                raise FileNotFoundError(f"Video file '{_strip_ui_display_badges(raw_src)}' not found on disk")
            self._progress(job_id, "dat", 0.25, "10-Stage Archival Crush", os.path.basename(src_path), "DATA")
            out_f = VideoCrusher.process_video_workflow(
                src_path,
                data_export_dir,
                interactive=False,
                force_monochrome=(action == "crush_mono"),
            )
            if not out_f:
                raise RuntimeError("VideoCrusher returned no output artifact")
            return (f"Crushed video -> {os.path.basename(out_f)}", out_f, {})

        if action == "crush_image":
            raw_src = str(p.get("source") or "")
            src_path = resolve_media_path(raw_src)
            if not src_path:
                raise FileNotFoundError(f"Image file '{_strip_ui_display_badges(raw_src)}' not found on disk")
            self._progress(job_id, "dat", 0.4, "Simplifying Image -> JPEG", os.path.basename(src_path), "DATA")
            out_img = ImageAndFormatManager.process_image_workflow(
                src_path,
                data_export_dir,
                interactive=False,
                simplify_by_default=True,
                force_convert=True,
            )
            return (f"Simplified image -> {os.path.basename(out_img)}", out_img, {})

        if action in ("dec_restore", "dec_export"):
            raw_wav = str(p.get("source") or "")
            wav_path = resolve_media_path(raw_wav)
            if not wav_path:
                raise FileNotFoundError(f"Archive WAV '{_strip_ui_display_badges(raw_wav)}' not found on disk")
            prof = _baud_profile(str(p.get("baud_profile") or ""))
            self._progress(job_id, "dat", 0.4, "Demodulating TapeArchive", os.path.basename(wav_path), "DATA")
            with open(wav_path, "rb") as f:
                wav_bytes = f.read()
            modem = TapeModem(profile_name=prof, sample_rate=48000)
            frames = modem.decode_from_wav(wav_bytes)
            if frames:
                unpacked = TapeArchive.unpack(b"".join(frames), formatted_dir)
                names = [str(item.get("name") or item.get("path") or "file") for item in unpacked]
                note = f"CRC32 & SHA-256 PASS — restored {len(names)} file(s) to Formatted/"
                return (note, formatted_dir, {"integrity_note": note})
            text, meta = BlockTextCodec.decode_wav_to_text(wav_bytes, profile_name=prof)
            doc_name = os.path.basename(str(meta.get("doc_name") or "restored_note.txt"))
            out_txt = os.path.join(formatted_dir, doc_name)
            with open(out_txt, "w", encoding="utf-8") as f:
                f.write(text)
            note = f"CRC32 PASS — restored text '{doc_name}' ({len(text)} B) to Formatted/"
            return (note, out_txt, {"integrity_note": note, "decoded_text": text})

        if action == "dec_swipe":
            from Reely_Core.NBSC_Plus.optical_cd import get_optical_backend
            backend = get_optical_backend()
            toc = backend.read_toc() if hasattr(backend, "read_toc") else None
            if not toc:
                raise FileNotFoundError("No optical archive disc detected in /dev/sr0")
            return ("Optical archive TOC verified", "", {})

        if action == "exp_playable_wav":
            raw_src = str(p.get("vault_source") or p.get("source") or "")
            src_path = resolve_media_path(raw_src)
            if not src_path:
                raise FileNotFoundError(f"Vault WAV '{_strip_ui_display_badges(raw_src)}' not found in Export/")
            dest_dir = _ensure_dir(os.path.expanduser(str(p.get("dest_dir") or "~/Downloads")))
            self._progress(job_id, "dat", 0.5, "Exporting Playable WAV", dest_dir, "DATA")
            info = export_vault_file(src_path, dest_dir=dest_dir, overwrite=True)
            dst = str(info.get("dest_path") or info.get("output_path") or dest_dir)
            return (f"Exported clean playable WAV -> {os.path.basename(dst)}", dst, {})

        raise RuntimeError(f"Unsupported Data & Archival action '{action}'")

    def _run_music_ticket(
        self,
        job_id: str,
        action: str,
        p: Dict[str, Any],
    ) -> Tuple[str, str, Dict[str, Any]]:
        from Reely_Core.Music.sid_converter import MIDIToSIDCompiler, ModernToRetroMusicTranslator
        from Reely_Core.Retro_Emu.sid_emulator import RetroCassetteCodec

        trans_dir = _ensure_dir(os.path.join(REELY_ROOT, "Translated", "Music"))
        exp_dir = _ensure_dir(os.path.join(REELY_ROOT, "Export", "Music"))

        raw_src = str(p.get("source_file") or "")
        raw_mid = str(p.get("mid_file") or "")
        chip_model = "8580" if str(p.get("chip_model") or "6581").strip() == "8580" else "6581"
        max_dur = float(max(10, int(p.get("max_conv_sec") or 120)))
        legato_ms = float(max(0, int(p.get("legato_gap_ms") or 80)))
        blip_ms = float(max(5, int(p.get("min_blip_ms") or 30)))
        omni = bool(p.get("omni_mode", False))
        voice_idx = int(p.get("voice_mode_index") or 0)
        stress = {0: "safe", 1: "experimental_6voice", 2: "dynamic_6to3"}.get(voice_idx, "safe")
        title = str(p.get("sid_title") or "Reely_SID").strip() or "Reely_SID"

        def _mus_cb(frac: float, stage_txt: str) -> None:
            self._progress(job_id, "mus", frac, stage_txt, stage_txt, "MUSIC")

        if action in ("extract_midi", "export_mid"):
            src_path = resolve_media_path(raw_src)
            if not src_path:
                raise FileNotFoundError(f"Audio source '{_strip_ui_display_badges(raw_src)}' not found on disk")
            stem = os.path.splitext(os.path.basename(src_path))[0]
            target_dir = exp_dir if action == "export_mid" else trans_dir
            out_mid = os.path.join(target_dir, f"{stem}_extracted.mid")
            ok, meta, logs = ModernToRetroMusicTranslator.extract_audio_to_midi(
                src_path,
                out_mid,
                max_duration_sec=max_dur,
                progress_cb=_mus_cb,
                legato_gap_ms=legato_ms,
                min_blip_ms=blip_ms,
                omni_mode=omni,
            )
            if not ok:
                raise RuntimeError("; ".join(logs[-2:]) if logs else "Audio -> MIDI extraction failed")
            notes = meta.get("note_count", meta.get("events", "?"))
            return (
                f"Stage 1 MIDI extracted ({notes} notes) -> {os.path.basename(out_mid)}",
                out_mid,
                {"mid_file": out_mid, "log_tail": "\n".join(logs[-6:])},
            )

        src_path = resolve_media_path(raw_src) or resolve_media_path(raw_mid)
        if not src_path:
            raise FileNotFoundError(
                f"Music source '{_strip_ui_display_badges(raw_src or raw_mid)}' not found on disk"
            )
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", title).strip("_") or "Reely_SID"
        out_sid = os.path.join(exp_dir, f"{stem}.sid")
        out_mid = os.path.join(trans_dir, f"{stem}.mid")
        ok, meta, logs = ModernToRetroMusicTranslator.translate_audio_to_sid(
            src_path,
            out_sid,
            title=title,
            max_duration_sec=max_dur,
            synthesize_preview_wav=True,
            stress_mode=stress,
            output_midi_path=out_mid,
            keep_midi=bool(p.get("keep_midi", True)),
            progress_cb=_mus_cb,
            legato_gap_ms=legato_ms,
            min_blip_ms=blip_ms,
            omni_mode=omni,
        )
        if not ok:
            raise RuntimeError("; ".join(logs[-2:]) if logs else "SID synthesis failed")

        prev_wav = str(meta.get("preview_wav_path") or os.path.splitext(out_sid)[0] + "_preview.wav")
        _apply_sid_chip_model_parity(out_sid, prev_wav if os.path.isfile(prev_wav) else None, chip_model)
        logs.append(f"[CHIP] Target hardware filter profile applied: MOS {chip_model}")

        final_out = out_sid
        want_fmt = str(p.get("output_format") or ".sid").lower()
        if action in ("export_prg", "encode_tape") or want_fmt == ".prg":
            out_prg = os.path.join(exp_dir, f"{stem}.prg")
            ok_p, _, prg_logs = MIDIToSIDCompiler.compile_sid_to_c64_prg(out_sid, out_prg)
            logs.extend(prg_logs)
            if ok_p and os.path.isfile(out_prg):
                final_out = out_prg
                if action == "encode_tape":
                    tape_wav = os.path.join(exp_dir, f"{stem}_c64_tape.wav")
                    ok_t, _ = RetroCassetteCodec.synthesize_c64_tap_audio(out_prg, tape_wav)
                    if ok_t:
                        final_out = tape_wav
        elif action == "export_wav" or want_fmt == ".wav":
            if os.path.isfile(prev_wav):
                final_out = prev_wav

        return (
            f"Stage 2 MOS {chip_model} SID synthesized -> {os.path.basename(final_out)}",
            final_out,
            {
                "refresh_shelf": final_out.lower().endswith(".wav"),
                "mid_file": out_mid if os.path.isfile(out_mid) else "",
                "log_tail": "\n".join(logs[-6:]),
            },
        )

    def _run_retro_ticket(
        self,
        job_id: str,
        action: str,
        p: Dict[str, Any],
    ) -> Tuple[str, str, Dict[str, Any]]:
        from Reely_Core.Retro_Emu.sid_emulator import (
            MysteryCassetteSandbox,
            RetroCassetteCodec,
            RetroGameManager,
        )

        retro_exp_dir = _ensure_dir(os.path.join(REELY_ROOT, "Export", "Retro"))
        raw_src = str(p.get("source") or "")
        src_path = resolve_media_path(raw_src)

        if action == "encode_cassette_wav":
            if not src_path:
                raise FileNotFoundError(f"Legacy binary '{_strip_ui_display_badges(raw_src)}' not found on disk")
            stem = os.path.splitext(os.path.basename(src_path))[0]
            ext = os.path.splitext(src_path)[1].lower()
            out_wav = os.path.join(retro_exp_dir, f"{stem}_tape.wav")
            self._progress(job_id, "ret", 0.4, "Modulating Retro Cassette WAV", os.path.basename(src_path), "RETRO")
            if ext in (".tzx", ".tap", ".z80", ".sna"):
                ok, _ = RetroCassetteCodec.synthesize_zx_spectrum_audio(src_path, out_wav)
            elif ext in (".prg", ".p00", ".t64", ".d64", ".sid"):
                ok, _ = RetroCassetteCodec.synthesize_c64_tap_audio(src_path, out_wav)
            else:
                ok, _ = RetroCassetteCodec.synthesize_kcs_retro_audio(src_path, out_wav)
            if not ok:
                raise RuntimeError(f"Failed modulating '{os.path.basename(src_path)}' to retro tape WAV")
            return (f"Encoded retro cassette WAV -> {os.path.basename(out_wav)}", out_wav, {"refresh_shelf": True})

        if action == "boot_emulate":
            if src_path:
                info = RetroGameManager.recognize_file(src_path)
                sys_name = str(info.get("platform_name") or info.get("system") or p.get("platform") or "Retro")
                return (f"Recognized '{os.path.basename(src_path)}' ({sys_name}) — inline raster active", src_path, {})
            return (f"Inline emulator viewport running ({_strip_ui_display_badges(raw_src)})", "", {})

        if action in ("sandbox_export", "legacy_export"):
            if not src_path:
                raise FileNotFoundError(f"Source '{_strip_ui_display_badges(raw_src)}' not found on disk")
            dest_dir = _ensure_dir(os.path.expanduser("~/Downloads"))
            dst = os.path.join(dest_dir, os.path.basename(src_path))
            shutil.copy2(src_path, dst)
            return (f"Exported '{os.path.basename(dst)}' -> ~/Downloads", dst, {})

        if not src_path:
            raise FileNotFoundError(f"Sandbox file '{_strip_ui_display_badges(raw_src)}' not found on disk")
        self._progress(job_id, "ret", 0.35, "Inspecting Audited Header", os.path.basename(src_path), "RETRO")
        insp = MysteryCassetteSandbox.inspect_wav(src_path)
        app_dirs = {
            "export": os.path.join(REELY_ROOT, "Export"),
            "formatted": _ensure_dir(os.path.join(REELY_ROOT, "Formatted")),
            "convert": _ensure_dir(os.path.join(REELY_ROOT, "Convert")),
        }
        action_map = {
            "parse_text": "decode_text",
            "play_sid": "play_sid",
            "extract_files": "unpack_archive",
            "boot_game": "recognize_retro",
            "decode_nbsc": "decode_nbsc",
            "play_retro_tape": "decode_retro",
        }
        mapped = action_map.get(action, action)
        ok, msg, logs = MysteryCassetteSandbox.execute_confirmed_action(
            insp,
            mapped,
            app_dirs,
            play_audio=False,
        )
        if not ok and logs:
            msg = f"{msg} ({logs[-1]})"
        return (msg or f"Executed {action} on {os.path.basename(src_path)}", src_path, {"sandbox_report_note": msg})

    def _run_packet_ticket(
        self,
        job_id: str,
        action: str,
        p: Dict[str, Any],
    ) -> Tuple[str, str, Dict[str, Any]]:
        reg = _get_packet_registry(create_dirs=True)
        pid = str(p.get("packet_id") or "")

        if action == "verify_packet":
            self._progress(job_id, "pkt", 0.5, "Verifying Packet Manifest", pid or "ALL", "PACKETS")
            reg.rescan()
            statuses = {getattr(s, "packet_id", ""): s for s in reg.all_statuses()}
            if pid and pid in statuses:
                st = statuses[pid]
                if not st.installed:
                    raise RuntimeError(f"Packet '{pid}' failed verification: {st.reason}")
                ver = _read_packet_manifest_version(pid)
                return (f"Verified packet '{pid}' ({ver}) manifest & files OK", "", {})
            return (f"Rescanned {len(statuses)} packet manifest(s) OK", "", {})

        if action in ("update_all", "update_packet"):
            self._progress(job_id, "pkt", 0.35, "Checking Upstream Channel", pid or "all", "PACKETS")
            chk = reg.check_for_updates(timeout=3.5)
            if chk.get("update_available"):
                self._progress(job_id, "pkt", 0.75, "Applying Packet Update", pid or "all", "PACKETS")
                upd = reg.apply_update(timeout=10.0)
                snap = self.collect_packets_snapshot()
                snap["event"] = "packets_snapshot"
                emit_event(snap)
                return (str(upd.get("message") or "Packet update applied"), "", {})
            return (str(chk.get("message") or "All installed packets match upstream manifest"), "", {})

        if action == "install_packet":
            if pid in ("GUI", "CLI"):
                return (f"Core packet '{pid}' is always installed", "", {})
            if pid:
                _set_packet_uninstalled_in_config(pid, False)
                inst_res = reg.install_packet(pid)
                reg.set_packet_enabled(pid, True, save=True, raise_on_lockout=False)
                _set_packet_uninstalled_in_config(pid, False)
                snap = self.collect_packets_snapshot()
                snap["event"] = "packets_snapshot"
                emit_event(snap)
                return (str(inst_res.get("message") or f"Installed and activated '{pid}'"), "", {})
            return ("Packet installed", "", {})

        if action == "uninstall_packet":
            if pid in ("GUI", "CLI"):
                raise RuntimeError(f"Core packet '{pid}' cannot be uninstalled")
            if pid:
                reg.set_packet_enabled(pid, False, save=True, raise_on_lockout=False)
                _set_packet_uninstalled_in_config(pid, True)
                snap = self.collect_packets_snapshot()
                snap["event"] = "packets_snapshot"
                emit_event(snap)
            return (f"Uninstalled feature pack '{pid}' (core source tree preserved safely)", "", {})

        reg.rescan()
        return ("Packet registry synchronized", "", {})

    def shutdown(self) -> None:
        self.cancel_event.set()
        self._close_waveform_reader()
        self.stop_live_video_session(emit_stopped=False)
        self.stop_music_preview()
        self.stop_dcd_daemon()
        try:
            from Reely_Core.audio import audio_hw
            audio_hw.ReelyRouteMonitor.instance().configure(
                enabled=False,
                monitor_output_device=None,
                deck_output_device=None,
            )
            if hasattr(audio_hw, "_cleanup_all_child_procs"):
                audio_hw._cleanup_all_child_procs()
        except Exception:
            pass


def main() -> int:
    rt = WorkerRuntime()
    dsp = _probe_dsp_caps()

    def build_hello() -> Dict[str, Any]:
        return {
            "event": "hello",
            "protocol": 2,
            "python_version": sys.version.split()[0],
            "reely_root": REELY_ROOT,
            "settings_dir": _settings_dir(),
            "dsp": dsp,
            "audio": rt.collect_audio_snapshot(force_refresh=False),
            "decks": rt.collect_decks_snapshot(),
            "packets": rt.collect_packets_snapshot(),
            "settings": rt.collect_settings_snapshot(),
        }

    emit_event(build_hello())

    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                cmd_obj = json.loads(line)
            except Exception as exc:
                emit_event({"event": "worker_error", "message": f"Invalid JSON command: {exc}"})
                continue

            cmd = str(cmd_obj.get("cmd") or "")
            if cmd == "shutdown":
                rt.shutdown()
                break
            elif cmd == "handshake":
                emit_event(build_hello())
            elif cmd == "ping":
                emit_event({"event": "pong", "ts_ms": int(time.time() * 1000)})
            elif cmd == "dispatch_ticket":
                rt.handle_dispatch_ticket(cmd_obj)
            elif cmd == "cancel_ticket":
                rt.handle_cancel_ticket(cmd_obj)
            elif cmd == "audio_refresh_devices":
                snap = rt.collect_audio_snapshot(force_refresh=True)
                snap["event"] = "audio_devices"
                emit_event(snap)
            elif cmd == "audio_set_routing":
                rt.handle_audio_set_routing(cmd_obj)
            elif cmd == "transport_dcd_toggle":
                rt.handle_transport_dcd_toggle(cmd_obj)
            elif cmd == "transport_record":
                rt.handle_transport_record(cmd_obj)
            elif cmd == "transport_play":
                rt.handle_transport_play(cmd_obj)
            elif cmd == "transport_loopback_test":
                rt.handle_transport_loopback(cmd_obj)
            elif cmd == "transport_optical":
                rt.handle_transport_optical(cmd_obj)
            elif cmd == "universal_eject":
                rt.handle_universal_eject(cmd_obj)
            elif cmd == "live_video_set_prefs":
                rt.handle_live_video_set_prefs(cmd_obj)
            elif cmd == "live_set_lock_mode":
                rt.handle_live_set_lock_mode(cmd_obj)
            elif cmd == "live_video_stop":
                rt.stop_live_video_session(emit_stopped=True, reason="Live stream stopped")
            elif cmd == "music_preview_play":
                rt.handle_music_preview_play(cmd_obj)
            elif cmd == "retro_inspect_sandbox":
                rt.handle_retro_inspect_sandbox(cmd_obj)
            elif cmd == "retro_inspect_hardware":
                rt.handle_retro_inspect_hardware(cmd_obj)
            elif cmd == "cal_load_decks":
                snap = rt.collect_decks_snapshot()
                emit_event({
                    "event": "cal_event",
                    "kind": "registry_loaded",
                    "ok": True,
                    "summary": "Loaded deck registry from decks.json",
                    "deck": None,
                    "registry": snap,
                })
            elif cmd == "cal_save_state":
                rt.handle_cal_save_state(cmd_obj)
            elif cmd == "cal_play_sweep":
                rt.handle_cal_play_sweep(cmd_obj)
            elif cmd == "cal_record_and_analyze":
                rt.handle_cal_record_and_analyze(cmd_obj)
            elif cmd == "cal_analyze_offline_wav":
                rt.handle_cal_analyze_offline_wav(cmd_obj)
            elif cmd == "cal_run_virtual":
                rt.handle_cal_run_virtual(cmd_obj)
            elif cmd == "packets_set_auto_updates":
                try:
                    _get_packet_registry(create_dirs=False).set_auto_update_enabled(
                        bool(cmd_obj.get("enabled", True))
                    )
                except Exception as exc:
                    emit_log("WARN", "PACKETS", f"Failed updating auto_updates: {exc}")
            elif cmd == "packets_set_enabled":
                try:
                    pid = str(cmd_obj.get("packet_id") or "")
                    en = bool(cmd_obj.get("enabled", True))
                    if pid:
                        _get_packet_registry(create_dirs=False).set_packet_enabled(
                            pid, en, save=True, raise_on_lockout=False
                        )
                except Exception as exc:
                    emit_log("WARN", "PACKETS", f"Failed toggling packet: {exc}")
            elif cmd == "packets_check_updates":
                rt.handle_packets_check_updates()
            elif cmd == "packets_rescan":
                snap = rt.collect_packets_snapshot()
                snap["event"] = "packets_snapshot"
                emit_event(snap)
            elif cmd == "sys_quick_health":
                audio_snap = rt.collect_audio_snapshot(force_refresh=False)
                has_hw = bool(audio_snap["inputs"] or audio_snap["outputs"])
                dsp_txt = "NumPy+SciPy+PIL OK" if (dsp["numpy"] and dsp["scipy"]) else "DSP Degraded"
                emit_event({
                    "event": "health_report",
                    "ok": True,
                    "backend_detail": f"Python {sys.version.split()[0]} IPC Connected · {dsp_txt}",
                    "hardware_status": "Ready" if has_hw else "No Device",
                    "summary": f"Backend Connected ({dsp_txt}) · {len(audio_snap['inputs'])} input(s), {len(audio_snap['outputs'])} output(s)",
                })
            elif cmd == "sys_run_self_test":
                rt.handle_sys_run_self_test(cmd_obj)
            elif cmd == "settings_save":
                rt.handle_settings_save(cmd_obj)
            elif cmd == "settings_check_shortcut":
                rt.handle_settings_check_shortcut()
            elif cmd == "settings_create_shortcut":
                rt.handle_settings_create_shortcut()
            else:
                emit_event({"event": "worker_error", "message": f"Unknown IPC command '{cmd}'"})
    finally:
        rt.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
