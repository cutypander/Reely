#!/usr/bin/env bash
# ==============================================================================
# launch.sh - Preflight Environment Auditor & Application Launcher
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Architectural Intent:
#   Inspects critical runtime dependencies before invoking `main.py`:
#     1. Core system binaries (`ffmpeg`, `ffprobe`, `pactl`, audio I/O tools).
#     2. Python 3 runtime and required standard/GUI modules (`zlib`, `wave`,
#        `array`, `hashlib`, `struct`, and `tkinter` or `gi`).
#     3. Project integrity (`assets/` icons, workflow directories, and JSON
#        configuration files in `logs/`).
#
#   If any preflight check fails, passes `--gui --preflight-issue "<report>"`
#   to `main.py` so the GUI opens directly into the Diagnostic & Recovery screen.
# ==============================================================================

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

ISSUES=()
PASS_ARGS=()
DRY_RUN=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --simulate-issue)
            if [[ $# -gt 1 ]]; then
                ISSUES+=("$2")
                shift 2
            else
                ISSUES+=("[FATAL] Simulated preflight failure from command line.")
                shift
            fi
            ;;
        --dry-run)
            DRY_RUN=1
            PASS_ARGS+=("$1")
            shift
            ;;
        *)
            PASS_ARGS+=("$1")
            shift
            ;;
    esac
done

# ------------------------------------------------------------------------------
# 1. Check Core System Binaries
# ------------------------------------------------------------------------------
for bin in ffmpeg ffprobe; do
    if ! command -v "$bin" >/dev/null 2>&1; then
        ISSUES+=("[FATAL] Missing core binary: '$bin' (required for audio/video transcoding)")
    fi
done

if ! command -v pactl >/dev/null 2>&1; then
    ISSUES+=("[WARNING] Missing audio control binary: 'pactl' (PipeWire/PulseAudio device discovery)")
fi

if ! command -v pw-play >/dev/null 2>&1 && ! command -v paplay >/dev/null 2>&1 && ! command -v aplay >/dev/null 2>&1; then
    ISSUES+=("[WARNING] Missing audio playback binary: expected 'pw-play', 'paplay', or 'aplay'")
fi

if ! command -v pw-record >/dev/null 2>&1 && ! command -v parecord >/dev/null 2>&1; then
    ISSUES+=("[WARNING] Missing audio capture binary: expected 'pw-record' or 'parecord'")
fi

# ------------------------------------------------------------------------------
# 2. Check Python 3 & Required Modules
# ------------------------------------------------------------------------------
if ! command -v python3 >/dev/null 2>&1; then
    echo "[CRITICAL] python3 is not installed or not in PATH." >&2
    exit 1
fi

PY_CHECK="$(python3 -B -c "
import sys
missing = []
for mod in ('zlib', 'wave', 'array', 'hashlib', 'struct', 'json'):
    try:
        __import__(mod)
    except ImportError:
        missing.append(mod)
has_gui = False
for gmod in ('tkinter', 'gi'):
    try:
        __import__(gmod)
        has_gui = True
        break
    except ImportError:
        pass
if missing:
    print('[FATAL] Missing Python standard modules: ' + ', '.join(missing))
if not has_gui:
    print('[WARNING] No GUI toolkit module found (expected tkinter or PyGObject gi)')
" 2>/dev/null)"

if [[ -n "$PY_CHECK" ]]; then
    while IFS= read -r line; do
        [[ -n "$line" ]] && ISSUES+=("$line")
    done <<< "$PY_CHECK"
fi

# ------------------------------------------------------------------------------
# 3. Check Project Files, Assets & Config Integrity
# ------------------------------------------------------------------------------
for pyfile in \
    main.py \
    Reely_Core/__init__.py \
    Reely_Core/core/__init__.py \
    Reely_Core/core/paths.py \
    Reely_Core/core/app.py \
    Reely_Core/core/diagnostics.py \
    Reely_Core/core/empirical_limits.py \
    Reely_Core/core/file_io.py \
    Reely_Core/core/video_crush.py \
    Reely_Core/Data_Archival/__init__.py \
    Reely_Core/Data_Archival/modem.py \
    Reely_Core/Data_Archival/vault_tags.py \
    Reely_Core/NBSC_Plus/__init__.py \
    Reely_Core/NBSC_Plus/nbsc_protocol.py \
    Reely_Core/NBSC_Plus/nbsc_codec.py \
    Reely_Core/NBSC_Plus/nbsc_live.py \
    Reely_Core/audio/__init__.py \
    Reely_Core/audio/audio_hw.py \
    Reely_Core/audio/deck_calibration.py \
    Reely_Core/audio/voice.py \
    Reely_Core/Music/__init__.py \
    Reely_Core/Music/sid_converter.py \
    Reely_Core/Retro_Emu/__init__.py \
    Reely_Core/Retro_Emu/sid_emulator.py \
    Reely_Core/ui/__init__.py \
    Reely_Core/ui/gui.py \
    Reely_Core/ui/gui_dashboard.py \
    Reely_Core/ui/gui_packets.py \
    Reely_Core/ui/gui_file_io.py \
    Reely_Core/ui/gui_nbsc_live.py \
    Reely_Core/ui/gui_video_encoding.py \
    Reely_Core/ui/gui_calibration.py \
    Reely_Core/ui/gui_export_info.py; do
    if [[ ! -f "$SCRIPT_DIR/$pyfile" ]]; then
        ISSUES+=("[FATAL] Missing core module: '$pyfile'")
    fi
done

for folder in \
    "Convert/Images" \
    "Convert/Loop_folder" \
    "Convert/Music" \
    "Convert/Video" \
    "Export/Images" \
    "Export/Loop_folder" \
    "Export/Music" \
    "Export/Retro" \
    "Export/Videos" \
    "Formatted/Images" \
    "Formatted/Loop_folder" \
    "Formatted/Music" \
    "Formatted/Video" \
    "Reely_Core/User_data/Decks and affiliate" \
    "Reely_Core/User_data/Settings and affiliate"; do
    mkdir -p "$SCRIPT_DIR/$folder" 2>/dev/null || ISSUES+=("[WARNING] Could not create directory: '$folder/'")
done

ASSETS_PATH="$SCRIPT_DIR/Assets_n_Data/assets"
if [[ ! -d "$ASSETS_PATH" ]]; then
    ISSUES+=("[WARNING] Missing 'Assets_n_Data/assets/' directory")
else
    for icon in reely_logo.png Cass_spool_selector.png system_icon.png file_icon.png video_icon.png audio_icon.png settings_icon.png cassette_icon.png play_icon.png; do
        if [[ ! -f "$ASSETS_PATH/$icon" ]]; then
            ISSUES+=("[WARNING] Missing asset icon: 'Assets_n_Data/assets/$icon'")
        fi
    done
fi

SETTINGS_DIR="$SCRIPT_DIR/Reely_Core/User_data/Settings and affiliate"
DECKS_DIR="$SCRIPT_DIR/Reely_Core/User_data/Decks and affiliate"
GUI_CFG="$SETTINGS_DIR/gui_settings.json"
AUDIO_CFG="$SETTINGS_DIR/audio_config.json"
DECKS_CFG="$DECKS_DIR/decks.json"

# Ensure config files exist and contain valid JSON
if [[ ! -f "$GUI_CFG" ]]; then
    cat << 'EOF' > "$GUI_CFG"
{
  "open_last_view_on_launch": false,
  "last_active_view": "",
  "force_automate": false,
  "enforce_gui": false,
  "simpler_gui": false,
  "auto_monochrome": false,
  "auto_strip_audio": false,
  "default_voice_intro": true,
  "show_pipeline": false,
  "override_empirical_limits": false,
  "suppress_packet_install_prompt": false
}
EOF
elif ! python3 -B -c "import json, sys; json.load(open(sys.argv[1]))" "$GUI_CFG" >/dev/null 2>&1; then
    ISSUES+=("[WARNING] Corrupted configuration file: 'Reely_Core/User_data/Settings and affiliate/gui_settings.json'")
fi

if [[ -f "$AUDIO_CFG" ]]; then
    if ! python3 -B -c "import json, sys; json.load(open(sys.argv[1]))" "$AUDIO_CFG" >/dev/null 2>&1; then
        ISSUES+=("[WARNING] Corrupted configuration file: 'Reely_Core/User_data/Settings and affiliate/audio_config.json'")
    fi
fi

if [[ -f "$DECKS_CFG" ]]; then
    if ! python3 -B -c "import json, sys; json.load(open(sys.argv[1]))" "$DECKS_CFG" >/dev/null 2>&1; then
        ISSUES+=("[WARNING] Corrupted configuration file: 'Reely_Core/User_data/Decks and affiliate/decks.json'")
    fi
fi

# ------------------------------------------------------------------------------
# 4. Dispatch to main.py (Diagnostic Mode on Issue, Normal Mode on Clean Audit)
# ------------------------------------------------------------------------------
if [[ ${#ISSUES[@]} -gt 0 ]]; then
    REPORT="$(printf "%s\n" "${ISSUES[@]}")"
    echo "[Preflight Auditor] Detected ${#ISSUES[@]} issue(s). Launching GUI in Diagnostic Mode..."
    exec python3 -B "$SCRIPT_DIR/main.py" --gui --preflight-issue "$REPORT" "${PASS_ARGS[@]}"
else
    if [[ $DRY_RUN -eq 1 && ${#PASS_ARGS[@]} -eq 1 ]]; then
        echo "[Preflight Auditor] All core binaries, Python packages, assets, and configs verified OK."
        exec python3 -B "$SCRIPT_DIR/main.py" --gui --dry-run
    fi
    exec python3 -B "$SCRIPT_DIR/main.py" "${PASS_ARGS[@]}"
fi
