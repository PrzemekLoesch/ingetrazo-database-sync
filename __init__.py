# SPDX-License-Identifier: GPL-3.0-or-later
"""Punkt wejścia pakietu wtyczki Database Sync."""

from __future__ import annotations

import importlib
from tools.base import Tool


class DatabaseSyncTool(Tool):
    """Narzędzie w menu Extensions / Rozszerzenia do pobierania danych z bazy."""

    name = "Aktualizuj dane z bazy"
    shortcut = None
    description = "Pobiera dane projektu z lokalnego API Node.js i aktualizuje opisy na arkuszach."
    uses_snap = False

    def on_activate(self, viewport) -> None:
        from . import database_sync
        importlib.reload(database_sync)
        database_sync.run_sync(viewport)

    def on_deactivate(self, viewport) -> None:
        pass
