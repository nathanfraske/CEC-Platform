"""Measure shared copper between native trace arms beyond their same-foil departure."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cached_property, lru_cache
from itertools import combinations, pairwise
import math

from shapely import STRtree
from shapely.geometry import LineString, Point
from shapely.ops import substring, unary_union

from cec_hf_channel import combined_intervals, native_line
from cec_pipeline.dense_pack.channels import polyset

# Maximum sagitta in the native arc and round-edge approximations, in millimeters.
CHORD_MM = 0.00005
NODE_MM = 0.000002  # Same native graph coincidence tolerance as junctions._interior_tangent.


def xy(key):
    return (key[0] / 1e6, key[1] / 1e6)


def key(point):
    return (point.x, point.y)


def parts(geometry):
    if geometry.is_empty:
        return
    if hasattr(geometry, "geoms"):
        for item in geometry.geoms:
            yield from parts(item)
    else:
        yield geometry


def buffer(line, radius):
    # Avoid cancellation in acos(1-e/r) when the radius is much greater than e.
    step = 4 * math.asin(math.sqrt(min(CHORD_MM / (2 * radius), 0.5)))
    return line.buffer(radius, quad_segs=max(1, math.ceil((math.pi / 2) / step)))


@dataclass(frozen=True)
class Edge:
    uuid: str
    a: tuple
    b: tuple
    line: LineString
    width: float
    length: float


class Arm:
    def __init__(self, spans, stop):
        self.spans = spans
        self.stop = stop

    @cached_property
    def line(self):
        points = list(self.spans[0][1].coords)
        for _, line in self.spans[1:]:
            points.extend(list(line.coords)[1:])
        return LineString(points)

    @cached_property
    def width_groups(self):
        groups = defaultdict(list)
        for edge, line in self.spans:
            groups[edge.width].append(line)
        return {width: unary_union(lines) for width, lines in groups.items()}

    def envelope(self, extra_width=0.0):
        return unary_union(
            [buffer(line, (width + extra_width) / 2) for width, line in self.width_groups.items()]
        )

    def record(self):
        return dict(
            uuids=list(dict.fromkeys(edge.uuid for edge, _ in self.spans)),
            start_mm=self.line.coords[0],
            end_mm=self.line.coords[-1],
            length_mm=sum(edge.length for edge, _ in self.spans),
            widths_mm=sorted(self.width_groups),
            end_kind=self.stop,
        )


def planar_graph(tracks, roots, k):
    """Split for traversal at native endpoint-on-interior tees, without modifying the board."""
    cuts = defaultdict(set)
    for root in roots:
        for direction in root["directions"]:
            cuts[direction["uuid"]].add(tuple(direction["at_nm"]))
    graph = defaultdict(list)
    for uuid, item in tracks.items():
        start, end = key(item.GetStart()), key(item.GetEnd())
        if start == end or item.GetWidth() <= 0:
            continue
        line = native_line(item, k, CHORD_MM)
        stations = [(0.0, start), (line.length, end)]
        stations.extend(
            (line.project(Point(xy(p))), p) for p in cuts[uuid] if p not in (start, end)
        )
        for (sa, a), (sb, b) in pairwise(sorted(stations)):
            if sb <= sa:
                continue
            section = substring(line, sa, sb) if len(stations) > 2 else line
            coords = list(section.coords)
            coords[0], coords[-1] = xy(a), xy(b)
            section = LineString(coords)
            length = item.GetLength() / 1e6 * ((sb - sa) / line.length)
            edge = Edge(uuid, a, b, section, item.GetWidth() / 1e6, length)
            graph[a].append(edge)
            graph[b].append(edge)
    return graph


def follow(graph, direction, stops):
    node = tuple(direction["at_nm"])
    heading = math.radians(direction["heading_deg"])
    dx, dy = math.cos(heading), math.sin(heading)

    def alignment(edge):
        pts = edge.line.coords
        a, b = (pts[0], pts[1]) if edge.a == node else (pts[-1], pts[-2])
        length = math.dist(a, b)
        return (dx * (b[0] - a[0]) + dy * (b[1] - a[1])) / length if length else 0

    options = [edge for edge in graph[node] if edge.uuid == direction["uuid"]]
    if not options:
        return None
    edge = max(options, key=alignment)
    seen, spans = set(), []
    while id(edge) not in seen:
        seen.add(id(edge))
        forward = edge.a == node
        spans.append((edge, edge.line if forward else edge.line.reverse()))
        node = edge.b if forward else edge.a
        if node in stops:
            return Arm(spans, stops[node])
        neighbors = graph[node]
        if len(neighbors) != 2:
            return Arm(spans, "endpoint" if len(neighbors) == 1 else "branch")
        edge = next(e for e in neighbors if e is not edge)
    return Arm(spans, "loop")


def intervals(arm, region):
    """Distances use exact PCBNew arc lengths, projected on bounded-error contours."""
    result, offset = [], 0.0
    for edge, line in arm.spans:
        for fragment in parts(line.intersection(region(edge.width))):
            if fragment.geom_type not in ("LineString", "Point"):
                continue
            ends = (Point(fragment.coords[0]), Point(fragment.coords[-1]))
            positions = [offset + line.project(p) * edge.length / line.length for p in ends]
            result.append((min(positions), max(positions)))
        offset += edge.length
    return combined_intervals(result)


class FoilMasks:
    """Index the selected net's registered lands, bores and saved filled-zone metal."""

    def __init__(self, board, group, k):
        net, layer_name = group
        layer = board.GetLayerID(layer_name)
        self.records = []
        self.unknown_fills = []

        def add(kind, owner, shape):
            if not shape.is_empty:
                self.records.append((kind, owner, shape))

        for p in board.GetPads():
            if p.GetNetname() != net or not p.IsOnLayer(layer):
                continue
            label = p.GetParentFootprint().GetReference() + "." + p.GetNumber()
            if p.FlashLayer(layer):
                add("land", label, polyset(p.GetEffectivePolygon(layer)))
            hole = k.SHAPE_POLY_SET()
            if p.TransformHoleToPolygon(hole, 0, round(CHORD_MM * 1e6), k.ERROR_INSIDE):
                add("drill", label, polyset(hole))
        for via in board.GetTracks():
            if (
                not isinstance(via, k.PCB_VIA)
                or via.GetNetname() != net
                or not via.IsOnLayer(layer)
            ):
                continue
            center = Point(xy(key(via.GetPosition())))
            uuid = via.m_Uuid.AsString()
            if via.FlashLayer(layer):
                add("land", uuid, buffer(center, via.GetWidth(layer) / 2e6))
            if via.GetDrillValue() > 0:
                add("drill", uuid, buffer(center, via.GetDrillValue() / 2e6))
        for zone in board.Zones():
            if (
                zone.GetNetname() != net
                or zone.GetIsRuleArea()
                or not zone.GetLayerSet().Contains(layer)
            ):
                continue
            uuid = zone.m_Uuid.AsString()
            if not zone.IsFilled() or zone.NeedRefill():
                self.unknown_fills.append(uuid)
                continue
            from cec_filled_geometry import InvalidNativeFill, polygons
            try:
                shapes = list(polygons(zone, board.GetLayerName(layer), zone.GetFilledPolysList(layer)))
            except InvalidNativeFill:
                self.unknown_fills.append(uuid)
                continue
            for _, island in shapes:
                add("fill", uuid, island)
        self.index = STRtree([shape for _, _, shape in self.records])

    def context(self, geometry):
        hits = [self.records[i] for i in self.index.query(geometry, predicate="intersects")]
        geometry_left = geometry.difference(unary_union([shape for _, _, shape in hits]))
        return dict(
            at_mm=list(geometry.representative_point().coords[0]),
            area_mm2=geometry.area,
            outside_lands_drills_and_fill_mm2=geometry_left.area,
            entirely_covered=geometry_left.is_empty,
            intersections=[
                dict(kind=kind, owner=owner, area_mm2=geometry.intersection(shape).area)
                for kind, owner, shape in sorted(hits, key=lambda hit: hit[:2])
            ],
        )


def compare(first, second, root, land, limit, get_masks):
    arms = (first, second)
    # A single routed loop can be followed in either direction from its own root.
    if [id(e) for e, _ in first.spans] == [id(e) for e, _ in reversed(second.spans)]:
        if land is not None:
            return dict(
                flags=[],
                shared_route=True,
                topology="returns_to_same_land",
                path_outside_land_mm=first.line.difference(land).length,
            )
        return dict(flags=["routed_loop"], shared_route=True, topology="returns_to_free_root")
    # Native track widths can change at any join, so each arm supplies the other
    # with a separate swept envelope for every width which actually occurs.
    reaches, departures = [], []
    for arm, other in (arms, arms[::-1]):
        reaches.append(intervals(arm, lru_cache(None)(other.envelope)))
        land_interval = intervals(arm, lambda width: land) if land is not None else []
        departures.append(
            land_interval[0][1] if land_interval and land_interval[0][0] <= NODE_MM else 0.0
        )
    shared = first.envelope().intersection(second.envelope())
    contacts = list(parts(shared))
    patches = [p for p in contacts if p.geom_type == "Polygon"]
    anchor = land if land is not None else root
    crosses, common_lines = [], []
    for item in parts(first.line.intersection(second.line)):
        if item.geom_type == "Point" and item.distance(anchor) > NODE_MM:
            crosses.append(list(item.coords[0]))
        elif item.geom_type == "LineString":
            outside = item.difference(anchor)
            common_lines.extend(
                list(segment.coords) for segment in parts(outside) if segment.length > NODE_MM
            )
    root_runs = [
        max((b - exit_at for a, b in ranges if a <= exit_at + NODE_MM), default=0.0)
        for ranges, exit_at in zip(reaches, departures)
    ]
    remote = [p for p in contacts if p.distance(anchor) > NODE_MM]
    flags = []
    if crosses:
        flags.append("downstream_centerline_crossing")
    if common_lines:
        flags.append("coincident_centerlines")
    if remote or any(
        len(ranges) > 1 and any(a > exit_at + NODE_MM for a, _ in ranges[1:])
        for ranges, exit_at in zip(reaches, departures)
    ):
        flags.append("separated_copper_contact")
    if max(root_runs) > limit:
        flags.append("long_common_launch")
    report = dict(
        flags=flags,
        shared_route=False,
        contact_intervals_mm=reaches,
        root_land_exit_mm=departures,
        common_launch_mm=[max(0.0, value) for value in root_runs],
        downstream_centerline_crossings_mm=sorted(crosses),
        coincident_centerline_sections_mm=common_lines,
        shared_copper_patches=len(patches),
        separate_copper_patches=sum(p.geom_type == "Polygon" for p in remote),
        separate_copper_contacts=[
            dict(at_mm=list(p.representative_point().coords[0]), area_mm2=p.area) for p in remote
        ],
        shared_copper_area_mm2=shared.area,
    )
    if flags:
        masks = get_masks()
        report["native_copper_context"] = dict(
            contacts=[masks.context(part) for part in contacts],
            centerline_crossings=[masks.context(Point(p)) for p in sorted(crosses)],
            unfilled_or_stale_zones=masks.unknown_fills,
        )
    return report


def measure_overlaps(board, nodes, landings, departures, root_limit, k):
    if not math.isfinite(root_limit) or root_limit < 0:
        raise ValueError("root_overlap_mm must be finite and nonnegative")
    roots = defaultdict(list)
    for row in departures:
        roots[row["net"], row["layer"]].append(row)
    tracks = defaultdict(dict)
    stops = defaultdict(dict)
    anchors = {}
    for (net, layer, x, y), edges in nodes.items():
        group = (edges[0][0].GetNetname(), board.GetLayerName(layer))
        if group not in roots:
            continue
        for t, _, _ in edges:
            tracks[group][t.m_Uuid.AsString()] = t
        for kind, label, item in landings.get((net, layer, x, y), ()):
            stops[group][(x, y)] = kind
            anchors[group, kind, label, key(item.GetPosition())] = (item, layer)
    rows, counts = [], Counter()
    for group, candidates in sorted(roots.items()):
        graph = planar_graph(tracks[group], candidates, k)
        # Build the landing/fill index once per selected net/foil needing interpretation.
        masks = lru_cache(None)(lambda: FoilMasks(board, group, k))
        boundaries = dict(stops[group])
        for row in candidates:
            if row["kind"] == "branch":
                boundaries[tuple(row["at_nm"])] = "branch"
        for row in candidates:
            node = tuple(row["at_nm"])
            root = Point(xy(node))
            land = None
            if row["kind"] != "branch":
                item, layer = anchors[group, row["kind"], row["contact"], node]
                if row["kind"] == "via":
                    land = buffer(root, item.GetWidth(layer) / 2e6)
                else:
                    land = polyset(item.GetEffectivePolygon(layer))
            ordered = sorted(
                row["directions"], key=lambda d: (d["heading_deg"], d["uuid"], d["at_nm"])
            )
            arms = [follow(graph, direction, boundaries) for direction in ordered]
            if any(arm is None for arm in arms):
                raise ValueError(f"Could not follow every native departure at {group} {node}")
            pairs = []
            for (a, first), (b, second) in combinations(enumerate(arms), 2):
                pair = compare(first, second, root, land, root_limit, masks)
                pairs.append(dict(arms=[a, b], **pair))
                counts.update(pair["flags"])
            review = any(pair["flags"] for pair in pairs)
            rows.append(
                dict(
                    net=row["net"],
                    layer=row["layer"],
                    kind=row["kind"],
                    contact=row["contact"],
                    at_nm=row["at_nm"],
                    review=review,
                    arms=[arm.record() for arm in arms],
                    pairs=pairs,
                )
            )
    return dict(
        root_overlap_mm=root_limit,
        chord_error_mm=CHORD_MM,
        counts=dict(
            groups=len(rows),
            reviewed_groups=sum(row["review"] for row in rows),
            pairs=sum(len(row["pairs"]) for row in rows),
            flags=dict(counts),
        ),
        groups=rows,
    )
