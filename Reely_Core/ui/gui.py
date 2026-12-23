#!/usr/bin/env python3
"""
gui.py - Dark-Grey Sidebar GUI Presentation Layer for Reely
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Architectural Intent:
    Provides an optional, decoupled graphical user interface (GUI) featuring:
      - A high-contrast dark-grey theme with compact padding, crisp sans-serif
        typography, and zero emoji clutter.
      - Complete asset registration in `assets/` (`system_icon`, `file_icon`,
        `video_icon`, `audio_icon`, `settings_icon`, and `cassette_icon` in PNG
        and SVG formats) with explicit widget attribute anchoring to prevent
        Python garbage collection.
      - An active processing indicator powered by `cassette_icon` that appears
        dynamically whenever the background pipeline is executing or loading.
      - A Preflight Environment Auditor (`PreflightAuditor`) and conditional
        Diagnostic & Recovery Panel (`Run As-Is`, `Resolve Missing Requirements`,
        and `Quit`) that stays muted/disabled during normal healthy operation
        and activates automatically if `launch.sh` passes `--preflight-issue`
        or if Developer Mode fault simulations are toggled.
      - Developer Options in Settings (`dev_mode`) exposing live fault simulation
        switches (`Simulate FFmpeg Missing`, `Simulate Asset Failure`,
        `Simulate Audio Backend Failure`) that dynamically trigger and test the
        Diagnostic & Recovery Panel without crashing the application.
      - Mode-exclusive interactive prompt cards that display EITHER choice
        buttons (for Y/n or strip/keep questions) OR a text input field (for
        written responses), never both simultaneously.

    Strict Separation of Concerns:
    Contains NO duplicated audio DSP math, container framing, or FFmpeg command
    construction. All operations delegate to `CassetteApp`, `TapeModem`,
    `TapeArchive`, `AudioHardware`, `DeviceManager`, `VideoCrusher`, and
    `build_announcement`.
"""

import os
import sys
sys.dont_write_bytecode = True

import base64
import builtins
import io
import json
import math
import queue
import re
import shutil
import threading
import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from Reely_Core.core.packet_registry import (
    PacketRegistry,
    check_gui_ram_preflight,
    is_packet_enabled_in_config,
)
from Reely_Core.audio.audio_hw import (
    AudioHardware,
    AudioHWError,
    AutoDecodeSquelchDaemon,
    DeviceManager,
    PilotToneDetector,
    ReelyRouteMonitor,
)
try:
    if not is_packet_enabled_in_config("Data_Archival"):
        raise ImportError("Data_Archival disabled in packet_config.json")
    from Reely_Core.Data_Archival.modem import ArchiveError, BlockTextCodec, ModemError, PROFILES, TapeArchive, TapeModem
except ImportError:
    ArchiveError = RuntimeError  # type: ignore[assignment,misc]
    ModemError = RuntimeError  # type: ignore[assignment,misc]
    BlockTextCodec = None  # type: ignore[assignment,misc]
    PROFILES = {"standard": {"name": "Standard (Data_Archival Missing)", "baud": 1200}}  # type: ignore[assignment]
    TapeArchive = None  # type: ignore[assignment,misc]
    TapeModem = None  # type: ignore[assignment,misc]

try:
    if not is_packet_enabled_in_config("Retro_Emu"):
        raise ImportError("Retro_Emu disabled in packet_config.json")
    from Reely_Core.Retro_Emu.sid_emulator import (
        MOS6510CPU,
        MOS6581SID,
        MysteryCassetteSandbox,
        RetroGameManager,
    )
except ImportError:
    MOS6510CPU = None  # type: ignore[assignment,misc]
    MOS6581SID = None  # type: ignore[assignment,misc]
    MysteryCassetteSandbox = None  # type: ignore[assignment,misc]
    RetroGameManager = None  # type: ignore[assignment,misc]

from Reely_Core.core.video_crush import (
    BYPASS_LIMIT_SEC,
    SAFE_LIMIT_SEC,
    ImageAndFormatManager,
    VideoCrusher,
)
from Reely_Core.audio.voice import build_announcement
from Reely_Core.audio.deck_calibration import (
    CalibrationManager,
    CalibrationProfile,
    DeckRegistry,
)
from Reely_Core.core.file_io import (
    find_latest_file_in_dirs,
    import_files_to_workspace,
    is_nbsc_vault_filename,
    open_in_file_manager,
    open_path_in_os,
)
try:
    if not is_packet_enabled_in_config("Data_Archival"):
        raise ImportError("Data_Archival disabled in packet_config.json")
    from Reely_Core.Data_Archival.vault_tags import (
        build_nbsc_vault_filename,
        format_honest_nbsc_stem,
        format_vault_display_label,
        is_cassette_audio_file,
        normalize_fps_boost_method,
        parse_vault_filename,
        resolve_decoder_hints_from_tags,
    )
except ImportError:
    def normalize_fps_boost_method(
        method: Optional[str],
        *,
        auto_director: bool = False,
    ) -> str:
        return "auto" if auto_director else str(method or "").strip().lower()

    def format_honest_nbsc_stem(
        stem: str,
        *,
        width: int,
        height: int,
        fps: float,
        channels: int,
        **_kwargs: Any,
    ) -> str:
        bn_s = os.path.basename(str(stem or "")).strip()
        root_s, ext_s = os.path.splitext(bn_s)
        clean_stem = (bn_s if (ext_s and re.match(r"^\.\d+fps(?:_|$)", ext_s, re.IGNORECASE)) else root_s) or "nbsc_clip"
        fps_tok = f"{round(max(0.25, float(fps)), 1):g}fps"
        ch_tok = "stereo" if int(channels) >= 2 else "mono"
        return f"{clean_stem}_{max(16, int(width))}x{max(16, int(height))}_{fps_tok}_{ch_tok}"

    def build_nbsc_vault_filename(base_name: str, *_args: Any, **_kwargs: Any) -> str:
        return f"{base_name}.wav.NBSC_plus"

    def format_vault_display_label(path_or_name: str, *_args: Any, **_kwargs: Any) -> str:
        return os.path.basename(str(path_or_name or ""))

    def is_cassette_audio_file(path_or_name: str) -> bool:
        bn = os.path.basename(str(path_or_name or "")).lower()
        return bn.endswith(".wav") or bn.endswith(".wav.") or is_nbsc_vault_filename(bn)

    def parse_vault_filename(_path_or_name: str) -> Optional[Any]:
        return None

    def resolve_decoder_hints_from_tags(_path_or_name: str) -> Dict[str, Any]:
        return {}
from Reely_Core.ui.gui_file_io import (
    open_gtk4_export_dialog,
    open_gtk4_import_dialog,
    open_tk_export_dialog,
    run_packet_import_flow,
    run_tk_packet_import_flow,
)
from Reely_Core.core.shortcuts import create_shortcut, shortcut_exists
from Reely_Core.ui.gui_calibration import build_gtk4_calibration_page, build_tk_calibration_page
from Reely_Core.ui.gui_dashboard import (
    build_gtk4_dashboard_page,
    build_tk_dashboard_page,
    resolve_startup_view,
    show_gtk4_shortcut_prompt,
)
from Reely_Core.ui.gui_packets import (
    PACKET_IDS as PACKET_CATALOG_IDS,
    build_gtk4_packets_page,
    build_tk_packets_page,
    set_widget_packet_locked,
    show_packet_install_prompt,
)
from Reely_Core.ui.gui_export_info import (
    build_gtk4_export_page,
    build_gtk4_info_page,
    build_tk_export_page,
    build_tk_info_page,
)

_DSP_EXPORT_NAMES = (
    "HardwareStressMode",
    "MIDINoteEvent",
    "MIDIToSIDCompiler",
    "MIDITranscriber",
    "ModernToRetroMusicTranslator",
    "SIDAudioPreprocessor",
)

_LAZY_NBSC_UI_EXPORTS: Dict[str, Tuple[str, str]] = {
    "build_gtk4_nbsc_live_page": ("Reely_Core.ui.gui_nbsc_live", "build_gtk4_nbsc_live_page"),
    "build_tk_nbsc_live_page": ("Reely_Core.ui.gui_nbsc_live", "build_tk_nbsc_live_page"),
    "build_gtk4_video_encoding_page": ("Reely_Core.ui.gui_video_encoding", "build_gtk4_video_encoding_page"),
    "build_tk_video_encoding_page": ("Reely_Core.ui.gui_video_encoding", "build_tk_video_encoding_page"),
}


def _ensure_dsp_loaded(root_dir: Optional[str] = None) -> None:
    """Lazy-bind heavy DSP symbols from `Reely_Core.Music.sid_converter` only if `Music` is enabled."""
    if not is_packet_enabled_in_config("Music", root_dir=root_dir):
        for _name in _DSP_EXPORT_NAMES:
            globals()[_name] = None
        return
    if all(globals().get(name) is not None for name in _DSP_EXPORT_NAMES):
        return
    try:
        import Reely_Core.Music.sid_converter as _sc
        for _name in _DSP_EXPORT_NAMES:
            globals()[_name] = getattr(_sc, _name)
    except ImportError:
        for _name in _DSP_EXPORT_NAMES:
            globals()[_name] = None


class _FallbackHardwareStressMode:
    """Lightweight stub used when the optional `Music` packet is disabled or absent."""

    ALL_MODES = ("safe", "stressful", "damaging")
    _PROFILES = {
        "safe": {"label": "[Safe]", "description": "Standard C64 SID register rate (Music packet inactive)."},
        "stressful": {"label": "[Stressful]", "description": "Elevated SID multiplexing (Music packet inactive)."},
        "damaging": {"label": "[Damaging]", "description": "Maximum SID register churn (Music packet inactive)."},
    }

    @classmethod
    def normalize(cls, mode_key: Optional[str]) -> str:
        k = str(mode_key or "safe").strip().lower()
        return k if k in cls._PROFILES else "safe"

    @classmethod
    def get_profile(cls, mode_key: Optional[str]) -> Dict[str, str]:
        return dict(cls._PROFILES[cls.normalize(mode_key)])


def _stress_api() -> Any:
    """Return `HardwareStressMode` when Music is enabled, else a safe stub without importing Music."""
    if not is_packet_enabled_in_config("Music"):
        return _FallbackHardwareStressMode
    try:
        api = __getattr__("HardwareStressMode")
        return api if api is not None else _FallbackHardwareStressMode
    except Exception:
        return _FallbackHardwareStressMode


def __getattr__(name: str) -> Any:
    if name in _DSP_EXPORT_NAMES:
        _ensure_dsp_loaded()
        return globals()[name]
    if name in _LAZY_NBSC_UI_EXPORTS:
        if not is_packet_enabled_in_config("NBSC_Plus"):
            return None
        mod_name, attr_name = _LAZY_NBSC_UI_EXPORTS[name]
        import importlib
        mod = importlib.import_module(mod_name)
        val = getattr(mod, attr_name)
        globals()[name] = val
        return val
    raise AttributeError(f"module 'gui' has no attribute {name!r}")

from Reely_Core.core.paths import (
    PROJECT_ROOT as BASE_DIR,
    ASSETS_DIR,
    GUI_SETTINGS_FILE as SETTINGS_FILE,
    assets_dir_for,
    core_workspace_dirs_for,
    gui_settings_path_for,
    settings_dir_for,
    workspace_dirs_for,
)

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")

# Catalog of registered assets inside assets/ (integrating custom Reely & SVGrepo icon pack)
ICON_BASENAMES: Dict[str, str] = {
    "reely_logo": "reely_logo",                            # Brand cassette graphic (HeaderBar, Sidebar, Splash)
    "spool_selector": "Cass_spool_selector",               # Center Dashboard rotary tape spool selector
    "system": "system_icon",                               # System category, Live CRT monitor & Diagnostics header
    "file": "file_icon",                                   # Data & Archival category, Export File & Info header
    "video": "video_icon",                                 # Video Encoding header, Encode NBSC+ & Simplify Image
    "audio": "audio_icon",                                 # Tape Transport category, Play to Deck & Monitor route
    "settings": "settings_icon",                           # Bottom-locked Settings button & Settings header
    "play_icon": "play_icon",                              # Retro Sandbox category & Confirm Play Retro Tape
    "cassette": "cassette_icon",                           # Calibration category, Encode to Tape & Busy badge
    "games": "game-controller-svgrepo-com",                # Legacy / Games tab icon
    "joystick": "joystick-svgrepo-com",                    # Export .prg action icon
    "joystick_alt": "joystick-svgrepo-com(1)",             # Retro emulator boot / Confirm Boot Game icon
    "music": "music-svgrepo-com",                          # Audio -> MIDI -> SID Music Translator tab icon
    "shield": "shield-svgrepo-com",                        # Mystery Sandbox, [Safe] mode & Inspect Hardware icon
    "volume_knob": "volume-knob-svgrepo-com",              # Audio Hardware, Test Cable VU & [Stressful] mode icon
    "volume_high": "volume-high-svgrepo-com",              # High volume (>=50%), Play SID, Start Countdown & Sweep
    "volume_low": "volume-low-svgrepo-com",                # Low volume (1-49%) header icon
    "volume_none": "volume-none-svgrepo-com",              # Muted volume & Stop audio icon
    "skull": "skull-svgrepo-com",                          # Force Abort / alert badge icon
    "skull_alt": "skull-svgrepo-com(1)",                   # [Damaging] stress mode & Recovery Diagnostics header
    "microphone": "microphone-svgrepo-com",                # Record from Deck tab & Manual Record icon
    "microphone_alt": "microphone-svgrepo-com(1)",         # Arm Auto-Decode DCD & 4-Part Return Capture icon
    "code_block": "code-block-svgrepo-com",                # Text & Data Storage, Info & MIDI extraction icon
    "cog": "cog-svgrepo-com",                              # Save Calibration Preferences & B&W / config actions
    "checkmark": "checkmark-svgrepo-com",                  # Confirmation / Execute / Restore action icon
    "delete": "delete-svgrepo-com",                        # Stop / Delete / Clear action icon
    "circle_dots": "circle-3-dots-horizontal-svgrepo-com", # Bulk File Archive & Refresh Vault icon
    "dots_h": "dots-horizontal-svgrepo-com",               # Video Archival crusher & Pause frame icon
    "dots_v": "dots-vertical-svgrepo-com",                 # Side Terminal Pipeline & Self-Test Logs icon
}

REQUIRED_ICON_KEYS: Tuple[str, ...] = (
    "system",
    "file",
    "video",
    "audio",
    "settings",
    "cassette",
    "games",
)

SECTION_ICON_KEY: Dict[str, str] = {
    "dashboard": "reely_logo",
    "text_storage": "code_block",
    "sandbox": "shield",
    "music_trans": "music",
    "convert": "circle_dots",
    "crush": "dots_h",
    "video_encode": "video",
    "nbsc_live": "system",
    "export_file": "file",
    "games": "games",
    "play": "audio",
    "record": "microphone",
    "optical_disc": "play_icon",
    "decode": "checkmark",
    "hardware": "volume_knob",
    "calibration": "volume_knob",
    "info": "code_block",
    "diagnostics": "dots_v",
    "packets": "code_block",
    "recovery": "skull_alt",
    "settings": "settings",
}

SIDEBAR_CATEGORIES: Tuple[Dict[str, Any], ...] = (
    {
        "key": "cat_data",
        "label": "Data & Archival",
        "icon": "file",
        "subtitle": "Offline UTF-8 text blocks and CRC32/SHA-256 compressed tape archives.",
        "items": (
            ("Text & Data Storage", "text_storage", "Encode & demodulate plain UTF-8 text blocks"),
            ("Bulk File Archive", "convert", "Pack files into modular cassette WAV albums"),
            ("Export File", "export_file", "Flip .wav.NBSC_plus vault files into standard playable .wav in ~/Downloads"),
        ),
        "extra_pills": (
            ("Decode Saved WAV", "decode"),
        ),
    },
    {
        "key": "cat_media",
        "label": "Media & Music",
        "icon": "music",
        "subtitle": "Polyphonic C64 SID translation, video archival, NBSC+ encoding & live reception.",
        "items": (
            ("Music Translator", "music_trans", "4-stage Audio -> MIDI -> 3-voice SID & .prg"),
            ("Video Archival", "crush", "10-stage Video Crusher, KCS baud archival & Image Format Converter"),
            ("Video Encoding", "video_encode", "Dedicated NBSC+ analog video encode/decode workspace with empirical tape caps"),
            ("Live NBSC+ Video", "nbsc_live", "Real-time buffered NBSC+ cassette video receiver & monitor"),
        ),
        "extra_pills": (),
    },
    {
        "key": "cat_retro",
        "label": "Retro Sandbox",
        "icon": "play_icon",
        "subtitle": "Non-destructive cassette inspection and MOS 6510/6581 emulation.",
        "items": (
            ("Mystery Sandbox", "sandbox", "Inspect unknown tape WAV headers before execution"),
            ("Legacy / Games", "games", "Emulate .prg / .sid / retro binaries"),
        ),
        "extra_pills": (),
    },
    {
        "key": "cat_transport",
        "label": "Tape Transport",
        "icon": "audio",
        "subtitle": "Analog cassette playback, recording, PipeWire routing & Auto-Decode DCD.",
        "items": (
            ("Play to Deck", "play", "Countdown & stream cassette WAV to analog deck"),
            ("Record from Deck", "record", "Capture 48kHz WAV & Auto-Decode Squelch (DCD)"),
            ("Optical Disc", "optical_disc", "Burn single/multi-track Audio CDs, queue in-progress encodes & swipe discs"),
            ("Audio Hardware", "hardware", "Configure PipeWire/Pulse jacks & test cable meter"),
        ),
        "extra_pills": (
            ("Decode Saved WAV", "decode"),
        ),
    },
    {
        "key": "cat_calibration",
        "label": "Calibration",
        "icon": "cassette",
        "subtitle": "Non-destructive cassette deck speed, wow/flutter, ceiling & noise profiling.",
        "items": (
            ("Deck Calibration", "calibration", "Tape type, multi-tone sweep & encoding target compensation"),
        ),
        "extra_pills": (),
    },
    {
        "key": "cat_info",
        "label": "Info",
        "icon": "file",
        "subtitle": "NBSC+ `.wav.NBSC_plus` vault suffix format documentation & manual `.wav` fallback.",
        "items": (
            ("Vault Format & Info", "info", "Inspect `.wav.NBSC_plus` tags & manual WAV recovery steps"),
        ),
        "extra_pills": (),
    },
    {
        "key": "cat_packets",
        "label": "Installed Packets",
        "icon": "code_block",
        "subtitle": "Manage modular Reely feature packets, read packet info & configure install prompts.",
        "items": (
            ("Packet Manager", "packets", "Inspect feature packets, read documentation & manage install prompts"),
        ),
        "extra_pills": (),
    },
    {
        "key": "cat_system",
        "label": "System",
        "icon": "system",
        "subtitle": "Environment diagnostics, loopback self-test, logs & workspace settings.",
        "items": (
            ("Diagnostics", "recovery", "Inspect startup & preflight recovery checks"),
            ("Self-Test & Logs", "diagnostics", "Run loopback modem test & view activity logs"),
            ("Settings", "settings", "Configure automation, developer & SID defaults"),
        ),
        "extra_pills": (),
    },
)

PAGE_TO_CATEGORY: Dict[str, str] = {}
for _cat in SIDEBAR_CATEGORIES:
    for _lbl, _key, _desc in _cat["items"]:
        PAGE_TO_CATEGORY[_key] = _cat["key"]
    for _lbl, _key in _cat.get("extra_pills", ()):
        PAGE_TO_CATEGORY.setdefault(_key, _cat["key"])
PAGE_TO_CATEGORY.setdefault("decode", "cat_data")


def compute_aurora_strip_hex(norm_x: float) -> str:
    """
    Procedurally compute the 'Deep Red Aurora' RGB hex at normalized horizontal
    position `norm_x` in [0.0, 1.0].

    Bleeds deep crimson smoothly leftward from the right-hand terminal boundary
    (`norm_x == 1.0`) and fades completely to pitch-black (`#0d0d0d`) at or left
    of `norm_x == 0.50` before reaching the horizontal center of the workspace.
    """
    if norm_x <= 0.50:
        return "#0d0d0d"
    t = max(0.0, min(1.0, (float(norm_x) - 0.50) / 0.50))
    # Smooth quadratic + sine ease for a subtle velvet aurora falloff
    eased = (t * t) * (0.65 + 0.35 * t)
    r = int(round(13 + (88 - 13) * eased))
    g = int(round(13 + (10 - 13) * eased))
    b = int(round(13 + (18 - 13) * eased))
    return f"#{max(0, min(255, r)):02x}{max(0, min(255, g)):02x}{max(0, min(255, b)):02x}"


def strip_ansi(text: str) -> str:
    """Removes terminal ANSI color/style escape sequences for clean GUI display."""
    return ANSI_ESCAPE_RE.sub("", text)


def get_asset_icon_path(
    icon_key: str,
    root_dir: str = BASE_DIR,
    prefer_svg: bool = False,
    simulate_asset_failure: bool = False,
) -> Optional[str]:
    """
    Resolves the filesystem path for a registered `icon_key` ('system', 'file',
    'video', 'audio', 'settings', 'cassette', 'games') inside `assets/`.

    If `icon_key == 'games'` (`play_icon`) is not yet present on disk, falls back
    gracefully to `cassette_icon`. Returns None if `simulate_asset_failure` is True.
    """
    if simulate_asset_failure:
        return None
    base = ICON_BASENAMES.get(icon_key, icon_key)
    exts = (".svg", ".png") if prefer_svg else (".png", ".svg")
    search_dirs = (
        assets_dir_for(root_dir),
        os.path.join(root_dir, "assets"),
        settings_dir_for(root_dir),
        os.path.join(root_dir, "logs"),
        root_dir,
    )
    for folder in search_dirs:
        for ext in exts:
            candidate = os.path.join(folder, base + ext)
            if os.path.isfile(candidate):
                return candidate
    if icon_key in ("games", "shield", "skull"):
        return get_asset_icon_path(
            "cassette",
            root_dir=root_dir,
            prefer_svg=prefer_svg,
            simulate_asset_failure=simulate_asset_failure,
        )
    if icon_key in ("music", "volume_knob", "microphone"):
        return get_asset_icon_path(
            "audio",
            root_dir=root_dir,
            prefer_svg=prefer_svg,
            simulate_asset_failure=simulate_asset_failure,
        )
    if icon_key == "code_block":
        return get_asset_icon_path(
            "file",
            root_dir=root_dir,
            prefer_svg=prefer_svg,
            simulate_asset_failure=simulate_asset_failure,
        )
    return None


def find_icon_png(root_dir: str = BASE_DIR, simulate_asset_failure: bool = False) -> Optional[str]:
    """
    Returns the primary application PNG icon path (`assets/system_icon.png` or
    fallback `icon.png` / `logo.png`) for `tk.PhotoImage` / `root.iconphoto()`.
    """
    if simulate_asset_failure:
        return None
    primary = get_asset_icon_path("system", root_dir=root_dir, prefer_svg=False)
    if primary and primary.lower().endswith(".png"):
        return primary
    for name in ("icon.png", "logo.png"):
        for sub in (os.path.join("Assets_n_Data", "assets"), "assets", ""):
            p = os.path.join(root_dir, sub, name) if sub else os.path.join(root_dir, name)
            if os.path.isfile(p):
                return p
    return None


class SettingsManager:
    """
    Manages persistent GUI, workflow automation, and developer simulation
    preferences stored in `logs/gui_settings.json`.
    """

    DEFAULTS: Dict[str, Any] = {
        "open_last_view_on_launch": False,
        "last_active_view": "",
        "force_automate": False,
        "enforce_gui": False,
        "simpler_gui": False,
        "auto_monochrome": False,
        "auto_strip_audio": False,
        "default_voice_intro": True,
        "show_pipeline": False,
        "increment_limit": 0,
        "simplify_images": False,
        "retro_auto_recognize": True,
        "emu_c64": True,
        "emu_zx_cpc": True,
        "emu_msx_atari": True,
        "emu_bbc_apple": True,
        "dev_mode": False,
        "sid_playback_duration": 60,
        "music_conversion_max_duration": 120,
        "sid_stress_mode": "safe",
        "keep_extracted_midi": True,
        "omni_mode": False,
        "legato_gap_ms": 80,
        "min_blip_duration_ms": 30,
        "auto_open_live_nbsc": True,
        "live_nbsc_buffer_mode": "auto",
        "live_nbsc_volume": 80,
        "live_nbsc_muted": False,
        "live_nbsc_v2_crt": True,
        "override_empirical_limits": False,
        "nbsc_v2_save_encoding_graphs": False,
        "cd_optical_mode": False,
        "cd_buffer_profile": "live",
        "cd_device": "",
        "cd_burner_backend": "auto",
        "cd_write_speed": 4,
        "cd_burn_settle_sec": 10,
        "suppress_packet_install_prompt": False,
        "shortcut_prompted": False,
        "sim_missing_ffmpeg": False,
        "sim_missing_assets": False,
        "sim_missing_audio": False,
    }

    _cached_cfg: Optional[Dict[str, Any]] = None
    _cached_mtime: float = -1.0
    _cached_key: Optional[Tuple[str, int, int]] = None

    @classmethod
    def load(cls, settings_path: Optional[str] = None) -> Dict[str, Any]:
        """Loads settings from `gui_settings.json` with mtime_ns+size caching, merging with defaults."""
        path = str(settings_path or SETTINGS_FILE)
        if os.path.isfile(path):
            try:
                st = os.stat(path)
                cache_key = (os.path.abspath(path), int(st.st_mtime_ns), int(st.st_size))
                if (
                    cls._cached_cfg is not None
                    and cls._cached_mtime >= 0.0
                    and cls._cached_key == cache_key
                ):
                    return dict(cls._cached_cfg)
                cfg: Dict[str, Any] = dict(cls.DEFAULTS)
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    for k, default_val in cls.DEFAULTS.items():
                        if k in data:
                            if isinstance(default_val, bool):
                                cfg[k] = bool(data[k])
                            elif isinstance(default_val, int):
                                if k == "increment_limit":
                                    cfg[k] = max(0, min(100, int(data[k])))
                                elif k in ("sid_playback_duration", "music_conversion_max_duration"):
                                    cfg[k] = max(5, min(600, int(data[k])))
                                elif k == "legato_gap_ms":
                                    cfg[k] = max(0, min(300, int(data[k])))
                                elif k == "min_blip_duration_ms":
                                    cfg[k] = max(0, min(200, int(data[k])))
                                else:
                                    cfg[k] = int(data[k])
                            elif isinstance(default_val, str):
                                cfg[k] = str(data[k]) if isinstance(data[k], str) else default_val
                            else:
                                cfg[k] = data[k]
                cls._cached_cfg = dict(cfg)
                cls._cached_mtime = float(st.st_mtime)
                cls._cached_key = cache_key
                return cfg
            except Exception:
                pass
        return dict(cls.DEFAULTS)

    @classmethod
    def save(cls, settings: Dict[str, Any], settings_path: Optional[str] = None) -> None:
        """Atomically persists settings to `gui_settings.json` and updates cache."""
        path = str(settings_path or SETTINGS_FILE)
        try:
            s_dir = os.path.dirname(os.path.abspath(path))
            os.makedirs(s_dir, exist_ok=True)
            tmp_path = os.path.join(s_dir, f".gui_settings_{os.getpid()}.tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
            cls._cached_cfg = dict(settings)
            if os.path.isfile(path):
                st = os.stat(path)
                cls._cached_mtime = float(st.st_mtime)
                cls._cached_key = (os.path.abspath(path), int(st.st_mtime_ns), int(st.st_size))
        except Exception:
            pass


class PreflightAuditor:
    """
    Audits runtime dependencies (core binaries, Python modules, asset icons, and
    configuration files) and merges any CLI `--preflight-issue` reports or active
    Developer Mode fault simulations.
    """

    @staticmethod
    def audit(
        root_dir: str = BASE_DIR,
        settings: Optional[Dict[str, bool]] = None,
        external_report: Optional[str] = None,
    ) -> List[str]:
        """
        Inspects the environment and returns a list of diagnostic issue strings
        prefixed with `[FATAL]` or `[WARNING]`. An empty list means 100% healthy.
        """
        if settings is None:
            settings = SettingsManager.load()

        issues: List[str] = []

        # 1. Include external report passed from launch.sh (--preflight-issue)
        if external_report:
            for line in external_report.splitlines():
                clean = line.strip()
                if clean and clean not in issues:
                    issues.append(clean)

        sim_ffmpeg = settings.get("dev_mode", False) and settings.get("sim_missing_ffmpeg", False)
        sim_assets = settings.get("dev_mode", False) and settings.get("sim_missing_assets", False)
        sim_audio = settings.get("dev_mode", False) and settings.get("sim_missing_audio", False)

        # 2. Core Binaries (ffmpeg, ffprobe)
        for bin_name in ("ffmpeg", "ffprobe"):
            if sim_ffmpeg or not shutil.which(bin_name):
                msg = f"[FATAL] Missing core binary: '{bin_name}' (required for media transcoding and resampling)"
                if sim_ffmpeg:
                    msg += " [Simulated via Developer Mode]"
                if msg not in issues:
                    issues.append(msg)

        # 3. Audio Hardware Backend (`sounddevice` primary; Linux CLI binaries fallback)
        import importlib.util as _imp_util
        has_sd = _imp_util.find_spec("sounddevice") is not None
        if sim_audio:
            msg = "[WARNING] Audio backend unavailable ('sounddevice' / OS driver check) [Simulated via Developer Mode]"
            if msg not in issues:
                issues.append(msg)
        elif not has_sd:
            if sys.platform.startswith("linux"):
                if not shutil.which("pactl"):
                    msg = "[WARNING] Missing 'sounddevice' and audio control binary: 'pactl' (install with: pip install sounddevice)"
                    if msg not in issues:
                        issues.append(msg)
                if not (shutil.which("pw-play") or shutil.which("paplay") or shutil.which("aplay")):
                    msg = "[WARNING] Missing 'sounddevice' and audio playback binary: expected 'pw-play', 'paplay', or 'aplay'"
                    if msg not in issues:
                        issues.append(msg)
            else:
                msg = "[WARNING] Missing Python audio backend: 'sounddevice' (install with: pip install sounddevice)"
                if msg not in issues:
                    issues.append(msg)

        # 4. Asset & Project Integrity
        assets_dir = assets_dir_for(root_dir)
        if not os.path.isdir(assets_dir) and os.path.isdir(os.path.join(root_dir, "assets")):
            assets_dir = os.path.join(root_dir, "assets")
        if sim_assets or not os.path.isdir(assets_dir):
            msg = "[WARNING] Broken or missing 'Assets_n_Data/assets/' directory (UI icons unavailable; using text fallback)"
            if sim_assets:
                msg += " [Simulated via Developer Mode]"
            if msg not in issues:
                issues.append(msg)
        else:
            for key in REQUIRED_ICON_KEYS:
                base = ICON_BASENAMES[key]
                png_file = os.path.join(assets_dir, f"{base}.png")
                svg_file = os.path.join(assets_dir, f"{base}.svg")
                if not os.path.isfile(png_file) and not os.path.isfile(svg_file):
                    issues.append(f"[WARNING] Missing registered asset icon for '{key}': expected Assets_n_Data/assets/{base}.png")

        # 5. Core Python Modules
        for py_mod in (
            "main.py",
            os.path.join("Reely_Core", "__init__.py"),
            os.path.join("Reely_Core", "core", "__init__.py"),
            os.path.join("Reely_Core", "core", "paths.py"),
            os.path.join("Reely_Core", "core", "app.py"),
            os.path.join("Reely_Core", "core", "diagnostics.py"),
            os.path.join("Reely_Core", "core", "empirical_limits.py"),
            os.path.join("Reely_Core", "core", "file_io.py"),
            os.path.join("Reely_Core", "core", "packet_registry.py"),
            os.path.join("Reely_Core", "core", "video_crush.py"),
            os.path.join("Reely_Core", "ui", "__init__.py"),
            os.path.join("Reely_Core", "ui", "gui.py"),
            os.path.join("Reely_Core", "ui", "gui_dashboard.py"),
            os.path.join("Reely_Core", "ui", "gui_packets.py"),
            os.path.join("Reely_Core", "ui", "gui_file_io.py"),
            os.path.join("Reely_Core", "ui", "gui_nbsc_live.py"),
            os.path.join("Reely_Core", "ui", "gui_video_encoding.py"),
            os.path.join("Reely_Core", "ui", "gui_calibration.py"),
            os.path.join("Reely_Core", "ui", "gui_export_info.py"),
            os.path.join("Reely_Core", "audio", "__init__.py"),
            os.path.join("Reely_Core", "audio", "audio_hw.py"),
            os.path.join("Reely_Core", "audio", "deck_calibration.py"),
            os.path.join("Reely_Core", "audio", "voice.py"),
        ):
            if not os.path.isfile(os.path.join(root_dir, py_mod)):
                issues.append(f"[FATAL] Missing core project module: '{py_mod}'")

        return issues

    @staticmethod
    def has_fatal_issues(issues: List[str]) -> bool:
        """Returns True if any detected issue is marked `[FATAL]`."""
        return any(i.startswith("[FATAL]") for i in issues)

    @classmethod
    def resolve_missing_requirements(
        cls,
        root_dir: str = BASE_DIR,
        settings: Optional[Dict[str, bool]] = None,
    ) -> Tuple[List[str], str]:
        """
        Re-scans the environment, repairs missing directories/config files, clears
        simulated Developer Mode fault flags if active, and generates actionable
        package manager remediation instructions for any remaining missing binaries.

        Returns:
            Tuple of `(remaining_issues, resolution_log_text)`.
        """
        req_settings_path = gui_settings_path_for(root_dir)
        if settings is None:
            settings = SettingsManager.load(settings_path=req_settings_path)

        actions_taken: List[str] = ["--- Environment Recovery & Requirement Resolution ---"]

        # 1. Ensure core directories, verified packet directories, and Assets_n_Data/assets/ exist
        pkt_reg = PacketRegistry(root_dir, create_dirs=False)
        for d_path in (*core_workspace_dirs_for(root_dir), *pkt_reg.installed_workspace_dirs(), assets_dir_for(root_dir)):
            if not os.path.isdir(d_path):
                try:
                    os.makedirs(d_path, exist_ok=True)
                    rel_lbl = os.path.relpath(d_path, root_dir)
                    actions_taken.append(f"[FIXED] Recreated missing directory: {rel_lbl}/")
                except Exception as e:
                    actions_taken.append(f"[ERROR] Failed to create {d_path}/: {e}")

        # 2. Reset simulated developer faults if any were active
        sim_cleared = False
        for sim_key in ("sim_missing_ffmpeg", "sim_missing_assets", "sim_missing_audio"):
            if settings.get(sim_key, False):
                settings[sim_key] = False
                sim_cleared = True
                actions_taken.append(f"[FIXED] Cleared Developer Mode simulation flag: '{sim_key}'")
        if sim_cleared:
            SettingsManager.save(settings, settings_path=req_settings_path)

        # 3. Validate or repair Reely_Core/User_data/Settings and affiliate/gui_settings.json
        SettingsManager.save(settings, settings_path=req_settings_path)
        actions_taken.append("[OK] Verified configuration integrity in 'Reely_Core/User_data/Settings and affiliate/gui_settings.json'.")

        # 4. Re-audit environment
        remaining = cls.audit(root_dir=root_dir, settings=settings, external_report=None)
        if not remaining:
            actions_taken.append("[SUCCESS] All core binaries, Python packages, and assets are healthy!")
        else:
            actions_taken.append(f"[NOTICE] {len(remaining)} issue(s) still require package installation:")
            if sys.platform == "win32":
                actions_taken.append("  Recommended remediation commands for Windows:")
                actions_taken.append("    * FFmpeg Binary           : winget install Gyan.FFmpeg")
                actions_taken.append("    * Python Audio Backend    : pip install sounddevice")
            elif sys.platform == "darwin":
                actions_taken.append("  Recommended remediation commands for macOS:")
                actions_taken.append("    * FFmpeg Binary           : brew install ffmpeg")
                actions_taken.append("    * Python Audio Backend    : pip install sounddevice")
            else:
                actions_taken.append("  Recommended remediation commands for Bazzite / Fedora Atomic / Linux:")
                actions_taken.append("    * Fedora Atomic / Bazzite : rpm-ostree install ffmpeg pulseaudio-utils")
                actions_taken.append("    * Standard Fedora / RHEL  : sudo dnf install ffmpeg pulseaudio-utils pipewire-utils")
                actions_taken.append("    * Debian / Ubuntu         : sudo apt install ffmpeg pulseaudio-utils pipewire-bin")
                actions_taken.append("    * Python Audio Backend    : pip install sounddevice")

        return remaining, "\n".join(actions_taken)


class WorkspaceFolderWatcher:
    """
    Lightweight, cross-frontend directory monitor for all managed workspace folders:
      - `to_convert/`
      - `export/`
      - `received_audio/`
      - `converted_files/` (and restored_* subdirectories)
      - `cassette_data/`, `cassette_data/text/`, `cassette_data/music_conversions/`, `cassette_data/legacy_games/`
      - `logs/`
      - `nbsc_rd_results/wav/` (if present)
      - project root (`root_dir`)

    Computes a fast directory-entry snapshot `(dir_path, name, is_dir, size_bytes, mtime_ns)`
    so both GTK 4 (via `Gio.FileMonitor` + periodic `GLib.timeout_add`) and Tkinter
    (via `root.after`) automatically refresh all file lists whenever any file is added,
    moved in/out, renamed, modified, or deleted in any folder while the application is open.
    """

    _IGNORED_NAMES = {"__pycache__", "tape_activity.log", ".git"}

    @classmethod
    def watched_directories(cls, app: Any) -> List[str]:
        raw_dirs: List[str] = [
            getattr(app, "to_convert_dir", ""),
            getattr(app, "export_dir", ""),
            getattr(app, "received_dir", ""),
            getattr(app, "converted_dir", ""),
            getattr(app, "cassette_data_dir", ""),
            getattr(app, "cassette_text_dir", ""),
            getattr(app, "cassette_music_dir", ""),
            getattr(app, "cassette_games_dir", ""),
            getattr(app, "logs_dir", ""),
            getattr(app, "decks_dir", ""),
            getattr(app, "retro_emu_dir", ""),
            getattr(app, "root_dir", ""),
        ]
        root_dir = getattr(app, "root_dir", "")
        if root_dir:
            raw_dirs.append(os.path.join(root_dir, "nbsc_rd_results", "wav"))
            raw_dirs.append(os.path.join(os.path.dirname(root_dir), "nbsc_rd_results", "wav"))
        for parent_attr in ("to_convert_dir", "export_dir", "converted_dir"):
            parent_dir = getattr(app, parent_attr, "")
            if parent_dir and os.path.isdir(parent_dir):
                try:
                    with os.scandir(parent_dir) as it:
                        for entry in sorted(it, key=lambda e: e.name):
                            if entry.is_dir() and not entry.name.startswith(".") and entry.name != "__pycache__":
                                raw_dirs.append(entry.path)
                except OSError:
                    pass

        seen = set()
        out: List[str] = []
        for d in raw_dirs:
            if not d:
                continue
            ap = os.path.abspath(d)
            if ap not in seen and os.path.isdir(ap):
                seen.add(ap)
                out.append(ap)
        return out

    @classmethod
    def compute_snapshot(cls, app: Any) -> Tuple[Tuple[str, str, bool, int, int], ...]:
        items: List[Tuple[str, str, bool, int, int]] = []
        for d in cls.watched_directories(app):
            try:
                with os.scandir(d) as it:
                    for entry in sorted(it, key=lambda e: e.name):
                        name = entry.name
                        if (
                            name.startswith(".")
                            or name.startswith("ABOUT_")
                            or name.startswith("DROP_FILES")
                            or name in cls._IGNORED_NAMES
                            or "_loop_" in name
                        ):
                            continue
                        try:
                            is_d = entry.is_dir(follow_symlinks=False)
                            st = entry.stat(follow_symlinks=False)
                            sz = 0 if is_d else int(st.st_size)
                            mt = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
                            items.append((d, name, is_d, sz, mt))
                        except OSError:
                            continue
            except OSError:
                continue
        return tuple(items)


def classify_prompt(question: str) -> Tuple[str, List[Tuple[str, str]]]:
    """
    Inspects an interactive pipeline prompt string and classifies whether it
    should be answered via dedicated choice buttons ('buttons') or via text
    entry ('text').
    """
    q_low = question.lower()
    if "(delete/save)" in q_low:
        return "buttons", [
            ("Delete Loop File(s)", "delete"),
            ("Save Current File", "save"),
        ]
    if "(keep/convert)" in q_low:
        return "buttons", [
            ("Keep Original Format (Bit-Exact)", "keep"),
            ("Convert for Simplicity (.jpg)", "convert"),
        ]
    if "(strip/keep)" in q_low:
        return "buttons", [
            ("Strip Audio (Recommended)", "strip"),
            ("Keep Audio", "keep"),
        ]
    if "[y/c]" in q_low:
        return "buttons", [
            ("Refresh Now", "y"),
            ("Cancel", "c"),
        ]
    if "monochrome" in q_low and ("y/n" in q_low or "[y/n]" in q_low):
        return "buttons", [
            ("Yes - Convert to Monochrome (B&W)", "y"),
            ("No - Skip Monochrome", "n"),
        ]
    if "[y/n]" in q_low or "y/n" in q_low:
        return "buttons", [
            ("Yes", "y"),
            ("No", "n"),
        ]
    return "text", []


class _GUIStdoutStream(io.TextIOBase):
    """
    Thread-safe `sys.stdout` interceptor that forwards pipeline `print()` output
    both to the original terminal stdout and to the GUI's side pipeline drawer.
    """

    def __init__(self, orig_stdout: Any, log_callback: Callable[[str], None]):
        self._orig = orig_stdout
        self._log_cb = log_callback

    def write(self, s: str) -> int:
        if self._orig:
            try:
                self._orig.write(s)
            except Exception:
                pass
        clean = strip_ansi(s)
        if clean:
            self._log_cb(clean)
        return len(s)

    def flush(self) -> None:
        if self._orig:
            try:
                self._orig.flush()
            except Exception:
                pass


class CassetteGUIBridge:
    """
    Toolkit-agnostic presentation controller that connects GUI views to the
    existing `CassetteApp`, `TapeModem`, `TapeArchive`, `AudioHardware`,
    `DeviceManager`, and `VideoCrusher` methods without duplicating pipeline logic.
    """

    def __init__(
        self,
        app: Any,
        log_callback: Callable[[str], None],
        prompt_callback: Callable[[str, str], str],
        refresh_callback: Callable[[], None],
        status_callback: Optional[Callable[[str], None]] = None,
        busy_callback: Optional[Callable[[bool, str], None]] = None,
        increment_callback: Optional[Callable[[int, int, str], None]] = None,
        progress_callback: Optional[Callable[[float, str], None]] = None,
    ):
        self.app = app
        self.log_cb = log_callback
        self.prompt_cb = prompt_callback
        self.refresh_cb = refresh_callback
        self.status_cb = status_callback or (lambda _: None)
        self.busy_cb = busy_callback or (lambda _b, _lbl: None)
        self.inc_cb = increment_callback or (lambda _c, _l, _s: None)
        self.progress_cb = progress_callback or (lambda _f, _lbl: None)
        self.settings = SettingsManager.load()
        self._busy = False
        self.last_sandbox_inspection: Optional[Dict[str, Any]] = None
        self._dcd_daemon: Optional[AutoDecodeSquelchDaemon] = None
        self._dcd_op_lock = threading.Lock()
        self._eject_lock = threading.Lock()
        self._eject_debounce_until: float = 0.0
        self._active_live_controller: Optional[Any] = None
        self._encode_tickets_lock = threading.Lock()
        self._encode_tickets: List[Any] = []
        self._burn_queue: Optional[Any] = None
        self._burn_queue_lock = threading.Lock()
        self._burn_queue_listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._ticket_listeners: List[Callable[[], None]] = []

    def register_live_controller(self, ctrl: Any) -> None:
        """Register the active `NBSCLiveController` so global eject stops CD-DA feeds cleanly."""
        self._active_live_controller = ctrl

    def eject_optical_drive(
        self,
        device: Optional[str] = None,
        *,
        backend: Optional[Any] = None,
        debounce_sec: float = 1.5,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> Dict[str, Any]:
        """
        Stop any active CDDA reader / live session cleanly, enforce `~1.5s` debounce,
        and unlock + eject the configured optical disc without raising `EBUSY`.
        """
        now = float((now_fn or time.monotonic)())
        with self._eject_lock:
            if now < self._eject_debounce_until:
                return {
                    "ok": False,
                    "debounced": True,
                    "device": str(device or self.settings.get("cd_device") or ""),
                    "message": "Eject already in progress...",
                }
            self._eject_debounce_until = now + max(0.0, float(debounce_sec))

        ctrl = self._active_live_controller
        if ctrl is not None and hasattr(ctrl, "stop_local_playback"):
            try:
                ctrl.stop_local_playback()
            except Exception:
                pass
        if self._burn_queue is not None:
            try:
                self._burn_queue.cancel_all()
            except Exception:
                pass

        from Reely_Core.NBSC_Plus.optical_cd import eject_drive, stop_active_readers

        target_dev = str(device or self.settings.get("cd_device") or "").strip() or None
        stop_active_readers(target_dev)
        ok, msg = eject_drive(target_dev, backend=backend)
        self.log_cb(f"\n[OPTICAL EJECT] {msg}\n")
        self.status_cb(msg)
        if getattr(self.app, "logger", None) is not None and hasattr(self.app.logger, "log"):
            try:
                self.app.logger.log(
                    "OPTICAL_EJECT",
                    "SUCCESS" if ok else "FAILED",
                    {"Device": target_dev or "auto", "Message": msg},
                )
            except Exception:
                pass
        return {
            "ok": bool(ok),
            "debounced": False,
            "device": target_dev or "",
            "message": msg,
        }

    def reload_settings(self) -> Dict[str, Any]:
        """Reloads settings from disk and returns the updated dictionary."""
        self.settings = SettingsManager.load()
        return self.settings

    def update_setting(self, key: str, value: Any) -> None:
        """Updates a single setting key and persists to `logs/gui_settings.json`."""
        if key == "increment_limit":
            self.settings[key] = max(0, min(100, int(value)))
        elif key in ("sid_playback_duration", "music_conversion_max_duration"):
            self.settings[key] = max(5, min(600, int(value)))
        elif key == "legato_gap_ms":
            self.settings[key] = max(0, min(300, int(value)))
        elif key == "min_blip_duration_ms":
            self.settings[key] = max(0, min(200, int(value)))
        elif key == "sid_stress_mode":
            self.settings[key] = _stress_api().normalize(str(value))
        elif key == "omni_mode":
            self.settings[key] = bool(value)
        elif key == "live_nbsc_volume":
            self.settings[key] = max(0, min(100, int(value)))
        elif key == "live_nbsc_buffer_mode":
            self.settings[key] = str(value or "auto")
        elif key == "cd_buffer_profile":
            k_cd = str(value or "live").strip().lower()
            self.settings[key] = k_cd if k_cd in ("live", "quiet_cruise", "eco_burst") else "live"
        elif key == "cd_device":
            self.settings[key] = str(value or "").strip()
        elif key == "cd_burner_backend":
            self.settings[key] = str(value or "auto").strip().lower() or "auto"
        elif key == "cd_write_speed":
            try:
                self.settings[key] = max(0, min(52, int(value)))
            except (TypeError, ValueError):
                self.settings[key] = 4
        elif key == "cd_burn_settle_sec":
            try:
                self.settings[key] = max(0, min(60, int(value)))
            except (TypeError, ValueError):
                self.settings[key] = 10
        elif key == "last_active_view":
            self.settings[key] = str(value or "")
        else:
            self.settings[key] = bool(value)
        SettingsManager.save(self.settings)

    def add_ticket_listener(self, cb: Callable[[], None]) -> None:
        if cb not in self._ticket_listeners:
            self._ticket_listeners.append(cb)

    def _notify_ticket_listeners(self) -> None:
        for cb in list(self._ticket_listeners):
            try:
                cb()
            except Exception:
                pass

    def _finalize_ticket(
        self,
        ticket: Optional[Any],
        out_path: str,
        err_msg: str,
    ) -> None:
        if ticket is None:
            return
        if out_path and os.path.isfile(out_path):
            ticket.complete(out_path)
        else:
            ticket.fail(err_msg)
        self._notify_ticket_listeners()

    def _wrap_ticket_task(
        self,
        body_fn: Callable[[], str],
        ticket: Optional[Any],
        default_err: str,
    ) -> Callable[[], None]:
        def task() -> None:
            ticket_out = ""
            ticket_err = default_err
            try:
                ticket_out = str(body_fn() or "")
            except Exception as exc:
                ticket_err = str(exc)
                raise
            finally:
                self._finalize_ticket(ticket, ticket_out, ticket_err)

        return task

    def register_encode_ticket(self, category: str, label: str) -> Any:
        from Reely_Core.NBSC_Plus.optical_burn import EncodeTicket

        tkt = EncodeTicket(category=category, label=label)
        with self._encode_tickets_lock:
            self._encode_tickets.append(tkt)
            if len(self._encode_tickets) > 20:
                pending = [t for t in self._encode_tickets if t.is_pending()]
                finished = [t for t in self._encode_tickets if not t.is_pending()][-10:]
                self._encode_tickets = pending + finished
        self._notify_ticket_listeners()
        return tkt

    def list_encode_tickets(
        self,
        category: Optional[str] = None,
        *,
        include_ready: bool = True,
    ) -> List[Any]:
        with self._encode_tickets_lock:
            items = list(self._encode_tickets)
        out: List[Any] = []
        for t in items:
            if category and t.category != category:
                continue
            if not t.is_pending():
                if (not include_ready) or (not t.ok):
                    continue
            out.append(t)
        return out

    def add_burn_queue_listener(self, cb: Callable[[Dict[str, Any]], None]) -> None:
        if cb not in self._burn_queue_listeners:
            self._burn_queue_listeners.append(cb)

    def get_burn_queue(self) -> Any:
        with self._burn_queue_lock:
            if self._burn_queue is None:
                from Reely_Core.NBSC_Plus.optical_burn import OpticalBurnQueue

                def _on_q_update(snap: Dict[str, Any]) -> None:
                    if snap.get("detail"):
                        self.status_cb(str(snap["detail"]))
                    for cb in list(self._burn_queue_listeners):
                        try:
                            cb(snap)
                        except Exception:
                            pass

                self._burn_queue = OpticalBurnQueue(
                    on_update=_on_q_update,
                    log_cb=self.log_cb,
                    activity_logger=getattr(self.app, "logger", None),
                )
            return self._burn_queue

    def queue_optical_burn(
        self,
        items: Sequence[Dict[str, Any]],
        *,
        device: Optional[str] = None,
        category: str = "nbsc",
        backend_key: Optional[str] = None,
        speed_x: Optional[int] = None,
        blank_rw_confirmed: bool = False,
        settle_sec: Optional[float] = None,
        disc_title: str = "REELY_DISC",
        export_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Enqueue one or more WAV paths or pending `EncodeTicket`s to burn to Optical Disc."""
        from Reely_Core.NBSC_Plus.optical_burn import OpticalBurnJob

        item_list = list(items)
        if not item_list:
            return {"ok": False, "message": "No WAV files or pending tickets armed."}

        target_dev = str(device if device is not None else (self.settings.get("cd_device") or "")).strip()
        target_be = str(backend_key if backend_key is not None else (self.settings.get("cd_burner_backend") or "auto")).strip().lower()
        eff_spd = int(speed_x if speed_x is not None else self.settings.get("cd_write_speed", 4))
        eff_settle = float(settle_sec if settle_sec is not None else self.settings.get("cd_burn_settle_sec", 10))
        job = OpticalBurnJob(
            items=item_list,
            device=target_dev,
            category=category,
            backend_key=target_be,
            speed_x=eff_spd,
            blank_rw_confirmed=bool(blank_rw_confirmed),
            settle_sec=eff_settle,
            disc_title=str(disc_title or "REELY_DISC"),
            export_dir=export_dir,
        )
        jid = self.get_burn_queue().enqueue(job)
        return {"ok": True, "job_id": jid, "device": target_dev, "backend": target_be}

    def export_optical_cue_bundle(
        self,
        wav_paths: Sequence[str],
        *,
        dest_dir: Optional[str] = None,
        bundle_name: str = "reely_audio_cd",
    ) -> None:
        """Prepare a sector-aligned 44.1 kHz `.cue` + `.toc` + WAV burn bundle in the background."""
        paths = [str(p) for p in wav_paths if p and os.path.isfile(p)]
        if not paths:
            self.status_cb("No existing WAV file(s) selected to export as .CUE bundle.")
            return

        def task() -> None:
            from Reely_Core.NBSC_Plus.optical_burn import export_cue_bundle

            target_dir = dest_dir or os.path.expanduser("~/Downloads")
            res = export_cue_bundle(paths, target_dir, bundle_name=bundle_name)
            print(f"\n[OPTICAL CUE EXPORT] Ready -> {res['cue_path']} ({len(res['tracks'])} track(s))")
            self.status_cb(f"Exported Audio CD CUE/WAV bundle -> {res['bundle_dir']}")

        self.run_in_background(task, activity_label="Exporting Red Book .CUE / WAV Bundle...")

    def decode_optical_disc_tracks(
        self,
        tab_scope: str,
        *,
        device: Optional[str] = None,
        track_numbers: Optional[Sequence[int]] = None,
        out_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Decode selected optical disc tracks (or Full Disc Swipe when `track_numbers is None`),
        strictly scoped to the calling tab (`"nbsc"` vs `"archival"`).
        """
        scope = "nbsc" if str(tab_scope).lower() == "nbsc" else "archival"
        target_dev = str(device if device is not None else (self.settings.get("cd_device") or "")).strip()

        def task() -> None:
            from Reely_Core.NBSC_Plus.optical_burn import decode_disc_tracks
            from Reely_Core.NBSC_Plus.optical_cd import enumerate_optical_drives

            dev_eff = target_dev
            if not dev_eff:
                drives = enumerate_optical_drives()
                if drives:
                    dev_eff = drives[0].device
            if not dev_eff:
                print("\n[Warning] No optical drive detected for Disc Swipe.\n")
                self.status_cb("No optical drive detected.")
                return

            out_dir = (
                getattr(self.app, "formatted_video_dir", None) or self.app.converted_dir
                if scope == "nbsc"
                else self.app.converted_dir
            )
            print(f"\n[*] Starting Full Disc Swipe ({scope.upper()} tab scope) on {dev_eff}...")
            res = decode_disc_tracks(
                dev_eff,
                tab_scope=scope,
                track_numbers=track_numbers,
                output_dir=out_dir,
                progress_cb=lambda f, txt: self.progress_cb(f, txt),
            )
            n_dec = len(res.get("decoded", []))
            n_skip = len(res.get("skipped", []))
            n_fail = len(res.get("failed", []))
            summary = f"Disc Swipe ({scope}) complete on {dev_eff}: {n_dec} decoded, {n_skip} skipped, {n_fail} failed."
            print(f"\n[OPTICAL SWIPE] {summary}")
            for sk in res.get("skipped", []):
                print(f"  - Track {sk['track']:02d}: {sk['reason']}")
            for fl in res.get("failed", []):
                print(f"  ! Track {fl['track']:02d} failed: {fl['error']}")
            if out_cb is not None:
                out_cb(summary)
            if getattr(self.app, "logger", None) is not None and hasattr(self.app.logger, "log"):
                try:
                    self.app.logger.log(
                        "OPTICAL_SWIPE",
                        "SUCCESS" if n_fail == 0 else "PARTIAL",
                        {
                            "Device": dev_eff,
                            "Scope": scope,
                            "Decoded": n_dec,
                            "Skipped": n_skip,
                            "Failed": n_fail,
                        },
                    )
                except Exception:
                    pass
            self.refresh_cb()
            self.status_cb(summary)

        self.run_in_background(task, activity_label=f"Full Disc Swipe ({scope.upper()})...")

    def _emit_status_from_log(self, msg: str) -> None:
        """Extracts the most recent non-empty line for the bottom status bar."""
        lines = [
            ln.strip()
            for ln in msg.splitlines()
            if ln.strip() and not ln.strip().startswith("=") and not ln.strip().startswith("-")
        ]
        if lines:
            self.status_cb(lines[-1][:115])

    def _resolve_automated_prompt(self, clean_q: str) -> Optional[str]:
        """
        Checks whether an incoming pipeline question should be answered
        automatically based on active user settings ('Force Automate',
        'Auto-Allow Monochrome Fallback', or 'Auto-Strip Video Audio').
        """
        q_low = clean_q.lower()
        if self.settings.get("force_automate"):
            if "automate downscaling" in q_low or "would you like to downscale" in q_low:
                return "y"
        if "(keep/convert)" in q_low:
            if self.settings.get("simplify_images"):
                return "convert"
            if self.settings.get("force_automate"):
                return "keep"
        if self.settings.get("auto_monochrome") and "monochrome" in q_low:
            return "y"
        if self.settings.get("auto_strip_audio") and "(strip/keep)" in q_low:
            return "strip"
        return None

    def run_in_background(self, task_fn: Callable[[], None], activity_label: str = "Processing...") -> None:
        """
        Executes a pipeline operation on a worker thread while activating the
        `cassette_icon` processing indicator and routing `print()` / `input()`
        calls through the GUI's side pipeline and prompt callbacks.
        """
        if self._busy:
            self.log_cb("\n[Notice] An operation is already in progress. Please wait...\n")
            self.status_cb("Busy: another operation is currently running...")
            return

        def combined_log(text: str) -> None:
            self.log_cb(text)
            self._emit_status_from_log(text)

        def worker() -> None:
            self._busy = True
            self.busy_cb(True, activity_label)
            self.reload_settings()
            orig_stdout = sys.stdout
            orig_input = builtins.input

            def hooked_input(prompt_text: str = "") -> str:
                clean_q = strip_ansi(str(prompt_text)).strip()
                auto_ans = self._resolve_automated_prompt(clean_q)
                if auto_ans is not None:
                    combined_log(f"\n[Auto-Setting Applied] {clean_q} -> {auto_ans}\n")
                    return auto_ans

                combined_log(f"\n[Prompt] {clean_q}\n")
                self.status_cb(f"Action required: {clean_q}")
                ans = self.prompt_cb(clean_q, "y")
                combined_log(f"  -> Response: {ans}\n")
                return ans

            sys.stdout = _GUIStdoutStream(orig_stdout, combined_log)
            builtins.input = hooked_input
            try:
                task_fn()
            except Exception as e:
                combined_log(f"\n[Error] {e}\n")
                self.status_cb(f"Error: {e}")
            finally:
                sys.stdout = orig_stdout
                builtins.input = orig_input
                self._busy = False
                self.busy_cb(False, "Idle")
                self.refresh_cb()

        t = threading.Thread(target=worker, daemon=True)
        t.start()

    # -----------------------------------------------------------------
    # Delegated Pipeline Operations (Zero Duplication of Core Logic)
    # -----------------------------------------------------------------

    def encode_files(
        self,
        selected_files: List[str],
        profile_key: str,
        voice_on: bool,
        out_name: str,
        ticket: Optional[Any] = None,
    ) -> None:
        """
        Delegates file/video duration verification, video downscaling, archive
        packaging, and AFSK modulation to `VideoCrusher`, `CassetteApp`,
        `TapeArchive`, and `TapeModem`.
        """
        if not selected_files:
            self.log_cb("\n[Warning] Please select at least one file from 'Convert/'.\n")
            self.status_cb("Select at least one file from 'Convert/' to convert.")
            if ticket is not None:
                ticket.fail("No files selected for encoding.")
                self._notify_ticket_listeners()
            return

        label_src = (
            os.path.basename(selected_files[0])
            if len(selected_files) == 1
            else f"{len(selected_files)} archive files"
        )
        active_ticket = ticket if ticket is not None else self.register_encode_ticket("archival", out_name.strip() or label_src)

        def _run_body() -> str:
            baud = PROFILES.get(profile_key, PROFILES["standard"])["baud"]
            processed_files: List[str] = []

            for f_path in selected_files:
                if VideoCrusher.is_video_file(f_path):
                    processed = VideoCrusher.process_video_workflow(
                        video_path=f_path,
                        output_dir=self.app.to_convert_dir,
                        baud=baud,
                        interactive=True,
                        increment_limit=int(self.settings.get("increment_limit", 0)),
                        increment_callback=self.inc_cb,
                    )
                    if processed:
                        processed_files.append(processed)
                    else:
                        print(f"Skipped '{os.path.basename(f_path)}' (not downscaled).")
                elif ImageAndFormatManager.is_image_file(f_path):
                    processed = ImageAndFormatManager.process_image_workflow(
                        image_path=f_path,
                        output_dir=self.app.to_convert_dir,
                        baud=baud,
                        interactive=True,
                        force_convert=bool(self.settings.get("simplify_images", False)),
                    )
                    if processed:
                        processed_files.append(processed)
                else:
                    processed_files.append(f_path)

            if not processed_files:
                print("No files remain to encode.")
                return ""

            print("\nAnalyzing files and estimating tape duration...")
            track_estimates: List[Dict[str, Any]] = []
            total_seconds = 0.0
            for f_path in processed_files:
                dur, r_sz, c_sz = self.app.estimate_track_seconds(f_path, baud=baud)
                track_estimates.append({
                    "path": f_path,
                    "name": os.path.basename(f_path),
                    "duration": dur,
                    "raw_size": r_sz,
                    "comp_size": c_sz,
                })
                total_seconds += dur

            total_mins = total_seconds / 60.0

            print("=" * 60)
            for item in track_estimates:
                print(
                    f"  * {item['name']:<24} {int(item['duration']//60):02d}m {int(item['duration']%60):02d}s "
                    f"({item['raw_size']:,} B -> {item['comp_size']:,} B)"
                )
            print(f"TOTAL ESTIMATED TAPE AUDIO: {int(total_mins)}m {int(total_seconds%60):02d}s")
            print("=" * 60)

            if total_seconds > BYPASS_LIMIT_SEC:
                prune_ans = input(
                    f"Total duration ({total_mins:.1f}m) exceeds the 30-minute tape limit! "
                    "Automatically remove smallest file(s) until under 25 minutes? [Y/n]: "
                ).strip().lower()
                if prune_ans == "n":
                    print("Bulk export cancelled to prevent tape overflow.")
                    return ""

                sorted_by_size = sorted(track_estimates, key=lambda x: x["raw_size"])
                while total_seconds > SAFE_LIMIT_SEC and sorted_by_size:
                    smallest = sorted_by_size.pop(0)
                    processed_files.remove(smallest["path"])
                    total_seconds -= smallest["duration"]
                    print(f"  - Pruned: {smallest['name']} ({smallest['raw_size']:,} bytes)")

                if not processed_files:
                    print("No files remain after pruning.")
                    return ""

            elif total_seconds > SAFE_LIMIT_SEC:
                bypass_ans = input(
                    f"Extended tape length ({total_mins:.1f}m) exceeds 20-25m target. "
                    "Use 25-30 minute bypass to proceed? [Y/n]: "
                ).strip().lower()
                if bypass_ans == "n":
                    print("Operation cancelled by user.")
                    return ""

            final_name = out_name.strip()
            if not final_name:
                if len(processed_files) == 1:
                    base = os.path.splitext(os.path.basename(processed_files[0]))[0]
                    final_name = f"tape_{base}.wav"
                else:
                    final_name = f"tape_bulk_album_{int(time.time())}.wav"
            if not final_name.endswith(".wav"):
                final_name += ".wav"
            out_path = os.path.join(self.app.export_dir, final_name)

            modem = TapeModem(profile_name=profile_key)
            tracks_data: List[Dict[str, Any]] = []
            for idx, f_path in enumerate(processed_files, 1):
                fname = os.path.basename(f_path)
                fsize = os.path.getsize(f_path)
                print(f"Encoding Track {idx}/{len(processed_files)}: {fname}...")
                archive_bytes, summary = TapeArchive.pack([f_path], compress=True)
                voice_cue = None
                if voice_on:
                    size_kb = max(1, round(fsize / 1024))
                    if len(processed_files) > 1:
                        voice_cue = (
                            f"Track {idx} of {len(processed_files)}. File: {fname}. "
                            f"Size: {size_kb} kilobytes. Data begins in three, two, one."
                        )
                    else:
                        voice_cue = (
                            f"Track recording. File: {fname}. "
                            f"Size: {size_kb} kilobytes. Data begins in three, two, one."
                        )
                tracks_data.append({
                    "filename": fname,
                    "data": archive_bytes,
                    "voice_text": voice_cue,
                    "summary": summary,
                })

            wav_bytes = modem.encode_bulk_album(tracks_data)
            with open(out_path, "wb") as f:
                f.write(wav_bytes)

            actual_dur_s = max(0.0, (len(wav_bytes) - 44) / (48000 * 2))
            print(f"\n[OK] CASSETTE AUDIO EXPORT READY: {out_path}")
            print(f"  Duration: {int(actual_dur_s // 60)}m {int(actual_dur_s % 60):02d}s ({len(wav_bytes):,} bytes)")
            self.app.logger.log("ENCODE_GUI", "SUCCESS", {
                "Tracks Packed": len(processed_files),
                "Files": ", ".join(os.path.basename(p) for p in processed_files),
                "Output WAV": os.path.basename(out_path),
                "Audio Duration": f"{int(actual_dur_s // 60)}m {int(actual_dur_s % 60):02d}s",
                "Baud Profile": profile_key,
            })
            return out_path

        self.run_in_background(
            self._wrap_ticket_task(_run_body, active_ticket, "Archive encode cancelled or produced no output."),
            activity_label="Modulating Cassette Audio...",
        )

    def crush_video(
        self,
        video_path: str,
        profile_key: str,
        force_monochrome: bool = False,
        auto_nbsc: bool = False,
        nbsc_preset: str = "r10_standard",
        nbsc_color: bool = True,
        nbsc_encoding_mode: str = "hifi",
        nbsc_tape_type: Optional[str] = None,
        nbsc_audio_mode: str = "vbi_video_first",
        nbsc_hs_samples: Optional[int] = None,
        nbsc_porch_samples: Optional[int] = None,
        nbsc_vbi_audio_key: str = "none",
        nbsc_audio_cap_db: float = -10.0,
        nbsc_override_limits: Optional[bool] = None,
        nbsc_auto_crop: bool = False,
        nbsc_auto_rotate_vertical: bool = True,
        nbsc_max_duration_sec: Optional[float] = None,
        nbsc_width: Optional[int] = None,
        nbsc_height: Optional[int] = None,
        nbsc_fps: Optional[float] = None,
        nbsc_channels: Optional[int] = None,
        nbsc_bw_low_hz: Optional[float] = None,
        nbsc_bw_high_hz: Optional[float] = None,
        nbsc_movie_mode: bool = False,
        nbsc_movie_detail_ch2: bool = False,
        nbsc_movie_res_mode: str = "auto",
        nbsc_movie_audio_mode: str = "fdm_4k_guarded",
        nbsc_movie_mode_v2: bool = False,
        nbsc_movie_v2_transport: str = "mono_base",
    ) -> None:
        """
        Delegates 10-stage incremental video downscaling (-50px / -5 FPS per turn)
        to `VideoCrusher`, honoring the active `increment_limit` setting, optionally
        following up with NBSC (`30 Hz - 12 kHz`) WAV encoding when `auto_nbsc=True`.
        """
        if not video_path or not os.path.isfile(video_path):
            self.log_cb("\n[Warning] Please select a valid video file from 'Convert/'.\n")
            self.status_cb("No video file selected in 'Convert/'.")
            return

        use_override = (
            bool(self.settings.get("override_empirical_limits", False))
            if nbsc_override_limits is None
            else bool(nbsc_override_limits)
        )

        def task() -> None:
            baud = PROFILES.get(profile_key, PROFILES["standard"])["baud"]
            active_limit = int(self.settings.get("increment_limit", 0))
            crushed = VideoCrusher.process_video_workflow(
                video_path=video_path,
                output_dir=self.app.to_convert_dir,
                baud=baud,
                interactive=not auto_nbsc,
                increment_limit=active_limit,
                force_monochrome=force_monochrome,
                increment_callback=self.inc_cb,
                auto_nbsc=auto_nbsc,
                nbsc_preset=nbsc_preset,
                nbsc_color=nbsc_color,
                nbsc_encoding_mode=nbsc_encoding_mode,
                nbsc_tape_type=nbsc_tape_type,
                nbsc_audio_mode=nbsc_audio_mode,
                nbsc_hs_samples=nbsc_hs_samples,
                nbsc_porch_samples=nbsc_porch_samples,
                nbsc_vbi_audio_key=nbsc_vbi_audio_key,
                nbsc_audio_cap_db=nbsc_audio_cap_db,
                nbsc_override_limits=use_override,
                nbsc_auto_crop=bool(nbsc_auto_crop),
                nbsc_auto_rotate_vertical=bool(nbsc_auto_rotate_vertical),
                nbsc_max_duration_sec=nbsc_max_duration_sec,
                nbsc_width=nbsc_width,
                nbsc_height=nbsc_height,
                nbsc_fps=nbsc_fps,
                nbsc_channels=nbsc_channels,
                nbsc_bw_low_hz=nbsc_bw_low_hz,
                nbsc_bw_high_hz=nbsc_bw_high_hz,
                nbsc_movie_mode=bool(nbsc_movie_mode),
                nbsc_movie_detail_ch2=bool(nbsc_movie_detail_ch2),
                nbsc_movie_res_mode=str(nbsc_movie_res_mode or "auto"),
                nbsc_movie_audio_mode=str(nbsc_movie_audio_mode or "fdm_4k_guarded"),
                nbsc_movie_mode_v2=bool(nbsc_movie_mode_v2),
                nbsc_movie_v2_transport=str(nbsc_movie_v2_transport or "mono_base"),
            )

            nbsc_wav = VideoCrusher.last_nbsc_wav_path
            if auto_nbsc and nbsc_wav and os.path.isfile(nbsc_wav):
                out_exp_dir = getattr(self.app, "export_videos_dir", None) or self.app.export_dir
                os.makedirs(out_exp_dir, exist_ok=True)
                export_nbsc = os.path.join(out_exp_dir, os.path.basename(nbsc_wav))
                if os.path.abspath(nbsc_wav) != os.path.abspath(export_nbsc):
                    shutil.copy2(nbsc_wav, export_nbsc)
                self.app.logger.log("VIDEO_CRUSH_NBSC_GUI", "SUCCESS", {
                    "Original Video": os.path.basename(video_path),
                    "Crushed Video": os.path.basename(crushed or video_path),
                    "NBSC WAV": os.path.basename(export_nbsc),
                    "NBSC Preset": nbsc_preset,
                    "Encoding Mode": nbsc_encoding_mode,
                    "Tape Type": nbsc_tape_type or "default",
                })
                self.status_cb(f"NBSC sequence ready: {os.path.basename(export_nbsc)}")
                return

            if crushed and os.path.isfile(crushed):
                enc_now = input(
                    f"Would you like to encode '{os.path.basename(crushed)}' to cassette audio now? [Y/n]: "
                ).strip().lower()
                if enc_now != "n":
                    out_name = f"tape_{os.path.splitext(os.path.basename(crushed))[0]}.wav"
                    out_path = os.path.join(self.app.export_dir, out_name)
                    modem = TapeModem(profile_name=profile_key)
                    arc_bytes, summary = TapeArchive.pack([crushed], compress=True)
                    voice_text = build_announcement(summary["files"], summary["uncompressed_bytes"])
                    wav_bytes = modem.encode_to_wav(arc_bytes, voice_intro=voice_text)
                    with open(out_path, "wb") as f:
                        f.write(wav_bytes)
                    dur_s = max(0.0, (len(wav_bytes) - 44) / (48000 * 2))
                    print(f"\n[OK] Cassette audio created: {out_path} ({int(dur_s//60)}m {int(dur_s%60):02d}s)")
                    self.app.logger.log("VIDEO_CRUSH_GUI", "SUCCESS", {
                        "Original Video": os.path.basename(video_path),
                        "Crushed Video": os.path.basename(crushed),
                        "Audio Output": os.path.basename(out_path),
                        "Monochrome Mode": "Forced" if force_monochrome else "10-Stage Pipeline",
                        "Increments Taken": VideoCrusher.last_increment_count,
                        "Increment Limiter": "Infinite (0)" if active_limit == 0 else active_limit,
                    })

        self.run_in_background(task, activity_label="Crushing / NBSC Video Workflow...")

    def encode_video_nbsc(
        self,
        video_path: str,
        preset: str = "r10_standard",
        color: bool = True,
        tape_sim_profile: str = "clean",
        encoding_mode: str = "hifi",
        tape_type: Optional[str] = None,
        audio_mode: str = "vbi_video_first",
        hs_samples: Optional[int] = None,
        porch_samples: Optional[int] = None,
        vbi_audio_key: str = "none",
        audio_cap_db: float = -10.0,
        override_empirical_limits: Optional[bool] = None,
        auto_crop_black_bars: bool = False,
        auto_rotate_vertical: bool = True,
        max_duration_sec: Optional[float] = None,
        custom_width: Optional[int] = None,
        custom_height: Optional[int] = None,
        target_fps: Optional[float] = None,
        channels: Optional[int] = None,
        bw_low_hz: Optional[float] = None,
        bw_high_hz: Optional[float] = None,
        movie_mode: bool = False,
        movie_detail_ch2: bool = False,
        movie_res_mode: str = "auto",
        movie_audio_mode: str = "fdm_4k_guarded",
        movie_mode_v2: bool = False,
        movie_v2_transport: str = "mono_base",
        ticket: Optional[Any] = None,
    ) -> None:
        """Encode any video or still image to NBSC / NBSC+ analog cassette WAV."""
        if not video_path or not os.path.isfile(video_path):
            self.log_cb("\n[Warning] Select a video or image file in 'Convert/' to encode as NBSC+.\n")
            self.status_cb("No media file selected for NBSC+ encoding.")
            if ticket is not None:
                ticket.fail("No media file selected for NBSC+ encoding.")
                self._notify_ticket_listeners()
            return

        use_override = (
            bool(self.settings.get("override_empirical_limits", False))
            if override_empirical_limits is None
            else bool(override_empirical_limits)
        )
        active_ticket = ticket if ticket is not None else self.register_encode_ticket("nbsc", os.path.basename(video_path))

        def _run_body() -> str:
            from Reely_Core.NBSC_Plus.nbsc_protocol import get_preset
            from Reely_Core.core.video_crush import NBSCVideoCodec, CassetteTapeSimulator
            out_dir = getattr(self.app, "export_videos_dir", None) or self.app.export_dir
            os.makedirs(out_dir, exist_ok=True)
            stem = os.path.splitext(os.path.basename(video_path))[0]
            preset_obj = get_preset(preset)
            is_movie = bool(movie_mode)
            is_movie_v2 = bool(movie_mode_v2)
            eff_mv2_transport = str(movie_v2_transport or "mono_base").strip().lower()
            is_movie_any = bool(is_movie or is_movie_v2)
            eff_movie_ch2 = bool(is_movie and (not is_movie_v2) and movie_detail_ch2)
            eff_audio_mode = "vbi_video_first" if is_movie_any else audio_mode
            mv2_ch = 2 if eff_mv2_transport.startswith("stereo_") else 1
            init_ch = int(channels) if channels is not None else int(preset_obj.channels)
            eff_ch = mv2_ch if is_movie_v2 else ((2 if eff_movie_ch2 else 1) if is_movie else (1 if eff_audio_mode == "channel_split_music_first" else (2 if init_ch >= 2 else 1)))
            if is_movie_v2:
                from Reely_Core.NBSC_Plus.tape_profiles import get_tape_profile

                _mv2_tier = str(tape_type or ("worn_portable" if encoding_mode == "worn_deck" else "type_i")).strip()
                _mv2_prof = get_tape_profile(_mv2_tier)
                init_w = int(_mv2_prof.codec_cfg.disp_w)
                init_h = int(_mv2_prof.codec_cfg.height)
                init_fps = float(_mv2_prof.native_fps)
            else:
                init_w = int(custom_width) if custom_width is not None else int(preset_obj.width)
                init_h = int(custom_height) if custom_height is not None else int(preset_obj.height)
                init_fps = float(target_fps) if target_fps is not None else float(preset_obj.fps)
            init_stem = format_honest_nbsc_stem(
                stem,
                width=(init_w * 2) if (is_movie and not is_movie_v2) else init_w,
                height=init_h,
                fps=init_fps,
                channels=eff_ch,
                movie_mode=is_movie_any,
            )
            out_name = build_nbsc_vault_filename(
                init_stem,
                tape_type=tape_type,
                fps=init_fps,
                channels=eff_ch,
                audio_mode=eff_audio_mode,
                sim_profile=tape_sim_profile,
            )
            out_wav = os.path.join(out_dir, out_name)
            bw_desc = (
                f"{float(bw_low_hz):.0f}..{float(bw_high_hz):.0f}Hz"
                if (bw_low_hz is not None or bw_high_hz is not None)
                else "tier-default"
            )
            print(
                f"\n[*] Encoding '{os.path.basename(video_path)}' -> NBSC+ Vault "
                f"(target={(init_w * 2) if (is_movie and not is_movie_v2) else init_w}x{init_h}@{init_fps:g}fps ch={eff_ch}, bw={bw_desc}, tier={tape_type or 'default'}, "
                f"audio={eff_audio_mode}, movie={is_movie}, movie_v2={is_movie_v2}, ch2_detail={eff_movie_ch2}, color={color}, crop={auto_crop_black_bars}, rot90={auto_rotate_vertical}, "
                f"mode={encoding_mode}, sim={tape_sim_profile}, override={use_override})..."
            )
            comp = DeckRegistry.load().get_compensation()
            save_graphs = bool(is_movie_v2 and self.settings.get("nbsc_v2_save_encoding_graphs", False))
            meta = NBSCVideoCodec.encode_video_to_nbsc_wav(
                video_path=video_path,
                output_wav_path=out_wav,
                preset=preset,
                color=color,
                max_duration_sec=max_duration_sec,
                encoding_mode=encoding_mode,
                tape_type=tape_type,
                audio_mode=eff_audio_mode,
                hs_samples_override=hs_samples,
                porch_samples_override=porch_samples,
                vbi_audio_key="none" if is_movie_any else vbi_audio_key,
                audio_cap_db=audio_cap_db,
                override_empirical_limits=use_override,
                auto_crop_black_bars=bool(auto_crop_black_bars),
                auto_rotate_vertical=bool(auto_rotate_vertical),
                compensation=comp,
                width_override=custom_width,
                height_override=custom_height,
                fps_override=target_fps,
                channels_override=channels,
                bw_low_hz=bw_low_hz,
                bw_high_hz=bw_high_hz,
                clamp_realtime_fps=True,
                movie_mode=is_movie,
                movie_detail_ch2=eff_movie_ch2,
                movie_res_mode=str(movie_res_mode or "auto"),
                movie_audio_mode=str(movie_audio_mode or "fdm_4k_guarded"),
                movie_mode_v2=is_movie_v2,
                movie_v2_transport=eff_mv2_transport,
                collect_timeline=save_graphs,
            )
            real_w = int(meta.get("width", init_w))
            real_out_w = int(meta.get("output_width", (real_w * 2) if (is_movie and not is_movie_v2) else real_w))
            real_h = int(meta.get("dar_height", meta.get("height", init_h)) if is_movie_any else meta.get("height", init_h))
            base_fps_val = float(meta.get("fps", init_fps))
            is_vfr = bool(meta.get("variable_fps", False))
            real_fps = float(meta.get("effective_fps", base_fps_val)) if is_vfr else base_fps_val
            boost_code = (
                normalize_fps_boost_method(
                    meta.get("movie_v2_transport_name"),
                    auto_director=bool(meta.get("auto_director", False)),
                )
                if is_vfr
                else ""
            )
            real_ch = int(meta.get("channels", eff_ch))
            adj_stem = format_honest_nbsc_stem(
                stem,
                width=real_out_w,
                height=real_h,
                fps=real_fps,
                channels=real_ch,
                movie_mode=is_movie_any,
                variable_fps=is_vfr,
                base_fps=(base_fps_val if is_vfr else None),
                fps_boost_method=(boost_code or None),
            )
            adj_name = build_nbsc_vault_filename(
                adj_stem,
                tape_type=tape_type,
                fps=real_fps,
                channels=real_ch,
                audio_mode=eff_audio_mode,
                sim_profile=tape_sim_profile,
                variable_fps=is_vfr,
                base_fps=(base_fps_val if is_vfr else None),
                fps_boost_method=(boost_code or None),
            )
            adj_wav = os.path.join(out_dir, adj_name)
            if adj_wav != out_wav and os.path.isfile(out_wav):
                try:
                    os.replace(out_wav, adj_wav)
                    out_wav = adj_wav
                    meta["wav_path"] = out_wav
                except OSError:
                    pass
            if tape_sim_profile and tape_sim_profile != "clean":
                sim_meta = CassetteTapeSimulator.simulate_wav(
                    out_wav, out_wav, profile=tape_sim_profile
                )
                meta["duration_sec"] = sim_meta.get("duration_sec", meta["duration_sec"])
                meta["r10_inband_pct"] = sim_meta.get("r10_inband_pct", meta.get("r10_inband_pct", 99.0))
            rot_tag = " [90°V->Landscape]" if meta.get("rotated_vertical") else ""
            crop_tag = " [Auto-Cropped]" if meta.get("auto_cropped") else ""
            clamp_note = (
                f" (clamped from {meta.get('requested_fps', init_fps):g} FPS)"
                if meta.get("fps_clamped")
                else ""
            )
            if is_vfr:
                pct_inc = (
                    int(round((real_fps / max(0.01, base_fps_val) - 1.0) * 100.0))
                    if real_fps > base_fps_val
                    else 0
                )
                boost_lbl = boost_code or "vfr"
                fps_summary = f"VFR {real_fps:.2f} FPS ({boost_lbl}, base {base_fps_val:.2f} FPS, +{pct_inc}%)"
            else:
                fps_summary = f"{base_fps_val:g} FPS{clamp_note}"
            dim_label = f"{real_w}x{real_h} -> 480x360 CRT" if is_movie_v2 else f"{real_w}x{real_h}"
            print(
                f"[+] NBSC+ Vault written: {out_wav}\n"
                f"    Format: {meta['preset_label']} | Mode={encoding_mode} | {dim_label} @ {fps_summary}"
                f"{rot_tag}{crop_tag} | Int={meta.get('interlace', 1)}:1 Ch={meta.get('channels', 1)} | "
                f"BW={meta.get('bw_low_hz', 35.0):.0f}–{meta.get('bw_high_hz', 14500.0):.0f} Hz | "
                f"Sync hs={meta.get('hs_samples')} porch={meta.get('porch_samples')} | "
                f"InBand={meta.get('r10_inband_pct', 99.0):.1f}% | Frames: {meta['frames_encoded']} ({meta['duration_sec']:.1f}s)"
            )
            saved_graph_name = ""
            if save_graphs and meta.get("encoder_timeline"):
                try:
                    from Reely_Core.NBSC_Plus.nbsc_encoding_graphs import save_managed_encoding_graph

                    g_res = save_managed_encoding_graph(
                        meta["encoder_timeline"],
                        clip_name=stem,
                        profile_name=str(meta.get("profile_name") or tape_type or "TYPE_I_FERRIC"),
                        fixed_overhead_samples=meta.get("fixed_overhead_samples"),
                        nom_line_samples=meta.get("nom_line_samples"),
                    )
                    saved_graph_name = os.path.basename(g_res["png_path"])
                    trim_n = int(g_res.get("trim", {}).get("trimmed_runs", 0))
                    trim_note = f" | Auto-trimmed {trim_n} oldest runs" if trim_n > 0 else ""
                    print(f"[+] Encoding Graph archived: {g_res['png_path']}{trim_note}")
                except Exception as g_exc:
                    print(f"[Warning] Failed to export Encoding Graph: {g_exc}")
            log_fields = {
                "Source Media": os.path.basename(video_path),
                "NBSC Vault File": os.path.basename(out_wav),
                "Dimensions": f"{dim_label} @ {fps_summary}",
                "Bandwidth": f"{meta.get('bw_low_hz', 35.0):.0f}-{meta.get('bw_high_hz', 14500.0):.0f} Hz",
                "Encoding Mode": encoding_mode,
                "Tape Type": meta.get("tape_type") or "default",
                "Audio Mode": audio_mode,
                "Auto Crop": bool(meta.get("auto_cropped", False)),
                "Vertical Rotated": bool(meta.get("rotated_vertical", False)),
                "Tape Sim": tape_sim_profile,
                "Override Limits": use_override,
                "Movie Mode v2": is_movie_v2,
                "Duration": f"{float(meta.get('duration_sec', 0.0)):.1f}s",
            }
            if saved_graph_name:
                log_fields["Encoding Graph"] = saved_graph_name
            self.app.logger.log("NBSC_ENCODE_GUI", "SUCCESS", log_fields)
            self.refresh_cb()
            self.status_cb(
                f"NBSC+ encoded ({dim_label} @ {fps_summary}): {os.path.basename(out_wav)}"
            )
            return out_wav

        self.run_in_background(
            self._wrap_ticket_task(_run_body, active_ticket, "NBSC+ encode cancelled or produced no output."),
            activity_label="Encoding NBSC+ Video WAV...",
        )

    def decode_nbsc_wav(self, wav_path: str, movie_restore_dar: bool = True) -> None:
        """Demodulate an NBSC analog video cassette WAV back into a playable .mp4."""
        if not wav_path or not os.path.isfile(wav_path):
            self.log_cb("\n[Warning] Select an NBSC .wav recording from 'Convert/Loop_folder/' or 'Export/'.\n")
            self.status_cb("No NBSC WAV selected.")
            return

        def task() -> None:
            from Reely_Core.core.video_crush import NBSCVideoCodec
            out_dir = getattr(self.app, "formatted_video_dir", None) or self.app.converted_dir
            os.makedirs(out_dir, exist_ok=True)
            tag_info = parse_vault_filename(wav_path)
            hints = resolve_decoder_hints_from_tags(wav_path)
            stem = tag_info.base_name or os.path.splitext(os.path.basename(wav_path))[0]
            out_mp4 = os.path.join(out_dir, f"{stem}_decoded_nbsc.mp4")
            comp = DeckRegistry.load().get_compensation()
            cal_str = "CAL: ACTIVE" if comp.active else "FLAT/BYPASSED"
            if hints.get("is_vault"):
                print(f"\n[*] Auto-configured decoder from vault tags: {hints['summary']}")
            print(f"[*] Demodulating NBSC cassette audio '{tag_info.raw_filename}' -> MP4 ({cal_str})...")
            meta = NBSCVideoCodec.decode_nbsc_wav_to_mp4(
                wav_path,
                out_mp4,
                compensation=comp,
                movie_restore_dar=bool(movie_restore_dar),
            )
            if (
                meta.get("movie_mode_v2")
                and int(meta.get("width", 0)) == 480
                and int(meta.get("height", 0)) == 360
                and os.path.isfile(out_mp4)
            ):
                crt_mp4 = os.path.join(out_dir, f"{stem}_crt480x360_decoded_nbsc.mp4")
                if crt_mp4 != out_mp4:
                    try:
                        os.replace(out_mp4, crt_mp4)
                        out_mp4 = crt_mp4
                    except OSError:
                        pass
            rot_note = " (Auto-Rotated 90° Upright)" if meta.get("auto_rotated_upright") else ""
            mv2_note = " | Movie Mode v2 (CRT 480x360)" if meta.get("movie_mode_v2") else ""
            print(
                f"[+] NBSC v{meta.get('version', 2)} MP4 Restored: {out_mp4}\n"
                f"    Resolution: {meta['width']}x{meta['height']} @ {meta.get('fps', 2)} FPS{rot_note}{mv2_note} | "
                f"Frames: {meta['frames_decoded']} | Color: {meta['color']} | "
                f"DOC Concealed: {meta.get('dropouts_concealed', 0)} | VITC: {meta.get('vitc_recovered', False)} | {cal_str}"
            )
            self.app.logger.log("NBSC_DECODE_GUI", "SUCCESS", {
                "Source WAV": os.path.basename(wav_path),
                "Decoded MP4": os.path.basename(out_mp4),
                "Frames": meta.get("frames_decoded", 0),
                "Auto Rotated Upright": bool(meta.get("auto_rotated_upright", False)),
                "Dropouts Concealed": meta.get("dropouts_concealed", 0),
                "Calibration": cal_str,
            })
            self.refresh_cb()
            self.status_cb(f"Decoded NBSC video: {os.path.basename(out_mp4)}")

        self.run_in_background(task, activity_label="Decoding NBSC Video WAV...")

    def play_audio(self, wav_path: str, countdown_sec: int) -> None:
        """Delegates deck playback to `AudioHardware.play_to_tape`."""
        if not wav_path or not os.path.isfile(wav_path):
            self.log_cb("\n[Warning] Please select a .wav file from 'Export/' to play.\n")
            self.status_cb("Select a .wav file from 'Export/' first.")
            return

        def task() -> None:
            _, active_out = DeviceManager.get_active_devices()
            comp = DeckRegistry.load().get_compensation()
            tx_gain = float(comp.tx_gain) if comp.active else 1.0
            AudioHardware.play_to_tape(
                wav_path,
                countdown_sec=countdown_sec,
                output_device=active_out,
                tx_gain=tx_gain,
            )
            self.app.logger.log("PLAY_GUI", "SUCCESS", {
                "Played File": os.path.basename(wav_path),
                "Output Device": active_out.get("desc", active_out["name"]),
            })

        self.run_in_background(task, activity_label="Streaming Audio to Deck...")

    def record_audio(self, out_name: str, duration_sec: int) -> None:
        """Delegates line-in tape capture to `AudioHardware.record_from_tape`."""
        def task() -> None:
            active_in, _ = DeviceManager.get_active_devices()
            final_name = out_name.strip() or f"tape_rec_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.wav"
            if not final_name.endswith(".wav"):
                final_name += ".wav"
            out_path = os.path.join(self.app.received_dir, final_name)
            AudioHardware.record_from_tape(out_path, duration_sec=duration_sec, input_device=active_in)
            self.app.logger.log("RECORD_GUI", "SUCCESS", {
                "Recorded File": os.path.basename(out_path),
                "Input Device": active_in.get("desc", active_in["name"]),
                "Duration": f"{duration_sec}s",
            })

        self.run_in_background(task, activity_label="Recording from Tape Deck...")

    def decode_audio(self, audio_path: str, profile_key: str) -> None:
        """Delegates multi-track demodulation and extraction to `TapeModem` and `TapeArchive`."""
        if not audio_path or not os.path.isfile(audio_path):
            self.log_cb("\n[Warning] Please select an audio recording to decode.\n")
            self.status_cb("Select an audio recording to decode.")
            return

        def task() -> None:
            wav_path = (
                audio_path
                if is_cassette_audio_file(audio_path)
                else AudioHardware.convert_to_wav(audio_path)
            )
            timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            source_tag = parse_vault_filename(audio_path).base_name or os.path.splitext(os.path.basename(audio_path))[0]
            dest_folder_name = f"restored_{timestamp}_{source_tag}"
            target_dir = os.path.join(self.app.converted_dir, dest_folder_name)
            os.makedirs(target_dir, exist_ok=True)

            print(f"\nScanning '{os.path.basename(wav_path)}' for cassette carrier tones ({profile_key})...")
            modem = TapeModem(profile_name=profile_key)
            with open(wav_path, "rb") as f:
                decoded_tracks = modem.decode_from_wav_bytes(f.read())

            all_extracted: List[Dict[str, Any]] = []
            for arc_bytes in decoded_tracks:
                extracted = TapeArchive.unpack(arc_bytes, output_dir=target_dir)
                all_extracted.extend(extracted)

            print(f"\n[OK] 100% BIT-EXACT RESTORATION COMPLETE! ({len(all_extracted)} file(s))")
            print(f"  Destination: {target_dir}")
            for item in all_extracted:
                print(f"  * {item['filename']} ({item['size']:,} bytes, SHA-256: {item['sha256']})")

            self.app.logger.log("DECODE_GUI", "SUCCESS", {
                "Source Audio": os.path.basename(audio_path),
                "Extracted Folder": dest_folder_name,
                "Files Restored": ", ".join(i["filename"] for i in all_extracted),
            })

        self.run_in_background(task, activity_label="Demodulating Tape Audio...")

    def run_vu_meter(self, duration_sec: float = 6.0) -> None:
        """Delegates live cable signal monitoring to `AudioHardware.live_signal_meter`."""
        def task() -> None:
            active_in, _ = DeviceManager.get_active_devices()
            AudioHardware.live_signal_meter(input_device=active_in, duration_sec=duration_sec)

        self.run_in_background(task, activity_label="Monitoring Cable Signal...")

    def run_self_test(self) -> None:
        """Delegates loopback diagnostic verification to `CassetteApp.action_test`."""
        self.run_in_background(self.app.action_test, activity_label="Running Self-Test...")

    def convert_image_file(
        self,
        image_path: str,
        profile_key: str,
        force_convert: bool = True,
    ) -> None:
        """
        Delegates image format inspection and optional simplicity conversion
        (`.png`/`.bmp`/`.tiff`/`.webp` -> compact `.jpg` with `-50px` scaling if
        needed) to `ImageAndFormatManager.process_image_workflow`.
        """
        if not image_path or not os.path.isfile(image_path):
            self.log_cb("\n[Warning] Please select a valid image file from 'Convert/'.\n")
            self.status_cb("No image file selected in 'Convert/'.")
            return

        def task() -> None:
            baud = PROFILES.get(profile_key, PROFILES["standard"])["baud"]
            processed = ImageAndFormatManager.process_image_workflow(
                image_path=image_path,
                output_dir=self.app.to_convert_dir,
                baud=baud,
                interactive=True,
                force_convert=force_convert,
            )
            if processed and os.path.isfile(processed):
                enc_now = input(
                    f"Would you like to encode '{os.path.basename(processed)}' to cassette audio now? [Y/n]: "
                ).strip().lower()
                if enc_now != "n":
                    out_name = f"tape_{os.path.splitext(os.path.basename(processed))[0]}.wav"
                    out_path = os.path.join(self.app.export_dir, out_name)
                    modem = TapeModem(profile_name=profile_key)
                    arc_bytes, summary = TapeArchive.pack([processed], compress=True)
                    voice_text = build_announcement(summary["files"], summary["uncompressed_bytes"])
                    wav_bytes = modem.encode_to_wav(arc_bytes, voice_intro=voice_text)
                    with open(out_path, "wb") as f:
                        f.write(wav_bytes)
                    dur_s = max(0.0, (len(wav_bytes) - 44) / (48000 * 2))
                    print(f"\n[OK] Cassette image audio created: {out_path} ({int(dur_s//60)}m {int(dur_s%60):02d}s)")
                    self.app.logger.log("IMAGE_CONVERT_GUI", "SUCCESS", {
                        "Original Image": os.path.basename(image_path),
                        "Output Image": os.path.basename(processed),
                        "Audio Output": os.path.basename(out_path),
                    })

        self.run_in_background(task, activity_label="Processing Image for Tape...")

    def inspect_retro_game(
        self,
        file_path: str,
        profile_key: str = "standard",
        report_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Inspects a retro/cassette game or chiptune file via `RetroGameManager.recognize_file`
        and outputs the hardware recognition report.
        """
        if not file_path or not os.path.isfile(file_path):
            self.log_cb("\n[Warning] Please select a retro/cassette file first.\n")
            self.status_cb("Select a retro/cassette file to inspect.")
            return

        baud = PROFILES.get(profile_key, PROFILES["standard"])["baud"]
        info = RetroGameManager.recognize_file(file_path, baud=baud)
        report_str = RetroGameManager.format_recognition_report(info)
        self.log_cb("\n" + report_str + "\n")
        if report_cb:
            report_cb(report_str)
        self.status_cb(
            f"Recognized: {info['filename']} -> {info['platform_name']} ({info['entry_point']})"
        )

    def emulate_retro_game(
        self,
        file_path: str,
        duration_sec: float = 8.0,
        report_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Delegates retro hardware verification, 6502/6510 + MOS 6581 SID audio
        synthesis, and playback to `RetroGameManager.emulate_retro_file`.
        """
        if not file_path or not os.path.isfile(file_path):
            self.log_cb("\n[Warning] Please select a retro/cassette file to emulate.\n")
            self.status_cb("Select a retro/cassette file to emulate.")
            return

        def task() -> None:
            ok, info, logs = RetroGameManager.emulate_retro_file(
                file_path=file_path,
                settings=self.settings,
                play_audio=True,
                duration_sec=duration_sec,
                export_dir=self.app.export_dir,
            )
            if report_cb:
                report_cb("\n".join(logs))
            self.app.logger.log("RETRO_EMULATE_GUI", "SUCCESS" if ok else "BLOCKED", {
                "File": os.path.basename(file_path),
                "Detected System": info.get("platform_name", "Unknown"),
                "Entry Point": info.get("entry_point", "N/A"),
                "Automated Recognition": "Enabled" if self.settings.get("retro_auto_recognize", True) else "Disabled",
            })

        self.run_in_background(task, activity_label="Emulating Retro Program...")

    def encode_retro_game(
        self,
        file_path: str,
        profile_key: str = "standard",
        voice_on: bool = True,
        report_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Packs a retro/cassette program (`a_mind_is_born.prg`, `A_Mind_Is_Born.sid`, etc.)
        into a `TapeArchive` and modulates it into a cassette `.wav` in `export/`.
        """
        if not file_path or not os.path.isfile(file_path):
            self.log_cb("\n[Warning] Please select a retro file to encode to cassette.\n")
            self.status_cb("Select a retro file to encode.")
            return

        def task() -> None:
            baud = PROFILES.get(profile_key, PROFILES["standard"])["baud"]
            info = RetroGameManager.recognize_file(file_path, baud=baud)
            fname = os.path.basename(file_path)
            stem = os.path.splitext(fname)[0]
            out_name = f"tape_retro_{stem}.wav"
            out_path = os.path.join(self.app.export_dir, out_name)

            modem = TapeModem(profile_name=profile_key)
            arc_bytes, summary = TapeArchive.pack([file_path], compress=True)
            voice_text = build_announcement(summary["files"], summary["uncompressed_bytes"]) if voice_on else None
            wav_bytes = modem.encode_to_wav(arc_bytes, voice_intro=voice_text)
            with open(out_path, "wb") as f:
                f.write(wav_bytes)
            dur_s = max(0.0, (len(wav_bytes) - 44) / (48000 * 2))
            msg_lines = [
                RetroGameManager.format_recognition_report(info),
                "",
                f"[OK] Retro Program Encoded to Cassette WAV: {out_path}",
                f"     Audio Duration: {dur_s:.1f}s ({len(wav_bytes):,} bytes) at {baud} Baud",
            ]
            full_msg = "\n".join(msg_lines)
            print("\n" + full_msg)
            if report_cb:
                report_cb(full_msg)
            self.app.logger.log("RETRO_ENCODE_GUI", "SUCCESS", {
                "Retro File": fname,
                "Platform": info.get("platform_name", "Unknown"),
                "Output WAV": out_name,
                "Audio Duration": f"{dur_s:.1f}s",
            })

        self.run_in_background(task, activity_label="Encoding Retro Game to Tape...")

    def load_and_emulate_from_tape(
        self,
        wav_path: str,
        profile_key: str = "standard",
        duration_sec: float = 8.0,
        report_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Safely inspects a cassette `.wav` recording in the Mystery Cassette Sandbox
        (auto-boot is strictly disabled) and prompts for manual confirmation before
        booting the legacy emulator.
        """
        if not wav_path or not os.path.isfile(wav_path):
            self.log_cb("\n[Warning] Please select a cassette WAV file to inspect.\n")
            self.status_cb("Select a cassette WAV file first.")
            return

        def task() -> None:
            inspection = MysteryCassetteSandbox.inspect_wav(wav_path, profile_key=profile_key)
            self.last_sandbox_inspection = inspection
            print("\n" + inspection["report"])
            if report_cb:
                report_cb(inspection["report"])
            if not inspection.get("valid"):
                return
            ans = input(
                f"Sandbox inspected '{os.path.basename(wav_path)}' ({inspection['primary_type']}). "
                "Manually confirm booting in Legacy Emulator? [Y/n]: "
            ).strip().lower()
            if ans == "n":
                print("Manual confirmation declined. Legacy binary remains quarantined in memory.")
                return
            ok, out_str, logs = MysteryCassetteSandbox.execute_confirmed_action(
                inspection=inspection,
                action_key="boot_legacy_game",
                app_dirs=self.app.get_app_dirs(),
                settings=self.settings,
                play_audio=True,
            )
            if report_cb:
                report_cb(inspection["report"] + "\n\n" + "\n".join(logs))

        self.run_in_background(task, activity_label="Inspecting Cassette Header...")

    # -----------------------------------------------------------------
    # Core Priority 1: Two-Way Text & Data Block-Parsing Pipeline
    # -----------------------------------------------------------------

    def encode_text_blocks(
        self,
        raw_text: str,
        file_path: str,
        doc_name: str,
        profile_key: str = "standard",
        block_size: int = 256,
        voice_on: bool = False,
        out_cb: Optional[Callable[[str], None]] = None,
        ticket: Optional[Any] = None,
    ) -> None:
        """
        Encodes raw text (from GUI text box or a `.txt`/`.md` file) into a
        modulated FSK audio block sequence saved as a `.wav` in `export/` and
        `cassette_data/text/`.
        """
        text_payload = (raw_text or "").strip()
        resolved_doc = (doc_name or "").strip() or "offline_note.txt"
        if not text_payload and file_path and os.path.isfile(file_path):
            try:
                with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                    text_payload = f.read()
                resolved_doc = os.path.basename(file_path)
            except Exception as e:
                self.log_cb(f"\n[Error] Failed to read text file: {e}\n")
                if ticket is not None:
                    ticket.fail(f"Failed to read text file: {e}")
                    self._notify_ticket_listeners()
                return

        if not text_payload:
            self.log_cb("\n[Warning] Please enter text in the text box or select a .txt/.md file to encode.\n")
            self.status_cb("Enter raw text or select a .txt/.md file first.")
            if ticket is not None:
                ticket.fail("No text payload provided.")
                self._notify_ticket_listeners()
            return

        active_ticket = ticket if ticket is not None else self.register_encode_ticket("archival", resolved_doc)

        def _run_body() -> str:
            safe_doc = os.path.basename(resolved_doc)
            if not safe_doc.lower().endswith((".txt", ".md")):
                safe_doc += ".txt"

            # Save source text in cassette_data/text/
            os.makedirs(self.app.cassette_text_dir, exist_ok=True)
            txt_save_path = os.path.join(self.app.cassette_text_dir, safe_doc)
            with open(txt_save_path, "w", encoding="utf-8") as f:
                f.write(text_payload)

            wav_bytes, meta = BlockTextCodec.encode_text_to_wav(
                text=text_payload,
                doc_name=safe_doc,
                profile_name=profile_key,
                block_size=max(32, min(4096, int(block_size))),
                voice_on=voice_on,
            )

            stem = os.path.splitext(safe_doc)[0]
            wav_name = f"tape_text_{stem}.wav"
            export_wav = os.path.join(self.app.export_dir, wav_name)
            archive_wav = os.path.join(self.app.cassette_text_dir, wav_name)
            with open(export_wav, "wb") as f:
                f.write(wav_bytes)
            with open(archive_wav, "wb") as f:
                f.write(wav_bytes)

            report_lines = [
                "=== FSK BLOCK-PARSED TEXT ENCODING COMPLETE ===",
                f"Document Name  : {meta['doc_name']} ({meta['total_bytes']:,} UTF-8 bytes)",
                f"FSK Block Map  : {meta['block_count']} block(s) @ {meta['block_size']} bytes/block",
                f"Modem Profile  : {meta['profile']} ({meta['baud']} Baud AFSK)",
                f"SHA-256 Digest : {meta['sha256']}",
                f"Audio Duration : {meta['duration_sec']:.1f}s ({len(wav_bytes):,} WAV bytes)",
                f"Saved Text     : {txt_save_path}",
                f"Saved Tape WAV : {export_wav}",
                f"Mirror WAV     : {archive_wav}",
            ]
            msg = "\n".join(report_lines)
            print("\n" + msg)
            if out_cb:
                out_cb(msg + "\n\n--- Encoded Source Text ---\n" + text_payload)
            self.app.logger.log("TEXT_BLOCK_ENCODE_GUI", "SUCCESS", {
                "Document": meta["doc_name"],
                "UTF-8 Bytes": meta["total_bytes"],
                "FSK Blocks": meta["block_count"],
                "Output WAV": wav_name,
            })
            return export_wav

        self.run_in_background(
            self._wrap_ticket_task(_run_body, active_ticket, "Text FSK encode cancelled or produced no output."),
            activity_label="Encoding Text to FSK Blocks...",
        )

    def decode_wav_to_text_console(
        self,
        wav_path: str,
        profile_key: str = "standard",
        out_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Demodulates a modulated `.wav` file back into plain text and displays it
        safely in the GUI console & text output viewer.
        """
        if not wav_path or not os.path.isfile(wav_path):
            self.log_cb("\n[Warning] Please select a modulated .wav file to decode to text.\n")
            self.status_cb("Select a .wav file to demodulate to plain text.")
            return

        def task() -> None:
            with open(wav_path, "rb") as f:
                wav_bytes = f.read()

            decoded_text, meta = BlockTextCodec.decode_wav_to_text(wav_bytes, profile_name=profile_key)
            os.makedirs(self.app.cassette_text_dir, exist_ok=True)
            safe_doc = os.path.basename(meta.get("doc_name") or "decoded_tape_text.txt")
            if not safe_doc.lower().endswith((".txt", ".md")):
                safe_doc += ".txt"
            saved_path = os.path.join(self.app.cassette_text_dir, f"decoded_{safe_doc}")
            with open(saved_path, "w", encoding="utf-8") as f:
                f.write(decoded_text)

            header = (
                f"=== DEMODULATED FSK AUDIO -> PLAIN TEXT ===\n"
                f"Source WAV      : {os.path.basename(wav_path)}\n"
                f"Document Name   : {meta['doc_name']}\n"
                f"Blocks Restored : {meta['blocks_recovered']} block(s) ({meta['total_bytes']:,} bytes)\n"
                f"SHA-256 Verified: {'YES (100% Bit-Exact)' if meta['verified'] else 'NO'}\n"
                f"Saved Text Copy : {saved_path}\n"
                f"-------------------------------------------\n"
                f"{decoded_text}"
            )
            print("\n" + header)
            if out_cb:
                out_cb(header)
            self.app.logger.log("TEXT_BLOCK_DECODE_GUI", "SUCCESS", {
                "Source WAV": os.path.basename(wav_path),
                "Document": meta["doc_name"],
                "Blocks Recovered": meta["blocks_recovered"],
                "Characters": len(decoded_text),
            })

        self.run_in_background(task, activity_label="Demodulating FSK Text Blocks...")

    # -----------------------------------------------------------------
    # Core Priority 2: The "Mystery Cassette" Inspection Sandbox
    # -----------------------------------------------------------------

    def sandbox_inspect_wav(
        self,
        wav_path: str,
        profile_key: str = "standard",
        out_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Safely demodulates and inspects the header of an unknown `.wav` cassette
        file in memory without auto-booting or writing files to disk.
        """
        if not wav_path or not os.path.isfile(wav_path):
            self.log_cb("\n[Warning] Please select a cassette .wav file to inspect in the Sandbox.\n")
            self.status_cb("Select a cassette .wav file to inspect.")
            return

        def task() -> None:
            inspection = MysteryCassetteSandbox.inspect_wav(wav_path, profile_key=profile_key)
            self.last_sandbox_inspection = inspection
            print("\n" + inspection["report"])
            if out_cb:
                out_cb(inspection["report"])
            self.status_cb(
                f"Sandbox Inspected: {inspection.get('wav_filename', '')} -> {inspection.get('primary_type', '')} (Awaiting Confirmation)"
            )
            self.app.logger.log("SANDBOX_INSPECT_GUI", "HOLD_FOR_CONFIRM", {
                "Source WAV": os.path.basename(wav_path),
                "Detected Type": inspection.get("primary_type", "Unknown"),
                "Entries": inspection.get("total_files", 0),
                "Integrity": "Verified" if inspection.get("integrity_verified") else "Unverified",
            })

        self.run_in_background(task, activity_label="Sandbox Header Inspection...")

    def sandbox_confirm_action(
        self,
        action_key: str,
        out_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Executes a manually confirmed action (`parse_text`, `play_sid`,
        `extract_files`, or `boot_legacy_game`) on the currently inspected
        cassette in the Mystery Sandbox.
        """
        if not self.last_sandbox_inspection or not self.last_sandbox_inspection.get("valid"):
            msg = "[!] Please click '1. Load & Inspect Cassette WAV Header' first before confirming an action."
            self.log_cb("\n" + msg + "\n")
            if out_cb:
                out_cb(msg)
            self.status_cb("Inspect a cassette WAV header first before confirming an action.")
            return

        def task() -> None:
            insp = self.last_sandbox_inspection
            assert insp is not None
            ok, result_text, logs = MysteryCassetteSandbox.execute_confirmed_action(
                inspection=insp,
                action_key=action_key,
                app_dirs=self.app.get_app_dirs(),
                settings=self.settings,
                play_audio=True,
            )
            combined = insp.get("report", "") + "\n\n" + "\n".join(logs)
            print("\n" + "\n".join(logs))
            if out_cb:
                out_cb(combined)
            self.app.logger.log("SANDBOX_CONFIRM_GUI", "SUCCESS" if ok else "FAILED", {
                "Source WAV": insp.get("wav_filename", "Unknown"),
                "Payload Type": insp.get("primary_type", "Unknown"),
                "Confirmed Action": action_key,
            })

        self.run_in_background(task, activity_label=f"Executing Confirmed: {action_key}...")

    # -----------------------------------------------------------------
    # Core Priority 3: Modern Audio to Retro 3-Voice C64 SID Translator
    # -----------------------------------------------------------------

    def translate_modern_music_to_sid(
        self,
        audio_path: str,
        title: str = "",
        max_dur_sec: float = 120.0,
        playback_dur_sec: float = 60.0,
        play_after: bool = True,
        stress_mode: Optional[str] = None,
        keep_midi: Optional[bool] = None,
        legato_gap_ms: Optional[float] = None,
        min_blip_ms: Optional[float] = None,
        omni_mode: Optional[bool] = None,
        out_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        4-stage Audio -> Filtering -> MIDI -> 3-Voice Commodore 64 SID pipeline:
          1. File Parsing: Decodes `.wav`/`.mp3`/`.flac`/`.ogg`/`.mp4` stream.
          2. Filtering: Evaluates frequency spread and runs multi-stage High-Pass
             (27 Hz) + Low-Pass (4250 Hz) filtering covering the full A0-C8 spectrum.
          3. MIDI Extraction: Extracts discrete polyphonic MIDI notes via Dual-Sweep
             HDR residual looping and Legato Note Smoothing (`legato_gap_ms`, `min_blip_ms`),
             saving `.mid` alongside `.sid` when `keep_midi` is enabled. When `omni_mode`
             is True, bypasses HPSS and pitch-tracks raw mixed vocals + drums directly.
          4. SID Generation: Compiles 3-voice MOS 6581 SID instructions governed
             by `stress_mode` (`[Safe]`, `[Stressful]`, `[Damaging]`), writes `.sid`,
             and synthesizes/plays preview audio.
        """
        if not audio_path or not os.path.isfile(audio_path):
            self.log_cb("\n[Warning] Please select a modern audio or MIDI file to translate to .sid.\n")
            self.status_cb("Select an audio/MIDI file (.wav/.mp3/.flac/.ogg/.mp4/.mid) to translate.")
            return

        resolved_stress = HardwareStressMode.normalize(stress_mode or self.settings.get("sid_stress_mode", "safe"))
        resolved_keep_midi = bool(
            keep_midi if keep_midi is not None else self.settings.get("keep_extracted_midi", True)
        )
        resolved_omni = bool(
            omni_mode if omni_mode is not None else self.settings.get("omni_mode", False)
        )
        resolved_legato_gap = float(
            legato_gap_ms if legato_gap_ms is not None else self.settings.get("legato_gap_ms", 80)
        )
        resolved_min_blip = float(
            min_blip_ms if min_blip_ms is not None else self.settings.get("min_blip_duration_ms", 30)
        )
        self.update_setting("sid_stress_mode", resolved_stress)
        self.update_setting("keep_extracted_midi", resolved_keep_midi)
        self.update_setting("omni_mode", resolved_omni)
        self.update_setting("legato_gap_ms", int(round(resolved_legato_gap)))
        self.update_setting("min_blip_duration_ms", int(round(resolved_min_blip)))
        self.update_setting("music_conversion_max_duration", int(max_dur_sec))
        self.update_setting("sid_playback_duration", int(playback_dur_sec))

        def _stage_progress(frac: float, stage_msg: str) -> None:
            clean_msg = strip_ansi(stage_msg).replace("\u2014", "--")
            self.progress_cb(max(0.0, min(1.0, float(frac))), clean_msg)
            self.status_cb(clean_msg)

        def task() -> None:
            _stage_progress(0.02, "Stage 1/4: File Parsing -- Initializing conversion pipeline...")
            os.makedirs(self.app.cassette_music_dir, exist_ok=True)
            stem = os.path.splitext(os.path.basename(audio_path))[0]
            clean_title = (title or stem)[:31]
            out_midi_path = os.path.join(self.app.cassette_music_dir, f"{stem}.mid")
            out_sid_path = os.path.join(self.app.cassette_music_dir, f"{stem}_3voice_{resolved_stress}.sid")

            ok, info, logs = ModernToRetroMusicTranslator.translate_audio_to_sid(
                input_audio_path=audio_path,
                output_sid_path=out_sid_path,
                title=clean_title,
                max_duration_sec=max_dur_sec,
                synthesize_preview_wav=True,
                preview_duration_sec=min(max_dur_sec, playback_dur_sec),
                stress_mode=resolved_stress,
                output_midi_path=out_midi_path,
                keep_midi=resolved_keep_midi,
                progress_cb=_stage_progress,
                legato_gap_ms=resolved_legato_gap,
                min_blip_ms=resolved_min_blip,
                omni_mode=resolved_omni,
            )
            if ok and play_after and info.get("preview_wav"):
                player = RetroGameManager._play_wav_nonblocking_or_short(
                    info["preview_wav"], duration_sec=playback_dur_sec
                )
                if player:
                    logs.append(
                        f"[+] Internal SID Playback active ({playback_dur_sec:.0f}s) via '{player}' ({info['preview_wav']})."
                    )
                else:
                    logs.append(f"[+] Playable SID audio rendered to '{info['preview_wav']}'.")

            full_report = "\n".join(logs)
            print("\n" + full_report)
            if out_cb:
                out_cb(full_report)
            self.app.logger.log("MUSIC_TO_SID_GUI", "SUCCESS" if ok else "FAILED", {
                "Source Audio": os.path.basename(audio_path),
                "Stereo Mode": "Enabled (Independent L+R)" if info.get("stereo_mode") else "Mono",
                "Keep Extracted MIDI": "Enabled (Un-Culled)" if resolved_keep_midi else "Disabled",
                "Omni-Transcription": "Enabled (Voice-to-MIDI)" if resolved_omni else "Disabled (HPSS Drums)",
                "Extracted MIDI": os.path.basename(out_midi_path) if resolved_keep_midi else "(In-Memory Only)",
                "Un-Culled MIDI Notes": info.get("midi_note_count", 0),
                "SID Culled Notes": info.get("sid_culled_note_count", 0),
                "Recursive Iterations": f"{info.get('recursive_iterations', 1)}/{MIDITranscriber.MAX_RECURSIVE_ITERATIONS} ({info.get('sweep2_stop_reason', 'done')})",
                "HPSS Drum Hits": info.get("hpss_percussive_onsets", 0),
                "Legato Gap (ms)": f"{resolved_legato_gap:.0f}ms",
                "Min Blip (ms)": f"{resolved_min_blip:.0f}ms",
                "Stress Mode": resolved_stress.upper(),
                "Output SID": os.path.basename(out_sid_path),
                "PAL Frames": info.get("pal_frames", 0),
                "Duration": f"{info.get('duration_sec', 0.0):.1f}s",
            })

        self.run_in_background(
            task,
            activity_label=f"Audio -> Filter -> MIDI -> SID [{resolved_stress.upper()}]...",
        )

    def extract_audio_to_midi_only(
        self,
        audio_path: str,
        title: str = "",
        max_dur_sec: float = 120.0,
        stress_mode: Optional[str] = None,
        legato_gap_ms: Optional[float] = None,
        min_blip_ms: Optional[float] = None,
        omni_mode: Optional[bool] = None,
        out_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Executes Stages 1-3 standalone: parses audio, runs multi-stage bandwidth
        filtering (27 Hz - 4250 Hz, A0-C8), extracts discrete polyphonic MIDI notes via
        Dual-Sweep HDR residual looping and legato note smoothing, and saves a Standard
        MIDI File (`.mid`, SMF Format 1) to `cassette_data/music_conversions/`.
        """
        if not audio_path or not os.path.isfile(audio_path):
            self.log_cb("\n[Warning] Please select an audio file to transcribe to MIDI (.mid).\n")
            self.status_cb("Select an audio file to extract discrete MIDI notes.")
            return

        resolved_stress = HardwareStressMode.normalize(stress_mode or self.settings.get("sid_stress_mode", "safe"))
        resolved_omni = bool(
            omni_mode if omni_mode is not None else self.settings.get("omni_mode", False)
        )
        resolved_legato_gap = float(
            legato_gap_ms if legato_gap_ms is not None else self.settings.get("legato_gap_ms", 80)
        )
        resolved_min_blip = float(
            min_blip_ms if min_blip_ms is not None else self.settings.get("min_blip_duration_ms", 30)
        )
        self.update_setting("omni_mode", resolved_omni)
        self.update_setting("legato_gap_ms", int(round(resolved_legato_gap)))
        self.update_setting("min_blip_duration_ms", int(round(resolved_min_blip)))
        profile = HardwareStressMode.get_profile(resolved_stress)

        def _stage_progress(frac: float, stage_msg: str) -> None:
            clean_msg = strip_ansi(stage_msg).replace("\u2014", "--")
            self.progress_cb(max(0.0, min(1.0, float(frac))), clean_msg)
            self.status_cb(clean_msg)

        def task() -> None:
            _stage_progress(0.04, "Stage 1/3: File Parsing -- Initializing MIDI extraction...")
            os.makedirs(self.app.cassette_music_dir, exist_ok=True)
            stem = os.path.splitext(os.path.basename(audio_path))[0]
            clean_title = (title or stem)[:31]
            out_mid = os.path.join(self.app.cassette_music_dir, f"{stem}.mid")

            ok, events, total_frames, stats, _spread, filter_logs, dec_msg = (
                MIDITranscriber.extract_stereo_audio_to_midi_events(
                    input_audio_path=audio_path,
                    max_duration_sec=max_dur_sec,
                    max_polyphony=max(3, int(profile["max_virtual_voices"])),
                    progress_cb=_stage_progress,
                    legato_gap_ms=resolved_legato_gap,
                    min_blip_ms=resolved_min_blip,
                    omni_mode=resolved_omni,
                )
            )
            if not ok:
                msg = f"[!] Audio decode/extraction failed: {dec_msg}"
                print(msg)
                if out_cb:
                    out_cb(msg)
                return

            mid_bytes = MIDITranscriber.write_midi_file(events, out_mid, title=clean_title)
            _stage_progress(1.0, f"Complete (100%) -- Extracted {stats['note_count']} un-culled MIDI notes -> {os.path.basename(out_mid)}")
            stereo_info = (
                f"Stereo (Independent L={stats.get('left_note_count', 0)}, R={stats.get('right_note_count', 0)})"
                if stats.get("stereo_mode")
                else "Mono"
            )
            lines = [
                "=== STAGES 1-3: FILTERED AUDIO -> UN-CULLED POLYPHONIC MIDI EXTRACTION REPORT ===",
                f"Source Audio     : {os.path.basename(audio_path)}",
                f"Decode Status    : {dec_msg}",
                f"Channel Mode     : {stereo_info}",
                f"Omni Mode        : {'ENABLED (HPSS bypassed, raw mix vocals+drums -> CQT)' if resolved_omni else 'Disabled (HPSS percussive bypass active)'}",
                *filter_logs,
                *[f"  {ilog}" for ilog in stats.get("iteration_logs", [])],
                f"Stress Polyphony : {profile['title']} (up to {profile['max_virtual_voices']} virtual voices; MIDI export un-culled)",
                (
                    f"HPSS Drum Bypass : {'Bypassed by Omni-Transcription' if resolved_omni else str(stats.get('hpss_percussive_onsets', 0)) + ' percussive spikes -> static C2 drum notes'}"
                ),
                f"Dual Sweep       : Sweep1 Strict={stats.get('strict_sweep_notes', 0)} notes | Sweep2 Wide Net={stats.get('wide_net_notes', 0)} notes ({stats.get('recursive_iterations', 1)}/{MIDITranscriber.MAX_RECURSIVE_ITERATIONS} loops, {stats.get('sweep2_stop_reason', 'done')}, HDR->{stats.get('hdr_min_db_end', -80.0):.0f}dB, ResRatio={stats.get('residual_energy_ratio', 1.0):.3f})",
                f"Legato Smoothing : Gap<={resolved_legato_gap:.0f}ms merged={stats.get('legato_merged_notes', 0)} | Blips<{resolved_min_blip:.0f}ms removed={stats.get('blip_notes_removed', 0)}",
                f"Extracted Notes  : {stats['note_count']} un-culled MIDI notes ({stats['duration_sec']:.1f}s)",
                f"Track Breakdown  : Lead={stats['lead_notes']} | Harmony={stats['harmony_notes']} | "
                f"Bass={stats['bass_notes']} | Percussion={stats['percussion_notes']}",
                f"Saved MIDI File  : {out_mid} ({mid_bytes:,} bytes, SMF Format 1)",
                "-----------------------------------------------------------------------",
                "Sample Extracted Discrete MIDI Note Events:",
            ]
            for ev in events[:12]:
                n_name = MIDITranscriber.midi_note_to_name(ev.note)
                lines.append(
                    f"  * {n_name:3s} (MIDI {ev.note:3d}, {ev.freq_hz:6.1f} Hz) | "
                    f"Role={ev.role:10s} | Vel={ev.velocity:3d} | "
                    f"{ev.start_frame * 0.02:5.2f}s -> {ev.end_frame * 0.02:5.2f}s"
                )
            rep = "\n".join(lines)
            print("\n" + rep)
            if out_cb:
                out_cb(rep)

        self.run_in_background(task, activity_label="Filtering & Extracting Audio -> MIDI (.mid)...")

    def play_sid_internally(
        self,
        sid_path: str,
        duration_sec: float = 60.0,
        stress_mode: Optional[str] = None,
        out_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """
        Synthesizes and plays a `.sid` file from `cassette_data/music_conversions/`
        internally using the built-in 6510 CPU + 3-Voice MOS 6581 SID synthesizer.
        """
        if not sid_path or not os.path.isfile(sid_path):
            self.log_cb("\n[Warning] Please select a .sid file to synthesize and play.\n")
            self.status_cb("Select a .sid file from cassette_data/music_conversions/.")
            return

        resolved_stress = HardwareStressMode.normalize(stress_mode or self.settings.get("sid_stress_mode", "safe"))
        self.update_setting("sid_stress_mode", resolved_stress)
        self.update_setting("sid_playback_duration", int(duration_sec))

        def task() -> None:
            os.makedirs(self.app.cassette_music_dir, exist_ok=True)
            stem = os.path.splitext(os.path.basename(sid_path))[0]
            preview_wav = os.path.join(self.app.cassette_music_dir, f"{stem}_sid6581_play.wav")
            ok, telemetry = RetroGameManager.synthesize_c64_sid_audio(
                file_path=sid_path,
                output_wav_path=preview_wav,
                duration_sec=duration_sec,
                sample_rate=48000,
                stress_mode=resolved_stress,
            )
            if ok:
                player = RetroGameManager._play_wav_nonblocking_or_short(preview_wav, duration_sec=duration_sec)
                if player:
                    telemetry.append(
                        f"[+] Internal SID Playback streaming ({duration_sec:.0f}s, Stress={resolved_stress.upper()}) "
                        f"via '{player}' ({preview_wav})."
                    )
                else:
                    telemetry.append(f"[+] Synthesized 48 kHz SID WAV saved to: {preview_wav}")
            rep = "\n".join(telemetry)
            print("\n" + rep)
            if out_cb:
                out_cb(rep)

        self.run_in_background(task, activity_label=f"Playing C64 SID ({duration_sec:.0f}s)...")

    def stop_audio_playback(self) -> None:
        """Stops any currently active audio playback process."""
        stopped = RetroGameManager.stop_playback()
        msg = "[+] Audio playback stopped." if stopped else "[*] No active audio playback process was running."
        print(msg)
        self.log_cb("\n" + msg + "\n")
        self.status_cb(msg)

    def export_sid_to_prg(
        self,
        sid_path: str,
        out_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Exports a compiled `.sid` into a standalone runnable C64 `.prg` (`2026 SYS 2061`)."""
        if not sid_path or not os.path.isfile(sid_path):
            self.log_cb("\n[Warning] Please select a .sid file to export as C64 .prg.\n")
            self.status_cb("Select a .sid file from cassette_data/music_conversions/.")
            return

        def task() -> None:
            _ensure_dsp_loaded()
            ok, info, logs = MIDIToSIDCompiler.compile_sid_to_c64_prg(sid_path)
            rep = "\n".join(logs)
            print("\n" + rep)
            if out_cb:
                out_cb(rep)
            self.app.logger.log("SID_TO_C64_PRG_GUI", "SUCCESS" if ok else "FAILED", {
                "Source SID": os.path.basename(sid_path),
                "Output PRG": os.path.basename(info.get("output_prg", "")),
                "PRG Size": f"{info.get('prg_size_bytes', 0):,} bytes" if ok else "N/A",
            })

        self.run_in_background(task, activity_label="Exporting Standalone C64 .prg...")

    def is_squelch_running(self) -> bool:
        """Returns True if the background Auto-Decode Squelch (DCD) daemon is active."""
        return self._dcd_daemon is not None and self._dcd_daemon.get_status().get("state") != "STOPPED"

    def get_live_nbsc_session(self) -> Optional[Any]:
        """Return the active verified/verifying `NBSCLiveSession` on the DCD daemon, if any."""
        daemon = self._dcd_daemon
        return daemon.get_live_nbsc_session() if daemon is not None else None

    def start_squelch_daemon(
        self,
        profile_key: str = "standard",
        dcd_status_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        dcd_result_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        capture_mode: str = "live",
        enable_loopback: bool = False,
        monitor_only: bool = False,
        enable_audio_cue: bool = True,
        auto_play_retro: bool = False,
        live_video_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        live_buffer_mode: str = "auto",
        on_started_cb: Optional[Callable[[bool], None]] = None,
    ) -> bool:
        """
        Arm the 5-second rolling FFT Auto-Decode Squelch (or Live Scope Monitor) daemon.
        When `on_started_cb` is provided, device probing and subprocess launch run
        in a detached background thread so GUI clicks never block.
        """
        def _do_start() -> bool:
            with self._dcd_op_lock:
                self.stop_squelch_daemon(flush_locked=False, blocking=False)
                try:
                    active_in, active_out = DeviceManager.get_active_devices()
                    mon_en_cfg, mon_dev_cfg = DeviceManager.get_monitor_config()
                    eff_loopback = bool(enable_loopback) or bool(mon_en_cfg)

                    def _on_status(snap: Dict[str, Any]) -> None:
                        if dcd_status_cb is not None:
                            dcd_status_cb(snap)
                        st = snap.get("state", "")
                        if st == "CARRIER_LOCKED":
                            warn = snap.get("signal_warning") or f"CARRIER LOCKED ({snap.get('peak_hz', 0):.0f} Hz)"
                            self.status_cb(warn)

                    def _on_decode(res: Dict[str, Any]) -> None:
                        summary = res.get("summary", "Auto-decode completed.")
                        self.log_cb(f"\n[DCD AUTO-DECODE] {summary}\n")
                        if res.get("decoded_text"):
                            self.log_cb(f"{res['decoded_text']}\n")
                        self.app.logger.log("DCD_AUTO_DECODE", "SUCCESS" if res.get("ok") else "CAPTURED", {
                            "Pilot Hz": f"{res.get('pilot_hz', 0):.1f}",
                            "Mode": res.get("mode", "none"),
                            "Snipped": f"{res.get('snipped_duration_sec', res.get('duration_sec', 0)):.2f}s",
                            "WAV": os.path.basename(res.get("wav_path", "")),
                        })
                        if dcd_result_cb is not None:
                            dcd_result_cb(res)
                        self.refresh_cb()
                        self.status_cb(summary)

                    daemon = AutoDecodeSquelchDaemon(
                        output_dir=self.app.received_dir,
                        converted_dir=self.app.converted_dir,
                        input_device=active_in,
                        profile_name=profile_key,
                        buffer_seconds=5.0,
                        status_callback=_on_status,
                        decode_callback=_on_decode,
                        capture_mode=capture_mode,
                        enable_loopback=eff_loopback,
                        monitor_only=monitor_only,
                        enable_audio_cue=enable_audio_cue,
                        auto_play_retro=auto_play_retro,
                        live_video_callback=live_video_callback,
                        live_buffer_mode=live_buffer_mode,
                        monitor_output_device=mon_dev_cfg,
                        deck_output_device=active_out,
                    )
                    init_vol = max(0.0, min(1.0, float(self.settings.get("live_nbsc_volume", 80)) / 100.0))
                    init_muted = bool(self.settings.get("live_nbsc_muted", False))
                    daemon.set_live_audio_controls(init_vol, init_muted)
                    daemon.start()
                    self._dcd_daemon = daemon
                    if monitor_only:
                        self.log_cb(
                            f"\n[LIVE SCOPE] 5.0s FFT Visualizer active on '{active_in.get('desc', 'Default')}' (monitor only).\n"
                        )
                        self.status_cb("Live Audio Scope active (monitor only - no capture/decode).")
                    else:
                        self.log_cb(
                            f"\n[DCD ARMED] 5.0s rolling FFT pilot monitor listening on '{active_in.get('desc', 'Default')}'...\n"
                        )
                        self.status_cb("Auto-Decode Squelch (DCD) armed: listening for tape pilot tone...")
                    ok = True
                except Exception as exc:
                    self._dcd_daemon = None
                    self.log_cb(f"\n[!] Failed to start Auto-Decode Squelch Daemon: {exc}\n")
                    self.status_cb(f"DCD Error: {exc}")
                    ok = False
            if on_started_cb is not None:
                try:
                    on_started_cb(ok)
                except Exception:
                    pass
            return ok

        if on_started_cb is not None:
            threading.Thread(target=_do_start, daemon=True, name="DCDStartWorker").start()
            return True
        return _do_start()

    def set_live_audio_controls(self, volume: float, muted: bool) -> None:
        with self._dcd_op_lock:
            daemon = self._dcd_daemon
        if daemon is not None and hasattr(daemon, "set_live_audio_controls"):
            try:
                daemon.set_live_audio_controls(volume, muted)
            except Exception:
                pass

    def finish_squelch_capture_now(self) -> bool:
        """Manually finish and decode the currently locked DCD capture without waiting or aborting."""
        daemon = self._dcd_daemon
        if daemon is None:
            self.status_cb("DCD is not running.")
            return False
        ok = daemon.finish_captured_now()
        if ok:
            self.log_cb("\n[DCD] Manual End-of-Tape Finish triggered -- snipping and decoding now...\n")
            self.status_cb("Manual End-of-Tape Finish triggered -- decoding capture...")
        else:
            self.status_cb("No active locked tape capture to finish yet.")
        return ok

    def force_abort_squelch(self) -> None:
        """Emergency fail-safe abort: immediately kills stream subprocesses & resets without decoding."""
        daemon = self._dcd_daemon
        self._dcd_daemon = None
        if daemon is not None:
            try:
                daemon.force_abort()
            except Exception:
                pass
        self.log_cb("\n[DCD ABORTED] Stream killed and buffers reset safely (no decode).\n")
        self.status_cb("DCD Force Aborted -- stream reset safely.")

    def stop_squelch_daemon(self, flush_locked: bool = True, blocking: bool = True) -> None:
        """Stop the background Auto-Decode Squelch (DCD) daemon cleanly (non-blocking when blocking=False)."""
        daemon = self._dcd_daemon
        self._dcd_daemon = None
        if daemon is not None:
            try:
                daemon.stop(flush_locked=flush_locked, wait_workers=blocking)
            except Exception:
                pass
            self.status_cb("Auto-Decode Squelch (DCD) disarmed.")


# =====================================================================
# FRONTEND 1: STANDARD LIBRARY TKINTER (Dark-Grey Sidebar + Diagnostics)
# =====================================================================

TK_UI_FONT: str = (
    "Segoe UI" if sys.platform == "win32" else ("Helvetica" if sys.platform == "darwin" else "Sans")
)
TK_MONO_FONT: str = (
    "Consolas" if sys.platform == "win32" else ("Menlo" if sys.platform == "darwin" else "Monospace")
)


def compute_tk_mousewheel_units(event: Any, platform_name: Optional[str] = None) -> int:
    """Convert a Tkinter `<MouseWheel>`, `<Button-4>`, or `<Button-5>` event to signed scroll units."""
    btn_num = getattr(event, "num", None)
    if btn_num == 4:
        return -1
    if btn_num == 5:
        return 1

    raw_delta = getattr(event, "delta", 0) or 0
    try:
        delta = float(raw_delta)
    except (TypeError, ValueError):
        return 0
    if delta == 0.0:
        return 0

    plat = (platform_name or sys.platform).lower()
    if plat == "darwin":
        units = int(-1 * delta)
    else:
        units = int(-1 * (delta / 120.0))
    if units == 0:
        return -1 if delta > 0 else 1
    return units


def set_tk_window_zoomed(
    root: Any,
    zoomed: bool = True,
    platform_name: Optional[str] = None,
) -> bool:
    """Maximize or restore a Tkinter root window cleanly across Windows, macOS, and Linux."""
    plat = (platform_name or sys.platform).lower()
    try:
        if plat.startswith("win") or plat == "darwin":
            root.state("zoomed" if zoomed else "normal")
        else:
            root.attributes("-zoomed", bool(zoomed))
        return True
    except Exception:
        return False


def _install_tk_mousewheel_bindings(
    root: Any,
    scrollable_canvases: Sequence[Any],
    *,
    platform_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Install cross-platform pointer-aware mousewheel scrolling across scrollable Canvases, Text, and Listboxes."""
    canvases = [c for c in scrollable_canvases if c is not None]
    canvas_ids = {id(c) for c in canvases}
    hovered_holder: Dict[str, Any] = {"canvas": None}

    for cv in canvases:
        try:
            cv.bind("<Enter>", lambda _e, c=cv: hovered_holder.__setitem__("canvas", c), add="+")
            cv.bind(
                "<Leave>",
                lambda _e, c=cv: (
                    hovered_holder.__setitem__("canvas", None)
                    if hovered_holder.get("canvas") is c
                    else None
                ),
                add="+",
            )
        except Exception:
            pass

    def _widget_can_scroll(w: Any, units: int) -> bool:
        try:
            lo, hi = w.yview()
        except Exception:
            return False
        if (hi - lo) >= 0.999:
            return False
        if units < 0 and lo <= 0.0:
            return False
        if units > 0 and hi >= 1.0:
            return False
        return True

    def _canvas_can_scroll(cv: Any) -> bool:
        try:
            lo, hi = cv.yview()
            return (hi - lo) < 0.999
        except Exception:
            return False

    def _on_mousewheel(event: Any) -> Optional[str]:
        units = compute_tk_mousewheel_units(event, platform_name=platform_name)
        if units == 0:
            return None

        start_w = None
        x_root = getattr(event, "x_root", None)
        y_root = getattr(event, "y_root", None)
        if x_root is not None and y_root is not None:
            try:
                start_w = root.winfo_containing(int(x_root), int(y_root))
            except Exception:
                start_w = None
        if start_w is None:
            start_w = getattr(event, "widget", None)

        cur = start_w
        visited: set[int] = set()
        while cur is not None and id(cur) not in visited:
            visited.add(id(cur))
            try:
                w_cls = str(cur.winfo_class() or "")
                w_name = str(cur)
            except Exception:
                w_cls = type(cur).__name__
                w_name = ""

            if "Combobox" in w_cls or "Popdown" in w_cls or "Combobox" in w_name or "Popdown" in w_name:
                return None

            if (
                id(cur) not in canvas_ids
                and w_cls in ("Text", "Listbox")
                and hasattr(cur, "yview")
                and hasattr(cur, "yview_scroll")
            ):
                if _widget_can_scroll(cur, units):
                    try:
                        cur.yview_scroll(units, "units")
                        return "break"
                    except Exception:
                        pass

            if id(cur) in canvas_ids:
                if _canvas_can_scroll(cur):
                    try:
                        cur.yview_scroll(units, "units")
                        return "break"
                    except Exception:
                        pass

            cur = getattr(cur, "master", None)

        fallback_cv = hovered_holder.get("canvas")
        if fallback_cv is not None and _canvas_can_scroll(fallback_cv):
            try:
                fallback_cv.yview_scroll(units, "units")
                return "break"
            except Exception:
                pass
        return None

    for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        try:
            root.bind_all(seq, _on_mousewheel, add="+")
        except Exception:
            pass

    def _unbind_all() -> None:
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            try:
                root.unbind_all(seq)
            except Exception:
                pass

    return {"handler": _on_mousewheel, "unbind_all": _unbind_all}


def _tint_dark_icon_pil(
    pil_im: Any,
    *,
    luma_threshold: float = 110.0,
) -> Tuple[Any, bool]:
    """Lift dark-on-dark UI icons (e.g. reely_logo.png) to light silver + crimson."""
    from PIL import Image  # type: ignore

    rgba = pil_im if pil_im.mode == "RGBA" else pil_im.convert("RGBA")
    w, h = rgba.size
    if w <= 0 or h <= 0:
        return rgba, False

    raw = bytearray(rgba.tobytes("raw", "RGBA"))
    vis_count = 0
    luma_sum = 0.0
    for i in range(0, len(raw), 4):
        if raw[i + 3] > 20:
            vis_count += 1
            luma_sum += 0.299 * raw[i] + 0.587 * raw[i + 1] + 0.114 * raw[i + 2]

    avg_luma = (luma_sum / vis_count) if vis_count > 0 else 255.0
    if avg_luma >= float(luma_threshold):
        return rgba, False

    for i in range(0, len(raw), 4):
        a = raw[i + 3]
        if a == 0:
            continue
        r, g, b = raw[i], raw[i + 1], raw[i + 2]
        if r > g + 18 and r > b + 18:
            raw[i] = min(239, max(200, int(r * 1.9 + 60)))
            raw[i + 1] = min(72, int(g * 1.15 + 24))
            raw[i + 2] = min(76, int(b * 1.15 + 28))
        else:
            luma = 0.299 * r + 0.587 * g + 0.114 * b
            if luma < 145.0:
                base = int(round(198.0 + min(1.0, luma / 145.0) * 44.0))
                raw[i] = base
                raw[i + 1] = base
                raw[i + 2] = min(250, base + 4)

    return Image.frombytes("RGBA", (w, h), bytes(raw)), True


def get_tk_version_tuple(root: Any) -> Tuple[int, int]:
    """Return `(major, minor)` Tcl/Tk patchlevel version cleanly across 8.6 and 9.x."""
    try:
        raw = str(root.tk.call("info", "patchlevel") or "").strip()
        parts = raw.split(".")
        if len(parts) >= 2:
            return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return (8, 6)


def resolve_gui_toolkit_order(
    *,
    platform_name: Optional[str] = None,
    env_toolkit: Optional[str] = None,
) -> Tuple[str, ...]:
    """Select ordered GUI toolkit preference while never launching more than one backend."""
    raw = str(env_toolkit if env_toolkit is not None else os.environ.get("REELY_GUI_TOOLKIT", "")).strip().lower()
    if raw in ("tk", "tkinter"):
        return ("tk",)
    if raw in ("gtk", "gtk4"):
        return ("gtk4",)
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("linux"):
        return ("gtk4", "tk")
    return ("tk", "gtk4")


def _bind_tk_scrollable_canvas(
    canvas: Any,
    inner_frame: Any,
    window_id: Any,
    *,
    fill_viewport_height: bool = True,
    vbar: Optional[Any] = None,
    on_error: Optional[Callable[[Exception], None]] = None,
) -> Callable[..., None]:
    """Keep a Tkinter scrollable Canvas window item, scrollregion, and auto-hidden scrollbar in sync."""
    _last_geom: Dict[str, Any] = {"w": None, "h": None}
    _vbar_state: Dict[str, bool] = {"shown": True}
    _syncing: Dict[str, bool] = {"active": False}

    def _sync(event: Optional[Any] = None, *, from_canvas: bool = False) -> None:
        if _syncing["active"]:
            return
        _syncing["active"] = True
        try:
            raw_w = getattr(event, "width", None) if (from_canvas and event is not None) else None
            raw_h = getattr(event, "height", None) if (from_canvas and event is not None) else None
            c_w = int(raw_w) if raw_w is not None else int(canvas.winfo_width())
            c_h = int(raw_h) if raw_h is not None else int(canvas.winfo_height())
            req_h = max(1, int(inner_frame.winfo_reqheight()))

            if vbar is not None and c_h > 1:
                if not _vbar_state["shown"] and req_h > (c_h + 6):
                    try:
                        vbar.pack(side="right", fill="y", before=canvas)
                    except Exception:
                        vbar.pack(side="right", fill="y")
                    _vbar_state["shown"] = True
                elif _vbar_state["shown"] and req_h < (c_h - 6):
                    try:
                        vbar.pack_forget()
                    except Exception:
                        pass
                    if hasattr(canvas, "yview_moveto"):
                        try:
                            canvas.yview_moveto(0.0)
                        except Exception:
                            pass
                    _vbar_state["shown"] = False

            if c_w > 1:
                if fill_viewport_height and c_h > 1:
                    target_h = max(c_h, req_h)
                    if (_last_geom["w"], _last_geom["h"]) != (c_w, target_h):
                        canvas.itemconfigure(window_id, width=c_w, height=target_h)
                        _last_geom["w"], _last_geom["h"] = c_w, target_h
                elif _last_geom["w"] != c_w:
                    canvas.itemconfigure(window_id, width=c_w)
                    _last_geom["w"] = c_w

            bbox = canvas.bbox("all") if hasattr(canvas, "bbox") else None
            if (
                isinstance(bbox, (tuple, list))
                and len(bbox) == 4
                and bbox[2] > bbox[0]
                and bbox[3] > bbox[1]
            ):
                canvas.configure(scrollregion=tuple(bbox))
            elif c_w > 1:
                fallback_h = max(c_h, req_h) if (fill_viewport_height and c_h > 1) else req_h
                canvas.configure(scrollregion=(0, 0, c_w, fallback_h))
        except Exception as exc:
            exists = True
            try:
                if hasattr(canvas, "winfo_exists"):
                    exists = bool(canvas.winfo_exists())
            except Exception:
                exists = False
            if exists:
                import traceback

                traceback.print_exc(file=sys.stderr)
                if on_error is not None:
                    on_error(exc)
        finally:
            _syncing["active"] = False

    inner_frame.bind("<Configure>", lambda e: _sync(e, from_canvas=False), add="+")
    canvas.bind("<Configure>", lambda e: _sync(e, from_canvas=True), add="+")
    return _sync


def _safe_build_tk_page(
    page_key: str,
    parent_page: Any,
    builder_fn: Callable[[], Any],
    *,
    fallback: Any = None,
    bg_card: str = "#141418",
    fg_err: str = "#fca5a5",
    ui_font: str = TK_UI_FONT,
    append_log: Optional[Callable[[str], None]] = None,
) -> Any:
    """Build a Tkinter page safely, printing tracebacks and showing an inline banner instead of a blank page on error."""
    try:
        return builder_fn()
    except Exception as exc:
        import traceback

        traceback.print_exc(file=sys.stderr)
        msg = f"Failed to render '{page_key}' view: {exc}"
        if append_log is not None:
            try:
                append_log(f"\n[UI ERROR] {msg}\n")
            except Exception:
                pass
        try:
            import tkinter as tk

            tk.Label(
                parent_page,
                text=msg,
                bg=bg_card,
                fg=fg_err,
                font=(ui_font, 10, "bold"),
                wraplength=640,
                justify="left",
                anchor="w",
                padx=8,
                pady=12,
            ).pack(fill="x", anchor="w")
        except Exception:
            pass
        return fallback


def _blend_tk_hex(hex_a: str, hex_b: str, t: float) -> str:
    """Linearly interpolate between two `#rrggbb` colors with clamping."""
    t_c = max(0.0, min(1.0, float(t)))

    def _parse(h: str, fb: Tuple[int, int, int]) -> Tuple[int, int, int]:
        s = str(h or "").strip().lstrip("#")
        if len(s) != 6:
            return fb
        try:
            return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
        except Exception:
            return fb

    r0, g0, b0 = _parse(hex_a, (77, 18, 24))
    r1, g1, b1 = _parse(hex_b, (18, 18, 22))
    r = int(round(r0 + (r1 - r0) * t_c))
    g = int(round(g0 + (g1 - g0) * t_c))
    b = int(round(b0 + (b1 - b0) * t_c))
    return f"#{r:02x}{g:02x}{b:02x}"


def _clip_polygon_halfspace(
    poly: Sequence[Tuple[float, float]],
    eval_fn: Callable[[float, float], float],
) -> List[Tuple[float, float]]:
    """Clip a 2D polygon against `eval_fn(x, y) >= 0` using Sutherland-Hodgman."""
    if not poly:
        return []
    out: List[Tuple[float, float]] = []
    n = len(poly)
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        da = eval_fn(ax, ay)
        db = eval_fn(bx, by)
        in_a = da >= -1e-9
        in_b = db >= -1e-9
        if in_a and in_b:
            out.append((bx, by))
        elif in_a and not in_b:
            denom = da - db
            t = 0.0 if abs(denom) < 1e-12 else da / denom
            out.append((ax + t * (bx - ax), ay + t * (by - ay)))
        elif not in_a and in_b:
            denom = da - db
            t = 0.0 if abs(denom) < 1e-12 else da / denom
            out.append((ax + t * (bx - ax), ay + t * (by - ay)))
            out.append((bx, by))
    return out


def render_tk_header_decor(
    canvas: Any,
    width: int,
    height: int,
    *,
    bg_hex: str = "#121216",
    platform_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Draw left-to-right fading dark-maroon hexagons and (on Windows) top-right corner stripes."""
    for tag in ("hdr_hex", "hdr_win_stripe"):
        try:
            canvas.delete(tag)
        except Exception:
            pass

    w = int(width)
    h = int(height)
    is_win = (platform_name or sys.platform).lower() == "win32"
    stripe_perp_px = 10.0
    step_u = stripe_perp_px * math.sqrt(2.0)
    corner_w = max(24.0, float(w) / 28.0) if (is_win and w >= 16) else 0.0

    if w < 16 or h < 16:
        return {
            "hex_count": 0,
            "win_stripe_count": 0,
            "corner_width": corner_w,
            "stripe_perp_px": stripe_perp_px,
            "stripe_edge_step_px": step_u,
            "is_windows": is_win,
        }

    # 1. Left-to-right fading dark-maroon hexagonal honeycomb
    hex_r = 14.0
    dx = math.sqrt(3.0) * hex_r
    dy = 1.5 * hex_r
    fade_end_x = max(120.0, float(w) * 0.62)
    max_col = int(math.ceil((fade_end_x + hex_r * 2.0) / dx)) + 1
    max_row = int(math.ceil(float(h) / dy)) + 2
    hex_count = 0

    for row_i in range(-1, max_row):
        hy = float(row_i) * dy
        x_off = (0.5 * dx) if (row_i & 1) else 0.0
        for col_i in range(-1, max_col):
            hx = float(col_i) * dx + x_off
            if hx + hex_r < 0.0 or hx - hex_r > fade_end_x:
                continue
            t_x = max(0.0, min(1.0, hx / fade_end_x))
            if t_x >= 0.99:
                continue
            fade = 0.22 + 0.78 * (t_x ** 1.25)
            col = _blend_tk_hex("#59121a", bg_hex, fade)
            pts: List[float] = []
            for k in range(6):
                ang = math.radians(60 * k - 30)
                pts.extend((hx + hex_r * math.cos(ang), hy + hex_r * math.sin(ang)))
            canvas.create_polygon(*pts, fill="", outline=col, width=1, tags="hdr_hex")
            hex_count += 1

    # 2. Windows-only top-right corner diagonal hazard/accent stripe cluster (10 px perpendicular bands)
    win_stripe_count = 0
    if is_win and corner_w > 0.0:
        rect: List[Tuple[float, float]] = [(0.0, 0.0), (float(w), 0.0), (float(w), float(h)), (0.0, float(h))]
        u0 = 0.0
        while u0 < corner_w - 0.5:
            u1 = min(corner_w, u0 + step_u)
            if u1 - u0 > 0.5:
                band = _clip_polygon_halfspace(rect, lambda x, y, lo=u0: (float(w) - x) + y - lo)
                band = _clip_polygon_halfspace(band, lambda x, y, hi=u1: hi - ((float(w) - x) + y))
                if len(band) >= 3:
                    flat = [coord for pt in band for coord in pt]
                    canvas.create_polygon(*flat, fill="#7f1d1d", outline="", tags="hdr_win_stripe")
                    win_stripe_count += 1
            u0 += 2.0 * step_u

    for tag in ("hdr_win_stripe", "hdr_hex"):
        if hasattr(canvas, "lower"):
            try:
                canvas.lower(tag)
            except Exception:
                pass

    return {
        "hex_count": hex_count,
        "win_stripe_count": win_stripe_count,
        "corner_width": corner_w,
        "stripe_perp_px": stripe_perp_px,
        "stripe_edge_step_px": step_u,
        "is_windows": is_win,
    }


def _apply_tk_optical_header_visibility(
    eject_btn: Any,
    enabled: bool,
    *,
    nav_btn: Any = None,
    shortcuts: Sequence[Any] = (),
) -> None:
    """Show or hide persistent Tkinter optical controls when `cd_optical_mode` toggles."""
    on = bool(enabled)
    if eject_btn is not None:
        if on:
            eject_btn.pack(side="right", padx=(6, 0))
        elif hasattr(eject_btn, "pack_forget"):
            eject_btn.pack_forget()
    if nav_btn is not None:
        if on:
            nav_btn.pack(fill="x", pady=1)
        elif hasattr(nav_btn, "pack_forget"):
            nav_btn.pack_forget()
    for btn in shortcuts or ():
        if btn is None:
            continue
        if on:
            btn.pack(side="left", padx=(0, 6))
        elif hasattr(btn, "pack_forget"):
            btn.pack_forget()


def _apply_tk_settings_state(
    settings: Dict[str, Any],
    *,
    voice_var: Any = None,
    set_pipeline_visibility: Optional[Callable[[bool], None]] = None,
    inc_status_var: Any = None,
    last_inc_count: int = 0,
    advanced_frames: Sequence[Any] = (),
    dev_frame: Any = None,
    video_enc_ui: Optional[Dict[str, Any]] = None,
    nbsc_live_ui: Optional[Dict[str, Any]] = None,
    optical_disc_ui: Optional[Dict[str, Any]] = None,
    tk_eject_btn: Any = None,
    tk_optical_nav_btn: Any = None,
    tk_optical_shortcuts: Sequence[Any] = (),
    mtrans_play_dur_var: Any = None,
    mtrans_conv_dur_var: Any = None,
    mtrans_legato_gap_var: Any = None,
    mtrans_min_blip_var: Any = None,
    evaluate_diagnostics_cb: Optional[Callable[[], None]] = None,
) -> None:
    """Propagate current Reely settings dictionary across live Tkinter workspace widgets."""
    if voice_var is not None:
        voice_var.set(bool(settings.get("default_voice_intro", True)))
    if set_pipeline_visibility is not None:
        set_pipeline_visibility(bool(settings.get("show_pipeline", False)))
    curr_lim = int(settings.get("increment_limit", 0) or 0)
    if inc_status_var is not None:
        lim_lbl = "Infinite (0)" if curr_lim == 0 else str(curr_lim)
        inc_status_var.set(f"Increments Taken: {int(last_inc_count)} | Active Limiter: {lim_lbl}")
    is_simple = bool(settings.get("simpler_gui", False))
    for frame in advanced_frames or ():
        if is_simple:
            frame.pack_forget()
        else:
            frame.pack(fill="x", pady=4)
    if dev_frame is not None:
        if bool(settings.get("dev_mode", False)):
            dev_frame.pack(fill="x", pady=6)
        else:
            dev_frame.pack_forget()
    if video_enc_ui is not None and "set_override" in video_enc_ui:
        video_enc_ui["set_override"](bool(settings.get("override_empirical_limits", False)))
    cd_opt_on = bool(settings.get("cd_optical_mode", False))
    _apply_tk_optical_header_visibility(
        tk_eject_btn,
        cd_opt_on,
        nav_btn=tk_optical_nav_btn,
        shortcuts=tk_optical_shortcuts,
    )
    if video_enc_ui is not None and "set_optical_mode" in video_enc_ui:
        video_enc_ui["set_optical_mode"](cd_opt_on)
    if nbsc_live_ui is not None and "set_optical_mode" in nbsc_live_ui:
        nbsc_live_ui["set_optical_mode"](cd_opt_on)
    if optical_disc_ui is not None and "set_optical_mode" in optical_disc_ui:
        optical_disc_ui["set_optical_mode"](cd_opt_on)
        if "sync_hardware" in optical_disc_ui:
            optical_disc_ui["sync_hardware"]()
    if mtrans_play_dur_var is not None and "sid_playback_duration" in settings:
        mtrans_play_dur_var.set(int(settings["sid_playback_duration"]))
    if mtrans_conv_dur_var is not None and "music_conversion_max_duration" in settings:
        mtrans_conv_dur_var.set(int(settings["music_conversion_max_duration"]))
    if mtrans_legato_gap_var is not None and "legato_gap_ms" in settings:
        mtrans_legato_gap_var.set(int(settings["legato_gap_ms"]))
    if mtrans_min_blip_var is not None and "min_blip_duration_ms" in settings:
        mtrans_min_blip_var.set(int(settings["min_blip_duration_ms"]))
    if evaluate_diagnostics_cb is not None:
        evaluate_diagnostics_cb()


def _apply_tk_packet_actuation(
    packet_registry: Any,
    *,
    root: Any = None,
    brand_title_lbl: Any = None,
    dash_ui: Optional[Dict[str, Any]] = None,
    tk_nav_buttons: Optional[Dict[str, Any]] = None,
    tk_cat_buttons: Optional[Dict[str, Any]] = None,
    active_tk_page: Optional[Dict[str, str]] = None,
    show_page: Optional[Callable[..., None]] = None,
    rebuild_pills_cb: Optional[Callable[[str, str], None]] = None,
) -> str:
    """Propagate PacketRegistry edition branding and lockouts across Tkinter shell widgets."""
    ed_name = str(getattr(packet_registry, "edition_name", "Reely") or "Reely")
    if root is not None and hasattr(root, "title"):
        root.title(f"{ed_name} -- Analog Tape Data, NBSC+ Video & SID Suite")
    if brand_title_lbl is not None:
        brand_title_lbl.configure(text=ed_name.upper())
    if dash_ui is not None:
        if "set_edition_name" in dash_ui:
            dash_ui["set_edition_name"](ed_name)
        if "set_button_locked" in dash_ui and "buttons" in dash_ui:
            for dk in dash_ui["buttons"]:
                dash_ui["set_button_locked"](dk, bool(packet_registry.is_view_locked(dk)))

    cur_page = (active_tk_page or {}).get("name", "")
    cur_cat = (active_tk_page or {}).get("cat", "")

    for k, btn in (tk_nav_buttons or {}).items():
        if k == "recovery":
            continue
        locked = bool(packet_registry.is_view_locked(k))
        if locked:
            btn.configure(state="disabled", bg="#121215", fg="#52525b")
        else:
            btn.configure(
                state="normal",
                bg="#b91c1c" if k == cur_page else ("#18181d" if k == "settings" else "#141418"),
                fg="#ffffff" if k == cur_page else ("#f5f5f7" if k == "settings" else "#f5f5f7"),
            )

    for ck, cbtn in (tk_cat_buttons or {}).items():
        if hasattr(packet_registry, "is_category_locked") and packet_registry.is_category_locked(ck):
            cbtn.configure(state="disabled", fg="#52525b")
        else:
            cbtn.configure(state="normal", fg="#ffffff" if ck == cur_cat else "#d4d4d8")

    if cur_page and cur_page not in ("dashboard", "packets") and packet_registry.is_view_locked(cur_page):
        if show_page is not None:
            show_page("packets", persist_last=False)
    elif cur_page and cur_page != "dashboard" and cur_cat and rebuild_pills_cb is not None:
        rebuild_pills_cb(cur_cat, cur_page)
    return ed_name


def _configure_tk_dark_theme(
    root: Any,
    style: Any,
    *,
    bg_dark: str = "#0d0d0d",
    bg_sidebar: str = "#101013",
    bg_card: str = "#141418",
    bg_input: str = "#0b0b0d",
    fg_main: str = "#f5f5f7",
    fg_muted: str = "#9ca3af",
    ui_font: str = TK_UI_FONT,
    platform_name: Optional[str] = None,
) -> str:
    """Enforce the `clam` ttk theme and unified GTK4-aligned crimson/charcoal styles across platforms."""
    _ = (platform_name or sys.platform).lower()
    _tk_ver = get_tk_version_tuple(root)
    active_theme = ""
    for candidate in ("clam", "alt"):
        try:
            style.theme_use(candidate)
            active_theme = candidate
            break
        except Exception:
            continue

    root.option_add("*selectBackground", "#dc2626")
    root.option_add("*selectForeground", "#ffffff")
    root.option_add("*HighlightColor", "#dc2626")
    root.option_add("*HighlightBackground", "#33333a")
    root.option_add("*activeBackground", "#b91c1c")
    root.option_add("*activeForeground", "#ffffff")
    root.option_add("*Button.highlightThickness", 0)
    root.option_add("*Button.borderWidth", 0)
    root.option_add("*Checkbutton.background", bg_card)
    root.option_add("*Checkbutton.foreground", fg_main)
    root.option_add("*Checkbutton.activeBackground", "#2a1215")
    root.option_add("*Checkbutton.activeForeground", "#ffffff")
    root.option_add("*Checkbutton.selectColor", "#1c1c21")
    root.option_add("*Checkbutton.disabledForeground", "#52525b")
    root.option_add("*Checkbutton.borderWidth", 0)
    root.option_add("*Checkbutton.highlightThickness", 1)
    root.option_add("*Checkbutton.highlightBackground", "#33333a")
    root.option_add("*Checkbutton.highlightColor", "#dc2626")
    root.option_add("*Radiobutton.background", bg_card)
    root.option_add("*Radiobutton.foreground", fg_main)
    root.option_add("*Radiobutton.activeBackground", "#2a1215")
    root.option_add("*Radiobutton.activeForeground", "#ffffff")
    root.option_add("*Radiobutton.selectColor", "#1c1c21")
    root.option_add("*Radiobutton.disabledForeground", "#52525b")
    root.option_add("*Entry.background", bg_input)
    root.option_add("*Entry.foreground", fg_main)
    root.option_add("*Entry.insertBackground", fg_main)
    root.option_add("*Entry.disabledBackground", "#141418")
    root.option_add("*Entry.disabledForeground", "#71717a")
    root.option_add("*Entry.readonlyBackground", bg_input)
    root.option_add("*Entry.highlightThickness", 1)
    root.option_add("*Entry.borderWidth", 0)
    root.option_add("*Spinbox.background", bg_input)
    root.option_add("*Spinbox.foreground", fg_main)
    root.option_add("*Spinbox.buttonBackground", "#27272e")
    root.option_add("*Spinbox.insertBackground", fg_main)
    root.option_add("*Spinbox.disabledBackground", "#141418")
    root.option_add("*Spinbox.disabledForeground", "#71717a")
    root.option_add("*Spinbox.readonlyBackground", bg_input)
    root.option_add("*Spinbox.highlightThickness", 1)
    root.option_add("*Spinbox.highlightBackground", "#33333a")
    root.option_add("*Spinbox.highlightColor", "#dc2626")
    root.option_add("*Spinbox.borderWidth", 0)
    root.option_add("*Listbox.background", bg_input)
    root.option_add("*Listbox.foreground", fg_main)
    root.option_add("*Listbox.selectBackground", "#b91c1c")
    root.option_add("*Listbox.selectForeground", "#ffffff")
    root.option_add("*Listbox.highlightThickness", 1)
    root.option_add("*Listbox.highlightBackground", "#33333a")
    root.option_add("*Listbox.highlightColor", "#dc2626")
    root.option_add("*TCombobox*Listbox.background", bg_input)
    root.option_add("*TCombobox*Listbox.foreground", fg_main)
    root.option_add("*TCombobox*Listbox.selectBackground", "#dc2626")
    root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")

    style.configure(".", background=bg_dark, foreground=fg_main, fieldbackground=bg_card, font=(ui_font, 10))
    style.configure("TFrame", background=bg_dark)
    style.configure("Card.TFrame", background=bg_card)
    style.configure("SubCard.TFrame", background="#101014")
    style.configure("Sidebar.TFrame", background=bg_sidebar)
    style.configure("CatHdr.TFrame", background="#121216")
    style.configure("TLabel", background=bg_dark, foreground=fg_main, font=(ui_font, 10))
    style.configure("Card.TLabel", background=bg_card, foreground=fg_main, font=(ui_font, 10))
    style.configure("SubCard.TLabel", background="#101014", foreground="#fca5a5", font=(ui_font, 9, "bold"))
    style.configure("CatTitle.TLabel", background="#121216", foreground="#ffffff", font=(ui_font, 13, "bold"))
    style.configure("CatSub.TLabel", background="#121216", foreground=fg_muted, font=(ui_font, 9))
    style.configure("Header.TLabel", background=bg_card, foreground="#ffffff", font=(ui_font, 12, "bold"))
    style.configure("Muted.TLabel", background=bg_card, foreground=fg_muted, font=(ui_font, 9))

    style.configure(
        "TButton",
        background="#b91c1c",
        foreground="#ffffff",
        bordercolor="#991b1b",
        lightcolor="#b91c1c",
        darkcolor="#7f1d1d",
        focuscolor="#dc2626",
        borderwidth=1,
        relief="flat",
        shiftrelief=1,
        padding=(10, 5),
        font=(ui_font, 9, "bold"),
    )
    style.map(
        "TButton",
        background=[("disabled", "#27272a"), ("pressed", "#991b1b"), ("active", "#dc2626")],
        lightcolor=[("disabled", "#27272a"), ("pressed", "#7f1d1d"), ("active", "#dc2626")],
        darkcolor=[("disabled", "#27272a"), ("pressed", "#7f1d1d"), ("active", "#991b1b")],
        bordercolor=[("disabled", "#33333a"), ("pressed", "#fca5a5"), ("active", "#dc2626"), ("focus", "#ef4444")],
        foreground=[("disabled", "#71717a"), ("pressed", "#ffffff"), ("active", "#ffffff")],
        relief=[("pressed", "sunken"), ("!pressed", "flat")],
    )
    style.configure(
        "Secondary.TButton",
        background="#1c1c22",
        foreground="#e4e4e7",
        bordercolor="#33333a",
        lightcolor="#1c1c22",
        darkcolor="#1c1c22",
        focuscolor="#dc2626",
        borderwidth=1,
        relief="flat",
        shiftrelief=1,
        padding=(10, 5),
        font=(ui_font, 9, "bold"),
    )
    style.map(
        "Secondary.TButton",
        background=[("disabled", "#141418"), ("pressed", "#991b1b"), ("active", "#2a1215")],
        lightcolor=[("disabled", "#141418"), ("pressed", "#7f1d1d"), ("active", "#2a1215")],
        darkcolor=[("disabled", "#141418"), ("pressed", "#7f1d1d"), ("active", "#2a1215")],
        bordercolor=[("disabled", "#27272a"), ("pressed", "#ef4444"), ("active", "#dc2626"), ("focus", "#dc2626")],
        foreground=[("disabled", "#52525b"), ("pressed", "#ffffff"), ("active", "#ffffff")],
        relief=[("pressed", "sunken"), ("!pressed", "flat")],
    )

    style.configure(
        "Vertical.TScrollbar",
        background="#7f1d1d",
        troughcolor="#121215",
        bordercolor="#121215",
        lightcolor="#7f1d1d",
        darkcolor="#7f1d1d",
        arrowcolor="#dc2626",
        borderwidth=0,
        relief="flat",
        troughrelief="flat",
        gripcount=0,
        width=10,
    )
    style.map(
        "Vertical.TScrollbar",
        background=[("disabled", "#1c1c22"), ("pressed", "#b91c1c"), ("active", "#dc2626")],
        lightcolor=[("disabled", "#1c1c22"), ("pressed", "#991b1b"), ("active", "#dc2626")],
        darkcolor=[("disabled", "#1c1c22"), ("pressed", "#991b1b"), ("active", "#dc2626")],
        arrowcolor=[("disabled", "#52525b"), ("pressed", "#ffffff"), ("active", "#fca5a5")],
    )

    for scale_style, t_bg in (("TScale", bg_card), ("Vol.Horizontal.TScale", "#2a1215")):
        style.configure(
            scale_style,
            background="#dc2626",
            troughcolor="#1a1215" if scale_style == "TScale" else "#2a1215",
            bordercolor="#33333a" if scale_style == "TScale" else "#991b1b",
            lightcolor="#dc2626",
            darkcolor="#991b1b",
            borderwidth=0,
            troughrelief="flat",
            sliderrelief="flat",
            sliderthickness=12,
        )
        style.map(
            scale_style,
            background=[("disabled", "#27272a"), ("pressed", "#b91c1c"), ("active", "#ef4444")],
            lightcolor=[("disabled", "#27272a"), ("pressed", "#b91c1c"), ("active", "#ef4444")],
            darkcolor=[("disabled", "#27272a"), ("pressed", "#991b1b"), ("active", "#dc2626")],
        )
        _ = t_bg

    for chk_style, chk_bg in (("TCheckbutton", bg_card), ("Sub.TCheckbutton", "#101014"), ("TRadiobutton", bg_card)):
        style.configure(
            chk_style,
            background=chk_bg,
            foreground=fg_main,
            indicatorcolor="#1c1c21",
            indicatorbackground="#1c1c21",
            indicatorforeground="#ffffff",
            bordercolor="#33333a",
            lightcolor="#1c1c21",
            darkcolor="#1c1c21",
            focuscolor="#dc2626",
        )
        style.map(
            chk_style,
            indicatorcolor=[("disabled", "#141418"), ("selected", "#dc2626"), ("pressed", "#991b1b"), ("active", "#2a1215")],
            indicatorbackground=[("disabled", "#141418"), ("selected", "#dc2626"), ("pressed", "#991b1b"), ("active", "#2a1215")],
            background=[("pressed", "#2a1215"), ("active", "#2a1215")],
            foreground=[("disabled", "#52525b"), ("selected", "#ffffff")],
        )

    for inp_style in ("TEntry", "TSpinbox", "TCombobox"):
        style.configure(
            inp_style,
            fieldbackground=bg_input,
            background="#27272e",
            foreground=fg_main,
            bordercolor="#33333a",
            lightcolor=bg_card,
            darkcolor=bg_card,
            insertcolor="#dc2626",
            arrowcolor="#f87171",
            selectbackground="#b91c1c",
            selectforeground="#ffffff",
            borderwidth=1,
            relief="flat",
        )
        style.map(
            inp_style,
            bordercolor=[("disabled", "#27272a"), ("focus", "#dc2626"), ("pressed", "#dc2626"), ("active", "#991b1b")],
            background=[("disabled", "#141418"), ("pressed", "#991b1b"), ("active", "#3a1b20")],
            lightcolor=[("disabled", "#141418"), ("pressed", "#7f1d1d"), ("active", bg_card)],
            darkcolor=[("disabled", "#141418"), ("pressed", "#7f1d1d"), ("active", bg_card)],
            fieldbackground=[("disabled", "#141418"), ("readonly", bg_input)],
            foreground=[("disabled", "#71717a")],
            arrowcolor=[("disabled", "#52525b"), ("pressed", "#ffffff"), ("active", "#fca5a5")],
        )

    style.configure("TSeparator", background="#33333a")
    style.configure(
        "Horizontal.TProgressbar",
        troughcolor="#121215",
        background="#dc2626",
        bordercolor="#33333a",
        lightcolor="#dc2626",
        darkcolor="#991b1b",
        borderwidth=0,
    )
    return active_theme


def _run_tkinter_gui(
    app: Any,
    dry_run: bool = False,
    preflight_issue: Optional[str] = None,
) -> None:
    """
    Launches the dark-grey standard-library `tkinter` interface with:
      - PNG icon loading (`tk.PhotoImage` + `root.iconphoto`) from `assets/`
        including `cassette_icon.png` as the active processing indicator.
      - Conditional Diagnostics & Recovery panel (`Run As-Is`, `Resolve Missing
        Requirements`, `Quit`) and Developer Mode simulation toggles.
    """
    _ensure_dsp_loaded()
    import tkinter as tk
    from tkinter import messagebox, ttk

    BG_DARK = "#0d0d0d"
    BG_SIDEBAR = "#101013"
    BG_CARD = "#141418"
    BG_INPUT = "#0b0b0d"
    FG_MAIN = "#f5f5f7"
    FG_MUTED = "#9ca3af"
    ACCENT = "#991b1b"
    ACCENT_HOVER = "#b91c1c"
    ACCENT_GLOW = "#f87171"

    root = tk.Tk()
    root.title("Reely — Analog Tape Data, NBSC+ Video & SID Suite")
    init_w, init_h = 1160, 760
    try:
        scr_w = int(root.winfo_screenwidth() or 0)
        scr_h = int(root.winfo_screenheight() or 0)
        if scr_w > 200 and scr_h > 200:
            init_w = min(init_w, max(860, scr_w - 60))
            init_h = min(init_h, max(620, scr_h - 80))
    except Exception:
        pass
    root.geometry(f"{init_w}x{init_h}")
    root.minsize(820, 560)
    root.configure(bg=BG_DARK)

    root._icon_cache = {}

    def load_tk_icon(icon_key: str, target_px: int = 18) -> Optional[Any]:
        cfg_now = SettingsManager.load()
        if cfg_now.get("dev_mode", False) and cfg_now.get("sim_missing_assets", False):
            return None
        cache_key = (icon_key, target_px)
        if cache_key in root._icon_cache:
            return root._icon_cache[cache_key]
        png_path = get_asset_icon_path(icon_key, root_dir=app.root_dir, prefer_svg=False)
        if not png_path or not png_path.lower().endswith(".png"):
            return None
        try:
            try:
                from PIL import Image  # type: ignore

                try:
                    from PIL import ImageTk  # type: ignore
                except ImportError:
                    ImageTk = None  # type: ignore[assignment]

                pil_im = Image.open(png_path).convert("RGBA")
                rw, rh = pil_im.size
                scale = float(max(1, int(target_px))) / float(max(1, rw, rh))
                nw = max(1, int(round(rw * scale)))
                nh = max(1, int(round(rh * scale)))
                resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
                pil_im = pil_im.resize((nw, nh), resample)
                pil_im, _ = _tint_dark_icon_pil(pil_im)
                if ImageTk is not None:
                    scaled = ImageTk.PhotoImage(pil_im)
                else:
                    buf = io.BytesIO()
                    pil_im.save(buf, format="PNG")
                    scaled = tk.PhotoImage(data=base64.b64encode(buf.getvalue()).decode("ascii"), format="png")
                root._icon_cache[cache_key] = scaled
                return scaled
            except Exception:
                pass
            raw_img = tk.PhotoImage(file=png_path)
            root._icon_cache[(icon_key, "raw")] = raw_img
            w = max(1, raw_img.width())
            factor = max(1, round(w / target_px))
            scaled = raw_img.subsample(factor, factor) if factor > 1 else raw_img
            root._icon_cache[cache_key] = scaled
            return scaled
        except Exception:
            return None

    icon_path = find_icon_png(app.root_dir)
    if icon_path:
        try:
            title_icon = tk.PhotoImage(file=icon_path)
            root._icon_img = title_icon
            root.iconphoto(True, title_icon)
        except Exception:
            root._icon_img = None
    else:
        root._icon_img = None

    style = ttk.Style(root)
    _configure_tk_dark_theme(
        root,
        style,
        bg_dark=BG_DARK,
        bg_sidebar=BG_SIDEBAR,
        bg_card=BG_CARD,
        bg_input=BG_INPUT,
        fg_main=FG_MAIN,
        fg_muted=FG_MUTED,
        ui_font=TK_UI_FONT,
    )

    _tk_alive = {"ok": True}
    ui_queue: "queue.Queue[Callable[[], None]]" = queue.Queue()

    def poll_ui_queue() -> None:
        if not _tk_alive["ok"]:
            return
        processed = 0
        try:
            while processed < 64 and not ui_queue.empty():
                if not _tk_alive["ok"]:
                    return
                try:
                    fn = ui_queue.get_nowait()
                    if _tk_alive["ok"] and root.winfo_exists():
                        fn()
                except queue.Empty:
                    break
                except Exception:
                    pass
                processed += 1
        finally:
            try:
                if _tk_alive["ok"] and root.winfo_exists():
                    root.after(40, poll_ui_queue)
            except Exception:
                pass

    main_row = ttk.Frame(root)
    main_row.pack(fill="both", expand=True)

    sidebar = ttk.Frame(main_row, style="Sidebar.TFrame", width=235)
    sidebar.pack(side="left", fill="y")
    sidebar.pack_propagate(False)

    # Procedural Red Aurora Background Container (bleeds leftward from right boundary)
    center_outer = tk.Frame(main_row, bg=BG_DARK)
    center_outer.pack(side="left", fill="both", expand=True)

    aurora_canvas = tk.Canvas(center_outer, bg=BG_DARK, highlightthickness=0, bd=0)
    aurora_canvas.place(relx=0.0, rely=0.0, relwidth=1.0, relheight=1.0)

    def _render_tk_aurora(event: Optional[Any] = None) -> None:
        w = max(1, int(event.width) if event is not None else aurora_canvas.winfo_width())
        h = max(1, int(event.height) if event is not None else aurora_canvas.winfo_height())
        aurora_canvas.delete("aurora_strip")
        if w < 16 or h < 16:
            return
        start_x = int(w * 0.50)
        step = max(4, (w - start_x) // 48)
        for x in range(start_x, w, step):
            norm_x = min(1.0, (x + step * 0.5) / float(w))
            col = compute_aurora_strip_hex(norm_x)
            aurora_canvas.create_rectangle(x, 0, min(w, x + step + 1), h, fill=col, outline="", tags="aurora_strip")
        aurora_canvas.lower("aurora_strip")
        try:
            tk.Misc.lower(aurora_canvas)
            center_area.lift()
        except Exception:
            pass

    center_outer.bind("<Configure>", _render_tk_aurora)

    center_area = tk.Frame(center_outer, bg=BG_DARK)
    center_area.pack(fill="both", expand=True, padx=14, pady=12)
    try:
        tk.Misc.lower(aurora_canvas)
        center_area.lift()
    except Exception:
        pass

    pipeline_drawer = ttk.Frame(main_row, style="Card.TFrame", width=330, padding=8)
    pipeline_visible = {"shown": False}

    def set_pipeline_visibility(show: bool) -> None:
        if show and not pipeline_visible["shown"]:
            pipeline_drawer.pack(side="right", fill="y")
            pipeline_visible["shown"] = True
        elif not show and pipeline_visible["shown"]:
            pipeline_drawer.pack_forget()
            pipeline_visible["shown"] = False

    ttk.Label(pipeline_drawer, text="SIDE TERMINAL PIPELINE", style="Card.TLabel", font=(TK_UI_FONT, 9, "bold")).pack(anchor="w", pady=(0, 4))
    log_wrap = tk.Frame(pipeline_drawer, bg=BG_INPUT)
    log_wrap.pack(fill="both", expand=True)
    log_text = tk.Text(
        log_wrap, width=38, wrap="word", bg=BG_INPUT, fg="#e4e4e7",
        insertbackground=FG_MAIN, relief="flat", font=(TK_MONO_FONT, 9)
    )
    log_vbar = ttk.Scrollbar(log_wrap, orient="vertical", command=log_text.yview)
    log_text.configure(yscrollcommand=log_vbar.set)
    log_vbar.pack(side="right", fill="y")
    log_text.pack(side="left", fill="both", expand=True)

    # Bottom Status Bar with Cassette Activity Indicator & Persistent DCD Snackbar above it
    status_frame = tk.Frame(root, bg="#0b0b0d")
    status_frame.pack(side="bottom", fill="x")

    tk_dcd_snackbar = tk.Frame(
        root,
        bg="#1d0b10",
        highlightbackground="#b91c1c",
        highlightthickness=1,
        cursor="hand2",
    )
    tk_dcd_snack_badge = tk.Label(
        tk_dcd_snackbar,
        text=" DCD ARMED ",
        bg="#b91c1c",
        fg="#ffffff",
        font=(TK_UI_FONT, 8, "bold"),
        padx=6,
        pady=3,
        cursor="hand2",
    )
    tk_dcd_snack_badge.pack(side="left", padx=(8, 8), pady=4)
    tk_dcd_snackbar_var = tk.StringVar(value="DCD Armed: Listening for pilot tone...")
    tk_dcd_snack_lbl = tk.Label(
        tk_dcd_snackbar,
        textvariable=tk_dcd_snackbar_var,
        bg="#1d0b10",
        fg="#fecaca",
        font=(TK_UI_FONT, 9, "bold"),
        anchor="w",
        cursor="hand2",
    )
    tk_dcd_snack_lbl.pack(side="left", fill="x", expand=True, pady=4)
    tk_dcd_snack_hint = tk.Label(
        tk_dcd_snackbar,
        text="Open Tape Transport > Record ->",
        bg="#1d0b10",
        fg="#ea580c",
        font=(TK_UI_FONT, 8, "bold"),
        padx=10,
        pady=4,
        cursor="hand2",
    )
    tk_dcd_snack_hint.pack(side="right")

    cassette_ico = load_tk_icon("cassette", target_px=18)
    _act_icon_kw: Dict[str, Any] = {"image": cassette_ico, "compound": "left"} if cassette_ico is not None else {}
    activity_lbl = tk.Label(
        status_frame, text="", bg="#240d11", fg="#fca5a5", padx=8, pady=4, font=(TK_UI_FONT, 9, "bold"), **_act_icon_kw
    )
    activity_lbl._icon_ref = cassette_ico
    tk_dcd_badge = tk.Label(
        status_frame, text="DCD: OFF", bg="#141418", fg=FG_MUTED, padx=8, pady=4, font=(TK_UI_FONT, 8, "bold")
    )
    tk_dcd_badge.pack(side="right", padx=(0, 4))
    status_var = tk.StringVar(value="Ready.")
    status_bar = tk.Label(status_frame, textvariable=status_var, bg="#0b0b0d", fg=FG_MUTED, anchor="w", padx=10, pady=4, font=(TK_UI_FONT, 9))
    status_bar.pack(side="left", fill="x", expand=True)

    def _make_tk_ribbon(parent: Any, pad_top: int = 6) -> Any:
        tk.Frame(parent, bg="#2c161b", height=1).pack(fill="x", pady=(pad_top, 4))
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 2))
        return row

    def set_busy_indicator(is_busy: bool, label_text: str) -> None:
        def _do() -> None:
            if is_busy:
                activity_lbl.configure(text=f"  [ACTIVE: {label_text}]")
                activity_lbl.pack(side="right", padx=8)
            else:
                activity_lbl.pack_forget()
        ui_queue.put(_do)

    prompt_card = ttk.Frame(center_area, style="Card.TFrame", padding=10)
    prompt_lbl = ttk.Label(prompt_card, text="", style="Card.TLabel", wraplength=540, font=(TK_UI_FONT, 10, "bold"))
    prompt_lbl.pack(anchor="w", pady=(0, 6))
    prompt_controls = ttk.Frame(prompt_card, style="Card.TFrame")
    prompt_controls.pack(fill="x")

    prompt_reply_q: "queue.Queue[str]" = queue.Queue()

    def ask_prompt(question: str, default: str) -> str:
        def _show() -> None:
            for child in prompt_controls.winfo_children():
                child.destroy()
            prompt_lbl.configure(text=question)
            mode, btn_specs = classify_prompt(question)
            if mode == "buttons":
                for b_text, b_val in btn_specs:
                    ttk.Button(
                        prompt_controls, text=b_text, command=lambda v=b_val: prompt_reply_q.put(v)
                    ).pack(side="left", padx=4)
            else:
                ent = ttk.Entry(prompt_controls, width=34)
                ent.insert(0, default)
                ent.pack(side="left", padx=4)
                ttk.Button(
                    prompt_controls, text="Submit", command=lambda: prompt_reply_q.put(ent.get().strip() or default)
                ).pack(side="left", padx=4)
            prompt_card.pack(fill="x", pady=(0, 8), before=pages_scroll_wrap)

        ui_queue.put(_show)
        ans = prompt_reply_q.get()
        ui_queue.put(lambda: prompt_card.pack_forget())
        return ans

    def append_log(msg: str) -> None:
        def _do() -> None:
            log_text.insert("end", msg)
            log_text.see("end")
        ui_queue.put(_do)

    def set_status(msg: str) -> None:
        ui_queue.put(lambda: status_var.set(msg))

    # Top Spotify/Apple-Music Category Context Header + Global Calibration Badge + Quick Sub-Tool Pills
    cat_header_card = tk.Frame(center_area, bg="#121216", highlightbackground="#33333a", highlightthickness=1)
    cat_header_card.pack(fill="x", pady=(0, 8))
    cat_header_canvas = tk.Canvas(cat_header_card, bg="#121216", highlightthickness=0, bd=0, height=58)
    cat_header_canvas.pack(fill="both", expand=True)
    cat_hdr_title_var = tk.StringVar(value="Dashboard")
    cat_hdr_sub_var = tk.StringVar(value="")
    cat_hdr_title_item = cat_header_canvas.create_text(
        14, 14, anchor="nw", text=cat_hdr_title_var.get(),
        fill="#ffffff", font=(TK_UI_FONT, 13, "bold"),
    )
    cat_hdr_sub_item = cat_header_canvas.create_text(
        14, 38, anchor="nw", text=cat_hdr_sub_var.get(),
        fill=FG_MUTED, font=(TK_UI_FONT, 9),
    )
    cat_hdr_title_var.trace_add(
        "write",
        lambda *_: cat_header_canvas.itemconfigure(cat_hdr_title_item, text=cat_hdr_title_var.get()),
    )
    cat_hdr_sub_var.trace_add(
        "write",
        lambda *_: cat_header_canvas.itemconfigure(cat_hdr_sub_item, text=cat_hdr_sub_var.get()),
    )
    cat_right_controls = tk.Frame(cat_header_canvas, bg="#121216")
    tk_live_holder: Dict[str, Any] = {"ui": None}
    _tk_vol_cfg = SettingsManager.load()
    _tk_init_vol = max(0, min(100, int(_tk_vol_cfg.get("live_nbsc_volume", 80))))
    _tk_init_muted = bool(_tk_vol_cfg.get("live_nbsc_muted", False))
    _tk_vol_state: Dict[str, Any] = {"vol": _tk_init_vol, "muted": _tk_init_muted, "ready": False}

    tk_vol_frame = tk.Frame(cat_right_controls, bg="#2a1215", highlightbackground="#991b1b", highlightthickness=1, padx=6, pady=2)
    tk_vol_frame.pack(side="right", padx=(8, 4))
    tk_vol_pct_var = tk.StringVar(value=("MUTE" if _tk_init_muted else f"{_tk_init_vol}%"))

    def _sync_tk_vol_ui() -> None:
        m = bool(_tk_vol_state["muted"])
        v = int(_tk_vol_state["vol"])
        tk_vol_pct_var.set("MUTE" if m else f"{v}%")
        tk_vol_mute_btn.configure(
            text="MUTE" if m else "VOL",
            bg="#b91c1c" if m else "#1c1c22",
            fg="#ffffff" if m else "#e4e4e7",
        )

    def _on_tk_mute_click() -> None:
        _tk_vol_state["muted"] = not _tk_vol_state["muted"]
        _sync_tk_vol_ui()
        if tk_live_holder["ui"] is not None:
            tk_live_holder["ui"]["set_muted"](_tk_vol_state["muted"])
        else:
            bridge.update_setting("live_nbsc_muted", _tk_vol_state["muted"])
            bridge.set_live_audio_controls(_tk_vol_state["vol"] / 100.0, _tk_vol_state["muted"])

    def _on_tk_vol_change(raw_val: str) -> None:
        if not _tk_vol_state.get("ready"):
            return
        try:
            pct = max(0, min(100, int(round(float(raw_val)))))
        except Exception:
            return
        _tk_vol_state["vol"] = pct
        _sync_tk_vol_ui()
        if tk_live_holder["ui"] is not None:
            tk_live_holder["ui"]["set_volume_pct"](pct)
        else:
            bridge.update_setting("live_nbsc_volume", pct)
            bridge.set_live_audio_controls(pct / 100.0, _tk_vol_state["muted"])

    tk_vol_mute_btn = tk.Button(
        tk_vol_frame,
        text="MUTE" if _tk_init_muted else "VOL",
        bg="#b91c1c" if _tk_init_muted else "#1c1c22",
        fg="#ffffff" if _tk_init_muted else "#e4e4e7",
        activebackground="#dc2626",
        activeforeground="#ffffff",
        relief="flat",
        bd=0,
        highlightthickness=0,
        padx=6,
        pady=0,
        font=(TK_UI_FONT, 8, "bold"),
        command=_on_tk_mute_click,
    )
    tk_vol_mute_btn.pack(side="left", padx=(0, 6))
    tk_vol_scale = ttk.Scale(
        tk_vol_frame,
        from_=0,
        to=100,
        orient="horizontal",
        length=90,
        style="Vol.Horizontal.TScale",
        command=_on_tk_vol_change,
    )
    tk_vol_scale.set(_tk_init_vol)
    tk_vol_scale.pack(side="left")
    _tk_vol_state["ready"] = True
    tk.Label(
        tk_vol_frame,
        textvariable=tk_vol_pct_var,
        bg="#2a1215",
        fg="#f4f4f6",
        font=(TK_UI_FONT, 8, "bold"),
        width=5,
        anchor="e",
    ).pack(side="left", padx=(4, 0))

    tk_cal_badge_btn = tk.Button(
        cat_right_controls,
        text="CAL: STALE - Recalibrate Recommended",
        bg="#2a1215",
        fg="#fca5a5",
        activebackground="#b91c1c",
        activeforeground="#ffffff",
        relief="flat",
        bd=0,
        highlightthickness=1,
        highlightbackground="#991b1b",
        highlightcolor="#dc2626",
        padx=10,
        pady=2,
        font=(TK_UI_FONT, 8, "bold"),
        command=lambda: show_page("calibration"),
    )
    tk_cal_badge_btn.pack(side="right", padx=(6, 0))
    _tk_eject_state: Dict[str, Any] = {"debouncing": False, "timer_done": False, "work_done": False}
    tk_eject_var = tk.StringVar(value="Eject CD")

    def _maybe_restore_tk_eject() -> None:
        if _tk_eject_state.get("timer_done") and _tk_eject_state.get("work_done"):
            _tk_eject_state["debouncing"] = False
            tk_eject_var.set("Eject CD")
            tk_eject_btn.configure(state="normal")

    def _on_tk_header_eject() -> None:
        if _tk_eject_state.get("debouncing"):
            return
        _tk_eject_state["debouncing"] = True
        _tk_eject_state["timer_done"] = False
        _tk_eject_state["work_done"] = False
        tk_eject_var.set("Ejecting...")
        tk_eject_btn.configure(state="disabled")

        def _bg() -> None:
            try:
                res = bridge.eject_optical_drive()
                msg = str(res.get("message", "Eject requested."))
            except Exception as exc:
                msg = f"Eject error: {exc}"
                _dispatch_tk(lambda m=msg: append_log(f"\n[OPTICAL EJECT ERROR] {m}\n"))

            def _finish() -> None:
                set_status(msg)
                _tk_eject_state["work_done"] = True
                _maybe_restore_tk_eject()

            _dispatch_tk(_finish)

        threading.Thread(target=_bg, daemon=True).start()

        def _restore() -> None:
            _tk_eject_state["timer_done"] = True
            _maybe_restore_tk_eject()

        root.after(1500, _restore)

    tk_eject_btn = tk.Button(
        cat_right_controls,
        textvariable=tk_eject_var,
        bg="#3b0d14",
        fg="#fecaca",
        activebackground="#b91c1c",
        activeforeground="#ffffff",
        relief="flat",
        bd=0,
        highlightthickness=1,
        highlightbackground="#991b1b",
        highlightcolor="#dc2626",
        padx=10,
        pady=2,
        font=(TK_UI_FONT, 8, "bold"),
        command=_on_tk_header_eject,
    )
    _apply_tk_optical_header_visibility(
        tk_eject_btn, bool(_tk_vol_cfg.get("cd_optical_mode", False))
    )
    cat_right_win_id = cat_header_canvas.create_window(760, 24, window=cat_right_controls, anchor="e")
    cat_pills_row = tk.Frame(cat_header_canvas, bg="#121216")
    cat_pills_win_id = cat_header_canvas.create_window(14, 60, window=cat_pills_row, anchor="nw")

    def _render_tk_header(event: Optional[Any] = None) -> None:
        w = max(120, int(event.width) if event is not None else int(cat_header_canvas.winfo_width() or 780))
        h = max(48, int(event.height) if event is not None else int(cat_header_canvas.winfo_height() or 58))
        deco = render_tk_header_decor(cat_header_canvas, w, h, bg_hex="#121216")
        right_pad = max(12, int(math.ceil(deco.get("corner_width", 0.0))) + 10) if deco.get("is_windows") else 12
        cat_header_canvas.coords(cat_right_win_id, max(180, w - right_pad), 24)
        cat_header_canvas.itemconfigure(cat_hdr_sub_item, width=max(180, w - 360))
        try:
            cat_right_controls.lift()
            cat_pills_row.lift()
        except Exception:
            pass

    def _set_tk_pills_visible(show_pills: bool) -> None:
        cat_header_canvas.itemconfigure(cat_pills_win_id, state="normal" if show_pills else "hidden")
        cat_header_canvas.configure(height=92 if show_pills else 58)
        _render_tk_header()

    cat_header_canvas.bind("<Configure>", _render_tk_header)

    pages_scroll_wrap = ttk.Frame(center_area)
    pages_scroll_wrap.pack(fill="both", expand=True)
    pages_canvas = tk.Canvas(
        pages_scroll_wrap,
        bg=BG_CARD,
        highlightthickness=0,
        bd=0,
        yscrollincrement=24,
    )
    pages_vbar = ttk.Scrollbar(pages_scroll_wrap, orient="vertical", command=pages_canvas.yview)
    pages_canvas.configure(yscrollcommand=pages_vbar.set)
    pages_canvas.pack(side="left", fill="both", expand=True)
    pages_vbar.pack(side="right", fill="y", before=pages_canvas)

    pages_container = tk.Frame(pages_canvas, bg=BG_CARD)
    _pages_win_id = pages_canvas.create_window((0, 0), window=pages_container, anchor="nw")
    _sync_pages_scrolllayout = _bind_tk_scrollable_canvas(
        pages_canvas,
        pages_container,
        _pages_win_id,
        fill_viewport_height=True,
        vbar=pages_vbar,
    )

    pages: Dict[str, ttk.Frame] = {}
    for key in (
        "dashboard",
        "text_storage",
        "sandbox",
        "music_trans",
        "convert",
        "crush",
        "video_encode",
        "nbsc_live",
        "export_file",
        "play",
        "record",
        "optical_disc",
        "decode",
        "hardware",
        "calibration",
        "info",
        "packets",
        "diagnostics",
        "games",
        "recovery",
        "settings",
    ):
        pages[key] = ttk.Frame(pages_container, style="Card.TFrame", padding=14)

    tk_cat_buttons: Dict[str, Any] = {}
    tk_cat_containers: Dict[str, Any] = {}
    tk_cat_expanded: Dict[str, bool] = {}
    tk_cat_last_page: Dict[str, str] = {}
    tk_nav_buttons: Dict[str, Any] = {}
    tk_dash_holder: Dict[str, Any] = {"ui": None}
    bridge_holder: Dict[str, Any] = {"bridge": None}
    active_tk_page = {"name": "dashboard", "cat": ""}

    def _rebuild_tk_cat_pills(cat_key: str, active_page: str) -> None:
        for ch in cat_pills_row.winfo_children():
            ch.destroy()
        cat_spec = next((c for c in SIDEBAR_CATEGORIES if c["key"] == cat_key), None)
        if not cat_spec:
            return
        cat_hdr_title_var.set(cat_spec["label"])
        cat_hdr_sub_var.set(cat_spec["subtitle"])
        br_cur = bridge_holder.get("bridge")
        cd_opt_active = bool(br_cur.settings.get("cd_optical_mode", False)) if br_cur is not None else False
        pills: List[Tuple[str, str]] = [
            (lbl, k)
            for lbl, k, _desc in cat_spec["items"]
            if not (k == "optical_disc" and not cd_opt_active)
        ]
        pills.extend(list(cat_spec.get("extra_pills", ())))
        for p_lbl, p_key in pills:
            is_cur = p_key == active_page
            p_btn = tk.Button(
                cat_pills_row,
                text=p_lbl,
                bg="#dc2626" if is_cur else "#1c1c22",
                fg="#ffffff" if is_cur else FG_MUTED,
                activebackground="#b91c1c",
                activeforeground="#ffffff",
                relief="flat",
                bd=0,
                highlightthickness=0,
                padx=10,
                pady=3,
                font=(TK_UI_FONT, 8, "bold" if is_cur else "normal"),
                command=lambda k=p_key: show_page(k),
            )
            p_btn.pack(side="left", padx=(0, 6))

    # Sidebar Brand Header (clickable -> Dashboard)
    hdr_box = tk.Frame(sidebar, bg=BG_SIDEBAR, cursor="hand2")
    hdr_box.pack(fill="x", padx=10, pady=(12, 4))
    brand_ico = load_tk_icon("reely_logo", target_px=28) or load_tk_icon("system", target_px=22)
    brand_sub_lbl = tk.Label(
        sidebar,
        text="ANALOG TAPE SUITE",
        bg=BG_SIDEBAR,
        fg="#991b1b",
        anchor="w",
        padx=10,
        font=(TK_UI_FONT, 8, "bold"),
        cursor="hand2",
    )
    brand_logo_lbl: Any = None
    if brand_ico is not None:
        brand_logo_lbl = tk.Label(hdr_box, image=brand_ico, bg=BG_SIDEBAR, cursor="hand2")
        brand_logo_lbl._icon_ref = brand_ico
        brand_logo_lbl.pack(side="left", padx=(0, 6))
    brand_title_lbl = tk.Label(
        hdr_box,
        text="REELY",
        bg=BG_SIDEBAR,
        fg="#ffffff",
        font=(TK_UI_FONT, 11, "bold"),
        cursor="hand2",
    )
    brand_title_lbl.pack(side="left")
    brand_sub_lbl.pack(fill="x", pady=(2, 6))
    for _bw in (hdr_box, brand_title_lbl, brand_sub_lbl, brand_logo_lbl):
        if _bw is not None:
            _bw.bind("<Button-1>", lambda _e: show_page("dashboard"))

    # Scrollable Sidebar Navigation Container
    sidebar_canvas = tk.Canvas(sidebar, bg=BG_SIDEBAR, highlightthickness=0, bd=0, yscrollincrement=20)
    sidebar_canvas.pack(fill="both", expand=True)
    sidebar_inner = tk.Frame(sidebar_canvas, bg=BG_SIDEBAR)
    _sb_win_id = sidebar_canvas.create_window((0, 0), window=sidebar_inner, anchor="nw")
    _sync_sidebar_scroll = _bind_tk_scrollable_canvas(
        sidebar_canvas,
        sidebar_inner,
        _sb_win_id,
        fill_viewport_height=False,
    )

    def _sync_tk_sidebar_expansion(active_cat: str) -> None:
        for c_spec in SIDEBAR_CATEGORIES:
            ck = c_spec["key"]
            is_open = bool(tk_cat_expanded.get(ck, False))
            frame_w = tk_cat_containers.get(ck)
            btn_w = tk_cat_buttons.get(ck)
            caret = "v" if is_open else ">"
            if btn_w is not None:
                btn_w.configure(
                    text=f" {caret}  {c_spec['label']}",
                    bg="#2a1215" if ck == active_cat else "#131317",
                    fg="#ffffff" if ck == active_cat else "#d4d4d8",
                )
            if frame_w is not None:
                if is_open:
                    frame_w.pack(fill="x", padx=(16, 6), pady=(1, 4), after=btn_w)
                else:
                    frame_w.pack_forget()
        _sync_sidebar_scroll()

    def show_page(name: str, persist_last: bool = True) -> None:
        reg_now = getattr(app, "packet_registry", None)
        if name != "dashboard" and name != "packets" and reg_now is not None and reg_now.is_view_locked(name):
            set_status(f"Workspace '{name}' is locked by disabled packet '{reg_now.packet_for_view(name)}'.")
            return

        prev_page = active_tk_page.get("name", "")
        if prev_page == "optical_disc" and name != "optical_disc":
            opt_ui = tk_optical_disc_holder.get("ui")
            if opt_ui is not None and "on_leave_page" in opt_ui:
                opt_ui["on_leave_page"]()

        if name == "dashboard":
            active_tk_page["name"] = "dashboard"
            active_tk_page["cat"] = ""
            for ck in list(tk_cat_expanded.keys()):
                tk_cat_expanded[ck] = False
            _sync_tk_sidebar_expansion("")
            hdr_box.configure(bg="#2a1215")
            brand_title_lbl.configure(bg="#2a1215")
            if brand_logo_lbl is not None:
                brand_logo_lbl.configure(bg="#2a1215")
            cat_hdr_title_var.set("Dashboard")
            cat_hdr_sub_var.set("Quick-launch tape-spool hub -- pick a workspace or calibrate your deck.")
            _set_tk_pills_visible(False)
            for f in pages.values():
                f.pack_forget()
            pages["dashboard"].pack(fill="both", expand=True)
            for k, btn_w in tk_nav_buttons.items():
                if k != "recovery":
                    btn_w.configure(bg="#18181d" if k == "settings" else "#141418", fg="#f5f5f7" if k == "settings" else FG_MAIN)
            try:
                pages_container.update_idletasks()
            except Exception:
                pass
            _sync_pages_scrolllayout()
            try:
                root.after_idle(lambda: _sync_pages_scrolllayout() if _tk_alive.get("ok") else None)
                pages_canvas.yview_moveto(0.0)
            except Exception:
                pass
            return

        hdr_box.configure(bg=BG_SIDEBAR)
        brand_title_lbl.configure(bg=BG_SIDEBAR)
        if brand_logo_lbl is not None:
            brand_logo_lbl.configure(bg=BG_SIDEBAR)
        _set_tk_pills_visible(True)

        active_tk_page["name"] = name
        cat_key = PAGE_TO_CATEGORY.get(name, "cat_data")
        active_tk_page["cat"] = cat_key
        tk_cat_last_page[cat_key] = name
        for ck in list(tk_cat_expanded.keys()):
            tk_cat_expanded[ck] = (ck == cat_key)
        _sync_tk_sidebar_expansion(cat_key)
        _rebuild_tk_cat_pills(cat_key, name)
        for f in pages.values():
            f.pack_forget()
        if name in pages:
            pages[name].pack(fill="both", expand=True)
        if name == "optical_disc":
            opt_ui = tk_optical_disc_holder.get("ui")
            if opt_ui is not None:
                if "refresh_sources" in opt_ui:
                    opt_ui["refresh_sources"]()
                if "sync_hardware" in opt_ui:
                    opt_ui["sync_hardware"]()
        for k, btn_w in tk_nav_buttons.items():
            if k == name:
                btn_w.configure(bg="#b91c1c", fg="#ffffff")
            elif k == "recovery":
                # Keep preflight state colors managed by evaluate_diagnostics
                pass
            else:
                btn_w.configure(bg="#18181d" if k == "settings" else "#141418", fg="#f5f5f7" if k == "settings" else FG_MAIN)
        try:
            pages_container.update_idletasks()
        except Exception:
            pass
        _sync_pages_scrolllayout()
        try:
            root.after_idle(lambda: _sync_pages_scrolllayout() if _tk_alive.get("ok") else None)
            pages_canvas.yview_moveto(0.0)
        except Exception:
            pass
        br = bridge_holder.get("bridge")
        if persist_last and not dry_run and br is not None and name in PAGE_TO_CATEGORY:
            if br.settings.get("last_active_view") != name:
                br.update_setting("last_active_view", name)

    def on_tk_category_click(cat_key: str) -> None:
        # Toggle expand or switch workspace to active tool in clicked category
        currently_open = bool(tk_cat_expanded.get(cat_key, False))
        if currently_open and active_tk_page.get("cat") == cat_key:
            tk_cat_expanded[cat_key] = False
            _sync_tk_sidebar_expansion(cat_key)
            return
        cat_spec = next((c for c in SIDEBAR_CATEGORIES if c["key"] == cat_key), None)
        default_page = cat_spec["items"][0][1] if cat_spec and cat_spec["items"] else "text_storage"
        target_page = tk_cat_last_page.get(cat_key, default_page)
        show_page(target_page)

    def make_tk_section_header(parent: Any, title_text: str, section_key: str) -> None:
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill="x", pady=(0, 6))
        ico = load_tk_icon(SECTION_ICON_KEY.get(section_key, "system"), target_px=22)
        if ico is not None:
            lbl = ttk.Label(row, text="  " + title_text, image=ico, compound="left", style="Header.TLabel")
            lbl._icon_ref = ico
        else:
            lbl = ttk.Label(row, text=title_text, style="Header.TLabel")
        lbl.pack(anchor="w")

    btn_nav_recovery: Any = None
    for cat_spec in SIDEBAR_CATEGORIES:
        ck = cat_spec["key"]
        cat_ico = load_tk_icon(cat_spec["icon"], target_px=15)
        _cat_icon_kw: Dict[str, Any] = {"image": cat_ico, "compound": "left"} if cat_ico is not None else {}
        c_btn = tk.Button(
            sidebar_inner,
            text=f" >  {cat_spec['label']}",
            bg="#131317",
            fg="#e4e4e7",
            activebackground="#991b1b",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            highlightthickness=0,
            anchor="w",
            padx=8,
            pady=6,
            font=(TK_UI_FONT, 9, "bold"),
            command=lambda k=ck: on_tk_category_click(k),
            **_cat_icon_kw,
        )
        c_btn._icon_ref = cat_ico
        c_btn.pack(fill="x", padx=6, pady=(2, 1))
        tk_cat_buttons[ck] = c_btn
        tk_cat_expanded[ck] = False

        sub_frame = tk.Frame(sidebar_inner, bg=BG_SIDEBAR)
        tk_cat_containers[ck] = sub_frame
        for lbl, target, _desc in cat_spec["items"]:
            b_ico = load_tk_icon(SECTION_ICON_KEY.get(target, "system"), target_px=14)
            _sub_icon_kw: Dict[str, Any] = {"image": b_ico, "compound": "left"} if b_ico is not None else {}
            s_btn = tk.Button(
                sub_frame,
                text=("  " + lbl if b_ico is not None else lbl),
                bg="#141418",
                fg=FG_MAIN,
                activebackground="#dc2626",
                activeforeground="#ffffff",
                relief="flat",
                bd=0,
                highlightthickness=0,
                anchor="w",
                padx=8,
                pady=4,
                font=(TK_UI_FONT, 9),
                command=lambda t=target: show_page(t),
                **_sub_icon_kw,
            )
            s_btn._icon_ref = b_ico
            if target == "recovery":
                btn_nav_recovery = s_btn
                s_btn.configure(bg="#121215", fg="#52525b", state="disabled")
            else:
                s_btn.bind("<Enter>", lambda _e, b=s_btn, t=target: b.configure(bg="#dc2626" if active_tk_page["name"] == t else "#2a1215"))
                s_btn.bind("<Leave>", lambda _e, b=s_btn, t=target: b.configure(bg="#b91c1c" if active_tk_page["name"] == t else "#141418"))
            s_btn.pack(fill="x", pady=1)
            tk_nav_buttons[target] = s_btn

    state_files: Dict[str, List[str]] = {
        "to_convert": [],
        "text_files": [],
        "text_wavs": [],
        "modern_audio": [],
        "sid_files": [],
        "videos": [],
        "images": [],
        "retro": [],
        "export": [],
        "rx": [],
    }
    prof_var = tk.StringVar(value="standard")
    voice_var = tk.BooleanVar(value=True)
    out_wav_var = tk.StringVar(value="")
    advanced_frames: List[Any] = []

    # Page 1: Core Priority 1 -- Text & Data Storage (Block-Parsing)
    p_txt = pages["text_storage"]
    make_tk_section_header(p_txt, "Offline Text & Data Storage (Two-Way FSK Block-Parsing)", "text_storage")
    ttk.Label(
        p_txt,
        text="Encode raw text or .txt/.md files into modulated FSK audio blocks (.wav), or decode a .wav back into plain text.",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(0, 4))
    txt_doc_var = tk.StringVar(value="offline_note.txt")
    txt_blk_var = tk.IntVar(value=256)
    txt_meta_row = ttk.Frame(p_txt, style="Card.TFrame")
    txt_meta_row.pack(fill="x", pady=2)
    ttk.Label(txt_meta_row, text="Doc Name:", style="Card.TLabel").pack(side="left")
    ttk.Entry(txt_meta_row, textvariable=txt_doc_var, width=20).pack(side="left", padx=4)
    ttk.Label(txt_meta_row, text="Block Bytes:", style="Card.TLabel").pack(side="left", padx=4)
    ttk.Spinbox(txt_meta_row, from_=64, to=2048, increment=64, textvariable=txt_blk_var, width=6).pack(side="left", padx=4)
    txt_input_box = tk.Text(p_txt, height=6, wrap="word", bg=BG_INPUT, fg=FG_MAIN, insertbackground=FG_MAIN, relief="flat", font=("Monospace", 9))
    txt_input_box.pack(fill="x", pady=3)
    txt_file_list = tk.Listbox(p_txt, height=4, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    txt_file_list.pack(fill="x", pady=2)
    txt_wav_list = tk.Listbox(p_txt, height=4, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    txt_wav_list.pack(fill="x", pady=2)
    txt_console_out = tk.Text(p_txt, height=6, wrap="word", bg=BG_INPUT, fg="#fca5a5", relief="flat", font=("Monospace", 9))
    txt_console_out.pack(fill="both", expand=True, pady=3)

    def set_tk_text_console(val: str) -> None:
        def _do() -> None:
            txt_console_out.delete("1.0", "end")
            txt_console_out.insert("end", val)
        ui_queue.put(_do)

    # Page 2: Core Priority 2 -- The "Mystery Cassette" Inspection Sandbox
    p_sand = pages["sandbox"]
    make_tk_section_header(p_sand, "The 'Mystery Cassette' Inspection Sandbox (Safe Header Parser)", "sandbox")
    ttk.Label(
        p_sand,
        text="Auto-boot and auto-execution are disabled. Load a .wav to inspect its FSK headers first, then manually confirm an action.",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(0, 4))
    sand_wav_list = tk.Listbox(p_sand, height=5, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    sand_wav_list.pack(fill="x", pady=3)
    sand_report_box = tk.Text(p_sand, height=10, wrap="word", bg=BG_INPUT, fg="#ffd580", relief="flat", font=("Monospace", 9))
    sand_report_box.pack(fill="both", expand=True, pady=4)

    def set_tk_sandbox_report(val: str) -> None:
        def _do() -> None:
            sand_report_box.delete("1.0", "end")
            sand_report_box.insert("end", val)
        ui_queue.put(_do)

    # Page 3: Core Priority 3 -- Modern Audio to Retro Music Translator (4-Stage Audio -> Filter -> MIDI -> SID)
    p_mtrans = pages["music_trans"]
    make_tk_section_header(p_mtrans, "Multi-Stage Filtered Audio -> MIDI -> 3-Voice C64 SID Music Translator", "music_trans")
    ttk.Label(
        p_mtrans,
        text="Stages: (1) File Parsing -> (2) Bandwidth Filtering (27-4250 Hz, A0-C8) -> (3) Polyphonic MIDI Extraction -> (4) 3-Voice C64 SID Generation.",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(0, 4))
    mtrans_src_row = ttk.Frame(p_mtrans, style="Card.TFrame")
    mtrans_src_row.pack(fill="x", pady=(2, 1))
    ttk.Label(mtrans_src_row, text="Source Audio / MIDI / SID:", style="Card.TLabel").pack(side="left")
    ttk.Button(
        mtrans_src_row,
        text="Open Music Folder",
        style="Secondary.TButton",
        command=lambda: _tk_open_folder(app.cassette_music_dir, "Formatted/Music/"),
    ).pack(side="right", padx=(4, 0))
    ttk.Button(
        mtrans_src_row,
        text="Refresh Music/",
        style="Secondary.TButton",
        command=lambda: (refresh_lists(), set_status("Refreshed Music Translator lists.")),
    ).pack(side="right", padx=(4, 0))
    ttk.Button(
        mtrans_src_row,
        text="Import Audio / MIDI / SID...",
        style="Secondary.TButton",
        command=lambda: _tk_import_packet(
            "Import Audio, MIDI, or SID File (Music)",
            dest_dir=app.convert_music_dir,
            routed_exts={(".sid",): app.cassette_music_dir},
            filters=[("Audio / MIDI / SID", ["*.wav", "*.mp3", "*.flac", "*.ogg", "*.m4a", "*.mp4", "*.mid", "*.midi", "*.sid"])],
        ),
    ).pack(side="right")
    mtrans_audio_list = tk.Listbox(p_mtrans, height=4, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    mtrans_audio_list.pack(fill="x", pady=2)
    mtrans_sid_list = tk.Listbox(p_mtrans, height=3, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    mtrans_sid_list.pack(fill="x", pady=2)
    mtrans_title_var = tk.StringVar(value="")
    _init_cfg = SettingsManager.load()
    mtrans_conv_dur_var = tk.IntVar(value=int(_init_cfg.get("music_conversion_max_duration", 120)))
    mtrans_play_dur_var = tk.IntVar(value=int(_init_cfg.get("sid_playback_duration", 60)))
    mtrans_stress_var = tk.StringVar(value=_stress_api().normalize(_init_cfg.get("sid_stress_mode", "safe")))
    mtrans_keep_midi_var = tk.BooleanVar(value=bool(_init_cfg.get("keep_extracted_midi", True)))
    mtrans_omni_var = tk.BooleanVar(value=bool(_init_cfg.get("omni_mode", False)))
    mtrans_legato_gap_var = tk.IntVar(value=int(_init_cfg.get("legato_gap_ms", 80)))
    mtrans_min_blip_var = tk.IntVar(value=int(_init_cfg.get("min_blip_duration_ms", 30)))

    mtrans_row = ttk.Frame(p_mtrans, style="Card.TFrame")
    mtrans_row.pack(fill="x", pady=2)
    ttk.Label(mtrans_row, text="SID Title:", style="Card.TLabel").pack(side="left")
    ttk.Entry(mtrans_row, textvariable=mtrans_title_var, width=14).pack(side="left", padx=3)
    ttk.Label(mtrans_row, text="Max Conv (s):", style="Card.TLabel").pack(side="left", padx=(4, 2))
    ttk.Spinbox(mtrans_row, from_=10, to=600, increment=10, textvariable=mtrans_conv_dur_var, width=5).pack(side="left", padx=2)
    ttk.Label(mtrans_row, text="Playback (s):", style="Card.TLabel").pack(side="left", padx=(4, 2))
    ttk.Spinbox(mtrans_row, from_=5, to=600, increment=5, textvariable=mtrans_play_dur_var, width=5).pack(side="left", padx=2)

    mtrans_checks_row = ttk.Frame(p_mtrans, style="Card.TFrame")
    mtrans_checks_row.pack(fill="x", pady=2)
    ttk.Checkbutton(
        mtrans_checks_row,
        text="Omni-Transcription (Voice-to-MIDI)",
        variable=mtrans_omni_var,
        command=lambda: bridge.update_setting("omni_mode", mtrans_omni_var.get()),
    ).pack(side="left", padx=(0, 4))

    mtrans_legato_row = ttk.Frame(p_mtrans, style="Card.TFrame")
    mtrans_legato_row.pack(fill="x", pady=2)
    ttk.Label(mtrans_legato_row, text="Legato Merge Gap (ms):", style="Card.TLabel").pack(side="left", padx=(0, 4))
    ttk.Spinbox(
        mtrans_legato_row,
        from_=0,
        to=300,
        increment=5,
        textvariable=mtrans_legato_gap_var,
        width=5,
        command=lambda: bridge.update_setting("legato_gap_ms", max(0, min(300, int(mtrans_legato_gap_var.get())))),
    ).pack(side="left", padx=2)
    ttk.Label(mtrans_legato_row, text="Min Blip Filter (ms):", style="Card.TLabel").pack(side="left", padx=(10, 4))
    ttk.Spinbox(
        mtrans_legato_row,
        from_=0,
        to=200,
        increment=5,
        textvariable=mtrans_min_blip_var,
        width=5,
        command=lambda: bridge.update_setting("min_blip_duration_ms", max(0, min(200, int(mtrans_min_blip_var.get())))),
    ).pack(side="left", padx=2)
    ttk.Label(
        mtrans_legato_row,
        text="(Auto HDR Sweep: -40->-80 dB, smart stop <=500 loops)",
        style="Muted.TLabel",
    ).pack(side="left", padx=(8, 2))

    # Hardware Stress Mode Toggle Bar ([Safe], [Stressful], [Damaging])
    stress_row = ttk.Frame(p_mtrans, style="Card.TFrame")
    stress_row.pack(fill="x", pady=3)
    ttk.Label(stress_row, text="Hardware Stress Mode:", style="Card.TLabel", font=("Sans", 9, "bold")).pack(side="left", padx=(0, 6))
    stress_desc_var = tk.StringVar(value=_stress_api().get_profile(mtrans_stress_var.get())["description"])
    tk_stress_btns: Dict[str, Any] = {}
    stress_colors = {
        "safe": ("#1f4e3d", "#27634d"),
        "stressful": ("#5a3e1b", "#735022"),
        "damaging": ("#6e2424", "#8a2d2d"),
    }

    def set_tk_stress_mode(mode_key: str) -> None:
        api = _stress_api()
        norm_k = api.normalize(mode_key)
        mtrans_stress_var.set(norm_k)
        prof_info = api.get_profile(norm_k)
        stress_desc_var.set(f"{prof_info['label']}: {prof_info['description']}")
        for k, b_w in tk_stress_btns.items():
            if k == norm_k:
                b_w.configure(bg=stress_colors[k][0], fg="#ffffff")
            else:
                b_w.configure(bg="#202226", fg=FG_MUTED)

    for s_key in _stress_api().ALL_MODES:
        s_prof = _stress_api().get_profile(s_key)
        s_btn = tk.Button(
            stress_row,
            text=s_prof["label"],
            bg="#202226",
            fg=FG_MAIN,
            relief="flat",
            padx=10,
            pady=3,
            font=("Sans", 9, "bold"),
            command=lambda mk=s_key: set_tk_stress_mode(mk),
        )
        s_btn.bind("<Enter>", lambda _e, b=s_btn, mk=s_key: b.configure(bg=stress_colors[mk][1] if mtrans_stress_var.get() == mk else "#2e323b"))
        s_btn.bind("<Leave>", lambda _e, b=s_btn, mk=s_key: b.configure(bg=stress_colors[mk][0] if mtrans_stress_var.get() == mk else "#202226"))
        s_btn.pack(side="left", padx=3)
        tk_stress_btns[s_key] = s_btn

    set_tk_stress_mode(mtrans_stress_var.get())
    ttk.Label(p_mtrans, textvariable=stress_desc_var, style="Muted.TLabel", wraplength=580).pack(anchor="w", pady=(0, 2))

    # Iterative 4-Stage Conversion Progress Bar (File Parsing -> Filtering -> MIDI Extraction -> SID Generation)
    mtrans_prog_frame = ttk.Frame(p_mtrans, style="Card.TFrame")
    mtrans_prog_frame.pack(fill="x", pady=(2, 3))
    mtrans_prog_var = tk.StringVar(
        value="Conversion Stage: Idle (0%) -- Ready: File Parsing -> Filtering -> MIDI Extraction -> SID Generation"
    )
    ttk.Label(mtrans_prog_frame, textvariable=mtrans_prog_var, style="Card.TLabel", font=("Sans", 9, "bold")).pack(anchor="w")
    mtrans_prog_val = tk.DoubleVar(value=0.0)
    mtrans_prog_bar = ttk.Progressbar(
        mtrans_prog_frame, orient="horizontal", mode="determinate", maximum=100.0, variable=mtrans_prog_val
    )
    mtrans_prog_bar.pack(fill="x", pady=2)

    def update_tk_progress(fraction: float, stage_text: str) -> None:
        def _do() -> None:
            pct = max(0.0, min(100.0, float(fraction) * 100.0))
            mtrans_prog_val.set(pct)
            mtrans_prog_var.set(f"[{int(round(pct)):3d}%] {stage_text}")
        ui_queue.put(_do)

    mtrans_log = tk.Text(p_mtrans, height=5, wrap="word", bg=BG_INPUT, fg="#fca5a5", relief="flat", font=("Monospace", 9))
    mtrans_log.pack(fill="both", expand=True, pady=3)

    def set_tk_mtrans_log(val: str) -> None:
        def _do() -> None:
            mtrans_log.delete("1.0", "end")
            mtrans_log.insert("end", val)
        ui_queue.put(_do)

    # Page 1: Convert
    p_conv = pages["convert"]
    make_tk_section_header(p_conv, "Convert Files to Cassette Audio (All Formats & Images)", "convert")
    conv_list = tk.Listbox(p_conv, selectmode="extended", height=8, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    conv_list.pack(fill="x", pady=4)
    opt_row = ttk.Frame(p_conv, style="Card.TFrame")
    opt_row.pack(fill="x", pady=4)
    advanced_frames.append(opt_row)
    ttk.Label(opt_row, text="Baud Profile:", style="Card.TLabel").pack(side="left", padx=(0, 4))
    ttk.Combobox(opt_row, textvariable=prof_var, values=list(PROFILES.keys()), state="readonly", width=12).pack(side="left", padx=4)
    ttk.Checkbutton(opt_row, text="Spoken Voice Intro", variable=voice_var).pack(side="left", padx=8)
    ttk.Label(opt_row, text="Output WAV:", style="Card.TLabel").pack(side="left", padx=4)
    ttk.Entry(opt_row, textvariable=out_wav_var, width=20).pack(side="left", padx=4)

    # Page 2: Video Archival (10-Stage Video Crusher & Image Format Converter)
    p_crush = pages["crush"]
    make_tk_section_header(p_crush, "Video Archival -- 10-Stage Crusher & Image Format Converter", "crush")
    ttk.Label(
        p_crush,
        text="Videos: -50px width / -5 FPS per turn across 10 stages (KCS archival). Images: Keep Original or Convert to compact .jpg.",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(0, 4))
    crush_src_row = ttk.Frame(p_crush, style="Card.TFrame")
    crush_src_row.pack(fill="x", pady=(2, 1))
    ttk.Label(crush_src_row, text="Videos & Images in 'Convert/':", style="Card.TLabel").pack(side="left")
    ttk.Button(
        crush_src_row,
        text="Open Output Folder",
        style="Secondary.TButton",
        command=lambda: _tk_open_folder(getattr(app, "export_videos_dir", None) or app.export_dir, "Export/Videos/"),
    ).pack(side="right", padx=(4, 0))
    ttk.Button(
        crush_src_row,
        text="Refresh Convert/",
        style="Secondary.TButton",
        command=lambda: (refresh_lists(), set_status("Refreshed Video & Image lists.")),
    ).pack(side="right", padx=(4, 0))
    ttk.Button(
        crush_src_row,
        text="Import Video / Image...",
        style="Secondary.TButton",
        command=lambda: _tk_import_packet(
            "Import Video or Image to Convert/",
            convert_root=app.to_convert_dir,
            allowed_subdirs=("Video", "Images"),
            filters=[
                (
                    "Video & Image Files",
                    ["*.mp4", "*.mkv", "*.avi", "*.mov", "*.webm", "*.png", "*.jpg", "*.jpeg", "*.bmp", "*.webp", "*.gif", "*.svg"],
                )
            ],
        ),
    ).pack(side="right")
    vid_list = tk.Listbox(p_crush, height=5, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    vid_list.pack(fill="x", pady=3)
    img_list = tk.Listbox(p_crush, height=4, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    img_list.pack(fill="x", pady=3)
    inc_status_var = tk.StringVar(value="Increments Taken: 0 | Active Limiter: Infinite (0)")
    ttk.Label(p_crush, textvariable=inc_status_var, style="Card.TLabel", font=("Sans", 9, "bold")).pack(anchor="w", pady=4)
    tk_crush_baud_row = ttk.Frame(p_crush, style="Card.TFrame")
    tk_crush_baud_row.pack(fill="x", pady=2)
    advanced_frames.append(tk_crush_baud_row)
    ttk.Label(tk_crush_baud_row, text="KCS Archival Baud Profile:", style="Card.TLabel").pack(side="left", padx=(0, 6))
    ttk.Combobox(tk_crush_baud_row, textvariable=prof_var, values=list(PROFILES.keys()), state="readonly", width=12).pack(side="left")

    # Page 3: Cassette Games & Retro Hardware Emulation
    p_games = pages["games"]
    make_tk_section_header(p_games, "Cassette-Originating & Retro Games Emulation", "games")
    ttk.Label(
        p_games,
        text=(
            "Examples: a_mind_is_born.prg (256B C64 Demo, Load $0801, SYS 2225) | "
            "A_Mind_Is_Born.sid (325B C64 PSID v2, Init $101C, Play $1000). "
            "Supports C64 (.prg/.sid/.tap), ZX Spectrum/CPC (.tzx/.tap/.z80), MSX/Atari (.cas/.rom/.xex), BBC/Apple (.uef/.bas)."
        ),
        style="Muted.TLabel",
        wraplength=580,
    ).pack(anchor="w", pady=(0, 4))
    retro_list = tk.Listbox(p_games, height=5, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    retro_list.pack(fill="x", pady=3)
    retro_text = tk.Text(p_games, height=9, wrap="word", bg=BG_INPUT, fg="#fca5a5", relief="flat", font=("Monospace", 9))
    retro_text.pack(fill="both", expand=True, pady=4)

    def set_tk_retro_report(txt: str) -> None:
        def _do() -> None:
            retro_text.delete("1.0", "end")
            retro_text.insert("end", txt)
        ui_queue.put(_do)

    # Page 3: Play
    p_play = pages["play"]
    make_tk_section_header(p_play, "Play Audio to Cassette Deck", "play")
    exp_list = tk.Listbox(p_play, height=8, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    exp_list.pack(fill="x", pady=4)

    # Page 4: Record + Auto-Decode Squelch Daemon (DCD)
    p_rec = pages["record"]
    make_tk_section_header(p_rec, "Record Audio from Cassette Deck", "record")
    rec_dur_var = tk.IntVar(value=15)
    rec_name_var = tk.StringVar(value="")
    ttk.Label(p_rec, text="Duration (seconds):", style="Card.TLabel").pack(anchor="w", pady=2)
    ttk.Spinbox(p_rec, from_=3, to=1800, textvariable=rec_dur_var, width=10).pack(anchor="w", pady=2)
    ttk.Label(p_rec, text="Output WAV Filename:", style="Card.TLabel").pack(anchor="w", pady=2)
    ttk.Entry(p_rec, textvariable=rec_name_var, width=30).pack(anchor="w", pady=2)

    tk_dcd_card = tk.Frame(p_rec, bg="#180e11", highlightbackground="#7f1d1d", highlightthickness=1, padx=10, pady=8)
    tk_dcd_card.pack(fill="x", pady=(8, 4))
    tk.Label(
        tk_dcd_card,
        text="AUTO-DECODE SQUELCH DAEMON (CARRIER DETECT / DCD)",
        bg="#180e11",
        fg="#fca5a5",
        font=("Sans", 9, "bold"),
        anchor="w",
    ).pack(fill="x")
    tk_dcd_info_var = tk.StringVar(
        value="Monitors a rolling 5.0s FFT buffer from your selected Input device and auto-decodes when a retro tape pilot tone locks."
    )
    tk.Label(
        tk_dcd_card,
        textvariable=tk_dcd_info_var,
        bg="#180e11",
        fg=FG_MUTED,
        font=("Sans", 8),
        wraplength=540,
        justify="left",
        anchor="w",
        pady=3,
    ).pack(fill="x")
    tk_dcd_telemetry_var = tk.StringVar(value="State: STOPPED | Rolling Buffer: 0.0s / 5.0s | Peak FFT: 0 Hz")
    tk.Label(
        tk_dcd_card,
        textvariable=tk_dcd_telemetry_var,
        bg="#0b0b0d",
        fg="#e4e4e7",
        font=("Monospace", 8),
        anchor="w",
        padx=8,
        pady=5,
    ).pack(fill="x", pady=(2, 6))
    tk_dcd_warn_var = tk.StringVar(value="Standby -- Arm DCD or Live Scope to monitor incoming cassette audio.")
    tk_dcd_warn_lbl = tk.Label(
        tk_dcd_card,
        textvariable=tk_dcd_warn_var,
        bg="#141418",
        fg=FG_MUTED,
        font=("Sans", 8, "bold"),
        anchor="w",
        padx=8,
        pady=4,
    )
    tk_dcd_warn_lbl.pack(fill="x", pady=(2, 4))

    tk_vis_canvas = tk.Canvas(
        tk_dcd_card,
        height=112,
        bg="#09090c",
        highlightbackground="#3c181e",
        highlightthickness=1,
    )
    tk_vis_canvas.pack(fill="x", pady=(0, 5))

    def _redraw_tk_vis(
        wave_pts: Sequence[float],
        bars: Sequence[float],
        locked: bool = False,
        monitoring: bool = False,
        peak_hz: float = 0.0,
        rms_db: float = -96.0,
    ) -> None:
        if not _tk_alive["ok"]:
            return
        try:
            w = max(240, int(tk_vis_canvas.winfo_width()))
            h = max(90, int(tk_vis_canvas.winfo_height()))
            tk_vis_canvas.delete("vis")
            mid_y = int(h * 0.46)
            bd = "#f97316" if locked else ("#b91c1c" if monitoring else "#3c181e")
            tk_vis_canvas.configure(highlightbackground=bd)
            tk_vis_canvas.create_line(4, mid_y, w - 4, mid_y, fill="#221216", tags="vis")
            tk_vis_canvas.create_line(4, mid_y // 2, w - 4, mid_y // 2, fill="#191014", dash=(2, 3), tags="vis")

            # Waveform oscilloscope in top half
            n_w = len(wave_pts)
            if n_w >= 2:
                coords: List[float] = []
                w_col = "#fb923c" if locked else "#ef4444"
                amp_h = max(8.0, (mid_y - 8) * 0.45)
                mid_top = mid_y * 0.5
                for i, val in enumerate(wave_pts):
                    x = 6.0 + (w - 12.0) * (i / float(n_w - 1))
                    y = mid_top - max(-1.0, min(1.0, float(val))) * amp_h
                    coords.extend((x, y))
                tk_vis_canvas.create_line(*coords, fill=w_col, width=2, smooth=False, tags="vis")

            # 24-band FFT Spectrum (30 Hz - 12 kHz Tape Passband) in bottom half
            n_b = len(bars)
            if n_b > 0:
                slot = (w - 12.0) / float(n_b)
                bot_h = max(14.0, (h - mid_y - 16))
                for i, mag in enumerate(bars):
                    m = max(0.0, min(1.0, float(mag)))
                    x0 = 6.0 + i * slot + 1.0
                    x1 = 6.0 + (i + 1) * slot - 1.0
                    y1 = h - 12.0
                    y0 = y1 - max(2.0, m * bot_h)
                    b_col = "#fbbf24" if m > 0.72 else ("#ea580c" if m > 0.35 else "#991b1b")
                    tk_vis_canvas.create_rectangle(x0, y0, x1, y1, fill=b_col, outline="", tags="vis")

            tk_vis_canvas.create_text(
                8, h - 5, anchor="sw", text="30 Hz .. 12 kHz (Tape Passband)",
                fill="#71717a", font=("Monospace", 7), tags="vis"
            )
            tk_vis_canvas.create_text(
                w - 8, 6, anchor="ne", text=f"{peak_hz:.0f} Hz | {rms_db:.1f} dBFS",
                fill="#fca5a5" if locked else "#a1a1aa", font=("Monospace", 7, "bold"), tags="vis"
            )
        except Exception:
            pass

    _redraw_tk_vis([0.0] * 48, [0.0] * 24)

    tk_mon_en_0, tk_mon_dev_0 = DeviceManager.get_monitor_config()
    tk_hw_sync: Dict[str, Any] = {"busy": False, "apply": None}
    tk_dcd_btn_var = tk.StringVar(value="Arm Auto-Decode Squelch (DCD)")
    tk_dcd_loopback_var = tk.BooleanVar(value=bool(tk_mon_en_0))
    tk_dcd_monitor_var = tk.BooleanVar(value=False)
    tk_dcd_cue_var = tk.BooleanVar(value=True)
    tk_dcd_retro_play_var = tk.BooleanVar(value=False)
    tk_dcd_chk_row = tk.Frame(tk_dcd_card, bg="#180e11")
    tk_dcd_chk_row.pack(fill="x", pady=(0, 4))
    ttk.Checkbutton(
        tk_dcd_chk_row, text="Monitor Scope Only (No Decode)", style="Sub.TCheckbutton", variable=tk_dcd_monitor_var,
    ).pack(side="left", padx=(0, 8))
    ttk.Checkbutton(
        tk_dcd_chk_row, text="Gentle Signal Cue", style="Sub.TCheckbutton", variable=tk_dcd_cue_var,
    ).pack(side="left", padx=(0, 8))
    ttk.Checkbutton(
        tk_dcd_chk_row, text="Auto-Play Retro Cassettes", style="Sub.TCheckbutton", variable=tk_dcd_retro_play_var,
    ).pack(side="left", padx=(0, 8))
    ttk.Checkbutton(
        tk_dcd_card,
        text="Monitor Audio (Reely Route)",
        style="Sub.TCheckbutton",
        variable=tk_dcd_loopback_var,
        command=lambda: (
            tk_hw_sync["apply"](True, bool(tk_dcd_loopback_var.get()))
            if tk_hw_sync["apply"] is not None
            else None
        ),
    ).pack(anchor="w", pady=(0, 4))

    # Page 5: Decode
    p_dec = pages["decode"]
    make_tk_section_header(p_dec, "Decode & Restore Files from Tape Audio", "decode")
    rx_list = tk.Listbox(p_dec, height=8, bg=BG_INPUT, fg=FG_MAIN, selectbackground=ACCENT, selectforeground="#ffffff", relief="flat")
    rx_list.pack(fill="x", pady=4)

    # Page 6: Audio Hardware
    p_hw = pages["hardware"]
    make_tk_section_header(p_hw, "Audio Hardware Routing & Cable Signal Meter", "hardware")
    sources, sinks = DeviceManager.get_devices()
    active_in, active_out = DeviceManager.get_active_devices()
    in_names = [f"{s.get('desc', s['name'])} [ID:{s['id']}]" for s in sources]
    out_names = [f"{s.get('desc', s['name'])} [ID:{s['id']}]" for s in sinks]
    in_var = tk.StringVar(value=f"{active_in.get('desc', active_in['name'])} [ID:{active_in.get('id', '')}]")
    out_var = tk.StringVar(value=f"{active_out.get('desc', active_out['name'])} [ID:{active_out.get('id', '')}]")
    ttk.Label(p_hw, text="Input Device (Record FROM Cassette Deck):", style="Card.TLabel").pack(anchor="w")
    in_combo = ttk.Combobox(p_hw, textvariable=in_var, values=in_names, state="readonly", width=56)
    in_combo.pack(anchor="w", pady=(2, 6))
    ttk.Label(p_hw, text="Output Device (Play TO Cassette Deck):", style="Card.TLabel").pack(anchor="w")
    out_combo = ttk.Combobox(p_hw, textvariable=out_var, values=out_names, state="readonly", width=56)
    out_combo.pack(anchor="w", pady=(2, 6))

    mon_names = ["None (Disabled)"] + out_names
    mon_init_val = "None (Disabled)"
    if tk_mon_dev_0 is not None:
        for idx, s in enumerate(sinks):
            if DeviceManager.is_same_device(s, tk_mon_dev_0):
                mon_init_val = mon_names[idx + 1]
                break
    ttk.Label(p_hw, text="Monitor Output (Reely Route - Headphones/Speakers):", style="Card.TLabel").pack(anchor="w")
    mon_var = tk.StringVar(value=mon_init_val)
    mon_combo = ttk.Combobox(p_hw, textvariable=mon_var, values=mon_names, state="readonly", width=56)
    mon_combo.pack(anchor="w", pady=(2, 4))

    tk_hw_mon_var = tk.BooleanVar(value=bool(tk_mon_en_0))
    tk_route_guard_var = tk.StringVar(value="")
    ttk.Checkbutton(
        p_hw,
        text="Monitor Audio (Reely Route)",
        style="Sub.TCheckbutton",
        variable=tk_hw_mon_var,
        command=lambda: (
            tk_hw_sync["apply"](True, bool(tk_hw_mon_var.get()))
            if tk_hw_sync["apply"] is not None
            else None
        ),
    ).pack(anchor="w", pady=(2, 2))
    ttk.Label(p_hw, textvariable=tk_route_guard_var, style="Muted.TLabel", wraplength=640).pack(anchor="w", pady=(0, 6))

    def _on_tk_hw_changed(configure_live: bool = True, desired_mon: Optional[bool] = None) -> None:
        if tk_hw_sync["busy"]:
            return
        i_idx = in_combo.current()
        o_idx = out_combo.current()
        m_idx = mon_combo.current()
        c_in = sources[i_idx] if 0 <= i_idx < len(sources) else active_in
        c_out = sinks[o_idx] if 0 <= o_idx < len(sinks) else active_out
        c_mon = sinks[m_idx - 1] if 1 <= m_idx <= len(sinks) else None

        req_mon = bool(tk_hw_mon_var.get() if desired_mon is None else desired_mon)
        ok_route, guard_msg = ReelyRouteMonitor.validate_route(c_out, c_mon)
        if req_mon and not ok_route:
            req_mon = False
            tk_route_guard_var.set(f"BLOCKED (Feedback Loop Guard): {guard_msg}")
            tk_dcd_warn_var.set(guard_msg)
            set_status(guard_msg)
        elif not ok_route:
            tk_route_guard_var.set(f"Monitor Guard: {guard_msg}")
        elif req_mon:
            tk_route_guard_var.set(f"Reely Route Active -> '{c_mon.get('desc', c_mon['name'])}' (Auto-mutes on TX)")
        else:
            tk_route_guard_var.set(f"Reely Route Ready -> '{c_mon.get('desc', c_mon['name'])}' (Off)")

        tk_hw_sync["busy"] = True
        try:
            tk_hw_mon_var.set(req_mon)
            tk_dcd_loopback_var.set(req_mon)
        finally:
            tk_hw_sync["busy"] = False

        DeviceManager.save_config(c_in, c_out, monitor_output=c_mon, monitor_enabled=req_mon)
        if configure_live:
            ok_cfg, msg_cfg = ReelyRouteMonitor.instance().configure(
                enabled=req_mon,
                monitor_output_device=c_mon,
                deck_output_device=c_out,
                input_device=c_in,
                standalone_capture=(not bridge.is_squelch_running()),
            )
            if ok_cfg or not req_mon:
                set_status(
                    f"Hardware: In='{c_in.get('desc', c_in['name'])}' | Out='{c_out.get('desc', c_out['name'])}' | {msg_cfg}"
                )
            else:
                set_status(msg_cfg)

    tk_hw_sync["apply"] = _on_tk_hw_changed
    _on_tk_hw_changed(configure_live=False, desired_mon=bool(tk_mon_en_0))

    in_combo.bind("<<ComboboxSelected>>", lambda _e: _on_tk_hw_changed(True, None))
    out_combo.bind("<<ComboboxSelected>>", lambda _e: _on_tk_hw_changed(True, None))
    mon_combo.bind("<<ComboboxSelected>>", lambda _e: _on_tk_hw_changed(True, None))

    # Page 7: Self-Test & Logs
    p_diag = pages["diagnostics"]
    make_tk_section_header(p_diag, "Loopback Integrity Self-Test & Activity Logs", "diagnostics")
    diag_wrap = tk.Frame(p_diag, bg=BG_INPUT)
    diag_wrap.pack(fill="both", expand=True, pady=4)
    diag_text = tk.Text(diag_wrap, height=13, wrap="word", bg=BG_INPUT, fg=FG_MAIN, relief="flat", font=(TK_MONO_FONT, 9))
    diag_vbar = ttk.Scrollbar(diag_wrap, orient="vertical", command=diag_text.yview)
    diag_text.configure(yscrollcommand=diag_vbar.set)
    diag_vbar.pack(side="right", fill="y")
    diag_text.pack(side="left", fill="both", expand=True)

    # Page 8: Diagnostic & Recovery Panel
    p_recov = pages["recovery"]
    make_tk_section_header(p_recov, "Preflight Diagnostic & Recovery Mode", "recovery")
    ttk.Label(
        p_recov,
        text="Missing dependencies, missing binaries, or broken asset paths were detected:",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(0, 6))
    recov_wrap = tk.Frame(p_recov, bg=BG_INPUT)
    recov_wrap.pack(fill="both", expand=True, pady=4)
    recov_text = tk.Text(recov_wrap, height=11, wrap="word", bg=BG_INPUT, fg="#fca5a5", relief="flat", font=(TK_MONO_FONT, 9))
    recov_vbar = ttk.Scrollbar(recov_wrap, orient="vertical", command=recov_text.yview)
    recov_text.configure(yscrollcommand=recov_vbar.set)
    recov_vbar.pack(side="right", fill="y")
    recov_text.pack(side="left", fill="both", expand=True)

    _tk_folder_snapshot: Dict[str, Any] = {"sig": None}
    tk_video_enc_holder: Dict[str, Any] = {"ui": None}
    tk_export_holder: Dict[str, Any] = {"ui": None}
    tk_optical_disc_holder: Dict[str, Any] = {"ui": None}
    tk_optical_shortcuts: List[Any] = []

    def refresh_lists() -> None:
        def _do() -> None:
            def _sync_lb(lb: Any, prev_paths: List[str], new_paths: List[str], new_labels: List[str]) -> None:
                sel_indices = lb.curselection()
                prev_sel = {prev_paths[i] for i in sel_indices if 0 <= i < len(prev_paths)}
                lb.delete(0, "end")
                for lbl in new_labels:
                    lb.insert("end", lbl)
                restored = False
                for idx, p in enumerate(new_paths):
                    if p in prev_sel:
                        lb.selection_set(idx)
                        restored = True
                if not restored and new_paths:
                    lb.selection_set(0)

            old_to_conv = list(state_files.get("to_convert", []))
            new_to_conv = app.list_files_in(app.to_convert_dir)
            state_files["to_convert"] = new_to_conv
            _sync_lb(
                conv_list,
                old_to_conv,
                new_to_conv,
                [
                    f"[{ImageAndFormatManager.classify_file(f)[0]}] {os.path.basename(f)} ({os.path.getsize(f):,} B)"
                    for f in new_to_conv
                ],
            )

            # Populate text files from cassette_data/text/ + to_convert/
            raw_tfs = (
                app.list_files_in(app.cassette_text_dir, extensions=(".txt", ".md", ".json", ".csv", ".log"))
                + app.list_files_in(app.to_convert_dir, extensions=(".txt", ".md", ".json", ".csv", ".log"))
            )
            seen_tf = set()
            tfs: List[str] = []
            for tf in raw_tfs:
                rp = os.path.realpath(tf)
                if rp not in seen_tf:
                    seen_tf.add(rp)
                    tfs.append(tf)
            old_tfs = list(state_files.get("text_files", []))
            state_files["text_files"] = tfs
            _sync_lb(
                txt_file_list,
                old_tfs,
                tfs,
                [
                    f"{os.path.basename(tf)} ({os.path.getsize(tf):,} B) [{os.path.basename(os.path.dirname(tf))}/]"
                    for tf in tfs
                ],
            )

            # Populate WAVs for Text Storage & Mystery Sandbox
            raw_wavs = (
                app.list_files_in(app.cassette_text_dir, extensions=(".wav",))
                + app.list_files_in(app.received_dir, extensions=(".wav",))
                + app.list_files_in(app.export_dir, extensions=(".wav",))
            )
            seen_tw = set()
            tws: List[str] = []
            for w in raw_wavs:
                rp = os.path.realpath(w)
                if rp not in seen_tw:
                    seen_tw.add(rp)
                    tws.append(w)
            old_tws = list(state_files.get("text_wavs", []))
            state_files["text_wavs"] = tws
            wav_lbls = [format_vault_display_label(w) for w in tws]
            _sync_lb(txt_wav_list, old_tws, tws, wav_lbls)
            _sync_lb(sand_wav_list, old_tws, tws, wav_lbls)

            # Populate Modern Audio & SID files for Music Translator
            old_ma = list(state_files.get("modern_audio", []))
            if ModernToRetroMusicTranslator is not None:
                new_ma = ModernToRetroMusicTranslator.discover_modern_audio_files(
                    app.root_dir, app.to_convert_dir, app.export_dir
                )
            else:
                new_ma = []
            state_files["modern_audio"] = new_ma
            _sync_lb(
                mtrans_audio_list,
                old_ma,
                new_ma,
                [
                    f"{os.path.basename(ma)} ({os.path.getsize(ma):,} B) [{os.path.basename(os.path.dirname(ma))}/]"
                    for ma in new_ma
                ],
            )

            old_sids = list(state_files.get("sid_files", []))
            new_sids = app.list_files_in(app.cassette_music_dir, extensions=(".sid",))
            state_files["sid_files"] = new_sids
            _sync_lb(
                mtrans_sid_list,
                old_sids,
                new_sids,
                [f"{os.path.basename(sf)} ({os.path.getsize(sf):,} B)" for sf in new_sids],
            )

            old_vids = list(state_files.get("videos", []))
            new_vids = [f for f in state_files["to_convert"] if VideoCrusher.is_video_file(f)]
            state_files["videos"] = new_vids
            _sync_lb(
                vid_list,
                old_vids,
                new_vids,
                [f"[VIDEO] {os.path.basename(f)} ({os.path.getsize(f):,} B)" for f in new_vids],
            )

            old_imgs = list(state_files.get("images", []))
            new_imgs = [f for f in state_files["to_convert"] if ImageAndFormatManager.is_image_file(f)]
            state_files["images"] = new_imgs
            _sync_lb(
                img_list,
                old_imgs,
                new_imgs,
                [f"[IMAGE] {os.path.basename(f)} ({os.path.getsize(f):,} B)" for f in new_imgs],
            )

            old_retro = list(state_files.get("retro", []))
            if RetroGameManager is not None:
                new_retro = RetroGameManager.discover_retro_files(
                    app.root_dir, app.to_convert_dir, app.converted_dir
                )
            else:
                new_retro = []
            state_files["retro"] = new_retro
            retro_lbls = []
            for rf in new_retro:
                r_info = RetroGameManager.recognize_file(rf)
                retro_lbls.append(
                    f"{os.path.basename(rf)} ({r_info['size_bytes']} B) -- {r_info['platform_name']} [{r_info['entry_point']}]"
                )
            _sync_lb(retro_list, old_retro, new_retro, retro_lbls)

            old_exp = list(state_files.get("export", []))
            new_exp = app.list_files_in(app.export_dir, extensions=(".wav",))
            state_files["export"] = new_exp
            exp_lbls = []
            for f in new_exp:
                dur = max(0.0, (os.path.getsize(f) - 44) / (48000 * 2))
                disp = format_vault_display_label(f, include_dir=False, include_size=False)
                exp_lbls.append(f"{disp} ({int(dur//60)}m {int(dur%60):02d}s)")
            _sync_lb(exp_list, old_exp, new_exp, exp_lbls)

            old_rx = list(state_files.get("rx", []))
            rx = app.list_files_in(app.received_dir, extensions=(".wav", ".mp3", ".flac", ".ogg", ".m4a"))
            if not rx:
                rx = list(state_files["export"])
            state_files["rx"] = rx
            _sync_lb(
                rx_list,
                old_rx,
                rx,
                [format_vault_display_label(f, include_size=False) for f in rx],
            )

            diag_text.delete("1.0", "end")
            diag_text.insert("end", app.logger.get_recent_entries(40))
            tk_live_ui["refresh_wavs"]()
            if tk_video_enc_holder["ui"] is not None:
                tk_video_enc_holder["ui"]["refresh_media"]()
            if tk_export_holder["ui"] is not None:
                tk_export_holder["ui"]["refresh_files"]()
            if tk_optical_disc_holder["ui"] is not None:
                tk_optical_disc_holder["ui"]["refresh_sources"]()
            tk_cal_ui["refresh_wavs"]()
            _tk_folder_snapshot["sig"] = WorkspaceFolderWatcher.compute_snapshot(app)
        ui_queue.put(_do)

    def update_tk_increment_status(count: int, limit: int, detail: str) -> None:
        def _do() -> None:
            lim_str = "Infinite (0)" if limit == 0 else str(limit)
            inc_status_var.set(f"Increments Taken: {count} / {lim_str}  --  {detail}")
        ui_queue.put(_do)

    bridge = CassetteGUIBridge(
        app,
        append_log,
        ask_prompt,
        refresh_lists,
        set_status,
        set_busy_indicator,
        update_tk_increment_status,
        update_tk_progress,
    )
    bridge_holder["bridge"] = bridge

    current_issues: List[str] = []
    ext_report_holder = {"report": preflight_issue}

    def evaluate_diagnostics(switch_on_issue: bool = False) -> None:
        nonlocal current_issues
        current_issues = PreflightAuditor.audit(
            root_dir=app.root_dir,
            settings=bridge.settings,
            external_report=ext_report_holder["report"],
        )
        recov_text.delete("1.0", "end")
        if current_issues:
            btn_nav_recovery.configure(state="normal", bg="#6b161b", fg="#ffffff")
            recov_text.insert("end", "\n".join(current_issues) + "\n")
            has_fatal = PreflightAuditor.has_fatal_issues(current_issues)
            has_ext = bool(ext_report_holder["report"])
            sim_active = bool(
                bridge.settings.get("dev_mode", False)
                and any(bridge.settings.get(k, False) for k in ("sim_missing_ffmpeg", "sim_missing_assets", "sim_missing_audio"))
            )
            if switch_on_issue and (has_fatal or has_ext or sim_active):
                show_page("recovery", persist_last=False)
            elif switch_on_issue:
                set_status(f"Diagnostic warning(s): {current_issues[0]} (see System > Diagnostics)")
        else:
            btn_nav_recovery.configure(state="disabled", bg="#121215", fg="#52525b")
            recov_text.insert("end", "[OK] No environment or asset issues detected.\n")

    def on_run_as_is() -> None:
        if PreflightAuditor.has_fatal_issues(current_issues):
            if messagebox.askyesno(
                "Fatal Dependencies Missing",
                "Fatal dependencies (such as ffmpeg/ffprobe) are missing. Core execution cannot proceed safely.\n\nExit gracefully now?",
                parent=root,
            ):
                root.destroy()
        else:
            ext_report_holder["report"] = None
            set_status("Proceeding in Run As-Is mode (non-fatal warnings bypassed).")
            show_page(resolve_startup_view(bridge.settings, pages.keys()), persist_last=False)

    def on_resolve_reqs() -> None:
        ext_report_holder["report"] = None
        remaining, log_str = PreflightAuditor.resolve_missing_requirements(app.root_dir, bridge.settings)
        for k, v in s_vars.items():
            v.set(bridge.settings.get(k, False))
        evaluate_diagnostics(switch_on_issue=False)
        recov_text.insert("end", "\n" + log_str + "\n")
        if not remaining:
            set_status("All requirements resolved! System is healthy.")

    recov_btns = ttk.Frame(p_recov, style="Card.TFrame")
    recov_btns.pack(fill="x", pady=6)
    ttk.Button(recov_btns, text="Run As-Is", command=on_run_as_is).pack(side="left", padx=4)
    ttk.Button(recov_btns, text="Resolve Missing Requirements", command=on_resolve_reqs).pack(side="left", padx=4)
    ttk.Button(recov_btns, text="Quit", command=root.destroy).pack(side="left", padx=4)

    # Page 9: Settings + Supported Games + Developer Options
    p_set = pages["settings"]
    make_tk_section_header(p_set, "Application, Supported Games & Workflow Settings", "settings")

    s_vars: Dict[str, tk.BooleanVar] = {}
    setting_defs = [
        ("open_last_view_on_launch", "Open previously used subsection on launch (skip Dashboard)"),
        ("force_automate", "Force Automate (Skip question asking whether to automate file/video compression)"),
        ("enforce_gui", "Enforce GUI (Launch directly into this GUI when running ./main.py without flags)"),
        ("simpler_gui", "Simpler GUI (Hide advanced baud/filename overrides for a cleaner minimal view)"),
        ("auto_monochrome", "Auto-Allow Monochrome Fallback (Convert video to Black & White automatically if color fails to fit)"),
        ("auto_strip_audio", "Auto-Strip Video Audio (Automatically remove audio track during video downscaling)"),
        ("simplify_images", "Convert Images for Simplicity by Default (.bmp/.png/.tiff/.webp -> compact .jpg)"),
        ("default_voice_intro", "Default Spoken Voice Cue (Enable spoken track announcements by default)"),
        ("override_empirical_limits", "Override Empirical Tape Limits (Experimental) -- Unlock all restricted resolutions, FPS & sync/audio caps in Video Encoding"),
        ("nbsc_v2_save_encoding_graphs", "Save Movie Mode v2 Encoding Graphs (Export timeline PNG + JSONL to Data_Archival/Encoding Graphs; auto-trims at 40 runs)"),
        ("cd_optical_mode", "Optical CD Mode (Enable CD-DA live playback, CD_AUDIO 44.1 kHz encode profile & top-bar Eject button)"),
        ("show_pipeline", "Show Side Terminal Pipeline Drawer"),
        ("dev_mode", "Developer Options (Expose fault simulation switches for diagnostic testing)"),
    ]

    retro_game_defs = [
        ("retro_auto_recognize", "Automated Recognition (Fine-Tuned) -- Auto-detect retro hardware via headers & load addresses"),
        ("emu_c64", "Commodore 64 / VIC-20 / PET (.prg, .sid, .tap, .t64)"),
        ("emu_zx_cpc", "ZX Spectrum / Amstrad CPC (.tzx, .tap, .z80, .sna, .cdt)"),
        ("emu_msx_atari", "MSX1/MSX2 & Atari 8-Bit (.cas, .rom, .xex, .atr)"),
        ("emu_bbc_apple", "BBC Micro / Apple II / Vintage BASIC (.uef, .ssd, .bas, .bin)"),
    ]

    dev_frame = ttk.Frame(p_set, style="Card.TFrame", padding=8)
    dev_defs = [
        ("sim_missing_ffmpeg", "Simulate FFmpeg Missing (Triggers Fatal Dependency Diagnostic)"),
        ("sim_missing_assets", "Simulate Asset Failure (Triggers Broken Asset Path Diagnostic)"),
        ("sim_missing_audio", "Simulate Audio Backend Failure (Triggers Audio Tool Warning)"),
    ]

    inc_limit_var = tk.IntVar(value=int(bridge.settings.get("increment_limit", 0)))

    def apply_settings_to_ui(trigger_diag: bool = False) -> None:
        _apply_tk_settings_state(
            bridge.settings,
            voice_var=voice_var,
            set_pipeline_visibility=set_pipeline_visibility,
            inc_status_var=inc_status_var,
            last_inc_count=VideoCrusher.last_increment_count,
            advanced_frames=advanced_frames,
            dev_frame=dev_frame,
            video_enc_ui=tk_video_enc_holder["ui"],
            nbsc_live_ui=tk_live_holder["ui"],
            optical_disc_ui=tk_optical_disc_holder["ui"],
            tk_eject_btn=tk_eject_btn,
            tk_optical_nav_btn=tk_nav_buttons.get("optical_disc"),
            tk_optical_shortcuts=tk_optical_shortcuts,
            mtrans_play_dur_var=mtrans_play_dur_var,
            mtrans_conv_dur_var=mtrans_conv_dur_var,
            mtrans_legato_gap_var=mtrans_legato_gap_var,
            mtrans_min_blip_var=mtrans_min_blip_var,
            evaluate_diagnostics_cb=lambda: evaluate_diagnostics(switch_on_issue=trigger_diag),
        )
        cur_cat = active_tk_page.get("cat", "")
        cur_page = active_tk_page.get("name", "")
        if cur_cat == "cat_transport" and cur_page != "dashboard":
            _rebuild_tk_cat_pills(cur_cat, cur_page)

    for s_key, s_desc in setting_defs:
        var = tk.BooleanVar(value=bool(bridge.settings.get(s_key, False)))
        s_vars[s_key] = var

        def _on_toggle(k: str = s_key, v: tk.BooleanVar = var) -> None:
            bridge.update_setting(k, v.get())
            apply_settings_to_ui(trigger_diag=False)
            set_status(f"Updated setting '{k}' = {v.get()}")

        ttk.Checkbutton(p_set, text=s_desc, variable=var, command=_on_toggle).pack(anchor="w", pady=2)

    lim_row = ttk.Frame(p_set, style="Card.TFrame")
    lim_row.pack(fill="x", pady=3)
    ttk.Label(
        lim_row,
        text="Increment Limiter (0 = Infinite, 1-100 = Max Increments):",
        style="Card.TLabel",
    ).pack(side="left", padx=(0, 8))

    def _on_tk_limit_changed(*_: Any) -> None:
        try:
            val = max(0, min(100, int(inc_limit_var.get())))
        except Exception:
            val = 0
        bridge.update_setting("increment_limit", val)
        apply_settings_to_ui(trigger_diag=False)
        set_status(f"Increment Limiter set to {'Infinite (0)' if val == 0 else val}")

    ttk.Spinbox(
        lim_row, from_=0, to=100, textvariable=inc_limit_var, width=8, command=_on_tk_limit_changed
    ).pack(side="left", padx=4)

    dur_setting_row = ttk.Frame(p_set, style="Card.TFrame")
    dur_setting_row.pack(fill="x", pady=3)
    ttk.Label(dur_setting_row, text="Default SID Playback Length (sec):", style="Card.TLabel").pack(side="left", padx=(0, 4))
    sid_play_dur_setting_var = tk.IntVar(value=int(bridge.settings.get("sid_playback_duration", 60)))
    def _on_sid_dur_setting_changed(*_: Any) -> None:
        try:
            val = max(5, min(600, int(sid_play_dur_setting_var.get())))
        except Exception:
            val = 60
        mtrans_play_dur_var.set(val)
        bridge.update_setting("sid_playback_duration", val)
        set_status(f"Default SID Playback Duration set to {val}s")
    ttk.Spinbox(dur_setting_row, from_=5, to=600, increment=5, textvariable=sid_play_dur_setting_var, width=6, command=_on_sid_dur_setting_changed).pack(side="left", padx=4)

    ttk.Label(dur_setting_row, text="Max Music Conv (sec):", style="Card.TLabel").pack(side="left", padx=(10, 4))
    music_conv_dur_setting_var = tk.IntVar(value=int(bridge.settings.get("music_conversion_max_duration", 120)))
    def _on_music_conv_setting_changed(*_: Any) -> None:
        try:
            val = max(10, min(600, int(music_conv_dur_setting_var.get())))
        except Exception:
            val = 120
        mtrans_conv_dur_var.set(val)
        bridge.update_setting("music_conversion_max_duration", val)
        set_status(f"Default Music Conversion Max set to {val}s")
    ttk.Spinbox(dur_setting_row, from_=10, to=600, increment=10, textvariable=music_conv_dur_setting_var, width=6, command=_on_music_conv_setting_changed).pack(side="left", padx=4)

    legato_setting_row = ttk.Frame(p_set, style="Card.TFrame")
    legato_setting_row.pack(fill="x", pady=3)
    ttk.Label(legato_setting_row, text="Legato Merge Gap (ms):", style="Card.TLabel").pack(side="left", padx=(0, 4))
    legato_gap_setting_var = tk.IntVar(value=int(bridge.settings.get("legato_gap_ms", 80)))
    def _on_legato_gap_setting_changed(*_: Any) -> None:
        try:
            val = max(0, min(300, int(legato_gap_setting_var.get())))
        except Exception:
            val = 80
        mtrans_legato_gap_var.set(val)
        bridge.update_setting("legato_gap_ms", val)
        set_status(f"Legato Merge Gap set to {val}ms")
    ttk.Spinbox(legato_setting_row, from_=0, to=300, increment=5, textvariable=legato_gap_setting_var, width=6, command=_on_legato_gap_setting_changed).pack(side="left", padx=4)

    ttk.Label(legato_setting_row, text="Min Blip Filter (ms):", style="Card.TLabel").pack(side="left", padx=(10, 4))
    min_blip_setting_var = tk.IntVar(value=int(bridge.settings.get("min_blip_duration_ms", 30)))
    def _on_min_blip_setting_changed(*_: Any) -> None:
        try:
            val = max(0, min(200, int(min_blip_setting_var.get())))
        except Exception:
            val = 30
        mtrans_min_blip_var.set(val)
        bridge.update_setting("min_blip_duration_ms", val)
        set_status(f"Min Blip Filter set to {val}ms")
    ttk.Spinbox(legato_setting_row, from_=0, to=200, increment=5, textvariable=min_blip_setting_var, width=6, command=_on_min_blip_setting_changed).pack(side="left", padx=4)

    tk_shortcut_row = ttk.Frame(p_set, style="Card.TFrame")
    tk_shortcut_row.pack(fill="x", pady=4)
    tk_shortcut_status_var = tk.StringVar(
        value=(
            "Desktop shortcut active."
            if shortcut_exists(getattr(app, "root_dir", BASE_DIR))
            else "No desktop shortcut detected."
        )
    )

    def _on_tk_create_shortcut() -> None:
        r_dir = getattr(app, "root_dir", BASE_DIR)
        if shortcut_exists(r_dir):
            msg = "Desktop shortcut already exists and points to current launch.py."
            tk_shortcut_status_var.set(msg)
            append_log(f"\n[SHORTCUT] {msg}\n")
            set_status(msg)
            return
        res = create_shortcut(r_dir)
        bridge.update_setting("shortcut_prompted", True)
        msg = str(res.get("message") or ("Desktop shortcut created." if res.get("ok") else "Shortcut failed."))
        tk_shortcut_status_var.set(msg)
        append_log(f"\n[SHORTCUT] {msg}\n")
        set_status(msg)

    ttk.Button(
        tk_shortcut_row,
        text="Create Desktop Shortcut",
        style="Secondary.TButton",
        command=_on_tk_create_shortcut,
    ).pack(side="left", padx=(0, 8))
    ttk.Label(tk_shortcut_row, textvariable=tk_shortcut_status_var, style="Muted.TLabel").pack(side="left")

    retro_set_frame = ttk.Frame(p_set, style="Card.TFrame", padding=6)
    retro_set_frame.pack(fill="x", pady=4)
    ttk.Label(
        retro_set_frame,
        text="Supported Games & Retro Hardware Emulation:",
        style="Card.TLabel",
        font=("Sans", 9, "bold"),
    ).pack(anchor="w", pady=(0, 3))
    for rg_key, rg_desc in retro_game_defs:
        rg_var = tk.BooleanVar(value=bool(bridge.settings.get(rg_key, True)))
        s_vars[rg_key] = rg_var

        def _on_rg_toggle(k: str = rg_key, v: tk.BooleanVar = rg_var) -> None:
            bridge.update_setting(k, v.get())
            set_status(f"Supported Games setting '{k}' = {v.get()}")

        ttk.Checkbutton(retro_set_frame, text=rg_desc, variable=rg_var, command=_on_rg_toggle).pack(anchor="w", pady=1)

    ttk.Label(dev_frame, text="Developer Fault Simulation Switches:", style="Card.TLabel", font=("Sans", 9, "bold")).pack(anchor="w", pady=(0, 4))
    for d_key, d_desc in dev_defs:
        d_var = tk.BooleanVar(value=bridge.settings.get(d_key, False))
        s_vars[d_key] = d_var

        def _on_dev_toggle(k: str = d_key, v: tk.BooleanVar = d_var) -> None:
            bridge.update_setting(k, v.get())
            apply_settings_to_ui(trigger_diag=v.get())
            set_status(f"Developer simulation '{k}' = {v.get()}")

        ttk.Checkbutton(dev_frame, text=d_desc, variable=d_var, command=_on_dev_toggle).pack(anchor="w", pady=2)

    def _tk_list_sel(key: str, lb: Any) -> str:
        items = state_files.get(key, [])
        sel = lb.curselection()
        if sel and 0 <= sel[0] < len(items):
            return items[sel[0]]
        return items[0] if items else ""

    def _tk_open_folder(folder_path: str, label: str = "folder") -> None:
        ok, detail = open_in_file_manager(folder_path, create_dir=True)
        if ok:
            set_status(f"Opened {label}: {detail}")
        else:
            set_status(f"Could not open {label}: {detail}")

    def _tk_report_io_error(title: str, msg: str, *, show_dialog: bool = False) -> None:
        set_status(msg)
        append_log(f"\n[ERROR] {msg}\n")
        if show_dialog:
            try:
                messagebox.showerror(title, msg, parent=root)
            except Exception:
                pass

    def _tk_import_packet(
        title: str,
        *,
        dest_dir: Optional[str] = None,
        convert_root: Optional[str] = None,
        allowed_subdirs: Optional[Sequence[str]] = None,
        routed_exts: Optional[Dict[Sequence[str], str]] = None,
        filters: Optional[Sequence[Tuple[str, Sequence[str]]]] = None,
    ) -> None:
        def _after(copied: List[str], errors: List[Tuple[str, str]]) -> None:
            try:
                refresh_lists()
                if copied:
                    names = ", ".join(os.path.basename(p) for p in copied)
                    append_log(f"\n[IMPORT] Added {len(copied)} file(s): {names}\n")
                    set_status(f"Imported {len(copied)} file(s): {names}")
                elif errors:
                    _tk_report_io_error("Import Failed", f"Import failed: {errors[0][1]}")
            except Exception as exc:
                _tk_report_io_error("Import Error", f"{title} refresh failed: {exc}", show_dialog=True)

        run_tk_packet_import_flow(
            root,
            title=title,
            dest_dir=dest_dir,
            convert_root=convert_root,
            allowed_subdirs=allowed_subdirs,
            routed_exts=routed_exts,
            filters=filters,
            multiple=True,
            on_done=_after,
            on_error=lambda err: _tk_report_io_error("Import Error", err, show_dialog=True),
        )

    def _tk_export_packet(
        title: str,
        src_path: str,
        *,
        clean_nbsc_name: bool = True,
        filters: Optional[Sequence[Tuple[str, Sequence[str]]]] = None,
        empty_msg: str = "No output file selected or found to export.",
    ) -> None:
        if not src_path or not os.path.isfile(src_path):
            set_status(empty_msg)
            return
        open_tk_export_dialog(
            root,
            src_path=src_path,
            title=title,
            clean_nbsc_name=clean_nbsc_name,
            filters=filters,
            on_exported=lambda dst: (
                append_log(f"\n[EXPORT] Saved -> {dst}\n"),
                set_status(f"Exported -> {dst}"),
            ),
            on_error=lambda err: _tk_report_io_error("Export Error", f"Export failed: {err}", show_dialog=True),
        )

    def _find_tk_music_midi() -> str:
        sel_src = _tk_list_sel("modern_audio", mtrans_audio_list)
        search_m = [app.cassette_music_dir, app.export_music_dir, app.converted_dir, app.convert_music_dir]
        if sel_src:
            stem = os.path.splitext(os.path.basename(sel_src))[0]
            if stem:
                matched = find_latest_file_in_dirs(search_m, (".mid", ".midi"), contains_any=(stem,))
                if matched:
                    return matched
        return find_latest_file_in_dirs(search_m, (".mid", ".midi")) or ""

    def _find_tk_music_wav() -> str:
        sel_sid = _tk_list_sel("sid_files", mtrans_sid_list)
        search_w = [app.export_music_dir, app.cassette_music_dir, app.export_dir]
        if sel_sid:
            stem = os.path.splitext(os.path.basename(sel_sid))[0]
            if stem:
                matched = find_latest_file_in_dirs(search_w, (".wav",), contains_any=(stem,))
                if matched:
                    return matched
        return find_latest_file_in_dirs(search_w, (".wav",)) or ""

    def _tk_confirm_and_encode_to_disc(label: str, launch_fn: Callable[[Any], None]) -> None:
        from tkinter import messagebox as _tk_mb
        from Reely_Core.ui.gui_optical_disc import _probe_drive_and_media

        dev = str(bridge.settings.get("cd_device", "") or "").strip()
        be_key = str(bridge.settings.get("cd_burner_backend", "auto") or "auto")
        spd = int(bridge.settings.get("cd_write_speed", 4) or 4)
        settle = int(bridge.settings.get("cd_burn_settle_sec", 10) or 10)
        _drives, media = _probe_drive_and_media(dev)
        rw_note = ""
        rw_blank = False
        if media and media.get("needs_blank"):
            rw_blank = True
            rw_note = f"\n\n[!] Disc in drive is not blank ({media.get('disc_type')}). Quick-blanking will be required."
        ok = bool(_tk_mb.askyesno(
            "Confirm Encode to Optical Disc",
            f"Encode '{label}' -> Data & Archival WAV, wait {settle}s for OS settle, "
            f"and burn via '{be_key}' @ {spd}x ({dev or 'Auto-detect'})?{rw_note}",
        ))
        if not ok:
            return
        blank_ok = False
        if rw_blank:
            blank_ok = bool(_tk_mb.askyesno(
                "Confirm CD-RW Quick Blank",
                "Erase existing tracks on the CD-RW before burning?",
            ))
            if not blank_ok:
                set_status("CD-RW blanking not confirmed — Encode to Disc cancelled.")
                return
        tkt = bridge.register_encode_ticket("archival", label)
        launch_fn(tkt)
        bridge.queue_optical_burn(
            [{"ticket": tkt, "label": label, "category": "archival"}],
            category="archival",
            blank_rw_confirmed=blank_ok,
        )

    def _on_tk_txt_encode_to_disc() -> None:
        raw_t = txt_input_box.get("1.0", "end").strip()
        sel_tf = _tk_list_sel("text_files", txt_file_list)
        if not raw_t and not sel_tf:
            set_status("Enter text or select a .txt/.md file before Encode to Disc.")
            return
        lbl = os.path.basename(sel_tf) if (not raw_t and sel_tf) else (txt_doc_var.get().strip() or "offline_note.txt")
        _tk_confirm_and_encode_to_disc(
            lbl,
            lambda tkt: bridge.encode_text_blocks(
                txt_input_box.get("1.0", "end") if raw_t else "",
                "" if raw_t else sel_tf,
                txt_doc_var.get(),
                prof_var.get(),
                txt_blk_var.get(),
                voice_var.get(),
                out_cb=set_tk_text_console,
                ticket=tkt,
            ),
        )

    # Buttons for Page 1: Text & Data Storage
    txt_btn_ribbon = _make_tk_ribbon(p_txt)
    ttk.Button(
        txt_btn_ribbon, text="Encode Text Box -> FSK WAV",
        command=lambda: bridge.encode_text_blocks(
            txt_input_box.get("1.0", "end"),
            "",
            txt_doc_var.get(),
            prof_var.get(),
            txt_blk_var.get(),
            voice_var.get(),
            out_cb=set_tk_text_console,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        txt_btn_ribbon, text="Encode Selected .txt/.md -> FSK WAV",
        style="Secondary.TButton",
        command=lambda: bridge.encode_text_blocks(
            "",
            _tk_list_sel("text_files", txt_file_list),
            txt_doc_var.get(),
            prof_var.get(),
            txt_blk_var.get(),
            voice_var.get(),
            out_cb=set_tk_text_console,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        txt_btn_ribbon, text="Decode Selected WAV -> Console",
        command=lambda: bridge.decode_wav_to_text_console(
            _tk_list_sel("text_wavs", txt_wav_list),
            prof_var.get(),
            out_cb=set_tk_text_console,
        )
    ).pack(side="left", padx=(0, 6))
    tk_btn_txt_disc = ttk.Button(
        txt_btn_ribbon, text="Encode to Disc", style="Secondary.TButton",
        command=_on_tk_txt_encode_to_disc,
    )
    tk_optical_shortcuts.append(tk_btn_txt_disc)

    txt_io_ribbon = _make_tk_ribbon(p_txt, pad_top=4)
    ttk.Button(
        txt_io_ribbon, text="Import Text / WAV...", style="Secondary.TButton",
        command=lambda: _tk_import_packet(
            "Import Text or FSK Cassette WAV (Data_Archival)",
            dest_dir=app.cassette_text_dir,
            routed_exts={(".wav",): app.received_dir},
            filters=[("Text & Cassette WAV", ["*.txt", "*.md", "*.json", "*.csv", "*.log", "*.wav"])],
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        txt_io_ribbon, text="Export Text / WAV...", style="Secondary.TButton",
        command=lambda: _tk_export_packet(
            "Export FSK WAV or Text File (Data_Archival)",
            (
                _tk_list_sel("text_wavs", txt_wav_list)
                or _tk_list_sel("text_files", txt_file_list)
                or find_latest_file_in_dirs(
                    [app.export_loop_dir, app.cassette_text_dir, app.export_dir],
                    (".wav", ".txt", ".md"),
                )
                or ""
            ),
            empty_msg="No FSK WAV or text file selected/found to export.",
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        txt_io_ribbon, text="Refresh Convert/", style="Secondary.TButton",
        command=lambda: (refresh_lists(), set_status("Refreshed Text & Data Storage lists.")),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        txt_io_ribbon, text="Open Output Folder", style="Secondary.TButton",
        command=lambda: _tk_open_folder(app.cassette_text_dir, "Formatted/Text/"),
    ).pack(side="left")

    # Buttons for Page 2: Mystery Cassette Inspection Sandbox
    sand_ribbon_1 = _make_tk_ribbon(p_sand)
    ttk.Button(
        sand_ribbon_1, text="1. Load & Inspect Cassette WAV Header",
        command=lambda: bridge.sandbox_inspect_wav(
            _tk_list_sel("text_wavs", sand_wav_list),
            prof_var.get(),
            out_cb=set_tk_sandbox_report,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        sand_ribbon_1, text="Import WAV...", style="Secondary.TButton",
        command=lambda: _tk_import_packet(
            "Import Cassette WAV into Mystery Sandbox",
            dest_dir=app.received_dir,
            filters=[("Cassette WAV", ["*.wav", "*.nbsc_plus", "*.vbi", "*.split"])],
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        sand_ribbon_1, text="Export Inspected WAV...", style="Secondary.TButton",
        command=lambda: _tk_export_packet(
            "Export Inspected Cassette WAV",
            _tk_list_sel("text_wavs", sand_wav_list)
            or find_latest_file_in_dirs([app.received_dir, app.export_dir], (".wav",))
            or "",
            filters=[("WAV Audio", ["*.wav"])],
            empty_msg="No cassette WAV selected/found to export.",
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        sand_ribbon_1, text="Refresh", style="Secondary.TButton",
        command=lambda: (refresh_lists(), set_status("Refreshed Sandbox WAV list.")),
    ).pack(side="left")
    sand_ribbon_2 = _make_tk_ribbon(p_sand, pad_top=4)
    ttk.Button(
        sand_ribbon_2, text="Confirm: Parse Text", style="Secondary.TButton",
        command=lambda: bridge.sandbox_confirm_action("parse_text", out_cb=set_tk_sandbox_report),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        sand_ribbon_2, text="Confirm: Play SID", style="Secondary.TButton",
        command=lambda: bridge.sandbox_confirm_action("play_sid", out_cb=set_tk_sandbox_report),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        sand_ribbon_2, text="Confirm: Extract Files", style="Secondary.TButton",
        command=lambda: bridge.sandbox_confirm_action("extract_files", out_cb=set_tk_sandbox_report),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        sand_ribbon_2, text="Confirm: Boot Game", style="Secondary.TButton",
        command=lambda: bridge.sandbox_confirm_action("boot_legacy_game", out_cb=set_tk_sandbox_report),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        sand_ribbon_2, text="Confirm: Decode NBSC", style="Secondary.TButton",
        command=lambda: bridge.sandbox_confirm_action("decode_nbsc_video", out_cb=set_tk_sandbox_report),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        sand_ribbon_2, text="Confirm: Play Retro Tape", style="Secondary.TButton",
        command=lambda: bridge.sandbox_confirm_action("play_retro_cassette", out_cb=set_tk_sandbox_report),
    ).pack(side="left")

    # Buttons for Page 3: Music Translator (Strictly Segregated Modern MIDI vs Retro SID Blocks)
    tk.Frame(p_mtrans, bg="#2c161b", height=1).pack(fill="x", pady=(6, 6))
    mtrans_blocks_row = ttk.Frame(p_mtrans, style="Card.TFrame")
    mtrans_blocks_row.pack(fill="x", pady=(0, 4))

    mtrans_modern_blk = tk.Frame(
        mtrans_blocks_row, bg="#101014", highlightbackground="#4b1d24", highlightthickness=1, padx=8, pady=6
    )
    mtrans_modern_blk.pack(side="left", fill="y", padx=(0, 6))
    tk.Label(
        mtrans_modern_blk, text="BLOCK 1: MODERN (MIDI)", bg="#101014", fg="#fca5a5", font=("Sans", 8, "bold")
    ).pack(anchor="w", pady=(0, 4))
    mtrans_modern_btns = tk.Frame(mtrans_modern_blk, bg="#101014")
    mtrans_modern_btns.pack(anchor="w")
    ttk.Button(
        mtrans_modern_btns, text="Extract Audio -> MIDI", style="Secondary.TButton",
        command=lambda: bridge.extract_audio_to_midi_only(
            _tk_list_sel("modern_audio", mtrans_audio_list),
            title=mtrans_title_var.get(),
            max_dur_sec=float(mtrans_conv_dur_var.get()),
            stress_mode=mtrans_stress_var.get(),
            legato_gap_ms=float(mtrans_legato_gap_var.get()),
            min_blip_ms=float(mtrans_min_blip_var.get()),
            omni_mode=mtrans_omni_var.get(),
            out_cb=set_tk_mtrans_log,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        mtrans_modern_btns, text="Export .mid...", style="Secondary.TButton",
        command=lambda: _tk_export_packet(
            "Export Extracted MIDI (.mid)",
            _find_tk_music_midi(),
            clean_nbsc_name=False,
            filters=[("MIDI Sequence", ["*.mid", "*.midi"])],
            empty_msg="No extracted .mid file found in Formatted/Music/ or Export/Music/.",
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Checkbutton(
        mtrans_modern_btns,
        text="Keep Extracted MIDI",
        style="Sub.TCheckbutton",
        variable=mtrans_keep_midi_var,
        command=lambda: bridge.update_setting("keep_extracted_midi", mtrans_keep_midi_var.get()),
    ).pack(side="left")

    # Distinct Vertical Separator between Modern MIDI & Retro C64 SID
    tk.Frame(mtrans_blocks_row, bg="#b91c1c", width=2).pack(side="left", fill="y", padx=4, pady=2)

    mtrans_retro_blk = tk.Frame(
        mtrans_blocks_row, bg="#120d10", highlightbackground="#7f1d1d", highlightthickness=1, padx=8, pady=6
    )
    mtrans_retro_blk.pack(side="left", fill="both", expand=True, padx=(6, 0))
    tk.Label(
        mtrans_retro_blk, text="BLOCK 2: RETRO (C64 3-VOICE SID)", bg="#120d10", fg="#fca5a5", font=("Sans", 8, "bold")
    ).pack(anchor="w", pady=(0, 4))
    mtrans_retro_btns = tk.Frame(mtrans_retro_blk, bg="#120d10")
    mtrans_retro_btns.pack(anchor="w")
    ttk.Button(
        mtrans_retro_btns, text="Convert to 3-Voice .sid",
        command=lambda: bridge.translate_modern_music_to_sid(
            _tk_list_sel("modern_audio", mtrans_audio_list),
            title=mtrans_title_var.get(),
            max_dur_sec=float(mtrans_conv_dur_var.get()),
            playback_dur_sec=float(mtrans_play_dur_var.get()),
            play_after=True,
            stress_mode=mtrans_stress_var.get(),
            keep_midi=mtrans_keep_midi_var.get(),
            legato_gap_ms=float(mtrans_legato_gap_var.get()),
            min_blip_ms=float(mtrans_min_blip_var.get()),
            omni_mode=mtrans_omni_var.get(),
            out_cb=set_tk_mtrans_log,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        mtrans_retro_btns, text="Play .sid", style="Secondary.TButton",
        command=lambda: bridge.play_sid_internally(
            _tk_list_sel("sid_files", mtrans_sid_list),
            duration_sec=float(mtrans_play_dur_var.get()),
            stress_mode=mtrans_stress_var.get(),
            out_cb=set_tk_mtrans_log,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        mtrans_retro_btns, text="Stop", style="Secondary.TButton",
        command=bridge.stop_audio_playback
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        mtrans_retro_btns, text="Encode to Tape", style="Secondary.TButton",
        command=lambda: bridge.encode_retro_game(
            _tk_list_sel("sid_files", mtrans_sid_list),
            prof_var.get(),
            voice_var.get(),
            report_cb=set_tk_mtrans_log,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        mtrans_retro_btns, text="Export .prg", style="Secondary.TButton",
        command=lambda: bridge.export_sid_to_prg(
            _tk_list_sel("sid_files", mtrans_sid_list),
            out_cb=set_tk_mtrans_log,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        mtrans_retro_btns, text="Export .sid...", style="Secondary.TButton",
        command=lambda: _tk_export_packet(
            "Export 3-Voice C64 SID (.sid)",
            _tk_list_sel("sid_files", mtrans_sid_list)
            or find_latest_file_in_dirs([app.cassette_music_dir, app.export_music_dir], (".sid",))
            or "",
            clean_nbsc_name=False,
            filters=[("C64 SID Tune", ["*.sid"])],
            empty_msg="No .sid tune selected or found in Formatted/Music/.",
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        mtrans_retro_btns, text="Export .wav...", style="Secondary.TButton",
        command=lambda: _tk_export_packet(
            "Export Rendered / Cassette Audio (.wav)",
            _find_tk_music_wav(),
            filters=[("WAV Audio", ["*.wav"])],
            empty_msg="No rendered or cassette .wav file found for Music Translator.",
        ),
    ).pack(side="left")

    conv_ribbon = _make_tk_ribbon(p_conv)
    ttk.Button(
        conv_ribbon, text="Convert Selected -> Cassette WAV",
        command=lambda: bridge.encode_files(
            [state_files["to_convert"][i] for i in conv_list.curselection()],
            prof_var.get(), voice_var.get(), out_wav_var.get()
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        conv_ribbon, text="Bulk Convert ALL Files", style="Secondary.TButton",
        command=lambda: bridge.encode_files(
            list(state_files["to_convert"]), prof_var.get(), voice_var.get(), out_wav_var.get()
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        conv_ribbon, text="Import Files...", style="Secondary.TButton",
        command=lambda: _tk_import_packet(
            "Import Files to Bulk Tape Archive (Convert/)",
            dest_dir=app.to_convert_dir,
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        conv_ribbon, text="Export Archive WAV...", style="Secondary.TButton",
        command=lambda: _tk_export_packet(
            "Export Bulk Archive Tape WAV",
            find_latest_file_in_dirs([app.export_loop_dir, app.export_dir], (".wav",)) or "",
            empty_msg="No encoded archive WAV found in Export/Loop_folder/ or Export/.",
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        conv_ribbon, text="Refresh Convert/", style="Secondary.TButton",
        command=lambda: (refresh_lists(), set_status("Refreshed Convert/ file list.")),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        conv_ribbon, text="Open Output Folder", style="Secondary.TButton",
        command=lambda: _tk_open_folder(app.export_dir, "Export/"),
    ).pack(side="left", padx=(0, 6))

    def _on_tk_conv_encode_to_disc() -> None:
        sel_files = [state_files["to_convert"][i] for i in conv_list.curselection()]
        if not sel_files:
            set_status("Select at least one file from 'Convert/' before Encode to Disc.")
            return
        lbl = os.path.basename(sel_files[0]) if len(sel_files) == 1 else f"{len(sel_files)} archive files"
        _tk_confirm_and_encode_to_disc(
            lbl,
            lambda tkt: bridge.encode_files(
                sel_files,
                prof_var.get(),
                voice_var.get(),
                out_wav_var.get(),
                ticket=tkt,
            ),
        )

    tk_btn_conv_disc = ttk.Button(
        conv_ribbon, text="Encode to Disc", style="Secondary.TButton",
        command=_on_tk_conv_encode_to_disc,
    )
    tk_optical_shortcuts.append(tk_btn_conv_disc)

    crush_ribbon = _make_tk_ribbon(p_crush)
    ttk.Button(
        crush_ribbon, text="Crush Video (10-Stage)",
        command=lambda: bridge.crush_video(
            _tk_list_sel("videos", vid_list),
            prof_var.get(), force_monochrome=False
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        crush_ribbon, text="Monochrome Video (B&W)", style="Secondary.TButton",
        command=lambda: bridge.crush_video(
            _tk_list_sel("videos", vid_list),
            prof_var.get(), force_monochrome=True
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        crush_ribbon, text="Simplify Image (.jpg)", style="Secondary.TButton",
        command=lambda: bridge.convert_image_file(
            _tk_list_sel("images", img_list),
            prof_var.get(), force_convert=True
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        crush_ribbon, text="Export Crushed Output...", style="Secondary.TButton",
        command=lambda: _tk_export_packet(
            "Export Crushed Video / Image / Archive WAV",
            find_latest_file_in_dirs(
                [app.converted_dir, getattr(app, "formatted_video_dir", ""), getattr(app, "formatted_images_dir", ""), getattr(app, "export_videos_dir", ""), app.export_dir],
                (".mp4", ".jpg", ".jpeg", ".png", ".wav"),
            )
            or "",
            clean_nbsc_name=False,
            empty_msg="No crushed video, image, or WAV output found to export.",
        ),
    ).pack(side="left")

    games_ribbon = _make_tk_ribbon(p_games)
    ttk.Button(
        games_ribbon, text="Inspect Hardware", style="Secondary.TButton",
        command=lambda: bridge.inspect_retro_game(
            _tk_list_sel("retro", retro_list),
            prof_var.get(),
            report_cb=set_tk_retro_report,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        games_ribbon, text="Emulate / Play Game",
        command=lambda: bridge.emulate_retro_game(
            _tk_list_sel("retro", retro_list),
            duration_sec=8.0,
            report_cb=set_tk_retro_report,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        games_ribbon, text="Encode Game -> WAV", style="Secondary.TButton",
        command=lambda: bridge.encode_retro_game(
            _tk_list_sel("retro", retro_list),
            prof_var.get(),
            voice_var.get(),
            report_cb=set_tk_retro_report,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        games_ribbon, text="Inspect Tape WAV in Sandbox", style="Secondary.TButton",
        command=lambda: bridge.load_and_emulate_from_tape(
            _tk_list_sel("rx", rx_list),
            prof_var.get(),
            duration_sec=8.0,
            report_cb=set_tk_retro_report,
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        games_ribbon, text="Import Retro / WAV...", style="Secondary.TButton",
        command=lambda: _tk_import_packet(
            "Import Retro Binary / Game or Cassette WAV",
            dest_dir=app.cassette_games_dir,
            routed_exts={(".wav",): app.received_dir},
            filters=[("Retro Binaries & Cassette WAV", ["*.prg", "*.sid", "*.d64", "*.t64", "*.tap", "*.rom", "*.bin", "*.wav"])],
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        games_ribbon, text="Export Retro File...", style="Secondary.TButton",
        command=lambda: _tk_export_packet(
            "Export Retro Binary or Cassette File",
            (
                _tk_list_sel("retro", retro_list)
                or _tk_list_sel("rx", rx_list)
                or find_latest_file_in_dirs([app.cassette_games_dir, app.export_dir])
                or ""
            ),
            empty_msg="No retro binary or tape file selected to export.",
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        games_ribbon, text="Refresh", style="Secondary.TButton",
        command=lambda: (refresh_lists(), set_status("Refreshed Retro Games list.")),
    ).pack(side="left")

    play_ribbon = _make_tk_ribbon(p_play)
    ttk.Button(
        play_ribbon, text="Play Selected WAV to Deck (5s Countdown)",
        command=lambda: bridge.play_audio(
            state_files["export"][exp_list.curselection()[0]] if exp_list.curselection() else "", 5
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        play_ribbon, text="Refresh Export/", style="Secondary.TButton",
        command=lambda: (refresh_lists(), set_status("Refreshed Export/ WAV list.")),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        play_ribbon, text="Open Export Folder", style="Secondary.TButton",
        command=lambda: _tk_open_folder(app.export_dir, "Export/"),
    ).pack(side="left")

    _tk_snack_cache: Dict[str, Any] = {"visible": False, "locked": None, "live_nbsc": None}

    def _on_tk_snack_click(_ev: Optional[Any] = None) -> None:
        show_page("nbsc_live" if _tk_snack_cache.get("live_nbsc") else "record")

    for _sw in (tk_dcd_snackbar, tk_dcd_snack_badge, tk_dcd_snack_lbl, tk_dcd_snack_hint):
        _sw.bind("<Button-1>", _on_tk_snack_click)

    def _dispatch_tk(fn: Callable[[], None]) -> None:
        if not _tk_alive["ok"]:
            return
        def _guarded() -> None:
            if not _tk_alive["ok"]:
                return
            try:
                if root.winfo_exists():
                    fn()
            except Exception:
                pass
        if _tk_alive["ok"]:
            ui_queue.put(_guarded)

    def _sync_tk_snackbar(visible: bool, locked: bool = False, text: str = "", live_nbsc: bool = False) -> None:
        if not visible:
            if _tk_snack_cache["visible"]:
                try:
                    tk_dcd_snackbar.pack_forget()
                except Exception:
                    pass
                _tk_snack_cache["visible"] = False
                _tk_snack_cache["locked"] = None
                _tk_snack_cache["live_nbsc"] = None
            return
        if _tk_snack_cache["locked"] != locked or _tk_snack_cache["live_nbsc"] != live_nbsc or not _tk_snack_cache["visible"]:
            bg_c = "#5f1217" if locked else "#1d0b10"
            bd_c = "#ea580c" if locked else "#b91c1c"
            badge_bg = "#ea580c" if locked else "#b91c1c"
            badge_txt = " LIVE NBSC+ VIDEO " if live_nbsc else (" CARRIER LOCKED " if locked else " DCD ARMED ")
            tk_dcd_snackbar.configure(bg=bg_c, highlightbackground=bd_c)
            tk_dcd_snack_badge.configure(text=badge_txt, bg=badge_bg)
            tk_dcd_snack_lbl.configure(bg=bg_c)
            tk_dcd_snack_hint.configure(
                bg=bg_c,
                text="Open Media > Live NBSC+ Video ->" if live_nbsc else "Open Tape Transport > Record ->",
            )
            _tk_snack_cache["locked"] = locked
            _tk_snack_cache["live_nbsc"] = bool(live_nbsc)
        if text:
            tk_dcd_snackbar_var.set(text)
        if not _tk_snack_cache["visible"]:
            try:
                tk_dcd_snackbar.pack(side="bottom", fill="x", before=status_frame)
                _tk_snack_cache["visible"] = True
            except Exception:
                pass

    def _on_tk_dcd_status(snap: Dict[str, Any]) -> None:
        def _do() -> None:
            st = snap.get("state", "STOPPED")
            hz = snap.get("peak_hz", 0.0)
            db = snap.get("rms_db", -96.0)
            buf = snap.get("buffered_sec", 0.0)
            std = snap.get("standard", "")
            cap = snap.get("captured_sec", 0.0)
            sig_warn = snap.get("signal_warning", "")
            tail_rem = snap.get("tail_countdown_sec", None)
            live_nbsc = bool(snap.get("live_nbsc_verified", False))
            live_lbl = str(snap.get("live_nbsc_label", ""))
            tk_dcd_telemetry_var.set(
                f"State: {st} | Buf: {buf:.1f}s/5.0s | Cap: {cap:.1f}s | Peak: {hz:.0f} Hz ({db:.1f} dBFS) | {std}"
            )
            _redraw_tk_vis(
                snap.get("waveform_pts", [0.0] * 48),
                snap.get("spectrum_bars", [0.0] * 24),
                locked=(st == "CARRIER_LOCKED"),
                monitoring=(st in ("LISTENING", "MONITORING")),
                peak_hz=hz,
                rms_db=db,
            )
            if sig_warn:
                tk_dcd_warn_var.set(sig_warn)
                if st == "CARRIER_LOCKED":
                    w_bg = "#3f220e" if tail_rem is not None else "#4a1214"
                    w_fg = "#fde68a" if tail_rem is not None else "#fed7aa"
                else:
                    w_bg = "#1d1216"
                    w_fg = "#fca5a5"
                tk_dcd_warn_lbl.configure(bg=w_bg, fg=w_fg)
            else:
                tk_dcd_warn_var.set("Standby -- Arm DCD or Live Scope to monitor incoming cassette audio.")
                tk_dcd_warn_lbl.configure(bg="#141418", fg=FG_MUTED)

            if st == "CARRIER_LOCKED":
                tk_dcd_badge.configure(text=f"DCD: LOCKED {hz:.0f}Hz", bg="#b91c1c", fg="#ffffff")
                tk_btn_dcd_finish.configure(state="normal")
                _sync_tk_snackbar(
                    True,
                    locked=True,
                    text=(
                        f"LIVE NBSC ({live_lbl}) -- Streaming frames ({cap:.1f}s)"
                        if live_nbsc
                        else (sig_warn or f"CARRIER LOCKED ({hz:.0f} Hz | {std}) -- Streaming tape data ({cap:.1f}s)")
                    ),
                    live_nbsc=live_nbsc,
                )
            elif st in ("LISTENING", "DECODING", "MONITORING"):
                tk_dcd_badge.configure(text=f"DCD: {st}", bg="#2b1216", fg="#fca5a5")
                tk_btn_dcd_finish.configure(state="disabled")
                if st == "MONITORING":
                    lbl_prefix = "Live Audio Scope (Monitor Only)"
                elif st == "DECODING":
                    lbl_prefix = "DCD Decoding Captured Signal"
                else:
                    lbl_prefix = "DCD Armed: Listening for pilot tone"
                _sync_tk_snackbar(
                    True,
                    locked=False,
                    text=f"{lbl_prefix}... | Buffer {buf:.1f}s / 5.0s | Peak {hz:.0f} Hz ({db:.1f} dBFS)",
                    live_nbsc=False,
                )
            else:
                tk_dcd_badge.configure(text="DCD: OFF", bg="#141418", fg=FG_MUTED)
                tk_btn_dcd_finish.configure(state="disabled")
                _sync_tk_snackbar(False)
        _dispatch_tk(_do)

    def _toggle_tk_dcd() -> None:
        if bridge.is_squelch_running():
            bridge.stop_squelch_daemon(flush_locked=True, blocking=False)
            tk_dcd_btn_var.set("Arm Auto-Decode Squelch (DCD)")
            tk_live_ui["set_dcd_button_armed"](False)
            tk_dcd_badge.configure(text="DCD: OFF", bg="#141418", fg=FG_MUTED)
            tk_btn_dcd_finish.configure(state="disabled")
            _sync_tk_snackbar(False)
        else:
            mon_only = bool(tk_dcd_monitor_var.get())
            tk_dcd_btn_var.set("Starting Scope..." if mon_only else "Arming DCD...")
            bridge.start_squelch_daemon(
                profile_key=prof_var.get(),
                dcd_status_cb=_on_tk_dcd_status,
                dcd_result_cb=lambda r: _dispatch_tk(lambda: tk_dcd_info_var.set(r.get("summary", ""))),
                enable_loopback=bool(tk_dcd_loopback_var.get()),
                monitor_only=mon_only,
                enable_audio_cue=bool(tk_dcd_cue_var.get()),
                auto_play_retro=bool(tk_dcd_retro_play_var.get()),
                live_video_callback=None if mon_only else tk_live_ui["on_dcd_live_event"],
                live_buffer_mode=tk_live_ui["controller"].buffer_mode,
                on_started_cb=lambda ok: _dispatch_tk(
                    lambda: (
                        tk_dcd_btn_var.set(
                            ("Stop Live Scope" if mon_only else "Disarm Auto-Decode Squelch (DCD)")
                            if ok
                            else "Arm Auto-Decode Squelch (DCD)"
                        ),
                        tk_live_ui["set_dcd_button_armed"](bool(ok)),
                        _sync_tk_snackbar(
                            ok,
                            locked=False,
                            text=("Live Scope Active (Monitor Only)" if mon_only else "DCD Armed: Listening for pilot tone...") if ok else "",
                        ),
                    )
                ),
            )

    def _abort_tk_dcd() -> None:
        bridge.force_abort_squelch()
        tk_dcd_btn_var.set("Arm Auto-Decode Squelch (DCD)")
        tk_live_ui["set_dcd_button_armed"](False)
        tk_dcd_badge.configure(text="DCD: OFF", bg="#141418", fg=FG_MUTED)
        tk_btn_dcd_finish.configure(state="disabled")
        tk_dcd_warn_var.set("ABORTED / RESET -- Stream closed safely (no decode).")
        tk_dcd_warn_lbl.configure(bg="#141418", fg="#fca5a5")
        _redraw_tk_vis([0.0] * 48, [0.0] * 24)
        _sync_tk_snackbar(False)

    tk_reg = getattr(app, "packet_registry", None)
    tk_dash_ui = _safe_build_tk_page(
        "dashboard",
        pages["dashboard"],
        lambda: build_tk_dashboard_page(
            app=app,
            parent_page=pages["dashboard"],
            load_tk_icon=load_tk_icon,
            get_asset_icon_path=get_asset_icon_path,
            show_page=show_page,
            set_status=set_status,
            initial_edition_name=(tk_reg.edition_name if tk_reg is not None else "Reely"),
            is_dest_locked=(lambda k: bool(tk_reg.is_view_locked(k))) if tk_reg is not None else None,
            bg_card=BG_CARD,
            fg_main=FG_MAIN,
            fg_muted=FG_MUTED,
            accent=ACCENT,
            ui_font=TK_UI_FONT,
        ),
        bg_card=BG_CARD,
        append_log=append_log,
    )
    tk_dash_holder["ui"] = tk_dash_ui

    if tk_reg is None or tk_reg.is_active("NBSC_Plus"):
        def _build_vid_enc() -> Any:
            from Reely_Core.ui.gui_video_encoding import build_tk_video_encoding_page
            return build_tk_video_encoding_page(
                app=app,
                bridge=bridge,
                parent_page=pages["video_encode"],
                make_tk_section_header=make_tk_section_header,
                make_tk_ribbon=_make_tk_ribbon,
                get_profile_key=lambda: prof_var.get(),
                set_status=set_status,
                parent_window=root,
                append_log=append_log,
                refresh_global_cb=refresh_lists,
                initial_override=bool(bridge.settings.get("override_empirical_limits", False)),
                bg_input=BG_INPUT,
                fg_main=FG_MAIN,
                fg_muted=FG_MUTED,
                accent=ACCENT,
            )

        tk_video_enc_ui = _safe_build_tk_page(
            "video_encode",
            pages["video_encode"],
            _build_vid_enc,
            bg_card=BG_CARD,
            append_log=append_log,
        )
        tk_video_enc_holder["ui"] = tk_video_enc_ui
    else:
        tk_video_enc_holder["ui"] = None
        ttk.Label(
            pages["video_encode"],
            text="NBSC_Plus packet is disabled in Packet Manager. Enable it and restart to load Video Encoding.",
            style="Muted.TLabel",
        ).pack(anchor="w", padx=12, pady=12)

    tk_export_ui = _safe_build_tk_page(
        "export_file",
        pages["export_file"],
        lambda: build_tk_export_page(
            app=app,
            parent_page=pages["export_file"],
            make_tk_section_header=make_tk_section_header,
            make_tk_ribbon=_make_tk_ribbon,
            set_status=set_status,
            append_log=append_log,
            parent_window=root,
            bg_input=BG_INPUT,
            fg_main=FG_MAIN,
            accent=ACCENT,
        ),
        bg_card=BG_CARD,
        append_log=append_log,
    )
    tk_export_holder["ui"] = tk_export_ui

    _safe_build_tk_page(
        "info",
        pages["info"],
        lambda: build_tk_info_page(
            parent_page=pages["info"],
            make_tk_section_header=make_tk_section_header,
        ),
        bg_card=BG_CARD,
        append_log=append_log,
    )

    tk_packets_holder: Dict[str, Any] = {"ui": None}

    def _tk_apply_packet_actuation() -> None:
        reg = getattr(app, "packet_registry", None)
        if reg is None:
            return
        _apply_tk_packet_actuation(
            reg,
            root=root,
            brand_title_lbl=brand_title_lbl,
            dash_ui=tk_dash_holder.get("ui"),
            tk_nav_buttons=tk_nav_buttons,
            tk_cat_buttons=tk_cat_buttons,
            active_tk_page=active_tk_page,
            show_page=show_page,
            rebuild_pills_cb=_rebuild_tk_cat_pills,
        )
        pkt_ui = tk_packets_holder.get("ui")
        if pkt_ui is not None and "sync_from_registry" in pkt_ui:
            pkt_ui["sync_from_registry"](reg)

    def _tk_rescan_packet_keys() -> Dict[str, Any]:
        reg = getattr(app, "packet_registry", None)
        if reg is None:
            return {}
        reg.rescan(create_dirs=True)
        _tk_apply_packet_actuation()
        refresh_lists()
        summary = reg.summary_dict()
        append_log(
            f"\n[PACKETS] Rescan Keys -> {reg.edition_badge_text} "
            f"(active={summary['installed_packets']}, missing={summary['missing_packets']})\n"
        )
        set_status(f"Rescanned packet keys: {reg.edition_badge_text}")
        return summary

    def _tk_toggle_packet_enabled(packet_id: str, enabled: bool) -> Dict[str, Any]:
        reg = getattr(app, "packet_registry", None)
        if reg is None:
            return {"ok": True, "packet_id": packet_id, "enabled": bool(enabled), "restart_required": not bool(enabled)}
        res = reg.set_packet_enabled(packet_id, bool(enabled), raise_on_lockout=False)
        _tk_apply_packet_actuation()
        append_log(f"\n[PACKETS] {res.get('message', '')}\n")
        set_status(res.get("message", ""))
        return res

    tk_packets_ui = _safe_build_tk_page(
        "packets",
        pages["packets"],
        lambda: build_tk_packets_page(
            parent_page=pages["packets"],
            make_tk_section_header=make_tk_section_header,
            set_status=set_status,
            append_log=append_log,
            get_suppress_flag=lambda: bool(bridge.settings.get("suppress_packet_install_prompt", False)),
            set_suppress_flag=lambda val: bridge.update_setting("suppress_packet_install_prompt", bool(val)),
            bg_input=BG_INPUT,
            fg_main=FG_MAIN,
            fg_muted=FG_MUTED,
            packet_registry=tk_reg,
            on_rescan=_tk_rescan_packet_keys,
            on_toggle_enabled=_tk_toggle_packet_enabled,
            enable_auto_update_boot=(not dry_run),
            dispatch_tk=_dispatch_tk,
        ),
        bg_card=BG_CARD,
        append_log=append_log,
    )
    tk_packets_holder["ui"] = tk_packets_ui

    _tk_live_stub: Dict[str, Any] = {
        "controller": SimpleNamespace(buffer_mode="auto"),
        "on_dcd_live_event": None,
        "set_dcd_button_armed": lambda *_a: None,
        "set_volume_pct": lambda *_a: None,
        "set_muted": lambda *_a: None,
        "refresh_wavs": lambda *_a: None,
        "set_optical_mode": lambda *_a: None,
        "shutdown": lambda *_a: None,
    }
    if tk_reg is None or tk_reg.is_active("NBSC_Plus"):
        def _build_nbsc_live() -> Any:
            from Reely_Core.ui.gui_nbsc_live import build_tk_nbsc_live_page
            return build_tk_nbsc_live_page(
                app=app,
                bridge=bridge,
                parent_page=pages["nbsc_live"],
                make_tk_section_header=make_tk_section_header,
                make_tk_ribbon=_make_tk_ribbon,
                show_page=show_page,
                dispatch_tk=_dispatch_tk,
                set_status=set_status,
                append_log=append_log,
                toggle_global_dcd_cb=_toggle_tk_dcd,
                alive_flag=_tk_alive,
                root=root,
                refresh_global_cb=refresh_lists,
                bg_input=BG_INPUT,
                fg_main=FG_MAIN,
                fg_muted=FG_MUTED,
                accent=ACCENT,
            )

        tk_live_ui = _safe_build_tk_page(
            "nbsc_live",
            pages["nbsc_live"],
            _build_nbsc_live,
            fallback=_tk_live_stub,
            bg_card=BG_CARD,
            append_log=append_log,
        )
    else:
        ttk.Label(
            pages["nbsc_live"],
            text="NBSC_Plus packet is disabled in Packet Manager. Enable it and restart to load Live CRT.",
            style="Muted.TLabel",
        ).pack(anchor="w", padx=12, pady=12)
        tk_live_ui = _tk_live_stub
    tk_live_holder["ui"] = tk_live_ui

    from Reely_Core.ui.gui_optical_disc import build_tk_optical_disc_page
    tk_optical_disc_ui = _safe_build_tk_page(
        "optical_disc",
        pages["optical_disc"],
        lambda: build_tk_optical_disc_page(bridge, app, pages["optical_disc"]),
        fallback={"refresh_sources": lambda *_a: None, "sync_hardware": lambda *_a: None, "on_leave_page": lambda *_a: None, "set_optical_mode": lambda *_a: None},
        bg_card=BG_CARD,
        append_log=append_log,
    )
    tk_optical_disc_holder["ui"] = tk_optical_disc_ui

    def _update_tk_cal_badge(prof: CalibrationProfile) -> None:
        kind, short_lbl, _detail = DeckRegistry.load().status_badge()
        if kind == "active":
            bg_c, fg_c = "#064e3b", "#6ee7b7"
        elif kind == "bypassed":
            bg_c, fg_c = "#272014", "#fbbf24"
        else:
            bg_c, fg_c = "#450a0a", "#fca5a5"
        tk_cal_badge_btn.configure(text=short_lbl, bg=bg_c, fg=fg_c)
        if tk_video_enc_holder["ui"] is not None:
            tk_video_enc_holder["ui"]["sync_from_calibration"](prof)

    tk_cal_ui = _safe_build_tk_page(
        "calibration",
        pages["calibration"],
        lambda: build_tk_calibration_page(
            app=app,
            bridge=bridge,
            parent_page=pages["calibration"],
            make_tk_section_header=make_tk_section_header,
            make_tk_ribbon=_make_tk_ribbon,
            dispatch_tk=_dispatch_tk,
            set_status=set_status,
            append_log=append_log,
            on_profile_changed=_update_tk_cal_badge,
            bg_input=BG_INPUT,
            fg_main=FG_MAIN,
            fg_muted=FG_MUTED,
        ),
        fallback={"refresh_wavs": lambda *_a: None, "sync_profile": lambda *_a, **_kw: None},
        bg_card=BG_CARD,
        append_log=append_log,
    )
    _update_tk_cal_badge(DeckRegistry.load().active_profile())

    tk_dcd_ribbon = tk.Frame(tk_dcd_card, bg="#180e11")
    tk_dcd_ribbon.pack(fill="x", pady=(2, 0))
    ttk.Button(tk_dcd_ribbon, textvariable=tk_dcd_btn_var, command=_toggle_tk_dcd).pack(side="left", padx=(0, 6))
    tk_btn_dcd_finish = ttk.Button(
        tk_dcd_ribbon, text="Finish & Decode Now", style="Secondary.TButton",
        state="disabled", command=bridge.finish_squelch_capture_now,
    )
    tk_btn_dcd_finish.pack(side="left", padx=(0, 6))
    tk_btn_dcd_abort = ttk.Button(
        tk_dcd_ribbon, text="Force Abort / Reset", style="Secondary.TButton",
        command=_abort_tk_dcd,
    )
    tk_btn_dcd_abort.pack(side="left")

    rec_ribbon = _make_tk_ribbon(p_rec)
    ttk.Button(
        rec_ribbon, text="Start Recording from Deck",
        command=lambda: bridge.record_audio(rec_name_var.get(), rec_dur_var.get())
    ).pack(side="left")

    dec_ribbon = _make_tk_ribbon(p_dec)
    ttk.Button(
        dec_ribbon, text="Decode & Restore Selected Recording",
        command=lambda: bridge.decode_audio(
            _tk_list_sel("rx", rx_list), prof_var.get()
        )
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        dec_ribbon, text="Import WAV...", style="Secondary.TButton",
        command=lambda: _tk_import_packet(
            "Import Cassette Audio Recording (Convert/Loop_folder/)",
            dest_dir=app.received_dir,
            filters=[("Cassette Audio", ["*.wav", "*.mp3", "*.flac", "*.ogg", "*.m4a"])],
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        dec_ribbon, text="Export Restored File...", style="Secondary.TButton",
        command=lambda: _tk_export_packet(
            "Export Restored File (Data_Archival)",
            find_latest_file_in_dirs(
                [
                    app.cassette_text_dir,
                    app.converted_dir,
                    app.formatted_images_dir,
                    app.formatted_video_dir,
                    app.cassette_music_dir,
                ]
            )
            or "",
            clean_nbsc_name=False,
            empty_msg="No restored file found in Formatted/ to export.",
        ),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        dec_ribbon, text="Refresh List", style="Secondary.TButton",
        command=lambda: (refresh_lists(), set_status("Refreshed Decode WAV list.")),
    ).pack(side="left", padx=(0, 6))
    ttk.Button(
        dec_ribbon, text="Open Formatted Folder", style="Secondary.TButton",
        command=lambda: _tk_open_folder(app.converted_dir, "Formatted/"),
    ).pack(side="left", padx=(0, 6))
    tk_btn_dec_swipe = ttk.Button(
        dec_ribbon, text="Full Disc Swipe (Archival)", style="Secondary.TButton",
        command=lambda: bridge.decode_optical_disc_tracks("archival"),
    )
    tk_optical_shortcuts.append(tk_btn_dec_swipe)

    hw_ribbon = _make_tk_ribbon(p_hw)
    ttk.Button(
        hw_ribbon, text="Run Live Cable VU Signal Meter (6s)",
        command=lambda: (set_pipeline_visibility(True), bridge.run_vu_meter(6.0))
    ).pack(side="left")

    diag_ribbon = _make_tk_ribbon(p_diag)
    ttk.Button(diag_ribbon, text="Run Loopback Integrity Self-Test", command=bridge.run_self_test).pack(side="left", padx=(0, 6))
    ttk.Button(diag_ribbon, text="Refresh Folders & Logs", style="Secondary.TButton", command=refresh_lists).pack(side="left")

    _tk_wheel_mgr = _install_tk_mousewheel_bindings(root, (pages_canvas, sidebar_canvas))

    def _on_tk_close() -> None:
        _tk_alive["ok"] = False
        _tk_wheel_mgr["unbind_all"]()
        tk_live_ui["shutdown"]()
        ReelyRouteMonitor.instance().stop()
        bridge.force_abort_squelch()
        try:
            root.destroy()
        except Exception:
            pass

    def _poll_tk_workspace_folders() -> None:
        if not _tk_alive.get("ok"):
            return
        try:
            cur_sig = WorkspaceFolderWatcher.compute_snapshot(app)
            if _tk_folder_snapshot["sig"] is not None and cur_sig != _tk_folder_snapshot["sig"]:
                _tk_folder_snapshot["sig"] = cur_sig
                refresh_lists()
        except Exception:
            pass
        if _tk_alive.get("ok") and not dry_run:
            root.after(900, _poll_tk_workspace_folders)

    root.protocol("WM_DELETE_WINDOW", _on_tk_close)
    show_page(resolve_startup_view(bridge.settings, pages.keys()), persist_last=False)
    _tk_apply_packet_actuation()
    apply_settings_to_ui(trigger_diag=True)
    try:
        root.after_idle(lambda: (_sync_pages_scrolllayout(), _sync_sidebar_scroll()) if _tk_alive.get("ok") else None)
    except Exception:
        pass
    refresh_lists()
    poll_ui_queue()
    if not dry_run:
        root.after(900, _poll_tk_workspace_folders)
        if not bool(bridge.settings.get("shortcut_prompted", False)) and not shortcut_exists(getattr(app, "root_dir", BASE_DIR)):
            def _prompt_tk_shortcut() -> None:
                if not _tk_alive.get("ok"):
                    return
                from tkinter import messagebox as _tk_mb

                try:
                    root.lift()
                    root.update_idletasks()
                except Exception:
                    pass
                ans = bool(_tk_mb.askyesno("Desktop Shortcut", "Would you like a Reely shortcut?", parent=root))
                if ans:
                    res = create_shortcut(getattr(app, "root_dir", BASE_DIR))
                    msg = str(res.get("message") or "Desktop shortcut created.")
                    tk_shortcut_status_var.set(msg)
                    append_log(f"\n[SHORTCUT] {msg}\n")
                    set_status(msg)
                bridge.update_setting("shortcut_prompted", True)

            root.after(250, _prompt_tk_shortcut)

    if dry_run:
        root.update_idletasks()
        _render_tk_aurora()
        _render_tk_header()
        _on_tk_close()
        return

    root.mainloop()


# =====================================================================
# FRONTEND 2: NATIVE GNOME GTK 4.0 (Dark-Grey Sidebar + Diagnostics)
# =====================================================================

DARK_GTK4_CSS = b"""
@define-color accent_bg_color #E62626;
@define-color accent_fg_color #ffffff;
@define-color accent_color #ea580c;

window, .main-window {
    background-color: #161618;
    color: #f4f4f6;
    font-family: "Inter", "IBM Plex Sans", "Noto Sans", "Cantarell", "Liberation Sans", sans-serif;
    font-size: 13px;
}
headerbar,
headerbar.titlebar,
.reely-headerbar {
    background-color: #161618;
    background-image: none;
    box-shadow: none;
    border: none;
    border-bottom: none;
    min-height: 38px;
    padding: 2px 10px;
}
.headerbar-title {
    font-size: 13px;
    font-weight: 800;
    letter-spacing: 0.7px;
    color: #f5f5f7;
}
headerbar windowcontrols button.close,
windowcontrols button.close {
    background-image: none;
    background-color: #7D1616;
    color: #f4f4f5;
    border: 1px solid #962222;
    border-radius: 999px;
    min-width: 24px;
    min-height: 24px;
    padding: 0;
    box-shadow: none;
    transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}
headerbar windowcontrols button.close:hover,
windowcontrols button.close:hover {
    background-color: #9E1F1F;
    border-color: #c23030;
    color: #ffffff;
}
headerbar windowcontrols button.close:active,
windowcontrols button.close:active {
    background-color: #641111;
}
.telemetry-mono {
    font-family: "JetBrains Mono", "IBM Plex Mono", "Fira Code", "Adwaita Mono", "Liberation Mono", monospace;
    font-feature-settings: "tnum" 1;
}
.aurora-workspace {
    background-color: #161618;
    background-image:
        linear-gradient(
            to left,
            rgba(180, 18, 30, 0.24) 0%,
            rgba(135, 12, 24, 0.13) 15%,
            rgba(72, 6, 14, 0.05) 32%,
            rgba(22, 22, 24, 0.0) 46%,
            transparent 50%
        ),
        radial-gradient(
            ellipse 40% 85% at 100% 35%,
            rgba(195, 22, 38, 0.18) 0%,
            rgba(110, 12, 22, 0.05) 45%,
            rgba(22, 22, 24, 0.0) 80%
        );
    padding: 12px 14px;
}
.sidebar-box {
    background-color: #121214;
    border-right: 1px solid #261b1e;
    padding: 10px 9px;
}
.sidebar-title {
    font-weight: 800;
    font-size: 14px;
    letter-spacing: 0.9px;
    color: #ffffff;
    margin-bottom: 1px;
}
.sidebar-sub {
    font-size: 9.5px;
    font-weight: bold;
    letter-spacing: 1.0px;
    color: #b91c1c;
    margin-bottom: 6px;
}
.nav-cat-btn {
    background-image: none;
    background-color: #131317;
    color: #e4e4e7;
    border-radius: 5px;
    border: 1px solid #1f1f24;
    padding: 7px 10px;
    font-size: 12px;
    font-weight: bold;
    transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}
.nav-cat-btn:hover {
    background-color: #1d1114;
    border-color: #7f1d1d;
    color: #ffffff;
}
.nav-cat-active {
    background-image: none;
    background-color: #211014;
    color: #ffffff;
    border-color: #991b1b;
    border-left: 3px solid #dc2626;
}
.nav-btn {
    background-image: none;
    background-color: #141418;
    color: #d4d4d8;
    border-radius: 4px;
    border: 1px solid #222228;
    padding: 5px 10px;
    font-size: 12px;
    transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}
.nav-btn:hover {
    background-color: #221216;
    border-color: #991b1b;
    color: #ffffff;
}
.nav-btn:active {
    background-color: #991b1b;
    color: #ffffff;
}
.nav-btn-active {
    background-image: none;
    background-color: #2c1216;
    color: #ffffff;
    border-color: #dc2626;
    border-left: 4px solid #dc2626;
    font-weight: bold;
}
.nav-btn-active:hover {
    background-color: #3a171c;
    border-color: #f87171;
}
.nav-btn-disabled {
    background-image: none;
    background-color: #111114;
    color: #52525b;
    border-radius: 4px;
    border: 1px solid #1b1b20;
    padding: 5px 10px;
    font-size: 12px;
}
.nav-btn-alert {
    background-image: none;
    background-color: #6b161b;
    color: #ffffff;
    border-radius: 4px;
    border: 1px solid #dc2626;
    padding: 5px 10px;
    font-weight: bold;
    font-size: 12px;
}
.cat-header-card {
    background-color: rgba(16, 16, 20, 0.90);
    border: 1px solid #2a171b;
    border-radius: 6px;
    padding: 10px 14px;
}
.cat-title {
    font-size: 16px;
    font-weight: bold;
    color: #ffffff;
}
.cat-pill-btn {
    background-image: none;
    background-color: #18181d;
    color: #a1a1aa;
    border-radius: 14px;
    border: 1px solid #2b2b32;
    padding: 4px 12px;
    font-size: 11px;
    font-weight: bold;
    transition: background-color 120ms ease, border-color 120ms ease, color 120ms ease;
}
.cat-pill-btn:hover {
    background-color: #281317;
    border-color: #991b1b;
    color: #ffffff;
}
.cat-pill-active {
    background-image: none;
    background-color: #991b1b;
    color: #ffffff;
    border-color: #dc2626;
}
.cal-badge-btn {
    background-image: none;
    border-radius: 12px;
    padding: 3px 11px;
    font-size: 11px;
    font-weight: bold;
    transition: background-color 140ms ease, border-color 140ms ease;
}
.cal-badge-active {
    background-color: #064e3b;
    color: #6ee7b7;
    border: 1px solid #10b981;
}
.cal-badge-bypassed {
    background-color: #272014;
    color: #fbbf24;
    border: 1px solid #b45309;
}
.cal-badge-stale {
    background-color: #450a0a;
    color: #fca5a5;
    border: 1px solid #dc2626;
}
.vol-badge-box {
    background-color: #161013;
    border: 1px solid #3b1c22;
    border-radius: 12px;
    padding: 2px 8px;
}
.vol-mute-btn {
    background-image: none;
    background-color: #241519;
    color: #e4e4e7;
    border: 1px solid #4c1d24;
    border-radius: 8px;
    padding: 2px 7px;
    min-height: 20px;
    font-size: 10px;
    font-weight: bold;
}
.vol-mute-muted {
    background-color: #7f1d1d;
    color: #fecaca;
    border-color: #ef4444;
}
.vol-scale trough {
    background-color: #27151a;
    border-radius: 4px;
    min-height: 5px;
}
.vol-scale highlight {
    background-color: #dc2626;
    border-radius: 4px;
}
.vol-scale slider {
    background-color: #f4f4f5;
    border: 1px solid #dc2626;
    border-radius: 7px;
    min-width: 12px;
    min-height: 12px;
    margin: 0;
}
.vol-pct-lbl {
    color: #e4e4e7;
    font-size: 10.5px;
    font-weight: bold;
    font-family: "JetBrains Mono", "IBM Plex Mono", "Fira Code", "Adwaita Mono", "Liberation Mono", monospace;
    font-feature-settings: "tnum" 1;
}
.settings-btn {
    background-image: none;
    background-color: #16161b;
    color: #e4e4e7;
    border-radius: 4px;
    border: 1px solid #282830;
    padding: 7px 10px;
    font-weight: bold;
    font-size: 12px;
    transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}
.settings-btn:hover {
    background-color: #991b1b;
    border-color: #dc2626;
    color: #ffffff;
}
.card-panel {
    background-color: rgba(20, 20, 24, 0.90);
    border-radius: 7px;
    border: 1px solid #2b2124;
    padding: 14px;
    transition: border-color 160ms ease;
}
.card-panel:hover {
    border-color: #4b1d24;
}
.sub-card {
    background-color: rgba(26, 26, 30, 0.92);
    border: 1px solid #2e2428;
    border-radius: 6px;
    padding: 10px 12px;
}
.sub-card-title {
    font-size: 10.5px;
    font-weight: 700;
    letter-spacing: 0.8px;
    color: #d4d4d8;
}
expander > title {
    background-color: #1b1b20;
    border: 1px solid #302428;
    border-radius: 5px;
    padding: 6px 10px;
    color: #e4e4e7;
    font-weight: 600;
}
expander > title:hover {
    background-color: #24171b;
    border-color: #991b1b;
    color: #ffffff;
}
.dcd-panel {
    background-color: rgba(24, 12, 15, 0.92);
    border-radius: 6px;
    border: 1px solid #7f1d1d;
    padding: 10px 12px;
}
.dcd-panel-locked {
    background-color: rgba(58, 14, 20, 0.94);
    border-radius: 6px;
    border: 1px solid #ef4444;
    padding: 10px 12px;
}
.dev-panel {
    background-color: #131317;
    border-radius: 6px;
    border: 1px solid #7f1d1d;
    padding: 10px 12px;
}
.diag-banner {
    background-color: #240f13;
    border: 1px solid #dc2626;
    border-radius: 6px;
    padding: 12px;
}
.section-header {
    font-size: 15px;
    font-weight: bold;
    color: #ffffff;
}
.muted-text {
    color: #9ca3af;
    font-size: 12px;
}
.action-btn {
    background-image: none;
    background-color: #991b1b;
    color: #ffffff;
    font-weight: bold;
    border-radius: 4px;
    border: 1px solid #dc2626;
    padding: 6px 12px;
    transition: background-color 120ms ease, border-color 120ms ease;
}
.action-btn:hover {
    background-color: #b91c1c;
    border-color: #f87171;
}
.action-btn:active {
    background-color: #7f1d1d;
}
.danger-btn {
    background-image: none;
    background-color: #5f1217;
    color: #ffffff;
    font-weight: bold;
    border-radius: 4px;
    border: 1px solid #b91c1c;
    padding: 6px 12px;
    transition: background-color 120ms ease, border-color 120ms ease;
}
.danger-btn:hover {
    background-color: #7f1d1d;
    border-color: #ef4444;
}
.secondary-btn {
    background-image: none;
    background-color: #1a1a1f;
    color: #e4e4e7;
    border-radius: 4px;
    border: 1px solid #2e2e36;
    padding: 6px 12px;
    transition: background-color 120ms ease, border-color 120ms ease, color 120ms ease;
}
.secondary-btn:hover {
    background-color: #28171b;
    border-color: #991b1b;
    color: #ffffff;
}
.secondary-btn:active {
    background-color: #16161a;
}
.stress-btn {
    background-image: none;
    background-color: #16161a;
    color: #a1a1aa;
    border-radius: 4px;
    border: 1px solid #2a2a32;
    padding: 5px 12px;
    font-weight: bold;
    font-size: 12px;
    transition: background-color 130ms ease, border-color 130ms ease, color 130ms ease;
}
.stress-btn:hover {
    background-color: #261418;
    border-color: #7f1d1d;
    color: #ffffff;
}
.stress-safe-active {
    background-image: none;
    background-color: #1f4e3d;
    color: #ffffff;
    border: 1px solid #3fb950;
}
.stress-safe-active:hover {
    background-color: #27614c;
    border-color: #56d364;
}
.stress-stressful-active {
    background-image: none;
    background-color: #5a3e1b;
    color: #ffd580;
    border: 1px solid #d29922;
}
.stress-stressful-active:hover {
    background-color: #6e4c21;
    border-color: #e3b341;
}
.stress-damaging-active {
    background-image: none;
    background-color: #7f1d1d;
    color: #fecaca;
    border: 1px solid #ef4444;
}
.stress-damaging-active:hover {
    background-color: #991b1b;
    border-color: #f87171;
}
.progress-card {
    background-color: #121216;
    border: 1px solid #2d181c;
    border-radius: 5px;
    padding: 6px 10px;
}
.progress-stage-label {
    color: #fca5a5;
    font-weight: bold;
    font-size: 11px;
}
progressbar trough {
    background-color: #0b0b0d;
    border-radius: 4px;
    min-height: 10px;
}
progressbar progress {
    background-image: none;
    background-color: #dc2626;
    border-radius: 4px;
    min-height: 10px;
}
dropdown > button:hover, entry:focus, spinbutton:focus {
    border-color: #dc2626;
}
.prompt-card {
    background-color: #1a1114;
    border: 1px solid #991b1b;
    border-radius: 6px;
    padding: 10px 12px;
}
.pipeline-drawer {
    background-color: #0c0c0f;
    border-left: 1px solid #30161a;
    padding: 8px;
}
textview, textview text {
    background-color: #101013;
    color: #e4e4e7;
    font-family: "JetBrains Mono", "IBM Plex Mono", "Fira Code", "Adwaita Mono", "Liberation Mono", monospace;
    font-feature-settings: "tnum" 1;
}
.status-bar {
    background-color: #0a0a0c;
    color: #9ca3af;
    border-top: 1px solid #241317;
    padding: 5px 12px;
    font-size: 11px;
}
.activity-badge {
    background-color: #240d11;
    color: #fca5a5;
    border-top: 1px solid #7f1d1d;
    padding: 4px 10px;
    font-weight: bold;
    font-size: 11px;
}
.dcd-badge-off {
    background-color: #111114;
    color: #71717a;
    border-top: 1px solid #241317;
    padding: 4px 10px;
    font-weight: bold;
    font-size: 11px;
}
.dcd-badge-armed {
    background-color: #210e12;
    color: #fca5a5;
    border-top: 1px solid #991b1b;
    padding: 4px 10px;
    font-weight: bold;
    font-size: 11px;
}
.dcd-badge-locked {
    background-color: #7f1d1d;
    color: #ffffff;
    border-top: 1px solid #ef4444;
    padding: 4px 10px;
    font-weight: bold;
    font-size: 11px;
}
/* Global Squelch Snackbar (persistent above bottom status bar) */
.dcd-snackbar {
    background-color: #1c0b10;
    border-top: 2px solid #b91c1c;
    padding: 5px 12px;
    transition: background-color 140ms ease, border-color 140ms ease;
}
.dcd-snackbar:hover {
    background-color: #291016;
    border-top-color: #ea580c;
}
.dcd-snackbar-locked {
    background-color: #5f1217;
    border-top: 2px solid #ea580c;
    padding: 5px 12px;
}
.dcd-snack-badge {
    background-color: #b91c1c;
    color: #ffffff;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 10px;
    font-weight: bold;
}
.dcd-snack-badge-locked {
    background-color: #ea580c;
    color: #ffffff;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 10px;
    font-weight: bold;
}
.dcd-snack-text {
    color: #fecaca;
    font-size: 12px;
    font-weight: bold;
}
.dcd-snack-hint {
    color: #fb923c;
    font-size: 11px;
    font-weight: bold;
}
/* Explicit Accent Overrides: Kill OS-default blue on checks, radios, switches, sliders, selections */
checkbutton check,
radiobutton radio {
    background-image: none;
    background-color: #1c1c22;
    border: 1px solid #52525b;
    color: #ffffff;
}
checkbutton check:checked,
radiobutton radio:checked,
checkbutton check:indeterminate {
    background-image: none;
    background-color: #E62626;
    border-color: #f87171;
    color: #ffffff;
}
checkbutton:hover check,
radiobutton:hover radio {
    border-color: #E62626;
}
switch {
    background-color: #1a1a20;
    border: 1px solid #3f3f46;
}
switch:checked {
    background-color: #E62626;
    border-color: #f87171;
}
switch slider {
    background-color: #f4f4f5;
}
scale trough {
    background-color: #121216;
    border-radius: 4px;
    min-height: 6px;
}
scale highlight {
    background-image: none;
    background-color: #E62626;
    border-radius: 4px;
}
scale slider {
    background-image: none;
    background-color: #E62626;
    border: 1px solid #fca5a5;
    border-radius: 999px;
    min-width: 12px;
    min-height: 12px;
    margin: 0;
}
scale slider:hover {
    background-color: #f87171;
}
selection,
row:selected,
listview > row:selected,
modelbutton:selected {
    background-color: #b91c1c;
    color: #ffffff;
}
separator.panel-sep {
    background-color: #2f171c;
    min-height: 1px;
    margin-top: 4px;
    margin-bottom: 4px;
}
separator.block-sep-v {
    background-color: #b91c1c;
    min-width: 2px;
    margin-left: 6px;
    margin-right: 6px;
}
.mtrans-block {
    background-color: rgba(15, 15, 19, 0.92);
    border: 1px solid #441820;
    border-radius: 6px;
    padding: 8px 10px;
}
.mtrans-block-title {
    color: #fca5a5;
    font-size: 10px;
    font-weight: bold;
    letter-spacing: 0.7px;
}
.dcd-warning-banner {
    background-color: #16161b;
    color: #9ca3af;
    border: 1px solid #2c161b;
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 11px;
    font-weight: bold;
}
.dcd-warning-active {
    background-color: #4a1214;
    color: #fed7aa;
    border: 1px solid #f97316;
}
.dcd-warning-countdown {
    background-color: #3f220e;
    color: #fde68a;
    border: 1px solid #f59e0b;
}
.dcd-vis-frame {
    background-color: #09090c;
    border: 1px solid #3c181e;
    border-radius: 6px;
    padding: 2px;
}
.nbsc-crt-frame {
    background-color: #050507;
    border: 2px solid #5c1721;
    border-radius: 8px;
    padding: 8px;
}
.nbsc-preview-card {
    background-color: rgba(16, 16, 20, 0.96);
    border: 1px solid #302428;
    border-radius: 6px;
    padding: 10px 11px;
}
.nbsc-preview-viewport {
    background-color: #070709;
    border: 1px solid #2e2428;
    border-radius: 5px;
}
.nbsc-preview-caption {
    color: #a1a1aa;
    font-size: 10.5px;
}
.adv-field-label {
    color: #a1a1aa;
    font-size: 11px;
}
.sidebar-brand-btn {
    background-color: transparent;
    background-image: none;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 6px 8px;
    transition: background-color 140ms ease, border-color 140ms ease;
}
.sidebar-brand-btn:hover {
    background-color: #211216;
    border-color: #6b161b;
}
.sidebar-brand-btn-active {
    background-color: #1d1215;
    border-color: #8F1919;
}
.dash-page {
    background-color: #161618;
}
.dash-greeting {
    font-size: 20px;
    font-weight: 700;
    color: #f4f4f6;
    letter-spacing: 0.2px;
}
.dash-btn {
    background-color: #1b1b20;
    background-image: none;
    border: 1px solid #2d2529;
    border-radius: 8px;
    padding: 8px 14px;
    color: #f4f4f6;
    transition: border-color 150ms ease, background-color 150ms ease;
}
.dash-btn-left:hover {
    background-color: #1d1619;
    background-image: linear-gradient(
        to left,
        rgba(230, 38, 38, 0.24) 0%,
        rgba(143, 25, 25, 0.11) 46%,
        rgba(22, 22, 24, 0.0) 86%
    );
    border-color: #E62626;
}
.dash-btn-right:hover {
    background-color: #1d1619;
    background-image: linear-gradient(
        to right,
        rgba(230, 38, 38, 0.24) 0%,
        rgba(143, 25, 25, 0.11) 46%,
        rgba(22, 22, 24, 0.0) 86%
    );
    border-color: #E62626;
}
.dash-btn-cal {
    background-color: #1c1618;
    background-image: linear-gradient(
        to bottom,
        rgba(184, 32, 32, 0.13) 0%,
        rgba(22, 22, 24, 0.0) 76%
    );
    border: 1px solid #B82020;
}
.dash-btn-cal:hover {
    background-color: #211518;
    background-image: linear-gradient(
        to bottom,
        rgba(230, 38, 38, 0.28) 0%,
        rgba(184, 32, 32, 0.13) 50%,
        rgba(22, 22, 24, 0.0) 88%
    );
    border-color: #E62626;
}
.dash-btn-title {
    font-size: 13px;
    font-weight: 700;
    color: #f4f4f6;
}
.dash-btn-sub {
    font-size: 10.5px;
    color: #9ca3af;
}
.packet-locked {
    opacity: 0.45;
}
.packet-locked:hover {
    opacity: 0.72;
    border-color: #8F1919;
}
.packets-page {
    background-color: #161618;
}
.packets-scroll,
.packets-scroll viewport {
    background-color: transparent;
}
.packets-header-box {
    background-color: rgba(24, 24, 28, 0.92);
    border: 1px solid #302226;
    border-radius: 8px;
    padding: 14px 16px;
}
.packets-title {
    font-size: 18px;
    font-weight: 700;
    color: #f4f4f6;
}
.packet-edition-badge {
    background-color: #16241f;
    color: #6ee7b7;
    border: 1px solid #15803d;
    border-radius: 12px;
    padding: 4px 11px;
    font-size: 11px;
    font-weight: 700;
}
.packet-edition-lite {
    background-color: #2b1a12;
    color: #fbbf24;
    border-color: #d97706;
}
.packets-pref-bar {
    background-color: rgba(22, 22, 26, 0.88);
    border: 1px solid #2b2124;
    border-radius: 7px;
    padding: 8px 14px;
}
.packet-updates-bar {
    background-color: rgba(26, 20, 22, 0.92);
    border: 1px solid #4a1c20;
    border-radius: 8px;
    padding: 10px 14px;
}
.packet-polygon-toggle {
    background: transparent;
}
.packet-card {
    background-color: rgba(25, 25, 30, 0.92);
    border: 1px solid #2f2327;
    border-radius: 8px;
    padding: 12px 14px;
    transition: border-color 150ms ease, background-color 150ms ease;
}
.packet-card:hover {
    background-color: rgba(31, 23, 26, 0.95);
    border-color: #8F1919;
}
.packet-icon-wrap {
    background-color: #181114;
    border: 1px solid #441c22;
    border-radius: 7px;
    padding: 8px;
}
.packet-card-title {
    font-size: 13.5px;
    font-weight: 700;
    color: #f4f4f6;
}
.packet-card-desc {
    font-size: 11.5px;
    color: #a1a1aa;
}
.packet-badge-installed {
    background-color: #064e3b;
    color: #6ee7b7;
    border: 1px solid #10b981;
    border-radius: 10px;
    padding: 1px 8px;
    font-size: 10px;
    font-weight: 700;
}
.packet-badge-locked {
    background-color: #2f1417;
    color: #fca5a5;
    border: 1px solid #8F1919;
    border-radius: 10px;
    padding: 1px 8px;
    font-size: 10px;
    font-weight: 700;
}
.packet-info-expander > title {
    background-color: #19191e;
    border: 1px solid #2c2125;
    border-radius: 5px;
    padding: 4px 10px;
    font-size: 11.5px;
    color: #d4d4d8;
}
.packet-info-expander > title:hover {
    background-color: #231519;
    border-color: #8F1919;
    color: #ffffff;
}
.packet-info-body {
    background-color: #141418;
    border: 1px solid #261d21;
    border-radius: 6px;
    padding: 10px 12px;
    margin-top: 4px;
}
.packet-info-heading {
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.7px;
    color: #fca5a5;
}
.packet-info-text {
    font-size: 11.5px;
    color: #d4d4d8;
}
.packet-ws-chip {
    background-color: #1d1417;
    color: #e4e4e7;
    border: 1px solid #4c1d24;
    border-radius: 10px;
    padding: 2px 8px;
    font-size: 10.5px;
}
.packet-modal-window {
    background-color: #161618;
}
.packet-modal-card {
    background-color: #1b1b20;
    border: 1px solid #8F1919;
    border-radius: 8px;
    padding: 20px 22px;
    margin: 10px;
}
.packet-modal-title {
    font-size: 14.5px;
    font-weight: 700;
    color: #f4f4f6;
}
.packet-modal-mute-chk {
    font-size: 11px;
    color: #9ca3af;
}
.nbsc-standby-text {
    color: #fca5a5;
    font-size: 13px;
    font-weight: bold;
}
.nbsc-badge-idle {
    background-color: #1c1c22;
    color: #a1a1aa;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 10px;
    font-weight: bold;
}
.nbsc-badge-verifying {
    background-color: #7c2d12;
    color: #fed7aa;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 10px;
    font-weight: bold;
}
.nbsc-badge-playing {
    background-color: #991b1b;
    color: #ffffff;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 10px;
    font-weight: bold;
}
.nbsc-badge-rebuf {
    background-color: #92400e;
    color: #fef3c7;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 10px;
    font-weight: bold;
}
.nbsc-badge-error {
    background-color: #7f1d1d;
    color: #fecaca;
    border: 1px solid #ef4444;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 10px;
    font-weight: bold;
}
"""


def _run_gtk4_gui(
    app: Any,
    dry_run: bool = False,
    preflight_issue: Optional[str] = None,
    _dry_run_inspector: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> None:
    """
    Launches the refined dark-grey GTK 4.0 window featuring:
      - All 6 registered asset icons (`system_icon`, `file_icon`, `video_icon`,
        `audio_icon`, `settings_icon`, `cassette_icon`) anchored to widgets.
      - `cassette_icon` wired as a live processing/activity indicator badge.
      - Sidebar header updated to "Navigation".
      - Conditional Diagnostics & Recovery drawer/panel (`Run As-Is`,
        `Resolve Missing Requirements`, `Quit`) that stays muted/disabled
        during healthy operation and activates on preflight issues or
        Developer Mode fault simulations.
    """
    import gi
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, Gio, GLib, Gtk

    if dry_run:
        dummy_bridge = CassetteGUIBridge(
            app,
            log_callback=lambda s: None,
            prompt_callback=lambda q, d: d,
            refresh_callback=lambda: None,
            status_callback=lambda s: None,
            busy_callback=lambda b, lbl: None,
        )
        for key in ICON_BASENAMES:
            p = get_asset_icon_path(key, root_dir=app.root_dir)
            assert p is not None and os.path.isfile(p), f"Missing icon for {key}"

        # Verify clean audit vs simulated fault audit
        clean_issues = PreflightAuditor.audit(
            root_dir=app.root_dir,
            settings={k: False for k in SettingsManager.DEFAULTS},
            external_report=None,
        )
        assert len(clean_issues) == 0, f"Unexpected issues on clean system: {clean_issues}"

        sim_issues = PreflightAuditor.audit(
            root_dir=app.root_dir,
            settings={"dev_mode": True, "sim_missing_ffmpeg": True, "sim_missing_assets": True},
            external_report=preflight_issue,
        )
        assert PreflightAuditor.has_fatal_issues(sim_issues)
        assert "calibration" in SECTION_ICON_KEY and PAGE_TO_CATEGORY.get("calibration") == "cat_calibration"
        has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and (
            Gdk.Display.get_default() is not None
        )
        if not has_display:
            print("GTK 4.0 Dark-Grey Sidebar GUI, Calibration Category, Asset Icons & PreflightAuditor verified cleanly (dry-run).")
            return

    gtk_app = Gtk.Application(
        application_id=(
            "org.antigravity.Reely.DryRun"
            if dry_run
            else "org.antigravity.Reely"
        ),
        flags=Gio.ApplicationFlags.NON_UNIQUE if dry_run else Gio.ApplicationFlags.FLAGS_NONE,
    )
    _ensure_dsp_loaded()
    _activate_error: List[BaseException] = []
    _win_ref: List[Any] = []

    def _activate_impl(application: Any) -> None:
        settings_gtk = Gtk.Settings.get_default()
        if settings_gtk:
            if (
                hasattr(Gtk, "InterfaceColorScheme")
                and settings_gtk.find_property("gtk-interface-color-scheme") is not None
            ):
                settings_gtk.set_property("gtk-interface-color-scheme", Gtk.InterfaceColorScheme.DARK)
            else:
                settings_gtk.set_property("gtk-application-prefer-dark-theme", True)

        css_provider = Gtk.CssProvider()
        css_provider.load_from_data(DARK_GTK4_CSS)
        display = Gdk.Display.get_default()
        if display:
            Gtk.StyleContext.add_provider_for_display(
                display, css_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

        win = Gtk.ApplicationWindow(application=application)
        _win_ref.append(win)
        packet_registry = getattr(app, "packet_registry", None) or PacketRegistry(app.root_dir, create_dirs=False)
        packet_ui_holders: Dict[str, Any] = {
            "dash": None,
            "packets": None,
            "confirm": None,
            "rescan": None,
        }
        video_enc_holder: Dict[str, Any] = {"ui": None}
        export_holder: Dict[str, Any] = {"ui": None}
        optical_disc_holder: Dict[str, Any] = {"ui": None}
        gtk_optical_shortcuts: List[Any] = []
        win.set_title(packet_registry.edition_name)
        win.set_default_size(1040, 660)
        win.add_css_class("main-window")

        win._icon_textures = {}
        _gtk_alive = {"ok": True}

        def _dispatch_gtk(fn: Callable[[], None]) -> None:
            if not _gtk_alive["ok"]:
                return
            def _guarded() -> bool:
                if _gtk_alive["ok"]:
                    try:
                        fn()
                    except Exception:
                        pass
                return False
            GLib.idle_add(_guarded)

        def get_gtk_texture(icon_key: str) -> Optional[Any]:
            curr_cfg = SettingsManager.load()
            sim_fail = curr_cfg.get("dev_mode", False) and curr_cfg.get("sim_missing_assets", False)
            if sim_fail:
                return None
            if icon_key in win._icon_textures:
                return win._icon_textures[icon_key]
            path = get_asset_icon_path(icon_key, root_dir=app.root_dir, prefer_svg=False)
            if not path:
                return None
            try:
                tex = Gdk.Texture.new_from_filename(path)
                win._icon_textures[icon_key] = tex
                return tex
            except Exception:
                return None

        header_bar = Gtk.HeaderBar()
        header_bar.add_css_class("reely-headerbar")
        header_bar.set_show_title_buttons(True)
        hb_title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hb_title_box.set_valign(Gtk.Align.CENTER)
        hb_logo_tex = get_gtk_texture("reely_logo") or get_gtk_texture("system")
        if hb_logo_tex is not None:
            hb_logo_pic = Gtk.Image.new_from_paintable(hb_logo_tex)
            hb_logo_pic.set_pixel_size(24)
            hb_title_box._logo_tex = hb_logo_tex
            hb_title_box.append(hb_logo_pic)
        hb_title_lbl = Gtk.Label(label=packet_registry.edition_name)
        hb_title_lbl.add_css_class("headerbar-title")
        hb_title_box.append(hb_title_lbl)
        header_bar.set_title_widget(hb_title_box)
        win.set_titlebar(header_bar)

        def make_gtk_section_header(title_text: str, section_key: str) -> Any:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            ico_key = SECTION_ICON_KEY.get(section_key, "system")
            tex = get_gtk_texture(ico_key)
            if tex is not None:
                img = Gtk.Image.new_from_paintable(tex)
                img.set_pixel_size(22)
                row._icon_texture = tex
                row._icon_image = img
                row.append(img)
            lbl = Gtk.Label(label=title_text, xalign=0)
            lbl.add_css_class("section-header")
            row.append(lbl)
            return row

        def make_gtk_subcard(title_text: str = "") -> Any:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            card.add_css_class("sub-card")
            if title_text:
                t_lbl = Gtk.Label(label=title_text, xalign=0)
                t_lbl.add_css_class("sub-card-title")
                card.append(t_lbl)
            return card

        def make_gtk_sidebar_button(
            label_text: str,
            icon_key: str,
            css_class: str,
            expand: bool = True,
        ) -> Any:
            btn = Gtk.Button()
            btn.add_css_class(css_class)
            if not expand:
                btn.set_hexpand(False)
                btn.set_halign(Gtk.Align.START)
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            tex = get_gtk_texture(icon_key)
            if tex is not None:
                img = Gtk.Image.new_from_paintable(tex)
                img.set_pixel_size(16)
                btn._icon_texture = tex
                btn._icon_image = img
                box.append(img)
            lbl = Gtk.Label(label=label_text, xalign=0)
            lbl.set_hexpand(expand)
            box.append(lbl)
            btn._lbl = lbl
            btn.set_child(box)
            return btn

        def make_gtk_action_button(
            label_text: str,
            icon_key: str,
            css_class: str = "action-btn",
        ) -> Any:
            return make_gtk_sidebar_button(label_text, icon_key, css_class, expand=False)

        def append_gtk_ribbon(parent: Any, *buttons: Any, sep: bool = True) -> Any:
            if sep:
                divider = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
                divider.add_css_class("panel-sep")
                parent.append(divider)
            ribbon = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            ribbon.set_halign(Gtk.Align.START)
            for b in buttons:
                b.set_hexpand(False)
                ribbon.append(b)
            parent.append(ribbon)
            return ribbon

        outer_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        win.set_child(outer_vbox)

        main_hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        main_hbox.set_vexpand(True)
        outer_vbox.append(main_hbox)

        # -------------------------------------------------------------
        # 1. LEFT SIDEBAR (Hierarchical Category Navigation)
        # -------------------------------------------------------------
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sidebar.set_size_request(235, -1)
        sidebar.add_css_class("sidebar-box")
        main_hbox.append(sidebar)

        brand_home_btn = Gtk.Button()
        brand_home_btn.add_css_class("sidebar-brand-btn")
        brand_home_btn.set_tooltip_text(f"Return to {packet_registry.edition_name} Dashboard")
        brand_home_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)

        hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sys_tex = get_gtk_texture("reely_logo") or get_gtk_texture("system")
        if sys_tex is not None:
            logo_img = Gtk.Image.new_from_paintable(sys_tex)
            logo_img.set_pixel_size(28)
            win._icon_texture = sys_tex
            sidebar._logo_img = logo_img
            hdr_row.append(logo_img)

        title_lbl = Gtk.Label(label=packet_registry.edition_name.upper(), xalign=0)
        title_lbl.add_css_class("sidebar-title")
        hdr_row.append(title_lbl)
        brand_home_vbox.append(hdr_row)

        sub_lbl = Gtk.Label(label="ANALOG TAPE SUITE", xalign=0)
        sub_lbl.add_css_class("sidebar-sub")
        brand_home_vbox.append(sub_lbl)
        brand_home_btn.set_child(brand_home_vbox)
        brand_home_btn.connect("clicked", lambda *_: switch_section("dashboard"))
        sidebar.append(brand_home_btn)

        # -------------------------------------------------------------
        # 2. CENTER WORKSPACE AREA (Deep Red Aurora + Category Header + Stack)
        # -------------------------------------------------------------
        center_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        center_box.add_css_class("aurora-workspace")
        center_box.set_hexpand(True)
        center_box.set_vexpand(True)
        main_hbox.append(center_box)

        # Top Category Context Banner + Live NBSC+ Volume + Clickable Global Calibration Badge + Horizontal Sub-Tool Pills
        nbsc_live_holder: Dict[str, Any] = {"ui": None}
        cat_hdr_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        cat_hdr_box.add_css_class("cat-header-card")
        cat_top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        cat_hdr_title = Gtk.Label(label="Data & Archival", xalign=0)
        cat_hdr_title.set_hexpand(True)
        cat_hdr_title.add_css_class("cat-title")

        _gtk_vol_cfg = SettingsManager.load()
        _gtk_init_vol = max(0, min(100, int(_gtk_vol_cfg.get("live_nbsc_volume", 80))))
        _gtk_init_muted = bool(_gtk_vol_cfg.get("live_nbsc_muted", False))
        _gtk_vol_state: Dict[str, Any] = {"vol": _gtk_init_vol, "muted": _gtk_init_muted, "guard": False}

        gtk_vol_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        gtk_vol_box.add_css_class("vol-badge-box")
        gtk_vol_box.set_valign(Gtk.Align.CENTER)
        gtk_vol_box.set_halign(Gtk.Align.END)

        gtk_vol_mute_btn = Gtk.Button()
        gtk_vol_mute_btn.add_css_class("vol-mute-btn")
        if _gtk_init_muted:
            gtk_vol_mute_btn.add_css_class("vol-mute-muted")
        gtk_vol_mute_btn.set_tooltip_text("Mute / Unmute Live NBSC+ Stream Audio")
        _gtk_vol_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        _gtk_vol_btn_box.set_valign(Gtk.Align.CENTER)
        _init_vol_ico_key = (
            "volume_none"
            if (_gtk_init_muted or int(_gtk_init_vol) == 0)
            else ("volume_low" if int(_gtk_init_vol) <= 45 else "volume_high")
        )
        _gtk_vol_ico_img = Gtk.Image()
        _gtk_vol_ico_img.set_pixel_size(14)
        _init_vol_tex = get_gtk_texture(_init_vol_ico_key)
        if _init_vol_tex is not None:
            _gtk_vol_ico_img.set_from_paintable(_init_vol_tex)
            _gtk_vol_ico_img.set_visible(True)
        else:
            _gtk_vol_ico_img.set_visible(False)
        _gtk_vol_btn_lbl = Gtk.Label(label=("MUTE" if _gtk_init_muted else "VOL"))
        _gtk_vol_btn_box.append(_gtk_vol_ico_img)
        _gtk_vol_btn_box.append(_gtk_vol_btn_lbl)
        gtk_vol_mute_btn.set_child(_gtk_vol_btn_box)

        gtk_vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 100.0, 1.0)
        gtk_vol_scale.add_css_class("vol-scale")
        gtk_vol_scale.set_draw_value(False)
        gtk_vol_scale.set_digits(0)
        gtk_vol_scale.set_size_request(96, -1)
        gtk_vol_scale.set_valign(Gtk.Align.CENTER)
        gtk_vol_scale.set_tooltip_text("Live NBSC+ Stream Volume (0-100%)")
        _gtk_vol_state["guard"] = True
        gtk_vol_scale.set_value(float(_gtk_init_vol))
        _gtk_vol_state["guard"] = False

        gtk_vol_pct_lbl = Gtk.Label(label=("MUTE" if _gtk_init_muted else f"{_gtk_init_vol}%"), xalign=1.0)
        gtk_vol_pct_lbl.add_css_class("vol-pct-lbl")
        gtk_vol_pct_lbl.add_css_class("telemetry-mono")
        gtk_vol_pct_lbl.set_width_chars(4)

        def _sync_gtk_vol_widgets() -> None:
            m = bool(_gtk_vol_state["muted"])
            v = int(_gtk_vol_state["vol"])
            _gtk_vol_btn_lbl.set_text("MUTE" if m else "VOL")
            _ico_k = "volume_none" if (m or v == 0) else ("volume_low" if v <= 45 else "volume_high")
            _tex = get_gtk_texture(_ico_k)
            if _tex is not None:
                gtk_vol_mute_btn._vol_tex = _tex
                _gtk_vol_ico_img.set_from_paintable(_tex)
                _gtk_vol_ico_img.set_visible(True)
            if m:
                gtk_vol_mute_btn.add_css_class("vol-mute-muted")
            else:
                gtk_vol_mute_btn.remove_css_class("vol-mute-muted")
            gtk_vol_pct_lbl.set_text("MUTE" if m else f"{v}%")

        def _on_gtk_vol_changed(*_args: Any) -> None:
            if _gtk_vol_state["guard"]:
                return
            pct = max(0, min(100, int(round(float(gtk_vol_scale.get_value())))))
            _gtk_vol_state["vol"] = pct
            _sync_gtk_vol_widgets()
            if nbsc_live_holder["ui"] is not None:
                nbsc_live_holder["ui"]["set_volume_pct"](pct)
            else:
                bridge.update_setting("live_nbsc_volume", pct)
                bridge.set_live_audio_controls(pct / 100.0, _gtk_vol_state["muted"])

        def _on_gtk_mute_clicked(*_args: Any) -> None:
            _gtk_vol_state["muted"] = not _gtk_vol_state["muted"]
            _sync_gtk_vol_widgets()
            if nbsc_live_holder["ui"] is not None:
                nbsc_live_holder["ui"]["set_muted"](_gtk_vol_state["muted"])
            else:
                bridge.update_setting("live_nbsc_muted", _gtk_vol_state["muted"])
                bridge.set_live_audio_controls(_gtk_vol_state["vol"] / 100.0, _gtk_vol_state["muted"])

        gtk_vol_scale.connect("value-changed", _on_gtk_vol_changed)
        gtk_vol_mute_btn.connect("clicked", _on_gtk_mute_clicked)
        gtk_vol_box.append(gtk_vol_mute_btn)
        gtk_vol_box.append(gtk_vol_scale)
        gtk_vol_box.append(gtk_vol_pct_lbl)

        gtk_cal_badge_btn = Gtk.Button(label="CAL: STALE - Recalibrate Recommended")
        gtk_cal_badge_btn.add_css_class("cal-badge-btn")
        gtk_cal_badge_btn.add_css_class("cal-badge-stale")
        gtk_cal_badge_btn.add_css_class("telemetry-mono")
        gtk_cal_badge_btn.set_halign(Gtk.Align.END)
        gtk_cal_badge_btn.connect("clicked", lambda *_: switch_section("calibration"))

        _gtk_eject_state: Dict[str, Any] = {"debouncing": False, "timer_done": False, "work_done": False}
        gtk_eject_btn = Gtk.Button(label="Eject CD")
        gtk_eject_btn.add_css_class("secondary-btn")
        gtk_eject_btn.add_css_class("telemetry-mono")
        gtk_eject_btn.set_tooltip_text("Stop active CDDA stream cleanly and eject optical disc (1.5s debounce)")
        gtk_eject_btn.set_halign(Gtk.Align.END)
        gtk_eject_btn.set_visible(bool(_gtk_vol_cfg.get("cd_optical_mode", False)))

        def _maybe_restore_gtk_eject() -> None:
            if _gtk_eject_state.get("timer_done") and _gtk_eject_state.get("work_done"):
                _gtk_eject_state["debouncing"] = False
                gtk_eject_btn.set_label("Eject CD")
                gtk_eject_btn.set_sensitive(True)

        def _on_gtk_header_eject(*_a: Any) -> None:
            if _gtk_eject_state.get("debouncing"):
                return
            _gtk_eject_state["debouncing"] = True
            _gtk_eject_state["timer_done"] = False
            _gtk_eject_state["work_done"] = False
            gtk_eject_btn.set_sensitive(False)
            gtk_eject_btn.set_label("Ejecting...")

            def _bg() -> None:
                try:
                    res = bridge.eject_optical_drive()
                    msg = str(res.get("message", "Eject requested."))
                except Exception as exc:
                    msg = f"Eject error: {exc}"
                    _dispatch_gtk(lambda m=msg: append_log(f"\n[OPTICAL EJECT ERROR] {m}\n"))

                def _finish() -> None:
                    set_status(msg)
                    _gtk_eject_state["work_done"] = True
                    _maybe_restore_gtk_eject()

                _dispatch_gtk(_finish)

            threading.Thread(target=_bg, daemon=True).start()

            def _restore_gtk_eject() -> bool:
                _gtk_eject_state["timer_done"] = True
                _maybe_restore_gtk_eject()
                return False

            GLib.timeout_add(1500, _restore_gtk_eject)

        gtk_eject_btn.connect("clicked", _on_gtk_header_eject)

        cat_top_row.append(cat_hdr_title)
        cat_top_row.append(gtk_vol_box)
        cat_top_row.append(gtk_eject_btn)
        cat_top_row.append(gtk_cal_badge_btn)
        cat_hdr_sub = Gtk.Label(label="", xalign=0)
        cat_hdr_sub.add_css_class("muted-text")
        cat_pills_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        cat_hdr_box.append(cat_top_row)
        cat_hdr_box.append(cat_hdr_sub)
        cat_hdr_box.append(cat_pills_box)
        center_box.append(cat_hdr_box)

        # Scrollable Top Diagnostic & Recovery Panel (Revealed when issues exist)
        diag_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        diag_panel.add_css_class("diag-banner")
        diag_panel.set_visible(False)

        diag_hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        diag_hdr_lbl = Gtk.Label(
            label="Diagnostic & Recovery Mode -- Environment Issues Detected", xalign=0
        )
        diag_hdr_lbl.add_css_class("section-header")
        diag_hdr_row.append(diag_hdr_lbl)
        diag_panel.append(diag_hdr_row)

        diag_sub_lbl = Gtk.Label(
            label="Review the detected missing dependencies, binaries, or broken asset paths below:",
            xalign=0,
        )
        diag_sub_lbl.add_css_class("muted-text")
        diag_panel.append(diag_sub_lbl)

        diag_issue_scroll = Gtk.ScrolledWindow()
        diag_issue_scroll.set_min_content_height(110)
        diag_issue_scroll.set_max_content_height(160)
        diag_issue_tv = Gtk.TextView()
        diag_issue_tv.set_editable(False)
        diag_issue_tv.set_monospace(True)
        diag_issue_tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        diag_issue_buf = diag_issue_tv.get_buffer()
        diag_issue_scroll.set_child(diag_issue_tv)
        diag_panel.append(diag_issue_scroll)

        diag_action_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_diag_run_as_is = Gtk.Button(label="Run As-Is")
        btn_diag_run_as_is.add_css_class("secondary-btn")
        btn_diag_resolve = Gtk.Button(label="Resolve Missing Requirements")
        btn_diag_resolve.add_css_class("action-btn")
        btn_diag_quit = Gtk.Button(label="Quit")
        btn_diag_quit.add_css_class("danger-btn")
        diag_action_row.append(btn_diag_run_as_is)
        diag_action_row.append(btn_diag_resolve)
        diag_action_row.append(btn_diag_quit)
        diag_panel.append(diag_action_row)

        center_box.append(diag_panel)

        # Mode-Exclusive Prompt Card
        prompt_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        prompt_card.add_css_class("prompt-card")
        prompt_card.set_visible(False)

        prompt_lbl = Gtk.Label(label="", xalign=0)
        prompt_lbl.set_wrap(True)
        prompt_card.append(prompt_lbl)

        prompt_btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        prompt_card.append(prompt_btn_row)

        prompt_text_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        prompt_entry = Gtk.Entry()
        prompt_entry.set_hexpand(True)
        prompt_submit_btn = Gtk.Button(label="Submit")
        prompt_submit_btn.add_css_class("action-btn")
        prompt_text_row.append(prompt_entry)
        prompt_text_row.append(prompt_submit_btn)
        prompt_card.append(prompt_text_row)

        center_box.append(prompt_card)

        stack = Gtk.Stack()
        stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        stack.set_transition_duration(90)
        stack.set_vexpand(True)
        stack.set_hexpand(True)
        center_box.append(stack)

        # -------------------------------------------------------------
        # 3. RIGHT-SIDE COLLAPSIBLE TERMINAL PIPELINE DRAWER
        # -------------------------------------------------------------
        pipeline_drawer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        pipeline_drawer.set_size_request(330, -1)
        pipeline_drawer.add_css_class("pipeline-drawer")
        pipeline_drawer.set_visible(False)
        main_hbox.append(pipeline_drawer)

        pipe_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        pipe_title = Gtk.Label(label="SIDE TERMINAL PIPELINE", xalign=0)
        pipe_title.set_hexpand(True)
        pipe_close_btn = Gtk.Button(label="[x] Hide")
        pipe_close_btn.add_css_class("secondary-btn")
        pipe_hdr.append(pipe_title)
        pipe_hdr.append(pipe_close_btn)
        pipeline_drawer.append(pipe_hdr)

        pipe_scroll = Gtk.ScrolledWindow()
        pipe_scroll.set_vexpand(True)
        pipe_tv = Gtk.TextView()
        pipe_tv.set_editable(False)
        pipe_tv.set_monospace(True)
        pipe_tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        pipe_buf = pipe_tv.get_buffer()
        pipe_scroll.set_child(pipe_tv)
        pipeline_drawer.append(pipe_scroll)

        # -------------------------------------------------------------
        # 4. GLOBAL SQUELCH SNACKBAR + BOTTOM STATUS BAR
        # -------------------------------------------------------------
        dcd_snackbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        dcd_snackbar.add_css_class("dcd-snackbar")
        dcd_snackbar.set_cursor_from_name("pointer")
        dcd_snackbar.set_visible(False)

        dcd_snack_badge = Gtk.Label(label="DCD ARMED")
        dcd_snack_badge.add_css_class("dcd-snack-badge")
        dcd_snackbar.append(dcd_snack_badge)

        dcd_snack_lbl = Gtk.Label(label="DCD Armed: Listening for pilot tone...", xalign=0)
        dcd_snack_lbl.set_hexpand(True)
        dcd_snack_lbl.add_css_class("dcd-snack-text")
        dcd_snack_lbl.add_css_class("telemetry-mono")
        dcd_snackbar.append(dcd_snack_lbl)

        dcd_snack_hint = Gtk.Label(label="Open Tape Transport > Record ->", xalign=1)
        dcd_snack_hint.add_css_class("dcd-snack-hint")
        dcd_snackbar.append(dcd_snack_hint)
        outer_vbox.append(dcd_snackbar)

        bottom_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        outer_vbox.append(bottom_bar)

        status_lbl = Gtk.Label(label="Ready. Select a category from the left sidebar.", xalign=0)
        status_lbl.set_hexpand(True)
        status_lbl.add_css_class("status-bar")
        bottom_bar.append(status_lbl)

        dcd_badge = Gtk.Label(label="DCD: OFF")
        dcd_badge.add_css_class("dcd-badge-off")
        dcd_badge.add_css_class("telemetry-mono")
        bottom_bar.append(dcd_badge)

        # Cassette Activity Indicator Badge (wired to cassette_icon.png/.svg)
        activity_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        activity_box.add_css_class("activity-badge")
        activity_box.set_visible(False)
        cas_tex = get_gtk_texture("cassette")
        if cas_tex is not None:
            cas_img = Gtk.Image.new_from_paintable(cas_tex)
            cas_img.set_pixel_size(18)
            activity_box._icon_texture = cas_tex  # Anchor on widget
            activity_box._icon_image = cas_img
            activity_box.append(cas_img)
        activity_txt_lbl = Gtk.Label(label="ACTIVE: Processing...")
        activity_box.append(activity_txt_lbl)
        bottom_bar.append(activity_box)

        def set_busy_indicator(is_busy: bool, label_text: str) -> None:
            def _do() -> bool:
                if not _gtk_alive["ok"]:
                    return False
                if is_busy:
                    activity_txt_lbl.set_text(f"ACTIVE: {label_text}")
                    activity_box.set_visible(True)
                else:
                    activity_box.set_visible(False)
                return False
            GLib.idle_add(_do)

        def append_log(msg: str) -> None:
            def _do() -> bool:
                if not _gtk_alive["ok"]:
                    return False
                end_iter = pipe_buf.get_end_iter()
                pipe_buf.insert(end_iter, msg)
                return False
            GLib.idle_add(_do)

        def set_status(msg: str) -> None:
            def _do() -> bool:
                if not _gtk_alive["ok"]:
                    return False
                status_lbl.set_text(msg)
                return False
            GLib.idle_add(_do)

        prompt_reply_q: "queue.Queue[str]" = queue.Queue()
        dynamic_btns: List[Any] = []

        def ask_prompt(question: str, default: str) -> str:
            def _show() -> bool:
                prompt_lbl.set_text(question)
                for b in list(dynamic_btns):
                    prompt_btn_row.remove(b)
                dynamic_btns.clear()

                mode, btn_specs = classify_prompt(question)
                if mode == "buttons":
                    prompt_text_row.set_visible(False)
                    prompt_btn_row.set_visible(True)
                    for idx_b, (b_label, b_val) in enumerate(btn_specs):
                        btn = Gtk.Button(label=b_label)
                        btn.add_css_class("action-btn" if idx_b == 0 else "secondary-btn")
                        btn.connect("clicked", lambda _b, v=b_val: prompt_reply_q.put(v))
                        prompt_btn_row.append(btn)
                        dynamic_btns.append(btn)
                else:
                    prompt_btn_row.set_visible(False)
                    prompt_text_row.set_visible(True)
                    prompt_entry.set_text(default)

                prompt_card.set_visible(True)
                return False

            GLib.idle_add(_show)
            ans = prompt_reply_q.get()
            GLib.idle_add(lambda: (prompt_card.set_visible(False), False)[1])
            return ans

        def _submit_text_prompt(*_: Any) -> None:
            val = prompt_entry.get_text().strip()
            prompt_reply_q.put(val if val else "y")

        prompt_submit_btn.connect("clicked", _submit_text_prompt)
        prompt_entry.connect("activate", _submit_text_prompt)

        state_files: Dict[str, List[str]] = {
            "to_convert": [],
            "text_files": [],
            "text_wavs": [],
            "modern_audio": [],
            "sid_files": [],
            "videos": [],
            "images": [],
            "retro": [],
            "export": [],
            "rx": [],
        }
        prof_keys = list(PROFILES.keys())
        prof_labels = [PROFILES[k]["name"] for k in prof_keys]
        advanced_widgets: List[Any] = []

        def _gtk_import_packet(
            title: str,
            *,
            dest_dir: Optional[str] = None,
            convert_root: Optional[str] = None,
            allowed_subdirs: Optional[Sequence[str]] = None,
            fallback_subdir: str = "",
            filters: Optional[Sequence[Tuple[str, Sequence[str]]]] = None,
            routed_exts: Optional[Dict[Tuple[str, ...], str]] = None,
        ) -> None:
            def _report(copied: List[str], errors: List[Tuple[str, str]], dest_note: str) -> None:
                refresh_lists()
                if copied:
                    names = ", ".join(os.path.basename(p) for p in copied)
                    set_status(f"Imported {len(copied)} file(s): {names}")
                    append_log(f"\n[IMPORT] Added {len(copied)} file(s) ({dest_note}): {names}\n")
                elif errors:
                    set_status(f"Import failed: {errors[0][1]}")

            if routed_exts is not None:
                def _on_routed(paths: List[str]) -> None:
                    all_copied: List[str] = []
                    all_errs: List[Tuple[str, str]] = []
                    for src_p in paths:
                        low_p = src_p.lower()
                        norm_p = low_p[:-1] if low_p.endswith(".wav.") else low_p
                        is_wav_like = is_nbsc_vault_filename(src_p)
                        target_d = dest_dir or app.to_convert_dir
                        for exts, custom_d in routed_exts.items():
                            if (is_wav_like and ".wav" in exts) or any(norm_p.endswith(e) for e in exts):
                                target_d = custom_d
                                break
                        c_list, e_list = import_files_to_workspace([src_p], target_d)
                        all_copied.extend(c_list)
                        all_errs.extend(e_list)
                    _report(all_copied, all_errs, title)

                open_gtk4_import_dialog(
                    win,
                    title=title,
                    filters=filters,
                    multiple=True,
                    on_selected=_on_routed,
                )
                return

            run_packet_import_flow(
                win,
                title=title,
                dest_dir=dest_dir,
                convert_root=convert_root,
                allowed_subdirs=allowed_subdirs,
                fallback_subdir=fallback_subdir,
                filters=filters,
                multiple=True,
                on_done=lambda c, e: _report(c, e, dest_dir or convert_root or title),
            )

        def _gtk_export_packet(
            title: str,
            src_path: str,
            *,
            empty_msg: str = "No output file available to export yet.",
            clean_nbsc_name: bool = True,
            filters: Optional[Sequence[Tuple[str, Sequence[str]]]] = None,
        ) -> None:
            if not src_path or not os.path.isfile(src_path):
                set_status(empty_msg)
                return
            open_gtk4_export_dialog(
                win,
                src_path=src_path,
                title=title,
                clean_nbsc_name=clean_nbsc_name,
                filters=filters,
                on_exported=lambda dst: (
                    set_status(f"Exported -> {dst}"),
                    append_log(f"\n[EXPORT] Saved deliverable: {dst}\n"),
                ),
                on_error=lambda err: set_status(f"Export failed: {err}"),
            )

        # VIEW 1 (CORE PRIORITY 1): Offline Text & Data Storage (Block-Parsing)
        v_txt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        v_txt.add_css_class("card-panel")
        v_txt.append(make_gtk_section_header("Offline Text & Data Storage (Two-Way FSK Block-Parsing)", "text_storage"))
        d_txt = Gtk.Label(
            label=(
                "Primary Feature: Encode raw text (via the text box below or a .txt/.md file from 'Formatted/Loop_folder/') "
                "into modulated FSK audio blocks (.wav), or decode a modulated .wav back into plain text in the console."
            ),
            xalign=0,
        )
        d_txt.add_css_class("muted-text")
        d_txt.set_wrap(True)
        v_txt.append(d_txt)

        txt_src_card = make_gtk_subcard("TEXT / MARKDOWN SOURCE & BLOCK SIZE")
        txt_meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        txt_meta_row.append(Gtk.Label(label="Doc Name:"))
        txt_doc_entry = Gtk.Entry()
        txt_doc_entry.set_text("offline_note.txt")
        txt_doc_entry.set_hexpand(True)
        txt_meta_row.append(txt_doc_entry)
        txt_meta_row.append(Gtk.Label(label="Block Size (Bytes):"))
        txt_blk_spin = Gtk.SpinButton.new_with_range(64, 2048, 64)
        txt_blk_spin.set_value(256)
        txt_blk_spin.add_css_class("telemetry-mono")
        txt_meta_row.append(txt_blk_spin)
        txt_src_card.append(txt_meta_row)

        txt_in_scroll = Gtk.ScrolledWindow()
        txt_in_scroll.set_min_content_height(85)
        txt_in_tv = Gtk.TextView()
        txt_in_tv.set_monospace(True)
        txt_in_tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        txt_in_buf = txt_in_tv.get_buffer()
        txt_in_scroll.set_child(txt_in_tv)
        txt_src_card.append(txt_in_scroll)
        v_txt.append(txt_src_card)

        txt_wav_card = make_gtk_subcard("MODULATED FSK WAV DECODER & FILE SOURCE")
        txt_dd_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        txt_dd_row.append(Gtk.Label(label=".txt/.md File:", xalign=0))
        txt_file_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        txt_file_dd.set_hexpand(True)
        txt_dd_row.append(txt_file_dd)
        txt_dd_row.append(Gtk.Label(label="Modulated WAV:", xalign=0))
        txt_wav_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        txt_wav_dd.set_hexpand(True)
        txt_dd_row.append(txt_wav_dd)
        txt_wav_card.append(txt_dd_row)
        v_txt.append(txt_wav_card)

        btn_txt_enc_box = make_gtk_action_button("Encode Text Box -> FSK WAV", "code_block", "action-btn")
        btn_txt_enc_file = make_gtk_action_button("Encode Selected .txt/.md -> FSK WAV", "circle_dots", "secondary-btn")
        btn_txt_dec_wav = make_gtk_action_button("Decode Selected WAV -> Plain Text Console", "checkmark", "action-btn")
        btn_txt_imp = make_gtk_action_button("Import Text / WAV...", "file", "secondary-btn")
        btn_txt_exp = make_gtk_action_button("Export Text / WAV...", "cassette", "secondary-btn")
        btn_txt_disc = make_gtk_action_button("Encode to Disc", "play_icon", "secondary-btn")
        gtk_optical_shortcuts.append(btn_txt_disc)
        append_gtk_ribbon(
            v_txt,
            btn_txt_enc_box,
            btn_txt_enc_file,
            btn_txt_dec_wav,
            btn_txt_imp,
            btn_txt_exp,
            btn_txt_disc,
        )

        txt_out_scroll = Gtk.ScrolledWindow()
        txt_out_scroll.set_vexpand(True)
        txt_out_tv = Gtk.TextView()
        txt_out_tv.set_editable(False)
        txt_out_tv.set_monospace(True)
        txt_out_tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        txt_out_buf = txt_out_tv.get_buffer()
        txt_out_scroll.set_child(txt_out_tv)
        v_txt.append(txt_out_scroll)
        stack.add_named(v_txt, "text_storage")

        def set_gtk_text_console(val: str) -> None:
            def _do() -> bool:
                txt_out_buf.set_text(val)
                return False
            GLib.idle_add(_do)

        # VIEW 2 (CORE PRIORITY 2): The "Mystery Cassette" Inspection Sandbox
        v_sand = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        v_sand.add_css_class("card-panel")
        v_sand.append(make_gtk_section_header("The 'Mystery Cassette' Inspection Sandbox (Safe Header Parser)", "sandbox"))
        d_sand = Gtk.Label(
            label=(
                "Safe Header Parsing: Auto-boot and auto-execution are strictly disabled when loading a cassette .wav. "
                "Click '1. Load & Inspect Cassette WAV Header' to identify the payload (Type: Raw Text, Type: SID Audio, "
                "or Type: C64 Game Executable), then manually confirm an action below."
            ),
            xalign=0,
        )
        d_sand.add_css_class("muted-text")
        d_sand.set_wrap(True)
        v_sand.append(d_sand)

        sand_card = make_gtk_subcard("HEADER INSPECTION & MANUAL PAYLOAD CONFIRMATION")
        sand_wav_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        sand_card.append(sand_wav_dd)

        btn_sand_inspect = make_gtk_action_button(
            "1. Load & Inspect Cassette WAV Header", "shield", "action-btn"
        )
        btn_sand_imp_wav = make_gtk_action_button("Import WAV...", "audio", "secondary-btn")
        btn_sand_exp_wav = make_gtk_action_button("Export Inspected WAV...", "cassette", "secondary-btn")
        append_gtk_ribbon(sand_card, btn_sand_inspect, btn_sand_imp_wav, btn_sand_exp_wav)

        btn_sand_parse_txt = make_gtk_action_button("Confirm: Parse Text", "code_block", "secondary-btn")
        btn_sand_play_sid = make_gtk_action_button("Confirm: Play SID", "music", "secondary-btn")
        btn_sand_extract = make_gtk_action_button("Confirm: Extract Files", "checkmark", "secondary-btn")
        btn_sand_boot_game = make_gtk_action_button("Confirm: Boot Game", "joystick_alt", "secondary-btn")
        btn_sand_decode_nbsc = make_gtk_action_button("Confirm: Decode NBSC", "video", "secondary-btn")
        btn_sand_play_retro = make_gtk_action_button("Confirm: Play Retro Tape", "play_icon", "secondary-btn")
        append_gtk_ribbon(
            sand_card,
            btn_sand_parse_txt,
            btn_sand_play_sid,
            btn_sand_extract,
            btn_sand_boot_game,
            btn_sand_decode_nbsc,
            btn_sand_play_retro,
            sep=False,
        )
        v_sand.append(sand_card)

        sand_scroll = Gtk.ScrolledWindow()
        sand_scroll.set_vexpand(True)
        sand_tv = Gtk.TextView()
        sand_tv.set_editable(False)
        sand_tv.set_monospace(True)
        sand_tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        sand_buf = sand_tv.get_buffer()
        sand_scroll.set_child(sand_tv)
        v_sand.append(sand_scroll)
        stack.add_named(v_sand, "sandbox")

        def set_gtk_sandbox_report(val: str) -> None:
            def _do() -> bool:
                sand_buf.set_text(val)
                return False
            GLib.idle_add(_do)

        # VIEW 3 (CORE PRIORITY 3): 4-Stage Filtered Audio -> MIDI -> Retro 3-Voice C64 SID Translator
        v_mtrans = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        v_mtrans.add_css_class("card-panel")
        v_mtrans.append(make_gtk_section_header("Multi-Stage Filtered Audio -> MIDI -> 3-Voice C64 SID Music Translator", "music_trans"))
        d_mtrans = Gtk.Label(
            label=(
                "4-Stage Pipeline: (1) File Parsing -> (2) Multi-Stage Bandwidth Filtering (27-4250 Hz, "
                "full A0-C8 acoustic spectrum) -> (3) Polyphonic MIDI Extraction -> (4) 3-Voice MOS 6581 SID Generation."
            ),
            xalign=0,
        )
        d_mtrans.add_css_class("muted-text")
        d_mtrans.set_wrap(True)
        v_mtrans.append(d_mtrans)

        mtrans_src_card = make_gtk_subcard("SOURCE AUDIO / MIDI & HARDWARE STRESS MODE")
        mtrans_pick_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        mtrans_pick_lbl = Gtk.Label(
            label="Select Modern Audio or MIDI File (.wav, .mp3, .flac, .ogg, .mp4, .mid):",
            xalign=0,
        )
        mtrans_pick_lbl.set_hexpand(True)
        mtrans_pick_hdr.append(mtrans_pick_lbl)
        btn_mtrans_imp = make_gtk_action_button("Import Audio / MIDI / SID...", "music", "secondary-btn")
        mtrans_pick_hdr.append(btn_mtrans_imp)
        mtrans_src_card.append(mtrans_pick_hdr)
        mtrans_audio_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        mtrans_src_card.append(mtrans_audio_dd)

        _gtk_init_cfg = SettingsManager.load()
        mtrans_exp = Gtk.Expander(label="Advanced SID & MIDI Transcription Options")
        mtrans_exp.set_expanded(False)
        mtrans_exp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        mtrans_title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        mtrans_title_row.append(Gtk.Label(label="SID Track Title:"))
        mtrans_title_entry = Gtk.Entry()
        mtrans_title_entry.set_placeholder_text("Custom C64 3-Voice SID Title")
        mtrans_title_entry.set_hexpand(True)
        mtrans_title_row.append(mtrans_title_entry)

        mtrans_title_row.append(Gtk.Label(label="Max Conv (s):"))
        mtrans_conv_adj = Gtk.Adjustment(value=float(_gtk_init_cfg.get("music_conversion_max_duration", 120)), lower=10, upper=600, step_increment=10, page_increment=30)
        mtrans_conv_spin = Gtk.SpinButton(adjustment=mtrans_conv_adj, climb_rate=1, digits=0)
        mtrans_conv_spin.add_css_class("telemetry-mono")
        mtrans_title_row.append(mtrans_conv_spin)

        mtrans_title_row.append(Gtk.Label(label="Playback (s):"))
        mtrans_play_adj = Gtk.Adjustment(value=float(_gtk_init_cfg.get("sid_playback_duration", 60)), lower=5, upper=600, step_increment=5, page_increment=15)
        mtrans_play_spin = Gtk.SpinButton(adjustment=mtrans_play_adj, climb_rate=1, digits=0)
        mtrans_play_spin.add_css_class("telemetry-mono")
        mtrans_title_row.append(mtrans_play_spin)
        mtrans_exp_box.append(mtrans_title_row)

        mtrans_checks_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        mtrans_omni_chk = Gtk.CheckButton(label="Omni-Transcription (Voice-to-MIDI)")
        mtrans_omni_chk.set_active(bool(_gtk_init_cfg.get("omni_mode", False)))
        mtrans_omni_chk.set_tooltip_text("Bypass HPSS drum separation and feed 100% of raw mixed audio (including vocals & drums) directly into the CQT pitch-tracker")
        mtrans_checks_row.append(mtrans_omni_chk)
        mtrans_exp_box.append(mtrans_checks_row)

        # Legato Note Smoothing & Transient Blip Filter Row (Tweakable in GUI & Settings)
        mtrans_legato_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        mtrans_legato_row.append(Gtk.Label(label="Legato Merge Gap (ms):"))
        mtrans_legato_adj = Gtk.Adjustment(
            value=float(_gtk_init_cfg.get("legato_gap_ms", 80)),
            lower=0,
            upper=300,
            step_increment=5,
            page_increment=20,
        )
        mtrans_legato_spin = Gtk.SpinButton(adjustment=mtrans_legato_adj, climb_rate=1, digits=0)
        mtrans_legato_spin.add_css_class("telemetry-mono")
        mtrans_legato_row.append(mtrans_legato_spin)

        mtrans_legato_row.append(Gtk.Label(label="Min Blip Filter (ms):"))
        mtrans_blip_adj = Gtk.Adjustment(
            value=float(_gtk_init_cfg.get("min_blip_duration_ms", 30)),
            lower=0,
            upper=200,
            step_increment=5,
            page_increment=10,
        )
        mtrans_blip_spin = Gtk.SpinButton(adjustment=mtrans_blip_adj, climb_rate=1, digits=0)
        mtrans_blip_spin.add_css_class("telemetry-mono")
        mtrans_legato_row.append(mtrans_blip_spin)

        mtrans_legato_hint = Gtk.Label(
            label="(Merges same-pitch gaps <= gap ms; drops transient blips < min ms; Auto HDR Sweep <=500 loops)",
            xalign=0,
        )
        mtrans_legato_hint.add_css_class("muted-text")
        mtrans_legato_row.append(mtrans_legato_hint)
        mtrans_exp_box.append(mtrans_legato_row)
        mtrans_exp.set_child(mtrans_exp_box)
        mtrans_src_card.append(mtrans_exp)

        # Hardware Stress Mode Selector Row ([Safe], [Stressful], [Damaging])
        gtk_stress_state = {"mode": _stress_api().normalize(_gtk_init_cfg.get("sid_stress_mode", "safe"))}
        stress_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        stress_hdr_lbl = Gtk.Label(label="Hardware Stress Mode:", xalign=0)
        stress_hdr_lbl.add_css_class("sidebar-title")
        stress_bar.append(stress_hdr_lbl)

        gtk_stress_btns: Dict[str, Any] = {}
        stress_icon_map = {
            "safe": "shield",
            "stressful": "volume_knob",
            "damaging": "skull_alt",
        }
        stress_active_css = {
            "safe": "stress-safe-active",
            "stressful": "stress-stressful-active",
            "damaging": "stress-damaging-active",
        }

        stress_desc_lbl = Gtk.Label(label="", xalign=0)
        stress_desc_lbl.add_css_class("muted-text")
        stress_desc_lbl.set_wrap(True)

        def set_gtk_stress_mode(mode_key: str) -> None:
            api = _stress_api()
            norm_k = api.normalize(mode_key)
            gtk_stress_state["mode"] = norm_k
            prof_d = api.get_profile(norm_k)
            stress_desc_lbl.set_text(f"{prof_d['label']} Mode: {prof_d['description']}")
            for k, btn_w in gtk_stress_btns.items():
                for cls_name in stress_active_css.values():
                    btn_w.remove_css_class(cls_name)
                if k == norm_k:
                    btn_w.add_css_class(stress_active_css[k])

        for s_key in _stress_api().ALL_MODES:
            s_prof = _stress_api().get_profile(s_key)
            s_btn = make_gtk_action_button(s_prof["label"], stress_icon_map[s_key], "stress-btn")
            s_btn.connect("clicked", lambda _b, mk=s_key: set_gtk_stress_mode(mk))
            stress_bar.append(s_btn)
            gtk_stress_btns[s_key] = s_btn

        set_gtk_stress_mode(gtk_stress_state["mode"])
        mtrans_src_card.append(stress_bar)
        mtrans_src_card.append(stress_desc_lbl)
        v_mtrans.append(mtrans_src_card)

        # Iterative 4-Stage Conversion Progress Bar Card (File Parsing -> Filtering -> MIDI Extraction -> SID Generation)
        mtrans_prog_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        mtrans_prog_card.add_css_class("progress-card")
        mtrans_prog_lbl = Gtk.Label(
            label="Conversion Stage: Idle (0%) -- Ready: File Parsing -> Filtering -> MIDI Extraction -> SID Generation",
            xalign=0,
        )
        mtrans_prog_lbl.add_css_class("progress-stage-label")
        mtrans_prog_lbl.add_css_class("telemetry-mono")
        mtrans_prog_lbl.set_wrap(True)
        mtrans_prog_bar = Gtk.ProgressBar()
        mtrans_prog_bar.set_fraction(0.0)
        mtrans_prog_bar.set_show_text(False)
        mtrans_prog_card.append(mtrans_prog_lbl)
        mtrans_prog_card.append(mtrans_prog_bar)
        v_mtrans.append(mtrans_prog_card)

        def update_gtk_progress(fraction: float, stage_text: str) -> None:
            def _do() -> bool:
                clamped = max(0.0, min(1.0, float(fraction)))
                pct = int(round(clamped * 100.0))
                mtrans_prog_bar.set_fraction(clamped)
                mtrans_prog_lbl.set_text(f"[{pct:3d}%] {stage_text}")
                return False
            GLib.idle_add(_do)

        mtrans_pipe_card = make_gtk_subcard("EXTRACTION & 3-VOICE C64 SID PIPELINE")
        mtrans_pipe_card.append(Gtk.Label(label="Playable .sid Files in 'Formatted/Music/':", xalign=0))
        mtrans_sid_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        mtrans_pipe_card.append(mtrans_sid_dd)

        mtrans_blocks_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        mtrans_blocks_row.set_halign(Gtk.Align.START)

        # Block 1 (Modern): Extract Audio -> MIDI + Keep Extracted MIDI
        mtrans_modern_block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        mtrans_modern_block.add_css_class("mtrans-block")
        modern_blk_hdr = Gtk.Label(label="BLOCK 1: MODERN (MIDI EXTRACTION)", xalign=0)
        modern_blk_hdr.add_css_class("mtrans-block-title")
        mtrans_modern_block.append(modern_blk_hdr)

        modern_ctrl_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        modern_ctrl_row.set_halign(Gtk.Align.START)
        btn_mtrans_midi_only = make_gtk_action_button("Extract Audio -> MIDI", "code_block", "secondary-btn")
        btn_mtrans_exp_mid = make_gtk_action_button("Export .mid...", "code_block", "secondary-btn")
        mtrans_keep_midi_chk = Gtk.CheckButton(label="Keep Extracted MIDI")
        mtrans_keep_midi_chk.set_active(bool(_gtk_init_cfg.get("keep_extracted_midi", True)))
        modern_ctrl_row.append(btn_mtrans_midi_only)
        modern_ctrl_row.append(btn_mtrans_exp_mid)
        modern_ctrl_row.append(mtrans_keep_midi_chk)
        mtrans_modern_block.append(modern_ctrl_row)
        mtrans_blocks_row.append(mtrans_modern_block)

        mtrans_vsep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        mtrans_vsep.add_css_class("block-sep-v")
        mtrans_blocks_row.append(mtrans_vsep)

        # Block 2 (Retro): Convert -> .sid, Play .sid, Stop, Encode to Tape, Export .prg + .sid/.wav Export
        mtrans_retro_block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        mtrans_retro_block.add_css_class("mtrans-block")
        retro_blk_hdr = Gtk.Label(label="BLOCK 2: RETRO (COMMODORE 64 3-VOICE SID)", xalign=0)
        retro_blk_hdr.add_css_class("mtrans-block-title")
        mtrans_retro_block.append(retro_blk_hdr)

        retro_ctrl_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        retro_ctrl_row.set_halign(Gtk.Align.START)
        btn_mtrans_run = make_gtk_action_button("Convert to 3-Voice .sid", "music", "action-btn")
        btn_mtrans_play = make_gtk_action_button("Play .sid", "volume_high", "secondary-btn")
        btn_mtrans_stop = make_gtk_action_button("Stop", "volume_none", "secondary-btn")
        btn_mtrans_enc = make_gtk_action_button("Encode to Tape", "cassette", "secondary-btn")
        btn_mtrans_prg = make_gtk_action_button("Export .prg", "joystick", "secondary-btn")
        retro_ctrl_row.append(btn_mtrans_run)
        retro_ctrl_row.append(btn_mtrans_play)
        retro_ctrl_row.append(btn_mtrans_stop)
        retro_ctrl_row.append(btn_mtrans_enc)
        retro_ctrl_row.append(btn_mtrans_prg)
        mtrans_retro_block.append(retro_ctrl_row)

        retro_io_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        retro_io_row.set_halign(Gtk.Align.START)
        btn_mtrans_exp_sid = make_gtk_action_button("Export .sid...", "music", "secondary-btn")
        btn_mtrans_exp_wav = make_gtk_action_button("Export .wav...", "audio", "secondary-btn")
        retro_io_row.append(btn_mtrans_exp_sid)
        retro_io_row.append(btn_mtrans_exp_wav)
        mtrans_retro_block.append(retro_io_row)
        mtrans_blocks_row.append(mtrans_retro_block)

        mtrans_pipe_card.append(mtrans_blocks_row)
        v_mtrans.append(mtrans_pipe_card)

        mtrans_scroll = Gtk.ScrolledWindow()
        mtrans_scroll.set_vexpand(True)
        mtrans_tv = Gtk.TextView()
        mtrans_tv.set_editable(False)
        mtrans_tv.set_monospace(True)
        mtrans_tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        mtrans_buf = mtrans_tv.get_buffer()
        mtrans_scroll.set_child(mtrans_tv)
        v_mtrans.append(mtrans_scroll)
        stack.add_named(v_mtrans, "music_trans")

        def set_gtk_mtrans_log(val: str) -> None:
            def _do() -> bool:
                mtrans_buf.set_text(val)
                return False
            GLib.idle_add(_do)

        # VIEW 1: Convert to Tape
        v_conv = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_conv.add_css_class("card-panel")
        v_conv.append(make_gtk_section_header("Convert Files to Cassette Audio (All Formats & Images)", "convert"))
        d1 = Gtk.Label(
            label=(
                "Select any file from 'Convert/' (documents, archives, images, videos, or retro binaries) "
                "or convert the entire folder into a sequential bulk tape album."
            ),
            xalign=0,
        )
        d1.add_css_class("muted-text")
        d1.set_wrap(True)
        v_conv.append(d1)

        conv_card = make_gtk_subcard("SOURCE FILE & BAUD PROFILE")
        conv_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        conv_card.append(conv_dd)

        conv_adv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        conv_opts = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        conv_opts.append(Gtk.Label(label="Baud Profile:"))
        conv_prof_dd = Gtk.DropDown(model=Gtk.StringList.new(prof_labels))
        conv_prof_dd.set_selected(1)
        conv_opts.append(conv_prof_dd)
        conv_voice_chk = Gtk.CheckButton(label="Spoken Voice Announcement")
        conv_voice_chk.set_active(True)
        conv_opts.append(conv_voice_chk)
        conv_adv_box.append(conv_opts)

        conv_name_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        conv_name_row.append(Gtk.Label(label="Output WAV Name (optional):"))
        conv_out_entry = Gtk.Entry()
        conv_out_entry.set_placeholder_text("tape_output.wav")
        conv_out_entry.set_hexpand(True)
        conv_name_row.append(conv_out_entry)
        conv_adv_box.append(conv_name_row)
        conv_card.append(conv_adv_box)
        advanced_widgets.append(conv_adv_box)
        v_conv.append(conv_card)

        btn_conv_one = make_gtk_action_button("Convert Selected File", "checkmark", "action-btn")
        btn_conv_all = make_gtk_action_button("Bulk Convert ALL Files in 'Convert/'", "circle_dots", "secondary-btn")
        btn_conv_imp = make_gtk_action_button("Import Files...", "file", "secondary-btn")
        btn_conv_exp = make_gtk_action_button("Export Archive WAV...", "cassette", "secondary-btn")
        btn_conv_disc = make_gtk_action_button("Encode to Disc", "play_icon", "secondary-btn")
        gtk_optical_shortcuts.append(btn_conv_disc)
        append_gtk_ribbon(v_conv, btn_conv_one, btn_conv_all, btn_conv_imp, btn_conv_exp, btn_conv_disc)
        stack.add_named(v_conv, "convert")

        # VIEW 2: Video Archival (10-Stage Video Crusher & Image Format Converter)
        v_crush = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_crush.add_css_class("card-panel")
        v_crush.append(make_gtk_section_header("Video Archival -- 10-Stage Crusher & Image Format Converter", "crush"))
        d2 = Gtk.Label(
            label=(
                "Videos: 10-Stage progressive incremental pipeline (-50px width, -5 FPS, or both per turn for KCS archival). "
                "Images: Keep as original bit-exact format or convert for simplicity to compact .jpg."
            ),
            xalign=0,
        )
        d2.add_css_class("muted-text")
        d2.set_wrap(True)
        v_crush.append(d2)

        crush_vid_card = make_gtk_subcard("10-STAGE VIDEO CRUSHER & KCS ARCHIVAL")
        crush_vid_card.append(Gtk.Label(label="Video Files in 'Convert/':", xalign=0))
        crush_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        crush_vid_card.append(crush_dd)

        inc_counter_lbl = Gtk.Label(
            label="Increments Taken: 0 | Active Limiter: Infinite (0)",
            xalign=0,
        )
        inc_counter_lbl.add_css_class("sidebar-title")
        inc_counter_lbl.add_css_class("telemetry-mono")
        crush_vid_card.append(inc_counter_lbl)

        crush_opts = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        crush_opts.append(Gtk.Label(label="Target KCS Baud Profile:"))
        crush_prof_dd = Gtk.DropDown(model=Gtk.StringList.new(prof_labels))
        crush_prof_dd.set_selected(1)
        crush_opts.append(crush_prof_dd)
        crush_vid_card.append(crush_opts)
        advanced_widgets.append(crush_opts)

        btn_crush_run = make_gtk_action_button("Downscale Video (10-Stage Incremental)", "dots_h", "action-btn")
        btn_crush_mono = make_gtk_action_button("Convert Video to Monochrome (B&W)", "cog", "secondary-btn")
        append_gtk_ribbon(crush_vid_card, btn_crush_run, btn_crush_mono, sep=False)
        v_crush.append(crush_vid_card)

        crush_img_card = make_gtk_subcard("IMAGE FORMAT CONVERTER")
        crush_img_card.append(Gtk.Label(label="Image Files in 'Convert/' (.png, .jpg, .bmp, .webp, .tiff, .svg):", xalign=0))
        img_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        crush_img_card.append(img_dd)
        btn_img_convert = make_gtk_action_button("Simplify / Convert Selected Image (.jpg)", "video", "secondary-btn")
        append_gtk_ribbon(crush_img_card, btn_img_convert, sep=False)
        v_crush.append(crush_img_card)
        stack.add_named(v_crush, "crush")

        # SECONDARY / OPTIONAL VIEW: Legacy / Games Emulation
        v_games = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_games.add_css_class("card-panel")
        v_games.append(make_gtk_section_header("Legacy / Games (Optional Retro Emulation -- Export/Retro/)", "games"))
        d_games = Gtk.Label(
            label=(
                "Secondary Optional Feature: Staged in 'Export/Retro/' (e.g. 'a_mind_is_born.prg'). "
                "Auto-boot on cassette .wav load is disabled; loading a tape recording inspects headers in the Sandbox "
                "and requires explicit manual confirmation before booting."
            ),
            xalign=0,
        )
        d_games.add_css_class("muted-text")
        d_games.set_wrap(True)
        v_games.append(d_games)

        games_card = make_gtk_subcard("LEGACY BINARY & TAPE HARDWARE SELECTOR")
        games_card.append(Gtk.Label(label="Select Legacy Binary (Export/Retro/, Convert/, or root):", xalign=0))
        retro_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        games_card.append(retro_dd)

        games_card.append(Gtk.Label(label="Or Select Cassette WAV Recording to Inspect in Sandbox (Manual Confirm):", xalign=0))
        retro_tape_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        games_card.append(retro_tape_dd)
        v_games.append(games_card)

        btn_retro_inspect = make_gtk_action_button("Inspect Hardware", "shield", "secondary-btn")
        btn_retro_emulate = make_gtk_action_button("Boot / Emulate Legacy Binary", "joystick_alt", "action-btn")
        btn_retro_encode = make_gtk_action_button("Encode -> Cassette WAV", "cassette", "secondary-btn")
        btn_retro_load_tape = make_gtk_action_button("Inspect Tape WAV in Sandbox", "games", "secondary-btn")
        btn_retro_imp = make_gtk_action_button("Import Retro / WAV...", "games", "secondary-btn")
        btn_retro_exp = make_gtk_action_button("Export Retro File...", "joystick", "secondary-btn")
        append_gtk_ribbon(
            v_games,
            btn_retro_inspect,
            btn_retro_emulate,
            btn_retro_encode,
            btn_retro_load_tape,
            btn_retro_imp,
            btn_retro_exp,
        )

        retro_scroll = Gtk.ScrolledWindow()
        retro_scroll.set_vexpand(True)
        retro_tv = Gtk.TextView()
        retro_tv.set_editable(False)
        retro_tv.set_monospace(True)
        retro_tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        retro_buf = retro_tv.get_buffer()
        retro_scroll.set_child(retro_tv)
        v_games.append(retro_scroll)
        stack.add_named(v_games, "games")

        def set_gtk_retro_report(txt: str) -> None:
            def _do() -> bool:
                if _gtk_alive["ok"]:
                    retro_buf.set_text(txt)
                return False
            GLib.idle_add(_do)

        # VIEW 3: Play to Deck
        v_play = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_play.add_css_class("card-panel")
        v_play.append(make_gtk_section_header("Play Audio to Physical Cassette Deck", "play"))
        d3 = Gtk.Label(
            label="Streams a generated .wav file from 'Export/' out of your configured Output jack after a countdown.",
            xalign=0,
        )
        d3.add_css_class("muted-text")
        v_play.append(d3)

        play_card = make_gtk_subcard("EXPORT WAV STREAM & COUNTDOWN")
        play_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        play_card.append(play_dd)

        play_cd_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        play_cd_row.append(Gtk.Label(label="Countdown Seconds:"))
        play_cd_spin = Gtk.SpinButton.new_with_range(1, 30, 1)
        play_cd_spin.set_value(5)
        play_cd_spin.add_css_class("telemetry-mono")
        play_cd_row.append(play_cd_spin)
        play_card.append(play_cd_row)
        advanced_widgets.append(play_cd_row)
        v_play.append(play_card)

        btn_play_run = make_gtk_action_button("Start Countdown & Stream to Tape Deck", "volume_high", "action-btn")
        append_gtk_ribbon(v_play, btn_play_run)
        stack.add_named(v_play, "play")

        # VIEW 4: Record from Deck
        v_rec = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_rec.add_css_class("card-panel")
        v_rec.append(make_gtk_section_header("Record Audio from Physical Cassette Deck", "record"))
        d4 = Gtk.Label(
            label="Captures 48 kHz 16-bit mono PCM audio from your configured Input jack into 'Convert/Loop_folder/'.",
            xalign=0,
        )
        d4.add_css_class("muted-text")
        v_rec.append(d4)

        rec_card = make_gtk_subcard("MANUAL TIMED RECORDING")
        rec_name_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        rec_name_row.append(Gtk.Label(label="Output WAV Name:"))
        rec_name_entry = Gtk.Entry()
        rec_name_entry.set_placeholder_text("tape_recording.wav (optional)")
        rec_name_entry.set_hexpand(True)
        rec_name_row.append(rec_name_entry)
        rec_card.append(rec_name_row)
        advanced_widgets.append(rec_name_row)

        rec_dur_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        rec_dur_row.append(Gtk.Label(label="Recording Duration (seconds):"))
        rec_dur_spin = Gtk.SpinButton.new_with_range(3, 1800, 5)
        rec_dur_spin.set_value(15)
        rec_dur_spin.add_css_class("telemetry-mono")
        rec_dur_row.append(rec_dur_spin)
        rec_card.append(rec_dur_row)

        btn_rec_run = make_gtk_action_button("Start Recording from Tape Deck", "microphone", "action-btn")
        append_gtk_ribbon(rec_card, btn_rec_run, sep=False)
        v_rec.append(rec_card)

        # Auto-Decode Squelch Daemon (DCD) Card inside Record View
        dcd_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        dcd_panel.add_css_class("dcd-panel")
        dcd_title_lbl = Gtk.Label(
            label="Auto-Decode Squelch Daemon (Carrier Detect / DCD)",
            xalign=0,
        )
        dcd_title_lbl.add_css_class("section-header")
        dcd_panel.append(dcd_title_lbl)

        dcd_desc_lbl = Gtk.Label(
            label=(
                "Maintains a 5.0-second rolling FFT buffer from the active input device. "
                "When a sustained retro tape pilot leader locks, it automatically captures and decodes incoming data."
            ),
            xalign=0,
        )
        dcd_desc_lbl.add_css_class("muted-text")
        dcd_desc_lbl.set_wrap(True)
        dcd_panel.append(dcd_desc_lbl)

        dcd_telemetry_lbl = Gtk.Label(
            label="State: STOPPED | Rolling Buffer: 0.0s / 5.0s | Peak FFT: 0 Hz",
            xalign=0,
        )
        dcd_telemetry_lbl.add_css_class("progress-stage-label")
        dcd_telemetry_lbl.add_css_class("telemetry-mono")
        dcd_panel.append(dcd_telemetry_lbl)

        dcd_buf_bar = Gtk.ProgressBar()
        dcd_buf_bar.set_fraction(0.0)
        dcd_panel.append(dcd_buf_bar)

        dcd_result_lbl = Gtk.Label(label="Waiting for pilot carrier...", xalign=0)
        dcd_result_lbl.add_css_class("muted-text")
        dcd_result_lbl.add_css_class("telemetry-mono")
        dcd_result_lbl.set_wrap(True)
        dcd_panel.append(dcd_result_lbl)

        dcd_signal_warn_lbl = Gtk.Label(
            label="Standby -- Arm DCD or Live Scope to monitor incoming cassette audio.",
            xalign=0,
        )
        dcd_signal_warn_lbl.add_css_class("dcd-warning-banner")
        dcd_signal_warn_lbl.add_css_class("telemetry-mono")
        dcd_signal_warn_lbl.set_wrap(True)
        dcd_panel.append(dcd_signal_warn_lbl)

        gtk_vis_state: Dict[str, Any] = {
            "waveform": [0.0] * 48,
            "bars": [0.0] * 24,
            "locked": False,
            "monitoring": False,
            "peak_hz": 0.0,
            "rms_db": -96.0,
        }

        def _draw_gtk_vis(_area: Any, cr: Any, w: int, h: int) -> None:
            cr.set_source_rgb(0.035, 0.035, 0.047)
            cr.rectangle(0, 0, w, h)
            cr.fill()
            mid_y = max(40.0, h * 0.46)
            cr.set_source_rgb(0.16, 0.08, 0.10)
            cr.set_line_width(1.0)
            cr.move_to(4, mid_y)
            cr.line_to(max(4, w - 4), mid_y)
            cr.stroke()

            locked = bool(gtk_vis_state["locked"])
            w_pts = gtk_vis_state["waveform"]
            n_w = len(w_pts)
            if n_w >= 2:
                if locked:
                    cr.set_source_rgb(0.98, 0.57, 0.24)
                else:
                    cr.set_source_rgb(0.93, 0.26, 0.26)
                cr.set_line_width(1.8)
                amp_h = max(8.0, (mid_y - 10.0) * 0.45)
                mid_top = mid_y * 0.5
                for i, val in enumerate(w_pts):
                    x = 6.0 + max(1.0, w - 12.0) * (i / float(n_w - 1))
                    y = mid_top - max(-1.0, min(1.0, float(val))) * amp_h
                    if i == 0:
                        cr.move_to(x, y)
                    else:
                        cr.line_to(x, y)
                cr.stroke()

            bars = gtk_vis_state["bars"]
            n_b = len(bars)
            if n_b > 0:
                slot = max(4.0, w - 12.0) / float(n_b)
                bot_h = max(12.0, h - mid_y - 18.0)
                y1 = h - 12.0
                for i, mag in enumerate(bars):
                    m = max(0.0, min(1.0, float(mag)))
                    bar_h = max(2.0, m * bot_h)
                    x0 = 6.0 + i * slot + 1.0
                    bw = max(2.0, slot - 2.0)
                    if m > 0.72:
                        cr.set_source_rgb(0.98, 0.75, 0.14)
                    elif m > 0.35:
                        cr.set_source_rgb(0.92, 0.34, 0.05)
                    else:
                        cr.set_source_rgb(0.60, 0.11, 0.11)
                    cr.rectangle(x0, y1 - bar_h, bw, bar_h)
                    cr.fill()

            cr.set_source_rgb(0.65, 0.65, 0.70)
            cr.set_font_size(9.5)
            cr.move_to(8, h - 3)
            cr.show_text("30 Hz .. 12 kHz (Tape Passband)")
            cr.move_to(max(12.0, w - 135.0), 12)
            cr.show_text(f"{gtk_vis_state['peak_hz']:.0f} Hz | {gtk_vis_state['rms_db']:.1f} dBFS")

        dcd_vis_area = Gtk.DrawingArea()
        dcd_vis_area.set_content_height(118)
        dcd_vis_area.set_hexpand(True)
        dcd_vis_area.add_css_class("dcd-vis-frame")
        dcd_vis_area.set_draw_func(_draw_gtk_vis)
        dcd_panel.append(dcd_vis_area)

        dcd_opt_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        dcd_monitor_chk = Gtk.CheckButton(label="Monitor Scope Only (No Decode)")
        dcd_monitor_chk.set_active(False)
        dcd_opt_row.append(dcd_monitor_chk)
        dcd_cue_chk = Gtk.CheckButton(label="Gentle Signal Cue")
        dcd_cue_chk.set_active(True)
        dcd_opt_row.append(dcd_cue_chk)
        dcd_retro_play_chk = Gtk.CheckButton(label="Auto-Play Retro Cassettes")
        dcd_retro_play_chk.set_active(False)
        dcd_opt_row.append(dcd_retro_play_chk)
        dcd_panel.append(dcd_opt_row)

        gtk_mon_en_0, gtk_mon_dev_0 = DeviceManager.get_monitor_config()
        gtk_hw_sync: Dict[str, Any] = {"busy": False, "apply": None}
        dcd_loopback_chk = Gtk.CheckButton(label="Monitor Audio (Reely Route)")
        dcd_loopback_chk.set_active(bool(gtk_mon_en_0))
        dcd_loopback_chk.connect(
            "toggled",
            lambda chk: (
                None
                if gtk_hw_sync["busy"]
                else (
                    gtk_hw_sync["apply"](True, bool(chk.get_active()))
                    if gtk_hw_sync["apply"] is not None
                    else None
                )
            ),
        )
        dcd_panel.append(dcd_loopback_chk)

        btn_dcd_toggle = make_gtk_action_button(
            "Arm Auto-Decode Squelch (5s Rolling DCD)", "microphone_alt", "action-btn"
        )
        btn_dcd_finish = make_gtk_action_button(
            "Finish & Decode Now", "checkmark", "secondary-btn"
        )
        btn_dcd_finish.set_sensitive(False)
        btn_dcd_abort = make_gtk_action_button(
            "Force Abort / Reset", "skull", "danger-btn"
        )
        append_gtk_ribbon(dcd_panel, btn_dcd_toggle, btn_dcd_finish, btn_dcd_abort, sep=False)
        v_rec.append(dcd_panel)
        stack.add_named(v_rec, "record")

        # VIEW 4b: Optical Disc (Red Book CD-R / CD-RW Burn & Queue)
        v_optical_disc = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_optical_disc.add_css_class("card-panel")
        stack.add_named(v_optical_disc, "optical_disc")

        # VIEW 5: Decode & Restore
        v_dec = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_dec.add_css_class("card-panel")
        v_dec.append(make_gtk_section_header("Decode & Restore Files from Tape Audio", "decode"))
        d5 = Gtk.Label(
            label="Scans recordings in 'Convert/Loop_folder/' (or 'Export/'), verifies CRC32 & SHA-256 hashes, and extracts files into 'Formatted/'.",
            xalign=0,
        )
        d5.add_css_class("muted-text")
        d5.set_wrap(True)
        v_dec.append(d5)

        dec_card = make_gtk_subcard("MODULATED WAV SOURCE & BAUD PROFILE")
        dec_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        dec_card.append(dec_dd)

        dec_opts = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        dec_opts.append(Gtk.Label(label="Baud Profile:"))
        dec_prof_dd = Gtk.DropDown(model=Gtk.StringList.new(prof_labels))
        dec_prof_dd.set_selected(1)
        dec_opts.append(dec_prof_dd)
        dec_card.append(dec_opts)
        advanced_widgets.append(dec_opts)
        v_dec.append(dec_card)

        btn_dec_run = make_gtk_action_button("Demodulate & Restore Files", "checkmark", "action-btn")
        btn_dec_imp = make_gtk_action_button("Import WAV...", "audio", "secondary-btn")
        btn_dec_exp = make_gtk_action_button("Export Restored File...", "checkmark", "secondary-btn")
        btn_dec_swipe = make_gtk_action_button("Full Disc Swipe (Archival)", "play_icon", "secondary-btn")
        gtk_optical_shortcuts.append(btn_dec_swipe)
        append_gtk_ribbon(v_dec, btn_dec_run, btn_dec_imp, btn_dec_exp, btn_dec_swipe)
        stack.add_named(v_dec, "decode")

        # VIEW 6: Audio Hardware
        v_hw = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_hw.add_css_class("card-panel")
        v_hw.append(make_gtk_section_header("Audio Hardware Selection & Cable VU Meter", "hardware"))

        sources, sinks = DeviceManager.get_devices()
        active_in, active_out = DeviceManager.get_active_devices()

        hw_io_card = make_gtk_subcard("TAPE DECK AUDIO I/O")
        hw_io_card.append(Gtk.Label(label="Input Device (Record FROM Cassette Deck):", xalign=0))
        in_dd = Gtk.DropDown(
            model=Gtk.StringList.new([f"{s.get('desc', s['name'])} [ID:{s['id']}]" for s in sources])
        )
        for idx, s in enumerate(sources):
            if s["name"] == active_in.get("name"):
                in_dd.set_selected(idx)
                break
        hw_io_card.append(in_dd)

        hw_io_card.append(Gtk.Label(label="Output Device (Play TO Cassette Deck):", xalign=0))
        out_dd = Gtk.DropDown(
            model=Gtk.StringList.new([f"{s.get('desc', s['name'])} [ID:{s['id']}]" for s in sinks])
        )
        for idx, s in enumerate(sinks):
            if s["name"] == active_out.get("name"):
                out_dd.set_selected(idx)
                break
        hw_io_card.append(out_dd)
        v_hw.append(hw_io_card)

        hw_mon_card = make_gtk_subcard("REELY ROUTE MONITORING & FEEDBACK LOOP GUARD")
        mon_sink_labels = ["None (Disabled)"] + [f"{s.get('desc', s['name'])} [ID:{s['id']}]" for s in sinks]
        hw_mon_card.append(Gtk.Label(label="Monitor Output (Reely Route - Headphones/Speakers):", xalign=0))
        mon_dd = Gtk.DropDown(model=Gtk.StringList.new(mon_sink_labels))
        mon_sel_idx = 0
        if gtk_mon_dev_0 is not None:
            for idx, s in enumerate(sinks):
                if DeviceManager.is_same_device(s, gtk_mon_dev_0):
                    mon_sel_idx = idx + 1
                    break
        mon_dd.set_selected(mon_sel_idx)
        hw_mon_card.append(mon_dd)

        hw_mon_chk = Gtk.CheckButton(label="Monitor Audio (Reely Route)")
        hw_mon_chk.set_active(bool(gtk_mon_en_0))
        hw_mon_card.append(hw_mon_chk)

        mon_guard_lbl = Gtk.Label(label="", xalign=0)
        mon_guard_lbl.add_css_class("muted-text")
        mon_guard_lbl.add_css_class("telemetry-mono")
        mon_guard_lbl.set_wrap(True)
        hw_mon_card.append(mon_guard_lbl)
        v_hw.append(hw_mon_card)

        def on_hw_changed(configure_live: bool = True, desired_mon: Optional[bool] = None) -> None:
            if gtk_hw_sync["busy"]:
                return
            i_idx = in_dd.get_selected()
            o_idx = out_dd.get_selected()
            m_idx = mon_dd.get_selected()
            c_in = sources[i_idx] if 0 <= i_idx < len(sources) else active_in
            c_out = sinks[o_idx] if 0 <= o_idx < len(sinks) else active_out
            c_mon = sinks[m_idx - 1] if 1 <= m_idx <= len(sinks) else None

            req_mon = bool(hw_mon_chk.get_active() if desired_mon is None else desired_mon)
            ok_route, guard_msg = ReelyRouteMonitor.validate_route(c_out, c_mon)
            if req_mon and not ok_route:
                req_mon = False
                mon_guard_lbl.set_text(f"BLOCKED (Feedback Loop Guard): {guard_msg}")
                set_status(guard_msg)
            elif not ok_route:
                mon_guard_lbl.set_text(f"Monitor Guard: {guard_msg}")
            elif req_mon:
                mon_guard_lbl.set_text(f"Reely Route Active -> '{c_mon.get('desc', c_mon['name'])}' (Auto-mutes on TX)")
            else:
                mon_guard_lbl.set_text(f"Reely Route Ready -> '{c_mon.get('desc', c_mon['name'])}' (Off)")

            gtk_hw_sync["busy"] = True
            try:
                hw_mon_chk.set_active(req_mon)
                dcd_loopback_chk.set_active(req_mon)
            finally:
                gtk_hw_sync["busy"] = False

            DeviceManager.save_config(c_in, c_out, monitor_output=c_mon, monitor_enabled=req_mon)
            if configure_live:
                ok_cfg, msg_cfg = ReelyRouteMonitor.instance().configure(
                    enabled=req_mon,
                    monitor_output_device=c_mon,
                    deck_output_device=c_out,
                    input_device=c_in,
                    standalone_capture=(not bridge.is_squelch_running()),
                )
                if ok_cfg or not req_mon:
                    set_status(
                        f"Hardware: In='{c_in.get('desc', c_in['name'])}' | Out='{c_out.get('desc', c_out['name'])}' | {msg_cfg}"
                    )
                else:
                    set_status(msg_cfg)

        gtk_hw_sync["apply"] = on_hw_changed
        on_hw_changed(configure_live=False, desired_mon=bool(gtk_mon_en_0))

        in_dd.connect("notify::selected", lambda *_a: on_hw_changed(True, None))
        out_dd.connect("notify::selected", lambda *_a: on_hw_changed(True, None))
        mon_dd.connect("notify::selected", lambda *_a: on_hw_changed(True, None))
        hw_mon_chk.connect("toggled", lambda chk: on_hw_changed(True, bool(chk.get_active())))

        btn_vu_run = make_gtk_action_button("Test Cable Connection (6s Live VU Signal Meter)", "volume_knob", "action-btn")
        append_gtk_ribbon(v_hw, btn_vu_run)
        stack.add_named(v_hw, "hardware")

        # VIEW 7: Self-Test & Logs
        v_diag = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_diag.add_css_class("card-panel")
        v_diag.append(make_gtk_section_header("Loopback Integrity Self-Test & Activity Logs", "diagnostics"))

        btn_test_run = Gtk.Button(label="Run Loopback Integrity Self-Test")
        btn_test_run.add_css_class("action-btn")
        btn_refresh_all = Gtk.Button(label="Refresh Folders & Logs")
        btn_refresh_all.add_css_class("secondary-btn")
        append_gtk_ribbon(v_diag, btn_test_run, btn_refresh_all)

        diag_scroll = Gtk.ScrolledWindow()
        diag_scroll.set_vexpand(True)
        diag_tv = Gtk.TextView()
        diag_tv.set_editable(False)
        diag_tv.set_monospace(True)
        diag_buf = diag_tv.get_buffer()
        diag_scroll.set_child(diag_tv)
        v_diag.append(diag_scroll)
        stack.add_named(v_diag, "diagnostics")

        # VIEW 8: System Recovery / Diagnostics Stack Page
        v_recov = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_recov.add_css_class("card-panel")
        v_recov.append(make_gtk_section_header("Environment Diagnostics & Safe Recovery", "recovery"))
        recov_card = make_gtk_subcard("RECOVERY & DEPENDENCY STATUS")
        recov_sub = Gtk.Label(
            label="Inspect startup checks or click 'Open Recovery Actions Banner' to resolve missing dependencies.",
            xalign=0,
        )
        recov_sub.add_css_class("muted-text")
        recov_sub.set_wrap(True)
        recov_card.append(recov_sub)
        v_recov.append(recov_card)
        btn_open_diag_banner = make_gtk_action_button("Open Recovery Actions Banner", "skull_alt", "secondary-btn")
        btn_open_diag_banner.connect("clicked", lambda *_: diag_panel.set_visible(True))
        append_gtk_ribbon(v_recov, btn_open_diag_banner)
        stack.add_named(v_recov, "recovery")

        _gtk_folder_snapshot: Dict[str, Any] = {"sig": None, "debounce_pending": False}
        _gtk_folder_monitors: Dict[str, Any] = {}

        def refresh_lists() -> None:
            def _do() -> bool:
                def _sync_dd(dd: Any, prev_paths: List[str], new_paths: List[str], new_labels: List[str]) -> None:
                    old_idx = dd.get_selected()
                    prev_p = prev_paths[old_idx] if (0 <= old_idx < len(prev_paths)) else ""
                    dd.set_model(Gtk.StringList.new(new_labels))
                    if prev_p and prev_p in new_paths:
                        dd.set_selected(new_paths.index(prev_p))
                    elif new_paths:
                        dd.set_selected(0)

                old_to_conv = list(state_files.get("to_convert", []))
                new_to_conv = app.list_files_in(app.to_convert_dir)
                state_files["to_convert"] = new_to_conv
                _sync_dd(
                    conv_dd,
                    old_to_conv,
                    new_to_conv,
                    [
                        f"[{ImageAndFormatManager.classify_file(f)[0]}] {os.path.basename(f)} ({os.path.getsize(f):,} B)"
                        for f in new_to_conv
                    ],
                )

                raw_tfs = (
                    app.list_files_in(app.cassette_text_dir, extensions=(".txt", ".md", ".json", ".csv", ".log"))
                    + app.list_files_in(app.to_convert_dir, extensions=(".txt", ".md", ".json", ".csv", ".log"))
                )
                seen_tf = set()
                tfs: List[str] = []
                for tf in raw_tfs:
                    rp = os.path.realpath(tf)
                    if rp not in seen_tf:
                        seen_tf.add(rp)
                        tfs.append(tf)
                old_tfs = list(state_files.get("text_files", []))
                state_files["text_files"] = tfs
                _sync_dd(
                    txt_file_dd,
                    old_tfs,
                    tfs,
                    [
                        f"{os.path.basename(tf)} ({os.path.getsize(tf):,} B) [{os.path.basename(os.path.dirname(tf))}/]"
                        for tf in tfs
                    ],
                )

                raw_wavs = (
                    app.list_files_in(app.cassette_text_dir, extensions=(".wav",))
                    + app.list_files_in(app.received_dir, extensions=(".wav",))
                    + app.list_files_in(app.export_dir, extensions=(".wav",))
                )
                seen_tw = set()
                tws: List[str] = []
                for w in raw_wavs:
                    rp = os.path.realpath(w)
                    if rp not in seen_tw:
                        seen_tw.add(rp)
                        tws.append(w)
                old_tws = list(state_files.get("text_wavs", []))
                state_files["text_wavs"] = tws
                wav_labels = [format_vault_display_label(w) for w in tws]
                _sync_dd(txt_wav_dd, old_tws, tws, wav_labels)
                _sync_dd(sand_wav_dd, old_tws, tws, wav_labels)

                old_ma = list(state_files.get("modern_audio", []))
                if ModernToRetroMusicTranslator is not None:
                    new_ma = ModernToRetroMusicTranslator.discover_modern_audio_files(
                        app.root_dir, app.to_convert_dir, app.export_dir
                    )
                else:
                    new_ma = []
                state_files["modern_audio"] = new_ma
                _sync_dd(
                    mtrans_audio_dd,
                    old_ma,
                    new_ma,
                    [
                        f"{os.path.basename(ma)} ({os.path.getsize(ma):,} B) [{os.path.basename(os.path.dirname(ma))}/]"
                        for ma in new_ma
                    ],
                )

                old_sids = list(state_files.get("sid_files", []))
                new_sids = app.list_files_in(app.cassette_music_dir, extensions=(".sid",))
                state_files["sid_files"] = new_sids
                _sync_dd(
                    mtrans_sid_dd,
                    old_sids,
                    new_sids,
                    [f"{os.path.basename(sf)} ({os.path.getsize(sf):,} B)" for sf in new_sids],
                )

                old_vids = list(state_files.get("videos", []))
                new_vids = [f for f in state_files["to_convert"] if VideoCrusher.is_video_file(f)]
                state_files["videos"] = new_vids
                _sync_dd(
                    crush_dd,
                    old_vids,
                    new_vids,
                    [f"[VIDEO] {os.path.basename(f)} ({os.path.getsize(f):,} B)" for f in new_vids],
                )

                old_imgs = list(state_files.get("images", []))
                new_imgs = [f for f in state_files["to_convert"] if ImageAndFormatManager.is_image_file(f)]
                state_files["images"] = new_imgs
                _sync_dd(
                    img_dd,
                    old_imgs,
                    new_imgs,
                    [f"[IMAGE] {os.path.basename(f)} ({os.path.getsize(f):,} B)" for f in new_imgs],
                )

                old_retro = list(state_files.get("retro", []))
                if RetroGameManager is not None:
                    new_retro = RetroGameManager.discover_retro_files(
                        app.root_dir, app.to_convert_dir, app.converted_dir
                    )
                else:
                    new_retro = []
                state_files["retro"] = new_retro
                retro_labels: List[str] = []
                for rf in new_retro:
                    r_info = RetroGameManager.recognize_file(rf)
                    retro_labels.append(
                        f"{os.path.basename(rf)} ({r_info['size_bytes']} B) -- {r_info['platform_name']} [{r_info['entry_point']}]"
                    )
                _sync_dd(retro_dd, old_retro, new_retro, retro_labels)
                if state_files["retro"] and RetroGameManager is not None and retro_buf.get_char_count() == 0:
                    first_info = RetroGameManager.recognize_file(state_files["retro"][0])
                    retro_buf.set_text(RetroGameManager.format_recognition_report(first_info))

                old_exp = list(state_files.get("export", []))
                new_exp = app.list_files_in(app.export_dir, extensions=(".wav",))
                state_files["export"] = new_exp
                _sync_dd(
                    play_dd,
                    old_exp,
                    new_exp,
                    [
                        f"{format_vault_display_label(f, include_dir=False, include_size=False)} "
                        f"({int(max(0, (os.path.getsize(f)-44)//96000)//60)}m "
                        f"{int(max(0, (os.path.getsize(f)-44)//96000)%60):02d}s)"
                        for f in new_exp
                    ],
                )

                old_rx = list(state_files.get("rx", []))
                rx = app.list_files_in(
                    app.received_dir, extensions=(".wav", ".mp3", ".flac", ".ogg", ".m4a")
                )
                if not rx:
                    rx = [w for w in state_files["export"] if not os.path.basename(w).startswith("emulated_")]
                state_files["rx"] = rx
                rx_model_items = [
                    format_vault_display_label(f, include_size=False)
                    for f in state_files["rx"]
                ]
                _sync_dd(dec_dd, old_rx, rx, rx_model_items)
                _sync_dd(retro_tape_dd, old_rx, rx, rx_model_items)

                diag_buf.set_text(app.logger.get_recent_entries(40))
                if video_enc_holder["ui"] is not None:
                    video_enc_holder["ui"]["refresh_media"]()
                if export_holder["ui"] is not None:
                    export_holder["ui"]["refresh_files"]()
                if optical_disc_holder["ui"] is not None:
                    optical_disc_holder["ui"]["refresh_sources"]()
                nbsc_live_ui["refresh_wavs"]()
                cal_ui["refresh_wavs"]()
                _gtk_folder_snapshot["sig"] = WorkspaceFolderWatcher.compute_snapshot(app)
                return False

            GLib.idle_add(_do)

        def update_gtk_increment_status(count: int, limit: int, detail: str) -> None:
            def _do() -> bool:
                lim_str = "Infinite (0)" if limit == 0 else str(limit)
                inc_counter_lbl.set_text(f"Increments Taken: {count} / {lim_str}  --  {detail}")
                return False

            GLib.idle_add(_do)

        bridge = CassetteGUIBridge(
            app,
            append_log,
            ask_prompt,
            refresh_lists,
            set_status,
            set_busy_indicator,
            update_gtk_increment_status,
            update_gtk_progress,
        )

        # -------------------------------------------------------------
        # Populate Hierarchical Spotify / Apple Music Sidebar
        # -------------------------------------------------------------
        nav_buttons: Dict[str, Any] = {}
        cat_buttons: Dict[str, Any] = {}
        cat_sub_boxes: Dict[str, Any] = {}
        cat_expanded: Dict[str, bool] = {}
        cat_last_page: Dict[str, str] = {}
        cat_pill_widgets: List[Any] = []
        active_gtk_state: Dict[str, str] = {"page": "text_storage", "cat": "cat_data"}

        def _rebuild_gtk_cat_pills(cat_key: str, active_page: str) -> None:
            for pw in cat_pill_widgets:
                cat_pills_box.remove(pw)
            cat_pill_widgets.clear()
            cat_spec = next((c for c in SIDEBAR_CATEGORIES if c["key"] == cat_key), None)
            if not cat_spec:
                return
            cat_hdr_title.set_text(cat_spec["label"])
            cat_hdr_sub.set_text(cat_spec["subtitle"])
            cd_opt_active = bool(bridge.settings.get("cd_optical_mode", False))
            pills: List[Tuple[str, str]] = [
                (lbl, k)
                for lbl, k, _d in cat_spec["items"]
                if not (k == "optical_disc" and not cd_opt_active)
            ]
            pills.extend(list(cat_spec.get("extra_pills", ())))
            for p_lbl, p_key in pills:
                pb = Gtk.Button(label=p_lbl)
                pb.add_css_class("cat-pill-active" if p_key == active_page else "cat-pill-btn")
                set_widget_packet_locked(pb, packet_registry.is_view_locked(p_key))
                pb.connect("clicked", lambda _b, k=p_key: switch_section(k))
                cat_pills_box.append(pb)
                cat_pill_widgets.append(pb)

        def _handle_locked_packet_click(packet_id: str) -> None:
            if packet_registry.is_installed(packet_id) and not packet_registry.is_enabled(packet_id):
                append_log(
                    f"\n[PACKETS] Packet '{packet_id}' is installed but disabled in packet_config.json. "
                    f"Re-enable it in Installed Packets (requires restart if modules need fresh loading).\n"
                )
                set_status(f"Packet '{packet_id}' is disabled -- re-enable it in Installed Packets.")
                switch_section("packets", persist_last=False)
                return
            if bool(bridge.settings.get("suppress_packet_install_prompt", False)):
                return
            pkt_ui = packet_ui_holders.get("packets")
            confirm_cb = packet_ui_holders.get("confirm")
            if pkt_ui is not None:
                pkt_ui["open_install_prompt"](
                    packet_id,
                    on_confirm=(lambda pid_c=packet_id: confirm_cb(pid_c)) if callable(confirm_cb) else None,
                    respect_suppress=False,
                    present=True,
                )

        def _sync_gtk_categories(active_cat: str) -> None:
            for c_spec in SIDEBAR_CATEGORIES:
                ck = c_spec["key"]
                is_open = bool(cat_expanded.get(ck, False))
                sub_box = cat_sub_boxes.get(ck)
                c_btn = cat_buttons.get(ck)
                if sub_box is not None:
                    sub_box.set_visible(is_open)
                if c_btn is not None:
                    if hasattr(c_btn, "_cat_lbl"):
                        caret = "v" if is_open else ">"
                        c_btn._cat_lbl.set_text(f"{caret}  {c_spec['label']}")
                    if ck == active_cat:
                        c_btn.add_css_class("nav-cat-active")
                    else:
                        c_btn.remove_css_class("nav-cat-active")

        shortcut_prompt_holder: Dict[str, Any] = {"fn": None}

        def switch_section(target_key: str, persist_last: bool = True) -> bool:
            prev_page = active_gtk_state.get("page", "")
            if prev_page == "optical_disc" and target_key != "optical_disc":
                opt_ui = optical_disc_holder.get("ui")
                if opt_ui is not None and "on_leave_page" in opt_ui:
                    opt_ui["on_leave_page"]()

            if target_key == "dashboard":
                active_gtk_state["page"] = "dashboard"
                active_gtk_state["cat"] = ""
                for ck in list(cat_expanded.keys()):
                    cat_expanded[ck] = False
                _sync_gtk_categories("")
                for b in nav_buttons.values():
                    b.remove_css_class("nav-btn-active")
                brand_home_btn.add_css_class("sidebar-brand-btn-active")
                for pw in cat_pill_widgets:
                    cat_pills_box.remove(pw)
                cat_pill_widgets.clear()
                cat_pills_box.set_visible(False)
                cat_hdr_title.set_text("Dashboard")
                cat_hdr_sub.set_text("Quick-launch tape-spool hub -- pick a workspace or calibrate your deck.")
                stack.set_visible_child_name("dashboard")
                if not dry_run and shortcut_prompt_holder.get("fn") is not None:
                    GLib.idle_add(lambda: (shortcut_prompt_holder["fn"](present=True), False)[1])
                return True

            if packet_registry.is_view_locked(target_key):
                locked_pid = packet_registry.packet_for_view(target_key)
                if locked_pid:
                    _handle_locked_packet_click(locked_pid)
                return False

            brand_home_btn.remove_css_class("sidebar-brand-btn-active")
            cat_pills_box.set_visible(True)
            active_gtk_state["page"] = target_key
            cat_key = PAGE_TO_CATEGORY.get(target_key, "cat_data")
            active_gtk_state["cat"] = cat_key
            cat_last_page[cat_key] = target_key
            for ck in list(cat_expanded.keys()):
                cat_expanded[ck] = (ck == cat_key)
            _sync_gtk_categories(cat_key)
            _rebuild_gtk_cat_pills(cat_key, target_key)
            stack.set_visible_child_name(target_key)
            if target_key == "optical_disc":
                opt_ui = optical_disc_holder.get("ui")
                if opt_ui is not None:
                    if "refresh_sources" in opt_ui:
                        opt_ui["refresh_sources"]()
                    if "sync_hardware" in opt_ui:
                        opt_ui["sync_hardware"]()
            for k, b in nav_buttons.items():
                if k == target_key:
                    b.add_css_class("nav-btn-active")
                else:
                    b.remove_css_class("nav-btn-active")
            if persist_last and not dry_run and target_key in PAGE_TO_CATEGORY:
                if bridge.settings.get("last_active_view") != target_key:
                    bridge.update_setting("last_active_view", target_key)
            try:
                if _gtk_folder_snapshot["sig"] is not None:
                    cur_sig = WorkspaceFolderWatcher.compute_snapshot(app)
                    if cur_sig != _gtk_folder_snapshot["sig"]:
                        _gtk_folder_snapshot["sig"] = cur_sig
                        refresh_lists()
            except Exception:
                pass
            return True

        def on_gtk_category_clicked(cat_key: str) -> None:
            if packet_registry.is_category_locked(cat_key):
                locked_pid = packet_registry.packet_for_category(cat_key)
                if locked_pid:
                    _handle_locked_packet_click(locked_pid)
                return
            is_open = bool(cat_expanded.get(cat_key, False))
            if is_open and active_gtk_state.get("cat") == cat_key:
                cat_expanded[cat_key] = False
                _sync_gtk_categories(cat_key)
                return
            cat_spec = next((c for c in SIDEBAR_CATEGORIES if c["key"] == cat_key), None)
            target_page = cat_last_page.get(cat_key)
            if not target_page or packet_registry.is_view_locked(target_page):
                target_page = next(
                    (
                        item[1]
                        for item in (cat_spec["items"] if cat_spec else ())
                        if not packet_registry.is_view_locked(item[1])
                    ),
                    cat_spec["items"][0][1] if cat_spec and cat_spec["items"] else "dashboard",
                )
            switch_section(target_page)

        btn_nav_diag_mode: Any = None
        for c_spec in SIDEBAR_CATEGORIES:
            ck = c_spec["key"]
            c_btn = Gtk.Button()
            c_btn.add_css_class("nav-cat-btn")
            c_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            c_tex = get_gtk_texture(c_spec["icon"])
            if c_tex is not None:
                c_img = Gtk.Image.new_from_paintable(c_tex)
                c_img.set_pixel_size(15)
                c_btn._icon_texture = c_tex
                c_row.append(c_img)
            c_lbl = Gtk.Label(label=f">  {c_spec['label']}", xalign=0)
            c_lbl.set_hexpand(True)
            c_btn._cat_lbl = c_lbl
            c_row.append(c_lbl)
            c_btn.set_child(c_row)
            c_btn.connect("clicked", lambda _b, k=ck: on_gtk_category_clicked(k))
            sidebar.append(c_btn)
            cat_buttons[ck] = c_btn
            cat_expanded[ck] = (ck == "cat_data")

            sub_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            sub_box.set_margin_start(14)
            cat_sub_boxes[ck] = sub_box
            sidebar.append(sub_box)

            for lbl, key, _desc in c_spec["items"]:
                if key == "recovery":
                    b = make_gtk_sidebar_button(lbl, "system", "nav-btn-disabled")
                    b.set_sensitive(False)
                    b.connect("clicked", lambda *_: (switch_section("recovery"), diag_panel.set_visible(True)))
                    btn_nav_diag_mode = b
                else:
                    b = make_gtk_sidebar_button(lbl, SECTION_ICON_KEY[key], "nav-btn")
                    b.connect("clicked", lambda _b, k=key: switch_section(k))
                sub_box.append(b)
                nav_buttons[key] = b

        spacer = Gtk.Box()
        spacer.set_vexpand(True)
        sidebar.append(spacer)

        # -------------------------------------------------------------
        # Diagnostic & Recovery Evaluation and Action Handlers
        # -------------------------------------------------------------
        current_issues: List[str] = []
        ext_report_holder = {"report": preflight_issue}

        def evaluate_diagnostics(reveal_banner: bool = False) -> None:
            nonlocal current_issues
            current_issues = PreflightAuditor.audit(
                root_dir=app.root_dir,
                settings=bridge.settings,
                external_report=ext_report_holder["report"],
            )
            if current_issues:
                btn_nav_diag_mode.set_sensitive(True)
                btn_nav_diag_mode.remove_css_class("nav-btn-disabled")
                btn_nav_diag_mode.add_css_class("nav-btn-alert")
                diag_issue_buf.set_text("\n".join(current_issues))
                if reveal_banner:
                    diag_panel.set_visible(True)
            else:
                btn_nav_diag_mode.set_sensitive(False)
                btn_nav_diag_mode.remove_css_class("nav-btn-alert")
                btn_nav_diag_mode.add_css_class("nav-btn-disabled")
                diag_issue_buf.set_text("[OK] Environment is healthy. No missing dependencies or broken assets.")
                diag_panel.set_visible(False)

        def on_diag_run_as_is(*_: Any) -> None:
            if PreflightAuditor.has_fatal_issues(current_issues):
                # Alert user that fatal dependencies are missing and prompt to exit gracefully
                def _fatal_prompt_flow() -> None:
                    ans = ask_prompt(
                        "Fatal dependencies (such as ffmpeg/ffprobe) are missing. Core execution cannot proceed safely. Exit gracefully now? [Y/n]: ",
                        "y",
                    )
                    if ans.strip().lower() != "n":
                        GLib.idle_add(lambda: (win.close(), application.quit(), False)[2])

                threading.Thread(target=_fatal_prompt_flow, daemon=True).start()
            else:
                ext_report_holder["report"] = None
                diag_panel.set_visible(False)
                set_status("Running As-Is: non-fatal warnings acknowledged.")

        def on_diag_resolve(*_: Any) -> None:
            ext_report_holder["report"] = None
            remaining, resolution_log = PreflightAuditor.resolve_missing_requirements(
                root_dir=app.root_dir, settings=bridge.settings
            )
            updating_checks["active"] = True
            try:
                for s_key, chk_w in setting_checks.items():
                    chk_w.set_active(bool(bridge.settings.get(s_key, False)))
            finally:
                updating_checks["active"] = False
            evaluate_diagnostics(reveal_banner=bool(remaining))
            if remaining:
                diag_issue_buf.set_text("\n".join(remaining) + "\n\n" + resolution_log)
                diag_panel.set_visible(True)
                set_status("Re-scanned environment: see remediation commands in Diagnostic Panel.")
            else:
                set_status("Resolved all requirements! System health verified 100%.")

        btn_diag_run_as_is.connect("clicked", on_diag_run_as_is)
        btn_diag_resolve.connect("clicked", on_diag_resolve)
        btn_diag_quit.connect("clicked", lambda *_: (win.close(), application.quit()))

        # -------------------------------------------------------------
        # VIEW 9: Settings + Supported Games + Developer Mode Controls
        # -------------------------------------------------------------
        v_set_scroll = Gtk.ScrolledWindow()
        v_set_scroll.set_vexpand(True)
        v_set = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        v_set.add_css_class("card-panel")
        v_set_scroll.set_child(v_set)
        v_set.append(make_gtk_section_header("Settings, Supported Games & Automation Preferences", "settings"))
        d8 = Gtk.Label(
            label="Changes take effect immediately and are persisted in 'Reely_Core/User_data/Settings and affiliate/gui_settings.json'.",
            xalign=0,
        )
        d8.add_css_class("muted-text")
        v_set.append(d8)

        setting_defs = [
            ("open_last_view_on_launch", "Open previously used subsection on launch (skip Dashboard)"),
            ("force_automate", "Force Automate -- Remove the question asking whether to automate file/video compression"),
            ("enforce_gui", "Enforce GUI -- Launch directly into this GUI when running ./main.py without flags"),
            ("simpler_gui", "Simpler GUI -- Hide advanced baud/filename overrides for a streamlined minimal layout"),
            ("auto_monochrome", "Auto-Allow Monochrome Fallback -- Convert video to Black & White automatically if color fails to fit"),
            ("auto_strip_audio", "Auto-Strip Video Audio -- Remove audio track automatically during video downscaling"),
            ("simplify_images", "Convert Images for Simplicity by Default -- Convert .bmp/.png/.tiff/.webp to compact .jpg"),
            ("default_voice_intro", "Default Spoken Voice Cue -- Enable spoken track announcements before data tones by default"),
            ("override_empirical_limits", "Override Empirical Tape Limits (Experimental) -- Unlock all restricted resolutions, FPS & sync/audio caps in Video Encoding"),
            ("nbsc_v2_save_encoding_graphs", "Save Movie Mode v2 Encoding Graphs (Export timeline PNG + JSONL to Data_Archival/Encoding Graphs; auto-trims at 40 runs)"),
            ("cd_optical_mode", "Optical CD Mode (Enable CD-DA live playback, CD_AUDIO 44.1 kHz encode profile & top-bar Eject button)"),
            ("show_pipeline", "Show Side Terminal Pipeline -- Dock the live terminal output panel on the right side"),
            ("dev_mode", "Developer Options -- Expose fault simulation switches to test Diagnostic & Recovery Mode"),
        ]

        retro_game_defs = [
            ("retro_auto_recognize", "Automated Recognition (Fine-Tuned) -- Auto-detect retro hardware via binary magic headers, 16-bit load addresses & BASIC SYS tokens"),
            ("emu_c64", "Commodore 64 / VIC-20 / PET (.prg, .sid, .tap, .t64)"),
            ("emu_zx_cpc", "ZX Spectrum / Amstrad CPC (.tzx, .tap, .z80, .sna, .cdt)"),
            ("emu_msx_atari", "MSX1/MSX2 & Atari 8-Bit (.cas, .rom, .xex, .atr)"),
            ("emu_bbc_apple", "BBC Micro / Apple II / Vintage BASIC (.uef, .ssd, .bas, .bin)"),
        ]

        retro_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        retro_box.add_css_class("dev-panel")
        retro_hdr = Gtk.Label(
            label="Supported Games & Retro Hardware Emulation:",
            xalign=0,
        )
        retro_hdr.add_css_class("sidebar-title")
        retro_box.append(retro_hdr)
        retro_sub = Gtk.Label(
            label="Choose specific hardware platforms to enable or keep Automated Recognition active for fine-tuned header detection:",
            xalign=0,
        )
        retro_sub.add_css_class("muted-text")
        retro_sub.set_wrap(True)
        retro_box.append(retro_sub)

        dev_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        dev_box.add_css_class("dev-panel")
        dev_hdr = Gtk.Label(
            label="Developer Fault Simulation Switches (Dynamically triggers Diagnostic Panel):",
            xalign=0,
        )
        dev_hdr.add_css_class("sidebar-title")
        dev_box.append(dev_hdr)

        dev_defs = [
            ("sim_missing_ffmpeg", "Simulate FFmpeg Missing (Triggers [FATAL] missing binary check)"),
            ("sim_missing_assets", "Simulate Asset Failure (Triggers [WARNING] broken asset paths check)"),
            ("sim_missing_audio", "Simulate Audio Backend Failure (Triggers [WARNING] missing audio backend check)"),
        ]

        setting_checks: Dict[str, Any] = {}
        updating_checks = {"active": False}

        def apply_settings_to_ui(reveal_diag: bool = False) -> None:
            conv_voice_chk.set_active(bool(bridge.settings.get("default_voice_intro", True)))
            pipeline_drawer.set_visible(bool(bridge.settings.get("show_pipeline", False)))
            curr_lim = int(bridge.settings.get("increment_limit", 0))
            lim_str = "Infinite (0)" if curr_lim == 0 else str(curr_lim)
            inc_counter_lbl.set_text(
                f"Increments Taken: {VideoCrusher.last_increment_count} | Active Limiter: {lim_str}"
            )
            is_simple = bool(bridge.settings.get("simpler_gui", False))
            for w in advanced_widgets:
                w.set_visible(not is_simple)
            dev_box.set_visible(bool(bridge.settings.get("dev_mode", False)))
            cd_opt_on = bool(bridge.settings.get("cd_optical_mode", False))
            gtk_eject_btn.set_visible(cd_opt_on)
            if "optical_disc" in nav_buttons:
                nav_buttons["optical_disc"].set_visible(cd_opt_on)
            for _sb_opt in gtk_optical_shortcuts:
                _sb_opt.set_visible(cd_opt_on)
            cur_gtk_cat = active_gtk_state.get("cat", "")
            cur_gtk_page = active_gtk_state.get("page", "")
            if cur_gtk_cat == "cat_transport" and cur_gtk_page != "dashboard":
                _rebuild_gtk_cat_pills(cur_gtk_cat, cur_gtk_page)
            if video_enc_holder["ui"] is not None:
                video_enc_holder["ui"]["set_override"](
                    bool(bridge.settings.get("override_empirical_limits", False))
                )
                if "set_optical_mode" in video_enc_holder["ui"]:
                    video_enc_holder["ui"]["set_optical_mode"](cd_opt_on)
            if nbsc_live_holder["ui"] is not None and "set_optical_mode" in nbsc_live_holder["ui"]:
                nbsc_live_holder["ui"]["set_optical_mode"](cd_opt_on)
            if optical_disc_holder["ui"] is not None and "set_optical_mode" in optical_disc_holder["ui"]:
                optical_disc_holder["ui"]["set_optical_mode"](cd_opt_on)
                if "sync_hardware" in optical_disc_holder["ui"]:
                    optical_disc_holder["ui"]["sync_hardware"]()
            evaluate_diagnostics(reveal_banner=reveal_diag)

        set_pref_card = make_gtk_subcard("AUTOMATION & WORKFLOW PREFERENCES")
        for s_key, s_label in setting_defs:
            chk = Gtk.CheckButton(label=s_label)
            chk.set_active(bool(bridge.settings.get(s_key, False)))
            setting_checks[s_key] = chk

            def _on_chk_toggled(btn: Any, k: str = s_key) -> None:
                if updating_checks["active"]:
                    return
                bridge.update_setting(k, btn.get_active())
                apply_settings_to_ui(reveal_diag=False)
                set_status(f"Setting updated: {k} = {btn.get_active()}")

            chk.connect("toggled", _on_chk_toggled)
            set_pref_card.append(chk)

        # Increment Limiter Control in Settings (0 = Infinite, 1..100 = Max Increments)
        inc_lim_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        inc_lim_lbl = Gtk.Label(
            label="Increment Limiter (0 = Infinite, 1-100 = Max Increments allowed per video):",
            xalign=0,
        )
        inc_lim_spin = Gtk.SpinButton.new_with_range(0, 100, 1)
        inc_lim_spin.set_value(int(bridge.settings.get("increment_limit", 0)))
        inc_lim_spin.add_css_class("telemetry-mono")
        inc_lim_status = Gtk.Label(
            label=(
                "[Infinite]"
                if int(bridge.settings.get("increment_limit", 0)) == 0
                else f"[Max {int(bridge.settings.get('increment_limit', 0))} increments]"
            ),
            xalign=0,
        )
        inc_lim_status.add_css_class("muted-text")
        inc_lim_status.add_css_class("telemetry-mono")

        def _on_inc_limit_changed(spin_btn: Any) -> None:
            val = max(0, min(100, int(spin_btn.get_value())))
            bridge.update_setting("increment_limit", val)
            inc_lim_status.set_text("[Infinite]" if val == 0 else f"[Max {val} increments]")
            apply_settings_to_ui(reveal_diag=False)
            set_status(
                f"Setting updated: increment_limit = {'Infinite (0)' if val == 0 else val}"
            )

        inc_lim_spin.connect("value-changed", _on_inc_limit_changed)
        inc_lim_row.append(inc_lim_lbl)
        inc_lim_row.append(inc_lim_spin)
        inc_lim_row.append(inc_lim_status)
        set_pref_card.append(inc_lim_row)

        # Legato Note Smoothing & Transient Blip Filter Controls in Settings
        legato_set_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        legato_set_row.append(Gtk.Label(label="Legato Merge Gap (ms, 0-300):", xalign=0))
        legato_set_spin = Gtk.SpinButton.new_with_range(0, 300, 5)
        legato_set_spin.set_value(int(bridge.settings.get("legato_gap_ms", 80)))
        legato_set_spin.add_css_class("telemetry-mono")
        legato_set_row.append(legato_set_spin)

        legato_set_row.append(Gtk.Label(label="Min Blip Filter (ms, 0-200):", xalign=0))
        blip_set_spin = Gtk.SpinButton.new_with_range(0, 200, 5)
        blip_set_spin.set_value(int(bridge.settings.get("min_blip_duration_ms", 30)))
        blip_set_spin.add_css_class("telemetry-mono")
        legato_set_row.append(blip_set_spin)

        def _on_gtk_legato_gap_changed(spin_btn: Any) -> None:
            val = max(0, min(300, int(spin_btn.get_value())))
            bridge.update_setting("legato_gap_ms", val)
            if int(mtrans_legato_spin.get_value()) != val:
                mtrans_legato_spin.set_value(val)
            if int(legato_set_spin.get_value()) != val:
                legato_set_spin.set_value(val)
            set_status(f"Setting updated: legato_gap_ms = {val}ms")

        def _on_gtk_min_blip_changed(spin_btn: Any) -> None:
            val = max(0, min(200, int(spin_btn.get_value())))
            bridge.update_setting("min_blip_duration_ms", val)
            if int(mtrans_blip_spin.get_value()) != val:
                mtrans_blip_spin.set_value(val)
            if int(blip_set_spin.get_value()) != val:
                blip_set_spin.set_value(val)
            set_status(f"Setting updated: min_blip_duration_ms = {val}ms")

        legato_set_spin.connect("value-changed", _on_gtk_legato_gap_changed)
        blip_set_spin.connect("value-changed", _on_gtk_min_blip_changed)
        mtrans_legato_spin.connect("value-changed", _on_gtk_legato_gap_changed)
        mtrans_blip_spin.connect("value-changed", _on_gtk_min_blip_changed)
        set_pref_card.append(legato_set_row)

        shortcut_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        shortcut_btn = Gtk.Button(label="Create Desktop Shortcut")
        shortcut_btn.add_css_class("secondary-btn")
        shortcut_status_lbl = Gtk.Label(xalign=0)
        shortcut_status_lbl.add_css_class("muted-text")
        shortcut_status_lbl.add_css_class("telemetry-mono")
        shortcut_status_lbl.set_wrap(True)

        def _refresh_gtk_shortcut_status(
            override_msg: Optional[str] = None,
            *,
            home_dir: Optional[str] = None,
            desktop_dir: Optional[str] = None,
            applications_dir: Optional[str] = None,
        ) -> None:
            if override_msg:
                shortcut_status_lbl.set_text(override_msg)
                return
            r_dir = getattr(app, "root_dir", BASE_DIR)
            exists_now = shortcut_exists(
                r_dir,
                home_dir=home_dir,
                desktop_dir=desktop_dir,
                applications_dir=applications_dir,
            )
            shortcut_status_lbl.set_text(
                "Desktop shortcut active (points to launch.py)."
                if exists_now
                else "No desktop shortcut detected."
            )

        def _trigger_create_desktop_shortcut(
            *,
            home_dir: Optional[str] = None,
            desktop_dir: Optional[str] = None,
            applications_dir: Optional[str] = None,
        ) -> Dict[str, Any]:
            r_dir = getattr(app, "root_dir", BASE_DIR)
            if shortcut_exists(
                r_dir,
                home_dir=home_dir,
                desktop_dir=desktop_dir,
                applications_dir=applications_dir,
            ):
                msg = "Desktop shortcut already exists (points to current launch.py)."
                _refresh_gtk_shortcut_status(msg)
                append_log(f"\n[SHORTCUT] {msg}\n")
                set_status(msg)
                return {"ok": True, "already_exists": True, "created": False, "message": msg}
            res = create_shortcut(
                r_dir,
                home_dir=home_dir,
                desktop_dir=desktop_dir,
                applications_dir=applications_dir,
            )
            bridge.update_setting("shortcut_prompted", True)
            msg = str(res.get("message") or ("Desktop shortcut created." if res.get("ok") else "Shortcut failed."))
            _refresh_gtk_shortcut_status(msg)
            append_log(f"\n[SHORTCUT] {msg}\n")
            set_status(msg)
            return res

        shortcut_btn.connect("clicked", lambda *_a: _trigger_create_desktop_shortcut())
        _refresh_gtk_shortcut_status()
        shortcut_row.append(shortcut_btn)
        shortcut_row.append(shortcut_status_lbl)
        set_pref_card.append(shortcut_row)
        v_set.append(set_pref_card)

        for rg_key, rg_label in retro_game_defs:
            rg_chk = Gtk.CheckButton(label=rg_label)
            rg_chk.set_active(bool(bridge.settings.get(rg_key, True)))
            setting_checks[rg_key] = rg_chk

            def _on_rg_chk_toggled(btn: Any, k: str = rg_key) -> None:
                if updating_checks["active"]:
                    return
                bridge.update_setting(k, btn.get_active())
                set_status(f"Supported Games setting '{k}' = {btn.get_active()}")

            rg_chk.connect("toggled", _on_rg_chk_toggled)
            retro_box.append(rg_chk)

        retro_exp = Gtk.Expander(label="Supported Games & Retro Hardware Emulation")
        retro_exp.set_expanded(False)
        retro_exp.set_child(retro_box)
        v_set.append(retro_exp)

        for d_key, d_label in dev_defs:
            d_chk = Gtk.CheckButton(label=d_label)
            d_chk.set_active(bridge.settings.get(d_key, False))
            setting_checks[d_key] = d_chk

            def _on_dev_chk_toggled(btn: Any, k: str = d_key) -> None:
                if updating_checks["active"]:
                    return
                bridge.update_setting(k, btn.get_active())
                apply_settings_to_ui(reveal_diag=btn.get_active())
                set_status(f"Developer simulation '{k}' = {btn.get_active()}")

            d_chk.connect("toggled", _on_dev_chk_toggled)
            dev_box.append(d_chk)

        v_set.append(dev_box)
        stack.add_named(v_set_scroll, "settings")

        def _hide_pipeline(*_: Any) -> None:
            pipeline_drawer.set_visible(False)
            bridge.update_setting("show_pipeline", False)
            if "show_pipeline" in setting_checks:
                setting_checks["show_pipeline"].set_active(False)

        pipe_close_btn.connect("clicked", _hide_pipeline)

        def get_sel(key: str, dd: Any) -> str:
            idx = dd.get_selected()
            items = state_files[key]
            return items[idx] if 0 <= idx < len(items) else ""

        def get_gtk_text_box_str() -> str:
            start_it = txt_in_buf.get_start_iter()
            end_it = txt_in_buf.get_end_iter()
            return txt_in_buf.get_text(start_it, end_it, False)

        def _gtk_confirm_and_encode_to_disc(label: str, launch_fn: Callable[[Any], None]) -> None:
            from Reely_Core.ui.gui_optical_disc import _probe_drive_and_media

            dev = str(bridge.settings.get("cd_device", "") or "").strip()
            be_key = str(bridge.settings.get("cd_burner_backend", "auto") or "auto")
            spd = int(bridge.settings.get("cd_write_speed", 4) or 4)
            settle = int(bridge.settings.get("cd_burn_settle_sec", 10) or 10)
            _drives, media = _probe_drive_and_media(dev)
            rw_blank = bool(media and media.get("needs_blank"))
            msg = (
                f"Encode '{label}' -> Data & Archival WAV, wait {settle}s for OS settle, "
                f"and burn via '{be_key}' @ {spd}x ({dev or 'Auto-detect'})?"
            )
            if rw_blank:
                msg += f"\n\n[!] Disc is not blank ({media.get('disc_type')}). Quick-blank CD-RW will erase existing tracks."

            dlg = Gtk.Window(title="Confirm Encode to Optical Disc", transient_for=win, modal=True)
            dlg.set_default_size(460, 220)
            dbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            dbox.set_margin_top(14)
            dbox.set_margin_bottom(14)
            dbox.set_margin_start(14)
            dbox.set_margin_end(14)
            dlbl = Gtk.Label(label=msg, xalign=0)
            dlbl.set_wrap(True)
            dbox.append(dlbl)
            rw_chk = Gtk.CheckButton(label="Confirm quick-blank CD-RW before burning (destructive)")
            rw_chk.set_visible(rw_blank)
            dbox.append(rw_chk)
            brow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            brow.set_halign(Gtk.Align.END)
            cb_btn = Gtk.Button(label="Cancel")
            cb_btn.add_css_class("secondary-btn")
            ok_btn = Gtk.Button(label="Confirm Encode & Burn")
            ok_btn.add_css_class("action-btn")
            ok_btn.set_sensitive(not rw_blank)
            if rw_blank:
                rw_chk.connect("toggled", lambda b: ok_btn.set_sensitive(bool(b.get_active())))
            cb_btn.connect("clicked", lambda _b: dlg.close())

            def _go(_b) -> None:
                blank_ok = bool(rw_chk.get_active()) if rw_blank else False
                dlg.close()
                tkt = bridge.register_encode_ticket("archival", label)
                launch_fn(tkt)
                bridge.queue_optical_burn(
                    [{"ticket": tkt, "label": label, "category": "archival"}],
                    category="archival",
                    blank_rw_confirmed=blank_ok,
                )

            ok_btn.connect("clicked", _go)
            brow.append(cb_btn)
            brow.append(ok_btn)
            dbox.append(brow)
            dlg.set_child(dbox)
            dlg.present()

        def _on_gtk_txt_encode_to_disc(*_a) -> None:
            raw_t = get_gtk_text_box_str().strip()
            sel_tf = get_sel("text_files", txt_file_dd)
            if not raw_t and not sel_tf:
                set_status("Enter text or select a .txt/.md file before Encode to Disc.")
                return
            lbl = os.path.basename(sel_tf) if (not raw_t and sel_tf) else (txt_doc_entry.get_text().strip() or "offline_note.txt")
            _gtk_confirm_and_encode_to_disc(
                lbl,
                lambda tkt: bridge.encode_text_blocks(
                    get_gtk_text_box_str() if raw_t else "",
                    "" if raw_t else sel_tf,
                    txt_doc_entry.get_text(),
                    prof_keys[conv_prof_dd.get_selected()],
                    int(txt_blk_spin.get_value()),
                    conv_voice_chk.get_active(),
                    out_cb=set_gtk_text_console,
                    ticket=tkt,
                ),
            )

        btn_txt_disc.connect("clicked", _on_gtk_txt_encode_to_disc)

        # Signal Connections for VIEW 1: Text & Data Storage
        btn_txt_enc_box.connect(
            "clicked",
            lambda *_: bridge.encode_text_blocks(
                get_gtk_text_box_str(),
                "",
                txt_doc_entry.get_text(),
                prof_keys[conv_prof_dd.get_selected()],
                int(txt_blk_spin.get_value()),
                conv_voice_chk.get_active(),
                out_cb=set_gtk_text_console,
            ),
        )
        btn_txt_enc_file.connect(
            "clicked",
            lambda *_: bridge.encode_text_blocks(
                "",
                get_sel("text_files", txt_file_dd),
                txt_doc_entry.get_text(),
                prof_keys[conv_prof_dd.get_selected()],
                int(txt_blk_spin.get_value()),
                conv_voice_chk.get_active(),
                out_cb=set_gtk_text_console,
            ),
        )
        btn_txt_dec_wav.connect(
            "clicked",
            lambda *_: bridge.decode_wav_to_text_console(
                get_sel("text_wavs", txt_wav_dd),
                prof_keys[conv_prof_dd.get_selected()],
                out_cb=set_gtk_text_console,
            ),
        )

        # Signal Connections for VIEW 2: Mystery Cassette Inspection Sandbox
        btn_sand_inspect.connect(
            "clicked",
            lambda *_: bridge.sandbox_inspect_wav(
                get_sel("text_wavs", sand_wav_dd),
                prof_keys[conv_prof_dd.get_selected()],
                out_cb=set_gtk_sandbox_report,
            ),
        )
        btn_sand_parse_txt.connect(
            "clicked",
            lambda *_: bridge.sandbox_confirm_action("parse_text", out_cb=set_gtk_sandbox_report),
        )
        btn_sand_play_sid.connect(
            "clicked",
            lambda *_: bridge.sandbox_confirm_action("play_sid", out_cb=set_gtk_sandbox_report),
        )
        btn_sand_extract.connect(
            "clicked",
            lambda *_: bridge.sandbox_confirm_action("extract_files", out_cb=set_gtk_sandbox_report),
        )
        btn_sand_boot_game.connect(
            "clicked",
            lambda *_: bridge.sandbox_confirm_action("boot_legacy_game", out_cb=set_gtk_sandbox_report),
        )
        btn_sand_decode_nbsc.connect(
            "clicked",
            lambda *_: bridge.sandbox_confirm_action("decode_nbsc_video", out_cb=set_gtk_sandbox_report),
        )
        btn_sand_play_retro.connect(
            "clicked",
            lambda *_: bridge.sandbox_confirm_action("play_retro_cassette", out_cb=set_gtk_sandbox_report),
        )

        # Signal Connections for VIEW 3: Two-Step Audio -> MIDI -> Retro 3-Voice C64 SID Translator
        mtrans_keep_midi_chk.connect(
            "toggled",
            lambda b: (
                bridge.update_setting("keep_extracted_midi", b.get_active()),
                set_status(f"Keep Extracted MIDI = {b.get_active()}"),
            ),
        )
        mtrans_omni_chk.connect(
            "toggled",
            lambda b: (
                bridge.update_setting("omni_mode", b.get_active()),
                set_status(f"Omni-Transcription (Voice-to-MIDI) = {b.get_active()}"),
            ),
        )
        btn_mtrans_midi_only.connect(
            "clicked",
            lambda *_: bridge.extract_audio_to_midi_only(
                get_sel("modern_audio", mtrans_audio_dd),
                title=mtrans_title_entry.get_text(),
                max_dur_sec=float(mtrans_conv_spin.get_value()),
                stress_mode=gtk_stress_state["mode"],
                legato_gap_ms=float(mtrans_legato_spin.get_value()),
                min_blip_ms=float(mtrans_blip_spin.get_value()),
                omni_mode=mtrans_omni_chk.get_active(),
                out_cb=set_gtk_mtrans_log,
            ),
        )
        btn_mtrans_run.connect(
            "clicked",
            lambda *_: bridge.translate_modern_music_to_sid(
                get_sel("modern_audio", mtrans_audio_dd),
                title=mtrans_title_entry.get_text(),
                max_dur_sec=float(mtrans_conv_spin.get_value()),
                playback_dur_sec=float(mtrans_play_spin.get_value()),
                play_after=True,
                stress_mode=gtk_stress_state["mode"],
                keep_midi=mtrans_keep_midi_chk.get_active(),
                legato_gap_ms=float(mtrans_legato_spin.get_value()),
                min_blip_ms=float(mtrans_blip_spin.get_value()),
                omni_mode=mtrans_omni_chk.get_active(),
                out_cb=set_gtk_mtrans_log,
            ),
        )
        btn_mtrans_play.connect(
            "clicked",
            lambda *_: bridge.play_sid_internally(
                get_sel("sid_files", mtrans_sid_dd),
                duration_sec=float(mtrans_play_spin.get_value()),
                stress_mode=gtk_stress_state["mode"],
                out_cb=set_gtk_mtrans_log,
            ),
        )
        btn_mtrans_stop.connect(
            "clicked",
            lambda *_: bridge.stop_audio_playback(),
        )
        btn_mtrans_enc.connect(
            "clicked",
            lambda *_: bridge.encode_retro_game(
                get_sel("sid_files", mtrans_sid_dd),
                prof_keys[conv_prof_dd.get_selected()],
                conv_voice_chk.get_active(),
                report_cb=set_gtk_mtrans_log,
            ),
        )
        btn_mtrans_prg.connect(
            "clicked",
            lambda *_: bridge.export_sid_to_prg(
                get_sel("sid_files", mtrans_sid_dd),
                out_cb=set_gtk_mtrans_log,
            ),
        )

        btn_conv_one.connect(
            "clicked",
            lambda *_: bridge.encode_files(
                [get_sel("to_convert", conv_dd)] if get_sel("to_convert", conv_dd) else [],
                prof_keys[conv_prof_dd.get_selected()],
                conv_voice_chk.get_active(),
                conv_out_entry.get_text(),
            ),
        )

        def _on_gtk_conv_encode_to_disc(*_a) -> None:
            sel_f = get_sel("to_convert", conv_dd)
            if not sel_f:
                set_status("Select a file from 'Convert/' before Encode to Disc.")
                return
            _gtk_confirm_and_encode_to_disc(
                os.path.basename(sel_f),
                lambda tkt: bridge.encode_files(
                    [sel_f],
                    prof_keys[conv_prof_dd.get_selected()],
                    conv_voice_chk.get_active(),
                    conv_out_entry.get_text(),
                    ticket=tkt,
                ),
            )

        btn_conv_disc.connect("clicked", _on_gtk_conv_encode_to_disc)
        btn_conv_all.connect(
            "clicked",
            lambda *_: bridge.encode_files(
                list(state_files["to_convert"]),
                prof_keys[conv_prof_dd.get_selected()],
                conv_voice_chk.get_active(),
                conv_out_entry.get_text(),
            ),
        )
        btn_crush_run.connect(
            "clicked",
            lambda *_: bridge.crush_video(
                get_sel("videos", crush_dd),
                prof_keys[crush_prof_dd.get_selected()],
                force_monochrome=False,
            ),
        )
        btn_crush_mono.connect(
            "clicked",
            lambda *_: bridge.crush_video(
                get_sel("videos", crush_dd),
                prof_keys[crush_prof_dd.get_selected()],
                force_monochrome=True,
            ),
        )
        btn_img_convert.connect(
            "clicked",
            lambda *_: bridge.convert_image_file(
                get_sel("images", img_dd),
                prof_keys[crush_prof_dd.get_selected()],
                force_convert=True,
            ),
        )
        btn_retro_inspect.connect(
            "clicked",
            lambda *_: bridge.inspect_retro_game(
                get_sel("retro", retro_dd),
                prof_keys[conv_prof_dd.get_selected()],
                report_cb=set_gtk_retro_report,
            ),
        )
        btn_retro_emulate.connect(
            "clicked",
            lambda *_: bridge.emulate_retro_game(
                get_sel("retro", retro_dd),
                duration_sec=8.0,
                report_cb=set_gtk_retro_report,
            ),
        )
        btn_retro_encode.connect(
            "clicked",
            lambda *_: bridge.encode_retro_game(
                get_sel("retro", retro_dd),
                prof_keys[conv_prof_dd.get_selected()],
                conv_voice_chk.get_active(),
                report_cb=set_gtk_retro_report,
            ),
        )
        btn_retro_load_tape.connect(
            "clicked",
            lambda *_: bridge.load_and_emulate_from_tape(
                get_sel("rx", retro_tape_dd),
                prof_keys[conv_prof_dd.get_selected()],
                duration_sec=8.0,
                report_cb=set_gtk_retro_report,
            ),
        )
        btn_play_run.connect(
            "clicked",
            lambda *_: bridge.play_audio(
                get_sel("export", play_dd),
                int(play_cd_spin.get_value()),
            ),
        )
        _gtk_snack_cache: Dict[str, Any] = {"visible": False, "locked": None, "state": None, "live_nbsc": None}

        dcd_snack_click = Gtk.GestureClick()
        dcd_snack_click.connect(
            "pressed",
            lambda *_a: switch_section("nbsc_live" if _gtk_snack_cache.get("live_nbsc") else "record"),
        )
        dcd_snackbar.add_controller(dcd_snack_click)

        def _sync_gtk_snackbar(
            visible: bool,
            locked: bool = False,
            text: str = "",
            live_nbsc: bool = False,
        ) -> None:
            if not visible:
                if _gtk_snack_cache["visible"]:
                    dcd_snackbar.set_visible(False)
                    _gtk_snack_cache["visible"] = False
                    _gtk_snack_cache["locked"] = None
                    _gtk_snack_cache["live_nbsc"] = None
                return
            if _gtk_snack_cache["locked"] != locked or _gtk_snack_cache["live_nbsc"] != live_nbsc or not _gtk_snack_cache["visible"]:
                dcd_snackbar.remove_css_class("dcd-snackbar")
                dcd_snackbar.remove_css_class("dcd-snackbar-locked")
                dcd_snack_badge.remove_css_class("dcd-snack-badge")
                dcd_snack_badge.remove_css_class("dcd-snack-badge-locked")
                if locked:
                    dcd_snackbar.add_css_class("dcd-snackbar-locked")
                    dcd_snack_badge.add_css_class("dcd-snack-badge-locked")
                    dcd_snack_badge.set_text("LIVE NBSC+ VIDEO" if live_nbsc else "CARRIER LOCKED")
                else:
                    dcd_snackbar.add_css_class("dcd-snackbar")
                    dcd_snack_badge.add_css_class("dcd-snack-badge")
                    dcd_snack_badge.set_text("DCD ARMED")
                dcd_snack_hint.set_text(
                    "Open Media > Live NBSC+ Video ->" if live_nbsc else "Open Tape Transport > Record ->"
                )
                _gtk_snack_cache["locked"] = locked
                _gtk_snack_cache["live_nbsc"] = bool(live_nbsc)
            if text:
                dcd_snack_lbl.set_text(text)
            if not _gtk_snack_cache["visible"]:
                dcd_snackbar.set_visible(True)
                _gtk_snack_cache["visible"] = True

        def _on_gtk_dcd_status(snap: Dict[str, Any]) -> None:
            def _do() -> None:
                st = snap.get("state", "STOPPED")
                hz = snap.get("peak_hz", 0.0)
                db = snap.get("rms_db", -96.0)
                buf = snap.get("buffered_sec", 0.0)
                std = snap.get("standard", "")
                cap = snap.get("captured_sec", 0.0)
                sig_warn = snap.get("signal_warning", "")
                tail_rem = snap.get("tail_countdown_sec", None)
                live_nbsc = bool(snap.get("live_nbsc_verified", False))
                live_lbl = str(snap.get("live_nbsc_label", ""))
                dcd_telemetry_lbl.set_text(
                    f"State: {st} | Buf: {buf:.1f}s/5.0s | Cap: {cap:.1f}s | Peak: {hz:.0f} Hz ({db:.1f} dBFS) | {std}"
                )
                dcd_buf_bar.set_fraction(max(0.0, min(1.0, buf / 5.0)))

                gtk_vis_state["waveform"] = snap.get("waveform_pts", [0.0] * 48)
                gtk_vis_state["bars"] = snap.get("spectrum_bars", [0.0] * 24)
                gtk_vis_state["locked"] = (st == "CARRIER_LOCKED")
                gtk_vis_state["monitoring"] = st in ("LISTENING", "MONITORING")
                gtk_vis_state["peak_hz"] = hz
                gtk_vis_state["rms_db"] = db
                dcd_vis_area.queue_draw()

                dcd_signal_warn_lbl.remove_css_class("dcd-warning-active")
                dcd_signal_warn_lbl.remove_css_class("dcd-warning-countdown")
                if sig_warn:
                    dcd_signal_warn_lbl.set_text(sig_warn)
                    if st == "CARRIER_LOCKED":
                        dcd_signal_warn_lbl.add_css_class(
                            "dcd-warning-countdown" if tail_rem is not None else "dcd-warning-active"
                        )
                else:
                    dcd_signal_warn_lbl.set_text(
                        "Standby -- Arm DCD or Live Scope to monitor incoming cassette audio."
                    )

                state_changed = _gtk_snack_cache["state"] != st
                if state_changed:
                    _gtk_snack_cache["state"] = st
                    for cls_old in ("dcd-badge-off", "dcd-badge-armed", "dcd-badge-locked"):
                        dcd_badge.remove_css_class(cls_old)

                if st == "CARRIER_LOCKED":
                    dcd_badge.set_text(f"DCD: LOCKED {hz:.0f}Hz")
                    btn_dcd_finish.set_sensitive(True)
                    if state_changed:
                        dcd_badge.add_css_class("dcd-badge-locked")
                        dcd_panel.remove_css_class("dcd-panel")
                        dcd_panel.add_css_class("dcd-panel-locked")
                    _sync_gtk_snackbar(
                        True,
                        locked=True,
                        text=(
                            f"LIVE NBSC ({live_lbl}) -- Streaming frames ({cap:.1f}s)"
                            if live_nbsc
                            else (sig_warn or f"CARRIER LOCKED ({hz:.0f} Hz | {std}) -- Streaming tape data ({cap:.1f}s)")
                        ),
                        live_nbsc=live_nbsc,
                    )
                elif st in ("LISTENING", "DECODING", "MONITORING"):
                    btn_dcd_finish.set_sensitive(False)
                    if state_changed:
                        dcd_badge.set_text(f"DCD: {st}")
                        dcd_badge.add_css_class("dcd-badge-armed")
                        dcd_panel.remove_css_class("dcd-panel-locked")
                        dcd_panel.add_css_class("dcd-panel")
                    if st == "MONITORING":
                        lbl_prefix = "Live Audio Scope (Monitor Only)"
                    elif st == "DECODING":
                        lbl_prefix = "DCD Decoding Captured Signal"
                    else:
                        lbl_prefix = "DCD Armed: Listening for pilot tone"
                    _sync_gtk_snackbar(
                        True,
                        locked=False,
                        text=f"{lbl_prefix}... | Buffer {buf:.1f}s / 5.0s | Peak {hz:.0f} Hz ({db:.1f} dBFS)",
                        live_nbsc=False,
                    )
                else:
                    btn_dcd_finish.set_sensitive(False)
                    if state_changed:
                        dcd_badge.set_text("DCD: OFF")
                        dcd_badge.add_css_class("dcd-badge-off")
                        dcd_panel.remove_css_class("dcd-panel-locked")
                        dcd_panel.add_css_class("dcd-panel")
                    _sync_gtk_snackbar(False)

            _dispatch_gtk(_do)

        def _toggle_gtk_dcd(*_: Any) -> None:
            if bridge.is_squelch_running():
                bridge.stop_squelch_daemon(flush_locked=True, blocking=False)
                if hasattr(btn_dcd_toggle, "_lbl"):
                    btn_dcd_toggle._lbl.set_text("Arm Auto-Decode Squelch (5s Rolling DCD)")
                nbsc_live_ui["set_dcd_button_armed"](False)
                _on_gtk_dcd_status({"state": "STOPPED", "buffered_sec": 0.0, "standard": "Stopped"})
            else:
                prof_k = prof_keys[dec_prof_dd.get_selected()] if dec_prof_dd.get_selected() < len(prof_keys) else "standard"
                mon_only = bool(dcd_monitor_chk.get_active())
                btn_dcd_toggle.set_sensitive(False)
                if hasattr(btn_dcd_toggle, "_lbl"):
                    btn_dcd_toggle._lbl.set_text("Starting Scope..." if mon_only else "Arming Auto-Decode Squelch...")
                bridge.start_squelch_daemon(
                    profile_key=prof_k,
                    dcd_status_cb=_on_gtk_dcd_status,
                    dcd_result_cb=lambda r: _dispatch_gtk(lambda: dcd_result_lbl.set_text(r.get("summary", ""))),
                    enable_loopback=bool(dcd_loopback_chk.get_active()),
                    monitor_only=mon_only,
                    enable_audio_cue=bool(dcd_cue_chk.get_active()),
                    auto_play_retro=bool(dcd_retro_play_chk.get_active()),
                    live_video_callback=None if mon_only else nbsc_live_ui["on_dcd_live_event"],
                    live_buffer_mode=nbsc_live_ui["controller"].buffer_mode,
                    on_started_cb=lambda ok: _dispatch_gtk(
                        lambda: (
                            btn_dcd_toggle.set_sensitive(True),
                            btn_dcd_toggle._lbl.set_text(
                                ("Stop Live Scope" if mon_only else "Disarm Auto-Decode Squelch (DCD)")
                                if ok
                                else "Arm Auto-Decode Squelch (5s Rolling DCD)"
                            ) if hasattr(btn_dcd_toggle, "_lbl") else None,
                            nbsc_live_ui["set_dcd_button_armed"](bool(ok)),
                            _sync_gtk_snackbar(
                                ok,
                                locked=False,
                                text=("Live Scope Active (Monitor Only)" if mon_only else "DCD Armed: Listening for pilot tone...") if ok else "",
                            ),
                        )
                    ),
                )

        def _abort_gtk_dcd(*_: Any) -> None:
            bridge.force_abort_squelch()
            if hasattr(btn_dcd_toggle, "_lbl"):
                btn_dcd_toggle._lbl.set_text("Arm Auto-Decode Squelch (5s Rolling DCD)")
            nbsc_live_ui["set_dcd_button_armed"](False)
            btn_dcd_toggle.set_sensitive(True)
            btn_dcd_finish.set_sensitive(False)
            dcd_result_lbl.set_text("ABORTED / RESET -- Stream closed safely (no decode).")
            _on_gtk_dcd_status({
                "state": "STOPPED",
                "buffered_sec": 0.0,
                "standard": "Aborted / Reset",
                "signal_warning": "ABORTED / RESET -- Stream closed safely (no decode).",
            })

        if packet_registry.is_active("NBSC_Plus"):
            from Reely_Core.ui.gui_video_encoding import build_gtk4_video_encoding_page
            video_enc_ui = build_gtk4_video_encoding_page(
                app=app,
                bridge=bridge,
                stack=stack,
                make_gtk_section_header=make_gtk_section_header,
                make_gtk_action_button=make_gtk_action_button,
                append_gtk_ribbon=append_gtk_ribbon,
                get_profile_key=lambda: prof_keys[crush_prof_dd.get_selected()],
                set_status=set_status,
                initial_override=bool(bridge.settings.get("override_empirical_limits", False)),
                parent_window=win,
                refresh_global_cb=refresh_lists,
                append_log=append_log,
            )
            video_enc_holder["ui"] = video_enc_ui
        else:
            video_enc_holder["ui"] = None
            dis_vid_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            dis_vid_box.add_css_class("card-panel")
            dis_vid_lbl = Gtk.Label(
                label="NBSC_Plus packet is disabled or not installed. Enable NBSC_Plus in Installed Packets and restart to load Video Encoding.",
                xalign=0,
            )
            dis_vid_lbl.add_css_class("muted-text")
            dis_vid_box.append(dis_vid_lbl)
            stack.add_named(dis_vid_box, "video_encode")

        export_ui = build_gtk4_export_page(
            app=app,
            stack=stack,
            parent_window=win,
            make_gtk_section_header=make_gtk_section_header,
            make_gtk_action_button=make_gtk_action_button,
            append_gtk_ribbon=append_gtk_ribbon,
            set_status=set_status,
            append_log=append_log,
        )
        export_holder["ui"] = export_ui

        build_gtk4_info_page(
            stack=stack,
            make_gtk_section_header=make_gtk_section_header,
        )

        if packet_registry.is_active("NBSC_Plus"):
            from Reely_Core.ui.gui_nbsc_live import build_gtk4_nbsc_live_page
            nbsc_live_ui = build_gtk4_nbsc_live_page(
                app=app,
                bridge=bridge,
                stack=stack,
                make_gtk_section_header=make_gtk_section_header,
                make_gtk_action_button=make_gtk_action_button,
                append_gtk_ribbon=append_gtk_ribbon,
                switch_section=switch_section,
                dispatch_gtk=_dispatch_gtk,
                set_status=set_status,
                append_log=append_log,
                toggle_global_dcd_cb=lambda: _toggle_gtk_dcd(),
                alive_flag=_gtk_alive,
                parent_window=win,
                refresh_global_cb=refresh_lists,
            )
        else:
            dis_live_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            dis_live_box.add_css_class("card-panel")
            dis_live_lbl = Gtk.Label(
                label="NBSC_Plus packet is disabled or not installed. Enable NBSC_Plus in Installed Packets and restart to load Live CRT.",
                xalign=0,
            )
            dis_live_lbl.add_css_class("muted-text")
            dis_live_box.append(dis_live_lbl)
            stack.add_named(dis_live_box, "nbsc_live")
            nbsc_live_ui = {
                "controller": SimpleNamespace(buffer_mode="auto"),
                "on_dcd_live_event": None,
                "set_dcd_button_armed": lambda *_a: None,
                "set_volume_pct": lambda *_a: None,
                "set_muted": lambda *_a: None,
                "refresh_wavs": lambda *_a: None,
                "set_optical_mode": lambda *_a: None,
                "shutdown": lambda *_a: None,
            }
        nbsc_live_holder["ui"] = nbsc_live_ui

        from Reely_Core.ui.gui_optical_disc import build_gtk4_optical_disc_page
        optical_disc_holder["ui"] = build_gtk4_optical_disc_page(
            bridge=bridge,
            app=app,
            page_box=v_optical_disc,
            main_window=win,
        )

        def _update_gtk_cal_badge(prof: CalibrationProfile) -> None:
            kind, short_lbl, detail_tip = DeckRegistry.load().status_badge()
            gtk_cal_badge_btn.set_label(short_lbl)
            gtk_cal_badge_btn.set_tooltip_text(detail_tip)
            for cls_n in ("cal-badge-active", "cal-badge-bypassed", "cal-badge-stale"):
                gtk_cal_badge_btn.remove_css_class(cls_n)
            gtk_cal_badge_btn.add_css_class(f"cal-badge-{kind}")
            if video_enc_holder["ui"] is not None:
                video_enc_holder["ui"]["sync_from_calibration"](prof)

        cal_ui = build_gtk4_calibration_page(
            app=app,
            bridge=bridge,
            stack=stack,
            make_gtk_section_header=make_gtk_section_header,
            make_gtk_action_button=make_gtk_action_button,
            append_gtk_ribbon=append_gtk_ribbon,
            dispatch_gtk=_dispatch_gtk,
            set_status=set_status,
            append_log=append_log,
            on_profile_changed=_update_gtk_cal_badge,
        )
        _update_gtk_cal_badge(DeckRegistry.load().active_profile())

        dashboard_ui = build_gtk4_dashboard_page(
            app=app,
            stack=stack,
            get_gtk_texture=get_gtk_texture,
            get_asset_icon_path=get_asset_icon_path,
            switch_section=switch_section,
            set_status=set_status,
            alive_flag=_gtk_alive,
            initial_edition_name=packet_registry.edition_name,
            is_dest_locked=packet_registry.is_view_locked,
        )
        packet_ui_holders["dash"] = dashboard_ui

        def _sync_edition_branding() -> None:
            ed_name = packet_registry.edition_name
            win.set_title(ed_name)
            hb_title_lbl.set_text(ed_name)
            title_lbl.set_text(ed_name.upper())
            brand_home_btn.set_tooltip_text(f"Return to {ed_name} Dashboard")
            dashboard_ui["set_edition_name"](ed_name)

        def apply_packet_actuation() -> None:
            _sync_edition_branding()
            pkt_ui = packet_ui_holders.get("packets")
            if pkt_ui is not None:
                pkt_ui["sync_from_registry"](packet_registry)
            for k, btn in nav_buttons.items():
                set_widget_packet_locked(btn, packet_registry.is_view_locked(k))
            for ck, cbtn in cat_buttons.items():
                set_widget_packet_locked(cbtn, packet_registry.is_category_locked(ck))
            for dk in dashboard_ui["buttons"]:
                dashboard_ui["set_button_locked"](dk, packet_registry.is_view_locked(dk))
            cur_page = active_gtk_state.get("page", "")
            cur_cat = active_gtk_state.get("cat", "")
            if cur_page and cur_page not in ("dashboard", "packets") and packet_registry.is_view_locked(cur_page):
                switch_section("packets", persist_last=False)
            elif cur_page != "dashboard" and cur_cat:
                _rebuild_gtk_cat_pills(cur_cat, cur_page)

        def _rescan_packet_keys() -> Dict[str, Any]:
            packet_registry.rescan(create_dirs=True)
            apply_packet_actuation()
            _sync_gio_folder_monitors()
            refresh_lists()
            summary = packet_registry.summary_dict()
            append_log(
                f"\n[PACKETS] Rescan Keys -> {packet_registry.edition_badge_text} "
                f"(active={summary['installed_packets']}, missing={summary['missing_packets']})\n"
            )
            set_status(f"Rescanned packet keys: {packet_registry.edition_badge_text}")
            return summary

        def _confirm_packet_install(packet_id: str) -> Dict[str, Any]:
            res = packet_registry.install_packet(packet_id)
            apply_packet_actuation()
            if res.get("installed"):
                _sync_gio_folder_monitors()
                refresh_lists()
            append_log(f"\n[PACKETS] {res.get('message', '')}\n")
            set_status(res.get("message", f"Processed install request for {packet_id}."))
            return res

        def _toggle_packet_enabled(packet_id: str, enabled: bool) -> Dict[str, Any]:
            res = packet_registry.set_packet_enabled(packet_id, bool(enabled), raise_on_lockout=False)
            apply_packet_actuation()
            if res.get("ok"):
                _sync_gio_folder_monitors()
                refresh_lists()
            append_log(f"\n[PACKETS] {res.get('message', '')}\n")
            set_status(res.get("message", ""))
            return res

        packet_ui_holders["rescan"] = _rescan_packet_keys
        packet_ui_holders["confirm"] = _confirm_packet_install

        packets_ui = build_gtk4_packets_page(
            stack=stack,
            get_gtk_texture=get_gtk_texture,
            make_gtk_action_button=make_gtk_action_button,
            set_status=set_status,
            append_log=append_log,
            parent_window=win,
            get_suppress_flag=lambda: bool(bridge.settings.get("suppress_packet_install_prompt", False)),
            set_suppress_flag=lambda val: bridge.update_setting("suppress_packet_install_prompt", bool(val)),
            alive_flag=_gtk_alive,
            packet_registry=packet_registry,
            on_rescan=_rescan_packet_keys,
            on_install_confirmed=_confirm_packet_install,
            on_toggle_enabled=_toggle_packet_enabled,
            enable_auto_update_boot=(not dry_run),
        )
        packet_ui_holders["packets"] = packets_ui

        def set_sidebar_packet_locked(key: str, locked: bool) -> None:
            if key in nav_buttons:
                set_widget_packet_locked(nav_buttons[key], locked)
            if key in cat_buttons:
                set_widget_packet_locked(cat_buttons[key], locked)
            dashboard_ui["set_button_locked"](key, locked)

        btn_dcd_toggle.connect("clicked", _toggle_gtk_dcd)
        btn_dcd_finish.connect("clicked", lambda *_: bridge.finish_squelch_capture_now())
        btn_dcd_abort.connect("clicked", _abort_gtk_dcd)
        btn_rec_run.connect(
            "clicked",
            lambda *_: bridge.record_audio(
                rec_name_entry.get_text(),
                int(rec_dur_spin.get_value()),
            ),
        )
        btn_dec_run.connect(
            "clicked",
            lambda *_: bridge.decode_audio(
                get_sel("rx", dec_dd),
                prof_keys[dec_prof_dd.get_selected()],
            ),
        )
        btn_dec_swipe.connect(
            "clicked",
            lambda *_: bridge.decode_optical_disc_tracks("archival"),
        )

        # Self-sufficient per-packet Import / Export handlers
        btn_txt_imp.connect(
            "clicked",
            lambda *_: _gtk_import_packet(
                "Import Text or FSK Cassette WAV (Data_Archival)",
                dest_dir=app.cassette_text_dir,
                routed_exts={(".wav",): app.received_dir},
                filters=[("Text & Cassette WAV", ["*.txt", "*.md", "*.json", "*.csv", "*.log", "*.wav"])],
            ),
        )
        btn_txt_exp.connect(
            "clicked",
            lambda *_: _gtk_export_packet(
                "Export FSK WAV or Text File (Data_Archival)",
                (
                    get_sel("text_wavs", txt_wav_dd)
                    or get_sel("text_files", txt_file_dd)
                    or find_latest_file_in_dirs(
                        [app.export_loop_dir, app.cassette_text_dir, app.export_dir],
                        (".wav", ".txt", ".md"),
                    )
                    or ""
                ),
                empty_msg="No FSK WAV or text file selected/found to export.",
            ),
        )

        btn_conv_imp.connect(
            "clicked",
            lambda *_: _gtk_import_packet(
                "Import Files to Bulk Tape Archive (Convert/)",
                dest_dir=app.to_convert_dir,
            ),
        )
        btn_conv_exp.connect(
            "clicked",
            lambda *_: _gtk_export_packet(
                "Export Bulk Archive Tape WAV",
                (
                    find_latest_file_in_dirs([app.export_loop_dir, app.export_dir], (".wav",))
                    or ""
                ),
                empty_msg="No encoded archive WAV found in Export/Loop_folder/ or Export/.",
            ),
        )

        btn_dec_imp.connect(
            "clicked",
            lambda *_: _gtk_import_packet(
                "Import Cassette Audio Recording (Convert/Loop_folder/)",
                dest_dir=app.received_dir,
                filters=[("Cassette Audio", ["*.wav", "*.mp3", "*.flac", "*.ogg", "*.m4a"])],
            ),
        )
        btn_dec_exp.connect(
            "clicked",
            lambda *_: _gtk_export_packet(
                "Export Restored File (Data_Archival)",
                (
                    find_latest_file_in_dirs(
                        [
                            app.cassette_text_dir,
                            app.converted_dir,
                            app.formatted_images_dir,
                            app.formatted_video_dir,
                            app.cassette_music_dir,
                        ]
                    )
                    or ""
                ),
                clean_nbsc_name=False,
                empty_msg="No restored file found in Formatted/ to export.",
            ),
        )

        def _find_music_midi() -> str:
            sel_src = get_sel("modern_audio", mtrans_audio_dd)
            search_m = [app.cassette_music_dir, app.export_music_dir, app.converted_dir, app.convert_music_dir]
            if sel_src:
                stem = os.path.splitext(os.path.basename(sel_src))[0]
                if stem:
                    matched = find_latest_file_in_dirs(search_m, (".mid", ".midi"), contains_any=(stem,))
                    if matched:
                        return matched
            return find_latest_file_in_dirs(search_m, (".mid", ".midi")) or ""

        def _find_music_wav() -> str:
            sel_sid = get_sel("sid_files", mtrans_sid_dd)
            search_w = [app.export_music_dir, app.cassette_music_dir, app.export_dir]
            if sel_sid:
                stem = os.path.splitext(os.path.basename(sel_sid))[0]
                if stem:
                    matched = find_latest_file_in_dirs(search_w, (".wav",), contains_any=(stem,))
                    if matched:
                        return matched
            return find_latest_file_in_dirs(search_w, (".wav",)) or ""

        btn_mtrans_imp.connect(
            "clicked",
            lambda *_: _gtk_import_packet(
                "Import Audio, MIDI, or SID File (Music)",
                dest_dir=app.convert_music_dir,
                routed_exts={(".sid",): app.cassette_music_dir},
                filters=[("Audio / MIDI / SID", ["*.wav", "*.mp3", "*.flac", "*.ogg", "*.m4a", "*.mp4", "*.mid", "*.midi", "*.sid"])],
            ),
        )
        btn_mtrans_exp_mid.connect(
            "clicked",
            lambda *_: _gtk_export_packet(
                "Export Extracted MIDI (.mid)",
                _find_music_midi(),
                clean_nbsc_name=False,
                filters=[("MIDI Sequence", ["*.mid", "*.midi"])],
                empty_msg="No extracted .mid file found in Formatted/Music/ or Export/Music/.",
            ),
        )
        btn_mtrans_exp_sid.connect(
            "clicked",
            lambda *_: _gtk_export_packet(
                "Export 3-Voice C64 SID (.sid)",
                get_sel("sid_files", mtrans_sid_dd)
                or find_latest_file_in_dirs([app.cassette_music_dir, app.export_music_dir], (".sid",))
                or "",
                clean_nbsc_name=False,
                filters=[("C64 SID Tune", ["*.sid"])],
                empty_msg="No .sid tune selected or found in Formatted/Music/.",
            ),
        )
        btn_mtrans_exp_wav.connect(
            "clicked",
            lambda *_: _gtk_export_packet(
                "Export Rendered / Cassette Audio (.wav)",
                _find_music_wav(),
                filters=[("WAV Audio", ["*.wav"])],
                empty_msg="No rendered or cassette .wav file found for Music Translator.",
            ),
        )

        btn_sand_imp_wav.connect(
            "clicked",
            lambda *_: _gtk_import_packet(
                "Import Cassette WAV into Mystery Sandbox",
                dest_dir=app.received_dir,
                filters=[("Cassette WAV", ["*.wav", "*.wav.*", "*.NBSC_plus*"])],
            ),
        )
        btn_sand_exp_wav.connect(
            "clicked",
            lambda *_: _gtk_export_packet(
                "Export Inspected Cassette WAV",
                get_sel("text_wavs", sand_wav_dd)
                or find_latest_file_in_dirs([app.received_dir, app.export_dir], (".wav",))
                or "",
                filters=[("WAV Audio", ["*.wav"])],
                empty_msg="No cassette WAV selected/found to export.",
            ),
        )

        btn_retro_imp.connect(
            "clicked",
            lambda *_: _gtk_import_packet(
                "Import Retro Binary / Game or Cassette WAV",
                dest_dir=app.cassette_games_dir,
                routed_exts={(".wav",): app.received_dir},
                filters=[("Retro Binaries & Cassette WAV", ["*.prg", "*.sid", "*.d64", "*.t64", "*.tap", "*.rom", "*.bin", "*.wav"])],
            ),
        )
        btn_retro_exp.connect(
            "clicked",
            lambda *_: _gtk_export_packet(
                "Export Retro Binary or Cassette File",
                (
                    get_sel("retro", retro_dd)
                    or get_sel("rx", retro_tape_dd)
                    or find_latest_file_in_dirs([app.cassette_games_dir, app.export_dir])
                    or ""
                ),
                empty_msg="No retro binary or tape file selected to export.",
            ),
        )
        btn_vu_run.connect(
            "clicked",
            lambda *_: (
                pipeline_drawer.set_visible(True),
                bridge.run_vu_meter(6.0),
            ),
        )
        btn_test_run.connect("clicked", lambda *_: bridge.run_self_test())
        btn_refresh_all.connect("clicked", lambda *_: refresh_lists())

        def _check_gtk_folder_diff() -> bool:
            _gtk_folder_snapshot["debounce_pending"] = False
            if not _gtk_alive.get("ok"):
                return False
            try:
                cur_sig = WorkspaceFolderWatcher.compute_snapshot(app)
                if _gtk_folder_snapshot["sig"] is not None and cur_sig != _gtk_folder_snapshot["sig"]:
                    _gtk_folder_snapshot["sig"] = cur_sig
                    refresh_lists()
            except Exception:
                pass
            return False

        def _on_gio_dir_event(*_args: Any) -> None:
            if not _gtk_alive.get("ok") or _gtk_folder_snapshot["debounce_pending"]:
                return
            _gtk_folder_snapshot["debounce_pending"] = True
            GLib.timeout_add(110, _check_gtk_folder_diff)

        def _sync_gio_folder_monitors() -> None:
            for d_path in WorkspaceFolderWatcher.watched_directories(app):
                if d_path in _gtk_folder_monitors:
                    continue
                try:
                    gfile = Gio.File.new_for_path(d_path)
                    mon = gfile.monitor_directory(Gio.FileMonitorFlags.NONE, None)
                    mon.connect("changed", _on_gio_dir_event)
                    _gtk_folder_monitors[d_path] = mon
                except Exception:
                    pass

        def _poll_gtk_workspace_folders() -> bool:
            if not _gtk_alive.get("ok"):
                return False
            _sync_gio_folder_monitors()
            _check_gtk_folder_diff()
            return bool(_gtk_alive.get("ok"))

        def _on_gtk_close(*_args: Any) -> bool:
            _gtk_alive["ok"] = False
            for mon in list(_gtk_folder_monitors.values()):
                try:
                    mon.cancel()
                except Exception:
                    pass
            _gtk_folder_monitors.clear()
            dashboard_ui["shutdown"]()
            nbsc_live_ui["shutdown"]()
            ReelyRouteMonitor.instance().stop()
            bridge.force_abort_squelch()
            return False

        shortcut_prompt_guard = {"shown": False}

        def maybe_prompt_desktop_shortcut(
            *,
            present: bool = True,
            home_dir: Optional[str] = None,
            desktop_dir: Optional[str] = None,
            applications_dir: Optional[str] = None,
        ) -> Optional[Any]:
            if shortcut_prompt_guard["shown"]:
                return None
            r_dir = getattr(app, "root_dir", BASE_DIR)
            if bool(bridge.settings.get("shortcut_prompted", False)):
                return None
            if shortcut_exists(
                r_dir,
                home_dir=home_dir,
                desktop_dir=desktop_dir,
                applications_dir=applications_dir,
            ):
                return None
            shortcut_prompt_guard["shown"] = True

            def _on_shortcut_yes() -> None:
                res = create_shortcut(
                    r_dir,
                    home_dir=home_dir,
                    desktop_dir=desktop_dir,
                    applications_dir=applications_dir,
                )
                bridge.update_setting("shortcut_prompted", True)
                msg = str(res.get("message") or "Desktop shortcut created.")
                _refresh_gtk_shortcut_status(
                    msg,
                    home_dir=home_dir,
                    desktop_dir=desktop_dir,
                    applications_dir=applications_dir,
                )
                append_log(f"\n[SHORTCUT] {msg}\n")
                set_status(msg)

            def _on_shortcut_no() -> None:
                bridge.update_setting("shortcut_prompted", True)
                _refresh_gtk_shortcut_status(
                    "Shortcut prompt dismissed (re-create anytime in Settings).",
                    home_dir=home_dir,
                    desktop_dir=desktop_dir,
                    applications_dir=applications_dir,
                )

            return show_gtk4_shortcut_prompt(
                on_yes=_on_shortcut_yes,
                on_no=_on_shortcut_no,
                parent_window=win,
                present=present,
            )

        shortcut_prompt_holder["fn"] = maybe_prompt_desktop_shortcut

        win.connect("close-request", _on_gtk_close)
        apply_packet_actuation()
        unlocked_views = [k for k in PAGE_TO_CATEGORY.keys() if not packet_registry.is_view_locked(k)]
        startup_view = resolve_startup_view(bridge.settings, unlocked_views)
        switch_section(startup_view, persist_last=False)
        apply_settings_to_ui(reveal_diag=True)
        refresh_lists()
        _sync_gio_folder_monitors()
        if not dry_run and startup_view == "dashboard":
            GLib.idle_add(lambda: (maybe_prompt_desktop_shortcut(present=True), False)[1])
        if dry_run:
            def _finish_dry_run() -> bool:
                try:
                    assert len(_gtk_folder_monitors) > 0, "Expected Gio folder monitors to initialize"
                    assert _gtk_folder_snapshot["sig"] is not None, "Expected folder snapshot"
                    assert win.get_title() == packet_registry.edition_name
                    assert hb_title_lbl.get_text() == packet_registry.edition_name
                    assert title_lbl.get_text() == packet_registry.edition_name.upper()
                    switch_section("dashboard", persist_last=False)
                    assert active_gtk_state["page"] == "dashboard"
                    dash_state = dashboard_ui["get_state"]()
                    assert dash_state["edition_name"] == packet_registry.edition_name
                    dashboard_ui["set_hovered_key"]("calibration")
                    assert dashboard_ui["get_state"]()["hover_key"] == "calibration"
                    dashboard_ui["set_hovered_key"](None)
                    for sec_k in ("music_trans", "crush", "video_encode", "nbsc_live", "export_file", "info", "packets"):
                        if not packet_registry.is_view_locked(sec_k):
                            switch_section(sec_k, persist_last=False)
                    pkt_state = packets_ui["get_state"]()
                    assert pkt_state["packet_ids"] == list(PACKET_CATALOG_IDS), pkt_state
                    assert pkt_state["edition_text"] == packet_registry.edition_badge_text, pkt_state
                    assert pkt_state["honeycomb_ready"] is True
                    assert export_holder["ui"] is not None
                    assert export_holder["ui"]["get_dest_dir"]().endswith("Downloads")
                    assert gtk_vol_box.get_visible(), "Expected top-right volume control beside calibration badge"
                    gtk_vol_scale.set_value(55.0)
                    assert int(round(gtk_vol_scale.get_value())) == 55
                    gtk_vol_mute_btn.emit("clicked")
                    assert _gtk_vol_state["muted"] != _gtk_init_muted
                    gtk_vol_mute_btn.emit("clicked")
                    gtk_vol_scale.set_value(float(_gtk_init_vol))
                    if video_enc_holder["ui"] is not None and not packet_registry.is_view_locked("video_encode"):
                        video_enc_holder["ui"]["set_preset"]("nbsc_plus_200_15s_exp")
                        video_enc_holder["ui"]["set_override"](False)
                        assert not video_enc_holder["ui"]["get_state"]()["encode_sensitive"]
                        video_enc_holder["ui"]["set_override"](True)
                        assert video_enc_holder["ui"]["get_state"]()["encode_sensitive"]
                        video_enc_holder["ui"]["set_override"](
                            bool(bridge.settings.get("override_empirical_limits", False))
                        )
                        video_enc_holder["ui"]["select_safe_preset"]()
                    if _dry_run_inspector is not None:
                        _dry_run_inspector(
                            {
                                "win": win,
                                "hb_title_lbl": hb_title_lbl,
                                "title_lbl": title_lbl,
                                "brand_home_btn": brand_home_btn,
                                "dashboard_ui": dashboard_ui,
                                "packets_ui": packets_ui,
                                "packet_registry": packet_registry,
                                "nav_buttons": nav_buttons,
                                "cat_buttons": cat_buttons,
                                "cat_pill_widgets": cat_pill_widgets,
                                "active_gtk_state": active_gtk_state,
                                "switch_section": switch_section,
                                "on_gtk_category_clicked": on_gtk_category_clicked,
                                "apply_packet_actuation": apply_packet_actuation,
                                "rescan_packet_keys": _rescan_packet_keys,
                                "shortcut_btn": shortcut_btn,
                                "shortcut_status_lbl": shortcut_status_lbl,
                                "trigger_create_desktop_shortcut": _trigger_create_desktop_shortcut,
                                "maybe_prompt_desktop_shortcut": maybe_prompt_desktop_shortcut,
                                "bridge": bridge,
                            }
                        )
                except Exception as exc:
                    _activate_error.append(exc)
                _on_gtk_close()
                win.close()
                application.quit()
                return False

            GLib.timeout_add(80, _finish_dry_run)
        else:
            GLib.timeout_add(900, _poll_gtk_workspace_folders)
            append_log("Reely Ready.\n")
            win.present()

    def on_activate(application: Any) -> None:
        try:
            _activate_impl(application)
        except Exception as exc:
            import traceback
            traceback.print_exc(file=sys.stderr)
            _activate_error.append(exc)
            if _win_ref:
                try:
                    _win_ref[0].close()
                except Exception:
                    pass
            application.quit()

    gtk_app.connect("activate", on_activate)
    gtk_app.run([])
    if _activate_error:
        raise _activate_error[0]
    if dry_run:
        print("GTK 4.0 Dark-Grey Sidebar GUI, Calibration Category, Asset Icons, Gio Monitors & PreflightAuditor verified cleanly (dry-run).")


def launch_gui(
    app: Optional[Any] = None,
    dry_run: bool = False,
    preflight_issue: Optional[str] = None,
    available_ram_mb: Optional[float] = None,
    min_gui_ram_mb: Optional[float] = None,
    toolkit: Optional[str] = None,
) -> None:
    """
    Main GUI launcher entry point.

    Enforces GUI packet enable state and pure-stdlib low-RAM pre-flight BEFORE
    loading heavy DSP/toolkit modules, selecting strictly one GUI toolkit per
    platform (`gtk4` primary on Linux, `tkinter` primary on Windows/macOS) and
    falling back to interactive CLI when unable to initialize any toolkit.
    """
    if app is None:
        from Reely_Core.core.app import CassetteApp
        app = CassetteApp(BASE_DIR)

    reg = getattr(app, "packet_registry", None)
    if reg is not None and not reg.is_active("GUI"):
        print("GUI packet is disabled in packet_config.json. Falling back to CLI...")
        if not dry_run:
            app.run_menu()
        return

    ram_ok, _avail_mb, _thr_mb, ram_msg = check_gui_ram_preflight(
        root_dir=getattr(app, "root_dir", BASE_DIR),
        min_ram_mb=min_gui_ram_mb,
        available_ram_mb=available_ram_mb,
    )
    if not ram_ok:
        print(f"Low-RAM pre-flight fallback: {ram_msg} Launching CLI...")
        if not dry_run:
            app.run_menu()
        return

    _ensure_dsp_loaded(root_dir=getattr(app, "root_dir", BASE_DIR))

    errors: List[str] = []
    for candidate in resolve_gui_toolkit_order(env_toolkit=toolkit):
        if candidate == "gtk4":
            try:
                import gi
                gi.require_version("Gtk", "4.0")
                from gi.repository import Gtk  # noqa: F401
                _run_gtk4_gui(app, dry_run=dry_run, preflight_issue=preflight_issue)
                return
            except Exception as exc:
                errors.append(f"GTK 4.0: {exc}")
        elif candidate == "tk":
            try:
                import tkinter  # noqa: F401
                _run_tkinter_gui(app, dry_run=dry_run, preflight_issue=preflight_issue)
                return
            except Exception as exc:
                errors.append(f"Tkinter: {exc}")

    err_msg = "; ".join(errors) if errors else "no GUI toolkit enabled"
    print(f"GUI unavailable (could not initialize {err_msg}).")
    print("Falling back to interactive CLI menu...")
    if not dry_run:
        app.run_menu()


if __name__ == "__main__":
    is_dry = "--dry-run" in sys.argv
    pf_issue: Optional[str] = None
    if "--preflight-issue" in sys.argv:
        idx = sys.argv.index("--preflight-issue")
        if idx + 1 < len(sys.argv):
            pf_issue = sys.argv[idx + 1]
    req_tk: Optional[str] = "tk" if "--tk" in sys.argv else ("gtk4" if "--gtk4" in sys.argv else None)
    launch_gui(dry_run=is_dry, preflight_issue=pf_issue, toolkit=req_tk)
