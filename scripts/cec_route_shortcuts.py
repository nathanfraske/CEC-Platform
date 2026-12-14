"""Find nonlocal overlaps on open planar trace runs, independently of cap angles.

A witness challenges the uniqueness of a measured centerline path. Its nominal
detour is neither a new path length nor a delay correction. Branches end runs.
Closed runs, vias, pads and pours retain their separate topology checks.
"""

from collections import defaultdict
import math

from shapely import LineString, Point, STRtree
from shapely.errors import GEOSException
from shapely.ops import nearest_points

from cec_native_track_ports import segment_distance_squared
from cec_kelvin_copper_cut import ERROR_NM, Unknown, _Work, _shape

# Separate the local corner region from a potential remote bypass. No
# minimum overlap depth is required for a confirmed positive-area contact.
DETOUR_MM = 0.10
CHORD_MM = 0.00005


def uid(item):
    return item.m_Uuid.AsString()


def endpoints(item):
    return tuple((p.x, p.y) for p in (item.GetStart(), item.GetEnd()))


def _joins(items, ends, incident, work):
    """Pair unique free tips only where both lower copper sets cover the gap."""
    tips = sorted(p for p, rows in incident.items() if len(rows) == 1)
    if len(tips) < 2:
        return {}
    points = [Point(p) for p in tips]
    tree = STRtree(points)
    matches = {}
    for i, point in enumerate(points):
        hits = tree.query(point, predicate="dwithin", distance=ERROR_NM)
        work.contact()
        if len(hits) == 2:
            matches[i] = int(hits[0] if hits[1] == i else hits[1])
    joins = {}
    for i, j in matches.items():
        if j < i or matches.get(j) != i:
            continue
        a, b = tips[i], tips[j]
        left, right = items[incident[a][0]], items[incident[b][0]]
        if b in ends[uid(left)] or left.GetNetCode() != right.GetNetCode():
            continue
        lid = left.GetLayer()
        bridge = LineString([a, b])
        if all(_shape(item, lid, False, work).contains(bridge) for item in (left, right)):
            joins[a], joins[b] = b, a
    return joins


def _runs(items, work):
    ends = {key: endpoints(t) for key, t in items.items()}
    incident = defaultdict(list)
    for key, (a, b) in ends.items():
        incident[a].append(key)
        incident[b].append(key)
    joins = _joins(items, ends, incident, work)
    visited = set()
    for start in sorted(p for p in incident if len(incident[p]) != 2 and p not in joins):
        for key in sorted(incident[start]):
            if key in visited:
                continue
            here, run = start, []
            while key not in visited:
                visited.add(key)
                a, b = ends[key]
                run.append((items[key], here == a))
                other = b if here == a else a
                here = joins.get(other, other)
                if other in joins:
                    key = incident[here][0]
                elif len(incident[here]) == 2:
                    first, second = incident[here]
                    key = first if second == key else second
                else:
                    break
            if here != start and len(run) >= 3:
                yield run


def _contact(a, b, work, gap, span, midpoint):
    lid = a.GetLayer()
    if a.GetClass() == b.GetClass() == "PCB_TRACK":
        # A pair of straight capsules can be tested exactly in integer nm.
        # In particular, an external tangent has no area even if the
        # circumscribed polygons meet across the numerical guard.
        d2 = segment_distance_squared(*endpoints(a), *endpoints(b))
        if 4 * d2 >= (a.GetWidth() + b.GetWidth()) ** 2:
            return None
    try:
        low = _shape(a, lid, False, work).intersection(_shape(b, lid, False, work))
        if low.area > 0:
            p = low.representative_point()
            xy, area = [p.x / 1e6, p.y / 1e6], low.area / 1e12
        elif _shape(a, lid, True, work).disjoint(_shape(b, lid, True, work)):
            return None
        else:
            xy, area = midpoint, None
    except (Unknown, GEOSException):
        xy, area = midpoint, None
    confirmed = area is not None
    return dict(
        type="copper_shortcut" if confirmed else "copper_shortcut_unverified",
        net=a.GetNetname(),
        layer=a.GetLayerName(),
        at_mm=xy,
        track_uuids=sorted([uid(a), uid(b)]),
        widths_mm=sorted({t.GetWidth() / 1e6 for t in (a, b)}),
        lower_overlap_mm2=area,
        centerline_span_mm=span,
        nearest_gap_mm=gap,
        nominal_bypass_mm=span - gap,
        delay_qualified=False,
        retirement_or_shortcut_authorized=False,
        message=(
            "Non-neighboring traces overlap across a routed detour. Resolve before timing."
            if confirmed
            else "Cannot exclude a nonlocal copper contact. Verify the swept copper before timing."
        ),
    )


def _scan_run(run, work):
    import pcbnew
    from cec_hf_channel import native_line

    lines, stations, widths = [], [0.0], []
    for item, forward in run:
        line = native_line(item, pcbnew, chord_mm=CHORD_MM)
        if line.length <= 0 or item.GetWidth() <= 0:
            raise ValueError("invalid_planar_shortcut_geometry")
        lines.append(line if forward else line.reverse())
        stations.append(stations[-1] + item.GetLength() / 1e6)
        widths.append(item.GetWidth() / 1e6)
    tree, widest = STRtree(lines), max(widths)

    def station(i, point):
        return stations[i] + lines[i].project(point, normalized=True) * (
            stations[i + 1] - stations[i]
        )

    for i, (a, _) in enumerate(run):
        # The centerline is a broad phase only. Widen for both rounded
        # centers and chord errors before testing actual native strokes.
        slack = 2 * (ERROR_NM / 1e6 + CHORD_MM)
        radius = (widths[i] + widest) / 2 + slack
        for j in sorted(tree.query(lines[i], predicate="dwithin", distance=radius)):
            if j <= i + 1:
                continue
            work.contact()
            j = int(j)
            b = run[j][0]
            x, y = nearest_points(lines[i], lines[j])
            gap = x.distance(y)
            if gap > (widths[i] + widths[j]) / 2 + slack:
                continue
            # Parallel folds can have a continuum of closest pairs. The
            # arbitrary pair at the hairpin may conceal the entire overlap.
            span = station(j, y) - station(i, x)
            if a.GetClass() == b.GetClass() == "PCB_TRACK":
                for p, q in (
                    nearest_points(Point(lines[i].coords[0]), lines[j]),
                    nearest_points(lines[i], Point(lines[j].coords[-1])),
                ):
                    if p.distance(q) <= gap + 1e-10:
                        span = max(span, station(j, q) - station(i, p))
            if span - gap <= DETOUR_MM:
                continue
            row = _contact(a, b, work, gap, span, [(x.x + y.x) / 2, (x.y + y.y) / 2])
            if row:
                yield row


def shortcuts(tracks, *, touched=None):
    """Inventory every witness. Overlapping detours must never be added together."""
    groups = defaultdict(dict)
    for t in tracks:
        if t.GetClass() in ("PCB_TRACK", "PCB_ARC") and t.GetNetname():
            group = groups[t.GetNetname(), t.GetLayer()]
            if uid(t) in group:
                raise ValueError("duplicate_planar_shortcut_identity")
            group[uid(t)] = t
    result = []
    selected = (
        None
        if touched is None
        else {net for (net, _), items in groups.items() if not touched.isdisjoint(items)}
    )
    for (net, _), items in sorted(groups.items()):
        if len(items) < 3 or selected is not None and net not in selected:
            continue
        work = _Work(math.inf)
        for run in _runs(items, work):
            result.extend(_scan_run(run, work))
    return result
