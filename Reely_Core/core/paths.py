"""Centralized project-root path resolution and system Python path setup."""

import os
import site
import sys
from typing import List, Tuple

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

REELY_CORE_DIR = os.path.join(PROJECT_ROOT, "Reely_Core")
ASSETS_DATA_DIR = os.path.join(PROJECT_ROOT, "Assets_n_Data")
ASSETS_DIR = os.path.join(ASSETS_DATA_DIR, "assets")
DATABANK_DIR = os.path.join(ASSETS_DATA_DIR, "databank")
DEFAULTS_DATA_DIR = os.path.join(ASSETS_DATA_DIR, "defaults")

USER_DATA_DIR = os.path.join(REELY_CORE_DIR, "User_data")
DATA_ARCHIVAL_DIR = os.path.join(REELY_CORE_DIR, "Data_Archival")
ENCODING_GRAPHS_DIR = os.path.join(DATA_ARCHIVAL_DIR, "Encoding Graphs")
DECKS_DATA_DIR = os.path.join(USER_DATA_DIR, "Decks and affiliate")
SETTINGS_DATA_DIR = os.path.join(USER_DATA_DIR, "Settings and affiliate")
RETRO_EMU_DIR = os.path.join(REELY_CORE_DIR, "Retro_Emu")
LOGS_DIR = SETTINGS_DATA_DIR

CONVERT_DIR = os.path.join(PROJECT_ROOT, "Convert")
CONVERT_MOVIES_DIR = os.path.join(CONVERT_DIR, "movies")
TO_CONVERT_DIR = CONVERT_DIR
EXPORT_DIR = os.path.join(PROJECT_ROOT, "Export")
FORMATTED_DIR = os.path.join(PROJECT_ROOT, "Formatted")
CONVERTED_DIR = FORMATTED_DIR
RECEIVED_DIR = os.path.join(CONVERT_DIR, "Loop_folder")

CASSETTE_DATA_DIR = FORMATTED_DIR
CASSETTE_TEXT_DIR = os.path.join(FORMATTED_DIR, "Loop_folder")
CASSETTE_MUSIC_DIR = os.path.join(FORMATTED_DIR, "Music")
CASSETTE_GAMES_DIR = os.path.join(EXPORT_DIR, "Retro")

NBSC_RD_RESULTS_DIR = os.path.join(os.path.dirname(PROJECT_ROOT), "nbsc_rd_results")
EXPERIMENT_MEDIA_DIR = os.path.join(os.path.dirname(PROJECT_ROOT), "To_experiment_with")

GUI_SETTINGS_FILE = os.path.join(SETTINGS_DATA_DIR, "gui_settings.json")
NBSC_ENCODE_PREFS_FILE = os.path.join(SETTINGS_DATA_DIR, "nbsc_encode_prefs.json")
PACKET_CONFIG_FILE = os.path.join(SETTINGS_DATA_DIR, "packet_config.json")
PACKET_DEFAULTS_FILE = os.path.join(DEFAULTS_DATA_DIR, "packet_config.defaults.json")
AUDIO_CONFIG_FILE = os.path.join(SETTINGS_DATA_DIR, "audio_config.json")
LEGACY_AUDIO_CONFIG_FILE = os.path.join(PROJECT_ROOT, "audio_config.json")
DECKS_FILE = os.path.join(DECKS_DATA_DIR, "decks.json")
DECK_CALIBRATION_FILE = os.path.join(DECKS_DATA_DIR, "deck_calibration.json")


def assets_dir_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the `Assets_n_Data/assets` directory for `root_dir`."""
    return os.path.join(root_dir, "Assets_n_Data", "assets")


def databank_dir_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the `Assets_n_Data/databank` directory for `root_dir`."""
    return os.path.join(root_dir, "Assets_n_Data", "databank")


def defaults_dir_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the `Assets_n_Data/defaults` directory for `root_dir`."""
    return os.path.join(root_dir, "Assets_n_Data", "defaults")


def settings_dir_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the `Reely_Core/User_data/Settings and affiliate` directory for `root_dir`."""
    return os.path.join(root_dir, "Reely_Core", "User_data", "Settings and affiliate")


def decks_dir_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the `Reely_Core/User_data/Decks and affiliate` directory for `root_dir`."""
    return os.path.join(root_dir, "Reely_Core", "User_data", "Decks and affiliate")


def data_archival_dir_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the `Reely_Core/Data_Archival` directory for `root_dir`."""
    return os.path.join(root_dir, "Reely_Core", "Data_Archival")


def encoding_graphs_dir_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the `Reely_Core/Data_Archival/Encoding Graphs` directory for `root_dir`."""
    return os.path.join(data_archival_dir_for(root_dir), "Encoding Graphs")


def gui_settings_path_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the canonical `gui_settings.json` path for `root_dir`."""
    return os.path.join(settings_dir_for(root_dir), "gui_settings.json")


def nbsc_encode_prefs_path_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the canonical `nbsc_encode_prefs.json` path for `root_dir`."""
    return os.path.join(settings_dir_for(root_dir), "nbsc_encode_prefs.json")


def packet_config_path_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the canonical user `packet_config.json` path for `root_dir`."""
    return os.path.join(settings_dir_for(root_dir), "packet_config.json")


def packet_defaults_path_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the read-only `packet_config.defaults.json` template path for `root_dir`."""
    return os.path.join(defaults_dir_for(root_dir), "packet_config.defaults.json")


def audio_config_path_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the canonical `audio_config.json` path for `root_dir`."""
    return os.path.join(settings_dir_for(root_dir), "audio_config.json")


def decks_path_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the canonical `decks.json` path for `root_dir`."""
    return os.path.join(decks_dir_for(root_dir), "decks.json")


def deck_calibration_path_for(root_dir: str = PROJECT_ROOT) -> str:
    """Return the canonical `deck_calibration.json` path for `root_dir`."""
    return os.path.join(decks_dir_for(root_dir), "deck_calibration.json")


def workspace_dirs_for(root_dir: str = PROJECT_ROOT) -> Tuple[str, ...]:
    """Return all canonical Reely workflow and User_data directories for `root_dir`."""
    return (
        os.path.join(root_dir, "Convert"),
        os.path.join(root_dir, "Convert", "Images"),
        os.path.join(root_dir, "Convert", "Loop_folder"),
        os.path.join(root_dir, "Convert", "Music"),
        os.path.join(root_dir, "Convert", "Video"),
        os.path.join(root_dir, "Convert", "movies"),
        os.path.join(root_dir, "Export"),
        os.path.join(root_dir, "Export", "Images"),
        os.path.join(root_dir, "Export", "Loop_folder"),
        os.path.join(root_dir, "Export", "Music"),
        os.path.join(root_dir, "Export", "Retro"),
        os.path.join(root_dir, "Export", "Videos"),
        os.path.join(root_dir, "Formatted"),
        os.path.join(root_dir, "Formatted", "Images"),
        os.path.join(root_dir, "Formatted", "Loop_folder"),
        os.path.join(root_dir, "Formatted", "Music"),
        os.path.join(root_dir, "Formatted", "Video"),
        decks_dir_for(root_dir),
        settings_dir_for(root_dir),
    )


def core_workspace_dirs_for(root_dir: str = PROJECT_ROOT) -> Tuple[str, ...]:
    """Return non-packet base directories always needed regardless of installed packets."""
    return (
        os.path.join(root_dir, "Convert"),
        os.path.join(root_dir, "Convert", "Loop_folder"),
        os.path.join(root_dir, "Export"),
        os.path.join(root_dir, "Export", "Loop_folder"),
        os.path.join(root_dir, "Formatted"),
        os.path.join(root_dir, "Formatted", "Loop_folder"),
        decks_dir_for(root_dir),
        settings_dir_for(root_dir),
    )


def resolve_project_path(*parts: str) -> str:
    """Resolve a path relative to the Reely project root directory."""
    return os.path.join(PROJECT_ROOT, *parts)


def ensure_user_site_packages() -> None:
    """Ensure the project root and standard system/user site-packages are visible on sys.path."""
    if PROJECT_ROOT and PROJECT_ROOT not in sys.path:
        sys.path.insert(0, PROJECT_ROOT)

    candidates: List[str] = []
    try:
        u_site = site.getusersitepackages()
        if isinstance(u_site, str) and u_site:
            candidates.append(u_site)
    except Exception:
        pass
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    for root_p in (
        os.path.expanduser("~/.local/lib"),
        os.path.expanduser("~/.local/lib64"),
        "/usr/local/lib",
        "/usr/local/lib64",
        "/usr/lib",
        "/usr/lib64",
    ):
        candidates.append(os.path.join(root_p, py_ver, "site-packages"))
    for p in candidates:
        if os.path.isdir(p) and p not in sys.path:
            sys.path.append(p)


_ensure_user_site_packages = ensure_user_site_packages
