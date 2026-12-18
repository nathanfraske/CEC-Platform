"""Trace declared pad-to-pad signal paths through native KiCad tracks, arcs and via spans."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from heapq import heappop, heappush
from itertools import count, pairwise
import math

import pcbnew as pcb
from cec_hf_channel import board_stack
from cec_hf_pair_geometry import native_topology
import cec_swig_guard


def stack_geometry(path, config):
    if "layer_depth_mm" in config:
        depths = config["layer_depth_mm"]
        rate = config["barrel_ps_per_mm"]
    else:
        depths, material = {}, []
        height = 0.0
        for row in board_stack(path):
            copper = row["type"] == "copper"
            if not copper and not depths:
                continue
            pieces = row["sublayers"]
            thickness = sum(p.get("thickness", 0.0) for p in pieces)
            if copper:
                depths[row["layer"]] = height + thickness / 2
            elif row["type"] in ("prepreg", "core"):
                material.extend((p["thickness"], p["epsilon_r"]) for p in pieces)
            height += thickness
            if row["layer"] == "B.Cu":
                break
        if not material or len(depths) < 2:
            raise ValueError(
                "Save a physical stackup or specify layer_depth_mm and barrel_ps_per_mm"
            )
        er = sum(d * eps for d, eps in material) / sum(d for d, _ in material)
        rate = config.get("barrel_ps_per_mm", math.sqrt(er) / 0.299792458)
    if not math.isfinite(rate) or rate <= 0 or len(set(depths.values())) != len(depths):
        raise ValueError("Copper depths must be distinct and barrel propagation positive")
    if not all(math.isfinite(d) for d in depths.values()):
        raise ValueError("Nonfinite layer depth")
    return depths, rate


def corners(value):
    if isinstance(value, (int, float)):
        value = [value] * 3
    if (
        len(value) != 3
        or not all(math.isfinite(v) and v >= 0 for v in value)
        or sorted(value) != list(value)
    ):
        raise ValueError(
            "Package delay must be an ordered nonnegative [early, nominal, late] interval"
        )
    return value


def node(layer, xy):
    return layer, round(xy.x / 1000), round(xy.y / 1000)


@dataclass(frozen=True)
class Edge:
    end: tuple
    ps: float
    mm: float
    layer: str
    uid: str | None
    pad_barrel_mm: float = 0.0
    interval_nm: tuple | None = None


def planar_intervals(tracks, landings):
    """Split at exact centerline junctions and landings. Coordinates stay in native nm."""
    from shapely import STRtree, get_coordinates
    from shapely.geometry import LineString, Point

    lines = [LineString([(p.x, p.y) for p in (t.GetStart(), t.GetEnd())]) for t in tracks]
    tree = STRtree(lines)
    cuts = [{0.: line.coords[0], line.length: line.coords[-1]} for line in lines]
    for left, right in zip(*tree.query(lines, predicate="intersects")):
        if left >= right:
            continue
        for xy in get_coordinates(lines[left].intersection(lines[right])):
            for i in (left, right):
                cuts[i][lines[i].project(Point(xy))] = xy
    for pos in landings:
        point = Point(pos.x, pos.y)
        for i in tree.query(point, predicate="intersects"):
            cuts[i][lines[i].project(point)] = (pos.x, pos.y)
    for track, vertices in zip(tracks, cuts):
        for start, end in pairwise(sorted(vertices)):
            yield track, vertices[start], vertices[end], (end - start) / 1e6


class NativeFlight:
    def __init__(self, path, profile, sections):
        cec_swig_guard.pin()
        self.board = pcb.LoadBoard(str(path.resolve()))
        self.board.BuildConnectivity()
        self.tag = sha256(path.read_bytes()).hexdigest()
        self.depths, self.barrel_rate = stack_geometry(path, profile)
        self.layers = [self.board.GetLayerName(i) for i in self.board.GetEnabledLayers().CuStack()]
        if set(self.layers) != set(self.depths):
            raise ValueError("Stack description and enabled copper layers disagree")
        self.layers.sort(key=self.depths.get)
        self.sections = profile["layer_sections"]
        self.fold_policy = profile.get("self_coupling", {})
        self.rates, self.widths = {}, {}
        for row in sections["rows"]:
            key = row["section"], row["target_ohm"]
            if key in self.rates or not math.isfinite(row["ps_per_mm"]) or row["ps_per_mm"] <= 0:
                raise ValueError(f"Duplicate or invalid propagation rate for {key}")
            self.rates[key] = row["ps_per_mm"]
            self.widths[key] = row.get("width_mm")
        self.targets = {}
        for channel in profile["channels"].values():
            for leg in channel["legs"]:
                n = leg["net"]
                if n in self.targets and self.targets[n] != channel["target_ohm"]:
                    raise ValueError(f"Conflicting nominal impedance for {n}")
                self.targets[n] = channel["target_ohm"]
        self.graphs = defaultdict(lambda: defaultdict(list))
        self.stations = defaultdict(set)
        self.tracks, self.pads = {}, defaultdict(list)
        for fp in self.board.GetFootprints():
            for p in fp.Pads():
                if p.GetNetname() in self.targets:
                    self.pads[fp.GetReference(), p.GetNumber()].append(p)
        planar = defaultdict(list)
        contacts = defaultdict(list)
        for group in self.pads.values():
            for pad in group:
                for layer in self.layers:
                    if pad.FlashLayer(self.board.GetLayerID(layer)):
                        contacts[pad.GetNetname(), layer].append(pad.GetPosition())
        for t in self.board.GetTracks():
            n = t.GetNetname()
            if n not in self.targets:
                continue
            uid = t.m_Uuid.AsString()
            if isinstance(t, pcb.PCB_VIA):
                ls = [layer for layer in self.layers if t.IsOnLayer(self.board.GetLayerID(layer))]
                for layer in ls:
                    if t.FlashLayer(self.board.GetLayerID(layer)):
                        contacts[n, layer].append(t.GetPosition())
                for a, b in pairwise(ls):
                    dz = abs(self.depths[b] - self.depths[a])
                    self.edge(
                        n,
                        node(a, t.GetPosition()),
                        node(b, t.GetPosition()),
                        dz * self.barrel_rate,
                        dz,
                        "barrel",
                        uid,
                    )
            elif t.GetClass() == "PCB_TRACK":
                planar[n, t.GetLayerName()].append(t)
            else:
                layer, mm = t.GetLayerName(), t.GetLength() / 1e6
                contacts[n, layer].extend([t.GetStart(), t.GetEnd()])
                self.edge(
                    n,
                    node(layer, t.GetStart()),
                    node(layer, t.GetEnd()),
                    mm * self.rate(n, layer),
                    mm,
                    layer,
                    uid,
                )
            self.tracks[uid] = t
        for (net, layer), tracks in planar.items():
            self._planar_edges(net, layer, tracks, contacts[net, layer])
        self.contact_access = self._native_contact_access()
        self.topology = native_topology(self.board, set(self.targets), pcb)

    def _planar_edges(self, net, layer, tracks, landings):
        def station(point):
            return layer, round(point[0] / 1000), round(point[1] / 1000)

        for track, start, end, mm in planar_intervals(tracks, landings):
            self.edge(net, station(start), station(end), mm * self.rate(net, layer),
                      mm, layer, track.m_Uuid.AsString(), (start, end))

    def _native_contact_access(self):
        """Resolve entry points within flashed metal separately from routed centerline topology."""
        by_layer = defaultdict(set)
        vias = []
        for item in self.tracks.values():
            net = item.GetNetname()
            if isinstance(item, pcb.PCB_VIA):
                for layer in self.layers:
                    layer_id = self.board.GetLayerID(layer)
                    if item.FlashLayer(layer_id):
                        by_layer[net, layer].add(node(layer, item.GetPosition()))
                        vias.append((net, layer, layer_id, item))
            else:
                layer = item.GetLayerName()
                by_layer[net, layer].update(
                    (node(layer, item.GetStart()), node(layer, item.GetEnd()))
                )

        # Node coordinates are micrometres. Only physical foil endpoints and
        # flashed annuli participate; unused foil stations in a via barrel do not.
        links = defaultdict(dict)
        def link(net, a, b, mm):
            if a == b:
                return
            for src, end in ((a, b), (b, a)):
                edges = links[net].setdefault(src, {})
                if end not in edges or mm < edges[end].mm:
                    edges[end] = Edge(end, mm * self.rate(net, src[0]), mm, src[0], None)

        buckets = defaultdict(list)
        cell_um = 250
        for (net, layer), stations in by_layer.items():
            for station in stations:
                _, x, y = station
                buckets[net, layer, x // cell_um, y // cell_um].append(station)
                # Native arc and line endpoints can round into adjacent micron
                # bins although their end caps overlap. Charge the real distance.
                for dx, dy in ((0, 1), (1, -1), (1, 0), (1, 1), (0, 2), (2, 0)):
                    other = (layer, x + dx, y + dy)
                    if other in stations:
                        link(net, station, other, math.hypot(dx, dy) / 1000)

        for net, layer, layer_id, via in vias:
            point = via.GetPosition()
            origin = node(layer, point)
            radius_nm = via.GetWidth(layer_id) / 2
            min_x = math.floor((point.x - radius_nm) / (1000 * cell_um))
            max_x = math.floor((point.x + radius_nm) / (1000 * cell_um))
            min_y = math.floor((point.y - radius_nm) / (1000 * cell_um))
            max_y = math.floor((point.y + radius_nm) / (1000 * cell_um))
            for x in range(min_x, max_x + 1):
                for y in range(min_y, max_y + 1):
                    for station in buckets.get((net, layer, x, y), ()):
                        distance_nm = math.hypot(
                            point.x - station[1] * 1000, point.y - station[2] * 1000
                        )
                        if distance_nm <= radius_nm:
                            link(net, origin, station, distance_nm / 1e6)
        return {
            net: {station: tuple(edges.values()) for station, edges in stations.items()}
            for net, stations in links.items()
        }

    def key(self, n, layer):
        return self.sections.get(layer, self.sections.get("*")), self.targets[n]

    def rate(self, n, layer):
        key = self.key(n, layer)
        if key not in self.rates:
            raise ValueError(f"No field-model rate for {n} on {layer} ({key})")
        return self.rates[key]

    def edge(self, n, a, b, ps, mm, layer, uid, interval=None):
        if a == b:
            return
        for u, v in ((a, b), (b, a)):
            ordered = interval[::-1] if interval is not None and u == b else interval
            self.graphs[n][u].append(Edge(v, ps, mm, layer, uid, interval_nm=ordered))
            self.stations[n, u[0]].add(u)

    def endpoint(self, n, leg, side):
        key = tuple(leg[side].rsplit(".", 1))
        pads = [p for p in self.pads.get(key, ()) if p.GetNetname() == n]
        if len(pads) != 1:
            raise ValueError(f"Expected one pad {leg[side]} on {n}, found {len(pads)}")
        p = pads[0]
        layer = leg.get(side + "_layer", p.GetParentFootprint().GetLayerName())
        if layer not in self.depths or not p.IsOnLayer(self.board.GetLayerID(layer)):
            raise ValueError(f"{leg[side]} has no copper on {layer}")
        touch = {}
        contact_layers = self.layers if p.GetAttribute() == pcb.PAD_ATTRIB_PTH else [layer]
        for foil in contact_layers:
            if not p.IsOnLayer(self.board.GetLayerID(foil)):
                continue
            dz = abs(self.depths[layer] - self.depths[foil])
            for v in self.stations[n, foil]:
                at = pcb.VECTOR2I(v[1] * 1000, v[2] * 1000)
                if p.HitTest(at):
                    pos = p.GetPosition()
                    mm = math.hypot(pos.x - at.x, pos.y - at.y) / 1e6
                    touch[v] = Edge(
                        v, mm * self.rate(n, foil) + dz * self.barrel_rate, mm, foil, None, dz
                    )
        return p, touch

    def native_linked(self, a, b):
        cc, target = self.board.GetConnectivity(), b.m_Uuid.AsString()
        todo, seen = [a], set()
        while todo:
            item = todo.pop()
            uid = item.m_Uuid.AsString()
            if uid == target:
                return True
            if uid not in seen:
                seen.add(uid)
                todo.extend(
                    n
                    for n in cc.GetConnectedItems(item)
                    if n.GetNetCode() == a.GetNetCode() and n.m_Uuid.AsString() not in seen
                )
        return False

    def trace(self, leg):
        n = leg["net"]
        a, start = self.endpoint(n, leg, "source")
        b, end = self.endpoint(n, leg, "sink")
        if a.m_Uuid.AsString() == b.m_Uuid.AsString():
            raise ValueError(f"{n} has identical launch and receive pads")
        linked = self.native_linked(a, b)
        g = self.graphs[n]
        topo = self.topology.get(n, {})
        cycles = topo.get("native_multilayer_cycle_count", 0)
        shortcuts = topo.get("planar_shortcuts", [])
        # Detect loops on one foil as well as parallel barrels between native islands.
        seen, graph_cycles = set(), 0
        # Access links can expose another physical component. Do not count
        # motion inside a shared land as an extra routed edge.
        pending = list(start)
        while pending:
            first = pending.pop()
            if first in seen:
                continue
            todo, degree, vertices = [first], 0, 0
            while todo:
                u = todo.pop()
                if u in seen:
                    continue
                seen.add(u)
                degree += len(g[u])
                vertices += 1
                pending.extend(e.end for e in self.contact_access.get(n, {}).get(u, ()) if e.end not in seen)
                todo.extend(e.end for e in g[u] if e.end not in seen)
            graph_cycles += max(0, degree // 2 - vertices + 1)
        base = dict(
            net=n,
            source=leg["source"],
            sink=leg["sink"],
            native_continuity=linked,
            native_multilayer_cycles=cycles,
            centerline_cycles=graph_cycles,
            planar_shortcuts=shortcuts,
        )
        if not linked or cycles or graph_cycles or shortcuts:
            return {**base, "status": "open" if not linked else "ambiguous"}, []
        seq = count()
        dist, prev, queue = {}, {}, []
        for vertex, edge in start.items():
            dist[vertex] = edge.ps
            prev[vertex] = (None, edge)
            heappush(queue, (edge.ps, next(seq), vertex))
        dest = ("@receive",)
        while queue:
            time, _, u = heappop(queue)
            if time != dist[u]:
                continue
            if u == dest:
                break
            # Access through a shared metal land is not a second routed branch.
            options = [*g[u], *self.contact_access.get(n, {}).get(u, ())]
            if u in end:
                e = end[u]
                options = [*options, Edge(dest, e.ps, e.mm, e.layer, None, e.pad_barrel_mm)]
            for e in options:
                cost = time + e.ps
                if cost < dist.get(e.end, math.inf):
                    dist[e.end], prev[e.end] = cost, (u, e)
                    heappush(queue, (cost, next(seq), e.end))
        if dest not in dist:
            return {**base, "status": "unresolved"}, []
        lengths, route, walk, u = defaultdict(float), [], [], dest
        while u is not None:
            u, edge = prev[u]
            walk.append((u, edge))
            lengths[edge.layer] += edge.mm
            if edge.pad_barrel_mm:
                lengths["barrel"] += edge.pad_barrel_mm
            if edge.uid:
                route.append(edge.uid)
        src, sink = corners(leg.get("source_ps", 0)), corners(leg.get("sink_ps", 0))
        ps = dist[dest]
        # The straight projection over the fastest supplied foil gives a geometric delay floor.
        axy, bxy = a.GetPosition(), b.GetPosition()
        horizontal = math.hypot(axy.x - bxy.x, axy.y - bxy.y) / 1e6
        foils = [
            leg.get(side + "_layer", pad.GetParentFootprint().GetLayerName())
            for side, pad in (("source", a), ("sink", b))
        ]
        vertical = abs(self.depths[foils[0]] - self.depths[foils[1]])
        fastest = min(rate for (_, target), rate in self.rates.items() if target == self.targets[n])
        minimum = horizontal * fastest + vertical * self.barrel_rate
        from cec_meander import assess, native_path

        spans = native_path(self.tracks, reversed(walk))
        folds = assess(spans, self.fold_policy)
        return {
            **base,
            "self_coupling": folds,
            "status": "ok",
            "foil_and_barrel_mm": dict(sorted(lengths.items())),
            "board_ps": ps,
            "obstacle_free_lower_bound_ps": minimum,
            "source_ps": src,
            "sink_ps": sink,
            "arrival_ps": [ps + x + y for x, y in zip(src, sink)],
        }, route[::-1]
