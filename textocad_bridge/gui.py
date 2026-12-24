# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""Starting and stopping the bridge inside the FreeCAD GUI (X1).

Requests are pumped on the GUI thread by a QTimer in short bounded batches, so FreeCAD documents are only
touched
on the thread FreeCAD requires, and the UI stays responsive while the pipe threads wait for bytes.
"""

from __future__ import annotations

from typing import Any

from .freecad_host import FreeCADHost
from .server import BridgeServer

PUMP_INTERVAL_MS = 20


class _State:
    server: BridgeServer | None = None
    timer: Any = None


def running() -> BridgeServer | None:
    return _State.server


def start() -> BridgeServer:
    if _State.server is not None:
        return _State.server
    from PySide import QtCore  # type: ignore[import-not-found]

    server = BridgeServer(FreeCADHost())
    server.start()
    timer = QtCore.QTimer()
    timer.timeout.connect(lambda: server.pump(max_items=8))
    timer.start(PUMP_INTERVAL_MS)
    _State.server, _State.timer = server, timer
    return server


def stop() -> None:
    if _State.timer is not None:
        _State.timer.stop()
        _State.timer = None
    server = _State.server
    if server is not None:
        server.stop()
        if isinstance(server.host, FreeCADHost):
            server.host.close()
        _State.server = None
