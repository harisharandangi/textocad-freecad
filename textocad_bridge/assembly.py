# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""FreeCAD assemblies (X1): the Assembly workbench's occurrences and joints as the bridge contract's.

An assembly is an ``Assembly::AssemblyObject`` holding ``App::Link`` occurrences (of parts or of other
assemblies, in this or another file) and a joint group. Occurrences are read at every depth, each placed in
the document's frame as FreeCAD itself resolves the sub-object path (``getSubObject(..., retType=3)``), so
the placement is the one FreeCAD draws. Joints are read at the top level only, as the host's mates: their
type, the occurrences they hold, a distance joint's value and the exact geometry of each side (a plane with
its outward normal, a cylinder's axis and radius) in the same frame. Grounded joints mark their occurrence
fixed. Nothing here writes.
"""

from __future__ import annotations

import math
from typing import Any

ASSEMBLY = "Assembly::AssemblyObject"
JOINT_GROUP = "Assembly::JointGroup"
LINK = "App::Link"
# Assembly bookkeeping is structure, not features: it is read as occurrences and mates.
ASSEMBLY_TYPES = {ASSEMBLY, JOINT_GROUP, LINK}
# Deep enough for any real product structure; FreeCAD itself refuses link cycles.
MAX_DEPTH = 32
ELEMENT_PREFIXES = ("Face", "Edge", "Vertex")


def is_assembly_object(obj: Any) -> bool:
    """Assembly structure (the assembly, its joints, its links) that ``hierarchy.read`` reports apart."""
    return str(obj.TypeId) in ASSEMBLY_TYPES or hasattr(obj, "JointType") or hasattr(obj, "ObjectToGround")


def roots(doc: Any) -> list[Any]:
    """The document's top assemblies: those not inside another of the same document."""
    return [
        obj for obj in doc.Objects if str(obj.TypeId) == ASSEMBLY and obj.getParentGeoFeatureGroup() is None
    ]


def _matrix(placement: Any) -> list[float]:
    m = placement.toMatrix()
    return [
        float(v)
        for v in (
            m.A11, m.A12, m.A13, m.A14,
            m.A21, m.A22, m.A23, m.A24,
            m.A31, m.A32, m.A33, m.A34,
            m.A41, m.A42, m.A43, m.A44,
        )
    ]  # fmt: skip


def _definition(target: Any) -> dict[str, Any]:
    owner = target.Document
    file = str(owner.FileName) if owner.FileName else f"{owner.Label} (not saved)"
    # One FreeCAD file may hold several parts: the object is part of what the occurrence is an instance of.
    return {"path": f"{file}#{target.Name}", "configuration": None}


def _joints(root: Any) -> list[Any]:
    found: list[Any] = []
    for child in root.Group:
        if str(child.TypeId) == JOINT_GROUP:
            found.extend(child.Group)
    return found


def _occurrences(
    root: Any,
    container: Any,
    *,
    prefix: str,
    parent: str | None,
    grounded: set[str],
    out: list[dict[str, Any]],
    depth: int,
) -> None:
    if depth > MAX_DEPTH:
        return
    for child in container.Group:
        type_id = str(child.TypeId)
        if type_id not in (LINK, ASSEMBLY):
            continue
        target = child.getLinkedObject(True) if type_id == LINK else child
        if target is None:
            continue
        path = f"{prefix}{child.Name}"
        # With the root's own placement (getSubObject's default): the document's frame.
        placement = root.getSubObject(f"{path}.", retType=3)
        out.append(
            {
                "id": f"{root.Document.Name}#{root.Name}.{path}",
                "name": path,
                "parent": parent,
                "definition": _definition(target),
                "transform": _matrix(placement),
                "suppressed": bool(getattr(child, "Suppressed", False)),
                "lightweight": False,
                "hidden": not bool(child.Visibility),
                "fixed": parent is None and child.Name in grounded,
            }
        )
        if str(target.TypeId) == ASSEMBLY:
            _occurrences(
                root, target, prefix=f"{path}.", parent=path, grounded=grounded, out=out, depth=depth + 1
            )


def _vector(v: Any) -> list[float]:
    return [float(v.x), float(v.y), float(v.z)]


def _geometry(element: str, shape: Any) -> dict[str, Any]:
    """Kind, point, direction and radius of one element's exact geometry."""
    if element.startswith("Face"):
        surface = shape.Surface
        name = type(surface).__name__
        if name == "Plane":
            u, v = surface.parameter(shape.CenterOfMass)
            return {
                "kind": "plane",
                "point": _vector(shape.CenterOfMass),
                "direction": _vector(shape.normalAt(u, v)),
            }
        if name == "Cylinder":
            return {
                "kind": "cylinder",
                "point": _vector(surface.Center),
                "direction": _vector(surface.Axis),
                "radius": float(surface.Radius),
            }
        return {"point": _vector(shape.CenterOfMass)}
    if element.startswith("Edge"):
        if type(shape.Curve).__name__ in ("Line", "LineSegment"):
            direction = shape.Vertexes[-1].Point.sub(shape.Vertexes[0].Point)
            if direction.Length > 0:
                direction.normalize()
                return {
                    "kind": "line",
                    "point": _vector(shape.Vertexes[0].Point),
                    "direction": _vector(direction),
                }
        return {"point": _vector(shape.CenterOfMass)}
    return {"kind": "point", "point": _vector(shape.Point)}


def _entity(root: Any, ref_object: Any, sub: str) -> dict[str, Any]:
    """One side of a joint: the element it holds, in the top assembly's frame."""
    parts = sub.split(".")
    element = parts[-1] if parts and parts[-1].startswith(ELEMENT_PREFIXES) else ""
    occurrence = ".".join(p for p in (parts[:-1] if element or parts[-1] == "" else parts) if p)
    entity: dict[str, Any] = {
        "occurrence": occurrence,
        "kind": "other",
        "point": [0.0, 0.0, 0.0],
        "direction": None,
        "radius": None,
    }
    shape = None
    if element:
        # The element in the document's frame: through the root it comes with every placement on the way; from
        # another object, without that object's own, which its global placement then adds.
        if ref_object is root:
            shape = root.getSubObject(sub)
        else:
            shape = ref_object.getSubObject(sub, transform=False)
            if shape is not None and not shape.isNull():
                shape = shape.copy()
                shape.transformShape(ref_object.getGlobalPlacement().toMatrix())
    if shape is None or shape.isNull():
        placement = root.getSubObject(f"{occurrence}.", retType=3) if occurrence else None
        if placement is not None:
            entity["point"] = _vector(placement.Base)
        return entity
    entity.update(_geometry(element, shape))
    return entity


def _mate(root: Any, joint: Any) -> dict[str, Any] | None:
    references = [getattr(joint, "Reference1", None), getattr(joint, "Reference2", None)]
    if any(not ref or len(ref) < 2 or not ref[1] for ref in references):
        return None
    entities = [_entity(root, ref[0], str(ref[1][0])) for ref in references if ref is not None]
    joint_type = str(joint.JointType)
    state = {str(s) for s in joint.State}
    status = (
        "suppressed"
        if bool(getattr(joint, "Suppressed", False))
        else "error"
        if state & {"Invalid", "Error"}
        else "ok"
    )
    value: float | None = None
    if joint_type == "Distance":
        value = float(joint.Distance.Value) if hasattr(joint.Distance, "Value") else float(joint.Distance)
    elif joint_type == "Angle":
        # FreeCAD's angle joint keeps its angle in degrees in the same property.
        angle = joint.Distance.Value if hasattr(joint.Distance, "Value") else joint.Distance
        value = math.radians(float(angle))
    return {
        "id": f"{root.Document.Name}#{root.Name}.{joint.Name}",
        "name": str(joint.Label),
        "type": joint_type[:1].lower() + joint_type[1:],
        "occurrences": [e["occurrence"] for e in entities],
        "status": status,
        "alignment": None,
        "value": value,
        "entities": entities,
    }


def read(doc: Any) -> dict[str, Any] | None:
    """Occurrences and mates of the document's assemblies; None when it has none."""
    tops = roots(doc)
    if not tops:
        return None
    occurrences: list[dict[str, Any]] = []
    mates: list[dict[str, Any]] = []
    for root in tops:
        joints = _joints(root)
        grounded = {
            str(j.ObjectToGround.Name) for j in joints if getattr(j, "ObjectToGround", None) is not None
        }
        _occurrences(root, root, prefix="", parent=None, grounded=grounded, out=occurrences, depth=0)
        for joint in joints:
            if hasattr(joint, "JointType"):
                mate = _mate(root, joint)
                if mate is not None:
                    mates.append(mate)
    return {"documentType": "assembly", "occurrences": occurrences, "mates": mates}


def export_roots(doc: Any) -> list[Any]:
    """What a STEP export of an assembly document writes: its top assemblies, with their product structure."""
    return roots(doc)
