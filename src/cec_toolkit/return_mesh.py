"""Find a finite-width return witness on saved copper across actual flashed barrels."""

from collections import defaultdict
from itertools import pairwise
import math

import numpy as np
import shapely as sh

from .loop_inductance import polyline, rectangle_gmd
from .signal_graph import Unmeasured


def xy(p):
    return p.x / 1e6, p.y / 1e6


def _shape(item, lid, k):
    from cec_assembly_envelope import polygon_from_native

    poly = k.SHAPE_POLY_SET()
    item.TransformShapeToPolygon(poly, lid, 0, 1000, k.ERROR_INSIDE)
    land = polygon_from_native(poly)
    if not land.is_valid or land.is_empty:
        raise Unmeasured("invalid_launch_metal")
    return land


class Copper:
    """Read geometry once per requested net. Never infer a pour from its outline."""

    def __init__(self, board, k, net):
        from cec_assembly_envelope import polygon_from_native
        from cec_kelvin_copper_cut import _simple_drill
        from cec_thermal_faces import conductors

        self.net, self.k = net, k
        self.settings = board.GetDesignSettings()
        self.layers = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        outline = k.SHAPE_POLY_SET()
        if not board.GetBoardPolygonOutlines(outline, False) or not outline.OutlineCount():
            raise Unmeasured("closed_edge_cuts_required")
        self.domain = polygon_from_native(outline)
        if self.domain.is_empty or not self.domain.is_valid:
            raise Unmeasured("invalid_edge_cuts")
        self.sheets = conductors(board, self.layers, {net}, True, lambda: None)
        self.drills = []
        holes = []
        for item in [*board.GetPads(), *board.GetTracks()]:
            if not isinstance(item, k.PCB_VIA) and not (isinstance(item, k.PAD) and item.HasHole()):
                continue
            if not _simple_drill(item, list(self.layers)):
                raise Unmeasured("unmodeled_barrel")
            poly = k.SHAPE_POLY_SET()
            item.GetEffectiveHoleShape().TransformToPolygon(poly, 1000, k.ERROR_OUTSIDE)
            hole = polygon_from_native(poly)
            if not hole.is_valid or hole.is_empty:
                raise Unmeasured("invalid_drill")
            self.drills.append(item)
            holes.append(hole)
        self.holes = sh.STRtree(holes)

    def check_signal(self, signal, signal_net):
        """Only an explicitly traversed signal barrel may interrupt the forward axis."""
        for s in signal:
            if s.a[:2] == s.b[:2]:
                continue
            line = sh.LineString([s.a[:2], s.b[:2]])
            if not self.domain.covers(line):
                raise Unmeasured("signal_outside_board_domain")
            for hit in self.holes.query(line, predicate="intersects"):
                obj = self.drills[hit]
                if not isinstance(obj, self.k.PCB_VIA) or obj.GetNetname() != signal_net:
                    raise Unmeasured("signal_crosses_drill")
                if not any(t.item == obj.m_Uuid.AsString() and t.a[2] != t.b[2] for t in signal):
                    raise Unmeasured("signal_unmodeled_barrel_contact")

    def window(self, region):
        ids = self.holes.query(region, predicate="intersects")
        holes = self.holes.geometries[ids]
        area = self.domain.intersection(region).difference(sh.union_all(holes))
        barrels = []
        for i, hole in zip(ids, holes):
            via = self.drills[i]
            if via.GetNetname() != self.net or not isinstance(via, self.k.PCB_VIA):
                continue
            barrels.append((via, hole))
        return area, barrels, len(ids)


def _mesh(area, ports, refine, projection):
    """Sample shared edges. Each planar hop lies in one triangle."""
    triangles = sh.get_parts(sh.constrained_delaunay_triangles(area))
    if not len(triangles):
        return None
    if len(triangles) > 200_000:
        raise Unmeasured("return_triangle_limit")
    coords = sh.get_coordinates(triangles).reshape(-1, 4, 2)
    midpoints = (coords[:, 1:] + coords[:, :-1]) * 0.5
    # Retain each prior portal, adding quarters, then the outer eighths.
    # Every block of three columns follows the triangle's cyclic edge order.
    stations = [midpoints]
    left = right = midpoints
    for _ in range(refine):
        left = (coords[:, :3] + left) / 2
        right = (coords[:, 1:] + right) / 2
        stations.extend((left, right))
    midpoints = np.concatenate(stations, axis=1)
    points, ids = np.unique(midpoints.reshape(-1, 2), axis=0, return_inverse=True)
    ids = ids.reshape(len(triangles), -1)
    tree = sh.STRtree(triangles)
    # Include lateral choices alongside the projection. A slot parallel to
    # the signal may cut its image while leaving a clear path just beside it.
    pts = sh.get_coordinates(projection)
    tangents = np.gradient(pts, axis=0)
    length = np.maximum(np.linalg.norm(tangents, axis=1), 1e-12)
    normals = tangents[:, ::-1] * [-1, 1] / length[:, None]
    pitch = len(pts)
    offsets = np.array([0, 0.2, -0.2, 0.5, -0.5])
    projection = sh.points((pts[None, :, :] + offsets[:, None, None] * normals).reshape(-1, 2))
    port_points = sh.points(list(ports.values()))
    all_sites = np.concatenate((port_points, projection))
    sites, tri = tree.query(all_sites, predicate="covered_by")
    present, inverse = np.unique(sites, return_inverse=True)
    if not np.any(present < len(ports)):
        return None
    extra = sh.get_coordinates(all_sites[present])
    keys = list(ports)
    attachments = {keys[i]: len(points) + index for index, i in enumerate(present) if i < len(keys)}
    connects = np.column_stack((np.repeat(len(points) + inverse, ids.shape[1]), ids[tri].ravel()))
    # The projection supplies possible stations inside broad triangles, never
    # a connection across an antipad or a slot. Check every proposed link.
    candidate = np.flatnonzero((present[:-1] >= len(keys)) & (np.diff(present) == 1))
    candidate = candidate[(present[candidate + 1] - len(keys)) % pitch != 0]
    spans = sh.linestrings(np.stack((extra[candidate], extra[candidate + 1]), axis=1))
    allowed = candidate[sh.covers(area, spans)] + len(points)
    adjacent = np.column_stack((allowed, allowed + 1))
    # Within each triangle connect ports on different edges.
    hops = [
        np.column_stack((ids.ravel(), np.roll(ids, j, axis=1).ravel()))
        for j in range(1, ids.shape[1] // 2 + 1)
        if j % 3
    ]
    # An anchor or via in a large triangle may see the projected trace
    # directly. Forcing it to exit via the middle of a very long side can
    # create a spurious loop comparable to the size of the entire plane.
    direct = np.empty((0, 2), dtype=int)
    n = len(attachments)
    if len(extra) > n:
        from scipy.spatial import cKDTree

        count = min(8, len(extra) - n)
        _, near = cKDTree(extra[n:]).query(extra[:n], k=count)
        possible = np.column_stack((np.repeat(np.arange(n), count), near.ravel() + n))
        direct = possible[sh.covers(area, sh.linestrings(extra[possible]))] + len(points)
    grid = np.full((len(offsets), pitch), -1, dtype=int)
    grid.ravel()[present[n:] - len(keys)] = np.arange(n, len(present))
    # Join neighboring lanes only where the complete hop is backed.
    ordered = grid[np.argsort(offsets)]
    lateral = np.column_stack((ordered[1:].ravel(), ordered[:-1].ravel()))
    lateral = lateral[np.all(lateral >= 0, axis=1)]
    supported = lateral[sh.covers(area, sh.linestrings(extra[lateral]))] + len(points)
    edges = np.vstack([*hops, connects, adjacent, direct, supported])
    return np.vstack((points, extra)), edges.astype(int), attachments


def _stitch(via, hole, lid, k, usable, width):
    """Require an intact, flashed land and a station in its surviving annulus."""
    if not via.IsOnLayer(lid) or not via.FlashLayer(lid):
        return None
    center = xy(via.GetPosition())
    land = _shape(via, lid, k)
    if not land.contains(hole):
        return None
    r = (via.GetWidth(lid) + via.GetDrillValue()) / 4e6
    for dx, dy in [(1, 0), (0, 1), (-1, 0), (0, -1)]:
        pt = (center[0] + dx * r, center[1] + dy * r)
        sample = sh.Point(pt)
        if usable.covers(sample) and land.contains(sample) and hole.distance(sample) > width / 2:
            return pt
    return None


def _contact_station(entry, contact, usable):
    """Keep the landing on the original patch when GEOS rounds a projection out."""
    from shapely.ops import nearest_points

    if usable.covers(entry):
        return entry
    # For the offset cap on U1.K4, the projection misses the sheet by
    # 4.8e-16 mm. Never grow copper or snap across a gap to fix a lost port.
    eps = 1e-12  # mm
    patches = [g for g in sh.get_parts(contact) if g.area > 0 and g.distance(entry) <= eps]
    if usable.distance(entry) <= eps and len(patches) == 1:
        inner = patches[0].buffer(-1e-6)  # step 1 nm into the same patch
        if not inner.is_empty:
            candidate = nearest_points(entry, inner)[1]
            if (
                candidate.distance(entry) <= 2e-6
                and patches[0].covers(candidate)
                and usable.covers(candidate)
            ):
                return candidate
    raise Unmeasured("ground_launch_not_resolved")


def _terminal(pad, lid, usable, copper, adjustments):
    loc = xy(pad.GetPosition())
    land = _shape(pad, lid, copper.k)
    if not land.covers(sh.Point(loc)):
        raise Unmeasured("ground_pad_center_outside_land")
    if usable.covers(sh.Point(loc)):
        return loc
    # The center of a via-in-pad may be in a drilled void. A landing
    # must touch the actual terminal. Never jump to a nearby return island.
    from shapely.ops import nearest_points

    contact = land.intersection(usable)
    if contact.is_empty or contact.area <= 1e-9:
        raise Unmeasured("ground_launch_not_resolved")
    projected = nearest_points(sh.Point(loc), contact)[1]
    entry = _contact_station(projected, contact, usable)
    launch = sh.LineString([loc, entry])
    if not land.covers(launch) or not copper.domain.covers(launch):
        raise Unmeasured("ground_launch_not_contained")
    from cec_drill_margin import _finish

    for hit in copper.holes.query(launch, predicate="intersects"):
        obj = copper.drills[hit]
        if (
            not isinstance(obj, copper.k.PCB_VIA)
            or obj.GetNetname() != copper.net
            or not obj.FlashLayer(lid)
            or not _finish(obj, copper.settings)["capped"]
        ):
            raise Unmeasured("uncertain_ground_pad_cap")
    if entry is not projected:
        adjustments.append(
            dict(
                pad_center_mm=loc,
                layer=copper.layers[lid],
                projection_miss_mm=usable.distance(projected),
                inset_displacement_mm=entry.distance(projected),
                landing_mm=(entry.x, entry.y),
            )
        )
    return entry.x, entry.y


def _simplify(usable, raw, points, width):
    """Remove mesh zigzags only across segments proved inside the eroded metal."""
    # Separate projection lanes can put distinct graph nodes at the exact
    # same XY. Erase only closed walks between coincident search stations
    # on this foil. Never snap nearby sites or alter the signal geometry.
    stations, seen = [], {}
    for point in points:
        if point in seen:
            while len(stations) > seen[point] + 1:
                del seen[stations.pop()]
        else:
            seen[point] = len(stations)
            stations.append(point)

    # Preserve the route's proximity to the signal. A long clear line
    # across a broad plane can diverge materially from the selected path.
    def simplify(pts):
        line = sh.LineString(pts)
        reduced = line.simplify(0.025, preserve_topology=False)
        if len(pts) <= 2 or usable.covers(reduced):
            return list(reduced.coords)
        middle = len(pts) // 2
        return simplify(pts[: middle + 1])[:-1] + simplify(pts[middle:])

    result = simplify(stations) if len(stations) > 1 else stations
    # The triangulation's boundary midpoints may be a fraction of an
    # ulp outside the extra search guard. Verify the physical ribbon
    # independently on the original drilled metal, with no tolerance.
    witness = sh.LineString(result) if len(set(result)) > 1 else sh.Point(result[0])
    if not raw.covers(witness) or raw.boundary.distance(witness) < width / 2:
        raise Unmeasured("return_witness_leaves_copper")
    return result


def path(copper, signal, terminals, depths, thickness, width, corridor, *, refine=0):
    """One proximity-weighted feasible path. No current sharing is inferred."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import dijkstra
    from scipy.spatial import cKDTree

    line = [signal[0].a, *[s.b for s in signal]]
    samples = np.vstack(
        [np.linspace(a, b, 1 + max(1, math.ceil(math.dist(a, b) / 0.1))) for a, b in pairwise(line)]
    )
    signal_tree = cKDTree(samples)
    anchors = [xy(p.GetPosition()) for p, _ in terminals]
    route = sh.LineString([anchors[1], *[p[:2] for p in line], anchors[0]])
    region = route.buffer(corridor)
    steps = max(1, math.ceil(route.length / 0.2)) * 2**refine
    projection_step = route.length / steps
    projection = sh.line_interpolate_point(route, np.linspace(0.0, route.length, steps + 1))
    domain, barrels, drills = copper.window(region)
    sheets, portals, via_ids, raw = {}, defaultdict(list), {}, {}
    nodes, edges, labels = [], [], []
    attached = {}
    adjustments = []
    count = 0
    node_limit = 1_100_000 if refine == 2 else 600_000
    # A circumscribing buffer protects the entire requested ribbon at curved voids.
    shrink = (width / 2 + 0.000002) / math.cos(math.pi / 32)
    for lid, name in copper.layers.items():
        shape = copper.sheets.get((copper.net, name))
        if shape is None:
            continue
        raw[lid] = shape.intersection(domain)
        sheet = raw[lid].buffer(-shrink, quad_segs=8)
        if sheet.is_empty:
            continue
        if not sheet.is_valid:
            raise Unmeasured("invalid_eroded_ground")
        sh.prepare(sheet)
        sheets[lid] = sheet
        ports = {}
        for i, (pad, face) in enumerate(terminals):
            if face == lid:
                ports[i] = _terminal(pad, lid, sheet, copper, adjustments)
        for via, hole in barrels:
            station = _stitch(via, hole, lid, copper.k, sheet, width)
            if station is not None:
                key = via.m_Uuid.AsString()
                via_ids[key] = via
                ports[key] = station
        if not ports:
            continue
        mesh = _mesh(sheet, ports, refine, projection)
        if mesh is None:
            continue
        pts, pairs, hits = mesh
        if count + len(pts) > node_limit:
            raise Unmeasured("return_mesh_budget")
        nodes.append(np.column_stack((pts, np.full(len(pts), depths[lid]))))
        labels.extend([lid] * len(pts))
        edges.append(pairs + count)
        for key, index in hits.items():
            if isinstance(key, int):
                attached[key] = count + index
            else:
                portals[key].append(count + index)
        count += len(pts)
    if len(attached) != 2:
        raise Unmeasured("unreachable_ground_terminal")
    points = np.vstack(nodes)
    transfers = {}
    for key, indices in portals.items():
        for a, b in pairwise(indices):
            transfers[a, b] = transfers[b, a] = key
    if transfers:
        edges.append(np.asarray([(a, b) for a, b in transfers if a < b]))
    links = np.vstack(edges)
    u, v = links.T
    distance = signal_tree.query(points)[0]
    # Limit peak temporary storage for multi-million-edge three-level solves.
    cost = np.empty(len(links))
    for offset in range(0, len(links), 200_000):
        sl = slice(offset, offset + 200_000)
        a, b = u[sl], v[sl]
        cost[sl] = np.linalg.norm(points[a] - points[b], axis=1) * (
            1 + (distance[a] + distance[b]) / 0.5
        )
    graph = coo_matrix((np.maximum(cost, 1e-12), (u, v)), shape=(count, count)).tocsr()
    start, end = attached[0], attached[1]
    dist, previous = dijkstra(graph, directed=False, indices=start, return_predecessors=True)
    if not np.isfinite(dist[end]):
        raise Unmeasured("no_ground_witness_in_corridor")
    route = [end]
    while route[-1] != start:
        route.append(int(previous[route[-1]]))
    route.reverse()
    # A barrel passing a flashed intermediate layer is a single vertical
    # traversal. Never add a spurious radial out-and-back on that foil.
    collapsed = [route[0]]
    for a, b in pairwise(route):
        key = transfers.get((a, b))
        if key and len(collapsed) >= 2 and transfers.get((collapsed[-2], a)) == key:
            collapsed.pop()
            transfers[collapsed[-1], b] = key
        collapsed.append(b)
    route = collapsed
    segments = []
    traversed = []
    part = "return"
    begin = 0
    for i, node in enumerate(route):
        if i + 1 < len(route) and labels[node] == labels[route[i + 1]]:
            continue
        lid = labels[node]
        waypoints = _simplify(
            sheets[lid],
            raw[lid],
            [tuple(points[index, :2]) for index in route[begin : i + 1]],
            width,
        )
        if begin == 0:
            waypoints.insert(0, anchors[0])
        if i == len(route) - 1:
            waypoints.append(anchors[1])
        z = depths[lid]
        gmd = rectangle_gmd(width, thickness[lid])
        segments.extend(polyline([(*pt, z) for pt in waypoints], gmd, part, copper.layers[lid]))
        if i + 1 < len(route):
            nxt = route[i + 1]
            key = transfers[node, nxt]
            via = via_ids[key]
            center = xy(via.GetPosition())
            z2 = depths[labels[nxt]]
            segments.extend(polyline([points[node], (*center, z)], gmd, part, key))
            segments.extend(
                polyline([(*center, z), (*center, z2)], via.GetDrillValue() / 2e6, part, key)
            )
            segments.extend(
                polyline(
                    [(*center, z2), points[nxt]],
                    rectangle_gmd(width, thickness[labels[nxt]]),
                    part,
                    key,
                )
            )
            traversed.append(
                dict(
                    uuid=key,
                    center_mm=center,
                    from_layer=copper.layers[lid],
                    to_layer=copper.layers[labels[nxt]],
                )
            )
        begin = i + 1
    return segments, dict(
        edge_stations=1 + 2 * refine,
        projection_step_mm=projection_step,
        corridor_mm=corridor,
        return_width_mm=width,
        layers_considered=[copper.layers[lid] for lid in sheets],
        layers_used=list(dict.fromkeys(copper.layers[labels[i]] for i in route)),
        mesh_nodes=count,
        drills_subtracted=drills,
        terminal_adjustments=adjustments,
        planar_width_verified=True,
        via_transitions=traversed,
        length_mm=math.fsum(math.dist(s.a, s.b) for s in segments),
    )
