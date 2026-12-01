"""Core application controller (`CassetteApp`), activity logger, lazy backend loader, and CLI dispatcher."""

import argparse
import array
from collections import deque
import importlib
import io
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
import zlib
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from Reely_Core.core.paths import (
    PROJECT_ROOT,
    _ensure_user_site_packages,
    core_workspace_dirs_for,
    decks_dir_for,
    gui_settings_path_for,
    settings_dir_for,
    workspace_dirs_for,
)
from Reely_Core.core.packet_registry import (
    FEATURE_PACKET_IDS,
    PacketRegistry,
    check_gui_ram_preflight,
    get_active_root_dir,
    set_active_root_dir,
)

_ensure_user_site_packages()

_PROFILE_CHOICES = ("vintage", "standard", "turbo")

_BACKEND_EXPORTS: Dict[str, Tuple[str, str]] = {
    "AudioHardware": ("Reely_Core.audio.audio_hw", "AudioHardware"),
    "AudioHWError": ("Reely_Core.audio.audio_hw", "AudioHWError"),
    "DeviceManager": ("Reely_Core.audio.audio_hw", "DeviceManager"),
    "ArchiveError": ("Reely_Core.Data_Archival.modem", "ArchiveError"),
    "BlockTextCodec": ("Reely_Core.Data_Archival.modem", "BlockTextCodec"),
    "ModemError": ("Reely_Core.Data_Archival.modem", "ModemError"),
    "PROFILES": ("Reely_Core.Data_Archival.modem", "PROFILES"),
    "TapeArchive": ("Reely_Core.Data_Archival.modem", "TapeArchive"),
    "TapeModem": ("Reely_Core.Data_Archival.modem", "TapeModem"),
    "HardwareStressMode": ("Reely_Core.Music.sid_converter", "HardwareStressMode"),
    "MIDIToSIDCompiler": ("Reely_Core.Music.sid_converter", "MIDIToSIDCompiler"),
    "MIDITranscriber": ("Reely_Core.Music.sid_converter", "MIDITranscriber"),
    "ModernToRetroMusicTranslator": ("Reely_Core.Music.sid_converter", "ModernToRetroMusicTranslator"),
    "MOS6510CPU": ("Reely_Core.Retro_Emu.sid_emulator", "MOS6510CPU"),
    "MOS6581SID": ("Reely_Core.Retro_Emu.sid_emulator", "MOS6581SID"),
    "MysteryCassetteSandbox": ("Reely_Core.Retro_Emu.sid_emulator", "MysteryCassetteSandbox"),
    "RetroGameManager": ("Reely_Core.Retro_Emu.sid_emulator", "RetroGameManager"),
    "ImageAndFormatManager": ("Reely_Core.core.video_crush", "ImageAndFormatManager"),
    "VideoCrusher": ("Reely_Core.core.video_crush", "VideoCrusher"),
    "build_announcement": ("Reely_Core.audio.voice", "build_announcement"),
}

_BACKEND_LOCK = threading.Lock()
_BACKEND_LOADED = False
_BACKEND_LOADED_KEY: Optional[Tuple[Any, ...]] = None


def _ensure_backend_loaded(
    progress_cb: Optional[Callable[[int, str], None]] = None,
    *,
    root_dir: Optional[str] = None,
    packet_registry: Optional[Any] = None,
    force_refresh: bool = False,
) -> None:
    """
    Lazily import backend engines and populate module-level symbols on `app`
    without importing disabled feature packets (0 bytes RAM for disabled packets).
    """
    global _BACKEND_LOADED, _BACKEND_LOADED_KEY
    with _BACKEND_LOCK:
        reg = packet_registry or PacketRegistry(root_dir or get_active_root_dir(), create_dirs=False)
        state_key = (
            reg.root_dir,
            tuple((pid, bool(reg.is_active(pid))) for pid in FEATURE_PACKET_IDS),
        )
        if _BACKEND_LOADED and not force_refresh and _BACKEND_LOADED_KEY == state_key:
            return
        stages = (
            ("Reely_Core.audio.audio_hw", 41, "Loading Audio Hardware Router...", None),
            ("Reely_Core.Data_Archival.modem", 43, "Loading AFSK Modem & Archive Engine...", "Data_Archival"),
            ("Reely_Core.audio.voice", 45, "Loading Spoken Track Cue Engine...", None),
            ("Reely_Core.core.video_crush", 47, "Loading Video & Image Crushing Engine...", None),
            ("Reely_Core.Retro_Emu.sid_emulator", 49, "Loading MOS 6510 / 6581 SID Emulator...", "Retro_Emu"),
            ("Reely_Core.Music.sid_converter", 51, "Loading Polyphonic DSP & SID Compiler...", "Music"),
        )
        loaded_mods: Dict[str, Any] = {}
        for mod_name, pct, msg, req_pid in stages:
            if req_pid is not None and not reg.is_active(req_pid):
                loaded_mods[mod_name] = None
                continue
            if progress_cb:
                try:
                    progress_cb(pct, msg)
                except Exception:
                    pass
            try:
                loaded_mods[mod_name] = importlib.import_module(mod_name)
            except ImportError:
                if req_pid is not None:
                    loaded_mods[mod_name] = None
                else:
                    raise

        g = globals()
        for sym, (mod_name, attr_name) in _BACKEND_EXPORTS.items():
            mod_obj = loaded_mods.get(mod_name)
            g[sym] = getattr(mod_obj, attr_name) if mod_obj is not None else None
        _BACKEND_LOADED = True
        _BACKEND_LOADED_KEY = state_key


def __getattr__(name: str) -> Any:
    """PEP 562 lazy attribute lookup for deferred backend exports."""
    if name in _BACKEND_EXPORTS:
        _ensure_backend_loaded()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _read_gui_enforce_flag(root_dir: str) -> bool:
    """Read gui_settings.json cleanly without importing heavy GUI or DSP stacks."""
    cfg_path = gui_settings_path_for(root_dir)
    if not os.path.isfile(cfg_path):
        legacy_cfg = os.path.join(root_dir, "logs", "gui_settings.json")
        cfg_path = legacy_cfg if os.path.isfile(legacy_cfg) else cfg_path
    if not os.path.isfile(cfg_path):
        return False
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return bool(data.get("enforce_gui", False)) if isinstance(data, dict) else False
    except Exception:
        return False

# Terminal ANSI formatting
BOLD = "\033[1m"
CYAN = "\033[96m"
YELLOW = "\033[93m"
GREEN = "\033[92m"
RED = "\033[91m"
MAGENTA = "\033[95m"
RESET = "\033[0m"
DIM = "\033[2m"

BANNER = f"""
{CYAN}{BOLD}========================================================================
   📼  C A S S E T T E   T A P E   D A T A   M O D E M  📼
   Reversible Audio Storage Suite for Physical Cassette Decks
========================================================================{RESET}
"""


class Logger:
    """
    Append-only structured activity logger that records every encode, decode,
    playback, recording, and video downscale operation to `logs/tape_activity.log`.
    """

    def __init__(self, log_dir: str):
        self.log_dir = log_dir
        self.log_file = os.path.join(log_dir, "tape_activity.log")
        try:
            os.makedirs(log_dir, exist_ok=True)
        except OSError:
            pass

    def log(self, action: str, status: str, details: Dict[str, Any]) -> None:
        """Writes a timestamped activity entry with key-value metadata to disk."""
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lines = [f"[{timestamp}] [ACTION: {action}] [STATUS: {status}]"]
        for k, v in details.items():
            lines.append(f"  • {k:<18}: {v}")
        lines.append("-" * 72 + "\n")
        entry = "\n".join(lines)

        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(entry)
        except Exception:
            pass

    def get_recent_entries(self, max_lines: int = 40) -> str:
        """Returns the last `max_lines` lines from `tape_activity.log` in O(1) memory."""
        if not os.path.isfile(self.log_file):
            return "No activity recorded yet."
        try:
            with open(self.log_file, "r", encoding="utf-8") as f:
                return "".join(deque(f, maxlen=max_lines))
        except Exception as e:
            return f"Error reading logs: {e}"


class CassetteApp:
    """
    Stateful controller managing workspace directories, interactive menu flows,
    duration guardrail enforcement, and diagnostic self-tests.
    """

    def __init__(self, root_dir: Optional[str] = None):
        root_dir = os.path.abspath(root_dir or PROJECT_ROOT)
        set_active_root_dir(root_dir)
        self.root_dir = root_dir
        self.to_convert_dir = os.path.join(root_dir, "Convert")
        self.convert_images_dir = os.path.join(self.to_convert_dir, "Images")
        self.convert_music_dir = os.path.join(self.to_convert_dir, "Music")
        self.convert_video_dir = os.path.join(self.to_convert_dir, "Video")
        self.convert_movies_dir = os.path.join(self.to_convert_dir, "movies")
        self.received_dir = os.path.join(self.to_convert_dir, "Loop_folder")

        self.export_dir = os.path.join(root_dir, "Export")
        self.export_images_dir = os.path.join(self.export_dir, "Images")
        self.export_loop_dir = os.path.join(self.export_dir, "Loop_folder")
        self.export_music_dir = os.path.join(self.export_dir, "Music")
        self.export_videos_dir = os.path.join(self.export_dir, "Videos")
        self.cassette_games_dir = os.path.join(self.export_dir, "Retro")

        self.converted_dir = os.path.join(root_dir, "Formatted")
        self.formatted_images_dir = os.path.join(self.converted_dir, "Images")
        self.formatted_video_dir = os.path.join(self.converted_dir, "Video")
        self.cassette_data_dir = self.converted_dir
        self.cassette_text_dir = os.path.join(self.converted_dir, "Loop_folder")
        self.cassette_music_dir = os.path.join(self.converted_dir, "Music")

        self.logs_dir = settings_dir_for(root_dir)
        self.decks_dir = decks_dir_for(root_dir)
        self.retro_emu_dir = os.path.join(root_dir, "Reely_Core", "Retro_Emu")
        self.packet_registry = PacketRegistry(root_dir, create_dirs=False)

        for d in (*core_workspace_dirs_for(root_dir), *self.packet_registry.active_workspace_dirs()):
            try:
                os.makedirs(d, exist_ok=True)
            except OSError:
                pass
        try:
            os.makedirs(self.convert_movies_dir, exist_ok=True)
        except OSError:
            pass

        self._stage_initial_cassette_hierarchy()
        self.logger = Logger(self.logs_dir)

    def __getattribute__(self, name: str) -> Any:
        if name.startswith("action_") or name == "run_menu":
            r_dir = object.__getattribute__(self, "root_dir")
            reg = object.__getattribute__(self, "packet_registry")
            _ensure_backend_loaded(root_dir=r_dir, packet_registry=reg)
        return super().__getattribute__(name)

    def _stage_initial_cassette_hierarchy(self) -> None:
        """
        Non-destructively stages workspace sample binaries into `Export/Retro/`
        and `Formatted/` if not already present.
        """
        candidates = [
            (os.path.join(self.to_convert_dir, "Daniel_s climb.txt"), os.path.join(self.cassette_text_dir, "Daniel_s climb.txt")),
        ]
        if self.packet_registry.is_active("Music"):
            candidates.append(
                (os.path.join(self.root_dir, "A_Mind_Is_Born.sid"), os.path.join(self.cassette_music_dir, "A_Mind_Is_Born.sid"))
            )
        if self.packet_registry.is_active("Retro_Emu"):
            candidates.extend([
                (os.path.join(self.retro_emu_dir, "a_mind_is_born.prg"), os.path.join(self.cassette_games_dir, "a_mind_is_born.prg")),
                (os.path.join(self.root_dir, "a_mind_is_born.prg"), os.path.join(self.cassette_games_dir, "a_mind_is_born.prg")),
            ])
        for src, dst in candidates:
            try:
                if os.path.isfile(src) and os.path.isdir(os.path.dirname(dst)) and not os.path.exists(dst):
                    shutil.copy2(src, dst)
            except OSError:
                pass

    def get_app_dirs(self) -> Dict[str, str]:
        """Return a dictionary of all managed workspace directories."""
        return {
            "root_dir": self.root_dir,
            "to_convert_dir": self.to_convert_dir,
            "convert_movies_dir": self.convert_movies_dir,
            "export_dir": self.export_dir,
            "received_dir": self.received_dir,
            "converted_dir": self.converted_dir,
            "logs_dir": self.logs_dir,
            "decks_dir": self.decks_dir,
            "cassette_data_dir": self.cassette_data_dir,
            "cassette_text_dir": self.cassette_text_dir,
            "cassette_music_dir": self.cassette_music_dir,
            "cassette_games_dir": self.cassette_games_dir,
            "retro_emu_dir": self.retro_emu_dir,
        }

    @staticmethod
    def _prompt(prompt_text: str, default: str = "") -> str:
        """Safe wrapper around `input()` that handles EOF/Ctrl+C gracefully."""
        try:
            return input(prompt_text).strip()
        except (EOFError, KeyboardInterrupt):
            return default

    def list_files_in(self, directory: str, extensions: Tuple[str, ...] = ()) -> List[str]:
        """
        Lists user files in `directory` and its immediate subdirectories sorted
        alphabetically, ignoring hidden files, transient `_loop_` video files,
        and folder guide notes (`ABOUT_*`, `DROP_FILES*`).
        """
        res: List[str] = []
        if not directory or not os.path.isdir(directory):
            return res
        seen_real: set = set()
        low_exts = tuple(e.lower() for e in extensions) if extensions else ()

        def _collect_dir(folder: str, include_subdirs: bool) -> None:
            try:
                with os.scandir(folder) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError:
                return
            for entry in entries:
                item = entry.name
                if entry.is_dir(follow_symlinks=False):
                    if include_subdirs and not item.startswith(".") and item != "__pycache__":
                        _collect_dir(entry.path, False)
                    continue
                if not entry.is_file():
                    continue
                if (
                    item.startswith("ABOUT_")
                    or item.startswith("DROP_FILES")
                    or item.startswith(".")
                    or "_loop_" in item
                ):
                    continue
                if low_exts:
                    matches_ext = item.lower().endswith(low_exts)
                    if not matches_ext:
                        if ".wav" in low_exts:
                            from Reely_Core.core.file_io import is_nbsc_vault_filename
                            if not is_nbsc_vault_filename(item):
                                continue
                        else:
                            continue
                rp = os.path.realpath(entry.path)
                if rp not in seen_real:
                    seen_real.add(rp)
                    res.append(entry.path)

        _collect_dir(directory, True)
        return sorted(res, key=lambda p: (os.path.basename(p).lower(), p.lower()))

    def estimate_track_seconds(self, file_path: str, baud: int = 1200) -> Tuple[float, int, int]:
        """
        Calculates expected cassette audio duration in seconds, raw byte size,
        and compressed payload byte size for `file_path` at `baud`.
        Uses a fast 64 KB compressibility probe on large files to avoid redundant
        level-9 zlib compression over already-compressed media (.mp4/.zip/.png).
        """
        raw_size = os.path.getsize(file_path)
        try:
            with open(file_path, "rb") as f:
                if raw_size > 65536:
                    probe = f.read(65536)
                    if len(zlib.compress(probe, level=6)) >= 65536 * 0.99:
                        comp_size = raw_size
                    else:
                        content = probe + f.read()
                        compressed = zlib.compress(content, level=9)
                        comp_size = len(compressed) if len(compressed) < len(content) else len(content)
                else:
                    content = f.read()
                    compressed = zlib.compress(content, level=9)
                    comp_size = len(compressed) if len(compressed) < len(content) else len(content)
        except Exception:
            comp_size = raw_size

        payload_bytes = 31 + comp_size  # 31-byte archive header + payload
        data_seconds = (payload_bytes * 11) / baud  # 11 UART bits per byte
        voice_seconds = 5.0
        pilot_seconds = 1.0
        trailer_and_gap = 3.0
        total_seconds = voice_seconds + pilot_seconds + data_seconds + trailer_and_gap
        return total_seconds, raw_size, comp_size

    def select_profile(self) -> str:
        """Prompts the user to choose an AFSK baud rate profile (default: 'standard')."""
        _ensure_backend_loaded()
        print(f"\n{YELLOW}Select Baud Profile:{RESET}")
        keys = list(PROFILES.keys())
        for idx, key in enumerate(keys, 1):
            p = PROFILES.get(key, {})
            print(f"  [{idx}] {BOLD}{p.get('name', key)}{RESET} - {DIM}{p.get('desc', '')}{RESET}")
        print("  [Enter] Standard (1200 Baud) [Default]")

        choice = self._prompt(f"{CYAN}Choice [1-{len(keys)} or Enter]: {RESET}", "")
        if choice in ("1", "2", "3") and int(choice) <= len(keys):
            return keys[int(choice) - 1]
        return "standard"

    def run_menu(self) -> None:
        """Main interactive CLI loop displaying folders, active hardware, and actions."""
        _ensure_backend_loaded()
        while True:
            active_in, active_out = DeviceManager.get_active_devices()
            in_desc = active_in.get("desc", active_in.get("name", "Default"))
            out_desc = active_out.get("desc", active_out.get("name", "Default"))

            print(BANNER)
            print(f"{BOLD}Cassette Data Hierarchy & Dedicated Folders:{RESET}")
            print(f"  📝 {CYAN}cassette_data/text/{RESET}              : Offline Text & Block-Parsed Data Storage")
            print(f"  🎵 {CYAN}cassette_data/music_conversions/{RESET} : Modern-to-Retro 3-Voice C64 SID Music (.sid)")
            print(f"  📥 {CYAN}to_convert/{RESET} & {CYAN}export/{RESET}            : General File Staging & Tape WAV Output")
            print(f"  🎙️ {CYAN}received_audio/{RESET} & {CYAN}converted_files/{RESET}: Recorded Tape Audio & Verified Extractions")
            print(f"  🕹️ {DIM}cassette_data/legacy_games/      : Secondary / Optional Legacy Game Images{RESET}")
            print("-" * 72)
            print(f"{BOLD}Current Audio Hardware:{RESET}")
            print(f"  🎧 {MAGENTA}Audio Out (Tape Record){RESET} : {BOLD}{out_desc}{RESET}")
            print(f"  🎙️ {MAGENTA}Audio In  (Tape Import){RESET} : {BOLD}{in_desc}{RESET}")
            print("-" * 72)
            print(f"{BOLD}Primary Cassette Architecture:{RESET}")
            print(f"  {CYAN}[1]{RESET} 📝 Text & Data Storage (Two-Way FSK Block-Parsing Encode & Decode)")
            print(f"  {CYAN}[2]{RESET} 🔍 Mystery Cassette Sandbox (Safe Header Inspection & Manual Confirm)")
            print(f"  {CYAN}[3]{RESET} 🎵 Modern Audio -> Retro 3-Voice C64 SID Music Translator (.sid)")
            print(f"  {CYAN}[4]{RESET} 📼 Bulk File / Media Archive -> Cassette Audio (to_convert/ -> export/)")
            print(f"  {CYAN}[v]{RESET} 🎬 Video Crusher & Image Format Converter")
            print(f"  {CYAN}[5]{RESET} 📻 Play / Export Audio to Cassette Deck (Soundcard Output)")
            print(f"  {CYAN}[6]{RESET} 🎙️ Record Audio from Cassette Deck (Line-In / Mic)")
            print(f"  {CYAN}[7]{RESET} 💾 Decode & Restore Archive Files from Tape Audio")
            print(f"  {CYAN}[a]{RESET} 🎛️ Audio Device Selection & Live Cable Signal Meter")
            print(f"  {CYAN}[8]{RESET} 📜 View Recent Activity Logs")
            print(f"  {CYAN}[9]{RESET} 🧪 Run Loopback Self-Test & Calibration Tips")
            print(f"  {CYAN}[l]{RESET} 🕹️ Legacy / Games Submenu (Optional Retro Emulation)")
            print(f"  {CYAN}[g]{RESET} 🖥️ Launch Lightweight GUI Interface")
            print(f"  {CYAN}[q]{RESET} 🚪 Quit")
            print("-" * 72)

            choice = self._prompt(f"{BOLD}Select an option [1-9, a, v, l, g, or q]: {RESET}", "q").lower()

            if choice in ("q", "quit", "0", "exit"):
                print(f"\n{GREEN}Goodbye! Happy tape recording! 📼{RESET}\n")
                break
            elif choice == "1":
                self.action_text_storage()
            elif choice == "2":
                self.action_mystery_sandbox()
            elif choice == "3":
                self.action_music_translator()
            elif choice == "4":
                self.action_encode()
            elif choice == "v":
                self.action_video_crusher()
            elif choice in ("l", "r"):
                self.action_retro_games()
            elif choice == "5":
                self.action_play()
            elif choice == "6":
                self.action_record()
            elif choice == "7":
                self.action_decode()
            elif choice == "a":
                self.action_audio_devices()
            elif choice == "8":
                self.action_logs()
            elif choice == "9":
                self.action_test()
                self.action_tips()
            elif choice == "g":
                from Reely_Core.ui.gui import launch_gui
                launch_gui(self)

            try:
                input(f"\n{DIM}Press Enter to return to main menu...{RESET}")
            except (KeyboardInterrupt, EOFError):
                print(f"\n{GREEN}Goodbye! Happy tape recording! 📼{RESET}\n")
                break

    def action_text_storage(self) -> None:
        """
        Core Priority 1: Two-way offline text & data block-parsing storage pipeline.
        Allows encoding raw text (typed or from `.txt`/`.md` files in `cassette_data/text/`)
        into FSK audio blocks (`.wav`) and demodulating `.wav` files back into plain text
        displayed safely in the console.
        """
        print(f"\n{BOLD}{CYAN}=== OFFLINE TEXT & DATA STORAGE (FSK BLOCK-PARSING PIPELINE) ==={RESET}")
        print(f"Dedicated Folder: {BOLD}{self.cassette_text_dir}{RESET}")
        print("\nSelect Operation:")
        print("  [1] Encode Raw Text Input -> Modulated FSK Audio Blocks (.wav)")
        print("  [2] Encode .txt / .md File from cassette_data/text/ -> Modulated FSK Audio (.wav)")
        print("  [3] Decode Modulated .wav -> Plain Text in Console & cassette_data/text/")
        print("  [b] Back to Main Menu")

        sub = self._prompt(f"\n{BOLD}Select [1-3 or b]: {RESET}", "b").lower()
        if sub in ("b", "back", "q", ""):
            return

        if sub in ("1", "2"):
            raw_text = ""
            doc_name = "offline_note.txt"
            if sub == "1":
                doc_name = self._prompt("Document title [default: offline_note.txt]: ", "offline_note.txt") or "offline_note.txt"
                if not doc_name.lower().endswith((".txt", ".md")):
                    doc_name += ".txt"
                print(f"\n{YELLOW}Enter or paste your text below. Type a single line with 'EOF' (or empty line twice) when finished:{RESET}")
                lines: List[str] = []
                empty_streak = 0
                while True:
                    try:
                        line = input()
                    except (EOFError, KeyboardInterrupt):
                        break
                    if line.strip() == "EOF":
                        break
                    if line == "":
                        empty_streak += 1
                        if empty_streak >= 2 and lines:
                            break
                    else:
                        empty_streak = 0
                    lines.append(line)
                raw_text = "\n".join(lines).strip()
                if not raw_text:
                    print(f"{RED}No text entered.{RESET}")
                    return
                # Save a local copy in cassette_data/text/
                src_save = os.path.join(self.cassette_text_dir, os.path.basename(doc_name))
                with open(src_save, "w", encoding="utf-8") as f:
                    f.write(raw_text)
            else:
                text_files = (
                    self.list_files_in(self.cassette_text_dir, extensions=(".txt", ".md", ".json", ".csv", ".log"))
                    + self.list_files_in(self.to_convert_dir, extensions=(".txt", ".md", ".json", ".csv", ".log"))
                )
                # Deduplicate by realpath
                seen_r = set()
                unique_tf: List[str] = []
                for tf in text_files:
                    rp = os.path.realpath(tf)
                    if rp not in seen_r:
                        seen_r.add(rp)
                        unique_tf.append(tf)
                if not unique_tf:
                    print(f"{YELLOW}No .txt or .md files found in cassette_data/text/ or to_convert/.{RESET}")
                    return
                print("\nAvailable Text / Markdown Documents:")
                for idx, tf in enumerate(unique_tf, 1):
                    loc = os.path.basename(os.path.dirname(tf))
                    print(f"  [{idx}] {BOLD}{os.path.basename(tf)}{RESET} ({os.path.getsize(tf):,} bytes) [{loc}/]")
                sel = self._prompt(f"Select document [1-{len(unique_tf)}]: ", "1")
                if not sel.isdigit() or not (1 <= int(sel) <= len(unique_tf)):
                    return
                chosen_tf = unique_tf[int(sel) - 1]
                doc_name = os.path.basename(chosen_tf)
                with open(chosen_tf, "r", encoding="utf-8", errors="replace") as f:
                    raw_text = f.read()

            profile_key = self.select_profile()
            blk_in = self._prompt("Block size in bytes per FSK frame [default: 256]: ", "256")
            block_size = int(blk_in) if blk_in.isdigit() else 256
            voice_on = self._prompt("Include spoken voice header cue? [y/N]: ", "n").lower() == "y"

            wav_bytes, meta = BlockTextCodec.encode_text_to_wav(
                text=raw_text,
                doc_name=doc_name,
                profile_name=profile_key,
                block_size=block_size,
                voice_on=voice_on,
            )
            stem = os.path.splitext(os.path.basename(doc_name))[0]
            out_wav_name = f"tape_text_{stem}.wav"
            out_wav_path = os.path.join(self.export_dir, out_wav_name)
            with open(out_wav_path, "wb") as f:
                f.write(wav_bytes)
            # Also mirror the modulated WAV into cassette_data/text/ for self-contained archival
            mirror_wav_path = os.path.join(self.cassette_text_dir, out_wav_name)
            with open(mirror_wav_path, "wb") as f:
                f.write(wav_bytes)

            print(f"\n{GREEN}{BOLD}✔ TEXT ENCODED INTO MODULATED FSK AUDIO BLOCKS!{RESET}")
            print(f"  Document      : {meta['doc_name']} ({meta['total_bytes']:,} UTF-8 bytes)")
            print(f"  FSK Blocks    : {meta['block_count']} block(s) @ {meta['block_size']} B/block ({meta['baud']} Baud)")
            print(f"  SHA-256 Hash  : {meta['sha256']}")
            print(f"  Audio Duration: {meta['duration_sec']:.1f}s")
            print(f"  Export WAV    : {out_wav_path}")
            print(f"  Archive Copy  : {mirror_wav_path}")

            self.logger.log("TEXT_BLOCK_ENCODE", "SUCCESS", {
                "Document": meta["doc_name"],
                "Text Bytes": meta["total_bytes"],
                "FSK Blocks": meta["block_count"],
                "Output WAV": out_wav_name,
                "SHA-256": meta["sha256"][:16] + "...",
            })

        elif sub == "3":
            wavs = (
                self.list_files_in(self.cassette_text_dir, extensions=(".wav",))
                + self.list_files_in(self.received_dir, extensions=(".wav",))
                + self.list_files_in(self.export_dir, extensions=(".wav",))
            )
            seen_w = set()
            unique_w: List[str] = []
            for w in wavs:
                rp = os.path.realpath(w)
                if rp not in seen_w:
                    seen_w.add(rp)
                    unique_w.append(w)
            if not unique_w:
                print(f"{YELLOW}No .wav files found in cassette_data/text/, received_audio/, or export/.{RESET}")
                return
            print("\nAvailable Modulated Cassette WAV Files:")
            for idx, w in enumerate(unique_w, 1):
                loc = os.path.basename(os.path.dirname(w))
                print(f"  [{idx}] {BOLD}{os.path.basename(w)}{RESET} ({os.path.getsize(w):,} bytes) [{loc}/]")
            sel = self._prompt(f"Select WAV to demodulate to plain text [1-{len(unique_w)}]: ", "1")
            if not sel.isdigit() or not (1 <= int(sel) <= len(unique_w)):
                return
            chosen_wav = unique_w[int(sel) - 1]
            profile_key = self.select_profile()
            with open(chosen_wav, "rb") as f:
                wav_bytes = f.read()
            try:
                decoded_text, meta = BlockTextCodec.decode_wav_to_text(wav_bytes, profile_name=profile_key)
            except Exception as e:
                print(f"{RED}Failed to decode text blocks from WAV: {e}{RESET}")
                return

            saved_txt = os.path.join(self.cassette_text_dir, f"decoded_{os.path.basename(meta['doc_name'])}")
            if not saved_txt.lower().endswith((".txt", ".md")):
                saved_txt += ".txt"
            with open(saved_txt, "w", encoding="utf-8") as f:
                f.write(decoded_text)

            print(f"\n{GREEN}{BOLD}✔ DEMODULATED FSK BLOCKS -> PLAIN TEXT ({meta['blocks_recovered']} block(s), SHA-256 Verified: {meta['verified']}){RESET}")
            print(f"Saved copy to: {BOLD}{saved_txt}{RESET}")
            print("=" * 72)
            print(decoded_text)
            print("=" * 72)
            self.logger.log("TEXT_BLOCK_DECODE", "SUCCESS", {
                "Source WAV": os.path.basename(chosen_wav),
                "Document": meta["doc_name"],
                "Blocks Recovered": meta["blocks_recovered"],
                "Characters": len(decoded_text),
            })

    def action_mystery_sandbox(self) -> None:
        """
        Core Priority 2: The 'Mystery Cassette' Inspection Sandbox.
        Safely demodulates and parses headers of an unknown `.wav` file in memory
        without auto-booting or writing files to disk, displays the payload classification
        (`Type: Raw Text`, `Type: SID Audio`, `Type: C64 Game Executable`, or
        `Type: Media / Binary Data`), and requires explicit manual confirmation
        before executing any payload action.
        """
        print(f"\n{BOLD}{CYAN}=== THE 'MYSTERY CASSETTE' INSPECTION SANDBOX ==={RESET}")
        print("Safe in-memory FSK header parser. Auto-boot and auto-execution are strictly disabled.")

        wavs = (
            self.list_files_in(self.received_dir, extensions=(".wav",))
            + self.list_files_in(self.export_dir, extensions=(".wav",))
            + self.list_files_in(self.cassette_text_dir, extensions=(".wav",))
        )
        seen_w = set()
        unique_w: List[str] = []
        for w in wavs:
            rp = os.path.realpath(w)
            if rp not in seen_w:
                seen_w.add(rp)
                unique_w.append(w)

        if not unique_w:
            print(f"\n{YELLOW}No cassette .wav files found in received_audio/, export/, or cassette_data/text/.{RESET}")
            return

        print("\nSelect an unknown/candidate Cassette WAV to inspect in the Sandbox:")
        for idx, w in enumerate(unique_w, 1):
            loc = os.path.basename(os.path.dirname(w))
            print(f"  [{idx}] {BOLD}{os.path.basename(w)}{RESET} ({os.path.getsize(w):,} bytes) [{loc}/]")

        sel = self._prompt(f"\nSelect WAV file [1-{len(unique_w)} or Enter to cancel]: ")
        if not sel.isdigit() or not (1 <= int(sel) <= len(unique_w)):
            return

        chosen_wav = unique_w[int(sel) - 1]
        inspection = MysteryCassetteSandbox.inspect_wav(chosen_wav, profile_key="standard")
        print("\n" + inspection["report"])

        actions = inspection.get("available_actions", [])
        if not actions:
            return

        print(f"\n{BOLD}{YELLOW}Manual Confirmation Required — Choose an Action:{RESET}")
        for idx, (act_key, act_label) in enumerate(actions, 1):
            print(f"  [{idx}] {act_label} ({act_key})")
        print("  [c] Cancel / Keep Quarantined in Sandbox (Do Nothing)")

        act_sel = self._prompt(f"\nConfirm action [1-{len(actions)} or c]: ", "c").lower()
        if not act_sel.isdigit() or not (1 <= int(act_sel) <= len(actions)):
            print(f"{YELLOW}Sandbox exited without executing or writing any payload.{RESET}")
            return

        chosen_action_key, chosen_action_label = actions[int(act_sel) - 1]
        from Reely_Core.ui.gui import SettingsManager
        ok, output_text, logs = MysteryCassetteSandbox.execute_confirmed_action(
            inspection=inspection,
            action_key=chosen_action_key,
            app_dirs=self.get_app_dirs(),
            settings=SettingsManager.load(),
            play_audio=True,
        )
        print("\n" + "\n".join(logs))
        self.logger.log("SANDBOX_CONFIRMED_ACTION", "SUCCESS" if ok else "FAILED", {
            "Cassette WAV": os.path.basename(chosen_wav),
            "Detected Type": inspection.get("primary_type", "Unknown"),
            "Confirmed Action": chosen_action_key,
        })

    def action_music_translator(self) -> None:
        """
        Core Priority 3: Modern Audio -> MIDI -> Retro 3-Voice C64 SID Music Translator.
        Two-step conversion pipeline:
          Step 1: Transcribe modern audio (or load existing .mid) into discrete polyphonic MIDI notes.
          Step 2: Translate clean MIDI notes into 3-voice MOS 6581 SID instructions with selectable
                  Hardware Stress Mode ([Safe], [Stressful], [Damaging]).
        """
        print(f"\n{BOLD}{CYAN}=== MODERN AUDIO -> MIDI -> 3-VOICE C64 SID MUSIC TRANSLATOR ==={RESET}")
        print(f"Output Folder: {BOLD}{self.cassette_music_dir}{RESET}")

        candidates = ModernToRetroMusicTranslator.discover_modern_audio_files(
            self.root_dir, self.to_convert_dir, self.export_dir
        )
        sid_files = self.list_files_in(self.cassette_music_dir, extensions=(".sid",))

        print("\nSelect Operation:")
        print("  [1] Two-Step Pipeline: Audio / MIDI -> MIDI (.mid) -> Playable 3-Voice .sid")
        print("  [2] Play an Existing .sid File Internally via Built-in MOS 6581 SID Synthesizer")
        print("  [3] Encode a .sid Music File onto Cassette Tape Audio (.wav)")
        print("  [4] Stop Any Active Background Audio Playback")
        print("  [5] Step 1 Only: Extract Audio -> Polyphonic MIDI (.mid)")
        print("  [b] Back to Main Menu")

        sub = self._prompt(f"\n{BOLD}Select [1-5 or b]: {RESET}", "b").lower()
        if sub in ("b", "back", "q", ""):
            return

        if sub in ("1", "5"):
            if candidates:
                print("\nDiscovered Audio / MIDI / Media Files:")
                for idx, cf in enumerate(candidates, 1):
                    loc = os.path.basename(os.path.dirname(cf))
                    print(f"  [{idx}] {BOLD}{os.path.basename(cf)}{RESET} ({os.path.getsize(cf):,} bytes) [{loc}/]")
            custom_or_idx = self._prompt(
                f"\nSelect file number [1-{len(candidates)}] or enter a file path: "
            )
            if not custom_or_idx:
                return
            if custom_or_idx.isdigit() and 1 <= int(custom_or_idx) <= len(candidates):
                src_audio = candidates[int(custom_or_idx) - 1]
            else:
                src_audio = os.path.expanduser(custom_or_idx)
            if not os.path.isfile(src_audio):
                print(f"{RED}File not found: {src_audio}{RESET}")
                return

            stem = os.path.splitext(os.path.basename(src_audio))[0]
            dur_in = self._prompt("Maximum conversion length in seconds [default: 120]: ", "120")
            try:
                max_conv_dur = max(10.0, min(600.0, float(dur_in)))
            except Exception:
                max_conv_dur = 120.0

            if sub == "5":
                out_mid_path = os.path.join(self.cassette_music_dir, f"{stem}.mid")
                print(f"\n{YELLOW}Running Step 1 (Audio -> Polyphonic MIDI Transcription)...{RESET}")
                ok, info, logs = ModernToRetroMusicTranslator.extract_audio_to_midi(
                    input_audio_path=src_audio,
                    output_midi_path=out_mid_path,
                    max_duration_sec=max_conv_dur,
                )
                for line in logs:
                    print(line)
                if ok:
                    print(f"{GREEN}✔ Extracted MIDI saved to: {out_mid_path} ({info.get('midi_notes', 0)} notes){RESET}")
                return

            title_in = self._prompt(f"SID Track Title [default: {stem[:31]}]: ", stem[:31]) or stem[:31]
            safe_desc = HardwareStressMode.PROFILES.get("safe", {}).get("description", "Standard authentic SID output")
            stress_desc = HardwareStressMode.PROFILES.get("stressful", {}).get("description", "High voice multiplexing")
            dmg_desc = HardwareStressMode.PROFILES.get("damaging", {}).get("description", "Maximum register churn")
            print("\nSelect Hardware Stress Mode:")
            print(f"  [1] {GREEN}[Safe]{RESET}      - {safe_desc}")
            print(f"  [2] {YELLOW}[Stressful]{RESET} - {stress_desc}")
            print(f"  [3] {RED}[Damaging]{RESET}  - {dmg_desc}")
            sm_in = self._prompt("Stress Mode [1=Safe, 2=Stressful, 3=Damaging, default: 1]: ", "1").strip()
            stress_mode = {"1": "safe", "2": "stressful", "3": "damaging"}.get(sm_in, HardwareStressMode.normalize(sm_in))

            suffix = f"_{stress_mode}" if stress_mode != "safe" else ""
            out_sid_path = os.path.join(self.cassette_music_dir, f"{stem}_3voice_c64{suffix}.sid")

            play_dur_in = self._prompt(f"Preview playback duration in seconds [default: {max_conv_dur:.0f}]: ", str(int(max_conv_dur)))
            try:
                play_dur = max(5.0, min(600.0, float(play_dur_in)))
            except Exception:
                play_dur = max_conv_dur

            print(
                f"\n{YELLOW}Running Two-Step Pipeline (Audio -> MIDI -> 3-Voice C64 SID) "
                f"in {HardwareStressMode.get_profile(stress_mode)['label']} mode...{RESET}"
            )
            ok, info, logs = ModernToRetroMusicTranslator.translate_audio_to_sid(
                input_audio_path=src_audio,
                output_sid_path=out_sid_path,
                title=title_in,
                max_duration_sec=max_conv_dur,
                synthesize_preview_wav=True,
                preview_duration_sec=play_dur,
                stress_mode=stress_mode,
            )
            for line in logs:
                print(line)
            if ok:
                play_ans = self._prompt(f"\n{BOLD}Play translated .sid internally now? [Y/n]: {RESET}", "y").lower()
                if play_ans != "n" and info.get("preview_wav"):
                    player = RetroGameManager._play_wav_nonblocking_or_short(info["preview_wav"], duration_sec=play_dur)
                    if player:
                        print(f"{GREEN}✔ Playing '{os.path.basename(out_sid_path)}' ({play_dur:.0f}s) via {player}!{RESET}")
                    else:
                        print(f"{GREEN}✔ Synthesized preview ready at: {info['preview_wav']}{RESET}")
                self.logger.log("MUSIC_TO_SID_TRANSLATE", "SUCCESS", {
                    "Source Audio": os.path.basename(src_audio),
                    "Intermediate MIDI": os.path.basename(info.get("midi_path", "")),
                    "MIDI Notes": info.get("midi_notes", 0),
                    "Stress Mode": info.get("stress_label", "[Safe]"),
                    "Output SID": os.path.basename(out_sid_path),
                    "PAL Frames": info.get("pal_frames", 0),
                    "Duration": f"{info.get('duration_sec', 0.0):.1f}s",
                })
        elif sub == "2":
            if not sid_files:
                print(f"{YELLOW}No .sid files found in cassette_data/music_conversions/.{RESET}")
                return
            print("\nAvailable .sid Files in cassette_data/music_conversions/:")
            for idx, sf in enumerate(sid_files, 1):
                print(f"  [{idx}] {BOLD}{os.path.basename(sf)}{RESET} ({os.path.getsize(sf):,} bytes)")
            sel = self._prompt(f"Select .sid to synthesize & play [1-{len(sid_files)}]: ", "1")
            if not sel.isdigit() or not (1 <= int(sel) <= len(sid_files)):
                return
            chosen_sid = sid_files[int(sel) - 1]
            stem = os.path.splitext(os.path.basename(chosen_sid))[0]
            preview_wav = os.path.join(self.cassette_music_dir, f"{stem}_sid6581_play.wav")

            play_dur_in = self._prompt("Playback duration in seconds [default: 60]: ", "60")
            try:
                play_dur = max(5.0, min(600.0, float(play_dur_in)))
            except Exception:
                play_dur = 60.0

            sm_in = self._prompt("Hardware Stress Mode [1=Safe, 2=Stressful, 3=Damaging, default: 1]: ", "1").strip()
            stress_mode = {"1": "safe", "2": "stressful", "3": "damaging"}.get(sm_in, HardwareStressMode.normalize(sm_in))

            ok, telemetry = RetroGameManager.synthesize_c64_sid_audio(
                file_path=chosen_sid,
                output_wav_path=preview_wav,
                duration_sec=play_dur,
                sample_rate=48000,
                stress_mode=stress_mode,
            )
            for line in telemetry:
                print(line)
            if ok:
                player = RetroGameManager._play_wav_nonblocking_or_short(preview_wav, duration_sec=play_dur)
                if player:
                    print(f"{GREEN}✔ Internal SID playback started ({play_dur:.0f}s) via '{player}'!{RESET}")
        elif sub == "3":
            if not sid_files:
                print(f"{YELLOW}No .sid files found in cassette_data/music_conversions/.{RESET}")
                return
            for idx, sf in enumerate(sid_files, 1):
                print(f"  [{idx}] {BOLD}{os.path.basename(sf)}{RESET} ({os.path.getsize(sf):,} bytes)")
            sel = self._prompt(f"Select .sid to encode to cassette WAV [1-{len(sid_files)}]: ", "1")
            if not sel.isdigit() or not (1 <= int(sel) <= len(sid_files)):
                return
            chosen_sid = sid_files[int(sel) - 1]
            profile_key = self.select_profile()
            modem = TapeModem(profile_name=profile_key)
            arc_bytes, _ = TapeArchive.pack([chosen_sid], compress=True)
            out_wav = os.path.join(self.export_dir, f"tape_sid_{os.path.splitext(os.path.basename(chosen_sid))[0]}.wav")
            wav_bytes = modem.encode_to_wav(arc_bytes, voice_intro=None)
            with open(out_wav, "wb") as f:
                f.write(wav_bytes)
            print(f"{GREEN}✔ Encoded SID to cassette WAV: {out_wav}{RESET}")
        elif sub == "4":
            stopped = RetroGameManager.stop_playback()
            print(f"{GREEN}✔ Active audio playback stopped.{RESET}" if stopped else f"{YELLOW}No active playback process running.{RESET}")

    def action_encode(self) -> None:
        """
        Interactive workflow to convert single or multiple files from `to_convert/`
        into cassette `.wav` audio in `export/`, enforcing 20–25m / 25–30m duration
        guardrails and automatic video downscaling when needed.
        """
        print(f"\n{BOLD}{CYAN}=== CONVERT FILES TO CASSETTE AUDIO ==={RESET}")
        available = self.list_files_in(self.to_convert_dir)

        if not available:
            print(f"\n{YELLOW}📂 The '{os.path.basename(self.to_convert_dir)}' folder is currently empty!{RESET}")
            print("Please drop the files you want to record onto cassette into:")
            print(f"  👉 {BOLD}{self.to_convert_dir}{RESET}")
            print("\nOnce you've placed files there, press Enter to refresh, or type 'c' to cancel.")
            ans = self._prompt("Refresh now? [Y/c]: ", "c").lower()
            if ans == "c":
                return
            available = self.list_files_in(self.to_convert_dir)
            if not available:
                print(f"{RED}Still no files found. Please add files to 'Convert/' and try again.{RESET}")
                return

        print(f"\n{BOLD}Available files in '{os.path.basename(self.to_convert_dir)}/':{RESET}")
        for idx, f in enumerate(available, 1):
            sz = os.path.getsize(f)
            cat_badge, _ = ImageAndFormatManager.classify_file(f)
            print(f"  [{idx}] {CYAN}[{cat_badge:<7}]{RESET} {BOLD}{os.path.basename(f)}{RESET} ({sz:,} bytes)")
        print(f"  {BOLD}[A]{RESET} Select ALL files ({len(available)} files) -> Bulk Tape Export")

        sel = self._prompt("\nSelect file(s) [e.g. 1, or 1,2, or A for all]: ")
        if not sel:
            return

        selected_files: List[str] = []
        if sel.lower() == "a":
            selected_files = list(available)
        else:
            for part in sel.replace(",", " ").split():
                if part.isdigit():
                    num = int(part)
                    if 1 <= num <= len(available):
                        f_path = available[num - 1]
                        if f_path not in selected_files:
                            selected_files.append(f_path)

        if not selected_files:
            print(f"{RED}No valid files selected.{RESET}")
            return

        profile_key = self.select_profile()
        profile = PROFILES.get(profile_key, PROFILES.get("standard", {"baud": 1200, "name": "Standard"}))
        baud = profile["baud"]

        # Automatically invoke VideoCrusher for videos or ImageAndFormatManager for images
        processed_files: List[str] = []
        for f in selected_files:
            if VideoCrusher.is_video_file(f):
                processed = VideoCrusher.process_video_workflow(
                    video_path=f,
                    output_dir=self.to_convert_dir,
                    baud=baud,
                    interactive=True
                )
                if processed:
                    processed_files.append(processed)
                else:
                    print(f"{YELLOW}Skipped '{os.path.basename(f)}' (not downscaled).{RESET}")
            elif ImageAndFormatManager.is_image_file(f):
                processed = ImageAndFormatManager.process_image_workflow(
                    image_path=f,
                    output_dir=self.to_convert_dir,
                    baud=baud,
                    interactive=True,
                )
                if processed:
                    processed_files.append(processed)
            else:
                processed_files.append(f)

        selected_files = processed_files
        if not selected_files:
            print(f"{RED}No files remain to encode.{RESET}")
            return

        # Estimate track durations
        print(f"\n{YELLOW}Analyzing files and estimating tape duration...{RESET}")
        track_estimates: List[Dict[str, Any]] = []
        total_seconds = 0.0

        for f in selected_files:
            dur, r_sz, c_sz = self.estimate_track_seconds(f, baud=baud)
            track_estimates.append({
                "path": f,
                "name": os.path.basename(f),
                "duration": dur,
                "raw_size": r_sz,
                "comp_size": c_sz
            })
            total_seconds += dur

        # DURATION LIMIT CHECKS & GUARDRAILS
        # Safe Target : 20-25 mins (1200-1500s)
        # Bypass Limit: 25-30 mins (1500-1800s)
        # Hard Breach : >30 mins (>1800s)
        SAFE_LIMIT_SEC = 25 * 60    # 1500s
        BYPASS_LIMIT_SEC = 30 * 60  # 1800s

        total_mins = total_seconds / 60.0
        print("\n" + "=" * 60)
        print(f"Track Breakdown ({len(selected_files)} file(s)):")
        for item in track_estimates:
            print(
                f"  • {item['name']:<24} {int(item['duration']//60):02d}m {int(item['duration']%60):02d}s "
                f"(Size: {item['raw_size']:,} B -> {item['comp_size']:,} B)"
            )
        print(f"TOTAL ESTIMATED TAPE AUDIO: {BOLD}{int(total_mins)}m {int(total_seconds%60):02d}s{RESET}")
        print("=" * 60)

        if total_seconds > BYPASS_LIMIT_SEC:
            print(f"\n{RED}{BOLD}⚠️ TAPE DURATION BREACH (EXCEEDS 30 MINUTES)!{RESET}")
            print(f"Total duration is {total_mins:.1f} minutes, which exceeds the standard 30-minute tape side limit.")
            prune_ans = self._prompt(
                f"{YELLOW}Would you like to automatically remove the smallest file(s) until under the 25-minute limit? [Y/n]: {RESET}",
                "y"
            ).lower()

            if prune_ans == "n":
                print(f"{RED}Bulk export cancelled to prevent tape overflow.{RESET}")
                return

            sorted_by_size = sorted(track_estimates, key=lambda x: x["raw_size"])
            removed = []
            while total_seconds > SAFE_LIMIT_SEC and sorted_by_size:
                smallest = sorted_by_size.pop(0)
                selected_files.remove(smallest["path"])
                total_seconds -= smallest["duration"]
                removed.append(smallest)

            print(f"\n{GREEN}Pruned {len(removed)} file(s) to fit within tape limit:{RESET}")
            for r in removed:
                print(f"  - Removed: {r['name']} ({r['raw_size']:,} bytes)")
            total_mins = total_seconds / 60.0
            print(f"New duration: {int(total_mins)}m {int(total_seconds%60):02d}s ({len(selected_files)} file(s) remaining)")

            if not selected_files:
                print(f"{RED}No files remain.{RESET}")
                return

        elif total_seconds > SAFE_LIMIT_SEC:
            print(f"\n{YELLOW}{BOLD}⚠️ CAUTION: Extended Tape Length ({total_mins:.1f} minutes){RESET}")
            print("This is over the standard 20-25 min target, but within the 25-30 minute bypass limit.")
            bypass_ans = self._prompt(f"{BOLD}Use 25-30 minute bypass to proceed? [Y/n]: {RESET}", "y").lower()
            if bypass_ans == "n":
                print(f"{YELLOW}Operation cancelled by user.{RESET}")
                return

        voice_on = self._prompt(
            f"\n{BOLD}Include spoken voice announcement before each track? [Y/n]: {RESET}", "y"
        ).lower() != "n"

        if len(selected_files) == 1:
            base = os.path.splitext(os.path.basename(selected_files[0]))[0]
            default_out = f"tape_{base}.wav"
        else:
            default_out = f"tape_bulk_album_{int(time.time())}.wav"

        out_name = self._prompt(
            f"{BOLD}Output filename in export/ [default: {default_out}]: {RESET}"
        ) or default_out
        if not out_name.endswith(".wav"):
            out_name += ".wav"
        out_path = os.path.join(self.export_dir, out_name)

        print(f"\n{YELLOW}Modulating audio waveforms ({baud} baud Kansas City Standard)...{RESET}")
        modem = TapeModem(profile_name=profile_key)
        tracks_data: List[Dict[str, Any]] = []

        for idx, f_path in enumerate(selected_files, 1):
            fname = os.path.basename(f_path)
            fsize = os.path.getsize(f_path)
            print(f"  Encoding Track {idx}/{len(selected_files)}: {fname}...")
            archive_bytes, summary = TapeArchive.pack([f_path], compress=True)

            voice_cue = None
            if voice_on:
                size_kb = max(1, round(fsize / 1024))
                if len(selected_files) > 1:
                    voice_cue = (
                        f"Track {idx} of {len(selected_files)}. File: {fname}. "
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
                "summary": summary
            })

        wav_bytes = modem.encode_bulk_album(tracks_data)
        with open(out_path, "wb") as f:
            f.write(wav_bytes)

        actual_dur_s = max(0.0, (len(wav_bytes) - 44) / (48000 * 2))
        print(f"\n{GREEN}{BOLD}🎉 CASSETTE AUDIO EXPORT READY!{RESET}")
        print(f"  Output File : {BOLD}{out_path}{RESET}")
        print(f"  Total Audio : {int(actual_dur_s // 60)}m {int(actual_dur_s % 60):02d}s")
        print(f"  File Size   : {len(wav_bytes):,} bytes ({len(wav_bytes)/(1024*1024):.1f} MB)")
        print(f"  Tracks      : {len(selected_files)} sequential track(s)")
        print(f"\n{CYAN}Use Option [2] in the menu to play this directly into your tape deck!{RESET}")

        self.logger.log("ENCODE", "SUCCESS", {
            "Tracks Packed": len(selected_files),
            "Files": ", ".join(os.path.basename(f) for f in selected_files),
            "Output WAV": os.path.basename(out_path),
            "Audio Duration": f"{int(actual_dur_s // 60)}m {int(actual_dur_s % 60):02d}s",
            "Baud Profile": profile_key,
            "Voice Intro": "Enabled" if voice_on else "Disabled"
        })

    def action_video_crusher(self) -> None:
        """
        Dedicated menu workflow for inspecting, downscaling/simplifying, previewing,
        and optionally modulating video or image files from `to_convert/`.
        """
        print(f"\n{BOLD}{CYAN}=== VIDEO CRUSHER & IMAGE FORMAT CONVERTER ==={RESET}")
        all_files = self.list_files_in(self.to_convert_dir)
        media_files = [
            f for f in all_files
            if VideoCrusher.is_video_file(f) or ImageAndFormatManager.is_image_file(f)
        ]

        if not media_files:
            print(f"\n{YELLOW}No video or image files found in '{os.path.basename(self.to_convert_dir)}/'.{RESET}")
            print("Please drop a video (.mp4, .mkv, .avi, .mov, .webm, .gif) or image (.png, .jpg, .bmp, .webp) into:")
            print(f"  👉 {BOLD}{self.to_convert_dir}{RESET}")
            return

        print("\nAvailable video and image files:")
        for idx, vf in enumerate(media_files, 1):
            sz = os.path.getsize(vf)
            cat_badge, _ = ImageAndFormatManager.classify_file(vf)
            print(f"  [{idx}] {CYAN}[{cat_badge:<5}]{RESET} {BOLD}{os.path.basename(vf)}{RESET} ({sz:,} bytes / {sz/(1024*1024):.2f} MB)")

        sel = self._prompt(f"\nSelect file to crush/convert [1-{len(media_files)} or Enter to cancel]: ")
        if not sel.isdigit() or not (1 <= int(sel) <= len(media_files)):
            return

        chosen_media = media_files[int(sel) - 1]
        profile_key = self.select_profile()
        baud = PROFILES.get(profile_key, PROFILES.get("standard", {"baud": 1200}))["baud"]

        if ImageAndFormatManager.is_image_file(chosen_media):
            crushed_path = ImageAndFormatManager.process_image_workflow(
                chosen_media,
                output_dir=self.to_convert_dir,
                baud=baud,
                interactive=True,
            )
        else:
            crushed_path = VideoCrusher.process_video_workflow(
                chosen_media,
                output_dir=self.to_convert_dir,
                baud=baud,
                interactive=True
            )

        if crushed_path and os.path.isfile(crushed_path):
            enc_ans = self._prompt(
                f"\n{BOLD}Would you like to encode this file to cassette audio now? [Y/n]: {RESET}", "y"
            ).lower()
            if enc_ans != "n":
                out_name = f"tape_{os.path.splitext(os.path.basename(crushed_path))[0]}.wav"
                out_path = os.path.join(self.export_dir, out_name)
                print(f"{YELLOW}Generating cassette audio WAV...{RESET}")
                modem = TapeModem(profile_name=profile_key)
                archive_bytes, summary = TapeArchive.pack([crushed_path], compress=True)
                voice_text = build_announcement(summary["files"], summary["uncompressed_bytes"])
                wav_bytes = modem.encode_to_wav(archive_bytes, voice_intro=voice_text)
                with open(out_path, "wb") as f:
                    f.write(wav_bytes)
                dur_s = max(0.0, (len(wav_bytes) - 44) / (48000 * 2))
                print(f"\n{GREEN}{BOLD}🎉 Cassette audio created: {out_path}{RESET}")
                print(f"  Audio Duration: {int(dur_s // 60)}m {int(dur_s % 60):02d}s")
                print(f"{CYAN}Use Option [2] to play this directly into your cassette deck!{RESET}")
                self.logger.log("VIDEO_CRUSH_AND_ENCODE", "SUCCESS", {
                    "Original Media": os.path.basename(chosen_media),
                    "Processed File": os.path.basename(crushed_path),
                    "Audio Output": os.path.basename(out_path),
                    "Tape Duration": f"{int(dur_s // 60)}m {int(dur_s % 60):02d}s",
                    "Increments Taken": VideoCrusher.last_increment_count,
                    "Increment Limiter": "Infinite (0)" if VideoCrusher.last_increment_limit == 0 else VideoCrusher.last_increment_limit,
                })

    def action_retro_games(self) -> None:
        """
        Secondary / Optional Legacy Games Submenu (`cassette_data/legacy_games/`):
        Allows inspecting, emulating, encoding to cassette audio, or inspecting &
        confirming before booting a retro game (`.prg`, `.tzx`, Z80/6502 binaries).
        Auto-boot on cassette `.wav` load is disabled; header inspection and manual
        confirmation are always required.
        """
        print(f"\n{BOLD}{CYAN}=== LEGACY / GAMES SUBMENU (OPTIONAL RETRO EMULATION) ==={RESET}")
        print(f"Dedicated Legacy Folder: {BOLD}{self.cassette_games_dir}{RESET}")
        retro_files = RetroGameManager.discover_retro_files(
            self.root_dir, self.to_convert_dir, self.converted_dir
        )

        print(f"\n{BOLD}Discovered Legacy / Retro Programs:{RESET}")
        if retro_files:
            for idx, rf in enumerate(retro_files, 1):
                info = RetroGameManager.recognize_file(rf)
                loc = os.path.basename(os.path.dirname(rf)) or "root"
                print(
                    f"  [{idx}] {BOLD}{os.path.basename(rf)}{RESET} ({info['size_bytes']} B) "
                    f"- {CYAN}{info['platform_name']}{RESET} [{info['entry_point']}] ({loc}/)"
                )
        else:
            print(f"  {YELLOW}(No legacy game files found in cassette_data/legacy_games/ or to_convert/){RESET}")

        print(f"\n{BOLD}Optional Legacy Actions:{RESET}")
        print("  [1] Inspect & Auto-Recognize Hardware Header of a Legacy File")
        print("  [2] Boot / Emulate Selected Legacy Binary (Explicit Manual Launch)")
        print("  [3] Encode Legacy Binary onto Cassette Tape Audio (.wav in export/)")
        print("  [4] Inspect Cassette WAV in Sandbox & Require Manual Confirmation Before Boot")
        print("  [b] Back to Main Menu")

        sub_choice = self._prompt(f"\n{BOLD}Select action [1-4, or b]: {RESET}", "b").lower()
        if sub_choice in ("b", "back", "q", ""):
            return

        if sub_choice in ("1", "2", "3"):
            if not retro_files:
                print(f"{RED}No legacy files available to select.{RESET}")
                return
            sel = self._prompt(f"Select legacy file [1-{len(retro_files)}] (default 1): ", "1")
            if not sel.isdigit() or not (1 <= int(sel) <= len(retro_files)):
                return
            chosen_retro = retro_files[int(sel) - 1]

            if sub_choice == "1":
                info = RetroGameManager.recognize_file(chosen_retro)
                print("\n" + RetroGameManager.format_recognition_report(info))
            elif sub_choice == "2":
                from Reely_Core.ui.gui import SettingsManager
                ok, info, _ = RetroGameManager.emulate_retro_file(
                    chosen_retro,
                    settings=SettingsManager.load(),
                    play_audio=True,
                    duration_sec=8.0,
                    export_dir=self.export_dir,
                )
                self.logger.log("RETRO_EMULATE", "SUCCESS" if ok else "BLOCKED", {
                    "File": os.path.basename(chosen_retro),
                    "Platform": info.get("platform_name", "Unknown"),
                    "Entry Point": info.get("entry_point", "N/A"),
                })
            elif sub_choice == "3":
                profile_key = self.select_profile()
                modem = TapeModem(profile_name=profile_key)
                arc_bytes, summary = TapeArchive.pack([chosen_retro], compress=True)
                fname = os.path.basename(chosen_retro)
                out_name = f"tape_retro_{os.path.splitext(fname)[0]}.wav"
                out_path = os.path.join(self.export_dir, out_name)
                voice_text = build_announcement(summary["files"], summary["uncompressed_bytes"])
                wav_bytes = modem.encode_to_wav(arc_bytes, voice_intro=voice_text)
                with open(out_path, "wb") as f:
                    f.write(wav_bytes)
                dur_s = max(0.0, (len(wav_bytes) - 44) / (48000 * 2))
                print(f"\n{GREEN}{BOLD}✔ Legacy binary modulated to cassette audio: {out_path} ({dur_s:.1f}s){RESET}")
                self.logger.log("RETRO_ENCODE", "SUCCESS", {
                    "Retro File": fname,
                    "Output WAV": out_name,
                    "Duration": f"{dur_s:.1f}s",
                })
        elif sub_choice == "4":
            self.action_mystery_sandbox()

    def action_audio_devices(self) -> None:
        """
        Interactive sub-menu for selecting PipeWire/PulseAudio Input and Output
        devices and running the live ASCII cable signal VU meter.
        """
        while True:
            active_in, active_out = DeviceManager.get_active_devices()
            sources, sinks = DeviceManager.get_devices()

            print(f"\n{BOLD}{CYAN}=== AUDIO DEVICE SELECTION & CABLE MONITOR ==={RESET}")
            print("Current Settings:")
            print(
                f"  🎙️ Active Input  (Record from tape) : "
                f"{BOLD}{active_in.get('desc', active_in['name'])}{RESET} [ID: {active_in.get('id', 'N/A')}]"
            )
            print(
                f"  🎧 Active Output (Play to tape deck): "
                f"{BOLD}{active_out.get('desc', active_out['name'])}{RESET} [ID: {active_out.get('id', 'N/A')}]"
            )
            print("-" * 65)
            print("  [1] Select Audio Input Device (Microphone / Line-In jack)")
            print("  [2] Select Audio Output Device (Headphone / Line-Out jack)")
            print("  [3] Live Signal VU Meter (Test physical cable connection)")
            print("  [b] Back to Main Menu")

            choice = self._prompt(f"\n{BOLD}Choice [1-3, or b]: {RESET}", "b").lower()

            if choice in ("b", "back", "q"):
                break
            elif choice == "1":
                print(f"\n{YELLOW}Available Audio Input Devices (Sources):{RESET}")
                for idx, s in enumerate(sources, 1):
                    current_marker = " (CURRENT)" if s["name"] == active_in["name"] else ""
                    print(f"  [{idx}] {BOLD}{s.get('desc', s['name'])}{RESET} [ID: {s['id']}]{current_marker}")
                sel = self._prompt(f"\nSelect input device [1-{len(sources)} or Enter to cancel]: ")
                if sel.isdigit() and 1 <= int(sel) <= len(sources):
                    chosen_in = sources[int(sel) - 1]
                    DeviceManager.save_config(chosen_in, active_out)
                    print(f"{GREEN}✔ Saved Input Device: {chosen_in.get('desc', chosen_in['name'])}{RESET}")
            elif choice == "2":
                print(f"\n{YELLOW}Available Audio Output Devices (Sinks):{RESET}")
                for idx, snk in enumerate(sinks, 1):
                    current_marker = " (CURRENT)" if snk["name"] == active_out["name"] else ""
                    print(f"  [{idx}] {BOLD}{snk.get('desc', snk['name'])}{RESET} [ID: {snk['id']}]{current_marker}")
                sel = self._prompt(f"\nSelect output device [1-{len(sinks)} or Enter to cancel]: ")
                if sel.isdigit() and 1 <= int(sel) <= len(sinks):
                    chosen_out = sinks[int(sel) - 1]
                    DeviceManager.save_config(active_in, chosen_out)
                    print(f"{GREEN}✔ Saved Output Device: {chosen_out.get('desc', chosen_out['name'])}{RESET}")
            elif choice == "3":
                AudioHardware.live_signal_meter(input_device=active_in, duration_sec=12.0)

    def action_play(self) -> None:
        """Plays a selected `.wav` file from `export/` out to the configured cassette deck sink."""
        print(f"\n{BOLD}{CYAN}=== PLAY AUDIO TO CASSETTE DECK ==={RESET}")
        wavs = self.list_files_in(self.export_dir, extensions=(".wav",))

        if not wavs:
            print(f"{YELLOW}No audio files found in 'export/'. Use Option [1] to create one first!{RESET}")
            return

        active_in, active_out = DeviceManager.get_active_devices()
        print(f"Audio Output Device: {BOLD}{active_out.get('desc', active_out['name'])}{RESET}")

        print(f"\nAvailable audio files in '{os.path.basename(self.export_dir)}/':")
        for idx, w in enumerate(wavs, 1):
            dur = max(0.0, (os.path.getsize(w) - 44) / (48000 * 2))
            print(f"  [{idx}] {BOLD}{os.path.basename(w)}{RESET} ({int(dur//60)}m {int(dur%60):02d}s)")

        sel = self._prompt(f"\nSelect audio to play [1-{len(wavs)}, or [c] to change device]: ")
        if sel.lower() == "c":
            self.action_audio_devices()
            return

        try:
            num = int(sel)
            if 1 <= num <= len(wavs):
                chosen = wavs[num - 1]
            else:
                return
        except ValueError:
            return

        cd_input = self._prompt("Countdown seconds before playback begins [default 5]: ")
        cd = int(cd_input) if cd_input.isdigit() else 5

        try:
            AudioHardware.play_to_tape(chosen, countdown_sec=cd, output_device=active_out)
            self.logger.log("PLAY", "SUCCESS", {
                "Played File": os.path.basename(chosen),
                "Output Device": active_out.get("desc", active_out["name"])
            })
        except AudioHWError as e:
            print(f"{RED}Playback error: {e}{RESET}")
            self.logger.log("PLAY", "FAILED", {"File": os.path.basename(chosen), "Error": str(e)})

    def action_record(self) -> None:
        """Records incoming cassette audio from the configured input source into `received_audio/`."""
        print(f"\n{BOLD}{CYAN}=== RECORD AUDIO FROM CASSETTE DECK ==={RESET}")
        active_in, _ = DeviceManager.get_active_devices()
        in_desc = active_in.get("desc", active_in["name"])
        print(f"Audio Input Device: {BOLD}{in_desc}{RESET}")
        print("  • Type [c] to change input device")
        print("  • Type [t] to test live cable signal (VU meter)")
        print("  • Or press Enter to proceed with recording")

        check = self._prompt("\nProceed with this device? [Enter/c/t]: ").lower()
        if check == "c":
            self.action_audio_devices()
            return
        elif check == "t":
            AudioHardware.live_signal_meter(input_device=active_in, duration_sec=8.0)
            cont = self._prompt("\nProceed with recording? [Y/n]: ", "y").lower()
            if cont == "n":
                return

        default_name = f"tape_rec_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.wav"
        name = self._prompt(f"\nOutput name in received_audio/ [default: {default_name}]: ") or default_name
        if not name.endswith(".wav"):
            name += ".wav"
        out_path = os.path.join(self.received_dir, name)

        dur_input = self._prompt("Duration in seconds (Leave blank for manual stop with Ctrl+C): ")
        dur = int(dur_input) if dur_input.isdigit() else None

        try:
            AudioHardware.record_from_tape(out_path, duration_sec=dur, input_device=active_in)
            print(f"{GREEN}Recording complete! File saved in '{os.path.basename(self.received_dir)}/'.{RESET}")
            self.logger.log("RECORD", "SUCCESS", {
                "Recorded File": os.path.basename(out_path),
                "Input Device": in_desc,
                "Duration": f"{dur}s" if dur else "Manual Stop"
            })
        except AudioHWError as e:
            print(f"{RED}Recording error: {e}{RESET}")
            self.logger.log("RECORD", "FAILED", {"Error": str(e)})

    def action_decode(self) -> None:
        """
        Scans a recorded audio file from `received_audio/` (or `export/`),
        demodulates all tracks, verifies CRC32 and SHA-256 checksums, and writes
        restored files into a timestamped subfolder inside `converted_files/`.
        """
        print(f"\n{BOLD}{CYAN}=== DECODE & RESTORE FILES FROM TAPE AUDIO ==={RESET}")
        audio_files = self.list_files_in(
            self.received_dir, extensions=(".wav", ".mp3", ".flac", ".ogg", ".m4a")
        )

        # Fallback to export/ if received_audio/ is currently empty
        if not audio_files:
            audio_files = self.list_files_in(
                self.export_dir, extensions=(".wav", ".mp3", ".flac", ".ogg", ".m4a")
            )

        if not audio_files:
            print(f"{YELLOW}No audio recordings found in 'Convert/Loop_folder/'!{RESET}")
            print("Please record from your tape deck (Option [3]) or place a recording in:")
            print(f"  👉 {self.received_dir}")
            return

        print("\nAvailable audio files to decode:")
        for idx, f in enumerate(audio_files, 1):
            folder = os.path.basename(os.path.dirname(f))
            print(f"  [{idx}] {BOLD}{os.path.basename(f)}{RESET} ({folder}/)")

        sel = self._prompt(f"\nSelect audio to decode [1-{len(audio_files)}]: ")
        try:
            num = int(sel)
            if 1 <= num <= len(audio_files):
                chosen = audio_files[num - 1]
            else:
                return
        except ValueError:
            return

        from Reely_Core.Data_Archival.vault_tags import is_cassette_audio_file, strip_vault_suffix
        wav_path = chosen
        if not is_cassette_audio_file(chosen):
            print(f"{YELLOW}Converting non-WAV audio using ffmpeg...{RESET}")
            try:
                wav_path = AudioHardware.convert_to_wav(chosen)
            except AudioHWError as e:
                print(f"{RED}Conversion error: {e}{RESET}")
                return

        profile_key = self.select_profile()

        # Create clearly differentiated destination folder in converted_files/
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        source_tag = strip_vault_suffix(chosen)
        dest_folder_name = f"restored_{timestamp}_{source_tag}"
        target_dir = os.path.join(self.converted_dir, dest_folder_name)
        os.makedirs(target_dir, exist_ok=True)

        print(f"\n{YELLOW}Scanning audio for cassette carrier tones & demodulating...{RESET}")
        start_time = time.time()
        modem = TapeModem(profile_name=profile_key)

        with open(wav_path, "rb") as f:
            wav_bytes = f.read()

        try:
            decoded_tracks = modem.decode_from_wav_bytes(wav_bytes)
        except ModemError as e:
            print(f"{RED}Demodulation failed: {e}{RESET}")
            self.logger.log("DECODE", "FAILED", {
                "Source Audio": os.path.basename(chosen),
                "Error": str(e)
            })
            return

        elapsed = time.time() - start_time
        print(f"{GREEN}✔ Found and demodulated {len(decoded_tracks)} track(s) in {elapsed:.1f}s!{RESET}")

        all_extracted: List[Dict[str, Any]] = []
        try:
            for arc_bytes in decoded_tracks:
                extracted = TapeArchive.unpack(arc_bytes, output_dir=target_dir)
                all_extracted.extend(extracted)
        except ArchiveError as e:
            print(f"{RED}Archive unpack / Checksum error: {e}{RESET}")
            self.logger.log("DECODE", "CORRUPTED", {
                "Source Audio": os.path.basename(chosen),
                "Error": str(e)
            })
            return

        print(f"\n{GREEN}{BOLD}🎉 100% BIT-EXACT RESTORATION COMPLETE!{RESET}")
        print("=" * 60)
        print(f"Target Folder: {BOLD}{target_dir}{RESET}")
        for item in all_extracted:
            print(f"  ✔ File: {BOLD}{item['filename']}{RESET}")
            print(f"    Size: {item['size']:,} bytes")
            print(f"    SHA-256: {item['sha256']}")
        print("=" * 60)

        self.logger.log("DECODE", "SUCCESS", {
            "Source Audio": os.path.basename(chosen),
            "Extracted Folder": dest_folder_name,
            "Files Restored": ", ".join(item["filename"] for item in all_extracted),
            "Total Files": len(all_extracted),
            "Integrity": "100% BIT-EXACT (SHA-256 Verified)"
        })

    def action_logs(self) -> None:
        """Displays recent activity entries from `logs/tape_activity.log`."""
        print(f"\n{BOLD}{CYAN}=== RECENT ACTIVITY LOGS ==={RESET}")
        print(f"Log location: {os.path.join(self.logs_dir, 'tape_activity.log')}\n")
        recent = self.logger.get_recent_entries(max_lines=35)
        print(recent)

    def action_test(self) -> None:
        """
        Executes an end-to-end loopback diagnostic self-test:
        packs `main.py` into a `TapeArchive`, modulates it to 48 kHz AFSK audio
        with spoken TTS intro, injects simulated analog tape hiss & attenuation,
        demodulates the noisy audio, and verifies bit-exact SHA-256 recovery.
        """
        print(f"\n{BOLD}{CYAN}=== INTEGRITY SELF-TEST & DIAGNOSTICS ==={RESET}")
        print("Testing multi-track modulation, voice synthesis, simulated tape hiss,")
        print("and bit-for-bit SHA-256 / CRC32 recovery...\n")

        arc1, _ = TapeArchive.pack([__file__], compress=True)
        modem = TapeModem("standard")

        print("Generating test cassette audio with noise...")
        wav_bytes = modem.encode_to_wav(arc1, pilot_sec=0.5, voice_intro="Self test in three, two, one.")

        # Inject simulated analog tape attenuation (70%) and white noise (+/- 600 LSB)
        bio = io.BytesIO(wav_bytes)
        with wave.open(bio, "rb") as wf:
            raw = wf.readframes(wf.getnframes())

        pcm_arr = array.array("h")
        pcm_arr.frombytes(raw)
        if sys.byteorder != "little":
            pcm_arr.byteswap()

        rng = random.Random(42)
        noisy_arr = array.array("h", (int(s * 0.7 + rng.randint(-600, 600)) for s in pcm_arr))
        if sys.byteorder != "little":
            noisy_arr.byteswap()

        bio_out = io.BytesIO()
        with wave.open(bio_out, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(noisy_arr.tobytes())

        decoded_tracks = modem.decode_from_wav_bytes(bio_out.getvalue())
        test_dir = os.path.join(tempfile.gettempdir(), f"cassette_test_verify_{os.getpid()}")
        try:
            res = TapeArchive.unpack(decoded_tracks[0], test_dir)
            print(f"\n{GREEN}{BOLD}✔ SELF-TEST PASSED 100%! DATA INTEGRITY GUARANTEED!{RESET}")
            for r in res:
                print(f"  ✔ Verified '{r['filename']}' ({r['size']:,} bytes, SHA-256: {r['sha256'][:16]}...)")
        finally:
            shutil.rmtree(test_dir, ignore_errors=True)

    def action_tips(self) -> None:
        """Displays physical cassette deck calibration and cabling guidelines."""
        print(f"\n{BOLD}{CYAN}=== CASSETTE RECORDING TIPS & BEST PRACTICES ==={RESET}")
        print(f"""
{YELLOW}1. Cabling:{RESET}
   • Connect PC 3.5mm Headphone Jack -> Tape Deck LINE IN (or MIC).
   • Connect Tape Deck LINE OUT / Headphone -> PC LINE IN / MIC.

{YELLOW}2. Volume Levels (Crucial!):{RESET}
   • PC Volume: Set to ~75% - 85% (avoids clipping).
   • Tape Deck VU Meters: Adjust record level so peaks hit 0 dB to +2 dB.

{YELLOW}3. Dolby Noise Reduction:{RESET}
   • ALWAYS TURN OFF Dolby B/C during recording AND playback.
   • Dolby filters alter high frequencies and will cause bit errors.

{YELLOW}4. Tape Bias:{RESET}
   • Type I (Normal Ferric) tapes work great.
   • Type II (Chrome / CrO2) provides even cleaner high-frequency response.
""")



def run_cli_main(
    argv: Optional[List[str]] = None,
    *,
    root_dir: Optional[str] = None,
    available_ram_mb: Optional[float] = None,
    min_gui_ram_mb: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Entry point supporting `--gui` (with pure-stdlib low-RAM pre-flight fallback),
    emergency `--cli` escape hatch, interactive CLI menu, and headless subcommands
    (`encode`, `decode`, `play`, `record`, `crush`, `test`).
    """
    root = os.path.abspath(root_dir or os.environ.get("REELY_ROOT_DIR") or PROJECT_ROOT)
    set_active_root_dir(root)
    registry = PacketRegistry(root, create_dirs=False)

    default_export = os.path.join(root, "Export")
    default_converted = os.path.join(root, "Formatted")
    default_to_convert = os.path.join(root, "Convert")

    parser = argparse.ArgumentParser(description="Reely — Analog Tape Data, NBSC+ Video & MOS 6581 SID Suite")
    parser.add_argument("--gui", action="store_true", help="Launch GUI via Boot Splash & diagnostics")
    parser.add_argument("--cli", action="store_true", help="Emergency CLI escape hatch: force interactive CLI menu even if CLI is disabled or Enforce GUI is set")
    parser.add_argument("--dry-run", action="store_true", help="Dry-run initialization test (used with --gui or --cli)")
    parser.add_argument(
        "--min-gui-ram-mb",
        type=float,
        default=None,
        help="Minimum free physical RAM (MiB) required before importing/launching GUI (default: 250 MB)",
    )
    parser.add_argument(
        "--preflight-issue",
        type=str,
        default=None,
        help="Preflight diagnostic report string; opens GUI directly into Diagnostic Mode",
    )
    parser.add_argument(
        "--simulate-boot-error",
        choices=["missing_ffmpeg", "permission_denied", "audio_io", "missing_dsp"],
        default=None,
        help="Simulate a startup diagnostic failure during GUI boot splash testing",
    )
    sub = parser.add_subparsers(dest="cmd")

    p_enc = sub.add_parser("encode", help="Encode file(s) to cassette WAV audio")
    p_enc.add_argument("files", nargs="+", help="Input file(s) to encode")
    p_enc.add_argument("-o", "--output", default=os.path.join(default_export, "tape_out.wav"), help="Output WAV path")
    p_enc.add_argument("-p", "--profile", choices=_PROFILE_CHOICES, default="standard", help="Baud profile")
    p_enc.add_argument("--no-voice", action="store_true", help="Disable spoken voice intro")

    p_dec = sub.add_parser("decode", help="Decode cassette audio file back to original file(s)")
    p_dec.add_argument("audio", help="Input WAV/audio file")
    p_dec.add_argument("-o", "--outdir", default=default_converted, help="Output directory")
    p_dec.add_argument("-p", "--profile", choices=_PROFILE_CHOICES, default="standard", help="Baud profile")

    p_play = sub.add_parser("play", help="Play WAV file to cassette deck")
    p_play.add_argument("wav", help="WAV file to play")
    p_play.add_argument("-c", "--countdown", type=int, default=5, help="Countdown seconds")

    p_rec = sub.add_parser("record", help="Record audio from cassette deck")
    p_rec.add_argument("output", help="Output WAV file path")
    p_rec.add_argument("-d", "--duration", type=int, default=None, help="Recording duration in seconds")

    p_crush = sub.add_parser("crush", help="Downscale video to fit cassette tape limits")
    p_crush.add_argument("video", help="Input video file")
    p_crush.add_argument("-o", "--outdir", default=default_to_convert, help="Output directory")
    p_crush.add_argument("-p", "--profile", choices=_PROFILE_CHOICES, default="standard", help="Baud profile")

    # Core Priority 1 Subcommand: Text & Data Storage (Block-Parsing)
    p_txt = sub.add_parser("text", help="Two-way offline text & data storage (FSK block-parsing)")
    p_txt.add_argument("-e", "--encode", default=None, help="Raw text string or path to .txt/.md file to encode")
    p_txt.add_argument("-d", "--decode", default=None, help="Modulated .wav file to demodulate back to plain text")
    p_txt.add_argument("-o", "--output", default=None, help="Output WAV path (for encode) or output text path (for decode)")
    p_txt.add_argument("-p", "--profile", choices=_PROFILE_CHOICES, default="standard", help="Baud profile")
    p_txt.add_argument("--block-size", type=int, default=256, help="Block size in bytes per FSK frame")
    p_txt.add_argument("--voice", action="store_true", help="Include spoken voice track intro")

    # Core Priority 2 Subcommand: Mystery Cassette Sandbox
    p_sand = sub.add_parser("sandbox", help="The Mystery Cassette Inspection Sandbox (safe header inspection)")
    p_sand.add_argument("wav", nargs="?", default=None, help="Cassette WAV file to inspect safely")
    p_sand.add_argument("-p", "--profile", choices=_PROFILE_CHOICES, default="standard", help="Baud profile")
    p_sand.add_argument(
        "--confirm",
        choices=["parse_text", "play_sid", "extract_files", "boot_legacy_game"],
        default=None,
        help="Explicitly confirmed action to execute",
    )

    # Core Priority 3 Subcommand: Modern Audio to Retro Music Translator
    p_mus = sub.add_parser("music", help="Two-step Modern Audio -> MIDI -> 3-voice C64 SID music translator")
    p_mus.add_argument("audio", nargs="?", default=None, help="Input modern audio file (.wav/.mp3/.flac/etc.), .mid file, or existing .sid file")
    p_mus.add_argument("-o", "--output", default=None, help="Output .sid (or .mid) file path")
    p_mus.add_argument("-t", "--title", default="", help="Track title for C64 SID file")
    p_mus.add_argument("-d", "--duration", type=float, default=60.0, help="Playback / preview duration in seconds (default: 60)")
    p_mus.add_argument("--max-duration", type=float, default=120.0, help="Maximum conversion length in seconds (default: 120)")
    p_mus.add_argument(
        "-s", "--stress",
        choices=["safe", "stressful", "damaging"],
        default="safe",
        help="Hardware stress mode: safe ([Safe]), stressful ([Stressful]), or damaging ([Damaging])",
    )
    p_mus.add_argument("--midi-only", action="store_true", help="Run Step 1 only (extract polyphonic .mid file without SID compilation)")
    p_mus.add_argument("--no-keep-midi", action="store_true", help="Do not save the intermediate .mid file to disk after SID generation")
    p_mus.add_argument("--play", action="store_true", help="Synthesize and play SID audio internally")
    p_mus.add_argument("--stop", action="store_true", help="Stop any active background audio playback process")

    # Freeform NBSC+ Video Encoding & Decoding Subcommand
    p_nbsc = sub.add_parser(
        "nbsc",
        help="Encode or decode NBSC+ analog cassette video with freeform [Resolution] [FPS] [Channels] & [Low–High Hz] bandwidth",
    )
    p_nbsc.add_argument("media", help="Input video/image file to encode, or NBSC+ .wav file when --decode is set")
    p_nbsc.add_argument("-o", "--output", default=None, help="Output .wav (encode) or .mp4 (decode) path")
    p_nbsc.add_argument("--decode", action="store_true", help="Decode an NBSC+ .wav back into a playable .mp4")
    p_nbsc.add_argument("--res", default=None, help="Freeform resolution WxH (e.g. 80x48, 80x60, 96x72, 120x64, 128x96)")
    p_nbsc.add_argument("--width", type=int, default=None, help="Freeform horizontal width in pixels (32..384)")
    p_nbsc.add_argument("--height", type=int, default=None, help="Freeform vertical height in pixels (24..320)")
    p_nbsc.add_argument("--fps", type=float, default=None, help="Target frame rate in FPS (0.5..30)")
    p_nbsc.add_argument("--channels", choices=["1", "2", "mono", "stereo"], default=None, help="Video channels: mono (1) or stereo (2)")
    p_nbsc.add_argument("--preset", default=None, help="Optional secondary preset key to seed defaults")
    p_nbsc.add_argument("--tape-type", choices=["type_i", "type_ii", "type_iv", "worn_portable"], default=None, help="Tape tier")
    p_nbsc.add_argument(
        "--audio-mode",
        choices=["vbi_video_first", "channel_split_music_first"],
        default=None,
        help="Audio multiplex mode",
    )
    p_nbsc.add_argument(
        "--vbi-audio",
        choices=["none", "adpcm_4k", "adpcm_6k", "adpcm_8k", "ulaw_6k"],
        default=None,
        help="VBI digital audio rate",
    )
    p_nbsc.add_argument("--low-hz", type=float, default=None, help="Custom high-pass Low Hz cutoff (e.g. 35)")
    p_nbsc.add_argument("--high-hz", type=float, default=None, help="Custom low-pass High Hz ceiling (e.g. 14500)")
    p_nbsc.add_argument("--mono-color", action="store_true", help="Encode monochrome B&W luma only")
    p_nbsc.add_argument("--auto-crop", action="store_true", help="Auto-crop letterbox/pillarbox black bars")
    p_nbsc.add_argument("--no-auto-crop", action="store_true", help="Disable Movie Mode default black-bar auto-cropping")
    p_nbsc.add_argument("--no-auto-rotate", action="store_true", help="Disable 90-deg upright auto-rotation for vertical clips")
    p_nbsc.add_argument("--sim", default="clean", help="Optional tape simulator profile (default: clean)")
    p_nbsc.add_argument("--max-duration", type=float, default=None, help="Optional clip duration cap in seconds")
    p_nbsc.add_argument("--start-sec", type=float, default=None, help="Optional source start offset in seconds")
    p_nbsc.add_argument("--movie-mode", action="store_true", help="Enable opt-in NBSC+ Movie Mode (area downscale + 3-frame lookahead + ROI checkerboard)")
    p_nbsc.add_argument(
        "--movie-res",
        choices=["auto", "160x60_anamorphic", "128x72_16_9", "160x90_16_9", "160x120_4_3", "128x96_4_3", "custom"],
        default="auto",
        help="Movie Mode resolution preset or 'auto' (best fit for source)",
    )
    p_nbsc.add_argument("--no-restore-dar", action="store_true", help="Keep raw tape height on Movie Mode decode instead of bicubic DAR restoration")
    p_nbsc.add_argument("--movie-detail-ch2", action="store_true", help="Allocate Ch2 to extra Movie Mode checkerboard detail instead of analog audio (silent)")
    p_nbsc.add_argument(
        "--movie-audio",
        choices=["fdm_4k", "fdm_4k_guarded", "fdm_5k"],
        default="fdm_4k_guarded",
        help="Movie Mode low-bitrate single-track FDM audio mode (default: fdm_4k_guarded)",
    )
    p_nbsc.add_argument("--override-limits", action="store_true", help="Bypass empirical tier limits (experimental)")
    p_nbsc.add_argument("--dry-physics", action="store_true", help="Print live physics readout & warnings without encoding")

    sub.add_parser("test", help="Run loopback integrity self-test")

    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    def _run_cli_session(*, escape_hatch: bool = False, fallback_reason: Optional[str] = None, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        _ensure_backend_loaded(root_dir=root, packet_registry=registry)
        app = CassetteApp(root)
        if not args.dry_run:
            app.run_menu()
        res: Dict[str, Any] = {
            "mode": "cli",
            "escape_hatch": bool(escape_hatch),
            "fallback_reason": fallback_reason,
            "active_packets": list(registry.active_packet_ids()),
            "disabled_packets": list(registry.disabled_packet_ids()),
        }
        if extra:
            res.update(extra)
        return res

    # 1. Hardcoded emergency `--cli` escape hatch bypasses disabled CLI config for this run
    if args.cli:
        cli_was_disabled = not registry.is_active("CLI")
        if cli_was_disabled:
            print(
                f"{YELLOW}[REELY] CLI packet is disabled in packet_config.json -- "
                f"'--cli' emergency escape hatch active for this session.{RESET}"
            )
        return _run_cli_session(escape_hatch=cli_was_disabled, fallback_reason=None)

    # 2. Direct headless CLI subcommands require CLI packet enabled (and target feature packet active)
    if args.cmd is not None:
        if not registry.is_active("CLI"):
            print(
                f"{RED}[REELY] CLI packet is disabled in packet_config.json. "
                f"Re-enable 'CLI' in Packet Manager or pass '--cli' for emergency CLI access.{RESET}",
                file=sys.stderr,
            )
            sys.exit(2)
        cmd_packet_map = {
            "encode": "Data_Archival",
            "decode": "Data_Archival",
            "text": "Data_Archival",
            "sandbox": "Retro_Emu",
            "music": "Music",
            "nbsc": "NBSC_Plus",
        }
        req_pkt = cmd_packet_map.get(str(args.cmd))
        if req_pkt and not registry.is_active(req_pkt):
            print(
                f"{RED}[REELY] Packet '{req_pkt}' is disabled/missing; "
                f"subcommand '{args.cmd}' is unavailable.{RESET}",
                file=sys.stderr,
            )
            sys.exit(2)
        _ensure_backend_loaded(root_dir=root, packet_registry=registry)
        app = CassetteApp(root)
    else:
        # 3. Interactive boot: GUI vs CLI routing with pure-stdlib RAM pre-flight BEFORE GUI import
        explicit_gui = bool(args.gui or args.preflight_issue or args.simulate_boot_error)
        want_gui = explicit_gui or bool(
            registry.is_active("GUI") and (_read_gui_enforce_flag(root) or not registry.is_active("CLI"))
        )
        if not want_gui:
            return _run_cli_session()

        if not registry.is_active("GUI"):
            print(
                f"{YELLOW}[REELY] GUI packet is disabled in packet_config.json -- "
                f"skipping GUI import and launching CLI fallback.{RESET}"
            )
            return _run_cli_session(fallback_reason="gui_disabled")

        eff_min_ram = args.min_gui_ram_mb if args.min_gui_ram_mb is not None else min_gui_ram_mb
        ram_ok, avail_mb, req_mb, ram_msg = check_gui_ram_preflight(
            root_dir=root,
            min_ram_mb=eff_min_ram,
            available_ram_mb=available_ram_mb,
        )
        if not ram_ok:
            print(
                f"{YELLOW}[REELY] Low-RAM pre-flight fallback: {ram_msg} "
                f"Skipping GUI load and launching CLI instead.{RESET}"
            )
            return _run_cli_session(
                fallback_reason="low_ram",
                extra={"available_ram_mb": avail_mb, "min_gui_ram_mb": req_mb},
            )

        from Reely_Core.core.diagnostics import run_boot_sequence

        try:
            action, diag_res = run_boot_sequence(
                root,
                dry_run=args.dry_run,
                simulate_error=args.simulate_boot_error,
            )
            if action == "exit":
                if not diag_res.ok:
                    print(diag_res.format_error_message(), file=sys.stderr)
                if args.simulate_boot_error and not diag_res.ok:
                    sys.exit(2)
                return {"mode": "gui_exit", "ok": bool(diag_res.ok)}
            effective_issue = args.preflight_issue
            if action == "recover" and not diag_res.ok:
                diag_text = diag_res.format_error_message()
                effective_issue = f"{effective_issue}\n\n{diag_text}" if effective_issue else diag_text
            _ensure_backend_loaded(root_dir=root, packet_registry=registry)
            app = CassetteApp(root)
            from Reely_Core.ui.gui import launch_gui
            launch_gui(
                app,
                dry_run=args.dry_run,
                preflight_issue=effective_issue,
                available_ram_mb=available_ram_mb,
                min_gui_ram_mb=eff_min_ram,
            )
            return {"mode": "gui", "ok": True, "available_ram_mb": avail_mb, "min_gui_ram_mb": req_mb}
        except Exception as exc:
            print(
                f"{YELLOW}[REELY] GUI initialization failed ({exc}); "
                f"falling back cleanly to CLI.{RESET}"
            )
            return _run_cli_session(
                fallback_reason="gui_init_failed",
                extra={"error": str(exc)},
            )
    if args.cmd == "encode":
        modem = TapeModem(profile_name=args.profile)
        tracks_data = []
        for idx, f_path in enumerate(args.files, 1):
            fname = os.path.basename(f_path)
            fsize = os.path.getsize(f_path)
            arc_bytes, summary = TapeArchive.pack([f_path], compress=True)
            voice_cue = None
            if not args.no_voice:
                size_kb = max(1, round(fsize / 1024))
                voice_cue = (
                    f"Track {idx} of {len(args.files)}. File: {fname}. "
                    f"Size: {size_kb} kilobytes. Data begins in three, two, one."
                )
            tracks_data.append({
                "filename": fname,
                "data": arc_bytes,
                "voice_text": voice_cue,
                "summary": summary
            })
        wav_bytes = modem.encode_bulk_album(tracks_data)
        with open(args.output, "wb") as f:
            f.write(wav_bytes)
        print(f"Encoded {len(args.files)} file(s) -> {args.output}")
    elif args.cmd == "decode":
        from Reely_Core.Data_Archival.vault_tags import is_cassette_audio_file
        wav_path = args.audio if is_cassette_audio_file(args.audio) else AudioHardware.convert_to_wav(args.audio)
        modem = TapeModem(profile_name=args.profile)
        with open(wav_path, "rb") as f:
            decoded_tracks = modem.decode_from_wav_bytes(f.read())
        os.makedirs(args.outdir, exist_ok=True)
        for arc_bytes in decoded_tracks:
            extracted = TapeArchive.unpack(arc_bytes, output_dir=args.outdir)
            for item in extracted:
                print(f"Restored: {item['path']} ({item['size']} bytes, SHA-256: {item['sha256']})")
    elif args.cmd == "play":
        AudioHardware.play_to_tape(args.wav, countdown_sec=args.countdown)
    elif args.cmd == "record":
        AudioHardware.record_from_tape(args.output, duration_sec=args.duration)
    elif args.cmd == "crush":
        VideoCrusher.process_video_workflow(
            args.video,
            output_dir=args.outdir,
            baud=PROFILES.get(args.profile, PROFILES["standard"])["baud"],
            interactive=True
        )
    elif args.cmd == "text":
        if args.encode:
            raw_text = args.encode
            doc_name = "cli_note.txt"
            if os.path.isfile(args.encode):
                doc_name = os.path.basename(args.encode)
                with open(args.encode, "r", encoding="utf-8", errors="replace") as f:
                    raw_text = f.read()
            wav_bytes, meta = BlockTextCodec.encode_text_to_wav(
                text=raw_text,
                doc_name=doc_name,
                profile_name=args.profile,
                block_size=max(32, min(4096, args.block_size)),
                voice_on=args.voice,
            )
            stem = os.path.splitext(os.path.basename(doc_name))[0]
            out_p = args.output or os.path.join(app.export_dir, f"tape_text_{stem}.wav")
            with open(out_p, "wb") as f:
                f.write(wav_bytes)
            print(f"Encoded {meta['total_bytes']:,} UTF-8 text bytes ({meta['block_count']} blocks) -> {out_p}")
        elif args.decode:
            with open(args.decode, "rb") as f:
                wav_bytes = f.read()
            decoded_text, meta = BlockTextCodec.decode_wav_to_text(wav_bytes, profile_name=args.profile)
            if args.output:
                with open(args.output, "w", encoding="utf-8") as f:
                    f.write(decoded_text)
                print(f"Restored text copy saved to: {args.output}")
            print(f"\n=== DEMODULATED TEXT ({meta['blocks_recovered']} blocks, SHA-256 Verified: {meta['verified']}) ===")
            print(decoded_text)
        else:
            app.action_text_storage()
    elif args.cmd == "sandbox":
        if args.wav:
            insp = MysteryCassetteSandbox.inspect_wav(args.wav, profile_key=args.profile)
            print(insp["report"])
            if args.confirm:
                from Reely_Core.ui.gui import SettingsManager
                ok, res_txt, logs = MysteryCassetteSandbox.execute_confirmed_action(
                    inspection=insp,
                    action_key=args.confirm,
                    app_dirs=app.get_app_dirs(),
                    settings=SettingsManager.load(),
                    play_audio=True,
                )
                print("\n".join(logs))
        else:
            app.action_mystery_sandbox()
    elif args.cmd == "music":
        if args.stop:
            stopped = RetroGameManager.stop_playback()
            print("Stopped background audio playback." if stopped else "No active audio playback process was running.")
            return
        if args.audio:
            stress_mode = HardwareStressMode.normalize(args.stress)
            if args.midi_only:
                stem = os.path.splitext(os.path.basename(args.audio))[0]
                out_mid = args.output or os.path.join(app.cassette_music_dir, f"{stem}.mid")
                ok, info, logs = ModernToRetroMusicTranslator.extract_audio_to_midi(
                    input_audio_path=args.audio,
                    output_midi_path=out_mid,
                    max_duration_sec=args.max_duration,
                )
                for line in logs:
                    print(line)
                return
            if args.audio.lower().endswith(".sid"):
                stem = os.path.splitext(os.path.basename(args.audio))[0]
                preview_wav = os.path.join(app.cassette_music_dir, f"{stem}_sid6581_play.wav")
                ok, telemetry = RetroGameManager.synthesize_c64_sid_audio(
                    file_path=args.audio,
                    output_wav_path=preview_wav,
                    duration_sec=args.duration,
                    sample_rate=48000,
                    stress_mode=stress_mode,
                )
                for line in telemetry:
                    print(line)
                if ok and args.play:
                    player = RetroGameManager._play_wav_nonblocking_or_short(preview_wav, duration_sec=args.duration)
                    if player:
                        print(f"Playing '{os.path.basename(args.audio)}' ({args.duration:.0f}s) via {player}...")
            else:
                stem = os.path.splitext(os.path.basename(args.audio))[0]
                suffix = f"_{stress_mode}" if stress_mode != "safe" else ""
                out_sid = args.output or os.path.join(app.cassette_music_dir, f"{stem}_3voice_c64{suffix}.sid")
                ok, info, logs = ModernToRetroMusicTranslator.translate_audio_to_sid(
                    input_audio_path=args.audio,
                    output_sid_path=out_sid,
                    title=args.title or stem[:31],
                    max_duration_sec=args.max_duration,
                    synthesize_preview_wav=True,
                    preview_duration_sec=args.duration,
                    stress_mode=stress_mode,
                    keep_midi=not getattr(args, "no_keep_midi", False),
                )
                for line in logs:
                    print(line)
                if ok and args.play and info.get("preview_wav"):
                    player = RetroGameManager._play_wav_nonblocking_or_short(info["preview_wav"], duration_sec=args.duration)
                    if player:
                        print(f"Playing translated SID ({args.duration:.0f}s) via {player}...")
        else:
            app.action_music_translator()
    elif args.cmd == "nbsc":
        from Reely_Core.NBSC_Plus.nbsc_codec import NBSCVideoCodec, CassetteTapeSimulator
        from Reely_Core.NBSC_Plus.nbsc_protocol import get_preset
        from Reely_Core.core.empirical_limits import (
            evaluate_freeform_encode_config,
            format_default_bandwidth_label,
            get_default_bandwidth_hz,
            get_tier_limits,
            load_nbsc_encode_prefs,
        )
        from Reely_Core.Data_Archival.vault_tags import (
            build_nbsc_vault_filename,
            format_honest_nbsc_stem,
            parse_vault_filename,
        )

        if args.decode:
            out_dir = getattr(app, "formatted_video_dir", None) or app.converted_dir
            os.makedirs(out_dir, exist_ok=True)
            tag_info = parse_vault_filename(args.media)
            stem = tag_info.base_name or os.path.splitext(os.path.basename(args.media))[0]
            out_mp4 = args.output or os.path.join(out_dir, f"{stem}_decoded_nbsc.mp4")
            meta = NBSCVideoCodec.decode_nbsc_wav_to_mp4(
                args.media, out_mp4, movie_restore_dar=not bool(args.no_restore_dar)
            )
            print(
                f"Decoded NBSC+ WAV -> {out_mp4} ({meta['width']}x{meta['height']} @ "
                f"{meta.get('fps', 2)} FPS, {meta['frames_decoded']} frames)"
            )
            return

        prefs, _ = load_nbsc_encode_prefs(app)
        p_key = args.preset or prefs.get("preset_key") or ""
        p_obj = get_preset(p_key) if p_key else None
        tape_type = args.tape_type or prefs.get("tape_type", "type_ii")
        tier = get_tier_limits(tape_type)
        audio_mode = args.audio_mode or prefs.get("audio_mode", "vbi_video_first")
        vbi_key = args.vbi_audio or prefs.get("vbi_audio_key", tier.default_vbi_key)

        w_val = int(p_obj.width) if p_obj else int(prefs.get("width", 80))
        h_val = int(p_obj.height) if p_obj else int(prefs.get("height", 60))
        if args.res and "x" in args.res.lower():
            rw, rh = args.res.lower().split("x", 1)
            w_val, h_val = int(rw.strip()), int(rh.strip())
        if args.width is not None:
            w_val = int(args.width)
        if args.height is not None:
            h_val = int(args.height)

        fps_val = float(args.fps) if args.fps is not None else (float(p_obj.fps) if p_obj else float(prefs.get("target_fps", 15.0)))
        if args.channels is not None:
            ch_val = 2 if str(args.channels).lower() in ("2", "stereo") else 1
        elif p_obj is not None:
            ch_val = int(p_obj.channels)
        else:
            ch_val = int(prefs.get("channels", 1))

        def_lo, def_hi = get_default_bandwidth_hz(tape_type)
        lo_hz = float(args.low_hz) if args.low_hz is not None else (float(prefs["bw_low_hz"]) if prefs.get("bw_custom") else def_lo)
        hi_hz = float(args.high_hz) if args.high_hz is not None else (float(prefs["bw_high_hz"]) if prefs.get("bw_custom") else def_hi)
        use_override = bool(args.override_limits or prefs.get("override_empirical_limits", False))
        use_movie = bool(args.movie_mode)
        use_movie_ch2 = bool(use_movie and args.movie_detail_ch2)
        movie_audio_cli = str(getattr(args, "movie_audio", "fdm_4k_guarded") or "fdm_4k_guarded")
        movie_res_mode = str(getattr(args, "movie_res", "auto") or "auto")
        restore_dar = not bool(getattr(args, "no_restore_dar", False))
        auto_crop_on = (not bool(getattr(args, "no_auto_crop", False))) if use_movie else bool(args.auto_crop)
        color_on = not bool(args.mono_color)

        has_cli_w = (args.res is not None) or (args.width is not None) or (p_obj is not None)
        has_cli_h = (args.res is not None) or (args.height is not None) or (p_obj is not None)
        is_scope = False
        src_dar_val: Optional[float] = None
        if use_movie:
            from Reely_Core.NBSC_Plus.nbsc_movie import resolve_movie_resolution

            src_w_p, src_h_p = 16, 9
            if os.path.isfile(args.media):
                pr_m = NBSCVideoCodec.probe_media_geometry(args.media)
                src_w_p = int(pr_m.get("dar_width", pr_m.get("width", 16)) or 16)
                src_h_p = int(pr_m.get("dar_height", pr_m.get("height", 9)) or 9)
                if auto_crop_on:
                    c_inf = NBSCVideoCodec.detect_black_bar_crop(args.media, probe=pr_m)
                    if c_inf is not None:
                        src_w_p = int(c_inf["w"])
                        src_h_p = int(c_inf["h"])
            src_dar_val = float(src_w_p) / float(max(1, src_h_p))
            eff_res_cli = "custom" if ((has_cli_w or has_cli_h) and movie_res_mode == "auto") else movie_res_mode
            if eff_res_cli != "custom":
                w_val, h_val, is_scope = resolve_movie_resolution(
                    eff_res_cli,
                    src_w_p,
                    src_h_p,
                    tape_type=tape_type,
                    custom_w=w_val if has_cli_w else None,
                    custom_h=h_val if has_cli_h else None,
                )
            else:
                is_scope = src_dar_val >= 2.15
            if args.fps is None and p_obj is None:
                fps_val = 15.0
            ch_val = 2 if use_movie_ch2 else 1
            audio_mode = "vbi_video_first"
            vbi_key = "none"

        eff_porch = max(5, tier.default_porch_samples) if use_movie else tier.default_porch_samples
        eval_res = evaluate_freeform_encode_config(
            width=w_val,
            height=h_val,
            target_fps=fps_val,
            channels=ch_val,
            color=color_on,
            tape_type=tape_type,
            audio_mode=audio_mode,
            hs_samples=tier.default_hs_samples,
            porch_samples=eff_porch,
            vbi_audio_key=vbi_key,
            audio_cap_db=tier.audio_cap_db,
            bw_low_hz=lo_hz,
            bw_high_hz=hi_hz,
            encoding_mode=tier.default_encoding_mode,
            override_limits=use_override,
            movie_mode=use_movie,
            movie_detail_ch2=use_movie_ch2,
            movie_restore_dar=restore_dar,
            movie_cinemascope=is_scope,
            src_dar=src_dar_val,
            movie_audio_mode=movie_audio_cli,
        )
        phys = eval_res["physics"]
        print(f"[NBSC+ Live Physics] {phys['summary']}")
        print(f"[Tape Bandwidth Ref] {format_default_bandwidth_label(tape_type)} | Active: {lo_hz:.0f} Hz – {hi_hz:.0f} Hz")
        for w_msg in eval_res["advisory_warnings"]:
            print(f"[!] Trade-off Warning: {w_msg}")
        for v_msg in eval_res["warnings"]:
            print(f"[!] {v_msg}")
        if not eval_res["allowed"]:
            for v_msg in eval_res["violations"]:
                print(f"[BLOCKED] {v_msg}")
            sys.exit(2)
        if args.dry_physics:
            return

        out_dir = getattr(app, "export_videos_dir", None) or app.export_dir
        os.makedirs(out_dir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(args.media))[0]
        honest_h = int(phys.get("dar_height", phys["height"])) if (use_movie and restore_dar) else int(phys["height"])
        honest_stem = format_honest_nbsc_stem(
            stem,
            width=int(phys.get("output_width", phys["width"])),
            height=honest_h,
            fps=phys["encoded_fps"],
            channels=phys["channels"],
            movie_mode=use_movie,
        )
        vault_name = build_nbsc_vault_filename(
            honest_stem,
            tape_type=tape_type,
            fps=phys["encoded_fps"],
            channels=phys["channels"],
            audio_mode=audio_mode,
            sim_profile=args.sim,
        )
        out_wav = args.output or os.path.join(out_dir, vault_name)
        meta = NBSCVideoCodec.encode_video_to_nbsc_wav(
            video_path=args.media,
            output_wav_path=out_wav,
            preset=p_key or "r10_standard",
            color=color_on,
            max_duration_sec=args.max_duration,
            encoding_mode=tier.default_encoding_mode,
            tape_type=tape_type,
            audio_mode=audio_mode,
            hs_samples_override=tier.default_hs_samples,
            porch_samples_override=eff_porch,
            vbi_audio_key=vbi_key,
            audio_cap_db=tier.audio_cap_db,
            override_empirical_limits=use_override,
            auto_crop_black_bars=auto_crop_on,
            auto_rotate_vertical=not bool(args.no_auto_rotate),
            width_override=w_val if has_cli_w else None,
            height_override=h_val if has_cli_h else None,
            fps_override=fps_val,
            channels_override=ch_val,
            bw_low_hz=lo_hz,
            bw_high_hz=hi_hz,
            clamp_realtime_fps=True,
            movie_mode=use_movie,
            movie_detail_ch2=use_movie_ch2,
            start_sec=args.start_sec,
            movie_res_mode=eff_res_cli if use_movie else "auto",
            movie_audio_mode=movie_audio_cli,
        )
        if args.output is None:
            fin_h = int(meta.get("dar_height", meta["height"])) if (use_movie and restore_dar) else int(meta["height"])
            final_stem = format_honest_nbsc_stem(
                stem,
                width=int(meta.get("output_width", meta["width"])),
                height=fin_h,
                fps=float(meta["fps"]),
                channels=int(meta["channels"]),
                movie_mode=use_movie,
            )
            final_name = build_nbsc_vault_filename(
                final_stem,
                tape_type=tape_type,
                fps=float(meta["fps"]),
                channels=int(meta["channels"]),
                audio_mode=audio_mode,
                sim_profile=args.sim,
            )
            final_wav = os.path.join(out_dir, final_name)
            if final_wav != out_wav and os.path.isfile(out_wav):
                os.replace(out_wav, final_wav)
                out_wav = final_wav
        if args.sim and args.sim != "clean":
            CassetteTapeSimulator.simulate_wav(out_wav, out_wav, profile=args.sim)
        print(
            f"Encoded NBSC+ -> {out_wav} ({meta.get('output_width', meta['width'])}x{meta['height']} @ {meta['fps']:g} FPS, "
            f"Ch={meta['channels']}, BW={meta['bw_low_hz']:.0f}-{meta['bw_high_hz']:.0f} Hz"
            f"{', MovieMode=ON' if use_movie else ''})"
        )
    elif args.cmd == "test":
        app.action_test()
    else:
        app.run_menu()
    return {"mode": "cmd", "cmd": args.cmd}

