"""Locate parallel same-net paths in explicit native routed copper.

Planar loops are enclosed pockets in the union of traces, arcs, and their
lands. Copper union counts one pocket once, including offset contacts and
branches that rejoin a track mid-span. The barrel graph separately finds a
cycle basis across foils. A loop describes topology. Current sharing, Kelvin
sense, intentional shielding, pours, and timing determine whether to change it.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
import math

from shapely import STRtree, get_parts, make_valid, union_all
from shapely.geometry import Polygon

from cec_assembly_envelope import polygon_from_native
from cec_fill_witness import disk_witness


# A 1 µm native polygonization tolerance and a 1 nm union grid keep the
# geometry deterministic. Very small pockets are counted separately so that
# tessellation crumbs cannot masquerade as actionable loops.
SHAPE_ERROR_NM = 1_000
GRID_MM = 1e-6
MIN_POCKET_MM2 = .001


@dataclass(frozen=True)
class Copper:
    uuid: str
    kind: str
    shape: object
    label: str = ""
    width_mm: float | None = None
    locked: bool = False


def _polygons(shape):
    if shape.geom_type == "Polygon":
        if not shape.is_empty:
            yield shape
    elif hasattr(shape, "geoms"):
        for part in get_parts(shape):
            yield from _polygons(part)


def _slice(k, layer, routes, vias, pads):
    groups = defaultdict(list)

    def add(item, kind, *, label="", width=None):
        native = k.SHAPE_POLY_SET()
        item.TransformShapeToPolygon(native, layer, 0, SHAPE_ERROR_NM, k.ERROR_INSIDE)
        shape = polygon_from_native(native)
        if not shape.is_valid:
            shape = make_valid(shape)
        shapes = list(_polygons(shape))
        if not shapes:
            return
        # A plated barrel connects its land. Its drill aperture is not a
        # second path and must not be counted as a copper loop by itself.
        if kind == "barrel":
            shapes = [Polygon(part.exterior) for part in shapes]
        groups[item.GetNetname()].append(Copper(
            item.m_Uuid.AsString(), kind, union_all(shapes), label, width, item.IsLocked(),
        ))

    for item in routes:
        if item.GetLayer() == layer:
            add(item, "trace", width=item.GetWidth() / 1e6)
    for item in vias:
        if item.IsOnLayer(layer) and item.FlashLayer(layer):
            add(item, "barrel")
    for item in pads:
        if item.IsOnLayer(layer) and item.FlashLayer(layer):
            ref = f"{item.GetParentFootprint().GetReference()}.{item.GetNumber()}"
            add(item, "barrel" if item.GetAttribute() == k.PAD_ATTRIB_PTH else "pad", label=ref)
    return groups


def _mark(shape):
    point = shape.representative_point()
    return [round(point.x, 6), round(point.y, 6)]


def _pocket_fill(hole, probe, net):
    # The outer disk covers every vertex of the explicit pocket plus the
    # native chord and grid guard. A partial disk intersection is inconclusive.
    x0, y0, x1, y1 = hole.bounds
    x, y = round((x0+x1)*5e5), round((y0+y1)*5e5)
    radius = math.ceil(max(math.hypot(u*1e6-x, v*1e6-y) for u, v in hole.coords))
    check = probe(net, (x, y), radius + SHAPE_ERROR_NM + 2)
    if check["status"] == "coverage_unproved":
        # The enclosing disk can reach outside a concave pocket. Preserve a
        # smaller uncovered witness only if it fits fully inside the pocket.
        pocket = Polygon(hole)
        center = pocket.representative_point()
        inner = math.floor(center.distance(hole)*1e6) - SHAPE_ERROR_NM - 2
        if inner > 0:
            test = probe(net, (round(center.x*1e6), round(center.y*1e6)), inner)
            if test["status"] == "clear_of_saved_fill":
                check["uncovered_interior"] = test
    return check


def _planar_loop(net, layer_name, hole, records, tree):
    pocket = Polygon(hole)
    # Rounding in the boolean overlay can move a boundary by a grid unit.
    # Require a length of shared boundary rather than a point touch.
    collar = hole.buffer(2 * GRID_MM)
    boundary = [records[i] for i in tree.query(collar, predicate="intersects")
                if hole.intersection(records[i].shape.buffer(2 * GRID_MM)).length > 2 * GRID_MM]
    traces = [item for item in boundary if item.kind == "trace"]
    if not traces:
        return None
    return dict(net=net, layer=layer_name, at_mm=_mark(pocket),
                bounds_mm=[round(v, 6) for v in pocket.bounds],
                enclosed_area_mm2=round(pocket.area, 8),
                track_uuids=sorted(item.uuid for item in traces),
                tracks=[dict(uuid=item.uuid, width_mm=item.width_mm, locked=item.locked)
                        for item in sorted(traces, key=lambda item: item.uuid)],
                pads=sorted({item.label for item in boundary if item.label}),
                native_uuids=sorted({item.uuid for item in boundary}),
                barrel_uuids=sorted(item.uuid for item in boundary if item.kind == "barrel"),
                retirement_or_shortcut_authorized=False)


def _path_in_forest(forest, begin, end):
    previous = {begin: None}
    queue = [begin]
    for node in queue:
        if node == end:
            break
        for neighbor in forest[node]:
            if neighbor not in previous:
                previous[neighbor] = node
                queue.append(neighbor)
    path = [end]
    while path[-1] != begin:
        path.append(previous[path[-1]])
    return path[::-1]


def _barrel_cycles(landings, foils):
    """Return one witness per independent cycle in the physical barrel graph."""
    parents = {}
    forest = defaultdict(list)

    def root(node):
        while node in parents:
            node = parents[node]
        return node

    for uid, contacts in sorted(landings.items()):
        if len(contacts) < 2:
            continue
        barrel = ("barrel", uid)
        for foil in sorted(contacts):
            a, b = root(barrel), root(foil)
            if a != b:
                parents[b] = a
                forest[barrel].append(foil)
                forest[foil].append(barrel)
                continue
            path = _path_in_forest(forest, barrel, foil)
            planar = [node for node in path if node in foils]
            layers = sorted({node[2] for node in planar})
            if len(layers) >= 2 and any(foils[node]["track_count"] for node in planar):
                yield dict(net=foil[1], layers=layers,
                           barrel_uuids=[node[1] for node in path if node[0] == "barrel"],
                           foil_components=[foils[node] for node in planar],
                           retirement_or_shortcut_authorized=False)


def audit_board(board):
    """Review explicit routes on all enabled foils of a KiCad board."""
    import pcbnew as k

    routed = [item for item in board.GetTracks() if item.GetNetname()]
    routes = [item for item in routed if item.GetClass() in {"PCB_TRACK", "PCB_ARC"}]
    occupied = {item.GetNetname() for item in routes}
    # Trace-less nets do not have routing to review. Keep lands on all foils
    # for routed nets so that pad-only connections through a barrel are seen.
    vias = [item for item in routed if isinstance(item, k.PCB_VIA) and item.GetNetname() in occupied]
    pads = [item for item in board.GetPads() if item.GetNetname() in occupied
            and item.GetAttribute() != k.PAD_ATTRIB_NPTH]
    landings = defaultdict(set)
    foils = {}
    planar_loops = []
    small_pockets = 0
    layers = []
    for layer in board.GetEnabledLayers().CuStack():
        name = board.GetLayerName(layer)
        layers.append(name)
        probe = disk_witness(board, layer)
        groups = _slice(k, layer, routes, vias, pads)
        for net, records in sorted(groups.items()):
            shapes = [record.shape for record in records]
            tree = STRtree(shapes)
            merged = union_all(shapes, grid_size=GRID_MM)
            for i, component in enumerate(sorted(_polygons(merged), key=lambda p: (p.bounds, p.wkb))):
                if component.interiors:
                    for hole in component.interiors:
                        if Polygon(hole).area < MIN_POCKET_MM2:
                            small_pockets += 1
                            continue
                        loop = _planar_loop(net, name, hole, records, tree)
                        if loop is not None:
                            loop["saved_fill"] = _pocket_fill(hole, probe, net)
                            planar_loops.append(loop)
                local = [records[index] for index in tree.query(component, predicate="intersects")]
                barrels = [row for row in local if row.kind == "barrel"
                           and component.intersection(row.shape).area > GRID_MM**2]
                if not barrels:
                    continue
                key = ("foil", net, name, i)
                foils[key] = dict(layer=name, component=i, at_mm=_mark(component),
                                  bounds_mm=[round(v, 6) for v in component.bounds],
                                  track_count=sum(row.kind == "trace" for row in local))
                for item in barrels:
                    landings[item.uuid].add(key)
    planar_loops.sort(key=lambda row: (row["net"], row["layer"], row["at_mm"]))
    cross_layer_loops = list(_barrel_cycles(landings, foils))
    by_fill = Counter(row["saved_fill"]["status"] for row in planar_loops)
    return dict(complete=not by_fill["unknown"], layers=layers, traced_nets=len(occupied),
                planar_by_saved_fill=dict(by_fill),
                track_count=len(routes), small_pocket_count=small_pockets,
                min_pocket_area_mm2=MIN_POCKET_MM2, pour_connectivity_included=False,
                planar_count=len(planar_loops), cross_layer_count=len(cross_layer_loops),
                planar_by_net=dict(Counter(row["net"] for row in planar_loops)),
                cross_layer_by_net=dict(Counter(row["net"] for row in cross_layer_loops)),
                planar=planar_loops, cross_layer=cross_layer_loops)
