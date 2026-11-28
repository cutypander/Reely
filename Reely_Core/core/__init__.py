"""Core subpackage providing workspace paths, diagnostics, CLI controller, and boot flow."""

from Reely_Core.core.paths import (
    PROJECT_ROOT,
    core_workspace_dirs_for,
    ensure_user_site_packages,
    _ensure_user_site_packages,
    resolve_project_path,
)
from Reely_Core.core.packet_registry import (
    ALL_PACKET_IDS,
    BUILTIN_PACKET_CATALOG,
    FEATURE_PACKET_IDS,
    INTERFACE_PACKET_IDS,
    KNOWN_PACKET_IDS,
    PacketLockoutError,
    PacketRegistry,
    PacketStatus,
    check_gui_ram_preflight,
    get_available_ram_mb,
    is_packet_enabled_in_config,
    load_packet_config,
    save_packet_config,
)
from Reely_Core.core.file_io import (
    build_clean_export_filename,
    default_external_export_dir,
    export_file_to_destination,
    find_latest_file_in_dirs,
    import_files_to_workspace,
    import_media_smart,
    is_nbsc_vault_filename,
    resolve_import_subdir_for_file,
)
from Reely_Core.core.app import (
    CassetteApp,
    Logger,
    _BACKEND_EXPORTS,
    _ensure_backend_loaded,
    _read_gui_enforce_flag,
    run_cli_main,
)
from Reely_Core.core.diagnostics import (
    StartupDiagnosticResult,
    StartupDiagnostics,
    run_boot_sequence,
)
from Reely_Core.core.empirical_limits import (
    AUDIO_MUX_KEYS,
    AUDIO_MUX_MODES,
    TAPE_TIER_ORDER,
    VBI_AUDIO_OPTIONS,
    TapeTierLimits,
    evaluate_encode_config,
    evaluate_preset_for_tier,
    format_tier_summary,
    get_databank_status,
    get_tier_limits,
    load_empirical_limits,
    normalize_tape_tier,
    recommend_safe_preset,
)
_VAULT_FALLBACKS = {
    "VAULT_MARKER": ".wav.NBSC_plus",
    "VaultTagInfo": None,
    "build_export_wav_filename": None,
    "build_nbsc_vault_filename": None,
    "default_export_dir": None,
    "export_vault_file": None,
    "format_vault_display_label": None,
    "is_cassette_audio_file": None,
    "is_nbsc_vault_file": None,
    "parse_vault_filename": None,
    "resolve_decoder_hints_from_tags": None,
    "strip_vault_suffix": None,
}


def __getattr__(name: str):
    if name in _VAULT_FALLBACKS:
        if is_packet_enabled_in_config("Data_Archival"):
            try:
                import Reely_Core.Data_Archival.vault_tags as _vt
                val = getattr(_vt, name)
                globals()[name] = val
                return val
            except ImportError:
                pass
        return _VAULT_FALLBACKS[name]
    raise AttributeError(f"module 'Reely_Core.core' has no attribute {name!r}")

__all__ = [
    "PROJECT_ROOT",
    "core_workspace_dirs_for",
    "ensure_user_site_packages",
    "_ensure_user_site_packages",
    "resolve_project_path",
    "ALL_PACKET_IDS",
    "BUILTIN_PACKET_CATALOG",
    "FEATURE_PACKET_IDS",
    "INTERFACE_PACKET_IDS",
    "KNOWN_PACKET_IDS",
    "PacketLockoutError",
    "PacketRegistry",
    "PacketStatus",
    "check_gui_ram_preflight",
    "get_available_ram_mb",
    "is_packet_enabled_in_config",
    "load_packet_config",
    "save_packet_config",
    "build_clean_export_filename",
    "default_external_export_dir",
    "export_file_to_destination",
    "find_latest_file_in_dirs",
    "import_files_to_workspace",
    "import_media_smart",
    "is_nbsc_vault_filename",
    "resolve_import_subdir_for_file",
    "Logger",
    "CassetteApp",
    "_BACKEND_EXPORTS",
    "_ensure_backend_loaded",
    "_read_gui_enforce_flag",
    "run_cli_main",
    "StartupDiagnosticResult",
    "StartupDiagnostics",
    "run_boot_sequence",
    "AUDIO_MUX_KEYS",
    "AUDIO_MUX_MODES",
    "TAPE_TIER_ORDER",
    "VBI_AUDIO_OPTIONS",
    "TapeTierLimits",
    "evaluate_encode_config",
    "evaluate_preset_for_tier",
    "format_tier_summary",
    "get_databank_status",
    "get_tier_limits",
    "load_empirical_limits",
    "normalize_tape_tier",
    "recommend_safe_preset",
    "VAULT_MARKER",
    "VaultTagInfo",
    "build_export_wav_filename",
    "build_nbsc_vault_filename",
    "default_export_dir",
    "export_vault_file",
    "format_vault_display_label",
    "is_cassette_audio_file",
    "is_nbsc_vault_file",
    "parse_vault_filename",
    "resolve_decoder_hints_from_tags",
    "strip_vault_suffix",
]
