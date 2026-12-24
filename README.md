# TextoCAD Bridge for FreeCAD

A small FreeCAD workbench that connects an open FreeCAD to the [TextoCAD](https://textocad.com) desktop app on the
same computer. TextoCAD can then read a document's parameters and features, propose dimension changes that you review,
write parts and drawings as native FreeCAD objects, and take the result as STEP.

FreeCAD keeps its own document and history. Every change arrives as one FreeCAD transaction, so one Undo takes it back.

## What it needs

- Windows, FreeCAD 1.0 or later. It is tested on FreeCAD 1.1.
- The TextoCAD desktop app. The bridge does nothing by itself. TextoCAD is a separate commercial product and is not
  covered by this licence.

It does not work on Linux or macOS yet: the connection uses a Windows named pipe.

## Install

Copy this folder into FreeCAD's `Mod` folder as `TextoCADBridge` (for FreeCAD 1.1 that is
`%APPDATA%\FreeCAD\v1-1\Mod\TextoCADBridge`) and start FreeCAD. To remove it, close FreeCAD and delete the folder.

## Use

1. Choose the **TextoCAD** workbench and click **Connect to TextoCAD**. FreeCAD shows a pairing code.
2. Type the code in TextoCAD. It works once and expires after 10 minutes.
3. **Disconnect TextoCAD** ends the connection; closing FreeCAD does too.

## Security and privacy

- Nothing listens until you click Connect. Nothing runs or connects when FreeCAD starts.
- The connection is a named pipe on this computer that only your Windows user can open. There is no network port, and
  this workbench sends nothing over the network.
- Apart from the greeting and the pairing itself, every request needs the session that the pairing code opened. A
  session ends after 8 hours.
- Requests are typed operations from a fixed list (`textocad_bridge/contract.schema.json`). No code is sent, and none is
  run from a request.
- While connected, TextoCAD can read the documents open in FreeCAD. What TextoCAD does with them is described in its
  own [privacy policy](https://textocad.com/privacy).
- While it listens, a file without secrets in `%LOCALAPPDATA%\TextoCAD\bridge\hosts` tells TextoCAD where the pipe is.

Report a security problem to opensource@textocad.com, not in a public issue.

## Licence

LGPL-2.1-or-later, see `LICENSE`. The name TextoCAD and its logo (`textocad_bridge/resources/textocad.png`) are not
covered by it: you may pass the logo on unchanged with this workbench. This is not an official FreeCAD project.
