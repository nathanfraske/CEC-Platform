#!/usr/bin/env python3
"""Convert local BGA laser/core escapes to mechanical through vias on a native board."""

import argparse
import csv
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import heapq
import itertools
import json
import math
from pathlib import Path
import subprocess

import pcbnew as pcb
from shapely import STRtree, contains_xy
import numpy as np
from shapely.geometry import GeometryCollection, LineString, Point, Polygon, box
from shapely.ops import unary_union

from cec_board_geometry import outline_material
from cec_fab_native_geometry import hole_rule_floor


MM = 1_000_000
ERROR_NM = 500
GUARD = 0.0015


def key(item):
    return item.m_Uuid.AsString()


def loc(v):
    return (v.x / MM, v.y / MM)


def vec(p):
    return pcb.VECTOR2I(round(p[0] * MM), round(p[1] * MM))


def polygon(native, conservative_for=None):
    def points(contour):
        return [loc(contour.CPoint(i)) for i in range(contour.PointCount())]

    parts = []
    for i in range(native.OutlineCount()):
        shape = Polygon(
            points(native.COutline(i)), [points(native.CHole(i, j)) for j in range(native.HoleCount(i))]
        )
        if not shape.is_valid:
            if conservative_for is None:
                raise ValueError("Unsupported self-intersecting board outline or rule area")
            conservative_for[0].add(conservative_for[1])
            shape = shape.convex_hull
        parts.append(shape)
    return unary_union(parts) if parts else GeometryCollection()


def footprint_geometry(item, ly, conservative):
    poly = pcb.SHAPE_POLY_SET()
    item.TransformShapeToPolygon(poly, ly, 0, ERROR_NM, pcb.ERROR_OUTSIDE, False)
    return polygon(poly, (conservative, key(item)))


@dataclass
class Object:
    shape: object
    net: str
    layer: int | frozenset[int]
    uid: str
    label: str
    kind: str
    clearance: float


def point_to_point_names(footprint, policy):
    names = {p.GetNetname() for p in footprint.Pads()}
    signals = set(policy.get("point_to_point_nets", []))
    for positive, negative in policy.get("pair_suffixes", [["_P", "_N"]]):
        for name in names:
            if name.endswith(positive) and name[: -len(positive)] + negative in names:
                signals.update((name, name[: -len(positive)] + negative))
    return signals.difference(policy.get("allow_same_net_taps", []))


class LocalCopper:
    """Index fixed flashed copper and drilled holes. Normal planes refill with antipads."""

    def __init__(self, board, footprint, policy, board_path):
        self.board = board
        self.rules = policy
        self.guard = policy.get("comparison_guard_mm", GUARD)
        self.objects = []
        self.conservative_hulls = set()
        self.removed = set()
        self.added = []
        self.grid = defaultdict(list)
        self.plane_layers = defaultdict(set)
        self.ground_existing = defaultdict(list)
        self.ground_use = Counter()
        self.shared_pad_entries = defaultdict(list)
        self.fixed_entries = {}
        self.return_nets = set(policy.get("return_nets", ["GND"]))
        self.return_vias = {}
        self.return_cache = {}
        self.layers = list(board.GetEnabledLayers().CuStack())
        self.outer = {self.layers[0], self.layers[-1]}
        self.opposite = self.layers[-1] if footprint.GetLayer() == self.layers[0] else self.layers[0]
        self.point_to_point = point_to_point_names(footprint, policy)
        self.via_ids = set()
        ds = board.GetDesignSettings()
        self.copper = max(ds.m_MinClearance / MM, policy.get("clearance_mm", 0.0))
        self.hole = max(ds.m_HoleClearance / MM, policy.get("hole_clearance_mm", 0.0))
        self.holes = max(
            ds.m_HoleToHoleMin / MM, hole_rule_floor(board_path)[0], policy.get("drill_to_drill_mm", 0.0)
        )
        self.edge = ds.m_CopperEdgeClearance / MM
        self.material = polygon(outline_material(board))
        self.diameter = policy["diameter_mm"]
        self.drill = policy["drill_mm"]
        self.land = self.diameter / 2
        self.barrel = self.drill / 2
        bbox = footprint.GetBoundingBox(False, False)
        self.window = box(
            bbox.GetLeft() / MM, bbox.GetTop() / MM, bbox.GetRight() / MM, bbox.GetBottom() / MM
        ).buffer(policy["reach_mm"] * 2 + 2)
        self.project_clearances = {}
        for item in itertools.chain(board.GetTracks(), (p for f in board.GetFootprints() for p in f.Pads())):
            if (
                hasattr(item, "GetOwnClearance")
                and item.GetNetname()
                and item.GetNetname() not in self.project_clearances
            ):
                self.project_clearances[item.GetNetname()] = max(
                    self.copper, item.GetOwnClearance(item.GetLayer()) / MM
                )
        self.maximum_clearance = max([self.copper] + list(self.project_clearances.values()))
        for z in board.Zones():
            layers = [ly for ly in self.layers if z.IsOnLayer(ly)]
            if not z.GetIsRuleArea():
                self.plane_layers[z.GetNetname()].update(layers)
                if z.GetZoneName() in policy.get("protect_zone_names", []):
                    geom = polygon(z.Outline(), (self.conservative_hulls, key(z)))
                    for ly in layers:
                        self.add(z, geom, ly, "protected_plane", z.GetZoneName())
            else:
                geom = polygon(z.Outline())
                for ly in layers:
                    for flag, kind in (
                        (z.GetDoNotAllowVias(), "via_keepout"),
                        (z.GetDoNotAllowTracks(), "track_keepout"),
                    ):
                        if flag:
                            self.add(z, geom, ly, kind, z.GetZoneName() or kind)
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                if not self.in_window(pad):
                    continue
                label = f"{fp.GetReference()}.{pad.GetNumber()}"
                if pad.HasHole():
                    hole = pcb.SHAPE_POLY_SET()
                    pad.TransformHoleToPolygon(hole, 0, ERROR_NM, pcb.ERROR_OUTSIDE)
                    self.add(pad, polygon(hole), frozenset(self.layers), "hole", label)
                if pad.GetAttribute() == pcb.PAD_ATTRIB_NPTH:
                    continue
                for ly in self.layers:
                    if pad.IsOnLayer(ly) and pad.FlashLayer(ly):
                        self.add(
                            pad, footprint_geometry(pad, ly, self.conservative_hulls), ly, "copper", label
                        )
            for art in fp.GraphicalItems():
                if art.GetLayer() in self.layers and self.in_window(art):
                    self.add(
                        art,
                        footprint_geometry(art, art.GetLayer(), self.conservative_hulls),
                        art.GetLayer(),
                        "copper",
                        fp.GetReference() + " graphic",
                    )
        for item in itertools.chain(board.GetTracks(), board.GetDrawings()):
            if not self.in_window(item):
                continue
            if isinstance(item, pcb.PCB_VIA):
                self.via_ids.add(key(item))
                point = Point(loc(item.GetPosition()))
                if item.GetNetname() in self.return_nets and item.GetViaType() == pcb.VIATYPE_THROUGH:
                    self.return_vias[key(item)] = loc(item.GetPosition())
                span = frozenset(ly for ly in self.layers if item.IsOnLayer(ly))
                self.add(
                    item,
                    point.buffer(item.GetDrill() / 2 / MM + 0.0002, quad_segs=32),
                    span,
                    "hole",
                    "via drill",
                )
                if item.GetNetname() in policy.get(
                    "shared_nets", policy.get("direct_plane_nets", [])
                ) and item.GetViaType() in (pcb.VIATYPE_THROUGH, pcb.VIATYPE_BURIED):
                    self.ground_existing[item.GetNetname()].append(
                        (loc(item.GetPosition()), key(item), item.GetViaType())
                    )
                for ly in self.layers:
                    if item.IsOnLayer(ly) and item.FlashLayer(ly):
                        self.add(
                            item,
                            point.buffer(item.GetWidth(ly) / 2 / MM + 0.0003, quad_segs=32),
                            ly,
                            "copper",
                            "via land",
                        )
            elif item.GetLayer() in self.layers:
                self.add(
                    item,
                    footprint_geometry(item, item.GetLayer(), self.conservative_hulls),
                    item.GetLayer(),
                    "copper",
                    item.GetClass(),
                )
        self.tree = STRtree([o.shape for o in self.objects])

    def in_window(self, item):
        b = item.GetBoundingBox()
        return self.window.intersects(
            box(b.GetLeft() / MM, b.GetTop() / MM, b.GetRight() / MM, b.GetBottom() / MM)
        )

    def nearest_return(self, point):
        if point not in self.return_cache:
            self.return_cache[point] = min(
                (math.dist(point, xy) for uid, xy in self.return_vias.items() if uid not in self.removed),
                default=None,
            )
        return self.return_cache[point]

    def add(self, item, shape, ly, kind, label):
        if shape.is_empty:
            return
        net = item.GetNetname() if hasattr(item, "GetNetname") else ""
        local = (
            item.GetOwnClearance(ly) / MM
            if isinstance(ly, int) and ly != -1 and hasattr(item, "GetOwnClearance")
            else 0.0
        )
        cl = max(self.copper, self.project_clearances.get(net, 0), local)
        self.maximum_clearance = max(cl, self.maximum_clearance)
        self.objects.append(Object(shape, net, ly, key(item), label, kind, cl))

    @staticmethod
    def cells(bounds):
        x0, y0, x1, y1 = bounds
        return itertools.product(
            range(math.floor(x0), math.floor(x1) + 1), range(math.floor(y0), math.floor(y1) + 1)
        )

    def insert(self, obj):
        index = len(self.added)
        self.added.append(obj)
        for cell in self.cells(obj.shape.bounds):
            self.grid[cell].append(index)

    def nearby(self, shape, radius):
        indices = self.tree.query(shape, predicate="dwithin", distance=radius)
        for i in indices:
            obj = self.objects[i]
            if obj.uid not in self.removed:
                yield obj
        x0, y0, x1, y1 = shape.bounds
        dynamic = set()
        for cell in self.cells((x0 - radius, y0 - radius, x1 + radius, y1 + radius)):
            dynamic.update(self.grid[cell])
        for i in sorted(dynamic):
            yield self.added[i]

    def threshold(self, obj, net, radius, kind, ly, flash):
        clearance = max(self.copper, self.project_clearances.get(net, 0), obj.clearance)
        if obj.kind == "protected_plane" and kind == "via" and obj.net != net:
            return self.barrel + max(self.hole, obj.clearance, 0.20)
        if obj.kind == "via_keepout" and kind == "via":
            return radius
        if obj.kind == "track_keepout" and kind == "track" and ly == obj.layer:
            return radius
        if obj.kind == "hole":
            if kind == "via":
                threshold = self.barrel + self.holes
                if obj.net != net:
                    threshold = max(threshold, radius + max(self.hole, clearance))
                return threshold
            if obj.net != net and ly in obj.layer:
                return radius + max(self.hole, clearance)
        if obj.kind == "copper" and obj.net == net and net in self.point_to_point:
            # Contacting a second cap portal halfway down a dogbone creates a same-net stub or loop.
            if kind == "track" and obj.uid in self.via_ids and obj.layer == ly:
                return radius + clearance
            if kind == "via" and obj.layer == self.opposite:
                return radius + clearance
        if obj.kind == "copper" and obj.net != net:
            if kind == "track":
                return radius + clearance if ly == obj.layer else None
            limit = self.barrel + max(self.hole, clearance)
            return max(limit, radius + clearance) if obj.layer in flash else limit
        return None

    def blocker(self, net, shape, radius, kind, ly, ignored, flash):
        span = max(radius + self.maximum_clearance, radius + self.hole, self.barrel + self.holes) + self.guard
        for obj in self.nearby(shape, span):
            if obj.uid in ignored:
                continue
            threshold = self.threshold(obj, net, radius, kind, ly, flash)
            if threshold is not None and shape.distance(obj.shape) < threshold + self.guard:
                return obj.label + " " + (obj.net or obj.kind)
        return None

    def install(self, escape, option, new_uid):
        net = escape.pad.GetNetname()
        q = option["site"]
        uid = new_uid
        point = Point(q)
        self.removed.update(escape.retire)
        if not option.get("reuse"):
            self.via_ids.add(uid)
            self.insert(
                Object(
                    point.buffer(self.barrel + 0.0002, quad_segs=32),
                    net,
                    frozenset(self.layers),
                    uid,
                    "new barrel",
                    "hole",
                    self.copper,
                )
            )
            for layer in escape.flash:
                self.insert(
                    Object(
                        point.buffer(self.land + 0.0003, quad_segs=32),
                        net,
                        layer,
                        uid,
                        "new land",
                        "copper",
                        self.project_clearances.get(net, self.copper),
                    )
                )
            if net in self.rules.get("shared_nets", self.rules.get("direct_plane_nets", [])):
                self.ground_existing[net].append((q, uid, pcb.VIATYPE_THROUGH))
            if net in self.return_nets:
                self.return_vias[uid] = q
                self.return_cache.clear()
        else:
            self.ground_use[uid] += 1
        for ly, width, line in lead_shapes(option):
            self.insert(
                Object(
                    line.buffer(width / 2 + 0.0005),
                    net,
                    ly,
                    uid,
                    "new dogbone",
                    "copper",
                    self.project_clearances.get(net, self.copper),
                )
            )
        if net in self.rules.get("share_via_through_pad_nets", []):
            self.shared_pad_entries[net].append((escape.origin, uid, q, option["surface"]))


class CopperPaths:
    """Identify individual local launches by native track endpoints and plated layer spans."""

    def __init__(self, board):
        self.vias = defaultdict(list)
        self.edges = defaultdict(list)
        self.by_id = {}
        for t in board.GetTracks():
            self.by_id[key(t)] = t
            n = t.GetNetname()
            if isinstance(t, pcb.PCB_VIA):
                self.vias[n, loc(t.GetPosition())].append(t)
            else:
                ly = t.GetLayer()
                a, b = loc(t.GetStart()), loc(t.GetEnd())
                self.edges[n, ly, a].append((b, t))
                self.edges[n, ly, b].append((a, t))

    def first_via(self, n, ly, origin, exclude=(), limit=6.0):
        todo = [(0, 0, origin, ())]
        serial = itertools.count(1)
        seen = set()
        while todo:
            distance, _, p, edges = heapq.heappop(todo)
            if p in seen or distance > limit:
                continue
            seen.add(p)
            for v in self.vias[n, p]:
                if key(v) not in exclude and v.IsOnLayer(ly):
                    return v, edges, distance
            for end, t in self.edges[n, ly, p]:
                heapq.heappush(todo, (distance + t.GetLength() / MM, next(serial), end, edges + (t,)))
        return None, (), None

    def length_to(self, net, layer, origin, target):
        result = self.path_to(net, layer, origin, target)
        return result[0] if result is not None else None

    def path_to(self, net, layer, origin, target):
        todo = [(0.0, origin)]
        visited = set()
        previous = {}
        best = {origin: 0.0}
        while todo:
            d, start = heapq.heappop(todo)
            if start in visited:
                continue
            if start == target:
                steps = []
                while start != origin:
                    prior, track = previous[start]
                    steps.append((prior, track))
                    start = prior
                return d, list(reversed(steps))
            visited.add(start)
            for end, t in self.edges[net, layer, start]:
                next_distance = d + t.GetLength() / MM
                if next_distance < best.get(end, math.inf):
                    previous[end] = (start, t)
                    best[end] = next_distance
                    heapq.heappush(todo, (next_distance, end))
        return None


@dataclass
class Escape:
    pad: object
    row: dict
    origin: tuple
    face: int
    entry: object
    anchor: object
    terminal: object
    retire: set
    old_length: float
    width: float
    flash: set


def inspect(board, fp, paths, field, policy):
    rows = {}
    escapes = {}
    face = fp.GetLayer()
    if face not in field.outer:
        raise ValueError("Footprint must be on an exterior copper layer")
    for pad in sorted(fp.Pads(), key=lambda p: p.GetNumber()):
        pin = pad.GetNumber()
        n = pad.GetNetname()
        if not pin:
            continue
        if pin in rows:
            raise ValueError("BGA footprint has duplicate numbered lands")
        row = rows[pin] = {"ball": pin, "net": n, "center_mm": loc(pad.GetPosition())}
        if not n or n.startswith("unconnected-"):
            row["status"] = "unassigned"
            continue
        if pad.GetAttribute() != pcb.PAD_ATTRIB_SMD:
            row["status"] = "unsupported_pad"
            continue
        pos = row["center_mm"]
        v, top, toplen = paths.first_via(
            n, face, pos, limit=policy.get("existing_surface_path_limit_mm", 50.0)
        )
        if v is None:
            row["status"] = "no_local_endpoint_path"
            continue
        row["original_via_mm"] = loc(v.GetPosition())
        row["old_surface_length_mm"] = round(toplen, 6)
        if v.GetViaType() == pcb.VIATYPE_THROUGH:
            row.update(
                status="existing_through", escape_via_uuid=key(v), new_surface_length_mm=round(toplen, 6)
            )
            continue
        if v.GetViaType() not in (pcb.VIATYPE_BLIND, pcb.VIATYPE_MICROVIA):
            row["status"] = "unsupported_entry"
            continue
        inner = v.BottomLayer() if face == v.TopLayer() else v.TopLayer()
        vp = loc(v.GetPosition())
        anchor, beneath, buriedlen = paths.first_via(n, inner, vp, {key(v)}, limit=policy["reach_mm"] + 1.0)
        allow_plane = (
            n in policy.get("direct_plane_nets", ())
            and inner in field.plane_layers[n]
            and not paths.edges[n, inner, vp]
        )
        if not allow_plane and (anchor is None or anchor.GetViaType() != pcb.VIATYPE_BURIED):
            row["status"] = "unsupported_inner_topology"
            continue
        if not allow_plane and len(beneath) != 1:
            row["status"] = "branched_or_multisegment_inner_launch"
            continue
        # We retire only an exclusive native series chain. Preserve fan-outs used by another pad.
        points = {pos, vp}
        for t in top:
            points.update((loc(t.GetStart()), loc(t.GetEnd())))
        if any(
            len(paths.edges[n, face, p]) > 2
            or any(key(t) not in {key(t0) for t0 in top} for _, t in paths.edges[n, face, p])
            for p in points
        ):
            row["status"] = "shared_surface_junction"
            continue
        retire = {key(v), *(key(t) for t in top), *(key(t) for t in beneath)}
        flash = set(field.outer) | field.plane_layers[n]
        terminal = None
        if anchor:
            ap = loc(anchor.GetPosition())
            row["original_core_anchor_mm"] = ap
            retire.add(key(anchor))
            ends = [(ly, t) for ly in field.layers for _, t in paths.edges[n, ly, ap] if key(t) not in retire]
            if any(key(t) not in retire for _, t in paths.edges[n, inner, vp]):
                row["status"] = "shared_inner_junction"
                continue
            flash.update(ly for ly, _ in ends)
            if len(ends) == 1 and type(ends[0][1]) == pcb.PCB_TRACK:
                terminal = ends[0][1]
            if not ends and n not in field.plane_layers:
                row["status"] = "no_downstream_anchor"
                continue
        else:
            buriedlen = 0.0
        width = policy.get("width_by_class_mm", {}).get(pad.GetNetClassName(), policy["default_width_mm"])
        if top:
            width = top[0].GetWidth() / MM
        row["old_staged_copper_mm"] = round(toplen + (buriedlen or 0), 6)
        row["status"] = "pending"
        escapes[pin] = Escape(
            pad, row, pos, face, v, anchor, terminal, retire, toplen + (buriedlen or 0), width, flash
        )
    duplicate = Counter(i for e in escapes.values() for i in e.retire)
    for pin, e in list(escapes.items()):
        if any(duplicate[i] > 1 for i in e.retire):
            rows[pin]["status"] = "shared_via_or_track"
            del escapes[pin]
    return rows, escapes


def lead_shapes(option):
    if "curve_geometry" in option:
        yield option["layer"], option["width"], option["curve_geometry"]
    for layer, width, a, b in option["leads"]:
        yield layer, width, LineString([a, b])


def samples(points, count):
    """Resample a centerline by fractional arclength. A via-in-pad is a stationary sample."""
    offsets = [0.0]
    for a, b in zip(points, points[1:]):
        offsets.append(offsets[-1] + math.dist(a, b))
    if offsets[-1] < 1e-8:
        return [points[0]] * count
    verts = np.asarray(points, float)
    distances = np.linspace(0.0, offsets[-1], count)
    return list(zip(np.interp(distances, offsets, verts[:, 0]), np.interp(distances, offsets, verts[:, 1])))


def pair_space(a, b, length_a, length_b):
    """Pitch and planar ribbon proxy for equal fractional positions along two centerlines."""
    gap = [math.dist(p, q) for p, q in zip(a, b)]
    mean_gap = (sum(gap) - 0.5 * (gap[0] + gap[-1])) / (len(gap) - 1)
    return dict(
        ball_pitch_mm=gap[0],
        via_pitch_mm=gap[-1],
        minimum_sampled_pitch_mm=min(gap),
        maximum_sampled_pitch_mm=max(gap),
        mean_sampled_pitch_mm=mean_gap,
        separation_length_proxy_mm2=mean_gap * 0.5 * (length_a + length_b),
    )


def centerline(layer_path, origin):
    """Follow real saved segments and circular arcs in electrical order."""
    points = [origin]
    for start, t in layer_path:
        a, b = loc(t.GetStart()), loc(t.GetEnd())
        if isinstance(t, pcb.PCB_ARC):
            cen = loc(t.GetCenter())
            mid = loc(t.GetMid())

            def theta(point):
                return math.atan2(point[1] - cen[1], point[0] - cen[0])

            first, last, middle = theta(a), theta(b), theta(mid)
            sweep = (last - first) % math.tau
            if (middle - first) % math.tau > sweep:
                sweep -= math.tau
            radius = math.dist(a, cen)
            step = max(0.001, 2 * math.acos(max(-1.0, 1.0 - 0.0002 / max(radius, 0.0002))))
            slices = max(2, math.ceil(abs(sweep) / step))
            arc = [
                (
                    cen[0] + radius * math.cos(first + sweep * i / slices),
                    cen[1] + radius * math.sin(first + sweep * i / slices),
                )
                for i in range(slices + 1)
            ]
            arc[0], arc[-1] = a, b
            if start != a:
                arc.reverse()
            points.extend(arc[1:])
        else:
            points.append(b if start == a else a)
    return points


def rounded_path(vertices, radius, minimum):
    """Replace every polyline corner with tangent, native line–arc–line geometry."""
    if len(vertices) < 2:
        return None
    start = np.array(vertices[0], float)
    sequence = []
    points = [tuple(start)]
    radii = []
    length = 0.0
    for a, b, c in zip(vertices, vertices[1:], vertices[2:]):
        a, b, c = [np.array(p, float) for p in (a, b, c)]
        l1, l2 = np.linalg.norm(b - a), np.linalg.norm(c - b)
        u = (b - a) / l1
        v = (c - b) / l2
        phi = math.acos(float(np.clip(np.dot(u, v), -1.0, 1.0)))
        if phi < 0.00001:
            continue
        if phi > math.radians(150):
            return None
        sign = 1 if u[0] * v[1] - u[1] * v[0] > 0 else -1
        r = min(radius, 0.44 * min(l1, l2) / math.tan(phi / 2))
        if r < minimum:
            return None
        cut = r * math.tan(phi / 2)
        q = b - u * cut
        end = b + v * cut
        center = q + np.array((-u[1], u[0])) * sign * r
        angle = math.atan2(q[1] - center[1], q[0] - center[0])

        def on_circle(t):
            return (
                center[0] + r * math.cos(angle + sign * t * phi),
                center[1] + r * math.sin(angle + sign * t * phi),
            )

        if np.linalg.norm(q - start) > 0.000001:
            sequence.append(("L", tuple(start), tuple(q)))
            points.append(tuple(q))
            length += np.linalg.norm(q - start)
        sequence.append(("A", tuple(q), on_circle(0.5), tuple(end)))
        samples = max(3, math.ceil(phi / math.sqrt(0.0032 / r)))
        points.extend(on_circle(t / samples) for t in range(1, samples + 1))
        length += r * phi
        radii.append(r)
        start = end
    end = tuple(vertices[-1])
    if math.dist(start, end) > 0.000001:
        sequence.append(("L", tuple(start), end))
        points.append(end)
        length += math.dist(start, end)
    if len(points) < 2:
        return None
    geom = LineString(points)
    return sequence, geom, float(length), round(min(radii), 5) if radii else None


def channel_options(e, field, policy, many):
    """Search the actual inter-ball corridors for dogbones which need more than one segment."""
    reach = policy["reach_mm"]
    pitch = policy.get("channel_grid_mm", 0.10)
    size = math.ceil(reach / pitch)
    offset = np.arange(-size, size + 1) * pitch
    x, y = np.meshgrid(e.origin[0] + offset, e.origin[1] + offset)
    envelope = box(x.min() - 0.5, y.min() - 0.5, x.max() + 0.5, y.max() + 0.5)
    n = e.pad.GetNetname()
    nearby = list(field.nearby(envelope, field.maximum_clearance + 0.35))
    fixed = field.fixed_entries.get(e.pad.GetNumber())
    ignores = e.retire | ({fixed[1]} if fixed else set())

    def forbidden(kind, radius, layer):
        blocked = {}
        for obj in nearby:
            if obj.uid in ignores:
                continue
            required = field.threshold(obj, n, radius, kind, layer, e.flash)
            if required is None:
                continue
            # Repeated through lands on different layers have the same 2D footprint.
            sig = (obj.uid, obj.kind, tuple(round(v, 5) for v in obj.shape.bounds), round(required, 6))
            if sig not in blocked:
                blocked[sig] = obj.shape.buffer(required + field.guard + 0.003, quad_segs=12)
        return unary_union(list(blocked.values()))

    surface = forbidden("track", e.width / 2, e.face)
    barrel = forbidden("via", field.land, None)
    valid = ~contains_xy(surface, x, y)
    site = ~contains_xy(barrel, x, y)
    cap = (x - e.origin[0]) ** 2 + (y - e.origin[1]) ** 2 <= reach**2 + 0.000001
    valid &= cap
    valid &= contains_xy(field.material.buffer(-field.edge - e.width / 2), x, y)
    site &= contains_xy(field.material.buffer(-field.edge - field.land), x, y)
    if not valid[size, size]:
        return []
    offsets = [(i, j, math.hypot(i, j) * pitch) for i, j in itertools.product((-1, 0, 1), repeat=2) if i or j]
    height, width = x.shape
    start = (size, size)
    todo = [(0.0, start)]
    costs = {start: 0.0}
    prev = {}
    endpoints = []
    buckets = Counter()
    while todo:
        distance, (i, j) = heapq.heappop(todo)
        if distance > costs[i, j] + 0.000001:
            continue
        if (i, j) != start and site[i, j]:
            sector = int(((math.atan2(i - size, j - size) + math.pi) * 8 / math.pi) + 0.00001) % 16
            band = int(distance / 0.25)
            if buckets[sector, band] < 2:
                endpoints.append((i, j))
                buckets[sector, band] += 1
        for di, dj, length in offsets:
            a, b = i + di, j + dj
            if not (0 <= a < height and 0 <= b < width and valid[a, b]):
                continue
            if di and dj and (not valid[a, j] or not valid[i, b]):
                continue
            alt = distance + length
            if alt < costs.get((a, b), math.inf) - 0.000001:
                costs[a, b] = alt
                prev[a, b] = (i, j)
                heapq.heappush(todo, (alt, (a, b)))
    goals = []
    reuse_targets = []
    if fixed:
        q, uid = fixed
        reuse_targets.append((q, uid, q, 0.0))
    elif n in policy.get("shared_nets", policy.get("direct_plane_nets", [])):
        for q, uid, typ in field.ground_existing[n]:
            if typ != pcb.VIATYPE_THROUGH or uid in field.removed:
                continue
            if field.ground_use[uid] >= policy.get("max_additional_balls_per_via", 1):
                continue
            if math.dist(q, e.origin) > policy.get("share_return_radius_mm", 0):
                continue
            reuse_targets.append((q, uid, q, 0.0))
    if not fixed and n in policy.get("share_via_through_pad_nets", []):
        for q, uid, via_pos, additional_length in field.shared_pad_entries[n]:
            if q == e.origin or uid in field.removed:
                continue
            if field.ground_use[uid] >= policy.get("max_additional_balls_per_via", 1):
                continue
            if math.dist(q, e.origin) + additional_length > policy.get("share_return_radius_mm", 0):
                continue
            reuse_targets.append((q, uid, via_pos, additional_length))
    for q, uid, via_pos, additional_length in reuse_targets:
        i0, j0 = round((q[1] - e.origin[1]) / pitch) + size, round((q[0] - e.origin[0]) / pitch) + size
        for i in range(i0 - 1, i0 + 2):
            for j in range(j0 - 1, j0 + 2):
                if (i, j) not in costs:
                    continue
                corner = (float(x[i, j]), float(y[i, j]))
                if surface.intersects(LineString([corner, q])):
                    continue
                goals.append(
                    (
                        costs[i, j] + math.dist(q, corner) + additional_length,
                        (i, j),
                        q,
                        uid,
                        via_pos,
                        additional_length,
                    )
                )
    goals.sort(key=lambda row: row[0])
    if not fixed:
        goals.extend((costs[end], end, None, None, None, 0.0) for end in endpoints)
    limit = 140 if many else 3
    results = []
    lengths = Counter()
    for _, end, shared_point, shared_uid, via_pos, additional_length in goals:
        chain = [end]
        while chain[-1] != start:
            chain.append(prev[chain[-1]])
        chain = [(float(x[i, j]), float(y[i, j])) for i, j in reversed(chain)]
        if shared_point and math.dist(chain[-1], shared_point) > 0.00001:
            chain.append(shared_point)
        simple = [chain[0]]
        idx = 0
        while idx < len(chain) - 1:
            next_idx = next(
                (
                    j
                    for j in range(len(chain) - 1, idx, -1)
                    if not surface.intersects(LineString([chain[idx], chain[j]]))
                ),
                None,
            )
            if next_idx is None:
                break
            simple.append(chain[next_idx])
            idx = next_idx
        if idx != len(chain) - 1:
            continue
        q = loc(vec(simple[-1]))
        simple[-1] = q
        if not shared_uid and field.blocker(n, Point(q), field.land, "via", None, e.retire, e.flash):
            continue
        for radius in (0.52, 0.35, 0.24, 0.18):
            fit = rounded_path(simple, radius, policy.get("minimum_bend_radius_mm", 0.18))
            if not fit:
                continue
            path, geometry, length, r = fit
            if surface.intersects(geometry):
                continue
            if field.blocker(n, geometry, e.width / 2, "track", e.face, ignores, e.flash):
                continue
            # Give pairs a choice of both short and longer matched local paths.
            group = int(length / 0.2)
            if many and lengths[group] >= 8:
                break
            lengths[group] += 1
            total = length + additional_length
            if shared_uid and not fixed and total > policy.get("share_return_radius_mm", 0):
                continue
            option = dict(
                site=via_pos if shared_uid else q,
                path=path,
                curve_geometry=geometry,
                minimum_radius=r,
                layer=e.face,
                width=e.width,
                leads=[],
                trim=0.0,
                delta=total,
                surface=total,
            )
            if shared_uid:
                option["reuse"] = shared_uid
            if additional_length:
                option["surface_touch"] = q
            results.append(option)
            break
        if len(results) >= limit:
            break
    return results


def options(e, field, policy, *, tight=False, limit=None):
    """Place or shorten a straight interior endpoint, keeping its native tangent intact."""
    ap = loc(e.anchor.GetPosition()) if e.anchor else None
    base = e.origin
    sites = []
    reach = policy["reach_mm"]
    net = e.pad.GetNetname()
    ground_candidates = {}
    fixed = field.fixed_entries.get(e.pad.GetNumber())
    if fixed:
        pos, uid = fixed
        ground_candidates[pos] = ("reuse", uid)
        sites.append((pos, 0.0))
    elif not ap and net in policy.get("shared_nets", policy.get("direct_plane_nets", [])):
        for p, uid, typ in sorted(
            field.ground_existing[net], key=lambda q: (q[2] != pcb.VIATYPE_THROUGH, math.dist(base, q[0]))
        ):
            if uid in field.removed or math.dist(base, p) > policy.get("share_return_radius_mm", 0):
                continue
            if typ == pcb.VIATYPE_THROUGH and field.ground_use[uid] >= policy.get(
                "max_additional_balls_per_via", 1
            ):
                continue
            ground_candidates[p] = ("reuse" if typ == pcb.VIATYPE_THROUGH else "promote", uid)
            sites.append((p, 0.0))
    if not fixed and not ap:
        sites.extend(
            (tuple(pt), 0.0) for pt in policy.get("preferred_sites_by_ball", {}).get(e.pad.GetNumber(), [])
        )
    if fixed:
        pass
    elif ap:
        sites.append((ap, 0.0))
        if e.terminal:
            a, b = loc(e.terminal.GetStart()), loc(e.terminal.GetEnd())
            other = b if a == ap else a
            d = math.dist(ap, other)
            direction = ((other[0] - ap[0]) / d, (other[1] - ap[1]) / d)
            # Positive s trims existing copper. Negative s extends along the same tangent.
            step = 0.035 if tight else 0.075
            for i in range(1, math.ceil(reach / step) + 1):
                for s in (i * step, -i * step):
                    if s >= d - 0.025:
                        continue
                    sites.append(((ap[0] + direction[0] * s, ap[1] + direction[1] * s), s))
    else:
        sites.append((base, 0.0))
        if e.entry is not None:
            sites.append((loc(e.entry.GetPosition()), 0.0))
        if tight:
            step = 0.055
            extent = min(reach, policy.get("fine_direct_radius_mm", reach))
            cells = range(-math.ceil(extent / step), math.ceil(extent / step) + 1)
            sites += sorted(
                [
                    ((base[0] + i * step, base[1] + j * step), 0.0)
                    for i in cells
                    for j in cells
                    if (i * i + j * j) * step * step <= extent * extent
                ],
                key=lambda t: math.dist(base, t[0]),
            )
        else:
            for dist in (0.16, 0.24, 0.32, 0.40, 0.5, 0.60, 0.70, 0.82, 0.96, 1.10, 1.25, 1.40, 1.60):
                if dist > reach:
                    break
                for i in range(24):
                    sites.append(
                        (
                            (
                                base[0] + dist * math.cos(i * math.tau / 24),
                                base[1] + dist * math.sin(i * math.tau / 24),
                            ),
                            0.0,
                        )
                    )
    ignores = set(e.retire)
    reasons = Counter()
    found = []
    seen = set()
    n = e.pad.GetNetname()
    for q, shrink in sites:
        q = loc(vec(q))
        if q in seen or math.dist(base, q) > reach:
            continue
        seen.add(q)
        pt = Point(q)
        if not field.material.covers(pt) or field.material.boundary.distance(pt) < field.edge + field.land:
            reasons["profile clearance"] += 1
            continue
        mode, extra_uid = ground_candidates.get(q, (None, None))
        local_ignore = ignores | ({extra_uid} if extra_uid else set())
        block = (
            None if mode == "reuse" else field.blocker(n, pt, field.land, "via", None, local_ignore, e.flash)
        )
        leads = []
        if not block and math.dist(base, q) > 0.00001:
            leads.append((e.face, e.width, base, q))
        if not block and shrink < 0:
            leads.append((e.terminal.GetLayer(), e.terminal.GetWidth() / MM, ap, q))
        for ly, width, a, b in leads:
            if block:
                break
            segment = LineString([a, b])
            if (
                not field.material.covers(segment)
                or field.material.boundary.distance(segment) < field.edge + width / 2
            ):
                block = "dogbone outside material"
            else:
                block = field.blocker(n, segment, width / 2, "track", ly, local_ignore, e.flash)
        if block:
            reasons[block] += 1
            continue
        new = math.dist(base, q)
        delta = new - e.old_length - shrink
        opt = dict(site=q, leads=leads, trim=shrink, delta=delta, surface=new)
        if mode:
            opt[mode] = extra_uid
        found.append(opt)
        if len(found) >= (limit if limit is not None else (10 if ap else 1)):
            break
    return found, reasons


def write_escape(board, e, o, paths, retired, field):
    if o.get("promote"):
        e.retire.add(o["promote"])
    for uid in e.retire:
        item = paths.by_id[uid]
        board.Remove(item)
        retired.append(item)
    via_uid = o.get("reuse")
    if not via_uid:
        via = pcb.PCB_VIA(board)
        via.SetViaType(pcb.VIATYPE_THROUGH)
        via.SetLayerPair(field.layers[0], field.layers[-1])
        via.SetWidth(round(field.diameter * MM))
        via.SetDrill(round(field.drill * MM))
        via.SetRemoveUnconnected(True)
        via.SetKeepStartEnd(True)
        via.SetFillingMode(pcb.FILLING_MODE_FILLED)
        via.SetCappingMode(pcb.CAPPING_MODE_CAPPED)
        via.SetPosition(vec(o["site"]))
        via.SetNetCode(e.pad.GetNetCode())
        board.Add(via)
        via_uid = key(via)
    if o["trim"]:
        original = loc(e.anchor.GetPosition())
        if loc(e.terminal.GetStart()) == original:
            e.terminal.SetStart(vec(o["site"]))
        else:
            e.terminal.SetEnd(vec(o["site"]))
    if o["surface"] > 0.00001:
        for curve in o.get("path", [("L", e.origin, o["site"])]):
            t = pcb.PCB_ARC(board) if curve[0] == "A" else pcb.PCB_TRACK(board)
            t.SetStart(vec(curve[1]))
            t.SetEnd(vec(curve[-1]))
            if curve[0] == "A":
                t.SetMid(vec(curve[2]))
            t.SetLayer(e.face)
            t.SetNetCode(e.pad.GetNetCode())
            t.SetWidth(round(e.width * MM))
            board.Add(t)
    field.install(e, o, via_uid)
    e.row.update(
        status="converted_through",
        escape_via_uuid=via_uid,
        new_via_mm=o["site"],
        via_action="share" if o.get("reuse") else "extend_buried" if o.get("promote") else "new",
        new_surface_length_mm=round(o["surface"], 6),
        minimum_curve_radius_mm=o.get("minimum_radius"),
        lateral_copper_change_mm=round(o["delta"], 6),
        interior_terminal_trim_mm=round(o["trim"], 6),
        removed_uuids=sorted(e.retire),
    )
    if o.get("surface_touch"):
        e.row["shared_surface_touch_mm"] = o["surface_touch"]


def valid_policy(policy):
    for label in ("diameter_mm", "drill_mm", "reach_mm", "default_width_mm", "pair_perturbation_mm"):
        if not math.isfinite(policy[label]) or policy[label] <= 0:
            raise ValueError(f"Invalid {label}")
    if policy["drill_mm"] >= policy["diameter_mm"]:
        raise ValueError("Drill must be smaller than land")
    if policy["reach_mm"] > 5:
        raise ValueError("Local escape search supports at most 5 mm")
    if any(not math.isfinite(v) or v <= 0 for v in policy.get("width_by_class_mm", {}).values()):
        raise ValueError("Invalid class escape width")
    if any(not math.isfinite(v) or v <= 0 for v in policy.get("width_by_ball_mm", {}).values()):
        raise ValueError("Invalid individual escape width")
    if not 0.025 <= policy.get("channel_grid_mm", 0.10) <= 0.25:
        raise ValueError("Channel grid must be between 0.025 mm and 0.25 mm")
    if not 0.05 <= policy.get("minimum_bend_radius_mm", 0.18) <= 2.0:
        raise ValueError("Minimum local bend radius must be between 0.05 and 2 mm")
    if not 0.001 <= policy.get("comparison_guard_mm", GUARD) <= 0.1:
        raise ValueError("Polygon comparison guard must be between 0.001 and 0.1 mm")
    for name in ("via_pitch_weight", "return_distance_weight", "skew_weight"):
        val = policy.get(name, 1.0)
        if not math.isfinite(val) or val < 0:
            raise ValueError(f"Invalid {name}")


def local_witness(path, reference, rows, policy=None):
    board = pcb.LoadBoard(str(path))
    paths = CopperPaths(board)
    fp = board.FindFootprintByReference(reference)
    verified = 0
    errors = []
    by_net = defaultdict(list)
    policy = policy or {}
    signals = point_to_point_names(fp, policy)
    signal_vias = defaultdict(list)
    for uid, candidate in paths.by_id.items():
        if (
            isinstance(candidate, pcb.PCB_VIA)
            and candidate.GetNetname() in signals
            and candidate.IsOnLayer(fp.GetLayer())
            and candidate.FlashLayer(fp.GetLayer())
        ):
            signal_vias[candidate.GetNetname()].append(candidate)
    incidental = []
    returns = {
        uid: loc(v.GetPosition())
        for uid, v in paths.by_id.items()
        if isinstance(v, pcb.PCB_VIA)
        and v.GetViaType() == pcb.VIATYPE_THROUGH
        and v.GetNetname() in policy.get("return_nets", ["GND"])
    }
    for row in rows:
        if row["status"] not in ("existing_through", "converted_through"):
            continue
        via = paths.by_id[row["escape_via_uuid"]]
        pad = fp.FindPadByNumber(row["ball"])
        if not (
            isinstance(via, pcb.PCB_VIA)
            and via.GetViaType() == pcb.VIATYPE_THROUGH
            and via.GetNetname() == pad.GetNetname() == row["net"]
        ):
            raise ValueError(f"Saved via identity mismatch at {reference}.{row['ball']}")
        xy = loc(via.GetPosition())
        origin = loc(pad.GetPosition())
        walked = paths.path_to(row["net"], fp.GetLayer(), origin, xy)
        if walked is None:
            raise ValueError(f"Saved through escape has no pad-to-barrel copper at {reference}.{row['ball']}")
        length, steps = walked
        row["via_center_mm"] = xy
        row["surface_native_widths_mm"] = sorted(set(t.GetWidth() / MM for _, t in steps))
        radii = [t.GetRadius() / MM for _, t in steps if isinstance(t, pcb.PCB_ARC)]
        row["surface_native_arcs"] = len(radii)
        row["surface_minimum_native_radius_mm"] = round(min(radii), 5) if radii else None
        if row["net"] in signals:
            contacts = []
            for other in signal_vias[row["net"]]:
                if key(other) == key(via):
                    continue
                pt = Point(loc(other.GetPosition()))
                measured = min(
                    (
                        pt.distance(LineString(centerline([(start, t)], start))) - t.GetWidth() / 2 / MM
                        for start, t in steps
                    ),
                    default=pt.distance(Point(origin)),
                )
                gap = measured - other.GetWidth(fp.GetLayer()) / 2 / MM
                if gap <= 0.0005:
                    contacts.append(
                        dict(uuid=key(other), xy_mm=loc(other.GetPosition()), edge_gap_mm=round(gap, 6))
                    )
            row["incidental_same_net_via_contacts"] = contacts
            if contacts:
                incidental.append(dict(ball=row["ball"], net=row["net"], contacts=contacts))
        if returns and row["net"] not in policy.get("return_nets", ["GND"]):
            uid = min(returns, key=lambda k: math.dist(xy, returns[k]))
            row["nearest_return_through_mm"] = round(math.dist(xy, returns[uid]), 6)
            row["nearest_return_through_uuid"] = uid
        by_net[row["net"]].append((row, samples(centerline(steps, origin), 33)))
        error = abs(length - row["new_surface_length_mm"])
        if error > 0.002:
            raise ValueError(f"Saved path length differs by {error:g} mm at {reference}.{row['ball']}")
        row["measured_saved_surface_mm"] = round(length, 6)
        errors.append(error)
        verified += 1
    pairs = []
    for net, positive in sorted(by_net.items()):
        for p, n in policy.get("pair_suffixes", [["_P", "_N"]]):
            if len(positive) != 1 or not net.endswith(p):
                continue
            negative = by_net.get(net[: -len(p)] + n, [])
            if len(negative) != 1:
                continue
            (a, aa), (b, bb) = positive[0], negative[0]
            metrics = pair_space(aa, bb, a["measured_saved_surface_mm"], b["measured_saved_surface_mm"])
            metrics["surface_length_difference_mm"] = abs(
                a["measured_saved_surface_mm"] - b["measured_saved_surface_mm"]
            )
            entry = dict(
                pair=net[: -len(p)], p=a["ball"], n=b["ball"], **{k: round(v, 6) for k, v in metrics.items()}
            )
            entry["p_nearest_return_through_mm"] = a.get("nearest_return_through_mm")
            entry["n_nearest_return_through_mm"] = b.get("nearest_return_through_mm")
            pairs.append(entry)
    return dict(
        through_escapes_traced_on_saved_copper=verified,
        max_length_roundtrip_error_mm=round(max(errors, default=0), 7),
        matched_pair_launches=pairs,
        centerline_samples_per_launch=33,
        signals_touching_another_via_on_the_surface_path=incidental,
    )


def new_ball_escapes(fp, field, paths, policy):
    """A fresh field retains all occupied opposing-face lands, fixed copper and drill geometry."""
    rows, escapes = {}, {}
    face = fp.GetLayer()
    for pad in sorted(fp.Pads(), key=lambda p: p.GetNumber()):
        pin = pad.GetNumber()
        if not pin:
            continue
        if pin in rows:
            raise ValueError("BGA footprint has duplicate numbered lands")
        n = pad.GetNetname()
        pos = loc(pad.GetPosition())
        row = rows[pin] = {"ball": pin, "net": n, "center_mm": pos}
        if not n or n.startswith("unconnected-"):
            row["status"] = "unassigned"
            continue
        if pad.GetAttribute() != pcb.PAD_ATTRIB_SMD:
            row["status"] = "unsupported_pad"
            continue
        v, _, dist = paths.first_via(n, face, pos, limit=policy.get("existing_surface_path_limit_mm", 50.0))
        if v is not None:
            if v.GetViaType() == pcb.VIATYPE_THROUGH:
                row.update(
                    status="existing_through",
                    escape_via_uuid=key(v),
                    original_via_mm=loc(v.GetPosition()),
                    new_surface_length_mm=round(dist, 6),
                )
            else:
                row["status"] = "existing_hdi_entry"
            continue
        if paths.edges[n, face, pos]:
            row["status"] = "existing_unterminated_trace"
            continue
        widths = policy.get("width_by_class_mm", {})
        width = policy.get("width_by_ball_mm", {}).get(
            pin, widths.get(pad.GetNetClassName(), policy["default_width_mm"])
        )
        row["status"] = "pending"
        escapes[pin] = Escape(pad, row, pos, face, None, None, None, set(), 0.0, width, set(field.layers))
    return rows, escapes


def convert(board_path, footprint, policy, output, report_path, mode="collapse"):
    valid_policy(policy)
    source = Path(board_path).resolve()
    target = Path(output).resolve()
    if source == target:
        raise ValueError("The output must be a separate candidate")
    b = pcb.LoadBoard(str(source))
    b.BuildConnectivity()
    fp = b.FindFootprintByReference(footprint)
    if fp is None:
        raise ValueError(f"Footprint {footprint} missing")
    paths = CopperPaths(b)
    field = LocalCopper(b, fp, policy, source)
    if mode not in ("collapse", "place"):
        raise ValueError("Unknown breakout mode")
    fresh = mode == "place"
    rows, escapes = (
        new_ball_escapes(fp, field, paths, policy) if fresh else inspect(b, fp, paths, field, policy)
    )
    selected = set(policy.get("only_balls", []))
    if selected:
        if not selected <= rows.keys():
            raise ValueError(f"Unknown numbered pad in only_balls at {footprint}")
        for pin in set(escapes) - selected:
            rows[pin]["status"] = "outside_selected_pads"
            del escapes[pin]
    for pin, record in policy.get("fixed_entries_by_ball", {}).items():
        if not fresh:
            raise ValueError("Fixed mechanical entries are supported in placement mode")
        via = paths.by_id.get(record["via_uuid"])
        if (
            pin not in rows
            or not isinstance(via, pcb.PCB_VIA)
            or via.GetViaType() != pcb.VIATYPE_THROUGH
            or via.GetNetname() != rows[pin]["net"]
            or loc(via.GetPosition()) != tuple(record["xy_mm"])
        ):
            raise ValueError(f"Fixed through entry mismatch at {footprint}.{pin}")
        uid = key(via)
        if rows[pin]["status"] == "existing_through" and rows[pin]["escape_via_uuid"] != uid:
            raise ValueError(f"Already connected to a different fixed entry at {footprint}.{pin}")
        field.fixed_entries[pin] = (loc(via.GetPosition()), uid)
    for row in rows.values():
        if row["status"] == "existing_through" and row["net"] in policy.get("share_via_through_pad_nets", []):
            field.shared_pad_entries[row["net"]].append(
                (
                    row["center_mm"],
                    row["escape_via_uuid"],
                    row["original_via_mm"],
                    row["new_surface_length_mm"],
                )
            )
    existing = Counter(row["escape_via_uuid"] for row in rows.values() if row["status"] == "existing_through")
    field.ground_use.update({uid: count - 1 for uid, count in existing.items()})
    by_net = defaultdict(list)
    for pin, row in rows.items():
        by_net[row["net"]].append(pin)
    pairs = {}
    for n, pins in by_net.items():
        for pos, neg in policy.get("pair_suffixes", [["_P", "_N"]]):
            if n.endswith(pos) and len(pins) == 1:
                other = by_net.get(n[: -len(pos)] + neg, [])
                if len(other) == 1:
                    pairs[pins[0]] = other[0]
                    pairs[other[0]] = pins[0]
    retired = []

    # Prioritize differential groups, then pad centers covered by facing copper.
    # Singles with an open in-pad site need fewer scarce interstitial sites.
    def priority(i):
        e = escapes[i]
        crowded = False
        if fresh:
            crowded = bool(
                field.blocker(e.pad.GetNetname(), Point(e.origin), field.land, "via", None, set(), e.flash)
            )
        first = policy.get("priority_balls", [])
        reserve = (
            fresh
            and policy.get("reserve_open_ground_first", False)
            and not crowded
            and e.pad.GetNetname() in field.return_nets
        )
        return (
            first.index(i) if i in first else len(first),
            not reserve,
            i not in pairs,
            e.pad.GetNetname() in policy.get("direct_plane_nets", []),
            not crowded,
            e.anchor is None,
            i,
        )

    order = sorted(escapes, key=priority)
    handled = set()
    for pin in order:
        if pin in handled:
            continue
        counterpart = pairs.get(pin)
        both = bool(counterpart and counterpart in escapes)
        work = [pin, counterpart] if both else [pin]
        handled.update(work)
        candidates = []
        for i in work:
            should_compare_returns = (
                fresh and field.return_vias and escapes[i].pad.GetNetname() not in field.return_nets
            )
            result, why = options(
                escapes[i],
                field,
                policy,
                limit=600 if fresh and counterpart else 12 if should_compare_returns else None,
            )
            if not result and (not fresh or policy.get("fine_direct_radius_mm", 0) > 0):
                result, twhy = options(
                    escapes[i], field, policy, tight=True, limit=64 if fresh and counterpart else None
                )
                why.update(twhy)
            candidates.append(result)
            if not result:
                rows[i].update(status="no_clear_site", dominant_blockers=why.most_common(5))
        if counterpart and not both and rows[counterpart]["status"] != "existing_through":
            for i in work:
                rows[i]["status"] = "unresolved_pair_member"
            continue
        expanded = fresh and any(not c for c in candidates)
        if expanded:
            for j, i in enumerate(work):
                candidates[j].extend(channel_options(escapes[i], field, policy, bool(counterpart)))
        if any(not c for c in candidates):
            for j, i in enumerate(work):
                rows[i]["status"] = "no_clear_site" if not candidates[j] else "unresolved_pair_member"
            continue

        def pair_skew(q):
            if not counterpart:
                return 0.0
            if both:
                return abs(q[0]["delta"] - q[1]["delta"])
            previous = rows[counterpart].get("new_surface_length_mm", 0.0) if fresh else 0.0
            return abs(q[0]["delta"] - previous)

        cached_samples = {}

        def sample_candidate(pin, opt):
            identity = id(opt)
            if identity not in cached_samples:
                points = (
                    list(opt["curve_geometry"].coords)
                    if "curve_geometry" in opt
                    else (escapes[pin].origin, opt["site"])
                )
                cached_samples[identity] = samples(points, 9)
            return cached_samples[identity]

        def score(q):
            skew = pair_skew(q)
            lengths = sum(o["surface"] for o in q)
            change = sum(abs(o["delta"]) for o in q)
            if not fresh:
                return (round(skew, 6), change, lengths)
            returned = max((field.nearest_return(o["site"]) or 0.0 for o in q), default=0.0)
            if both:
                a, b = q
                geometry = pair_space(
                    sample_candidate(pin, a), sample_candidate(counterpart, b), a["surface"], b["surface"]
                )
                # All terms here use millimetres; divide the ribbon area by the source ball pitch.
                pitch = max(0.01, geometry["ball_pitch_mm"])
                cost = (
                    geometry["separation_length_proxy_mm2"] / pitch
                    + 0.25 * lengths
                    + policy.get("via_pitch_weight", 0.5) * geometry["via_pitch_mm"]
                    + policy.get("skew_weight", 2.0) * skew
                    + policy.get("return_distance_weight", 0.20) * returned
                )
                return (round(cost, 6), round(skew, 6), geometry["maximum_sampled_pitch_mm"], lengths)
            cost = lengths
            if escapes[pin].pad.GetNetname() not in field.return_nets:
                cost += policy.get("return_distance_weight", 0.20) * returned
            return (round(cost, 6), round(skew, 6), change)

        def choose():
            choices = (
                q
                for q in itertools.product(*candidates)
                if not both or abs(q[0]["delta"] - q[1]["delta"]) <= policy["pair_perturbation_mm"]
            )
            for q in sorted(choices, key=score):
                if counterpart and pair_skew(q) > policy["pair_perturbation_mm"]:
                    continue
                if both:
                    # Check both proposed dogbones and barrel-to-trace clearances, including same-side facing copper.
                    first, second = q
                    a, bp = Point(first["site"]), Point(second["site"])
                    if (
                        a.distance(bp)
                        < max(field.diameter + field.copper, field.drill + field.holes) + field.guard
                    ):
                        continue

                    def track_conflict(left, other, one, two):
                        gap = max(
                            field.project_clearances[one.pad.GetNetname()],
                            field.project_clearances[two.pad.GetNetname()],
                        )
                        for ly, width, line in lead_shapes(left):
                            if (
                                line.distance(Point(other["site"]))
                                < width / 2 + field.land + gap + field.guard
                            ):
                                return True
                            for l2, w2, right_line in lead_shapes(other):
                                if (
                                    ly == l2
                                    and line.distance(right_line) < (width + w2) / 2 + gap + field.guard
                                ):
                                    return True
                        return False

                    if track_conflict(first, second, escapes[pin], escapes[counterpart]) or track_conflict(
                        second, first, escapes[counterpart], escapes[pin]
                    ):
                        continue
                return q
            return None

        accepted = choose()
        if accepted is None and fresh and not expanded:
            for j, i in enumerate(work):
                candidates[j].extend(channel_options(escapes[i], field, policy, bool(counterpart)))
            accepted = choose()
        if accepted is None:
            for i in work:
                rows[i]["status"] = "pair_delta_or_clearance"
            continue
        for i, o in zip(work, accepted):
            write_escape(b, escapes[i], o, paths, retired, field)
            rows[i]["surface_escape_width_mm"] = escapes[i].width
        if counterpart:
            for i in work:
                rows[i]["pair_differential_change_mm"] = round(pair_skew(accepted), 6)
    cfg = target.with_suffix(".kicad_pro")
    cfg_data = cfg.read_bytes() if cfg.exists() else None
    target.parent.mkdir(parents=True, exist_ok=True)
    pcb.SaveBoard(str(target), b)
    if cfg_data is not None:
        cfg.write_bytes(cfg_data)
    count = Counter(row["status"] for row in rows.values())
    via_types = {
        pcb.VIATYPE_THROUGH: "through",
        pcb.VIATYPE_MICROVIA: "laser",
        pcb.VIATYPE_BURIED: "buried",
        pcb.VIATYPE_BLIND: "blind",
    }
    via_count = {name: 0 for name in via_types.values()}
    for item in b.GetTracks():
        if isinstance(item, pcb.PCB_VIA):
            via_count[via_types[item.GetViaType()]] += 1
    result = {
        "mode": mode,
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "candidate_before_refill_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "reference": footprint,
        "enabled_copper_layers": len(field.layers),
        "policy": policy,
        "all_numbered_balls": len(rows),
        "assigned_balls": len(rows) - count["unassigned"],
        "local_through_escapes": count["existing_through"] + count["converted_through"],
        "status_counts": dict(count),
        "native_board_vias_before_refill": via_count,
        "native_witness": local_witness(target, footprint, rows.values(), policy),
        "geometry_budget_mm": ERROR_NM / MM,
        "comparison_guard_mm": field.guard,
        "fixed_items_using_conservative_native_polygon_hull": sorted(field.conservative_hulls),
        "rows": list(rows.values()),
    }
    Path(report_path).write_text(json.dumps(result, indent=2) + "\n")
    return result


def write_csv_tables(report, anchors=None, pairs=None):
    if anchors:
        fields = (
            "ball",
            "net",
            "status",
            "ball_x_mm",
            "ball_y_mm",
            "through_x_mm",
            "through_y_mm",
            "escape_via_uuid",
            "measured_saved_surface_mm",
            "surface_native_arcs",
            "surface_minimum_native_radius_mm",
            "nearest_return_through_mm",
            "nearest_return_through_uuid",
        )
        with Path(anchors).open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            for row in report["rows"]:
                x, y = row["center_mm"]
                vx, vy = row.get("via_center_mm", (None, None))
                writer.writerow(dict(row, ball_x_mm=x, ball_y_mm=y, through_x_mm=vx, through_y_mm=vy))
    if pairs:
        fields = (
            "pair",
            "p",
            "n",
            "ball_pitch_mm",
            "via_pitch_mm",
            "minimum_sampled_pitch_mm",
            "maximum_sampled_pitch_mm",
            "mean_sampled_pitch_mm",
            "separation_length_proxy_mm2",
            "surface_length_difference_mm",
            "p_nearest_return_through_mm",
            "n_nearest_return_through_mm",
        )
        with Path(pairs).open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(report["native_witness"]["matched_pair_launches"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", type=Path)
    parser.add_argument("footprint")
    parser.add_argument("--mode", choices=("collapse", "place"), default="collapse")
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument(
        "--drc-report", type=Path, help="Refill and run native KiCad DRC on the written candidate"
    )
    parser.add_argument(
        "--schematic-parity", action="store_true", help="Include the project's matching schematic in DRC"
    )
    parser.add_argument(
        "--anchors-csv", type=Path, help="Export all numbered ball positions and local through anchors"
    )
    parser.add_argument(
        "--pairs-csv", type=Path, help="Export measured launch pitch, separation and nearest return barrel"
    )
    args = parser.parse_args()
    if args.schematic_parity and not args.drc_report:
        parser.error("--schematic-parity requires --drc-report")
    r = convert(
        args.board, args.footprint, json.loads(args.policy.read_text()), args.out, args.report, args.mode
    )
    if args.drc_report:
        cmd = [
            "kicad-cli",
            "pcb",
            "drc",
            "--refill-zones",
            "--save-board",
            "--format",
            "json",
            "-o",
            str(args.drc_report),
        ]
        if args.schematic_parity:
            cmd.append("--schematic-parity")
        subprocess.run([*cmd, str(args.out)], check=True)
        drc = json.loads(args.drc_report.read_text())
        r["refilled_candidate_sha256"] = hashlib.sha256(args.out.read_bytes()).hexdigest()
        r["native_drc"] = {
            "by_type": dict(Counter(v["type"] for v in drc["violations"])),
            "by_severity": dict(Counter(v["severity"] for v in drc["violations"])),
            "unconnected_items": len(drc["unconnected_items"]),
            "schematic_parity_requested": args.schematic_parity,
            "schematic_parity": len(drc["schematic_parity"]),
        }
        r["native_witness"] = local_witness(args.out, args.footprint, r["rows"], r["policy"])
        args.report.write_text(json.dumps(r, indent=2) + "\n")
    write_csv_tables(r, args.anchors_csv, args.pairs_csv)
    print(
        json.dumps(
            {
                k: r[k]
                for k in ("all_numbered_balls", "assigned_balls", "local_through_escapes", "status_counts")
            },
            indent=2,
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
