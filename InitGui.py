# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
# TextoCAD bridge (X1): a small workbench with Connect, Show pairing code and Disconnect.
import FreeCAD
import FreeCADGui


class _Connect:
    def GetResources(self):
        return {
            "MenuText": "Connect to TextoCAD",
            "ToolTip": "Listen for TextoCAD on a private per-user pipe",
        }

    def Activated(self):
        import sys

        from PySide import QtGui

        if sys.platform != "win32":
            QtGui.QMessageBox.information(
                None,
                "TextoCAD",
                "This version of the TextoCAD bridge works on Windows only.",
            )
            return
        from textocad_bridge import gui

        server = gui.start()
        QtGui.QMessageBox.information(
            None,
            "TextoCAD",
            f"Type this code in TextoCAD to pair:\n\n{server.pairing_code}\n\n"
            "It works once and expires in 10 minutes.",
        )

    def IsActive(self):
        return True


class _ShowCode:
    def GetResources(self):
        return {"MenuText": "New pairing code", "ToolTip": "Show a new one-time code for TextoCAD"}

    def Activated(self):
        from PySide import QtGui
        from textocad_bridge import gui

        server = gui.running()
        if server is not None:
            QtGui.QMessageBox.information(None, "TextoCAD", f"Pairing code:\n\n{server.new_pairing_code()}")

    def IsActive(self):
        from textocad_bridge import gui

        return gui.running() is not None


class _Disconnect:
    def GetResources(self):
        return {"MenuText": "Disconnect TextoCAD", "ToolTip": "Stop listening and end every TextoCAD session"}

    def Activated(self):
        from textocad_bridge import gui

        gui.stop()

    def IsActive(self):
        from textocad_bridge import gui

        return gui.running() is not None


FreeCADGui.addCommand("TextoCAD_Connect", _Connect())
FreeCADGui.addCommand("TextoCAD_NewCode", _ShowCode())
FreeCADGui.addCommand("TextoCAD_Disconnect", _Disconnect())


class TextoCADWorkbench(FreeCADGui.Workbench):
    MenuText = "TextoCAD"
    ToolTip = "Connect this FreeCAD to TextoCAD"

    def __init__(self):
        from pathlib import Path

        import textocad_bridge

        # FreeCAD runs this file without a __file__, so the icon is found from the package.
        self.__class__.Icon = str(Path(textocad_bridge.__file__).parent / "resources" / "textocad.png")

    def Initialize(self):
        commands = ["TextoCAD_Connect", "TextoCAD_NewCode", "TextoCAD_Disconnect"]
        self.appendToolbar("TextoCAD", commands)
        self.appendMenu("TextoCAD", commands)

    def GetClassName(self):
        return "Gui::PythonWorkbench"


FreeCADGui.addWorkbench(TextoCADWorkbench())
FreeCAD.Console.PrintLog("TextoCAD bridge workbench loaded\n")
