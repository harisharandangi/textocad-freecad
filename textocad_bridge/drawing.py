# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""Drawings in FreeCAD (X1, brief 7B): the createDrawing mutation and drawing.check, on TechDraw.

A drawing is a TechDraw page in the model's own document (where FreeCAD keeps a model's drawings), on the
ISO A3 template: a third-angle projection group of the standard views, an isometric view, and dimensions.
TechDraw cannot import a model's dimensions, so "model" dimensions are reference dimensions measured from the
views: each view's overall width and height, every hole size (one diameter per size, with its count) and the
spacing of equal holes in a row or a column. They follow the model on every recompute but do not drive it.
TechDraw has no hole table (holes are called out instead) and no BOM of a part. Title block properties are
the template's editable texts: copies of the plan's values, not linked to the document. Pages export as DXF
without the window (``TechDraw.writeDXFPage``); a PDF needs FreeCAD's window (``TechDrawGui``).
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import FreeCAD as App  # type: ignore[import-not-found]

from .wire import BridgeFailure
from .writer import PART_NAME

if TYPE_CHECKING:
    from .freecad_host import FreeCADHost

TEMPLATE = (
    Path(App.getResourceDir()) / "Mod" / "TechDraw" / "Templates" / "ISO" / "A3_Landscape_ISO5457_minimal.svg"
)
# Plan property (lower case, no spaces) -> the ISO template's editable text.
TITLE_FIELDS = {
    "title": "title",
    "partno": "drawing_number",
    "partnumber": "drawing_number",
    "drawingnumber": "drawing_number",
    "material": "part_material",
    "drawnby": "creator",
    "creator": "creator",
    "approvedby": "approval_person",
    "revision": "revision_index",
    "documenttype": "document_type",
}
# Standard scales, largest first: the views use the largest that keeps the part within 120 mm of paper.
SCALES = (2.0, 1.0, 0.5, 0.2, 0.1, 0.05, 0.02, 0.01)
PROJECTIONS = {"front": "Front", "top": "Top", "right": "Right"}
EPS = 1e-6


def _scale(sources: list[Any]) -> float:
    box = sources[0].Shape.BoundBox
    for obj in sources[1:]:
        box.add(obj.Shape.BoundBox)
    size = max(box.XLength, box.YLength, box.ZLength)
    return next((s for s in SCALES if size * s <= 120.0), SCALES[-1])


def _dimension(doc: Any, page: Any, view: Any, kind: str, refs: list[str], *, fmt: str | None = None) -> Any:
    dim = doc.addObject("TechDraw::DrawViewDimension", "Dimension")
    dim.Type = kind
    dim.References2D = [(view, ref) for ref in refs]
    if fmt is not None:
        dim.FormatSpec = fmt
    page.addView(dim)
    return dim


def _vertex(view: Any, point: Any) -> int | None:
    for index, vertex in enumerate(view.getVisibleVertexes()):
        if (vertex - point).Length < EPS:
            return index
    return None


def _measure_view(doc: Any, page: Any, view: Any, *, holes: bool) -> tuple[int, int]:
    """Reference dimensions of one view: overall size, hole sizes (with counts) and equal-hole spacing."""
    edges = view.getVisibleEdges()
    lines = [(i, e) for i, e in enumerate(edges) if type(e.Curve).__name__ in ("Line", "LineSegment")]
    circles = [(i, e) for i, e in enumerate(edges) if hasattr(e.Curve, "Radius") and e.isClosed()]
    made = 0
    for axis, kind in ((0, "DistanceX"), (1, "DistanceY")):
        along = [
            (abs(e.Vertexes[1].Point[axis] - e.Vertexes[0].Point[axis]), i)
            for i, e in lines
            if abs(e.Vertexes[1].Point[1 - axis] - e.Vertexes[0].Point[1 - axis]) < EPS
        ]
        if along:
            _dimension(doc, page, view, kind, [f"Edge{max(along)[1]}"])
            made += 1
    callouts = 0
    if not holes:
        return made, callouts
    sizes: dict[int, list[tuple[int, Any]]] = {}
    for i, e in circles:
        sizes.setdefault(round(e.Curve.Radius * 1e6), []).append((i, e))
    for same in sizes.values():
        count = len(same)
        _dimension(
            doc, page, view, "Diameter", [f"Edge{same[0][0]}"], fmt=f"{count}x %.2w" if count > 1 else None
        )
        callouts += 1
        made += 1
        # The spacing of equal holes: the first two in a row (DistanceX) and in a column (DistanceY).
        centres = [e.Curve.Center for _, e in same]
        for axis, kind in ((0, "DistanceX"), (1, "DistanceY")):
            other = 1 - axis
            pairs = sorted(
                (
                    (a, b)
                    for a in centres
                    for b in centres
                    if abs(a[other] - b[other]) < EPS and b[axis] - a[axis] > EPS
                ),
                key=lambda p: (p[0][other], p[1][axis] - p[0][axis]),
            )
            if not pairs:
                continue
            a, b = pairs[0]
            va, vb = _vertex(view, a), _vertex(view, b)
            if va is not None and vb is not None:
                _dimension(doc, page, view, kind, [f"Vertex{va}", f"Vertex{vb}"])
                made += 1
    return made, callouts


def create_drawing(  # noqa: PLR0912, PLR0915 (one page, built in the order a user would)
    host: FreeCADHost, doc: Any, envelope: dict[str, Any]
) -> dict[str, Any]:
    plan = envelope.get("drawing")
    if not isinstance(plan, dict):
        raise BridgeFailure("BAD_REQUEST", "createDrawing needs drawing")
    name = str(plan.get("drawingName", ""))
    if not PART_NAME.match(name) or ".." in name:
        raise BridgeFailure("BAD_REQUEST", "a drawing name is a plain file name")
    if any(o.TypeId == "TechDraw::DrawPage" and o.Label == name for o in doc.Objects):
        raise BridgeFailure("BAD_REQUEST", f"{doc.Label} already has a page {name}; nothing is overwritten")
    sources = host._solid_holders(doc)
    if not sources:
        raise BridgeFailure("VALIDATION_FAILED", f"{doc.Label} has no solid to draw")
    if not TEMPLATE.exists():
        raise BridgeFailure("INTERNAL", f"FreeCAD's ISO A3 template is missing: {TEMPLATE}")
    started = time.perf_counter()
    label = f"TextoCAD {envelope['opId']}"
    diagnostics: list[dict[str, Any]] = []
    not_associative = [
        "Dimensions are TechDraw reference dimensions measured from the views: they follow the model on "
        "every "
        "recompute but are not its parameters and cannot drive it."
    ]
    if doc.UndoMode == 0:
        doc.UndoMode = 1
    doc.openTransaction(label)
    try:
        page = doc.addObject("TechDraw::DrawPage", "Page")
        page.Label = name
        template = doc.addObject("TechDraw::DrawSVGTemplate", "Template")
        template.Template = str(TEMPLATE)
        page.Template = template
        scale = _scale(sources)
        views: list[Any] = []
        standard = [PROJECTIONS[v] for v in plan["views"] if v in PROJECTIONS]
        if standard:
            group = doc.addObject("TechDraw::DrawProjGroup", "ProjGroup")
            page.addView(group)
            group.Source = sources
            group.ProjectionType = "Third angle"
            group.ScaleType = "Custom"
            group.Scale = scale
            group.X, group.Y = 150.0, 150.0
            for projection in standard:
                group.addProjection(projection)
            doc.recompute()
            views.extend(v for v in group.Views if v.Type in standard)
        if "isometric" in plan["views"]:
            iso = doc.addObject("TechDraw::DrawViewPart", "Isometric")
            page.addView(iso)
            iso.Source = sources
            iso.Direction = App.Vector(1, -1, 1)
            iso.XDirection = App.Vector(1, 1, 0)
            iso.ScaleType = "Custom"
            iso.Scale = scale
            iso.X, iso.Y = 330.0, 200.0
            views.append(iso)
        doc.recompute()

        dimensions = callouts = 0
        holes = plan.get("holes", "none")
        if holes == "table":
            diagnostics.append(
                {
                    "severity": "warning",
                    "code": "NOT_CARRIED",
                    "message": "TechDraw has no hole table; the holes are called out with their sizes "
                    "and counts.",
                }
            )
        orthographic = [v for v in views if v.Name != iso.Name] if "isometric" in plan["views"] else views
        hole_view = max(
            orthographic,
            key=lambda v: sum(1 for e in v.getVisibleEdges() if hasattr(e.Curve, "Radius") and e.isClosed()),
            default=None,
        )
        if plan.get("dimensions") == "model" or holes != "none":
            for view in orthographic:
                made, called = _measure_view(doc, page, view, holes=holes != "none" and view is hole_view)
                if plan.get("dimensions") == "model":
                    dimensions += made
                callouts += called

        properties: list[str] = []
        texts = dict(template.EditableTexts)
        for key, value in (plan.get("properties") or {}).items():
            field = TITLE_FIELDS.get(key.replace(" ", "").replace("_", "").replace("-", "").lower())
            if field is None or field not in texts:
                diagnostics.append(
                    {
                        "severity": "warning",
                        "code": "NOT_CARRIED",
                        "message": f"The ISO title block has no field for {key}; it was not written.",
                    }
                )
                continue
            texts[field] = str(value)
            properties.append(key)
        template.EditableTexts = texts
        if properties:
            not_associative.append(
                f"Title block fields ({', '.join(properties)}) are the template's text, copied from the plan."
            )
        if plan.get("bom"):
            diagnostics.append(
                {
                    "severity": "warning",
                    "code": "NOT_CARRIED",
                    "message": "TechDraw makes no BOM of a part; the adapter draws no table.",
                }
            )
        doc.recompute()
        broken = [o.Label for o in page.Views if "Invalid" in o.State or "Error" in o.State]
        if broken:
            raise BridgeFailure("VALIDATION_FAILED", f"TechDraw could not draw {', '.join(broken)}")
    except BridgeFailure:
        doc.abortTransaction()
        doc.recompute()
        raise
    except Exception as error:
        doc.abortTransaction()
        doc.recompute()
        raise BridgeFailure("VALIDATION_FAILED", f"FreeCAD could not draw {doc.Label}: {error}") from error
    doc.commitTransaction()
    elapsed = (time.perf_counter() - started) * 1000
    diagnostics.insert(
        0,
        {
            "severity": "info",
            "code": "DRAWING_CREATED",
            "message": f"Drew page {name} in {doc.Label}: {len(views)} views, {dimensions} reference "
            "dimensions, "
            f"{callouts} hole callouts, in {elapsed:.0f} ms.",
        },
    )
    return {
        "appliedRevision": host._revision_of(doc),
        "undoLabel": label,
        "diagnostics": diagnostics,
        "created": [{"kind": "page", "id": str(page.Name), "name": name}],
        "drawn": {
            "views": [str(v.Label) for v in views],
            "scale": scale,
            "dimensions": dimensions,
            "holes": callouts,
            "properties": properties,
            "bomRows": None,
            "associative": True,
            "notAssociative": not_associative,
            "ms": elapsed,
        },
    }


def _pages(doc: Any) -> list[Any]:
    pages = [o for o in doc.Objects if o.TypeId == "TechDraw::DrawPage"]
    if not pages:
        raise BridgeFailure("BAD_REQUEST", f"{doc.Label} has no TechDraw page")
    return pages


def _touched(obj: Any) -> bool:
    return "Touched" in obj.State or any("Touched" in o.State for o in obj.OutListRecursive)


def check_drawing(  # noqa: PLR0912 (one branch per kind of page item)
    host: FreeCADHost, doc: Any, *, rebuild: bool
) -> dict[str, Any]:
    """Each page's views, dimensions and annotations against the model they show."""
    if rebuild:
        doc.recompute()
    items: list[dict[str, Any]] = []
    for page in _pages(doc):
        stale_views: set[str] = set()
        for view in page.Views:
            type_id = str(view.TypeId)
            if type_id in ("TechDraw::DrawViewPart", "TechDraw::DrawProjGroupItem"):
                stale = _touched(view)
                if stale:
                    stale_views.add(view.Name)
                items.append(
                    {
                        "kind": "view",
                        "name": f"{page.Label}/{view.Label}",
                        "status": "stale" if stale else "ok",
                        "value": None,
                        "model": None,
                        "message": f"{view.Label} shows an older model; recompute"
                        if stale
                        else f"{view.Label} shows the current model",
                    }
                )
        for view in page.Views:
            type_id = str(view.TypeId)
            if type_id == "TechDraw::DrawViewDimension":
                refs = view.References2D
                owner = refs[0][0] if refs else None
                kind = str(view.Type)
                try:
                    raw = float(view.getRawValue())
                except Exception:  # noqa: BLE001 (TechDraw raises its own types for broken references)
                    raw = math.nan
                value = math.radians(raw) if kind in ("Angle", "Angle3Pt") else raw
                if owner is None or not math.isfinite(value) or "Invalid" in view.State:
                    status, message = "dangling", f"{view.Label} lost the geometry it measured"
                elif owner.Name in stale_views or _touched(view):
                    status, message = "stale", f"{view.Label} is in a view that shows an older model"
                else:
                    status, message = (
                        "ok",
                        f"{view.Label} is a reference dimension measured from {owner.Label}",
                    )
                items.append(
                    {
                        "kind": "dimension",
                        "name": f"{page.Label}/{view.Label}",
                        "status": status,
                        "value": value if math.isfinite(value) else None,
                        "model": None,
                        "message": message,
                    }
                )
            elif type_id in (
                "TechDraw::DrawViewPart",
                "TechDraw::DrawProjGroupItem",
                "TechDraw::DrawProjGroup",
            ):
                continue
            else:
                items.append(
                    {
                        "kind": "annotation",
                        "name": f"{page.Label}/{view.Label}",
                        "status": "unsupported",
                        "value": None,
                        "model": None,
                        "message": f"the check cannot verify a {type_id.split('::')[-1]} ({view.Label}) "
                        "against the model",
                    }
                )
    return {"revision": host._revision_of(doc), "associative": True, "items": items}


def export_page(doc: Any, fmt: str, folder: Path) -> tuple[Path, str]:
    """The document's first page as DXF (or PDF with FreeCAD's window open)."""
    page = _pages(doc)[0]
    doc.recompute()
    path = folder / f"{page.Label}.{fmt}"
    if fmt == "dxf":
        import TechDraw  # type: ignore[import-not-found]

        TechDraw.writeDXFPage(page, str(path))
        return path, "image/vnd.dxf"
    if not App.GuiUp:
        raise BridgeFailure(
            "UNSUPPORTED",
            "FreeCAD writes a TechDraw page as PDF only with its window open (TechDrawGui); export DXF here",
        )
    import TechDrawGui  # type: ignore[import-not-found]

    TechDrawGui.exportPageAsPdf(page, str(path))
    return path, "application/pdf"
