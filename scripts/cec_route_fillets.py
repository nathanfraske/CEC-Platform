"""Positive proof for a narrowly defined false cap contact across one fillet.

A short straight's *far* cap may face back towards the preceding track.
The measured angle can then be the bend angle instead of the angle between
outward rays at a junction. Keep the original observation for inspection.
"""

from collections import defaultdict
from itertools import pairwise
import math

from shapely import MultiPoint, union_all
from shapely.errors import GEOSException

from cec_arc_copper import _circle, arc_bounds
from cec_kelvin_copper_cut import ERROR_NM, GUARD_NM
from cec_route_shortcuts import endpoints, uid

MAX_LOCAL_ITEMS = 8


def _heading(item, forward, native):
    """Oriented initial heading and signed turn of a simple native stroke."""
    a, b = endpoints(item)
    if item.GetClass() == "PCB_TRACK":
        if a == b:
            raise ValueError("degenerate_straight")
        start, turn = math.atan2(b[1] - a[1], b[0] - a[0]), 0.0
    else:
        _, _, radius, angle, turn = _circle(item)
        if min(radius, item.GetRadius()) <= item.GetWidth() / 2 + ERROR_NM:
            raise ValueError("tight_inner_bend")
        if native:
            center = item.GetCenter()
            angle = math.atan2(a[1] - center.y, a[0] - center.x)
            turn = item.GetAngle().AsRadians()
        start = angle + math.copysign(math.pi / 2, turn)
    return (start, turn) if forward else (start + turn + math.pi, -turn)


def _box(item):
    r = item.GetBoundingBox()
    return r.GetLeft(), r.GetTop(), r.GetRight(), r.GetBottom()


def _touch(a, b):
    return a[0] <= b[2] and a[2] >= b[0] and a[1] <= b[3] and a[3] >= b[1]


def _simple_chain(items):
    """Every possible local neighbor must be on the same open, smooth run."""
    incident = defaultdict(list)
    for key, item in items.items():
        for point in endpoints(item):
            incident[point].append(key)
    tips = sorted(p for p, ids in incident.items() if len(ids) == 1)
    if len(tips) != 2 or any(len(ids) > 2 for ids in incident.values()):
        return None
    path, jumps = [], []
    point, previous, total = tips[0], [], 0.0
    while point != tips[1]:
        (key,) = (k for k in incident[point] if k not in path)
        item = items[key]
        a, b = endpoints(item)
        # Bound both the saved three-point arc and KiCad's rounded center.
        headings = [_heading(item, point == a, native) for native in (False, True)]
        if previous:
            jumps.append(
                max(
                    abs(math.degrees(math.remainder(heading - prev, math.tau)))
                    for (heading, _), prev in zip(headings, previous)
                )
            )
        total += max(abs(math.degrees(turn)) for _, turn in headings)
        previous = [heading + turn for heading, turn in headings]
        point = b if point == a else a
        path.append(key)
    if len(path) != len(items) or max(jumps) > 1 or total + sum(jumps) > 90:
        return None
    return path, jumps, total


def _strokes(item):
    """Tight bounds for short links between two neighboring fillets."""
    if item.GetClass() == "PCB_ARC":
        shapes, _ = arc_bounds(item, error_nm=125)
        return shapes
    # The convex hull of two equal disks is a capsule. Inscribe and
    # circumscribe their polygons, including the native rounding guard.
    sides = 128
    unit = [(math.cos(i * math.tau / sides), math.sin(i * math.tau / sides)) for i in range(sides)]

    def stroke(r):
        return MultiPoint(
            [(x + r * u, y + r * v) for x, y in endpoints(item) for u, v in unit]
        ).convex_hull

    radius = item.GetWidth() / 2
    if radius <= GUARD_NM:
        raise ValueError("unresolved_capsule")
    return {
        False: stroke(radius - GUARD_NM),
        True: stroke((radius + GUARD_NM) / math.cos(math.pi / sides)),
    }


def _proof(row, traces, obstacles):
    a, b = row["track_uuids"]
    left, right = traces[a], traces[b]
    width = left.GetWidth()
    if right.GetWidth() != width:
        return None
    starts, ends = set(endpoints(left)), set(endpoints(right))
    arcs = [
        t
        for t in traces.values()
        if t.GetClass() == "PCB_ARC"
        and starts.intersection(endpoints(t))
        and ends.intersection(endpoints(t))
    ]
    if len(arcs) != 1 or arcs[0].GetLength() > 2 * width:
        return None
    arc = arcs[0]
    # Include both tested caps, even when they are not the two arc ends.
    pts = [*endpoints(arc), *row["native_endpoint_positions_nm"]]
    r = width / 2 + ERROR_NM
    x, y = zip(*pts)
    # Chord sagitta bounds the arc before the more expensive envelope proof.
    _, _, radius, _, turn = _circle(arc)
    if abs(turn) > math.pi / 2:
        return None
    r += radius * turn**2 / 8
    region = (min(x) - r, min(y) - r, max(x) + r, max(y) + r)
    if any(_touch(region, box) for box in obstacles):
        return None
    local = {key: t for key, t in traces.items() if _touch(region, _box(t))}
    if not {a, b, uid(arc)} <= local.keys() or len(local) > MAX_LOCAL_ITEMS:
        return None
    if any(t.GetWidth() != width or t.GetNetCode() != left.GetNetCode() for t in local.values()):
        return None
    chain = _simple_chain(local)
    if chain is None:
        return None
    path, jumps, total = chain
    bounds = [_strokes(local[key]) for key in path]
    # Test full strokes, not just disks at the two reported endpoints. Even
    # a smooth chain must not hide a second overlap outside the intervening
    # swept material. Necessary joins must also have positive lower contact.
    for first, second in pairwise(bounds):
        if first[False].intersection(second[False]).area <= 0:
            return None
    area = None
    for i, first in enumerate(bounds):
        for j in range(i + 2, len(path)):
            common = first[True].intersection(bounds[j][True])
            if common.is_empty:
                continue
            between = union_all([s[False] for s in bounds[i + 1 : j]])
            if not between.covers(common):
                return None
            if {path[i], path[j]} == {a, b}:
                if j != i + 2 or path[i + 1] != uid(arc) or common.area <= 0:
                    return None
                area = common.area / 1e12
    if area is None:
        return None
    return dict(
        arc_uuid=uid(arc),
        arc_length_mm=arc.GetLength() / 1e6,
        ordered_track_uuids=path,
        max_tangent_jump_deg=max(jumps),
        absolute_turn_deg=total + sum(jumps),
        upper_overlap_mm2=area,
        all_nonadjacent_overlaps_contained=True,
    )


def classify(board, observations, allowed):
    """Separate proved fillets. Unsupported or ambiguous cases keep their original severity."""
    candidates = {
        r["net"]
        for r in observations
        if r["net"] in allowed and r["type"] == "offset_acute_contact"
    }
    if not candidates:
        return observations, []
    traces, obstacles = defaultdict(dict), defaultdict(list)
    for item in board.GetTracks():
        net = item.GetNetname()
        if net not in candidates:
            continue
        if item.GetClass() in ("PCB_TRACK", "PCB_ARC"):
            traces[net, item.GetLayer()][uid(item)] = item
        else:
            obstacles[net].append(_box(item))
    # Over-refuse on other foils and on the entire zone extent. No guessed
    # flash state or fill reconstruction can turn a branch into a fillet.
    for item in [*board.GetPads(), *board.Zones()]:
        if item.GetNetname() in candidates:
            obstacles[item.GetNetname()].append(_box(item))
    findings, proved = [], []
    for row in observations:
        proof, net = None, row["net"]
        if net in candidates and row["type"] == "offset_acute_contact":
            try:
                layer = board.GetLayerID(row["layer"])
                if (net, layer) in traces:
                    proof = _proof(row, traces[net, layer], obstacles[net])
            except (ValueError, GEOSException):
                pass
        if proof is None:
            findings.append(row)
        else:
            proved.append(
                dict(
                    row,
                    severity="review",
                    fillet=proof,
                    message="The full cap overlap is contained inside a tangent fillet. No exposed acute join here.",
                )
            )
    return findings, proved
