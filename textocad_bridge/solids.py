# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""Which objects of a FreeCAD document are parts of their own (X1).

FreeCAD links objects for many reasons. A cut is made from its block and its tool, so those two are not parts
beside it. A drawing view, a joint, a link, a binder in another body, a clone, an attachment or a formula only
refers to the object it names, which stays a part. An object inside an ``App::Part`` is a part placed by it.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import FreeCAD as App  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from collections.abc import Iterator

BODY = "PartDesign::Body"
SKETCH = "Sketcher::SketchObject"
# The PartDesign features that take in another solid; the others only point at its faces and edges.
TAKES_SOLID = {"PartDesign::FeatureBase", "PartDesign::Boolean"}
# Properties that place or direct an object by another one.
REFERENCES = {"Support", "AttachmentSupport", "ExternalGeometry", "DirLink", "AxisLink"}


def _holds(value: Any, target: Any) -> bool:
    if isinstance(value, (list, tuple)):
        return any(_holds(item, target) for item in value)
    return getattr(value, "Name", None) == target.Name and getattr(value, "Document", None) == target.Document


def _consumes(user: Any, target: Any) -> bool:
    """The user's shape is made from the target's, so the target is not a part beside it."""
    kind = str(user.TypeId)
    if not user.isDerivedFrom("Part::Feature") or user.isDerivedFrom(SKETCH):
        return False
    if kind == BODY:
        return _holds(user.BaseFeature, target)
    if kind.startswith("PartDesign::") and kind not in TAKES_SOLID:
        return False
    if getattr(getattr(user, "Proxy", None), "Type", "") == "Clone":
        return False
    return any(
        _holds(getattr(user, name, None), target) for name in user.PropertiesList if name not in REFERENCES
    )


def solid_objects(doc: Any) -> list[Any]:
    """The bodies and Part shapes that hold a solid and are parts of their own, hidden ones included."""
    found = []
    for obj in doc.Objects:
        kind = str(obj.TypeId)
        if not obj.isDerivedFrom("Part::Feature") or obj.isDerivedFrom(SKETCH):
            continue
        if kind != BODY and kind.startswith("PartDesign::"):
            continue
        parent = obj.getParentGeoFeatureGroup()
        if parent is not None and str(parent.TypeId) == BODY:
            continue  # A body's own content.
        if obj.Shape.isNull() or not obj.Shape.Solids:
            continue
        if not any(_consumes(user, obj) for user in obj.InList):
            found.append(obj)
    return found


def placed_shape(obj: Any) -> Any:
    """The object's shape in the document's frame: through every ``App::Part`` it is in."""
    parent = obj.getParentGeoFeatureGroup()
    if parent is None:
        return obj.Shape
    shape = obj.Shape.copy()
    shape.Placement = parent.getGlobalPlacement().multiply(shape.Placement)
    return shape


def _showing(obj: Any) -> bool:
    while obj is not None:
        if not obj.Visibility:
            return False
        obj = obj.getParentGeoFeatureGroup()
    return True


def export_objects(doc: Any) -> list[Any]:
    """What a STEP export writes: each shown part, through the outermost ``App::Part`` it is in, so that
    placements and structure go with it. A document with every part hidden goes whole."""
    parts = solid_objects(doc)
    roots: list[Any] = []
    for obj in [o for o in parts if _showing(o)] or parts:
        root = obj
        while (parent := root.getParentGeoFeatureGroup()) is not None:
            root = parent
        if root not in roots:
            roots.append(root)
    return roots


def in_place(roots: list[Any]) -> list[Any]:
    """FreeCAD's STEP writer drops the placement of a lone ``App::Part`` whatever its preferences. An origin
    beside it, which has no shape and is not written, makes it write the part where it stands."""
    lone = roots[0]
    if len(roots) == 1 and not lone.isDerivedFrom("Part::Feature") and not lone.Placement.isIdentity():
        origin = getattr(lone.getLinkedObject(True), "Origin", None)
        if origin is not None:
            return [lone, origin]
    return roots


@contextmanager
def as_shown(roots: list[Any]) -> Iterator[None]:
    """FreeCAD's STEP writer writes the hidden content of an ``App::Part`` too, such as the block and the
    drill of a cut, and puts a lone part at the origin instead of where it stands, unless its preferences say
    otherwise. The user's choices are put back. Roots that are all hidden go whole."""
    group = App.ParamGet("User parameter:BaseApp/Preferences/Mod/Import")
    wanted = {
        "ExportHiddenObject": not any(_showing(root) for root in roots),
        "ExportKeepPlacement": True,
    }
    set_already = group.GetBools() or []
    chosen = {name: group.GetBool(name) if name in set_already else None for name in wanted}
    for name, value in wanted.items():
        group.SetBool(name, value)
    try:
        yield
    finally:
        for name, value in chosen.items():
            if value is None:
                group.RemBool(name)
            else:
                group.SetBool(name, value)
