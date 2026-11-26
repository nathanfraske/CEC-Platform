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
        for t in self.board.GetTracks():
            n = t.GetNetname()
            if n not in self.targets:
                continue
            uid = t.m_Uuid.AsString()
            if isinstance(t, pcb.PCB_VIA):
                ls = [layer for layer in self.layers if t.IsOnLayer(self.board.GetLayerID(layer))]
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
            else:
                layer, mm = t.GetLayerName(), t.GetLength() / 1e6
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
        self.topology = native_topology(self.board, set(self.targets), pcb)

    def key(self, n, layer):
        return self.sections.get(layer, self.sections.get("*")), self.targets[n]

    def rate(self, n, layer):
        key = self.key(n, layer)
        if key not in self.rates:
            raise ValueError(f"No field-model rate for {n} on {layer} ({key})")
        return self.rates[key]

    def edge(self, n, a, b, ps, mm, layer, uid):
        if a == b:
            return
        for u, v in ((a, b), (b, a)):
            self.graphs[n][u].append(Edge(v, ps, mm, layer, uid))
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
        cycles = self.topology.get(n, {}).get("native_multilayer_cycle_count", 0)
        # Detect loops on one foil as well as parallel barrels between native islands.
        seen, graph_cycles = set(), 0
        for first in start:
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
                todo.extend(e.end for e in g[u] if e.end not in seen)
            graph_cycles += max(0, degree // 2 - vertices + 1)
        base = dict(
            net=n,
            source=leg["source"],
            sink=leg["sink"],
            native_continuity=linked,
            native_multilayer_cycles=cycles,
            centerline_cycles=graph_cycles,
        )
        if not linked or cycles or graph_cycles:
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
            options = g[u]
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
        lengths, route, u = defaultdict(float), [], dest
        while u is not None:
            u, edge = prev[u]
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
        return {
            **base,
            "status": "ok",
            "foil_and_barrel_mm": dict(sorted(lengths.items())),
            "board_ps": ps,
            "obstacle_free_lower_bound_ps": minimum,
            "source_ps": src,
            "sink_ps": sink,
            "arrival_ps": [ps + x + y for x, y in zip(src, sink)],
        }, route[::-1]
