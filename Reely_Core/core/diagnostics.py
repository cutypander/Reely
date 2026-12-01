"""Startup environment diagnostics, boot splash screens, and safe startup sequence."""

import array
from dataclasses import dataclass, field
import importlib
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import wave
from typing import Any, Callable, Dict, List, Optional, Tuple

from Reely_Core.core.paths import (
    PROJECT_ROOT,
    _ensure_user_site_packages,
    assets_dir_for,
    audio_config_path_for,
    core_workspace_dirs_for,
    decks_path_for,
    gui_settings_path_for,
    packet_config_path_for,
    settings_dir_for,
    workspace_dirs_for,
)
from Reely_Core.core.packet_registry import PacketRegistry

RED = "\033[91m"
RESET = "\033[0m"


# =====================================================================
# BOOT DIAGNOSTICS, SPLASH SCREENS & SAFE STARTUP PIPELINE
# =====================================================================


@dataclass
class StartupDiagnosticResult:
    """Structured report emitted by background startup environment diagnostics."""

    ok: bool
    warnings: List[str] = field(default_factory=list)
    fatal_errors: List[str] = field(default_factory=list)
    summary_lines: List[str] = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)
    failure_title: str = "Startup Environment Diagnostic Failed"

    def format_error_message(self) -> str:
        """Render a clean, actionable user-facing summary of errors and warnings."""
        lines: List[str] = [self.failure_title, "=" * 54]
        if self.fatal_errors:
            lines.append("\nCritical Issues Detected:")
            for idx, err in enumerate(self.fatal_errors, 1):
                lines.append(f"  {idx}. {err}")
        if self.warnings:
            lines.append("\nWarnings:")
            for w in self.warnings:
                lines.append(f"  • {w}")
        if self.summary_lines:
            lines.append("\nCompleted Checks:")
            for s in self.summary_lines[-8:]:
                lines.append(f"  {s}")
        return "\n".join(lines)


class StartupDiagnostics:
    """
    Runs progressive startup initialization checks in a background thread:
      1. Workspace directories & real R/W/Delete permission probing (`export/`, `logs/`, etc.)
      2. Heavy DSP dependency imports (`numpy`, `scipy`, `librosa`, `sid_converter`) + cache warmup
      3. External binary checks (`ffmpeg` & `ffprobe` in PATH + execution test)
      4. Audio subsystem & I/O stream accessibility (`sounddevice` cross-platform check with Linux CLI fallback + PCM WAV round-trip)
      5. JSON config & C64 SID LUT sanity validation
    """

    @staticmethod
    def _emit(
        progress_cb: Optional[Callable[[int, str, str], None]],
        pct: int,
        stage: str,
        detail: str = "",
        timeline: Optional[List[Tuple[float, str]]] = None,
        t0: float = 0.0,
    ) -> None:
        if timeline is not None:
            timeline.append((round((time.perf_counter() - t0) * 1000.0, 2), stage))
        if progress_cb is not None:
            try:
                progress_cb(int(max(0, min(100, pct))), stage, detail)
            except Exception:
                pass

    @classmethod
    def check_workspace_permissions(
        cls,
        root_dir: str,
        simulate_error: Optional[str] = None,
    ) -> Tuple[List[str], List[str], Dict[str, Any]]:
        """Create/validate required workspace dirs and verify read/write/delete access."""
        fatal: List[str] = []
        summary: List[str] = []
        checked: List[str] = []

        if simulate_error == "permission_denied":
            fatal.append(
                f"Workspace directory '{os.path.join(root_dir, 'Export')}' is not writable "
                "(simulated PermissionError: read-only or restricted storage)."
            )
            return fatal, summary, {"writable_dirs": checked, "simulated": True}

        registry = PacketRegistry(root_dir, create_dirs=False)
        required_dirs = [root_dir, *core_workspace_dirs_for(root_dir), *registry.active_workspace_dirs()]
        probe_dirs = [
            os.path.join(root_dir, "Export"),
            settings_dir_for(root_dir),
            os.path.join(root_dir, "Convert", "Loop_folder"),
            os.path.join(root_dir, "Formatted"),
        ]
        if registry.is_active("Music"):
            probe_dirs.append(os.path.join(root_dir, "Formatted", "Music"))
        for d in required_dirs:
            try:
                os.makedirs(d, exist_ok=True)
            except OSError as exc:
                fatal.append(f"Cannot create workspace directory '{d}': {exc}")

        payload = f"cassette-diag-{os.getpid()}-{threading.get_ident()}".encode("ascii")
        for d in probe_dirs:
            if not os.path.isdir(d):
                fatal.append(f"Missing workspace directory: '{d}'")
                continue
            probe_path = os.path.join(
                d, f".rw_probe_{os.getpid()}_{threading.get_ident()}.tmp"
            )
            try:
                with open(probe_path, "wb") as f:
                    f.write(payload)
                with open(probe_path, "rb") as f:
                    read_back = f.read()
                if read_back != payload:
                    fatal.append(f"Read-back integrity mismatch probing '{d}'.")
                else:
                    checked.append(d)
            except OSError as exc:
                fatal.append(f"Read/Write permission test failed in '{d}': {exc}")
            finally:
                try:
                    if os.path.exists(probe_path):
                        os.remove(probe_path)
                except OSError as exc:
                    fatal.append(f"Cannot clean up temporary file in '{d}': {exc}")

        if not fatal:
            summary.append(
                f"[PASS] Workspace R/W/Delete verified across {len(checked)} working folders (including export/)."
            )
        return fatal, summary, {"writable_dirs": checked}

    @classmethod
    def load_dsp_engine(
        cls,
        emit_fn: Callable[[int, str, str], None],
        simulate_error: Optional[str] = None,
        root_dir: Optional[str] = None,
    ) -> Tuple[List[str], List[str], List[str], Dict[str, Any]]:
        """Import heavy DSP/C64 libraries in the worker thread and warm LUT caches."""
        fatal: List[str] = []
        warnings: List[str] = []
        summary: List[str] = []
        versions: Dict[str, Any] = {}

        if simulate_error == "missing_dsp":
            fatal.append(
                "DSP Engine unavailable (simulated ImportError: numpy / scipy / librosa missing). "
                "Install DSP dependencies via pip or distro package manager."
            )
            return fatal, warnings, summary, versions

        _ensure_user_site_packages()

        # 1. Core required DSP engine: NumPy
        emit_fn(22, "Loading DSP Engine (NumPy kernels)...", "Importing numpy...")
        try:
            np_mod = importlib.import_module("numpy")
            versions["numpy"] = getattr(np_mod, "__version__", "loaded")
        except Exception as exc:
            fatal.append(f"Failed to load required DSP dependency 'numpy': {exc}")
            return fatal, warnings, summary, versions

        # 2. Optional DSP accelerators (automatically use built-in NumPy kernels when absent)
        optional_steps = (
            (28, "Loading DSP Engine (SciPy filters & FFT)...", "scipy.signal", "scipy"),
            (35, "Loading DSP Engine (CQT & HPSS audio kernels)...", "librosa", "librosa"),
        )
        for pct, label, mod_name, root_mod_name in optional_steps:
            emit_fn(pct, label, f"Checking {mod_name}...")
            try:
                importlib.import_module(mod_name)
                mod_obj = importlib.import_module(root_mod_name)
                versions[root_mod_name] = getattr(mod_obj, "__version__", "loaded")
            except Exception:
                versions[root_mod_name] = "numpy-native"

        emit_fn(40, "Loading Cassette & SID Engine Modules...", "Warming application backends...")
        try:
            from Reely_Core.core.app import _ensure_backend_loaded

            eff_root = root_dir or PROJECT_ROOT
            registry = PacketRegistry(eff_root, create_dirs=False)
            _ensure_backend_loaded(
                progress_cb=lambda p, msg: emit_fn(p, "Loading DSP Engine...", msg),
                root_dir=eff_root,
                packet_registry=registry,
            )
            if registry.is_active("Music"):
                sid_mod = importlib.import_module("Reely_Core.Music.sid_converter")
                transcriber = getattr(sid_mod, "MIDITranscriber", None)
                if transcriber is not None and hasattr(transcriber, "warm_up_caches"):
                    emit_fn(55, "Loading DSP Engine (Warming SID & CQT LUTs)...", "Preparing C64 lookup caches...")
                    transcriber.warm_up_caches()
                lut = getattr(sid_mod, "C64_SID_FREQ_TABLE", {})
                missing_notes = [n for n in range(21, 109) if n not in lut]
                if missing_notes:
                    warnings.append(f"C64_SID_FREQ_TABLE missing notes: {missing_notes[:6]}")
                summary.append(
                    f"[PASS] DSP stack loaded (NumPy {versions.get('numpy', '?')}, "
                    f"SciPy {versions.get('scipy', '?')}, Librosa {versions.get('librosa', '?')}, "
                    f"C64 LUT={len(lut)} entries)."
                )
            else:
                versions["music_packet"] = "disabled" if registry.is_installed("Music") else "missing"
                summary.append(
                    f"[PASS] DSP stack loaded (NumPy {versions.get('numpy', '?')}, "
                    f"SciPy {versions.get('scipy', '?')}, Librosa {versions.get('librosa', '?')}; "
                    f"Music packet {'disabled' if registry.is_installed('Music') else 'not installed'} -- Reely-Lite mode)."
                )
        except Exception as exc:
            fatal.append(f"Failed initializing DSP/SID backend modules: {exc}")
        return fatal, warnings, summary, versions

    @classmethod
    def check_ffmpeg_dependencies(
        cls,
        simulate_error: Optional[str] = None,
    ) -> Tuple[List[str], List[str], List[str], Dict[str, Any]]:
        """Verify FFmpeg and FFprobe exist in PATH and execute cleanly."""
        fatal: List[str] = []
        warnings: List[str] = []
        summary: List[str] = []
        info: Dict[str, Any] = {}

        if simulate_error == "missing_ffmpeg":
            fatal.append(
                "FFmpeg was not found in system PATH (simulated failure).\n"
                "Install FFmpeg (Fedora/Bazzite: `sudo dnf install ffmpeg` or OS package, "
                "Ubuntu/Debian: `sudo apt install ffmpeg`) and relaunch."
            )
            return fatal, warnings, summary, info

        ffmpeg_bin = shutil.which("ffmpeg")
        ffprobe_bin = shutil.which("ffprobe")
        info["ffmpeg_path"] = ffmpeg_bin or ""
        info["ffprobe_path"] = ffprobe_bin or ""

        if not ffmpeg_bin:
            fatal.append(
                "Required tool 'ffmpeg' was not found in system PATH. "
                "Audio decoding, FLAC/MP3 conversion, and Video Crushing require FFmpeg."
            )
        else:
            try:
                proc = subprocess.run(
                    [ffmpeg_bin, "-version"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                first_line = (proc.stdout or proc.stderr or "").splitlines()[:1]
                ver_text = first_line[0].strip() if first_line else "ffmpeg present"
                info["ffmpeg_version"] = ver_text
                if proc.returncode != 0:
                    fatal.append(f"'ffmpeg -version' exited with code {proc.returncode}: {ver_text}")
                else:
                    summary.append(f"[PASS] FFmpeg verified: {ver_text}")
            except (OSError, subprocess.SubprocessError) as exc:
                fatal.append(f"Failed executing 'ffmpeg -version': {exc}")

        if not ffprobe_bin:
            warnings.append("'ffprobe' was not found in PATH; multi-stream audio probing uses fallback heuristics.")
        else:
            try:
                proc_p = subprocess.run(
                    [ffprobe_bin, "-version"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc_p.returncode != 0:
                    warnings.append(f"'ffprobe -version' returned non-zero status {proc_p.returncode}.")
                else:
                    info["ffprobe_ok"] = True
            except (OSError, subprocess.SubprocessError) as exc:
                warnings.append(f"Failed executing 'ffprobe -version': {exc}")

        return fatal, warnings, summary, info

    @classmethod
    def check_audio_environment(
        cls,
        simulate_error: Optional[str] = None,
        *,
        platform_name: Optional[str] = None,
    ) -> Tuple[List[str], List[str], List[str], Dict[str, Any]]:
        """
        Verify cross-platform audio accessibility via `sounddevice` (checking
        accessible input & output devices), falling back to Linux CLI tools
        (`pactl`, `pw-play`/`paplay`/`aplay`, `pw-record`/`parecord`/`arecord`)
        only on Linux when `sounddevice` is unavailable, plus PCM WAV stream validation.
        """
        fatal: List[str] = []
        warnings: List[str] = []
        summary: List[str] = []
        plat = (platform_name or sys.platform).lower()
        info: Dict[str, Any] = {
            "backend": "none",
            "sounddevice_ok": False,
            "sounddevice_error": None,
            "input_devices": 0,
            "output_devices": 0,
            "pactl_ok": False,
            "sinks": 0,
            "sources": 0,
            "playback_tools": [],
            "record_tools": [],
            "pcm_stream_ok": False,
        }

        if simulate_error == "audio_io":
            fatal.append(
                "Audio I/O environment unreachable (simulated audio disconnect: "
                "no active playback outputs or capture inputs accessible)."
            )
            return fatal, warnings, summary, info

        # In-memory 48 kHz mono PCM WAV stream write + read verification
        try:
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(48000)
                wf.writeframes(array.array("h", [0] * 480).tobytes())
            buf.seek(0)
            with wave.open(buf, "rb") as rf:
                if rf.getframerate() == 48000 and rf.getnframes() == 480:
                    info["pcm_stream_ok"] = True
        except Exception as exc:
            fatal.append(f"In-memory PCM WAV stream validation failed: {exc}")

        # 1. Primary cross-platform backend: sounddevice (PortAudio)
        sd_mod = None
        sd_err: Optional[str] = None
        try:
            import sounddevice as sd_mod  # type: ignore
        except Exception as exc:
            sd_mod = None
            sd_err = str(exc)
            info["sounddevice_error"] = sd_err

        if sd_mod is not None:
            try:
                devices = list(sd_mod.query_devices())
                n_in = sum(1 for d in devices if int(d.get("max_input_channels", 0) or 0) > 0)
                n_out = sum(1 for d in devices if int(d.get("max_output_channels", 0) or 0) > 0)
                info["sounddevice_ok"] = True
                info["backend"] = "sounddevice"
                info["input_devices"] = n_in
                info["output_devices"] = n_out
                info["sources"] = n_in
                info["sinks"] = n_out

                if n_out == 0 and n_in == 0:
                    fatal.append(
                        "No accessible audio output or input devices found via `sounddevice`. "
                        "Connect/enable an audio output and input device, then retry."
                    )
                elif n_out == 0:
                    fatal.append(
                        "No accessible audio output devices found via `sounddevice`."
                    )
                else:
                    if n_in == 0:
                        warnings.append(
                            "No accessible audio input devices found via `sounddevice`; "
                            "cassette recording requires an input device."
                        )
                    summary.append(
                        f"[PASS] Audio environment checked (Backend=sounddevice, "
                        f"Outputs={n_out}, Inputs={n_in}, PCM={'OK' if info['pcm_stream_ok'] else 'ERR'})."
                    )
                return fatal, warnings, summary, info
            except Exception as exc:
                sd_err = str(exc)
                info["sounddevice_error"] = sd_err

        # 2. Linux-only CLI fallback if sounddevice is missing or failed to query PortAudio
        if plat.startswith("linux"):
            play_tools = [t for t in ("pw-play", "paplay", "aplay") if shutil.which(t)]
            rec_tools = [t for t in ("pw-record", "parecord", "arecord") if shutil.which(t)]
            info["playback_tools"] = play_tools
            info["record_tools"] = rec_tools

            pactl_bin = shutil.which("pactl")
            if pactl_bin:
                try:
                    p_info = subprocess.run([pactl_bin, "info"], capture_output=True, text=True, timeout=4)
                    if p_info.returncode == 0:
                        info["pactl_ok"] = True
                        p_sinks = subprocess.run([pactl_bin, "list", "short", "sinks"], capture_output=True, text=True, timeout=4)
                        p_srcs = subprocess.run([pactl_bin, "list", "short", "sources"], capture_output=True, text=True, timeout=4)
                        sinks = [ln for ln in (p_sinks.stdout or "").splitlines() if ln.strip()]
                        srcs = [ln for ln in (p_srcs.stdout or "").splitlines() if ln.strip()]
                        info["sinks"] = len(sinks)
                        info["sources"] = len(srcs)
                        info["output_devices"] = len(sinks)
                        info["input_devices"] = len(srcs)
                except (OSError, subprocess.SubprocessError) as exc:
                    warnings.append(f"PipeWire/PulseAudio query issue (`pactl`): {exc}")

            if not play_tools and not rec_tools and not info["pactl_ok"]:
                fatal.append(
                    "No accessible audio backend found. Install the recommended cross-platform "
                    "package (`pip install sounddevice`) or ensure PipeWire/PulseAudio tools are available."
                )
            elif info["pactl_ok"] and info["sinks"] == 0 and not play_tools:
                fatal.append("Audio daemon is running but reports 0 output sinks and no fallback player.")
            else:
                info["backend"] = "linux_cli_fallback"
                warnings.append(
                    "Python package `sounddevice` not active; using Linux CLI audio fallback "
                    "(install with: pip install sounddevice)."
                )
                if not play_tools:
                    warnings.append("No native playback binary (`pw-play`/`paplay`/`aplay`) detected in PATH.")
                if not rec_tools:
                    warnings.append("No native recording binary (`pw-record`/`parecord`/`arecord`) detected in PATH.")
                if info["pactl_ok"] and info["sources"] == 0:
                    warnings.append("No active audio capture sources detected; cassette deck recording may require input routing.")
                summary.append(
                    f"[PASS] Audio environment checked (Backend=linux_cli_fallback, "
                    f"Sinks={info['sinks']}, Sources={info['sources']}, Players={play_tools or ['none']}, PCM=OK)."
                )
            return fatal, warnings, summary, info

        # 3. Non-Linux (Windows / macOS): require sounddevice cleanly without checking Linux CLI binaries
        fatal.append(
            f"Cross-platform audio backend `sounddevice` is unavailable"
            f"{f' ({sd_err})' if sd_err else ''}. "
            "Install it with: pip install sounddevice"
        )
        return fatal, warnings, summary, info

    @classmethod
    def check_configs_and_tables(cls, root_dir: str) -> Tuple[List[str], List[str]]:
        """Validate saved JSON settings files non-destructively (warn instead of crashing)."""
        warnings: List[str] = []
        summary: List[str] = []
        valid_files = 0
        config_candidates = (
            ("Reely_Core/User_data/Settings and affiliate/gui_settings.json", gui_settings_path_for(root_dir)),
            ("Reely_Core/User_data/Settings and affiliate/packet_config.json", packet_config_path_for(root_dir)),
            ("Reely_Core/User_data/Settings and affiliate/audio_config.json", audio_config_path_for(root_dir)),
            ("Reely_Core/User_data/Decks and affiliate/decks.json", decks_path_for(root_dir)),
        )
        for rel, full in config_candidates:
            if not os.path.isfile(full):
                continue
            try:
                with open(full, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    warnings.append(f"Config '{rel}' is not a JSON object; defaults will be used.")
                else:
                    valid_files += 1
            except Exception as exc:
                warnings.append(f"Config '{rel}' contains invalid JSON ({exc}); defaults will be used.")
        summary.append(f"[PASS] JSON configuration check complete ({valid_files} config file(s) validated).")
        return warnings, summary

    @classmethod
    def run_all(
        cls,
        root_dir: str,
        progress_cb: Optional[Callable[[int, str, str], None]] = None,
        simulate_error: Optional[str] = None,
    ) -> StartupDiagnosticResult:
        """Execute all startup phases sequentially inside the background loader thread."""
        t0 = time.perf_counter()
        timeline: List[Tuple[float, str]] = []
        fatal: List[str] = []
        warnings: List[str] = []
        summary: List[str] = []
        details: Dict[str, Any] = {
            "worker_thread_name": threading.current_thread().name,
            "is_main_thread": threading.current_thread() is threading.main_thread(),
            "boot_timeline": timeline,
        }

        def emit(pct: int, stage: str, detail: str = "") -> None:
            cls._emit(progress_cb, pct, stage, detail, timeline=timeline, t0=t0)

        try:
            emit(8, "Initializing UI & Workspace...", "Probing directory read/write permissions...")
            f_ws, s_ws, d_ws = cls.check_workspace_permissions(root_dir, simulate_error=simulate_error)
            fatal.extend(f_ws)
            summary.extend(s_ws)
            details["workspace"] = d_ws

            emit(20, "Loading DSP Engine...", "Importing NumPy, SciPy, Librosa & SID compiler...")
            f_dsp, w_dsp, s_dsp, d_dsp = cls.load_dsp_engine(
                emit, simulate_error=simulate_error, root_dir=root_dir
            )
            fatal.extend(f_dsp)
            warnings.extend(w_dsp)
            summary.extend(s_dsp)
            details["dsp"] = d_dsp

            emit(60, "Verifying Dependencies...", "Checking FFmpeg / FFprobe executables...")
            f_ff, w_ff, s_ff, d_ff = cls.check_ffmpeg_dependencies(simulate_error=simulate_error)
            fatal.extend(f_ff)
            warnings.extend(w_ff)
            summary.extend(s_ff)
            details["ffmpeg"] = d_ff

            emit(78, "Verifying Audio Environment...", "Inspecting sounddevice endpoints & PCM audio stream...")
            f_aud, w_aud, s_aud, d_aud = cls.check_audio_environment(simulate_error=simulate_error)
            fatal.extend(f_aud)
            warnings.extend(w_aud)
            summary.extend(s_aud)
            details["audio"] = d_aud

            emit(92, "Finalizing Environment Checks...", "Validating configuration files & profiles...")
            w_cfg, s_cfg = cls.check_configs_and_tables(root_dir)
            warnings.extend(w_cfg)
            summary.extend(s_cfg)

            details["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            if fatal:
                emit(100, "Startup Check Detected Issues", f"{len(fatal)} issue(s) require attention")
                return StartupDiagnosticResult(
                    ok=False,
                    warnings=warnings,
                    fatal_errors=fatal,
                    summary_lines=summary,
                    details=details,
                )

            emit(100, "Startup Complete — Launching Interface...", "All systems nominal")
            return StartupDiagnosticResult(
                ok=True,
                warnings=warnings,
                fatal_errors=[],
                summary_lines=summary,
                details=details,
            )
        except Exception as exc:
            fatal.append(f"Unexpected startup diagnostic error: {exc}")
            details["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return StartupDiagnosticResult(
                ok=False,
                warnings=warnings,
                fatal_errors=fatal,
                summary_lines=summary,
                details=details,
            )


def _run_tkinter_splash(
    root_dir: str,
    dry_run: bool = False,
    simulate_error: Optional[str] = None,
) -> Tuple[str, StartupDiagnosticResult]:
    """
    Lightweight stdlib-only Tkinter Boot Splash Screen.
    Launches immediately before any DSP imports, pushes StartupDiagnostics onto a
    background daemon thread, marshals all UI updates via queue.Queue + root.after(),
    and displays a friendly inline Error / Safe Recovery dialog if checks fail.
    """
    import tkinter as tk
    from tkinter import ttk

    ui_queue: queue.Queue = queue.Queue()
    state: Dict[str, Any] = {
        "action": "exit",
        "result": StartupDiagnosticResult(ok=False, fatal_errors=["Splash aborted."]),
        "worker_running": False,
        "closed": False,
    }

    root = tk.Tk()
    root.title("Reely — Starting")
    root.configure(bg="#161618")
    root.resizable(False, False)

    win_w, win_h = 540, 340
    try:
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        x = max(0, (sw - win_w) // 2)
        y = max(0, (sh - win_h) // 2)
        root.geometry(f"{win_w}x{win_h}+{x}+{y}")
    except Exception:
        root.geometry(f"{win_w}x{win_h}")

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure(
        "Boot.Horizontal.TProgressbar",
        troughcolor="#1e1e22",
        background="#E62626",
        bordercolor="#261417",
        lightcolor="#dc2626",
        darkcolor="#8F1919",
    )

    container = tk.Frame(root, bg="#161618", padx=24, pady=20)
    container.pack(fill=tk.BOTH, expand=True)

    tk.Label(
        container,
        text="REELY",
        font=("TkDefaultFont", 14, "bold"),
        fg="#F5F5F7",
        bg="#161618",
        anchor="w",
    ).pack(fill=tk.X)

    tk.Label(
        container,
        text="Analog Tape Data, NBSC+ Video & Polyphonic MOS 6581 SID Suite",
        font=("TkDefaultFont", 9),
        fg="#9CA3AF",
        bg="#161618",
        anchor="w",
        pady=4,
    ).pack(fill=tk.X)

    status_var = tk.StringVar(value="Initializing UI...")
    detail_var = tk.StringVar(value="Preparing lightweight startup window...")
    pct_var = tk.DoubleVar(value=5.0)
    pct_text_var = tk.StringVar(value="5%")

    status_row = tk.Frame(container, bg="#0A0A0C", pady=8)
    status_row.pack(fill=tk.X)
    tk.Label(
        status_row,
        textvariable=status_var,
        font=("TkDefaultFont", 10, "bold"),
        fg="#F87171",
        bg="#0A0A0C",
        anchor="w",
    ).pack(side=tk.LEFT, fill=tk.X, expand=True)
    tk.Label(
        status_row,
        textvariable=pct_text_var,
        font=("TkDefaultFont", 10, "bold"),
        fg="#E4E4E7",
        bg="#0A0A0C",
        anchor="e",
    ).pack(side=tk.RIGHT)

    ttk.Progressbar(
        container,
        style="Boot.Horizontal.TProgressbar",
        orient=tk.HORIZONTAL,
        mode="determinate",
        maximum=100.0,
        variable=pct_var,
    ).pack(fill=tk.X, pady=(0, 6))

    tk.Label(
        container,
        textvariable=detail_var,
        font=("TkDefaultFont", 9),
        fg="#9CA3AF",
        bg="#0A0A0C",
        anchor="w",
    ).pack(fill=tk.X)

    error_frame = tk.Frame(
        container,
        bg="#1B0D10",
        highlightbackground="#DC2626",
        highlightthickness=1,
        padx=10,
        pady=8,
    )
    tk.Label(
        error_frame,
        text="Startup Diagnostic Error",
        font=("TkDefaultFont", 10, "bold"),
        fg="#FCA5A5",
        bg="#1B0D10",
        anchor="w",
    ).pack(fill=tk.X)

    error_text_var = tk.StringVar(value="")
    tk.Label(
        error_frame,
        textvariable=error_text_var,
        font=("TkDefaultFont", 8),
        fg="#FEE2E2",
        bg="#1B0D10",
        justify=tk.LEFT,
        anchor="nw",
        wraplength=468,
    ).pack(fill=tk.BOTH, expand=True, pady=(4, 8))

    btn_row = tk.Frame(error_frame, bg="#1B0D10")
    btn_row.pack(fill=tk.X)

    def _close_with(chosen_action: str) -> None:
        if state["closed"]:
            return
        state["action"] = chosen_action
        state["closed"] = True
        try:
            root.destroy()
        except Exception:
            pass

    def _start_worker(use_sim: Optional[str]) -> None:
        if state["worker_running"]:
            return
        state["worker_running"] = True
        try:
            error_frame.pack_forget()
        except Exception:
            pass
        status_var.set("Initializing UI...")
        detail_var.set("Starting background diagnostics...")
        pct_var.set(5.0)
        pct_text_var.set("5%")

        def worker() -> None:
            res = StartupDiagnostics.run_all(
                root_dir=root_dir,
                progress_cb=lambda p, st, det: ui_queue.put(("progress", p, st, det)),
                simulate_error=use_sim,
            )
            ui_queue.put(("done", res))

        threading.Thread(target=worker, daemon=True, name="BootSplashWorker").start()

    tk.Button(
        btn_row,
        text="Retry Checks",
        command=lambda: _start_worker(None),
        bg="#1F1F24",
        fg="#F5F5F7",
        relief=tk.FLAT,
        padx=10,
        pady=4,
    ).pack(side=tk.LEFT, padx=(0, 6))

    tk.Button(
        btn_row,
        text="Safe Recovery Mode",
        command=lambda: _close_with("recover"),
        bg="#991B1B",
        fg="#FFFFFF",
        relief=tk.FLAT,
        padx=10,
        pady=4,
    ).pack(side=tk.LEFT, padx=(0, 6))

    tk.Button(
        btn_row,
        text="Exit",
        command=lambda: _close_with("exit"),
        bg="#450A0A",
        fg="#FECACA",
        relief=tk.FLAT,
        padx=10,
        pady=4,
    ).pack(side=tk.RIGHT)

    root.protocol("WM_DELETE_WINDOW", lambda: _close_with("exit"))

    def poll_queue() -> None:
        if state["closed"]:
            return
        try:
            for _ in range(32):
                item = ui_queue.get_nowait()
                kind = item[0]
                if kind == "progress":
                    _, pct, st, det = item
                    pct_var.set(float(pct))
                    pct_text_var.set(f"{int(pct)}%")
                    status_var.set(str(st))
                    detail_var.set(str(det))
                elif kind == "done":
                    _, res = item
                    state["worker_running"] = False
                    state["result"] = res
                    if res.ok:
                        status_var.set("Ready — Opening Studio...")
                        pct_var.set(100.0)
                        pct_text_var.set("100%")
                        delay = 10 if dry_run else 120
                        root.after(delay, lambda: _close_with("launch"))
                        return
                    status_var.set("Startup Check Failed")
                    error_text_var.set(res.format_error_message()[:900])
                    error_frame.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
                    if dry_run:
                        root.after(40, lambda: _close_with("exit"))
                        return
        except queue.Empty:
            pass
        if not state["closed"]:
            root.after(40, poll_queue)

    _start_worker(simulate_error)
    root.after(40, poll_queue)
    root.mainloop()
    return state["action"], state["result"]


def _run_gtk4_splash(
    root_dir: str,
    dry_run: bool = False,
    simulate_error: Optional[str] = None,
) -> Tuple[str, StartupDiagnosticResult]:
    """
    GTK 4.0 Splash Screen fallback when `tkinter` is unavailable in the host Python
    build. Uses a distinct NON_UNIQUE BootSplash application ID to avoid DBus
    collisions with the main application window and marshals background thread updates
    via GLib.idle_add.
    """
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, Gio, GLib, Gtk

    state: Dict[str, Any] = {
        "action": "exit",
        "result": StartupDiagnosticResult(ok=False, fatal_errors=["Splash closed before completion."]),
        "worker_running": False,
        "closed": False,
    }

    gtk_app = Gtk.Application(
        application_id="org.antigravity.Reely.BootSplash",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )

    def on_activate(app_inst: Any) -> None:
        css = Gtk.CssProvider()
        css.load_from_data(
            b"""
            window.bootsplash {
                background-color: #161618;
                background-image: linear-gradient(
                    to left,
                    rgba(165, 18, 28, 0.22) 0%,
                    rgba(110, 10, 20, 0.08) 26%,
                    rgba(22, 22, 24, 0.0) 52%,
                    transparent 100%
                );
                color: #F5F5F7;
                font-family: "Inter", "IBM Plex Sans", "Noto Sans", "Cantarell", "Liberation Sans", sans-serif;
            }
            window.bootsplash headerbar {
                background-color: #161618;
                background-image: none;
                box-shadow: none;
                border: none;
            }
            window.bootsplash windowcontrols button.close {
                background-image: none;
                background-color: #7D1616;
                color: #F4F4F5;
                border: 1px solid #962222;
                border-radius: 999px;
            }
            label.splashtitle { font-size: 17px; font-weight: 800; letter-spacing: 0.8px; color: #F5F5F7; }
            label.splashsub { font-size: 11px; color: #9CA3AF; }
            label.splashstage { font-size: 12px; font-weight: bold; color: #F87171; }
            label.splashdetail {
                font-size: 10.5px;
                color: #D4D4D8;
                font-family: "JetBrains Mono", "IBM Plex Mono", "Fira Code", "Adwaita Mono", "Liberation Mono", monospace;
                font-feature-settings: "tnum" 1;
            }
            progressbar trough { background-color: #1F1F24; border-radius: 4px; min-height: 8px; }
            progressbar progress { background-color: #E62626; border-radius: 4px; min-height: 8px; }
            box.errorcard {
                background-color: #1B0D10;
                border: 1px solid #DC2626;
                border-radius: 6px;
                padding: 10px;
            }
            label.errortext { font-size: 10px; color: #FEE2E2; }
            """
        )
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

        win = Gtk.ApplicationWindow(application=app_inst)
        win.set_title("Reely — Initializing")
        win.set_default_size(520, 290)
        win.set_resizable(False)
        win.add_css_class("bootsplash")

        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root_box.set_margin_top(20)
        root_box.set_margin_bottom(22)
        root_box.set_margin_start(24)
        root_box.set_margin_end(24)
        win.set_child(root_box)

        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        logo_p = os.path.join(assets_dir_for(root_dir), "reely_logo.png")
        if not os.path.isfile(logo_p):
            logo_p = os.path.join(root_dir, "assets", "reely_logo.png")
        if os.path.isfile(logo_p):
            logo_pic = Gtk.Image.new_from_file(logo_p)
            logo_pic.set_pixel_size(36)
            win._splash_logo = logo_pic
            title_row.append(logo_pic)
        lbl_title = Gtk.Label(label="REELY", xalign=0.0)
        lbl_title.add_css_class("splashtitle")
        title_row.append(lbl_title)
        root_box.append(title_row)

        lbl_sub = Gtk.Label(
            label="Analog Tape Data, NBSC+ Video & Polyphonic MOS 6581 SID Suite",
            xalign=0.0,
        )
        lbl_sub.add_css_class("splashsub")
        root_box.append(lbl_sub)

        stage_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lbl_stage = Gtk.Label(label="Initializing UI...", xalign=0.0)
        lbl_stage.set_hexpand(True)
        lbl_stage.add_css_class("splashstage")
        lbl_pct = Gtk.Label(label="5%", xalign=1.0)
        lbl_pct.add_css_class("splashdetail")
        stage_row.append(lbl_stage)
        stage_row.append(lbl_pct)
        root_box.append(stage_row)

        pbar = Gtk.ProgressBar()
        pbar.set_fraction(0.05)
        root_box.append(pbar)

        lbl_detail = Gtk.Label(label="Preparing startup checks...", xalign=0.0)
        lbl_detail.add_css_class("splashdetail")
        root_box.append(lbl_detail)

        err_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        err_box.add_css_class("errorcard")
        err_box.set_visible(False)

        err_lbl = Gtk.Label(label="", xalign=0.0)
        err_lbl.set_wrap(True)
        err_lbl.add_css_class("errortext")
        err_box.append(err_lbl)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_retry = Gtk.Button(label="Retry Checks")
        btn_recover = Gtk.Button(label="Safe Recovery Mode")
        btn_exit = Gtk.Button(label="Exit")
        btn_row.append(btn_retry)
        btn_row.append(btn_recover)
        btn_row.append(btn_exit)
        err_box.append(btn_row)
        root_box.append(err_box)

        def finish_splash(chosen: str) -> bool:
            if not state["closed"]:
                state["action"] = chosen
                state["closed"] = True
                win.close()
                app_inst.quit()
            return False

        def apply_progress(pct: int, st: str, det: str) -> bool:
            if not state["closed"]:
                pbar.set_fraction(max(0.0, min(1.0, pct / 100.0)))
                lbl_pct.set_text(f"{int(pct)}%")
                lbl_stage.set_text(str(st))
                lbl_detail.set_text(str(det))
            return False

        def apply_done(res: StartupDiagnosticResult) -> bool:
            state["worker_running"] = False
            state["result"] = res
            if state["closed"]:
                return False
            if res.ok:
                pbar.set_fraction(1.0)
                lbl_pct.set_text("100%")
                lbl_stage.set_text("Ready — Opening Studio...")
                GLib.timeout_add(15 if dry_run else 120, lambda: finish_splash("launch"))
                return False
            lbl_stage.set_text("Startup Check Failed")
            err_lbl.set_text(res.format_error_message()[:900])
            err_box.set_visible(True)
            if dry_run:
                GLib.timeout_add(50, lambda: finish_splash("exit"))
            return False

        def start_worker(use_sim: Optional[str]) -> None:
            if state["worker_running"]:
                return
            state["worker_running"] = True
            err_box.set_visible(False)

            def worker() -> None:
                res = StartupDiagnostics.run_all(
                    root_dir=root_dir,
                    progress_cb=lambda p, s, d: GLib.idle_add(apply_progress, p, s, d),
                    simulate_error=use_sim,
                )
                GLib.idle_add(apply_done, res)

            threading.Thread(target=worker, daemon=True, name="BootSplashWorker").start()

        btn_retry.connect("clicked", lambda _b: start_worker(None))
        btn_recover.connect("clicked", lambda _b: finish_splash("recover"))
        btn_exit.connect("clicked", lambda _b: finish_splash("exit"))
        win.connect("close-request", lambda _w: finish_splash("exit"))

        win.present()
        start_worker(simulate_error)

    gtk_app.connect("activate", on_activate)
    gtk_app.run(None)
    return state["action"], state["result"]


def _run_headless_boot(
    root_dir: str,
    dry_run: bool = False,
    simulate_error: Optional[str] = None,
) -> Tuple[str, StartupDiagnosticResult]:
    """Background-threaded progressive loader for environments with no graphical display."""
    holder: Dict[str, Any] = {}

    def progress(pct: int, st: str, det: str) -> None:
        print(f"[BOOT {pct:3d}%] {st} — {det}", flush=True)

    def worker() -> None:
        holder["res"] = StartupDiagnostics.run_all(
            root_dir=root_dir,
            progress_cb=progress,
            simulate_error=simulate_error,
        )

    t = threading.Thread(target=worker, daemon=True, name="BootSplashWorker")
    t.start()
    t.join()
    res = holder.get("res") or StartupDiagnosticResult(ok=False, fatal_errors=["Boot worker failed."])
    if not res.ok:
        print(f"\n{RED}{res.format_error_message()}{RESET}", file=sys.stderr)
        return "exit", res
    return "launch", res


def run_boot_sequence(
    root_dir: str,
    dry_run: bool = False,
    simulate_error: Optional[str] = None,
    force_headless: bool = False,
) -> Tuple[str, StartupDiagnosticResult]:
    """
    Execute the lightweight Boot Splash + progressive background DSP load + startup
    environment diagnostics BEFORE the main GUI window is imported or initialized.

    Selection order:
      1. Stdlib Tkinter splash (`_run_tkinter_splash`) when display + tkinter available.
      2. GTK 4.0 splash fallback (`_run_gtk4_splash`) when display + PyGObject available.
      3. Headless background loader (`_run_headless_boot`) when running without GUI display.
    """
    has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if force_headless or not has_display:
        return _run_headless_boot(root_dir, dry_run=dry_run, simulate_error=simulate_error)

    try:
        import tkinter  # noqa: F401
        return _run_tkinter_splash(root_dir, dry_run=dry_run, simulate_error=simulate_error)
    except Exception:
        pass

    try:
        import gi
        gi.require_version("Gtk", "4.0")
        return _run_gtk4_splash(root_dir, dry_run=dry_run, simulate_error=simulate_error)
    except Exception:
        pass

    return _run_headless_boot(root_dir, dry_run=dry_run, simulate_error=simulate_error)
