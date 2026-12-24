# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""The createPart mutation for FreeCAD (X1, gate N): a TextoCAD part arrives as PartDesign features.

The plan's named parameters become aliased cells of a ``Params`` spreadsheet (plain numbers in mm or
radians); a name FreeCAD refuses as an alias, because it is a unit such as ``W`` (watt) or ``T`` (tesla),
gets a trailing underscore. Each sketch is drawn where TextoCAD has it, on an origin plane of the body its
feature goes into, with its relations and named dimensions; a dimension whose TextoCAD expression names a
parameter is bound to the spreadsheet by an expression. Extrudes become pads or pockets. The finished part
must hold the volume and centroid TextoCAD measured, or nothing native is kept: the plan's STEP fallback is
imported as one body instead (or the change is refused without one). Revolves become revolutions or grooves
about a construction line of their sketch, linear patterns FreeCAD 1.1 spacing-mode patterns along an origin
axis, fillets and equal-distance chamfers pick their edges by the point TextoCAD gave (exactly one edge must
pass through it). The new document is saved beside the request's document; nothing is overwritten.
"""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import FreeCAD as App  # type: ignore[import-not-found]
import Part  # type: ignore[import-not-found]
import Sketcher  # type: ignore[import-not-found]

from .wire import BridgeFailure

if TYPE_CHECKING:
    from .freecad_host import FreeCADHost

PART_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}$")
TOKEN = re.compile(r"\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?|[A-Za-z_][A-Za-z0-9_]*|[-+*/^(),]")
FUNCTIONS = {"sqrt", "abs"}
# TextoCAD's sketch planes: in-plane axes (u, v) and the normal an offset moves along.
PLANES: dict[
    str, tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]
] = {
    "XY": ((1, 0, 0), (0, 1, 0), (0, 0, 1)),
    "XZ": ((1, 0, 0), (0, 0, 1), (0, -1, 0)),
    "YZ": ((0, 1, 0), (0, 0, 1), (1, 0, 0)),
}
SHEET = "Params"


class Unbuildable(Exception):
    """The plan holds something this adapter does not build natively; the reason is user-facing."""


class _Build:
    def __init__(self, doc: Any, plan: dict[str, Any]) -> None:
        self.doc = doc
        self.plan = plan
        self.sheet: Any = None
        self.aliases: dict[str, str] = {}
        self.bodies: list[Any] = []
        self.sketch_plans: dict[str, dict[str, Any]] = {}
        self.sketches: dict[str, tuple[Any, App.Rotation]] = {}
        self.features: dict[str, Any] = {}
        self.mapped: list[dict[str, Any]] = []
        # (object, constraint index or property, planned value) read back after the last recompute.
        self.expected: list[tuple[Any, int | str, float]] = []
        self.built: list[dict[str, Any]] = []
        self.step = "starting"


def _vec(t: tuple[float, float, float] | list[float]) -> Any:
    return App.Vector(float(t[0]), float(t[1]), float(t[2]))


def _identifier(text: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_]", "_", text).strip("_") or "Feature"
    return name if not name[0].isdigit() else f"F_{name}"


def expression(build: _Build, neutral: str) -> str:
    """A neutral plan expression (mm, radians, numbers and parameter names) as a FreeCAD expression."""
    out: list[str] = []
    tokens = TOKEN.findall(neutral)
    for i, token in enumerate(tokens):
        if token[0].isalpha() or token[0] == "_":
            if i + 1 < len(tokens) and tokens[i + 1] == "(":
                if token not in FUNCTIONS:
                    raise Unbuildable(f"the function {token} has no FreeCAD counterpart here")
                out.append(token)
                continue
            alias = build.aliases.get(token)
            if alias is None:
                raise Unbuildable(f"{token} is not a parameter of the plan")
            out.append(f"{SHEET}.{alias}")
        else:
            out.append(token)
    return " ".join(out)


def _map(build: _Build, parameter: str | None, target: dict[str, Any], scale: float) -> None:
    if parameter is not None:
        build.mapped.append({"parameter": parameter, "target": target, "scale": scale})


def _parameters(build: _Build) -> None:
    params = build.plan.get("parameters") or []
    if not params:
        return
    sheet = build.doc.addObject("Spreadsheet::Sheet", SHEET)
    build.sheet = sheet
    for row, param in enumerate(params, start=1):
        name = str(param["name"])
        build.step = f"adding the parameter {name}"
        sheet.set(f"A{row}", name)
        cell = f"B{row}"
        alias = name
        for candidate in (name, f"{name}_", f"p_{name}"):
            try:
                sheet.setAlias(cell, candidate)
            except ValueError:
                continue
            alias = candidate
            break
        else:
            raise Unbuildable(f"FreeCAD accepts no alias for the parameter {name}")
        build.aliases[name] = alias
    # Values after every alias exists: a parameter's expression may name a later one.
    for row, param in enumerate(params, start=1):
        if param.get("expression"):
            build.sheet.set(f"B{row}", "=" + expression(build, str(param["expression"])))
        else:
            build.sheet.set(f"B{row}", repr(float(param["value"])))
        build.expected.append((build.sheet, build.aliases[str(param["name"])], float(param["value"])))
        _map(
            build,
            str(param["name"]),
            {
                "kind": "spreadsheetAlias",
                "object": str(sheet.Name),
                "alias": build.aliases[str(param["name"])],
            },
            1.0,
        )
    build.doc.recompute()


def _body(build: _Build, *, new: bool) -> Any:
    if new or not build.bodies:
        body = build.doc.addObject("PartDesign::Body", "Body")
        build.bodies.append(body)
    return build.bodies[-1]


def _origin(body: Any, role: str) -> Any:
    for feature in body.Origin.OriginFeatures:
        if str(getattr(feature, "Role", feature.Name)).startswith(role):
            return feature
    raise Unbuildable(f"the body has no {role}")


def _sketch(build: _Build, plan: dict[str, Any], body: Any) -> tuple[Any, App.Rotation]:  # noqa: PLR0912, PLR0915
    """Draws one plan sketch in ``body``; returns it and its plane's rotation (sketch to model)."""
    label = str(plan["label"])
    started = time.perf_counter()
    build.step = f"{label}: its plane"
    plane = str(plan["plane"])
    u_axis, v_axis, normal = PLANES[plane]
    support = _origin(body, f"{plane}_Plane")
    rotation = support.Placement.Rotation
    inverse = rotation.inverted()
    sign = 1.0 if rotation.multVec(App.Vector(0, 0, 1)).dot(_vec(normal)) > 0 else -1.0
    sketch = body.newObject("Sketcher::SketchObject", _identifier(label))
    sketch.Label = label
    sketch.AttachmentSupport = [(support, "")]
    sketch.MapMode = "FlatFace"
    offset = float(plan["offset"])
    sketch.AttachmentOffset = App.Placement(App.Vector(0, 0, sign * offset), App.Rotation())
    if plan.get("offsetExpression"):
        text = expression(build, str(plan["offsetExpression"]))
        sketch.setExpression(".AttachmentOffset.Base.z", text if sign > 0 else f"-({text})")

    def local(u: float, v: float) -> Any:
        model = _vec(u_axis) * u + _vec(v_axis) * v + _vec(normal) * offset
        p = inverse.multVec(model)
        return App.Vector(p.x, p.y, 0)

    # Where TextoCAD's u and v run in the sketch: horizontal and vertical swap when u lands on the sketch's y.
    u_local = inverse.multVec(_vec(u_axis))
    v_local = inverse.multVec(_vec(v_axis))
    swapped = abs(u_local.y) > abs(u_local.x)
    u_sign = math.copysign(1.0, u_local.y if swapped else u_local.x)
    v_sign = math.copysign(1.0, v_local.x if swapped else v_local.y)
    mirrored = u_local.cross(v_local).z < 0

    build.step = f"{label}: drawing"
    at = {str(p["id"]): (float(p["at"][0]), float(p["at"][1])) for p in plan["points"]}
    vertices: dict[str, list[tuple[int, int]]] = {}
    curves: dict[str, int] = {}

    def vertex(pid: str, geo: int, pos: int) -> None:
        vertices.setdefault(pid, []).append((geo, pos))

    for curve in plan["curves"]:
        kind = curve["kind"]
        construction = bool(curve["construction"])
        if kind == "line":
            g = sketch.addGeometry(
                Part.LineSegment(local(*at[curve["start"]]), local(*at[curve["end"]])), construction
            )
            vertex(curve["start"], g, 1)
            vertex(curve["end"], g, 2)
        elif kind == "circle":
            c = local(*at[curve["center"]])
            g = sketch.addGeometry(Part.Circle(c, App.Vector(0, 0, 1), float(curve["radius"])), construction)
            vertex(curve["center"], g, 3)
        elif kind == "arc":
            c = local(*at[curve["center"]])
            start, end = local(*at[curve["start"]]), local(*at[curve["end"]])
            # TextoCAD's arcs run counter-clockwise from start to end; a mirrored frame reverses that.
            first, last = (end, start) if mirrored else (start, end)
            a1 = math.atan2(first.y - c.y, first.x - c.x)
            a2 = math.atan2(last.y - c.y, last.x - c.x)
            if a2 <= a1:
                a2 += 2 * math.pi
            circle = Part.Circle(c, App.Vector(0, 0, 1), float(curve["radius"]))
            g = sketch.addGeometry(Part.ArcOfCircle(circle, a1, a2), construction)
            vertex(curve["start"], g, 2 if mirrored else 1)
            vertex(curve["end"], g, 1 if mirrored else 2)
            vertex(curve["center"], g, 3)
        else:
            raise Unbuildable(f"{label}: a {kind} curve is not drawn natively")
        curves[str(curve["id"])] = g
    for pid, (u, v) in at.items():
        if pid not in vertices:
            vertex(pid, sketch.addGeometry(Part.Point(local(u, v)), True), 1)
    constraints: list[Any] = []
    for refs in vertices.values():
        for geo, pos in refs[1:]:
            constraints.append(Sketcher.Constraint("Coincident", refs[0][0], refs[0][1], geo, pos))

    def point(ref: str) -> tuple[int, int]:
        if ref == "origin":
            return (-1, 1)
        if ref not in vertices:
            raise Unbuildable(f"{label}: {ref} is not a point")
        return vertices[ref][0]

    def geometry(ref: str) -> int:
        if ref not in curves:
            raise Unbuildable(f"{label}: {ref} is not a curve")
        return curves[ref]

    def is_point(ref: str) -> bool:
        return ref == "origin" or (ref in vertices and ref not in curves)

    build.step = f"{label}: relations"
    turn = {"horizontal": "vertical", "vertical": "horizontal"}
    for relation in plan["relations"]:
        kind = str(relation["kind"])
        refs = [str(r) for r in relation["refs"]]
        if kind in turn and swapped:
            kind = turn[kind]
        if kind in ("horizontal", "vertical"):
            name = "Horizontal" if kind == "horizontal" else "Vertical"
            if len(refs) == 1:
                constraints.append(Sketcher.Constraint(name, geometry(refs[0])))
            else:
                (g1, p1), (g2, p2) = point(refs[0]), point(refs[1])
                constraints.append(Sketcher.Constraint(name, g1, p1, g2, p2))
        elif kind == "coincident":
            if is_point(refs[0]) and is_point(refs[1]):
                (g1, p1), (g2, p2) = point(refs[0]), point(refs[1])
                constraints.append(Sketcher.Constraint("Coincident", g1, p1, g2, p2))
            else:
                p_ref, c_ref = (refs[0], refs[1]) if is_point(refs[0]) else (refs[1], refs[0])
                g, p = point(p_ref)
                constraints.append(Sketcher.Constraint("PointOnObject", g, p, geometry(c_ref)))
        elif kind in ("parallel", "perpendicular", "equal", "tangent"):
            constraints.append(Sketcher.Constraint(kind.capitalize(), geometry(refs[0]), geometry(refs[1])))
        elif kind == "concentric":
            constraints.append(Sketcher.Constraint("Coincident", geometry(refs[0]), 3, geometry(refs[1]), 3))
        elif kind == "midpoint":
            p_ref, l_ref = (refs[0], refs[1]) if is_point(refs[0]) else (refs[1], refs[0])
            line = geometry(l_ref)
            g, p = point(p_ref)
            constraints.append(Sketcher.Constraint("Symmetric", line, 1, line, 2, g, p))
        elif kind == "fix" and is_point(refs[0]):
            g, p = point(refs[0])
            where = local(*at[refs[0]]) if refs[0] != "origin" else App.Vector(0, 0, 0)
            constraints.append(Sketcher.Constraint("DistanceX", -1, 1, g, p, where.x))
            constraints.append(Sketcher.Constraint("DistanceY", -1, 1, g, p, where.y))
        elif kind == "fix":
            constraints.append(Sketcher.Constraint("Block", geometry(refs[0])))
        else:
            raise Unbuildable(f"{label}: a {kind} relation is not mapped")
    sketch.addConstraint(constraints)

    build.step = f"{label}: dimensions"
    used: set[str] = set()
    for dim in plan["dimensions"]:
        kind = str(dim["kind"])
        refs = [str(r) for r in dim["refs"]]
        value = float(dim["value"])
        scale = 1.0
        angle = False
        if kind in ("horizontalDistance", "verticalDistance"):
            along_u = kind == "horizontalDistance"
            scale = u_sign if along_u else v_sign
            name = "DistanceX" if along_u != swapped else "DistanceY"
            if len(refs) == 1:
                c = Sketcher.Constraint(name, geometry(refs[0]), value * scale)
            else:
                (g1, p1), (g2, p2) = point(refs[0]), point(refs[1])
                c = Sketcher.Constraint(name, g1, p1, g2, p2, value * scale)
        elif kind == "distance":
            if len(refs) == 1:
                c = Sketcher.Constraint("Distance", geometry(refs[0]), value)
            elif is_point(refs[0]) and is_point(refs[1]):
                (g1, p1), (g2, p2) = point(refs[0]), point(refs[1])
                c = Sketcher.Constraint("Distance", g1, p1, g2, p2, value)
            else:
                p_ref, l_ref = (refs[0], refs[1]) if is_point(refs[0]) else (refs[1], refs[0])
                g, p = point(p_ref)
                c = Sketcher.Constraint("Distance", g, p, geometry(l_ref), value)
        elif kind in ("diameter", "radius"):
            c = Sketcher.Constraint(kind.capitalize(), geometry(refs[0]), value)
        elif kind == "angle":
            angle = True
            c = Sketcher.Constraint("Angle", geometry(refs[0]), geometry(refs[1]), value)
        else:
            raise Unbuildable(f"{label}: a {kind} dimension is not mapped")
        index = sketch.addConstraint(c)
        name = _identifier(str(dim.get("parameter") or dim["id"]))
        while name in used:
            name += "_"
        used.add(name)
        sketch.renameConstraint(index, name)
        build.expected.append((sketch, index, value * scale))
        if dim.get("expression"):
            text = expression(build, str(dim["expression"]))
            if scale < 0:
                text = f"-({text})"
            if angle:
                text = f"({text}) * 1 rad"
            sketch.setExpression(f".Constraints.{name}", text)
        _map(
            build,
            dim.get("parameter"),
            {"kind": "sketchConstraint", "object": str(sketch.Name), "constraint": name},
            scale,
        )
    build.step = f"{label}: solving"
    build.doc.recompute()
    build.built.append(
        {
            "source": str(plan["id"]),
            "name": str(sketch.Label),
            "ms": (time.perf_counter() - started) * 1000,
            "status": "native",
        }
    )
    return sketch, rotation


def _extrude(build: _Build, plan: dict[str, Any]) -> None:
    label = str(plan["label"])
    cut = plan["operation"] == "cut"
    if cut and not plan["merge"]:
        raise Unbuildable(f"{label}: a cut needs a body to cut")
    body = _body(build, new=not plan["merge"])
    sketch_plan = build.sketch_plans.get(str(plan["sketch"]))
    if sketch_plan is None:
        raise Unbuildable(f"{label}: its sketch is used twice or missing")
    del build.sketch_plans[str(plan["sketch"])]
    sketch, rotation = _sketch(build, sketch_plan, body)
    started = time.perf_counter()
    build.step = f"{label}: {'pocket' if cut else 'pad'}"
    feature = body.newObject("PartDesign::Pocket" if cut else "PartDesign::Pad", _identifier(label))
    feature.Label = label
    feature.Profile = sketch
    along = rotation.multVec(App.Vector(0, 0, 1)).dot(_vec(plan["direction"])) > 0
    # A pad grows along its sketch's normal, a pocket against it.
    feature.Reversed = along if cut else not along
    extent = plan["extent"]
    if extent == "throughAll":
        if not cut:
            raise Unbuildable(f"{label}: FreeCAD pads have no through-all extent")
        feature.Type = "ThroughAll"
    else:
        feature.Type = "Length"
        feature.Midplane = extent == "symmetric"
        feature.Length = float(plan["depth"])
        build.expected.append((feature, "Length", float(plan["depth"])))
        if plan.get("depthExpression"):
            feature.setExpression("Length", expression(build, str(plan["depthExpression"])))
        _map(
            build,
            plan.get("depthParameter"),
            {"kind": "property", "object": str(feature.Name), "property": "Length"},
            1.0,
        )
    build.doc.recompute()
    build.features[str(plan["id"])] = feature
    build.built.append(
        {
            "source": str(plan["id"]),
            "name": str(feature.Label),
            "ms": (time.perf_counter() - started) * 1000,
            "status": "native",
        }
    )


def _finish(build: _Build, plan: dict[str, Any], body: Any, feature: Any, started: float) -> None:
    """Makes ``feature`` the body's tip (a pattern does not move it by itself), recomputes, times it."""
    if body.Tip != feature:
        body.Tip = feature
    build.doc.recompute()
    build.features[str(plan["id"])] = feature
    build.built.append(
        {
            "source": str(plan["id"]),
            "name": str(feature.Label),
            "ms": (time.perf_counter() - started) * 1000,
            "status": "native",
        }
    )


def _degrees(build: _Build, neutral: str | None) -> str | None:
    """A neutral angle expression (radians) for an angle property, which reads a plain number as degrees."""
    return None if not neutral else f"({expression(build, neutral)}) * 180 / pi"


def _revolve(build: _Build, plan: dict[str, Any]) -> None:
    label = str(plan["label"])
    cut = plan["operation"] == "cut"
    if cut and not plan["merge"]:
        raise Unbuildable(f"{label}: a cut needs a body to cut")
    body = _body(build, new=not plan["merge"])
    sketch_plan = build.sketch_plans.pop(str(plan["sketch"]), None)
    if sketch_plan is None:
        raise Unbuildable(f"{label}: its sketch is used twice or missing")
    # A sketch's construction lines are its axes to FreeCAD: Axis0, Axis1, ... in the order they were drawn.
    axes = [str(c["id"]) for c in sketch_plan["curves"] if c["kind"] == "line" and bool(c["construction"])]
    if str(plan["axis"]) not in axes:
        raise Unbuildable(f"{label}: its axis is not a construction line of its sketch")
    sketch, _rotation = _sketch(build, sketch_plan, body)
    started = time.perf_counter()
    build.step = f"{label}: {'groove' if cut else 'revolution'}"
    feature = body.newObject("PartDesign::Groove" if cut else "PartDesign::Revolution", _identifier(label))
    feature.Label = label
    feature.Profile = sketch
    feature.ReferenceAxis = (sketch, [f"Axis{axes.index(str(plan['axis']))}"])
    feature.Angle = math.degrees(float(plan["angle"]))
    build.expected.append((feature, "Angle", math.degrees(float(plan["angle"]))))
    text = _degrees(build, plan.get("angleExpression"))
    if text is not None:
        feature.setExpression("Angle", text)
    _map(
        build,
        plan.get("angleParameter"),
        {"kind": "property", "object": str(feature.Name), "property": "Angle"},
        1.0,
    )
    _finish(build, plan, body, feature, started)


def _pattern(build: _Build, plan: dict[str, Any]) -> None:
    label = str(plan["label"])
    sources = [build.features.get(str(f)) for f in plan["features"]]
    if not build.bodies or any(s is None for s in sources):
        raise Unbuildable(f"{label}: it names a feature the plan has not built")
    body = build.bodies[-1]
    direction = [float(c) for c in plan["direction"]]
    axis = max(range(3), key=lambda k: abs(direction[k]))
    started = time.perf_counter()
    build.step = f"{label}: linear pattern"
    feature = body.newObject("PartDesign::LinearPattern", _identifier(label))
    feature.Label = label
    feature.Originals = sources
    feature.Direction = (_origin(body, "XYZ"[axis] + "_Axis"), [""])
    feature.Reversed = direction[axis] < 0
    feature.Occurrences = int(plan["count"])
    # FreeCAD 1.1 spaces instances by Offset in Spacing mode, as TextoCAD does; Extent is the total length.
    feature.Mode = "Spacing"
    feature.Offset = float(plan["spacing"])
    build.expected.append((feature, "Offset", float(plan["spacing"])))
    build.expected.append((feature, "Occurrences", float(plan["count"])))
    if plan.get("spacingExpression"):
        feature.setExpression("Offset", expression(build, str(plan["spacingExpression"])))
    if plan.get("countExpression"):
        feature.setExpression("Occurrences", expression(build, str(plan["countExpression"])))
    _map(
        build,
        plan.get("spacingParameter"),
        {"kind": "property", "object": str(feature.Name), "property": "Offset"},
        1.0,
    )
    _map(
        build,
        plan.get("countParameter"),
        {"kind": "property", "object": str(feature.Name), "property": "Occurrences"},
        1.0,
    )
    _finish(build, plan, body, feature, started)


def _edges(build: _Build, plan: dict[str, Any]) -> None:
    label = str(plan["label"])
    fillet = plan["kind"] == "fillet"
    if not build.bodies:
        raise Unbuildable(f"{label}: there is no body to round")
    body = build.bodies[-1]
    tip = body.Tip
    started = time.perf_counter()
    build.step = f"{label}: finding its edges"
    names: list[str] = []
    for edge in plan["edges"]:
        point = Part.Vertex(_vec(edge["point"]))
        found = [i for i, e in enumerate(tip.Shape.Edges) if e.distToShape(point)[0] < 1e-6]
        if len(found) != 1:
            raise Unbuildable(f"{label}: {len(found)} edges at the point TextoCAD gave, not one")
        names.append(f"Edge{found[0] + 1}")
    build.step = f"{label}: {plan['kind']}"
    feature = body.newObject("PartDesign::Fillet" if fillet else "PartDesign::Chamfer", _identifier(label))
    feature.Label = label
    feature.Base = (tip, names)
    prop = "Radius" if fillet else "Size"
    if not fillet:
        feature.ChamferType = "Equal distance"
    setattr(feature, prop, float(plan["size"]))
    build.expected.append((feature, prop, float(plan["size"])))
    if plan.get("sizeExpression"):
        feature.setExpression(prop, expression(build, str(plan["sizeExpression"])))
    _map(
        build,
        plan.get("sizeParameter"),
        {"kind": "property", "object": str(feature.Name), "property": prop},
        1.0,
    )
    _finish(build, plan, body, feature, started)


def _native(build: _Build) -> list[str]:
    _parameters(build)
    builders = {"extrude": _extrude, "revolve": _revolve, "linearPattern": _pattern, "fillet": _edges}
    builders["chamfer"] = _edges
    for feature in build.plan["features"]:
        kind = feature["kind"]
        if kind == "sketch":
            build.sketch_plans[str(feature["id"])] = feature
        elif kind in builders:
            builders[kind](build, feature)
        else:
            raise Unbuildable(f"{feature['label']}: a {kind} is not built natively by the FreeCAD adapter")
    for orphan in list(build.sketch_plans.values()):
        _sketch(build, orphan, _body(build, new=False))
    build.step = "checking the values"
    build.doc.recompute()
    problems: list[str] = []
    for obj, key, want in build.expected:
        if isinstance(key, int):
            got = float(obj.Constraints[key].Value)
            what = f"{obj.Label}: {obj.Constraints[key].Name}"
        elif obj is build.sheet:
            got = float(obj.get(key))
            what = f"{SHEET}.{key}"
        else:
            held = getattr(obj, key)
            got = float(held.Value if hasattr(held, "Value") else held)
            what = f"{obj.Label}: {key}"
        if abs(got - want) > 1e-9 * max(1.0, abs(want)):
            problems.append(f"{what} reads {got!r}, planned {want!r}")
    return problems


def _measure(host: FreeCADHost, doc: Any, expect: dict[str, Any]) -> list[str]:
    problems = [p["message"] for p in host._problems(doc)]
    if problems:
        return problems
    volume = 0.0
    moment = [0.0, 0.0, 0.0]
    for obj in host._solid_holders(doc):
        for solid in obj.Shape.Solids:
            v = float(solid.Volume)
            volume += v
            c = solid.CenterOfMass
            moment = [moment[0] + v * c.x, moment[1] + v * c.y, moment[2] + v * c.z]
    if volume <= 0:
        return ["the part has no solid"]
    want = float(expect["volume"])
    tolerance = float(expect["tolerance"])
    if abs(volume - want) > tolerance * want:
        problems.append(f"volume {volume!r} mm^3, TextoCAD {want!r}")
    size = want ** (1 / 3)
    centroid = [m / volume for m in moment]
    if any(abs(c - float(w)) > tolerance * size for c, w in zip(centroid, expect["centroid"], strict=True)):
        problems.append(f"centroid {centroid}, TextoCAD {expect['centroid']}")
    return problems


def _checked(anchor: Any, plan: Any, attachment: bytes | None) -> tuple[str, Path]:
    """The part's name and the new file's path, after every check that needs nothing built."""
    if not isinstance(plan, dict):
        raise BridgeFailure("BAD_REQUEST", "createPart needs part")
    part_name = str(plan.get("partName") or "")
    if not PART_NAME.match(part_name) or ".." in part_name:
        raise BridgeFailure("BAD_REQUEST", "a part name is a plain file name")
    if not anchor.FileName:
        raise BridgeFailure("BAD_REQUEST", f"save {anchor.Label} first: the new part goes beside it")
    path = Path(str(anchor.FileName)).parent / f"{part_name}.FCStd"
    if path.exists():
        raise BridgeFailure("BAD_REQUEST", f"{path.name} already exists there; nothing is overwritten")
    fallback = plan.get("fallback")
    if fallback is not None and (
        attachment is None
        or len(attachment) != int(fallback["bytes"])
        or hashlib.sha256(attachment).hexdigest() != fallback["sha256"]
    ):
        raise BridgeFailure(
            "BAD_REQUEST", "the attached STEP file does not match the fallback named in the plan"
        )
    return part_name, path


def _try_native(
    host: FreeCADHost, part_name: str, plan: dict[str, Any]
) -> tuple[Any, _Build | None, str | None]:
    """The native build, or why there is none (the half-built document is closed)."""
    losses = plan.get("losses") or []
    if losses:
        return None, None, "not mapped: " + "; ".join(f"{x['item']} ({x['reason']})" for x in losses)
    doc = App.newDocument(_identifier(part_name))
    doc.Label = part_name
    build = _Build(doc, plan)
    try:
        problems = _native(build) or _measure(host, doc, plan["expect"])
        why = "; ".join(problems) if problems else None
    except Unbuildable as error:
        why = str(error)
    except Exception as error:  # noqa: BLE001 (FreeCAD raises plain exceptions; the build falls back)
        why = f"FreeCAD failed while {build.step}: {error}"
    if why is not None:
        App.closeDocument(doc.Name)
        return None, None, why
    return doc, build, None


def _imported(
    host: FreeCADHost, part_name: str, plan: dict[str, Any], attachment: bytes
) -> tuple[Any, float]:
    """The plan's STEP fallback as one body in a new document, checked like a native build."""
    t = time.perf_counter()
    doc = App.newDocument(_identifier(part_name))
    doc.Label = part_name
    folder = Path(tempfile.mkdtemp(dir=host._scratch))
    try:
        step = folder / re.sub(r"[^A-Za-z0-9 _.\-]", "_", Path(str(plan["fallback"]["fileName"])).name)
        step.write_bytes(attachment)
        imported = doc.addObject("Part::Feature", "Imported")
        imported.Shape = Part.read(str(step))
        doc.recompute()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    problems = _measure(host, doc, plan["expect"])
    if problems:
        App.closeDocument(doc.Name)
        raise BridgeFailure(
            "VALIDATION_FAILED", "the STEP fallback does not match TextoCAD either: " + "; ".join(problems)
        )
    return doc, (time.perf_counter() - t) * 1000


def create_part(
    host: FreeCADHost, anchor: Any, envelope: dict[str, Any], attachment: bytes | None
) -> tuple[dict[str, Any], Any, Path]:
    """Builds the plan as a new document saved beside ``anchor``: the reply, the document and its file."""
    plan = envelope.get("part")
    part_name, path = _checked(anchor, plan, attachment)
    assert isinstance(plan, dict)
    active = App.ActiveDocument
    started = time.perf_counter()
    diagnostics: list[dict[str, Any]] = []
    try:
        doc, build, why = _try_native(host, part_name, plan)
        built = build.built if build is not None else []
        if why is not None:
            if plan.get("fallback") is None or attachment is None:
                raise BridgeFailure(
                    "VALIDATION_FAILED",
                    f"the part could not be built as native features ({why}) and the plan has no STEP "
                    "fallback; nothing was made",
                )
            message = f"Built from STEP as one imported body: {why}"
            diagnostics.append({"severity": "warning", "code": "FALLBACK_BODY", "message": message})
            doc, ms = _imported(host, part_name, plan, attachment)
            built = [{"source": "fallback", "name": "Imported", "ms": ms, "status": "fallback"}]
        doc.UndoMode = 1
        doc.clearUndos()
        doc.saveAs(str(path))
    finally:
        _restore(active)
    how = "native" if why is None else "from STEP"
    elapsed = (time.perf_counter() - started) * 1000
    message = f"Built {path.name} ({len(built)} features, {how}) in {elapsed:.1f} ms."
    diagnostics.insert(0, {"severity": "info", "code": "PART_CREATED", "message": message})
    reply = {
        "appliedRevision": host._revision_of(doc),
        "undoLabel": f"TextoCAD {envelope['opId']}",
        "diagnostics": diagnostics,
        "created": [{"kind": "document", "id": str(doc.Uid), "name": str(path)}],
        "built": built,
        "mapped": build.mapped if build is not None else [],
    }
    return reply, doc, path


def _restore(active: Any) -> None:
    if active is not None and active.Name in App.listDocuments():
        App.setActiveDocument(active.Name)
