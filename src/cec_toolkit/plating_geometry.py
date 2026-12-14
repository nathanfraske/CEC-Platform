"""Nominal face geometry for pad/plating review, in mm.

A rounded box is the Minkowski sum of a rectangular core and a disk.
A point and segment are valid degenerate cores for circles and slots.
"""

from dataclasses import dataclass
import math

import shapely as sh
from shapely.ops import nearest_points

from .assembly_layers import CHORD_NM, _shape

EPS = 1e-9


@dataclass(frozen=True)
class Region:
    core: object
    radius: float = 0.0
    error: float = 0.0

    @property
    def bounds(self):
        x, y, u, v = self.core.bounds
        r = self.radius + self.error
        return sh.box(x - r, y - r, u + r, v + r)

    def inset(self, point):
        """Signed distance from a point to the outside. Inside is positive."""
        if self.core.geom_type in ("Polygon", "MultiPolygon") and self.core.contains(point):
            return self.radius + self.core.boundary.distance(point)
        return self.radius - self.core.distance(point)


def _hull(points):
    return sh.MultiPoint(points).convex_hull


def pad_shape(pad, layer, k, expansion=0):
    kind = pad.GetShape(layer)
    size = pad.GetSize(layer)
    w, h = size.x / 2e6, size.y / 2e6
    if (kind == k.PAD_SHAPE_CIRCLE and w == h) or kind == k.PAD_SHAPE_OVAL:
        radius = min(w, h)
    elif kind == k.PAD_SHAPE_ROUNDRECT:
        radius = pad.GetRoundRectCornerRadius(layer) / 1e6
    elif kind == k.PAD_SHAPE_RECT:
        radius = 0.0
    else:
        return Region(_shape(pad, layer, expansion), error=CHORD_NM / 1e6)
    # Use the native polygon for expanded rectangles and nontrivial mask
    # offsets. The plotter controls corner treatment on those apertures.
    if expansion and kind not in (k.PAD_SHAPE_CIRCLE, k.PAD_SHAPE_OVAL):
        return Region(_shape(pad, layer, expansion), error=CHORD_NM / 1e6)
    if not 0 <= radius <= min(w, h) or min(w, h) + expansion / 1e6 <= 0:
        raise ValueError("invalid_pad_dimensions")
    pos = pad.ShapePos(layer)
    angle = math.radians(-pad.GetOrientationDegrees())
    c, s = math.cos(angle), math.sin(angle)
    dx, dy = w - radius, h - radius
    points = [
        (pos.x / 1e6 + c * x - s * y, pos.y / 1e6 + s * x + c * y)
        for x in [-dx, dx]
        for y in [-dy, dy]
    ]
    return Region(_hull(points), radius + expansion / 1e6)


def capsule(bore):
    a, b = bore["axis_mm"]
    return Region(sh.Point(a) if a == b else sh.LineString([a, b]), bore["bore_width_mm"] / 2)


def classify(gap, margin, error=0):
    if gap < -error - EPS:
        return "overlap"
    if gap <= error + EPS:
        return "uncertain" if error else "touch"
    return "near" if gap <= margin + error + EPS else "clear"


def measure(a, b, margin):
    """Return signed separation or penetration and the nearest clearance line.

    For intersecting convex cores, the distance to the boundary of the
    Minkowski difference is the minimum separating translation. For arbitrary
    polygons avoid convexifying voids and report a lower bound on penetration.
    """
    x, y = a.core, b.core
    d = x.distance(y)
    basis = "nominal"
    if d > 0:
        gap = d - a.radius - b.radius
    elif y.geom_type == "Point":
        gap = -a.inset(y) - b.radius
    elif x.geom_type == "Point":
        gap = -b.inset(x) - a.radius
    elif not a.error and not b.error:
        diff = _hull(
            [
                (ax - bx, ay - by)
                for ax, ay in sh.get_coordinates(x)
                for bx, by in sh.get_coordinates(y)
            ]
        )
        gap = -a.radius - b.radius
        if diff.geom_type == "Polygon":
            gap -= diff.boundary.distance(sh.Point(0, 0))
    else:
        common = x.intersection(y)
        if common.is_empty:
            raise ValueError("inconsistent_contact")
        p = common.representative_point()
        gap = -a.inset(p) - b.inset(p)
        basis = "overlap_lower_bound"
    error = a.error + b.error
    row = dict(
        gap_mm=round(gap, 9),
        relation=classify(gap, margin, error),
        basis=basis if not error or basis != "nominal" else "polygon",
        error_mm=error,
    )
    if gap > EPS:
        p, q = nearest_points(x, y)
        ux, uy = (q.x - p.x) / d, (q.y - p.y) / d
        row["nearest_mm"] = [
            [round(p.x + ux * a.radius, 9), round(p.y + uy * a.radius, 9)],
            [round(q.x - ux * b.radius, 9), round(q.y - uy * b.radius, 9)],
        ]
    return row


def interception(land, bore, margin):
    row = measure(land, bore, margin)
    axis = bore.core
    center = axis.centroid
    inset = land.inset(center)
    # The least inset endpoint controls containment for a convex pad. For a
    # nonconvex pad require the entire axis to clear every contour and hole.
    if land.error and axis.geom_type != "Point":
        if not land.core.covers(axis):
            edge = None
        else:
            edge = land.core.boundary.distance(axis) - bore.radius
    else:
        edge = min(land.inset(sh.Point(pt)) for pt in axis.coords) - bore.radius
    state = row["relation"]
    if state == "overlap":
        if edge is None or edge < -land.error - EPS:
            state = "crosses_edge"
        elif land.error and edge <= land.error + EPS:
            state = "uncertain"
        else:
            state = "contained"
    return dict(
        row,
        placement=state,
        center_inset_mm=round(inset, 9),
        containment_mm=None if edge is None else round(edge, 9),
    )
