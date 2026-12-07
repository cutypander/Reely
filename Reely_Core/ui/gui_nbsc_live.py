#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gui_nbsc_live.py - Live Buffered NBSC Video Receiver UI & Session Controller
===========================================================================
Toolkit-agnostic live receiver controller (`NBSCLiveController`) plus Deep Red
Aurora GTK 4.0 and Tkinter panel builders for real-time buffered NBSC cassette
video playback, verification status, adaptive sync telemetry, and WAV test streaming.

Strictly 7-bit ASCII and zero heavy NumPy/SciPy top-level imports so GUI startup
stays instantaneous across both Python 3.15 (GTK 4) and Python 3.14 runtimes.
"""

import os
import tempfile
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from Reely_Core.core.packet_registry import is_packet_enabled_in_config

try:
    if not is_packet_enabled_in_config("NBSC_Plus"):
        raise ImportError("NBSC_Plus disabled in packet_config.json")
    from Reely_Core.NBSC_Plus.nbsc_protocol import (
        LIVE_BUFFER_PROFILES,
        TAPE_SIM_PROFILES,
    )
    from Reely_Core.NBSC_Plus.optical_cd import (
        CDDA_SAMPLE_RATE,
        CD_BUFFER_PROFILES,
        CD_BUFFER_PROFILE_ORDER,
        NBSCCDLiveFeeder,
        enumerate_optical_drives,
        normalize_cd_buffer_profile,
        read_optical_toc,
    )
except ImportError:
    LIVE_BUFFER_PROFILES = (("balanced", "NBSC+ Packet Not Installed"),)  # type: ignore[assignment]
    TAPE_SIM_PROFILES = ("clean",)  # type: ignore[assignment]
    CDDA_SAMPLE_RATE = 44100
    CD_BUFFER_PROFILE_ORDER = ("live",)
    CD_BUFFER_PROFILES = {}  # type: ignore[assignment]
    NBSCCDLiveFeeder = None  # type: ignore[assignment]

    def normalize_cd_buffer_profile(profile_key: Any) -> str:
        return "live"

    def enumerate_optical_drives(*_a: Any, **_kw: Any) -> List[Any]:
        return []

    def read_optical_toc(*_a: Any, **_kw: Any) -> Any:
        return None

from Reely_Core.core.file_io import (
    find_latest_file_in_dirs,
    is_nbsc_vault_filename as _core_is_nbsc_vault_filename,
    strip_vault_suffix as _core_strip_vault_suffix,
)

try:
    if not is_packet_enabled_in_config("Data_Archival"):
        raise ImportError("Data_Archival disabled in packet_config.json")
    from Reely_Core.Data_Archival.vault_tags import (
        format_vault_display_label,
        is_cassette_audio_file,
        is_nbsc_vault_file,
        resolve_decoder_hints_from_tags,
        strip_vault_suffix,
    )
except ImportError:
    is_nbsc_vault_file = _core_is_nbsc_vault_filename  # type: ignore[assignment]
    strip_vault_suffix = _core_strip_vault_suffix  # type: ignore[assignment]

    def format_vault_display_label(path_or_name: str, *_args: Any, **_kwargs: Any) -> str:
        return os.path.basename(str(path_or_name or ""))

    def is_cassette_audio_file(path_or_name: str) -> bool:
        bn = os.path.basename(str(path_or_name or "")).lower()
        return bn.endswith(".wav") or bn.endswith(".wav.") or _core_is_nbsc_vault_filename(bn)

    def resolve_decoder_hints_from_tags(_path_or_name: str) -> Dict[str, Any]:
        return {}
from Reely_Core.ui.gui_file_io import (
    open_gtk4_export_dialog,
    open_tk_export_dialog,
    run_packet_import_flow,
    run_tk_packet_import_flow,
)


class NBSCLiveController:
    """
    Coordinates incoming DCD pilot hooks, verified `NBSCLiveSession` instances,
    one-shot GUI navigation on verified `N2` headers, and local WAV test playback.
    """

    def __init__(
        self,
        bridge: Any,
        navigate_cb: Callable[[str], None],
        dispatch_cb: Callable[[Callable[[], None]], None],
        status_cb: Callable[[str], None],
        log_cb: Callable[[str], None],
    ) -> None:
        self.bridge = bridge
        self.navigate_cb = navigate_cb
        self.dispatch_cb = dispatch_cb
        self.status_cb = status_cb
        self.log_cb = log_cb

        self._lock = threading.RLock()
        self.active_session: Optional[Any] = None
        self.wav_feeder: Optional[Any] = None
        self.cd_feeder: Optional[Any] = None
        self._test_dcd: Optional[Any] = None
        self._test_tmp: Optional[tempfile.TemporaryDirectory] = None
        self._local_seq: int = 0
        self._last_auto_opened_key: Optional[Tuple[str, int, int]] = None

        self.auto_open_enabled: bool = bool(bridge.settings.get("auto_open_live_nbsc", True))
        self.buffer_mode: str = str(bridge.settings.get("live_nbsc_buffer_mode", "auto") or "auto")
        self.cd_buffer_profile: str = normalize_cd_buffer_profile(
            bridge.settings.get("cd_buffer_profile", "live")
        )
        self.cd_device: str = str(bridge.settings.get("cd_device", "") or "")
        self.volume_pct: int = max(0, min(100, int(bridge.settings.get("live_nbsc_volume", 80))))
        self.volume: float = self.volume_pct / 100.0
        self.muted: bool = bool(bridge.settings.get("live_nbsc_muted", False))
        self.v2_crt_enabled: bool = bool(bridge.settings.get("live_nbsc_v2_crt", True))
        self.paused: bool = False
        self._on_wake_ui_cb: Optional[Callable[[], None]] = None
        if hasattr(bridge, "register_live_controller"):
            bridge.register_live_controller(self)

    def set_wake_ui_callback(self, cb: Optional[Callable[[], None]]) -> None:
        self._on_wake_ui_cb = cb

    def _wake_ui(self) -> None:
        cb = self._on_wake_ui_cb
        if cb is not None:
            self.dispatch_cb(cb)

    def set_auto_open(self, enabled: bool) -> None:
        self.auto_open_enabled = bool(enabled)
        self.bridge.update_setting("auto_open_live_nbsc", self.auto_open_enabled)

    def set_v2_crt_enabled(self, enabled: bool) -> None:
        self.v2_crt_enabled = bool(enabled)
        self.bridge.update_setting("live_nbsc_v2_crt", self.v2_crt_enabled)
        with self._lock:
            sess = self.active_session
        if sess is not None and hasattr(sess, "set_v2_crt_enabled"):
            sess.set_v2_crt_enabled(self.v2_crt_enabled)

    def set_buffer_mode(self, mode_key: str) -> None:
        self.buffer_mode = str(mode_key or "auto")
        self.bridge.update_setting("live_nbsc_buffer_mode", self.buffer_mode)
        with self._lock:
            sess = self.active_session
        if sess is not None:
            sess.set_buffer_mode(self.buffer_mode)

    def set_cd_buffer_profile(self, profile_key: str) -> str:
        k = normalize_cd_buffer_profile(profile_key)
        self.cd_buffer_profile = k
        self.bridge.update_setting("cd_buffer_profile", k)
        return k

    def set_cd_device(self, device: str) -> str:
        dev = str(device or "").strip()
        self.cd_device = dev
        self.bridge.update_setting("cd_device", dev)
        return dev

    def scan_optical_drives(self, backend: Optional[Any] = None) -> List[Any]:
        return list(enumerate_optical_drives(backend=backend))

    def read_optical_toc(self, device: str, backend: Optional[Any] = None) -> Optional[Any]:
        if not device:
            return None
        return read_optical_toc(device, backend=backend)

    def start_cd_live_playback(
        self,
        device: str,
        track: Any,
        *,
        buffer_profile: Optional[str] = None,
        backend: Optional[Any] = None,
        via_dcd_test: bool = False,
    ) -> bool:
        """
        Start native 44.1 kHz Red Book CD-DA live decoding from `device` and `track`
        either directly into `NBSCLiveSession` or through an isolated `AutoDecodeSquelchDaemon`.
        """
        if not device or track is None or NBSCCDLiveFeeder is None:
            self.log_cb("\n[Warning] Select an optical drive and audio track to play live.\n")
            self.status_cb("No optical CD track selected for live playback.")
            return False

        self.stop_local_playback()

        from Reely_Core.NBSC_Plus.nbsc_live import NBSCLiveSession

        eff_prof = normalize_cd_buffer_profile(buffer_profile or self.cd_buffer_profile)
        self.set_cd_buffer_profile(eff_prof)
        self.set_cd_device(device)
        comp, cal_badge = _resolve_active_calibration()

        def _on_dropout(lba: int, err: str) -> None:
            self.log_cb(f"\n[CD-DA DROPOUT] LBA {lba}: {err} (silence injected in '{eff_prof}' mode)\n")

        feeder = NBSCCDLiveFeeder(
            device=device,
            track=track,
            buffer_profile=eff_prof,
            realtime_pace=1.0,
            chunk_sectors=2,
            backend=backend,
            on_dropout=_on_dropout,
        )

        if not via_dcd_test:
            with self._lock:
                self._local_seq += 1
                sid = self._local_seq
            sess = NBSCLiveSession(
                session_id=sid,
                source_label=f"CD Track {getattr(track, 'track_number', 1):02d} [{eff_prof}]",
                pilot_hz=1500.0,
                buffer_mode=self.buffer_mode,
                event_callback=lambda ev: self.handle_dcd_live_event(ev, source_tag="cd_direct"),
                compensation=comp,
                live_realtime=True,
                enable_audio_output=True,
                initial_volume=self.volume,
                initial_muted=self.muted,
                sample_rate=CDDA_SAMPLE_RATE,
            )
            sess.set_v2_crt_enabled(self.v2_crt_enabled)
            with self._lock:
                self.cd_feeder = feeder
            self.attach_session(sess)
            self.log_cb(
                f"\n[CD-DA LIVE] Streaming {device} Track {getattr(track, 'track_number', 1):02d} "
                f"(profile={eff_prof}, {CDDA_SAMPLE_RATE} Hz, {cal_badge})...\n"
            )
            self.status_cb(f"Live CD-DA stream started ({eff_prof}): {device}")
            feeder.start_into_session(sess)
            return True

        from Reely_Core.audio.audio_hw import AutoDecodeSquelchDaemon

        tmp_dir = tempfile.TemporaryDirectory(prefix="cd_dcd_live_")
        rx = os.path.join(tmp_dir.name, "rx")
        conv = os.path.join(tmp_dir.name, "conv")
        os.makedirs(rx, exist_ok=True)
        os.makedirs(conv, exist_ok=True)

        dcd = AutoDecodeSquelchDaemon(
            output_dir=rx,
            converted_dir=conv,
            sample_rate=CDDA_SAMPLE_RATE,
            capture_mode="manual_feed",
            enable_audio_cue=False,
            live_video_callback=lambda ev: self.handle_dcd_live_event(ev, source_tag="cd_dcd"),
            live_buffer_mode=self.buffer_mode,
            calibration_compensation=comp,
            live_realtime=True,
            nbsc_only=True,
            decode_callback=lambda res: self.log_cb(f"\n[CD-DA DCD FINISHED] {res.get('summary', '')}\n"),
        )
        with self._lock:
            self._test_tmp = tmp_dir
            self._test_dcd = dcd
            self.cd_feeder = feeder
        dcd.set_live_audio_controls(self.volume, self.muted)
        dcd.start()
        self.log_cb(
            f"\n[CD-DA DCD TEST] Streaming {device} Track {getattr(track, 'track_number', 1):02d} "
            f"(profile={eff_prof}, {CDDA_SAMPLE_RATE} Hz) into DCD squelch...\n"
        )
        self.status_cb(f"DCD listening for 1500 Hz pilot from CD Track {getattr(track, 'track_number', 1):02d}...")
        feeder.start_into_dcd(dcd, lead_silence_sec=0.35, trail_silence_sec=2.0)
        return True

    def toggle_pause(self) -> bool:
        with self._lock:
            self.paused = not self.paused
            sess = self.active_session
            p = self.paused
        if sess is not None:
            sess.set_paused(p)
        return p

    def set_volume_pct(self, pct: int) -> int:
        clamped = max(0, min(100, int(round(float(pct)))))
        vol = clamped / 100.0
        with self._lock:
            self.volume_pct = clamped
            self.volume = vol
            sess = self.active_session
            test_dcd = self._test_dcd
            muted = self.muted
        self.bridge.update_setting("live_nbsc_volume", clamped)
        if sess is not None:
            sess.set_volume(vol)
        if test_dcd is not None and hasattr(test_dcd, "set_live_audio_controls"):
            test_dcd.set_live_audio_controls(vol, muted)
        if hasattr(self.bridge, "set_live_audio_controls"):
            self.bridge.set_live_audio_controls(vol, muted)
        return clamped

    def set_muted(self, muted: bool) -> bool:
        m = bool(muted)
        with self._lock:
            self.muted = m
            sess = self.active_session
            test_dcd = self._test_dcd
            vol = self.volume
        self.bridge.update_setting("live_nbsc_muted", m)
        if sess is not None:
            sess.set_muted(m)
        if test_dcd is not None and hasattr(test_dcd, "set_live_audio_controls"):
            test_dcd.set_live_audio_controls(vol, m)
        if hasattr(self.bridge, "set_live_audio_controls"):
            self.bridge.set_live_audio_controls(vol, m)
        return m

    def attach_session(self, sess: Any) -> None:
        with self._lock:
            self.active_session = sess
            self.paused = False
            vol = self.volume
            muted = self.muted
        if sess is not None:
            sess.set_buffer_mode(self.buffer_mode)
            sess.set_paused(False)
            if hasattr(sess, "set_volume"):
                sess.set_volume(vol)
            if hasattr(sess, "set_muted"):
                sess.set_muted(muted)
        self._wake_ui()

    def handle_dcd_live_event(self, ev: Dict[str, Any], source_tag: str = "dcd") -> None:
        """
        Handle lifecycle milestones emitted by `AutoDecodeSquelchDaemon` / `NBSCLiveSession`.
        Auto-navigates to `nbsc_live` ONLY after strict `N2` CRC-16 verification, and
        at most once per verified session ID.
        """
        kind = str(ev.get("kind", ""))
        sess = ev.get("session")
        sid = int(ev.get("session_id", 0))

        if kind == "verifying":
            hz = float(ev.get("pilot_hz", 1500.0))
            self.status_cb(f"NBSC Live: Verifying {hz:.0f} Hz carrier for N2 FEC packet...")
            if sess is not None and source_tag != "dcd":
                self.attach_session(sess)
            return

        if kind == "verified":
            summary = str(ev.get("summary", "NBSC Video"))
            vitc = bool(ev.get("vitc_recovered", False))
            spd = float(ev.get("speed_ratio", 1.0))
            cal_s = "CAL: ACTIVE" if ev.get("calibrated") else "FLAT/BYPASSED"
            self.attach_session(sess)
            self.log_cb(
                f"\n[LIVE NBSC VERIFIED] {summary} | Speed={spd:.4f}x | VITC={vitc} | {cal_s}\n"
            )
            self.status_cb(f"NBSC Live VERIFIED ({cal_s}): {summary}")
            open_key = (source_tag, sid, id(sess))
            should_nav = False
            with self._lock:
                if self.auto_open_enabled and open_key != self._last_auto_opened_key:
                    self._last_auto_opened_key = open_key
                    should_nav = True
            if should_nav:
                def _go() -> None:
                    self.navigate_cb("nbsc_live")
                    self._wake_ui()
                self.dispatch_cb(_go)
            return

        if kind == "rejected":
            reason = str(ev.get("reason", "No valid N2 header."))
            self.log_cb(f"\n[LIVE NBSC REJECTED] {reason}\n")
            self.status_cb(f"NBSC Verification Rejected: {reason}")
            self._wake_ui()
            return

        if kind == "signal_lost":
            self.status_cb("NBSC Live: Video sync lost -- holding last valid frame.")
            self._wake_ui()
            return

        if kind == "ended":
            self._wake_ui()
            return

        if kind == "error":
            reason = str(ev.get("reason", "stream error"))
            self.log_cb(f"\n[!] Live NBSC Error: {reason}\n")
            self.status_cb(f"Live NBSC Error: {reason}")
            self._wake_ui()

    @staticmethod
    def list_available_nbsc_wavs(app: Any) -> List[str]:
        """Collect WAV paths from Export/ (+ subdirs), Convert/Loop_folder/, and nbsc_rd_results/wav."""
        dirs = [
            app.export_dir,
            app.received_dir,
            os.path.join(app.root_dir, "nbsc_rd_results", "wav"),
            os.path.join(os.path.dirname(app.root_dir), "nbsc_rd_results", "wav"),
        ]
        seen = set()
        found: List[str] = []

        def _scan_dir(folder: str, include_subdirs: bool) -> None:
            if not folder or not os.path.isdir(folder):
                return
            try:
                names = sorted(os.listdir(folder))
            except OSError:
                return
            for fn in names:
                if fn.startswith(".") or fn == "__pycache__":
                    continue
                full = os.path.join(folder, fn)
                if os.path.isdir(full):
                    if include_subdirs:
                        _scan_dir(full, False)
                    continue
                if not is_cassette_audio_file(fn) or not os.path.isfile(full):
                    continue
                rp = os.path.realpath(full)
                if rp not in seen:
                    seen.add(rp)
                    found.append(full)

        for d in dirs:
            _scan_dir(d, True)
        # Prioritize NBSC+ vault / Sharp R10 WAVs before generic archive WAVs
        found.sort(
            key=lambda p: (
                0 if is_nbsc_vault_file(p) else (1 if ("nbsc" in os.path.basename(p).lower() or "r10_" in os.path.basename(p).lower()) else 2),
                os.path.basename(p).lower(),
            )
        )
        return found

    def start_wav_live_playback(
        self,
        wav_path: str,
        sim_profile: str = "clean",
        via_dcd_test: bool = False,
    ) -> bool:
        """
        Stream a WAV file at real-time speed directly into a live session OR
        through an isolated manual-feed `AutoDecodeSquelchDaemon` to test pilot hook + auto-open.
        """
        if not wav_path or not os.path.isfile(wav_path):
            self.log_cb("\n[Warning] Select a valid NBSC .wav file to stream live.\n")
            self.status_cb("No NBSC WAV selected for live streaming.")
            return False

        self.stop_local_playback()

        from Reely_Core.NBSC_Plus.nbsc_live import NBSCLiveSession, NBSCWavLiveFeeder

        hints = resolve_decoder_hints_from_tags(wav_path)
        eff_buf_mode = self.buffer_mode
        if self.buffer_mode == "auto" and hints.get("recommended_buffer_mode") == "resilient":
            eff_buf_mode = "balanced_06"
        clean_name = strip_vault_suffix(wav_path) if hints.get("is_vault") else os.path.basename(wav_path)
        if hints.get("is_vault"):
            self.log_cb(f"\n[VAULT TAGS] Auto-configured live receiver from tags: {hints['summary']}\n")

        comp, cal_badge = _resolve_active_calibration()
        feeder = NBSCWavLiveFeeder(
            wav_path=wav_path,
            sim_profile=sim_profile,
            realtime_pace=1.0,
            chunk_samples=1024,
        )
        if not via_dcd_test:
            import wave as _wave_peek
            wav_sr = 48000
            try:
                with _wave_peek.open(wav_path, "rb") as _wf_p:
                    if int(_wf_p.getframerate()) == CDDA_SAMPLE_RATE:
                        wav_sr = CDDA_SAMPLE_RATE
            except Exception:
                wav_sr = 48000
            with self._lock:
                self._local_seq += 1
                sid = self._local_seq
            sess = NBSCLiveSession(
                session_id=sid,
                source_label=f"{clean_name} [{sim_profile}]",
                pilot_hz=1500.0,
                buffer_mode=eff_buf_mode,
                event_callback=lambda ev: self.handle_dcd_live_event(ev, source_tag="wav_direct"),
                compensation=comp,
                live_realtime=True,
                enable_audio_output=True,
                initial_volume=self.volume,
                initial_muted=self.muted,
                sample_rate=wav_sr,
            )
            sess.set_v2_crt_enabled(self.v2_crt_enabled)
            with self._lock:
                self.wav_feeder = feeder
            self.attach_session(sess)
            self.log_cb(
                f"\n[LIVE STREAM] Streaming '{clean_name}' (sim={sim_profile}, buf={eff_buf_mode}, {cal_badge})...\n"
            )
            self.status_cb(f"Live NBSC+ stream started ({cal_badge}): {clean_name}")
            feeder.start_into_session(sess)
            return True

        # Simulated DCD Pilot Lock -> Verify -> Auto-Open pipeline inside isolated temp dirs
        from Reely_Core.audio.audio_hw import AutoDecodeSquelchDaemon

        tmp_dir = tempfile.TemporaryDirectory(prefix="nbsc_live_sim_")
        rx = os.path.join(tmp_dir.name, "rx")
        conv = os.path.join(tmp_dir.name, "conv")
        os.makedirs(rx, exist_ok=True)
        os.makedirs(conv, exist_ok=True)

        dcd = AutoDecodeSquelchDaemon(
            output_dir=rx,
            converted_dir=conv,
            capture_mode="manual_feed",
            enable_audio_cue=False,
            live_video_callback=lambda ev: self.handle_dcd_live_event(ev, source_tag="dcd_sim"),
            live_buffer_mode=eff_buf_mode,
            calibration_compensation=comp,
            live_realtime=True,
            decode_callback=lambda res: self.log_cb(f"\n[DCD SIM FINISHED] {res.get('summary', '')}\n"),
        )
        with self._lock:
            self._test_tmp = tmp_dir
            self._test_dcd = dcd
            self.wav_feeder = feeder
        dcd.set_live_audio_controls(self.volume, self.muted)
        dcd.start()
        self.log_cb(
            f"\n[DCD SIM TEST] Injecting '{clean_name}' ({sim_profile}) into isolated DCD squelch...\n"
        )
        self.status_cb(f"Simulated DCD listening for pilot on '{clean_name}'...")
        feeder.start_into_dcd(dcd, lead_silence_sec=0.25, trail_silence_sec=1.8)
        return True

    def stop_local_playback(self) -> None:
        """Stop active WAV/CD feeders, simulated DCD harness, and abort attached live session."""
        with self._lock:
            feeder = self.wav_feeder
            self.wav_feeder = None
            cd_feeder = self.cd_feeder
            self.cd_feeder = None
            test_dcd = self._test_dcd
            self._test_dcd = None
            tmp_dir = self._test_tmp
            self._test_tmp = None
            sess = self.active_session
            self.active_session = None
            self.paused = False

        if cd_feeder is not None:
            try:
                cd_feeder.stop(timeout=1.5)
            except Exception:
                pass
        if feeder is not None:
            try:
                feeder.stop(timeout=0.4)
            except Exception:
                pass
        if test_dcd is not None:
            try:
                test_dcd.force_abort()
            except Exception:
                pass
        if sess is not None:
            try:
                sess.abort()
            except Exception:
                pass
        if tmp_dir is not None:
            def _cleanup_tmp(td: Any = tmp_dir, dcd_ref: Any = test_dcd) -> None:
                if dcd_ref is not None and hasattr(dcd_ref, "wait_for_pending_decodes"):
                    try:
                        dcd_ref.wait_for_pending_decodes(timeout=3.0)
                    except Exception:
                        pass
                try:
                    td.cleanup()
                except Exception:
                    pass

            if test_dcd is not None and hasattr(test_dcd, "wait_for_pending_decodes"):
                threading.Thread(target=_cleanup_tmp, daemon=True, name="CDTmpCleanup").start()
            else:
                _cleanup_tmp()
        self._wake_ui()

    def shutdown(self) -> None:
        """Clean non-blocking teardown invoked on GUI window close."""
        self._on_wake_ui_cb = None
        self.stop_local_playback()


def _resolve_active_calibration() -> tuple:
    """Lazy-load active calibration compensation and status label without heavy DSP imports."""
    try:
        from Reely_Core.audio.deck_calibration import CalibrationManager
        prof = CalibrationManager.load()
        comp = prof.to_compensation()
        _, short_badge, _ = prof.status_badge()
        return comp, short_badge
    except Exception:
        return None, "FLAT/BYPASSED"


def _session_cal_tag(sess: Any) -> str:
    comp = getattr(sess, "compensation", None) if sess is not None else None
    return "CAL: ACTIVE" if (comp is not None and getattr(comp, "active", False)) else "FLAT/BYPASSED"


def _format_telemetry_line(tel: Any, cal_label: str = "") -> str:
    if tel is None:
        return "State: STANDBY | Resolution: -- | Sync Buffer: 0 ms | Backend: stdlib"
    dims = f"{tel.width}x{tel.height}@{tel.fps:g}" if tel.width > 0 else "--"
    ch_s = "L+R" if tel.channels == 2 else "Mono"
    rot_s = " 90V->Upright" if getattr(tel, "auto_rotated_vertical", False) else ""
    asp_lbl = getattr(tel, "aspect_label", "4:3")
    asp_s = f" [{asp_lbl}{rot_s}]" if tel.width > 0 else ""
    aud_lbl = str(getattr(tel, "audio_label", "None") or "None")
    aud_s = f" | Aud: {aud_lbl}" if tel.width > 0 else ""
    vitc_s = " | VITC" if tel.vitc_recovered else ""
    cal_s = f" | {cal_label}" if cal_label else ""
    return (
        f"State: {tel.state} | {dims}{asp_s} {tel.interlace}:1 {ch_s}{aud_s} | "
        f"Buf: {tel.buffer_ms:.0f}/{tel.target_buffer_ms:.0f} ms ({tel.queued_frames} fr) | "
        f"TBC: {tel.speed_ratio:.4f}x | Dec: {tel.avg_decode_ms:.1f} ms/fr | "
        f"DOC: {tel.dropouts_concealed} | Drops: {tel.frames_dropped} | "
        f"Rebuf: {tel.rebuffer_count} | [{tel.backend}{vitc_s}{cal_s}]"
    )


# ---------------------------------------------------------------------
# GTK 4.0 Live NBSC Video Page Builder
# ---------------------------------------------------------------------

def build_gtk4_nbsc_live_page(
    *,
    app: Any,
    bridge: Any,
    stack: Any,
    make_gtk_section_header: Callable[[str, str], Any],
    make_gtk_action_button: Callable[[str, str, str], Any],
    append_gtk_ribbon: Callable[..., Any],
    switch_section: Callable[[str], None],
    dispatch_gtk: Callable[[Callable[[], None]], None],
    set_status: Callable[[str], None],
    append_log: Callable[[str], None],
    toggle_global_dcd_cb: Callable[[], None],
    alive_flag: Dict[str, bool],
    parent_window: Any = None,
    refresh_global_cb: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Build the GTK 4 Live NBSC Video Receiver page and return control hooks."""
    import gi
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, GLib, Gtk

    ctrl = NBSCLiveController(
        bridge=bridge,
        navigate_cb=switch_section,
        dispatch_cb=dispatch_gtk,
        status_cb=set_status,
        log_cb=append_log,
    )

    v_live = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    v_live.add_css_class("card-panel")
    v_live.append(make_gtk_section_header("Live NBSC+ Video Receiver & Sync Monitor", "nbsc_live"))

    desc_lbl = Gtk.Label(
        label=(
            "Receives live 1500 Hz pilot-locked NBSC+ streams after CRC-16 N2 packet verification, "
            "buffers frames against tape capstan wow/jitter, and auto-opens only on verified video."
        ),
        xalign=0,
    )
    desc_lbl.add_css_class("muted-text")
    desc_lbl.set_wrap(True)
    v_live.append(desc_lbl)

    # CRT Viewport Bezel + Gtk.Picture
    crt_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    crt_box.add_css_class("nbsc-crt-frame")
    crt_box.set_vexpand(True)
    crt_box.set_hexpand(True)
    crt_box.set_size_request(-1, 270)

    overlay = Gtk.Overlay()
    overlay.set_vexpand(True)
    overlay.set_hexpand(True)

    pic = Gtk.Picture()
    pic.set_can_shrink(True)
    pic.set_content_fit(Gtk.ContentFit.CONTAIN)
    pic.set_vexpand(True)
    pic.set_hexpand(True)
    overlay.set_child(pic)

    standby_lbl = Gtk.Label(
        label="NO VERIFIED NBSC SIGNAL\nArm Live DCD or stream a local NBSC WAV below.",
        justify=Gtk.Justification.CENTER,
    )
    standby_lbl.add_css_class("nbsc-standby-text")
    standby_lbl.set_halign(Gtk.Align.CENTER)
    standby_lbl.set_valign(Gtk.Align.CENTER)
    overlay.add_overlay(standby_lbl)
    crt_box.append(overlay)
    v_live.append(crt_box)

    # Sync Telemetry Row + Buffer ProgressBar
    tel_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    state_badge = Gtk.Label(label="STANDBY")
    state_badge.add_css_class("nbsc-badge-idle")
    state_badge.add_css_class("telemetry-mono")
    tel_row.append(state_badge)

    tel_lbl = Gtk.Label(label=_format_telemetry_line(None), xalign=0)
    tel_lbl.add_css_class("progress-stage-label")
    tel_lbl.add_css_class("telemetry-mono")
    tel_lbl.set_hexpand(True)
    tel_lbl.set_wrap(True)
    tel_row.append(tel_lbl)
    v_live.append(tel_row)

    buf_bar = Gtk.ProgressBar()
    buf_bar.set_fraction(0.0)
    v_live.append(buf_bar)

    # Controls & Settings Row
    ctrl_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    ctrl_row.append(Gtk.Label(label="Sync Buffer:"))
    buf_keys = [p[0] for p in LIVE_BUFFER_PROFILES]
    buf_labels = [p[1] for p in LIVE_BUFFER_PROFILES]
    buf_dd = Gtk.DropDown(model=Gtk.StringList.new(buf_labels))
    buf_dd.set_selected(buf_keys.index(ctrl.buffer_mode) if ctrl.buffer_mode in buf_keys else 0)
    ctrl_row.append(buf_dd)

    auto_open_chk = Gtk.CheckButton(label="Auto-Open on Verified Pilot")
    auto_open_chk.set_active(ctrl.auto_open_enabled)
    ctrl_row.append(auto_open_chk)

    crt_v2_chk = Gtk.CheckButton(label="CRT 480x360")
    crt_v2_chk.set_active(ctrl.v2_crt_enabled)
    crt_v2_chk.set_tooltip_text(
        "Upscale NBSC+ Movie Mode v2 live playback to 480x360 CRT phosphor/aperture (uncheck for raw 160x120)."
    )
    crt_v2_chk.connect("toggled", lambda chk: ctrl.set_v2_crt_enabled(bool(chk.get_active())))
    ctrl_row.append(crt_v2_chk)
    v_live.append(ctrl_row)

    btn_arm_dcd = make_gtk_action_button("Arm / Toggle Live DCD", "microphone_alt", "action-btn")
    btn_pause = make_gtk_action_button("Pause / Hold Frame", "dots_h", "secondary-btn")
    btn_stop = make_gtk_action_button("Stop / Reset Stream", "delete", "danger-btn")
    append_gtk_ribbon(v_live, btn_arm_dcd, btn_pause, btn_stop, sep=False)

    # Local Real-Time WAV Stream Test Bar
    test_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    test_card.add_css_class("sub-card")
    test_hdr = Gtk.Label(label="LOCAL CASSETTE WAV TEST STREAMER", xalign=0)
    test_hdr.add_css_class("sub-card-title")
    test_card.append(test_hdr)

    wav_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    wav_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
    wav_dd.set_hexpand(True)
    wav_row.append(wav_dd)
    wav_row.append(Gtk.Label(label="Tape Sim:"))
    sim_dd = Gtk.DropDown(model=Gtk.StringList.new(list(TAPE_SIM_PROFILES)))
    sim_dd.set_selected(0)
    wav_row.append(sim_dd)
    test_card.append(wav_row)

    btn_stream_wav = make_gtk_action_button("Stream WAV Live", "audio", "action-btn")
    btn_sim_dcd = make_gtk_action_button("Simulate DCD Auto-Open", "shield", "secondary-btn")
    btn_live_imp_wav = make_gtk_action_button("Import WAV...", "audio", "secondary-btn")
    btn_live_exp_wav = make_gtk_action_button("Export Playable .wav...", "cassette", "secondary-btn")
    append_gtk_ribbon(
        test_card,
        btn_stream_wav,
        btn_sim_dcd,
        btn_live_imp_wav,
        btn_live_exp_wav,
        sep=False,
    )
    v_live.append(test_card)

    # Optical CD-DA Live Player (shown ONLY when Optical CD Mode is ON in Settings)
    cd_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    cd_card.add_css_class("sub-card")
    cd_hdr = Gtk.Label(label="OPTICAL CD-DA LIVE PLAYER (44.1 kHz)", xalign=0)
    cd_hdr.add_css_class("sub-card-title")
    cd_card.append(cd_hdr)

    cd_dev_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    cd_dev_row.append(Gtk.Label(label="Drive:"))
    cd_dev_dd = Gtk.DropDown(model=Gtk.StringList.new(["No Drive Scanned"]))
    cd_dev_dd.set_hexpand(True)
    cd_dev_row.append(cd_dev_dd)
    cd_prof_keys = list(CD_BUFFER_PROFILE_ORDER)
    cd_prof_labels = [CD_BUFFER_PROFILES[k].label if k in CD_BUFFER_PROFILES else k for k in cd_prof_keys]
    cd_dev_row.append(Gtk.Label(label="CD Buffer:"))
    cd_prof_dd = Gtk.DropDown(model=Gtk.StringList.new(cd_prof_labels))
    if ctrl.cd_buffer_profile in cd_prof_keys:
        cd_prof_dd.set_selected(cd_prof_keys.index(ctrl.cd_buffer_profile))
    cd_dev_row.append(cd_prof_dd)
    cd_card.append(cd_dev_row)

    cd_trk_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    cd_trk_row.append(Gtk.Label(label="TOC Track:"))
    cd_trk_dd = Gtk.DropDown(model=Gtk.StringList.new(["Scan drive TOC to load tracks"]))
    cd_trk_dd.set_hexpand(True)
    cd_trk_row.append(cd_trk_dd)
    cd_card.append(cd_trk_row)

    btn_cd_scan = make_gtk_action_button("Scan Drive / TOC", "search", "secondary-btn")
    btn_cd_play = make_gtk_action_button("Play CD Track Live", "audio", "action-btn")
    btn_cd_dcd = make_gtk_action_button("Play CD via DCD", "shield", "secondary-btn")
    btn_cd_eject = make_gtk_action_button("Eject Disc", "delete", "danger-btn")
    append_gtk_ribbon(cd_card, btn_cd_scan, btn_cd_play, btn_cd_dcd, btn_cd_eject, sep=False)
    v_live.append(cd_card)

    stack.add_named(v_live, "nbsc_live")

    ui_state: Dict[str, Any] = {
        "wav_paths": [],
        "timer_id": None,
        "last_texture": None,
        "tick_n": 0,
        "last_badge": "",
        "cd_drives": [],
        "cd_tracks": [],
        "eject_debouncing": False,
    }

    def _apply_badge_state(st: str) -> None:
        if ui_state["last_badge"] == st:
            return
        ui_state["last_badge"] = st
        for cls in ("nbsc-badge-idle", "nbsc-badge-verifying", "nbsc-badge-playing", "nbsc-badge-rebuf", "nbsc-badge-error"):
            state_badge.remove_css_class(cls)
        state_badge.set_text(st)
        if st in ("PLAYING", "DRAINING", "COMPLETE"):
            state_badge.add_css_class("nbsc-badge-playing")
        elif st in ("VERIFYING", "VERIFIED", "BUFFERING"):
            state_badge.add_css_class("nbsc-badge-verifying")
        elif st == "REBUFFERING":
            state_badge.add_css_class("nbsc-badge-rebuf")
        elif st in ("REJECTED", "SIGNAL_LOST"):
            state_badge.add_css_class("nbsc-badge-error")
        else:
            state_badge.add_css_class("nbsc-badge-idle")

    def _render_frame(frame: Any) -> None:
        w = int(frame.width)
        h = int(frame.height)
        rgb = frame.rgb_bytes
        if w <= 0 or h <= 0 or not isinstance(rgb, (bytes, bytearray)) or len(rgb) != w * h * 3:
            return
        gbytes = GLib.Bytes.new(rgb)
        tex = Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.R8G8B8, gbytes, w * 3)
        ui_state["last_texture"] = tex
        pic.set_paintable(tex)
        if standby_lbl.get_visible():
            standby_lbl.set_visible(False)

    def _gtk_tick() -> bool:
        if not alive_flag["ok"]:
            ui_state["timer_id"] = None
            return False
        sess = ctrl.active_session
        if sess is None:
            _apply_badge_state("STANDBY")
            tel_lbl.set_text(_format_telemetry_line(None))
            buf_bar.set_fraction(0.0)
            ui_state["timer_id"] = None
            return False

        frame = sess.poll_display_frame()
        if frame is not None:
            _render_frame(frame)

        ui_state["tick_n"] += 1
        tel = sess.get_telemetry()
        if ui_state["tick_n"] % 6 == 0 or frame is not None or tel.state != ui_state["last_badge"]:
            _apply_badge_state(tel.state)
            tel_lbl.set_text(_format_telemetry_line(tel, cal_label=_session_cal_tag(sess)))
            if tel.target_buffer_ms > 0.0:
                buf_bar.set_fraction(max(0.0, min(1.0, tel.buffer_ms / tel.target_buffer_ms)))
            else:
                buf_bar.set_fraction(1.0 if tel.queued_frames > 0 or tel.frames_displayed > 0 else 0.0)
            if tel.state in ("REJECTED", "COMPLETE", "ABORTED") and not tel.verified:
                standby_lbl.set_text(tel.status_text or f"Stream {tel.state}")
                standby_lbl.set_visible(True)

        if tel.state in ("COMPLETE", "REJECTED", "ABORTED") and tel.queued_frames == 0:
            ui_state["timer_id"] = None
            return False
        return True

    def _ensure_timer_running() -> None:
        if not alive_flag["ok"]:
            return
        if ui_state["timer_id"] is None:
            ui_state["timer_id"] = GLib.timeout_add(16, _gtk_tick)

    ctrl.set_wake_ui_callback(_ensure_timer_running)

    def refresh_wavs() -> None:
        old_paths = ui_state.get("wav_paths", [])
        old_idx = wav_dd.get_selected()
        prev = old_paths[old_idx] if (0 <= old_idx < len(old_paths)) else ""
        paths = ctrl.list_available_nbsc_wavs(app)
        ui_state["wav_paths"] = paths
        labels = [format_vault_display_label(p) for p in paths]
        wav_dd.set_model(Gtk.StringList.new(labels))
        if prev and prev in paths:
            wav_dd.set_selected(paths.index(prev))
        elif paths:
            wav_dd.set_selected(0)

    def _get_selected_wav() -> str:
        idx = wav_dd.get_selected()
        paths = ui_state["wav_paths"]
        return paths[idx] if 0 <= idx < len(paths) else ""

    def _get_selected_sim() -> str:
        idx = sim_dd.get_selected()
        return TAPE_SIM_PROFILES[idx] if 0 <= idx < len(TAPE_SIM_PROFILES) else "clean"

    buf_dd.connect(
        "notify::selected",
        lambda *_a: (
            ctrl.set_buffer_mode(buf_keys[buf_dd.get_selected()] if buf_dd.get_selected() < len(buf_keys) else "auto"),
            set_status("Updated Live NBSC Sync Buffer preset."),
        ),
    )
    auto_open_chk.connect(
        "toggled",
        lambda b: (
            ctrl.set_auto_open(b.get_active()),
            set_status(f"Auto-Open on Verified NBSC Pilot = {b.get_active()}"),
        ),
    )
    btn_arm_dcd.connect("clicked", lambda *_: toggle_global_dcd_cb())

    def _on_pause_click(*_: Any) -> None:
        p = ctrl.toggle_pause()
        if hasattr(btn_pause, "_lbl"):
            btn_pause._lbl.set_text("Resume Playback" if p else "Pause / Hold Frame")
        set_status("NBSC Live Playback Paused (Frame Held)." if p else "NBSC Live Playback Resumed.")

    def _on_stop_click(*_: Any) -> None:
        ctrl.stop_local_playback()
        standby_lbl.set_text("STREAM RESET -- Arm Live DCD or stream a WAV below.")
        standby_lbl.set_visible(True)
        pic.set_paintable(None)
        ui_state["last_texture"] = None
        _apply_badge_state("STANDBY")
        tel_lbl.set_text(_format_telemetry_line(None))
        buf_bar.set_fraction(0.0)
        set_status("NBSC Live stream reset.")

    btn_pause.connect("clicked", _on_pause_click)
    btn_stop.connect("clicked", _on_stop_click)
    btn_stream_wav.connect(
        "clicked",
        lambda *_: ctrl.start_wav_live_playback(_get_selected_wav(), sim_profile=_get_selected_sim(), via_dcd_test=False),
    )
    btn_sim_dcd.connect(
        "clicked",
        lambda *_: ctrl.start_wav_live_playback(_get_selected_wav(), sim_profile=_get_selected_sim(), via_dcd_test=True),
    )

    def _on_live_import_wav(*_: Any) -> None:
        def _done(copied: List[str], errors: List[Tuple[str, str]]) -> None:
            refresh_wavs()
            if refresh_global_cb is not None:
                refresh_global_cb()
            if copied:
                first_rp = os.path.realpath(copied[0])
                for idx_w, cand in enumerate(ui_state.get("wav_paths", [])):
                    if os.path.realpath(cand) == first_rp:
                        wav_dd.set_selected(idx_w)
                        break
                names = ", ".join(os.path.basename(p) for p in copied)
                set_status(f"Imported {len(copied)} NBSC+ WAV file(s): {names}")
                append_log(f"\n[IMPORT] Added to Convert/Loop_folder/: {names}\n")
            elif errors:
                set_status(f"WAV import failed: {errors[0][1]}")

        run_packet_import_flow(
            parent_window,
            title="Import NBSC+ Cassette WAV for Live Receiver",
            dest_dir=app.received_dir,
            filters=[("Cassette WAV / NBSC+ Vault", ["*.wav", "*.wav.*", "*.NBSC_plus*"])],
            multiple=True,
            on_done=_done,
        )

    def _on_live_export_wav(*_: Any) -> None:
        target = _get_selected_wav()
        if not target or not os.path.isfile(target):
            target = find_latest_file_in_dirs(
                [getattr(app, "export_videos_dir", ""), app.export_dir, app.received_dir],
                (".wav",),
            ) or ""
        if not target or not os.path.isfile(target):
            set_status("No NBSC+ WAV file found to export.")
            return
        open_gtk4_export_dialog(
            parent_window,
            src_path=target,
            title="Export Playable NBSC+ WAV",
            clean_nbsc_name=True,
            filters=[("WAV Audio", ["*.wav"])],
            on_exported=lambda dst: (
                set_status(f"Exported playable WAV -> {dst}"),
                append_log(f"\n[EXPORT] Playable WAV saved: {dst}\n"),
            ),
            on_error=lambda err: set_status(f"WAV export failed: {err}"),
        )

    btn_live_imp_wav.connect("clicked", _on_live_import_wav)
    btn_live_exp_wav.connect("clicked", _on_live_export_wav)

    def _selected_cd_device() -> str:
        idx = int(cd_dev_dd.get_selected())
        drives = ui_state.get("cd_drives", [])
        if 0 <= idx < len(drives):
            return str(drives[idx].device)
        return str(ctrl.cd_device or "")

    def _selected_cd_track() -> Any:
        idx = int(cd_trk_dd.get_selected())
        trks = ui_state.get("cd_tracks", [])
        return trks[idx] if 0 <= idx < len(trks) else None

    def _scan_optical_gtk(*_: Any) -> None:
        def _bg() -> None:
            drives = ctrl.scan_optical_drives()
            toc_trks: List[Any] = []
            sel_dev = ctrl.cd_device
            if not sel_dev and drives:
                sel_dev = drives[0].device
            sel_info = next((d for d in drives if d.device == sel_dev), None)
            is_blank = bool(sel_info is not None and getattr(sel_info, "disc_type", "") == "blank")
            if sel_dev and not is_blank:
                try:
                    toc = ctrl.read_optical_toc(sel_dev)
                    if toc is not None:
                        toc_trks = list(toc.audio_tracks or toc.tracks)
                except Exception as exc:
                    dispatch_gtk(lambda m=str(exc): set_status(f"CD TOC read note: {m}"))

            def _apply() -> None:
                ui_state["cd_drives"] = drives
                ui_state["cd_tracks"] = toc_trks
                if drives:
                    cd_dev_dd.set_model(Gtk.StringList.new([d.label for d in drives]))
                    devs = [d.device for d in drives]
                    if sel_dev in devs:
                        cd_dev_dd.set_selected(devs.index(sel_dev))
                else:
                    cd_dev_dd.set_model(Gtk.StringList.new(["No optical drives detected"]))
                if is_blank:
                    cd_trk_dd.set_model(Gtk.StringList.new(["Blank disc -- burn a CD_AUDIO track first"]))
                    set_status(f"Blank optical disc detected in {sel_dev} (burn a CD_AUDIO track first).")
                elif toc_trks:
                    cd_trk_dd.set_model(Gtk.StringList.new([t.display_label for t in toc_trks]))
                    cd_trk_dd.set_selected(0)
                    set_status(f"Loaded {len(toc_trks)} CD track(s) from {sel_dev}")
                else:
                    cd_trk_dd.set_model(Gtk.StringList.new(["No audio tracks found"]))

            dispatch_gtk(_apply)

        threading.Thread(target=_bg, daemon=True).start()

    def _on_cd_prof_gtk(*_: Any) -> None:
        idx = int(cd_prof_dd.get_selected())
        if 0 <= idx < len(cd_prof_keys):
            k = ctrl.set_cd_buffer_profile(cd_prof_keys[idx])
            set_status(f"Optical CD buffer profile: {k}")

    def _maybe_reset_cd_eject_gtk() -> None:
        if ui_state.get("eject_timer_done") and ui_state.get("eject_work_done"):
            ui_state["eject_debouncing"] = False
            btn_cd_eject.set_sensitive(True)
            if hasattr(btn_cd_eject, "_lbl"):
                btn_cd_eject._lbl.set_text("Eject Disc")

    def _on_cd_eject_gtk(*_: Any) -> None:
        if ui_state.get("eject_debouncing") or not hasattr(bridge, "eject_optical_drive"):
            return
        target_dev = _selected_cd_device() or None
        ui_state["eject_debouncing"] = True
        ui_state["eject_timer_done"] = False
        ui_state["eject_work_done"] = False
        btn_cd_eject.set_sensitive(False)
        if hasattr(btn_cd_eject, "_lbl"):
            btn_cd_eject._lbl.set_text("Ejecting...")

        def _bg() -> None:
            try:
                res = bridge.eject_optical_drive(target_dev)
                msg = str(res.get("message", "Eject requested."))
            except Exception as exc:
                msg = f"Eject error: {exc}"
                dispatch_gtk(lambda m=msg: append_log(f"\n[OPTICAL EJECT ERROR] {m}\n"))

            def _finish() -> None:
                set_status(msg)
                ui_state["eject_work_done"] = True
                _maybe_reset_cd_eject_gtk()

            dispatch_gtk(_finish)

        threading.Thread(target=_bg, daemon=True).start()

        def _reset_btn() -> bool:
            ui_state["eject_timer_done"] = True
            _maybe_reset_cd_eject_gtk()
            return False

        GLib.timeout_add(1500, _reset_btn)

    cd_prof_dd.connect("notify::selected", _on_cd_prof_gtk)
    btn_cd_scan.connect("clicked", _scan_optical_gtk)
    btn_cd_play.connect(
        "clicked",
        lambda *_: ctrl.start_cd_live_playback(_selected_cd_device(), _selected_cd_track(), via_dcd_test=False),
    )
    btn_cd_dcd.connect(
        "clicked",
        lambda *_: ctrl.start_cd_live_playback(_selected_cd_device(), _selected_cd_track(), via_dcd_test=True),
    )
    btn_cd_eject.connect("clicked", _on_cd_eject_gtk)

    def set_optical_mode(enabled: bool) -> None:
        cd_card.set_visible(bool(enabled))

    set_optical_mode(bool(getattr(bridge, "settings", {}).get("cd_optical_mode", False)))

    def shutdown() -> None:
        tid = ui_state.get("timer_id")
        if tid is not None:
            ui_state["timer_id"] = None
            try:
                GLib.source_remove(tid)
            except Exception:
                pass
        ctrl.shutdown()

    return {
        "controller": ctrl,
        "on_dcd_live_event": lambda ev: ctrl.handle_dcd_live_event(ev, source_tag="dcd"),
        "refresh_wavs": refresh_wavs,
        "set_optical_mode": set_optical_mode,
        "shutdown": shutdown,
        "set_volume_pct": ctrl.set_volume_pct,
        "set_muted": ctrl.set_muted,
        "set_dcd_button_armed": lambda armed: (
            btn_arm_dcd._lbl.set_text("Disarm Live DCD" if armed else "Arm / Toggle Live DCD")
            if hasattr(btn_arm_dcd, "_lbl")
            else None
        ),
    }


# ---------------------------------------------------------------------
# Standard Library Tkinter Live NBSC Video Page Builder
# ---------------------------------------------------------------------

def build_tk_nbsc_live_page(
    *,
    app: Any,
    bridge: Any,
    parent_page: Any,
    make_tk_section_header: Callable[[Any, str, str], None],
    make_tk_ribbon: Callable[..., Any],
    show_page: Callable[[str], None],
    dispatch_tk: Callable[[Callable[[], None]], None],
    set_status: Callable[[str], None],
    append_log: Callable[[str], None],
    toggle_global_dcd_cb: Callable[[], None],
    alive_flag: Dict[str, bool],
    root: Any,
    refresh_global_cb: Optional[Callable[[], None]] = None,
    bg_input: str = "#121216",
    fg_main: str = "#f4f4f5",
    fg_muted: str = "#a1a1aa",
    accent: str = "#b91c1c",
) -> Dict[str, Any]:
    """Build the Tkinter Live NBSC Video Receiver page and return control hooks."""
    import tkinter as tk
    from tkinter import ttk

    try:
        from PIL import Image, ImageTk
        _has_pil = True
    except ImportError:
        _has_pil = False

    ctrl = NBSCLiveController(
        bridge=bridge,
        navigate_cb=show_page,
        dispatch_cb=dispatch_tk,
        status_cb=set_status,
        log_cb=append_log,
    )

    make_tk_section_header(parent_page, "Live NBSC+ Video Receiver & Sync Monitor", "nbsc_live")
    ttk.Label(
        parent_page,
        text="Verifies 1500 Hz N2 FEC packets, buffers frames against tape jitter, and auto-opens when valid video locks.",
        style="Muted.TLabel",
        wraplength=580,
    ).pack(anchor="w", pady=(0, 4))

    crt_canvas = tk.Canvas(
        parent_page,
        height=250,
        bg="#070709",
        highlightbackground="#5c1721",
        highlightthickness=2,
    )
    crt_canvas.pack(fill="both", expand=True, pady=(2, 6))
    crt_canvas.create_text(
        220, 125,
        text="NO VERIFIED NBSC SIGNAL\nArm Live DCD or stream a local NBSC WAV below.",
        fill="#fca5a5",
        font=("Sans", 10, "bold"),
        justify="center",
        tags="standby",
    )

    tel_var = tk.StringVar(value=_format_telemetry_line(None))
    tk.Label(
        parent_page,
        textvariable=tel_var,
        bg="#0b0b0e",
        fg="#e4e4e7",
        font=("Monospace", 8),
        anchor="w",
        padx=8,
        pady=4,
    ).pack(fill="x", pady=(0, 4))

    buf_prog = ttk.Progressbar(parent_page, orient="horizontal", mode="determinate", maximum=100)
    buf_prog.pack(fill="x", pady=(0, 6))

    opt_row = ttk.Frame(parent_page, style="Card.TFrame")
    opt_row.pack(fill="x", pady=2)
    ttk.Label(opt_row, text="Sync Buffer:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    buf_keys = [p[0] for p in LIVE_BUFFER_PROFILES]
    buf_labels = [p[1] for p in LIVE_BUFFER_PROFILES]
    tk_buf_var = tk.StringVar(
        value=buf_labels[buf_keys.index(ctrl.buffer_mode)] if ctrl.buffer_mode in buf_keys else buf_labels[0]
    )
    buf_combo = ttk.Combobox(opt_row, textvariable=tk_buf_var, values=buf_labels, state="readonly", width=30)
    buf_combo.pack(side="left", padx=(0, 10))
    tk_auto_var = tk.BooleanVar(value=ctrl.auto_open_enabled)
    ttk.Checkbutton(
        opt_row,
        text="Auto-Open on Verified Pilot",
        style="Sub.TCheckbutton",
        variable=tk_auto_var,
        command=lambda: ctrl.set_auto_open(tk_auto_var.get()),
    ).pack(side="left", padx=(0, 10))
    tk_crt_v2_var = tk.BooleanVar(value=ctrl.v2_crt_enabled)
    ttk.Checkbutton(
        opt_row,
        text="CRT 480x360",
        style="Sub.TCheckbutton",
        variable=tk_crt_v2_var,
        command=lambda: ctrl.set_v2_crt_enabled(tk_crt_v2_var.get()),
    ).pack(side="left")

    ribbon1 = make_tk_ribbon(parent_page, pad_top=4)
    tk_pause_var = tk.StringVar(value="Pause / Hold Frame")
    tk_dcd_var = tk.StringVar(value="Arm / Toggle Live DCD")

    def _on_pause_tk() -> None:
        p = ctrl.toggle_pause()
        tk_pause_var.set("Resume Playback" if p else "Pause / Hold Frame")

    def _on_stop_tk() -> None:
        ctrl.stop_local_playback()
        crt_canvas.delete("frame")
        crt_canvas._live_photo_ref = None
        crt_canvas.itemconfigure("standby", state="normal")
        tel_var.set(_format_telemetry_line(None))
        buf_prog["value"] = 0

    ttk.Button(ribbon1, textvariable=tk_dcd_var, command=toggle_global_dcd_cb).pack(side="left", padx=(0, 6))
    ttk.Button(ribbon1, textvariable=tk_pause_var, style="Secondary.TButton", command=_on_pause_tk).pack(side="left", padx=(0, 6))
    ttk.Button(ribbon1, text="Stop / Reset Stream", style="Secondary.TButton", command=_on_stop_tk).pack(side="left")

    wav_row = ttk.Frame(parent_page, style="Card.TFrame")
    wav_row.pack(fill="x", pady=(6, 2))
    ttk.Label(wav_row, text="Test WAV:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    tk_wav_var = tk.StringVar(value="")
    wav_combo = ttk.Combobox(wav_row, textvariable=tk_wav_var, values=[], state="readonly", width=34)
    wav_combo.pack(side="left", fill="x", expand=True, padx=(0, 8))
    ttk.Label(wav_row, text="Tape Sim:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    tk_sim_var = tk.StringVar(value="clean")
    ttk.Combobox(wav_row, textvariable=tk_sim_var, values=list(TAPE_SIM_PROFILES), state="readonly", width=17).pack(side="left")

    ribbon2 = make_tk_ribbon(parent_page, pad_top=4)
    ui_state: Dict[str, Any] = {
        "wav_paths": [],
        "after_id": None,
        "tick_n": 0,
        "cd_drives": [],
        "cd_tracks": [],
        "eject_debouncing": False,
    }

    def _sel_wav() -> str:
        idx = wav_combo.current()
        paths = ui_state["wav_paths"]
        return paths[idx] if 0 <= idx < len(paths) else ""

    def _on_tk_live_import_wav() -> None:
        def _err(msg: str) -> None:
            set_status(msg)
            append_log(f"\n[ERROR] {msg}\n")

        def _done(copied: List[str], errors: List[Tuple[str, str]]) -> None:
            try:
                refresh_wavs()
                if refresh_global_cb is not None:
                    refresh_global_cb()
                if copied:
                    first_rp = os.path.realpath(copied[0])
                    for idx_w, cand in enumerate(ui_state.get("wav_paths", [])):
                        if os.path.realpath(cand) == first_rp:
                            wav_combo.current(idx_w)
                            break
                    names = ", ".join(os.path.basename(p) for p in copied)
                    set_status(f"Imported {len(copied)} NBSC+ WAV file(s): {names}")
                    append_log(f"\n[IMPORT] Added to Convert/Loop_folder/: {names}\n")
                elif errors:
                    _err(f"WAV import failed: {errors[0][1]}")
            except Exception as exc:
                _err(f"WAV import refresh failed: {exc}")

        run_tk_packet_import_flow(
            root,
            title="Import NBSC+ Cassette WAV for Live Receiver",
            dest_dir=app.received_dir,
            filters=[("Cassette WAV / NBSC+ Vault", ["*.wav", "*.nbsc_plus", "*.vbi", "*.split"])],
            multiple=True,
            on_done=_done,
            on_error=_err,
        )

    def _on_tk_live_export_wav() -> None:
        target = _sel_wav()
        if not target or not os.path.isfile(target):
            target = find_latest_file_in_dirs(
                [getattr(app, "export_videos_dir", ""), app.export_dir, app.received_dir],
                (".wav",),
            ) or ""
        if not target or not os.path.isfile(target):
            set_status("No NBSC+ WAV file found to export.")
            return
        open_tk_export_dialog(
            root,
            src_path=target,
            title="Export Playable NBSC+ WAV",
            clean_nbsc_name=True,
            filters=[("WAV Audio", ["*.wav"])],
            on_exported=lambda dst: (
                set_status(f"Exported playable WAV -> {dst}"),
                append_log(f"\n[EXPORT] Playable WAV saved: {dst}\n"),
            ),
            on_error=lambda err: set_status(f"WAV export failed: {err}"),
        )

    ttk.Button(
        ribbon2,
        text="Stream WAV Live",
        command=lambda: ctrl.start_wav_live_playback(_sel_wav(), sim_profile=tk_sim_var.get(), via_dcd_test=False),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        ribbon2,
        text="Simulate DCD Auto-Open",
        style="Secondary.TButton",
        command=lambda: ctrl.start_wav_live_playback(_sel_wav(), sim_profile=tk_sim_var.get(), via_dcd_test=True),
    ).pack(side="left", padx=(0, 6))
    btn_live_imp = ttk.Button(ribbon2, text="Import WAV...", style="Secondary.TButton", command=_on_tk_live_import_wav)
    btn_live_imp.pack(side="left", padx=(0, 6))
    btn_live_exp = ttk.Button(ribbon2, text="Export Playable .wav...", style="Secondary.TButton", command=_on_tk_live_export_wav)
    btn_live_exp.pack(side="left", padx=(0, 6))
    btn_live_ref = ttk.Button(
        ribbon2,
        text="Refresh WAVs",
        style="Secondary.TButton",
        command=lambda: (refresh_wavs(), refresh_global_cb() if refresh_global_cb is not None else None, set_status("Refreshed Live NBSC+ WAV list.")),
    )
    btn_live_ref.pack(side="left")

    # Optical CD-DA Live Player (shown ONLY when Optical CD Mode is ON in Settings)
    optical_frame = tk.Frame(
        parent_page,
        bg="#101014",
        highlightbackground="#331a1f",
        highlightthickness=1,
        padx=8,
        pady=6,
    )
    tk.Label(
        optical_frame,
        text="OPTICAL CD-DA LIVE PLAYER (44.1 kHz)",
        bg="#101014",
        fg="#fca5a5",
        font=("Sans", 8, "bold"),
        anchor="w",
    ).pack(fill="x", pady=(0, 4))

    cd_row1 = ttk.Frame(optical_frame, style="Card.TFrame")
    cd_row1.pack(fill="x", pady=2)
    ttk.Label(cd_row1, text="Drive:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    tk_cd_dev_var = tk.StringVar(value="No Drive Scanned")
    cd_dev_combo = ttk.Combobox(cd_row1, textvariable=tk_cd_dev_var, values=[], state="readonly", width=26)
    cd_dev_combo.pack(side="left", fill="x", expand=True, padx=(0, 8))
    ttk.Label(cd_row1, text="CD Buffer:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    cd_prof_keys_tk = list(CD_BUFFER_PROFILE_ORDER)
    cd_prof_labels_tk = [CD_BUFFER_PROFILES[k].label if k in CD_BUFFER_PROFILES else k for k in cd_prof_keys_tk]
    init_cd_prof_lbl = (
        CD_BUFFER_PROFILES[ctrl.cd_buffer_profile].label
        if ctrl.cd_buffer_profile in CD_BUFFER_PROFILES
        else (cd_prof_labels_tk[0] if cd_prof_labels_tk else "True Live")
    )
    tk_cd_prof_var = tk.StringVar(value=init_cd_prof_lbl)
    cd_prof_combo = ttk.Combobox(cd_row1, textvariable=tk_cd_prof_var, values=cd_prof_labels_tk, state="readonly", width=25)
    cd_prof_combo.pack(side="left")

    cd_row2 = ttk.Frame(optical_frame, style="Card.TFrame")
    cd_row2.pack(fill="x", pady=(4, 2))
    ttk.Label(cd_row2, text="TOC Track:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    tk_cd_trk_var = tk.StringVar(value="Scan drive TOC to load tracks")
    cd_trk_combo = ttk.Combobox(cd_row2, textvariable=tk_cd_trk_var, values=[], state="readonly", width=40)
    cd_trk_combo.pack(side="left", fill="x", expand=True)

    cd_ribbon = make_tk_ribbon(optical_frame, pad_top=4)
    btn_cd_scan_tk = ttk.Button(cd_ribbon, text="Scan Drive / TOC", style="Secondary.TButton")
    btn_cd_scan_tk.pack(side="left", padx=(0, 6))
    btn_cd_play_tk = ttk.Button(cd_ribbon, text="Play CD Track Live")
    btn_cd_play_tk.pack(side="left", padx=(0, 6))
    btn_cd_dcd_tk = ttk.Button(cd_ribbon, text="Play CD via DCD", style="Secondary.TButton")
    btn_cd_dcd_tk.pack(side="left", padx=(0, 6))
    tk_cd_eject_var = tk.StringVar(value="Eject Disc")
    btn_cd_eject_tk = ttk.Button(cd_ribbon, textvariable=tk_cd_eject_var, style="Secondary.TButton")
    btn_cd_eject_tk.pack(side="left")

    def _sel_cd_device_tk() -> str:
        idx = cd_dev_combo.current()
        drives = ui_state.get("cd_drives", [])
        if 0 <= idx < len(drives):
            return str(drives[idx].device)
        return str(ctrl.cd_device or "")

    def _sel_cd_track_tk() -> Any:
        idx = cd_trk_combo.current()
        trks = ui_state.get("cd_tracks", [])
        return trks[idx] if 0 <= idx < len(trks) else None

    def _scan_optical_tk() -> None:
        def _bg() -> None:
            drives = ctrl.scan_optical_drives()
            toc_trks: List[Any] = []
            sel_dev = ctrl.cd_device or (drives[0].device if drives else "")
            sel_info = next((d for d in drives if d.device == sel_dev), None)
            is_blank = bool(sel_info is not None and getattr(sel_info, "disc_type", "") == "blank")
            if sel_dev and not is_blank:
                try:
                    toc = ctrl.read_optical_toc(sel_dev)
                    if toc is not None:
                        toc_trks = list(toc.audio_tracks or toc.tracks)
                except Exception as exc:
                    dispatch_tk(lambda m=str(exc): set_status(f"CD TOC read note: {m}"))

            def _apply() -> None:
                ui_state["cd_drives"] = drives
                ui_state["cd_tracks"] = toc_trks
                if drives:
                    cd_dev_combo.configure(values=[d.label for d in drives])
                    devs = [d.device for d in drives]
                    cd_dev_combo.current(devs.index(sel_dev) if sel_dev in devs else 0)
                else:
                    cd_dev_combo.configure(values=[])
                    tk_cd_dev_var.set("No optical drives detected")
                if is_blank:
                    cd_trk_combo.configure(values=[])
                    tk_cd_trk_var.set("Blank disc -- burn a CD_AUDIO track first")
                    set_status(f"Blank optical disc detected in {sel_dev} (burn a CD_AUDIO track first).")
                elif toc_trks:
                    cd_trk_combo.configure(values=[t.display_label for t in toc_trks])
                    cd_trk_combo.current(0)
                    set_status(f"Loaded {len(toc_trks)} CD track(s) from {sel_dev}")
                else:
                    cd_trk_combo.configure(values=[])
                    tk_cd_trk_var.set("No audio tracks found")

            dispatch_tk(_apply)

        threading.Thread(target=_bg, daemon=True).start()

    def _on_cd_prof_tk(*_: Any) -> None:
        idx = cd_prof_combo.current()
        if 0 <= idx < len(cd_prof_keys_tk):
            k = ctrl.set_cd_buffer_profile(cd_prof_keys_tk[idx])
            set_status(f"Optical CD buffer profile: {k}")

    def _maybe_reset_cd_eject_tk() -> None:
        if ui_state.get("eject_timer_done") and ui_state.get("eject_work_done"):
            ui_state["eject_debouncing"] = False
            tk_cd_eject_var.set("Eject Disc")
            btn_cd_eject_tk.configure(state="normal")

    def _on_cd_eject_tk() -> None:
        if ui_state.get("eject_debouncing") or not hasattr(bridge, "eject_optical_drive"):
            return
        target_dev = _sel_cd_device_tk() or None
        ui_state["eject_debouncing"] = True
        ui_state["eject_timer_done"] = False
        ui_state["eject_work_done"] = False
        tk_cd_eject_var.set("Ejecting...")
        btn_cd_eject_tk.configure(state="disabled")

        def _bg() -> None:
            try:
                res = bridge.eject_optical_drive(target_dev)
                msg = str(res.get("message", "Eject requested."))
            except Exception as exc:
                msg = f"Eject error: {exc}"
                dispatch_tk(lambda m=msg: append_log(f"\n[OPTICAL EJECT ERROR] {m}\n"))

            def _finish() -> None:
                set_status(msg)
                ui_state["eject_work_done"] = True
                _maybe_reset_cd_eject_tk()

            dispatch_tk(_finish)

        threading.Thread(target=_bg, daemon=True).start()

        def _reset() -> None:
            ui_state["eject_timer_done"] = True
            _maybe_reset_cd_eject_tk()

        root.after(1500, _reset)

    cd_prof_combo.bind("<<ComboboxSelected>>", _on_cd_prof_tk)
    btn_cd_scan_tk.configure(command=_scan_optical_tk)
    btn_cd_play_tk.configure(
        command=lambda: ctrl.start_cd_live_playback(_sel_cd_device_tk(), _sel_cd_track_tk(), via_dcd_test=False)
    )
    btn_cd_dcd_tk.configure(
        command=lambda: ctrl.start_cd_live_playback(_sel_cd_device_tk(), _sel_cd_track_tk(), via_dcd_test=True)
    )
    btn_cd_eject_tk.configure(command=_on_cd_eject_tk)

    def set_optical_mode(enabled: bool) -> None:
        if bool(enabled):
            optical_frame.pack(fill="x", pady=(6, 2))
        elif hasattr(optical_frame, "pack_forget"):
            optical_frame.pack_forget()

    set_optical_mode(bool(getattr(bridge, "settings", {}).get("cd_optical_mode", False)))

    def _render_tk_frame(frame: Any) -> None:
        w = int(frame.width)
        h = int(frame.height)
        rgb = frame.rgb_bytes
        if w <= 0 or h <= 0 or len(rgb) != w * h * 3:
            return
        cw = max(120, int(crt_canvas.winfo_width()))
        ch = max(90, int(crt_canvas.winfo_height()))
        if _has_pil:
            im = Image.frombytes("RGB", (w, h), rgb)
            scale = min(cw / float(w), ch / float(h))
            tw = max(1, int(round(w * scale)))
            th = max(1, int(round(h * scale)))
            im = im.resize((tw, th), Image.BILINEAR)
            photo = ImageTk.PhotoImage(im)
        else:
            ppm = f"P6\n{w} {h}\n255\n".encode("ascii") + rgb
            photo = tk.PhotoImage(data=ppm, format="PPM")
            zoom = max(1, min(6, min(cw // w, ch // h)))
            if zoom > 1:
                photo = photo.zoom(zoom, zoom)
        crt_canvas.itemconfigure("standby", state="hidden")
        crt_canvas.delete("frame")
        crt_canvas._live_photo_ref = photo
        crt_canvas.create_image(cw // 2, ch // 2, image=photo, anchor="center", tags="frame")

    def _tk_tick() -> None:
        ui_state["after_id"] = None
        if not alive_flag["ok"]:
            return
        sess = ctrl.active_session
        if sess is None:
            tel_var.set(_format_telemetry_line(None))
            buf_prog["value"] = 0
            return
        frame = sess.poll_display_frame()
        if frame is not None:
            _render_tk_frame(frame)
        ui_state["tick_n"] += 1
        tel = sess.get_telemetry()
        if ui_state["tick_n"] % 6 == 0 or frame is not None:
            tel_var.set(_format_telemetry_line(tel, cal_label=_session_cal_tag(sess)))
            if tel.target_buffer_ms > 0.0:
                buf_prog["value"] = max(0.0, min(100.0, 100.0 * tel.buffer_ms / tel.target_buffer_ms))
            else:
                buf_prog["value"] = 100.0 if (tel.queued_frames > 0 or tel.frames_displayed > 0) else 0.0
        if not (tel.state in ("COMPLETE", "REJECTED", "ABORTED") and tel.queued_frames == 0):
            ui_state["after_id"] = root.after(16, _tk_tick)

    def _ensure_tk_timer() -> None:
        if alive_flag["ok"] and ui_state["after_id"] is None:
            ui_state["after_id"] = root.after(16, _tk_tick)

    ctrl.set_wake_ui_callback(_ensure_tk_timer)
    buf_combo.bind(
        "<<ComboboxSelected>>",
        lambda *_: ctrl.set_buffer_mode(
            buf_keys[buf_combo.current()] if 0 <= buf_combo.current() < len(buf_keys) else "auto"
        ),
    )

    def refresh_wavs() -> None:
        old_paths = ui_state.get("wav_paths", [])
        old_idx = wav_combo.current()
        prev = old_paths[old_idx] if (0 <= old_idx < len(old_paths)) else ""
        paths = ctrl.list_available_nbsc_wavs(app)
        ui_state["wav_paths"] = paths
        labels = [format_vault_display_label(p) for p in paths]
        wav_combo.configure(values=labels)
        if prev and prev in paths:
            wav_combo.current(paths.index(prev))
        elif labels and wav_combo.current() < 0:
            wav_combo.current(0)

    def shutdown() -> None:
        aid = ui_state.get("after_id")
        if aid is not None:
            ui_state["after_id"] = None
            try:
                root.after_cancel(aid)
            except Exception:
                pass
        ctrl.shutdown()

    return {
        "controller": ctrl,
        "on_dcd_live_event": lambda ev: ctrl.handle_dcd_live_event(ev, source_tag="dcd"),
        "refresh_wavs": refresh_wavs,
        "set_optical_mode": set_optical_mode,
        "shutdown": shutdown,
        "set_volume_pct": ctrl.set_volume_pct,
        "set_muted": ctrl.set_muted,
        "set_dcd_button_armed": lambda armed: tk_dcd_var.set(
            "Disarm Live DCD" if armed else "Arm / Toggle Live DCD"
        ),
        "widgets": {
            "btn_import_wav": btn_live_imp,
            "btn_export_wav": btn_live_exp,
            "btn_refresh_wavs": btn_live_ref,
            "optical_frame": optical_frame,
            "btn_cd_eject": btn_cd_eject_tk,
        },
    }
