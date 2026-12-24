# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""FreeCAD host adapter (X1): maps FreeCAD documents onto the bridge contract.

FreeCAD owns its documents. Mutations run as FreeCAD transactions (one undo entry each, named after the bridge
operation), are recomputed and validated before commit, and are aborted when the rebuild fails, so the user's
model
is never left half-changed. Documents are always resolved by their Uid, never by "the active document".

FreeCAD stores lengths in mm and sketch angles in radians; spreadsheet angle quantities are degrees and are
converted here, once.
"""

from __future__ import annotations

import hashlib
import math
import os
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import FreeCAD as App  # type: ignore[import-not-found]

from . import assembly, pages
from .drawing import check_drawing, create_drawing, export_page
from .wire import BridgeFailure
from .writer import create_part

DIMENSIONAL = {
    "Distance": ("distance", "mm"),
    "DistanceX": ("horizontalDistance", "mm"),
    "DistanceY": ("verticalDistance", "mm"),
    "Radius": ("radius", "mm"),
    "Diameter": ("diameter", "mm"),
    "Angle": ("angle", "rad"),
}
GEOMETRIC = {
    "Coincident": "coincident",
    "Horizontal": "horizontal",
    "Vertical": "vertical",
    "Parallel": "parallel",
    "Perpendicular": "perpendicular",
    "Tangent": "tangent",
    "Equal": "equal",
    "PointOnObject": "pointOnObject",
    "Symmetric": "symmetric",
    "Block": "fix",
}
EXTRUDES = {"PartDesign::Pad": "add", "PartDesign::Pocket": "cut"}
# Feature properties that are parameters, with their bridge unit (radians travel, FreeCAD holds degrees).
PROPERTY_PARAMS: dict[str, tuple[tuple[str, str], ...]] = {
    "PartDesign::Pad": (("Length", "mm"),),
    "PartDesign::Pocket": (("Length", "mm"),),
    "PartDesign::Revolution": (("Angle", "rad"),),
    "PartDesign::Groove": (("Angle", "rad"),),
    "PartDesign::LinearPattern": (("Offset", "mm"), ("Occurrences", "1")),
    "PartDesign::Fillet": (("Radius", "mm"),),
    "PartDesign::Chamfer": (("Size", "mm"),),
}
STRUCTURAL = {
    "App::Origin",
    "App::Line",
    "App::Plane",
    "App::Point",
    "PartDesign::Body",
    "Spreadsheet::Sheet",
}
# Property changes that do not change the model a user would review: display state and derived results.
IGNORED_PROPERTIES = {
    "Visibility",
    "Label2",
    "Shape",
    "InternalShape",
    "FullyConstrained",
    "AddSubShape",
    "SuppressedShape",
}
TRANSACTION_PREFIX = "TextoCAD "

CAPABILITIES = [
    "session.list",
    "doc.describe",
    "selection.describe",
    "params.query",
    "hierarchy.read",
    "revision.get",
    "change.apply",
    "validate",
    "undo",
    "snapshot.export",
    "drawing.check",
]


class _RevisionObserver:
    """Counts model changes per document: from the bridge, the user, a macro or an undo."""

    def __init__(self, host: FreeCADHost) -> None:
        self._host = host

    def _bump_doc(self, doc: Any) -> None:
        self._host.bump(doc)

    def slotCreatedObject(self, obj: Any) -> None:
        self._bump_doc(obj.Document)

    def slotDeletedObject(self, obj: Any) -> None:
        self._bump_doc(obj.Document)

    def slotChangedObject(self, obj: Any, prop: str) -> None:
        if prop not in IGNORED_PROPERTIES:
            self._bump_doc(obj.Document)

    def slotUndoDocument(self, doc: Any) -> None:
        self._bump_doc(doc)

    def slotRedoDocument(self, doc: Any) -> None:
        self._bump_doc(doc)

    def slotFinishSaveDocument(self, doc: Any, filename: str) -> None:
        self._host.saved(doc, filename)


def _quantity_literal(text: str) -> bool:
    try:
        App.Units.Quantity(text)
        return True
    except Exception:  # noqa: BLE001 (FreeCAD raises its own parser error types)
        return False


class FreeCADHost:
    kind = "freecad"

    def __init__(self, log: Any = None) -> None:
        self.version = ".".join(App.Version()[:3]) + f" ({App.Version()[3]})"
        self.session_id = f"freecad-{os.getpid()}-{secrets.token_hex(4)}"
        self._epoch = secrets.token_hex(3)
        self._hierarchy_cache: tuple[str, str, dict[str, Any]] | None = None
        self._counters: dict[str, int] = {}
        self._saved_at: dict[str, int] = {}
        self._log = log
        self._observer = _RevisionObserver(self)
        App.addDocumentObserver(self._observer)
        self._scratch = Path(tempfile.mkdtemp(prefix="textocad-bridge-"))
        # The document each createPart made, by operation: undo closes it and removes its file.
        self._created: dict[str, tuple[str, Path]] = {}

    def close(self) -> None:
        App.removeDocumentObserver(self._observer)
        shutil.rmtree(self._scratch, ignore_errors=True)

    def log(self, message: str) -> None:
        if self._log is not None:
            self._log(message)
        else:
            App.Console.PrintMessage(message + "\n")

    def capabilities(self) -> list[str]:
        return list(CAPABILITIES)

    # -- revisions and documents
    # -------------------------------------------------------------------------------

    def bump(self, doc: Any) -> None:
        uid = str(doc.Uid)
        self._counters[uid] = self._counters.get(uid, 0) + 1

    def saved(self, doc: Any, filename: str) -> None:
        # A save to the document's own file clears "modified"; a copy written elsewhere (an export) does not.
        if doc.FileName and Path(filename).resolve() == Path(str(doc.FileName)).resolve():
            uid = str(doc.Uid)
            self._saved_at[uid] = self._counters.get(uid, 0)

    def _revision_of(self, doc: Any) -> str:
        uid = str(doc.Uid)
        return f"{uid[:8]}.{self._epoch}.{self._counters.get(uid, 0)}"

    def revision(self, document: dict[str, Any]) -> str:
        return self._revision_of(self._doc(document))

    def _doc(self, ref: Any) -> Any:
        if not isinstance(ref, dict) or not isinstance(ref.get("id"), str):
            raise BridgeFailure("BAD_REQUEST", "a document reference needs an id")
        for doc in App.listDocuments().values():
            if str(doc.Uid) == ref["id"]:
                return doc
        raise BridgeFailure(
            "DOCUMENT_NOT_FOUND",
            f"the document {ref.get('name') or ref['id']} is not open any more; nothing was changed",
        )

    @staticmethod
    def _ref(doc: Any) -> dict[str, Any]:
        ref: dict[str, Any] = {"id": str(doc.Uid), "name": str(doc.Name)}
        if doc.FileName:
            ref["path"] = str(doc.FileName)
        return ref

    def _info(self, doc: Any) -> dict[str, Any]:
        active = App.ActiveDocument
        return {
            "document": self._ref(doc),
            "label": str(doc.Label),
            "active": active is not None and str(active.Uid) == str(doc.Uid),
            "revision": self._revision_of(doc),
            "modified": self._modified(doc),
            "readOnly": bool(doc.FileName) and not os.access(doc.FileName, os.W_OK),
            "configuration": None,
            "objects": len(doc.Objects),
        }

    def _modified(self, doc: Any) -> bool:
        if App.GuiUp:
            import FreeCADGui as Gui  # type: ignore[import-not-found]

            gui_doc = Gui.getDocument(doc.Name)
            if gui_doc is not None:
                return bool(gui_doc.Modified)
        # Headless FreeCAD keeps no modified flag; report any change since the last save (or since the adapter
        # attached, when it was not saved since).
        uid = str(doc.Uid)
        return self._counters.get(uid, 0) != self._saved_at.get(uid, 0)

    # -- dispatch
    # ----------------------------------------------------------------------------------------------

    def handle(
        self, method: str, params: dict[str, Any], attachment: bytes | None = None
    ) -> tuple[dict[str, Any], bytes | None]:
        if method == "session.list":
            return {
                "sessions": [
                    {
                        "session": self.session_id,
                        "host": self.kind,
                        "hostVersion": self.version,
                        "pid": os.getpid(),
                        "documents": len(App.listDocuments()),
                    }
                ]
            }, None
        if method == "doc.describe":
            if params.get("document") is not None:
                return {"documents": [self._info(self._doc(params["document"]))]}, None
            return {"documents": [self._info(doc) for doc in App.listDocuments().values()]}, None
        if method == "selection.describe":
            return self._selection(), None
        if method == "params.query":
            doc = self._doc(params.get("document"))
            return {"revision": self._revision_of(doc), "params": [p for p, _ in self._params(doc)]}, None
        if method == "hierarchy.read":
            return self._hierarchy_request(params), None
        if method == "change.apply":
            return self._change(params, attachment), None
        if method == "validate":
            doc = self._doc(params.get("document"))
            if params.get("recompute"):
                doc.recompute()
            return self._validate(doc), None
        if method == "undo":
            return self._undo(params), None
        if method == "snapshot.export":
            return self._export(params)
        if method == "drawing.check":
            doc = self._doc(params.get("document"))
            return check_drawing(self, doc, rebuild=bool(params.get("rebuild"))), None
        raise BridgeFailure("UNSUPPORTED", f"{method} is not implemented by the FreeCAD adapter")

    # -- selection
    # ---------------------------------------------------------------------------------------------

    def _selection(self) -> dict[str, Any]:
        if not App.GuiUp:
            return {"document": None, "items": []}
        import FreeCADGui as Gui  # type: ignore[import-not-found]

        items = []
        document = None
        for entry in Gui.Selection.getSelectionEx():
            obj = entry.Object
            document = self._ref(obj.Document)
            items.append(
                {
                    "object": str(obj.Name),
                    "label": str(obj.Label),
                    "type": str(obj.TypeId),
                    "subElements": [str(name) for name in entry.SubElementNames],
                }
            )
        return {"document": document, "items": items}

    # -- parameters
    # --------------------------------------------------------------------------------------------

    @staticmethod
    def _expressions(obj: Any) -> dict[str, str]:
        return {str(path): str(expr) for path, expr in getattr(obj, "ExpressionEngine", [])}

    @staticmethod
    def _suppressed_users(holder: Any) -> list[str]:
        """Labels of the suppressed features that hold a value or use it (its holder, or every feature that
        depends on the holder when all of them are suppressed): a change there would not reach any solid."""
        if bool(getattr(holder, "Suppressed", False)):
            return [str(holder.Label)]
        users = [obj for obj in holder.InList if hasattr(obj, "Suppressed")]
        if users and all(bool(obj.Suppressed) for obj in users):
            return sorted(str(obj.Label) for obj in users)
        return []

    def _params(self, doc: Any) -> list[tuple[dict[str, Any], Any]]:  # noqa: PLR0912 (a branch per type)
        """(BridgeParam, the object that holds it) for every named dimension and parameter."""
        out: list[tuple[dict[str, Any], Any]] = []
        for obj in doc.Objects:
            type_id = str(obj.TypeId)
            if type_id == "Sketcher::SketchObject":
                expressions = self._expressions(obj)
                for constraint in obj.Constraints:
                    if not constraint.Name or constraint.Type not in DIMENSIONAL:
                        continue
                    _kind, unit = DIMENSIONAL[constraint.Type]
                    expression = expressions.get(f".Constraints.{constraint.Name}")
                    driven = expression is not None or not constraint.Driving
                    out.append(
                        (
                            {
                                "name": f"{obj.Name}.{constraint.Name}",
                                "label": f"{obj.Label}: {constraint.Name}",
                                "target": {
                                    "kind": "sketchConstraint",
                                    "object": str(obj.Name),
                                    "constraint": constraint.Name,
                                },
                                "value": float(constraint.Value),
                                "unit": unit,
                                "expression": expression,
                                "driven": driven,
                                "editable": not driven,
                            },
                            obj,
                        )
                    )
            elif type_id == "Spreadsheet::Sheet":
                for cell in obj.getUsedCells():
                    alias = obj.getAlias(cell)
                    if not alias:
                        continue
                    value = obj.get(alias)
                    contents = str(obj.getContents(cell))
                    unit = "1"
                    number: float
                    if hasattr(value, "Unit"):
                        if value.Unit == App.Units.Angle:
                            unit, number = "rad", math.radians(float(value.Value))
                        elif value.Unit == App.Units.Length:
                            unit, number = "mm", float(value.Value)
                        else:
                            number = float(value.Value)
                    elif isinstance(value, (int, float)):
                        number = float(value)
                    else:
                        continue
                    formula = contents.startswith("=") and not _quantity_literal(contents[1:])
                    out.append(
                        (
                            {
                                "name": f"{obj.Name}.{alias}",
                                "label": f"{obj.Label}: {alias}",
                                "target": {
                                    "kind": "spreadsheetAlias",
                                    "object": str(obj.Name),
                                    "alias": alias,
                                },
                                "value": number,
                                "unit": unit,
                                "expression": contents[1:] if formula else None,
                                "driven": formula,
                                "editable": not formula,
                            },
                            obj,
                        )
                    )
            elif type_id in PROPERTY_PARAMS:
                expressions = self._expressions(obj)
                for prop, unit in PROPERTY_PARAMS[type_id]:
                    if prop == "Offset" and getattr(obj, "Mode", "Spacing") != "Spacing":
                        continue  # An extent pattern's Offset does nothing.
                    held = getattr(obj, prop)
                    number = float(held.Value if hasattr(held, "Value") else held)
                    expression = expressions.get(prop)
                    out.append(
                        (
                            {
                                "name": f"{obj.Name}.{prop}",
                                "label": f"{obj.Label}: {prop}",
                                "target": {"kind": "property", "object": str(obj.Name), "property": prop},
                                "value": math.radians(number) if unit == "rad" else number,
                                "unit": unit,
                                "expression": expression,
                                "driven": expression is not None,
                                "editable": expression is None,
                            },
                            obj,
                        )
                    )
        return out

    # -- hierarchy
    # ---------------------------------------------------------------------------------------------

    def _hierarchy_read(self, doc: Any) -> dict[str, Any]:
        tree: dict[str, Any] = {"revision": self._revision_of(doc), "features": self._hierarchy(doc)}
        # An assembly adds its occurrences at every depth and its joints as mates.
        structure = assembly.read(doc)
        if structure is not None:
            tree.update(structure)
        return tree

    def _hierarchy_request(self, params: dict[str, Any]) -> dict[str, Any]:
        # Whole unless a page is asked for (contract 0.2), so a 0.1 client gets the 0.1 reply.
        doc = self._doc(params.get("document"))
        if params.get("page") is None:
            return self._hierarchy_read(doc)
        return self._hierarchy_page(doc, params["page"])

    def _hierarchy_page(self, doc: Any, page: Any) -> dict[str, Any]:
        # The whole answer is read once, on the first page, and kept for the pages after it while the
        # document keeps its revision; a later page of another revision is refused, so pages never mix.
        current = self._revision_of(doc)
        cursor, _ = pages.page_request(page)
        if cursor is not None and pages.parse_cursor(cursor)[1] != current:
            raise BridgeFailure("STALE_REVISION", "the document changed since the first page; read it again")
        cached = self._hierarchy_cache
        if cursor is None or cached is None or cached[0] != str(doc.Uid) or cached[1] != current:
            whole = self._hierarchy_read(doc)
            self._hierarchy_cache = (str(doc.Uid), current, whole)
        else:
            whole = cached[2]
        return pages.cut(whole, page, current)

    def _hierarchy(self, doc: Any) -> list[dict[str, Any]]:
        params = {p["name"] for p, _ in self._params(doc)}
        features: list[dict[str, Any]] = []
        ordered = self._dependency_order(doc)
        for obj in ordered:
            type_id = str(obj.TypeId)
            if type_id in STRUCTURAL or assembly.is_assembly_object(obj):
                continue
            if type_id == "Sketcher::SketchObject":
                features.append(self._sketch(obj))
            elif type_id in EXTRUDES:
                profile = obj.Profile[0] if isinstance(obj.Profile, tuple) else obj.Profile
                length_param = f"{obj.Name}.Length"
                features.append(
                    {
                        "kind": "extrude",
                        "id": str(obj.Name),
                        "label": str(obj.Label),
                        "operation": EXTRUDES[type_id],
                        "profile": str(profile.Name) if profile is not None else "",
                        "length": float(obj.Length.Value),
                        "lengthParam": length_param if length_param in params else None,
                        "midplane": bool(getattr(obj, "Midplane", False)),
                        "reversed": bool(getattr(obj, "Reversed", False)),
                    }
                )
            else:
                features.append(
                    {"kind": "other", "id": str(obj.Name), "label": str(obj.Label), "type": type_id}
                )
        return features

    @staticmethod
    def _dependency_order(doc: Any) -> list[Any]:
        """Objects after everything they depend on (iterative depth-first over OutList)."""
        seen: set[str] = set()
        out: list[Any] = []
        for root in doc.Objects:
            if root.Name in seen:
                continue
            stack: list[tuple[Any, bool]] = [(root, False)]
            while stack:
                obj, expanded = stack.pop()
                if expanded:
                    out.append(obj)
                    continue
                if obj.Name in seen:
                    continue
                seen.add(obj.Name)
                stack.append((obj, True))
                for dep in reversed(obj.OutList):
                    if dep.Document is doc and dep.Name not in seen:
                        stack.append((dep, False))
        return out

    def _sketch(self, sketch: Any) -> dict[str, Any]:
        matrix = sketch.getGlobalPlacement().toMatrix()
        placement = [float(matrix.A[i]) for i in range(16)]
        geometry: list[dict[str, Any]] = []
        for index, curve in enumerate(sketch.Geometry):
            construction = bool(sketch.getConstruction(index))
            kind = type(curve).__name__
            if kind == "LineSegment":
                geometry.append(
                    {
                        "kind": "line",
                        "index": index,
                        "start": [curve.StartPoint.x, curve.StartPoint.y],
                        "end": [curve.EndPoint.x, curve.EndPoint.y],
                        "construction": construction,
                    }
                )
            elif kind == "Circle":
                geometry.append(
                    {
                        "kind": "circle",
                        "index": index,
                        "center": [curve.Center.x, curve.Center.y],
                        "radius": curve.Radius,
                        "construction": construction,
                    }
                )
            elif kind == "ArcOfCircle":
                geometry.append(
                    {
                        "kind": "arc",
                        "index": index,
                        "center": [curve.Center.x, curve.Center.y],
                        "radius": curve.Radius,
                        "startAngle": curve.FirstParameter,
                        "endAngle": curve.LastParameter,
                        "construction": construction,
                    }
                )
            else:
                geometry.append({"kind": "other", "index": index, "type": kind, "construction": construction})
        constraints = []
        for index, constraint in enumerate(sketch.Constraints):
            refs = []
            for geo, pos in (
                (constraint.First, constraint.FirstPos),
                (constraint.Second, constraint.SecondPos),
                (constraint.Third, constraint.ThirdPos),
            ):
                if geo != -2000:  # FreeCAD's "unused" geometry index
                    refs.append({"geometry": int(geo), "pos": int(pos)})
            dimensional = DIMENSIONAL.get(constraint.Type)
            constraints.append(
                {
                    "index": index,
                    "name": str(constraint.Name),
                    "kind": dimensional[0]
                    if dimensional
                    else GEOMETRIC.get(constraint.Type, str(constraint.Type)),
                    "refs": refs,
                    "value": float(constraint.Value) if dimensional else None,
                    "unit": dimensional[1] if dimensional else None,
                    "driving": bool(constraint.Driving),
                }
            )
        return {
            "kind": "sketch",
            "id": str(sketch.Name),
            "label": str(sketch.Label),
            "placement": placement,
            "geometry": geometry,
            "constraints": constraints,
        }

    # -- mutation
    # ----------------------------------------------------------------------------------------------

    def _check_target(self, param: dict[str, Any], holder: Any, value: dict[str, Any]) -> None:
        """Refuse a change FreeCAD cannot take as asked: driven, suppressed, wrong unit or value."""
        if param["driven"]:
            raise BridgeFailure(
                "EXPRESSION_DRIVEN",
                f"{param['label']} is driven by {param['expression'] or 'a reference'}; "
                "change its source instead",
            )
        suppressed = self._suppressed_users(holder)
        if suppressed:
            raise BridgeFailure(
                "VALIDATION_FAILED",
                f"{', '.join(suppressed)} is suppressed in FreeCAD, so {param['label']} would not "
                "reach the solid; unsuppress it there or keep the change in TextoCAD. Nothing was changed",
            )
        if value.get("unit") != param["unit"]:
            raise BridgeFailure(
                "BAD_REQUEST", f"{param['label']} is in {param['unit']}, not {value.get('unit')}"
            )
        if not isinstance(value.get("value"), (int, float)) or not math.isfinite(value["value"]):
            raise BridgeFailure("BAD_REQUEST", f"{param['label']} needs a finite number")

    def _change(self, envelope: dict[str, Any], attachment: bytes | None) -> dict[str, Any]:
        if envelope.get("action") == "createPart":
            return self._create_part(envelope, attachment)
        if envelope.get("action") == "createDrawing":
            return self._create_drawing(envelope)
        if envelope.get("action") != "setValues":
            raise BridgeFailure("UNSUPPORTED", f"the FreeCAD adapter does not {envelope.get('action')} yet")
        return self._apply(envelope)

    def _create_part(self, envelope: dict[str, Any], attachment: bytes | None) -> dict[str, Any]:
        anchor = self._doc(envelope.get("document"))
        current = self._revision_of(anchor)
        if envelope.get("baseRevision") != current:
            raise BridgeFailure(
                "STALE_REVISION",
                f"the document changed since the change was planned (now {current}); query it again",
            )
        reply, doc, path = create_part(self, anchor, envelope, attachment)
        self._created[str(envelope["opId"])] = (str(doc.Name), path)
        return reply

    def _create_drawing(self, envelope: dict[str, Any]) -> dict[str, Any]:
        doc = self._doc(envelope.get("document"))
        current = self._revision_of(doc)
        if envelope.get("baseRevision") != current:
            raise BridgeFailure(
                "STALE_REVISION",
                f"the document changed since the change was planned (now {current}); query it again",
            )
        return create_drawing(self, doc, envelope)

    def _apply(self, envelope: dict[str, Any]) -> dict[str, Any]:
        doc = self._doc(envelope.get("document"))
        if envelope.get("configuration") not in (None, ""):
            raise BridgeFailure("TARGET_NOT_FOUND", "FreeCAD documents have no configurations")
        current = self._revision_of(doc)
        if envelope.get("baseRevision") != current:
            raise BridgeFailure(
                "STALE_REVISION",
                f"the document changed since the change was planned (now {current}); query it again",
            )
        params = self._params(doc)
        by_target = {repr(sorted(p["target"].items())): (p, holder) for p, holder in params}
        resolved: list[tuple[dict[str, Any], Any, dict[str, Any]]] = []
        for target, value in zip(envelope["targets"], envelope["values"], strict=True):
            found = by_target.get(repr(sorted(target.items())))
            if found is None:
                raise BridgeFailure("TARGET_NOT_FOUND", f"{value.get('name')} is not in {doc.Label}")
            param, holder = found
            self._check_target(param, holder, value)
            resolved.append((param, holder, value))

        diagnostics: list[dict[str, Any]] = []
        if doc.UndoMode == 0:
            doc.UndoMode = 1
            diagnostics.append(
                {"severity": "info", "code": "UNDO_ENABLED", "message": "Turned on undo for this document."}
            )
        label = f"{TRANSACTION_PREFIX}{envelope['opId']}"
        volumes_before = {obj.Name: float(obj.Shape.Volume) for obj in self._solid_holders(doc)}
        started = time.perf_counter()
        doc.openTransaction(label)
        try:
            for param, holder, value in resolved:
                self._set(param, holder, float(value["value"]))
            doc.recompute()
            problems = self._problems(doc) + self._collapsed(doc, volumes_before)
            if problems:
                raise BridgeFailure("VALIDATION_FAILED", "; ".join(d["message"] for d in problems))
        except BridgeFailure:
            doc.abortTransaction()
            doc.recompute()
            raise
        except Exception as error:
            doc.abortTransaction()
            doc.recompute()
            raise BridgeFailure("VALIDATION_FAILED", f"FreeCAD refused the change: {error}") from error
        doc.commitTransaction()
        elapsed = (time.perf_counter() - started) * 1000
        diagnostics.append(
            {"severity": "info", "code": "REBUILT", "message": f"Recomputed {doc.Label} in {elapsed:.1f} ms."}
        )
        return {"appliedRevision": self._revision_of(doc), "undoLabel": label, "diagnostics": diagnostics}

    @staticmethod
    def _set(param: dict[str, Any], holder: Any, value: float) -> None:
        target = param["target"]
        unit = param["unit"]
        if target["kind"] == "sketchConstraint":
            quantity = App.Units.Quantity(f"{value!r} {'rad' if unit == 'rad' else 'mm'}")
            holder.setDatum(target["constraint"], quantity)
        elif target["kind"] == "spreadsheetAlias":
            cell = holder.getCellFromAlias(target["alias"])
            if unit == "mm":
                holder.set(cell, f"{value!r} mm")
            elif unit == "rad":
                holder.set(cell, f"{math.degrees(value)!r} deg")
            else:
                holder.set(cell, repr(value))
            holder.recompute()
        elif target["kind"] == "property":
            if unit == "rad":
                setattr(holder, target["property"], math.degrees(value))
            elif unit == "1":
                setattr(holder, target["property"], round(value))
            else:
                setattr(holder, target["property"], value)
        else:
            raise BridgeFailure("TARGET_NOT_FOUND", f"FreeCAD has no {target['kind']} targets")

    @staticmethod
    def _collapsed(doc: Any, volumes_before: dict[str, float]) -> list[dict[str, Any]]:
        """FreeCAD can report "Up-to-date" for a solid that degenerated to nothing; catch it geometrically."""
        problems = []
        for name, before in volumes_before.items():
            obj = doc.getObject(name)
            shape = getattr(obj, "Shape", None)
            if (
                shape is None
                or shape.isNull()
                or not shape.isValid()
                or shape.Volume <= max(1e-6, before * 1e-9)
            ):
                problems.append(
                    {
                        "severity": "error",
                        "code": "SOLID_COLLAPSED",
                        "message": f"{obj.Label if obj else name} would lose its solid "
                        f"(volume {before:.6g} mm^3 to "
                        f"{0.0 if shape is None or shape.isNull() else shape.Volume:.3g})",
                        "object": name,
                    }
                )
        return problems

    @staticmethod
    def _problems(doc: Any) -> list[dict[str, Any]]:
        problems = []
        for obj in doc.Objects:
            state = list(getattr(obj, "State", []))
            if "Invalid" in state or "Error" in state or not obj.isValid():
                status = obj.getStatusString() if hasattr(obj, "getStatusString") else ""
                problems.append(
                    {
                        "severity": "error",
                        "code": "REBUILD_FAILED",
                        "message": f"{obj.Label}: {status or 'does not rebuild'}",
                        "object": str(obj.Name),
                    }
                )
        return problems

    def _undo(self, params: dict[str, Any]) -> dict[str, Any]:
        made = self._created.pop(str(params.get("opId")), None)
        if made is not None:
            # Undo of a created part: close it and remove the file it wrote, as if it had never been made.
            name, path = made
            if name in App.listDocuments():
                App.closeDocument(name)
            path.unlink(missing_ok=True)
            return {"revision": "closed", "undone": str(params.get("opId"))}
        doc = self._doc(params.get("document"))
        label = f"{TRANSACTION_PREFIX}{params.get('opId')}"
        names = list(doc.UndoNames)
        if not names or names[0] != label:
            raise BridgeFailure(
                "UNDO_NOT_TOP",
                "something else was done in FreeCAD after this change; "
                "undo it there so no later work is lost",
            )
        doc.undo()
        doc.recompute()
        return {"revision": self._revision_of(doc), "undone": str(params.get("opId"))}

    # -- validation and export
    # ---------------------------------------------------------------------------------

    def _solid_holders(self, doc: Any) -> list[Any]:
        holders = []
        for obj in doc.Objects:
            type_id = str(obj.TypeId)
            if type_id == "PartDesign::Body" or (
                obj.isDerivedFrom("Part::Feature")
                and not type_id.startswith("PartDesign::")
                and not type_id.startswith("Sketcher::")
                # A TechDraw view of an object does not make it part of another.
                and not [o for o in obj.InList if not str(o.TypeId).startswith("TechDraw::")]
            ):
                holders.append(obj)
        return [
            obj for obj in holders if hasattr(obj, "Shape") and not obj.Shape.isNull() and obj.Shape.Solids
        ]

    @staticmethod
    def _centroid(shape: Any) -> list[float] | None:
        """Volume-weighted centre of the shape's solids, document coordinates (mm); None without volume."""
        parts = [(float(s.Volume), s.CenterOfMass) for s in shape.Solids]
        total = sum(volume for volume, _ in parts)
        if total <= 0:
            return None
        return [sum(volume * float(c[i]) for volume, c in parts) / total for i in range(3)]

    def _validate(self, doc: Any) -> dict[str, Any]:
        problems = self._problems(doc)
        solids = []
        for obj in self._solid_holders(doc):
            shape = obj.Shape
            valid = bool(shape.isValid())
            if not valid:
                problems.append(
                    {
                        "severity": "error",
                        "code": "INVALID_SHAPE",
                        "message": f"{obj.Label} has an invalid shape",
                        "object": str(obj.Name),
                    }
                )
            solid: dict[str, Any] = {
                "object": str(obj.Name),
                "label": str(obj.Label),
                "volume": float(shape.Volume),
                "area": float(shape.Area),
                "valid": valid,
            }
            centroid = self._centroid(shape)
            if centroid is not None:
                solid["centroid"] = centroid
            solids.append(solid)
        return {
            "revision": self._revision_of(doc),
            "valid": not problems,
            "diagnostics": problems,
            "solids": solids,
        }

    def _export(self, params: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
        doc = self._doc(params.get("document"))
        fmt = params.get("format")
        folder = Path(tempfile.mkdtemp(dir=self._scratch))
        try:
            if fmt == "step":
                import Import  # type: ignore[import-not-found]

                # An assembly goes with its product structure (each part once, placed by its occurrences).
                holders = assembly.export_roots(doc) or self._solid_holders(doc)
                if not holders:
                    raise BridgeFailure("VALIDATION_FAILED", f"{doc.Label} has no solid to export")
                path = folder / f"{doc.Name}.step"
                Import.export(holders, str(path))
                media = "model/step"
            elif fmt == "native":
                path = folder / f"{doc.Name}.FCStd"
                doc.saveCopy(str(path))
                media = "application/vnd.freecad.fcstd"
            elif fmt in ("dxf", "pdf"):
                path, media = export_page(doc, fmt, folder)
            else:
                raise BridgeFailure("BAD_REQUEST", "format must be step, native, dxf or pdf")
            data = path.read_bytes()
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        return (
            {
                "revision": self._revision_of(doc),
                "format": fmt,
                "fileName": path.name,
                "mediaType": media,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            },
            data,
        )
