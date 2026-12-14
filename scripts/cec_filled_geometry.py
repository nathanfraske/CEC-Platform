"""Validate saved copper before union and clip valid metal without topology repairs."""

import math
import re

import shapely as sh


class InvalidNativeFill(ValueError):
    """Keep the offending zone and ring attached to incomplete measurements."""

    def __init__(self, zone, layer, outline, hole, reason):
        self.finding = dict(
            net=zone.GetNetname(),
            layer=layer,
            zone_uuids=[zone.m_Uuid.AsString()],
            outline=outline,
            hole=hole,
            reason=reason,
        )
        location = re.search(r"\[([-+0-9.eE]+) ([-+0-9.eE]+)\]", reason)
        if location:
            self.finding["at_mm"] = [float(v) for v in location.groups()]
        super().__init__(
            f"Invalid native reference outline on {layer} for {zone.GetNetname()} "
            f"zone {zone.m_Uuid.AsString()} outline {outline} hole {hole}: {reason}"
        )


def rings(zone, layer, poly, region=None):
    """Read an unfractured copy. A later union can hide an invalid individual ring."""

    def polygon(chain, outline, hole=None):
        points = [
            (p.x / 1e6, p.y / 1e6) for p in (chain.CPoint(i) for i in range(chain.PointCount()))
        ]
        try:
            shape = sh.Polygon(points)
        except (sh.errors.GEOSException, ValueError) as exc:
            raise InvalidNativeFill(zone, layer, outline, hole, str(exc)) from exc
        if shape.is_empty or not shape.is_valid:
            # Only withhold a bad outline outside a local coupon if its entire
            # bounding box is disjoint. Preserve the ordering of all valid shapes.
            if region is not None and not shape.is_empty and not region.intersects(shape.envelope):
                return None
            reason = "empty ring" if shape.is_empty else sh.is_valid_reason(shape)
            raise InvalidNativeFill(zone, layer, outline, hole, reason)
        return shape

    for i in range(poly.OutlineCount()):
        shell = polygon(poly.COutline(i), i)
        if shell is not None:
            holes = (polygon(poly.CHole(i, j), i, j) for j in range(poly.HoleCount(i)))
            yield i, shell, [hole for hole in holes if hole is not None]


def _boundary_tie(shape, window, exact, center_test):
    """Prove the same single straight cut and material side at machine precision.

    A rounded line/rectangle intersection can put an interior point exactly
    on the edge or vice versa. The distance test only selects candidates.
    Require identical interior linework and classify both open halves against
    the original material. Never move a vertex or grow the metal.
    """
    x, y, inside = center_test
    point = sh.Point(x, y)
    if (
        exact.geom_type != "Polygon"
        or exact.is_empty
        or exact.interiors
        or not window.contains(point)
        or not window.covers(exact)
        or bool(sh.contains_xy(shape, x, y)) != inside
    ):
        return None
    # A few last-place steps of the actual coordinates, far below a native nm.
    limit = 4 * max(math.ulp(v) for v in window.bounds)
    boundary = shape.boundary
    source_gap = point.distance(boundary)
    clip_gap = point.distance(exact.boundary)
    if not (source_gap <= limit and clip_gap <= limit < 1e-6):
        return None
    # Clip the *source edges* independently of the area overlay. Multiple
    # crossings, tangencies, holes or bends inside this cell are not covered.
    chord = sh.intersection(boundary, window)
    rim = window.boundary
    if (
        chord.geom_type != "LineString"
        or len(chord.coords) != 2
        or not rim.covers(chord.boundary)
        or not chord.equals(exact.boundary.difference(rim))
    ):
        return None
    other = window.difference(exact)
    if (
        other.geom_type != "Polygon"
        or other.is_empty
        or other.interiors
        or not shape.contains(exact.representative_point())
        or not shape.disjoint(other.representative_point())
    ):
        return None
    return dict(
        center_mm=[float(x), float(y)],
        source_inside=bool(inside),
        source_edge_distance_mm=source_gap,
        clip_edge_distance_mm=clip_gap,
        limit_mm=limit,
        chord_mm=[list(p) for p in chord.coords],
    )


def clip_rectangle(shape, bounds, window, label, *, center_test=None, on_boundary_tie=None):
    """Retry failed clips and clips that disagree with a known interior sample.

    Callers validate the full input once. For a point strictly inside the
    window, clipping must preserve membership in the interior of the metal.
    A valid-looking sliver can replace the entire cell in a fast rectangle cut.
    """

    def consistent(piece):
        if center_test is None:
            return True
        x, y, inside = center_test
        return bool(sh.contains_xy(piece, x, y)) == inside

    try:
        clipped = sh.clip_by_rect(shape, *bounds)
    except sh.errors.GEOSException:
        # A cut through a vertex can fail while GEOS constructs the result ring.
        clipped = None
    if clipped is not None and clipped.is_valid and consistent(clipped):
        return clipped, False
    try:
        exact = sh.intersection(shape, window)
    except sh.errors.GEOSException as exc:
        raise ValueError(f"exact_clip_failed:{label}:{exc}") from exc
    if not exact.is_valid:
        raise ValueError(f"invalid_exact_clip:{label}:{sh.is_valid_reason(exact)}")
    if not consistent(exact):
        try:
            proof = _boundary_tie(shape, window, exact, center_test)
        except sh.errors.GEOSException as exc:
            raise ValueError(f"exact_clip_center_disagrees:{label}") from exc
        if proof is None:
            raise ValueError(f"exact_clip_center_disagrees:{label}")
        if on_boundary_tie is not None:
            on_boundary_tie(label, proof)
    return exact, True
