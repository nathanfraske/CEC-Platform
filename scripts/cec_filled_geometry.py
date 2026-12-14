"""Validate saved copper before union and clip valid metal without topology repairs."""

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


def clip_rectangle(shape, bounds, window, label, *, center_test=None):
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
        raise ValueError(f"exact_clip_center_disagrees:{label}")
    return exact, True
