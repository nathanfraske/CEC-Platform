"""Conservative copper for native circular strokes with unusable polygonization."""

from itertools import pairwise
import math


def _circle(arc):
    """The saved through-three-points circle, with integer differences before division."""
    a, b, c = (p() for p in (arc.GetStart, arc.GetMid, arc.GetEnd))
    dx, dy = b.x - a.x, b.y - a.y
    ex, ey = c.x - a.x, c.y - a.y
    den = 2 * (dx * ey - dy * ex)
    if not den:
        raise ValueError("degenerate_arc_points")
    d2, e2 = dx * dx + dy * dy, ex * ex + ey * ey
    x = a.x + (d2 * ey - e2 * dy) / den
    y = a.y + (e2 * dx - d2 * ex) / den
    start, mid, end = (math.atan2(p.y - y, p.x - x) for p in (a, b, c))
    sweep = (end - start) % math.tau
    if (mid - start) % math.tau > sweep:
        sweep -= math.tau
    return x, y, math.hypot(a.x - x, a.y - y), start, sweep


def arc_bounds(arc, *, error_nm=1000, guard_nm=2, check=lambda: None, max_vertices=200000):
    """Return lower and upper sets in nm and a replayable construction record.

    The endpoints of each chord carry inscribed and circumscribed disks.
    Their convex hulls bracket the round-capped chord. Offset the radii by
    the maximum distance from chord to arc in either direction (sagitta).
    Union across chords. This works even for a bend tighter than half-width.
    Account for KiCad's rounded native center independently of the saved arc.
    """
    from shapely import MultiPoint, union_all

    check()
    if arc.GetClass() != "PCB_ARC" or error_nm <= 0 or guard_nm < 2:
        raise ValueError("expected_native_arc_bound_parameters")
    arc_width = arc.GetWidth()
    half = arc_width / 2
    center, start = arc.GetCenter(), arc.GetStart()
    native = (
        center.x,
        center.y,
        arc.GetRadius(),
        math.atan2(start.y - center.y, start.x - center.x),
        math.radians(arc.GetAngle().AsDegrees()),
    )
    saved = _circle(arc)
    if (
        not all(math.isfinite(v) for v in (*saved, *native, half))
        or not 0 < half <= 2**31
        or native[4] * saved[4] <= 0
    ):
        raise ValueError("unresolved_native_arc")
    # Use the same parameter stations on both circles. Linear interpolation
    # never increases the maximum station discrepancy. One set of capsules
    # therefore encloses both, with no reliance on which center KiCad rounds.
    radius = max(saved[2], native[2])
    sweep = max(abs(saved[4]), abs(native[4]))
    if not (0 < radius <= 2**32 and 0 < sweep <= math.tau):
        raise ValueError("unsupported_arc_extent")
    tolerance = min(error_nm / 4, half / 16)
    # 1 - cos(t) <= t^2 / 2
    count = math.ceil(sweep / max(1e-12, min(math.pi / 2, math.sqrt(8 * tolerance / radius))))
    if count > 4096:
        raise ValueError("arc_subdivision_limit")

    def sample(circle, i):
        x, y, r, angle, span = circle
        theta = angle + span * i / count
        return x + r * math.cos(theta), y + r * math.sin(theta)

    points = [sample(saved, i) for i in range(count + 1)]
    deviation = max(math.dist(p, sample(native, i)) for i, p in enumerate(points))
    sagitta = radius * (sweep / count) ** 2 / 8
    offset = deviation + sagitta + guard_nm
    if offset > error_nm or offset >= half:
        raise ValueError("arc_centerline_agreement_unproved")
    sides = max(8, math.ceil(math.pi / math.acos((half + offset) / (half + offset + tolerance))))
    vertices = 4 * sides * count
    if vertices > max_vertices:
        raise ValueError("arc_vertex_budget_exhausted")
    unit = [(math.cos(i * math.tau / sides), math.sin(i * math.tau / sides)) for i in range(sides)]

    def stroke(r):
        capsules = []
        for pair in pairwise(points):
            check()
            capsules.append(
                MultiPoint([(x + r * u, y + r * v) for x, y in pair for u, v in unit]).convex_hull
            )
        shape = union_all(capsules)
        if shape.is_empty or not shape.is_valid or shape.area <= 0:
            raise ValueError("invalid_arc_envelope")
        return shape

    lower = stroke(half - offset)
    upper = stroke((half + offset) / math.cos(math.pi / sides))
    if not upper.covers(lower):
        raise ValueError("non_nested_arc_envelopes")
    return {False: lower, True: upper}, dict(
        uuid=arc.m_Uuid.AsString(),
        net=arc.GetNetname(),
        layer=int(arc.GetLayer()),
        method="round_stroke_chord_envelopes",
        segments=count,
        disk_sides=sides,
        max_chord_sagitta_nm=sagitta,
        max_station_difference_nm=deviation,
        radial_guard_nm=offset,
        vertices=vertices,
    )
