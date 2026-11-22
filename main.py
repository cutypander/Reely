#!/usr/bin/env python3
"""
main.py - Reely Entry Point Launcher
====================================
Minimal root launcher for the Reely Cassette Tape Data Modem, NBSC Video &
MOS 6581 SID Suite (`Reely_Core/`). Uses system Python without virtualenv wrappers.
"""

import os
import sys
from typing import Any

sys.dont_write_bytecode = True

_ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from Reely_Core.core.paths import PROJECT_ROOT, ensure_user_site_packages

ensure_user_site_packages()

from Reely_Core.core.app import (
    CassetteApp,
    Logger,
    _BACKEND_EXPORTS,
    _ensure_backend_loaded,
    _read_gui_enforce_flag,
    run_cli_main as main,
)
from Reely_Core.core.diagnostics import (
    StartupDiagnosticResult,
    StartupDiagnostics,
    run_boot_sequence,
)


def __getattr__(name: str) -> Any:
    """Delegate deferred backend attribute lookups to `Reely_Core.core.app`."""
    import Reely_Core.core.app as _app

    return getattr(_app, name)


if __name__ == "__main__":
    main()
