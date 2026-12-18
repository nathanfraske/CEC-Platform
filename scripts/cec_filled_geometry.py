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


def _polygon(zone, layer, poly, index):
    from cec_fill_contours import ContourError, contours

    def mm(points):
        return [(x / 1e6, y / 1e6) for x, y in points]

    try:
        boundary, holes = contours(poly, index)
        shell = mm(boundary)
        inner = [mm(ring) for ring in holes]
        for j, points in enumerate(inner):
            hole = sh.Polygon(points)
            if hole.is_empty or not hole.is_valid:
                raise ContourError(sh.is_valid_reason(hole), hole=j)
        shape = sh.Polygon(shell, inner)
        if shape.is_empty or not shape.is_valid or shape.area <= 0:
            raise ContourError(sh.is_valid_reason(shape))
        return shape
    except (ValueError, sh.errors.GEOSException) as exc:
        raise InvalidNativeFill(zone, layer, index, getattr(exc, "hole", None), str(exc)) from exc


def verify_boundary(zone, layer, poly, index, shape, audit):
    """Independently compare integer edges and area before union and drilling."""
    from collections import Counter
    from cec_fill_contours import ContourError, twice_area

    def raw(chain):
        if chain.ArcCount():
            raise ContourError("unlinearized fill boundary")
        return [(p.x, p.y) for p in (chain.CPoint(i) for i in range(chain.PointCount()))]

    def recovered(ring):
        pts = []
        for x, y in ring.coords:
            i, j = round(x * 1e6), round(y * 1e6)
            if (i / 1e6, j / 1e6) != (x, y):
                raise ContourError("noninteger decoded fill boundary")
            pts.append((i, j))
        return pts

    def signature(shell, holes):
        edges = Counter()
        for ring in (shell, *holes):
            for a, b in zip(ring, ring[1:] + ring[:1]):
                if a == b:
                    continue
                # A zero-width bridge walks the identical edge back.
                if edges[b, a]:
                    edges[b, a] -= 1
                else:
                    edges[a, b] += 1
        area = abs(twice_area(shell)) - sum(abs(twice_area(h)) for h in holes)
        return area, +edges

    try:
        before = signature(
            raw(poly.COutline(index)),
            [raw(poly.CHole(index, j)) for j in range(poly.HoleCount(index))],
        )
        after = signature(recovered(shape.exterior), [recovered(h) for h in shape.interiors])
        if before[0] <= 0 or before != after:
            raise ContourError("decoded fill boundary or integer area changed")
        error = abs(shape.area - before[0] / 2e12)
        if not error <= 1e-7:
            raise ContourError("decoded fill area lost precision")
    except (ValueError, sh.errors.GEOSException) as exc:
        raise InvalidNativeFill(zone, layer, index, None, str(exc)) from exc
    row = audit.setdefault(
        layer, dict(outlines=0, holes=0, decoded_holes=0, max_area_error_mm2=0.0)
    )
    row["outlines"] += 1
    row["holes"] += len(shape.interiors)
    row["decoded_holes"] += len(shape.interiors) - poly.HoleCount(index)
    row["max_area_error_mm2"] = max(row["max_area_error_mm2"], error)


def _outside(poly, index, region):
    # A local coupon may ignore only a wholly disjoint linear contour,
    # including all of its explicit holes. Missing or curved bounds fail closed.
    points = []
    for chain in [
        poly.COutline(index),
        *(poly.CHole(index, j) for j in range(poly.HoleCount(index))),
    ]:
        if chain.ArcCount() or not chain.PointCount():
            return False
        for j in range(chain.PointCount()):
            p = chain.CPoint(j)
            points.append((p.x / 1e6, p.y / 1e6))
    return region.disjoint(sh.MultiPoint(points).envelope)


def polygons(zone, layer, poly, region=None):
    """Validate each saved outline with its own holes before any union."""
    for i in range(poly.OutlineCount()):
        try:
            shape = _polygon(zone, layer, poly, i)
        except InvalidNativeFill:
            if region is not None and _outside(poly, i, region):
                continue
            raise
        yield i, shape


def invalid_outlines(zone, layer, poly):
    """Diagnostic-only pass. Never return partial copper from a failed field."""
    for i in range(poly.OutlineCount()):
        try:
            _polygon(zone, layer, poly, i)
        except InvalidNativeFill as exc:
            yield exc.finding


def rings(zone, layer, poly, region=None):
    """Index holes separately for fast HF queries after validating ownership."""
    for i, shape in polygons(zone, layer, poly, region):
        yield i, sh.Polygon(shape.exterior), [sh.Polygon(ring) for ring in shape.interiors]


def _boundary_tie(shape, window, exact, center_test):
    """Prove the same single open cut and material side at machine precision.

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
    # Clip the source edges independently of the area overlay. A bend away
    # from the tie is immaterial if *all* edges survive in order. Require
    # exactly one simple rim-to-rim path and one segment near the sample.
    chord = sh.intersection(boundary, window)
    rim = window.boundary
    if (
        chord.geom_type != "LineString"
        or not chord.is_simple
        or chord.is_closed
        or not rim.covers(chord.boundary)
        or not chord.intersection(rim).equals(chord.boundary)
        or not chord.equals(exact.boundary.difference(rim))
    ):
        return None
    nearby = [
        [a, b]
        for a, b in zip(chord.coords, list(chord.coords)[1:])
        if sh.LineString([a, b]).distance(point) <= limit
    ]
    if len(nearby) != 1 or any(point.distance(sh.Point(p)) <= limit for p in nearby[0]):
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
        tied_segment_mm=nearby[0],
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
