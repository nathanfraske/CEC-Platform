"""Read native routing windows and generate fixed-endpoint alternatives.

The local oracle measures tracks, pad copper and flashed via lands. Whole-board
KiCad checks are a separate operation. All dimensions are in millimetres.
"""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations
import math

import numpy as np
import pcbnew as k
from shapely import STRtree, distance, line_interpolate_point
from shapely.geometry import LineString, Point, Polygon, box

from cec_bus_spine import biarc
from cec_hf_channel import native_line
from native_geometry import joins, xy
from geometry import perceptual_features


@dataclass
class Track:
    uid: str
    net: str
    layer: int
    width: float
    points: np.ndarray

    @property
    def length(self):
        return float(np.linalg.norm(np.diff(self.points, axis=0), axis=1).sum())


def footprint_shape(pad, layer):
    outlines = k.SHAPE_POLY_SET()
    pad.TransformShapeToPolygon(outlines, layer, 0, 3000, k.ERROR_INSIDE, False)
    for i in range(outlines.OutlineCount()):
        ring = outlines.COutline(i)
        if ring.PointCount() >= 3:
            polygon = Polygon([xy(ring.CPoint(j)) for j in range(ring.PointCount())])
            if not polygon.is_empty and polygon.is_valid:
                yield polygon


class BoardWindows:
    def __init__(self, path):
        self.board = k.LoadBoard(str(path))
        self.layers = list(self.board.GetEnabledLayers().CuStack())
        self.copper = defaultdict(list)
        self.tracks = []
        self.vias = defaultdict(list)
        pad_coords = []
        for item in self.board.GetTracks():
            net = item.GetNetname()
            uid = item.m_Uuid.AsString()
            if isinstance(item, k.PCB_VIA):
                center = xy(item.GetPosition())
                self.vias[net].append(center)
                for i, layer in enumerate(self.layers):
                    if item.IsOnLayer(layer) and item.FlashLayer(layer):
                        radius = item.GetWidth(layer) / 2e6
                        self.copper[i].append((net, uid, Point(center).buffer(radius, quad_segs=12)))
                continue
            if item.GetLayer() not in self.layers or item.GetLength() <= 0:
                continue
            foil = self.layers.index(item.GetLayer())
            width = item.GetWidth()/1e6
            line = native_line(item, k, chord_mm=.003)
            points = np.asarray(line.coords)
            if line.length > .001:
                self.tracks.append(Track(uid, net, foil, width, points))
                self.copper[foil].append((net, uid, line.buffer(width/2, quad_segs=10)))
        for pad in self.board.GetPads():
            if not pad.GetNumber():
                continue
            net, uid = pad.GetNetname(), pad.m_Uuid.AsString()
            x, y = xy(pad.GetPosition())
            size = pad.GetSize()
            pad_coords.append((x, y, round(size.x/1e6, 3), round(size.y/1e6, 3)))
            for i, layer in enumerate(self.layers):
                if pad.IsOnLayer(layer) and pad.FlashLayer(layer):
                    self.copper[i].extend((net, uid, p) for p in footprint_shape(pad, layer))
        self.trees = {foil: STRtree([shape for _, _, shape in rows]) for foil, rows in self.copper.items()}
        layout = np.array(pad_coords)
        if len(layout):
            layout[:, :2] -= layout[:, :2].min(axis=0)
        self.placement_fingerprint = sha256(repr(sorted(map(tuple, np.round(layout, 3)))).encode()).hexdigest()

    def span_groups(self, maximum, random):
        straight = [t for t in self.tracks if len(t.points) == 2 and .80 <= t.length <= 48
                    and t.net and not power_net(t.net)]
        if not straight:
            return []
        coords = np.asarray([t.points for t in straight])
        lengths = np.linalg.norm(coords[:, 1] - coords[:, 0], axis=1)
        tangent = (coords[:, 1] - coords[:, 0]) / lengths[:, None]
        centers = coords.mean(axis=1)
        foils = np.array([t.layer for t in straight])
        tree = STRtree([Point(c) for c in centers])
        by_kind = defaultdict(list)
        for i in random.permutation(len(straight)):
            base = straight[i]
            choices = tree.query(Point(centers[i]).buffer(3.8))
            choices = choices[(choices != i) & (foils[choices] == base.layer)]
            delta = centers[choices] - centers[i]
            heading = tangent[i]
            along = np.abs(delta @ heading)
            across = np.abs(delta @ np.array([-heading[1], heading[0]]))
            keep = (np.abs(tangent[choices] @ heading) > .994) & (
                across > .06) & (across < 2.2) & (along < .40 * np.minimum(lengths[i], lengths[choices]))
            neighbors = choices[keep][np.argsort(across[keep], kind="stable")]
            mate = pair_key(base.net)
            selected = next((straight[j] for j in neighbors if mate and straight[j].net != base.net
                             and pair_key(straight[j].net) == mate), None)
            if selected is not None:
                group = (base, selected)
                kind = "pair"
            else:
                local = {base.net: base}
                for j in neighbors:
                    local.setdefault(straight[j].net, straight[j])
                    if len(local) == 4:
                        break
                group = tuple(local.values())
                via_anchors = sum(any(min(math.dist(v, x) for x in t.points) < .002
                                      for v in self.vias[t.net]) for t in group)
                kind = "fanout" if len(group) >= 2 and via_anchors >= 2 else "bus" if len(group) >= 2 else "single"
            by_kind[kind].append(group)
        result, used = [], set()
        while len(result) < maximum and any(by_kind.values()):
            for kind in ("pair", "fanout", "bus", "single"):
                while by_kind[kind] and len(result) < maximum:
                    group = by_kind[kind].pop()
                    if not any(t.uid in used for t in group):
                        result.append((kind, group))
                        used.update(t.uid for t in group)
                        break
        return result


def power_net(name):
    slug = name.rsplit("/", 1)[-1].upper()
    return slug.startswith(("GND", "VCC", "VDD", "VSS", "VBAT", "VUSB", "PGND", "AGND", "POWER", "+",
                            "UNCONNECTED-(", "NO_CONNECT")) or slug in {"NC", "N.C.", "NOCONNECT"}


def pair_key(name):
    for suffix in ("_P", "_N", ".P", ".N", "_DP", "_DM", "+", "-"):
        if name.upper().endswith(suffix):
            return name[:-len(suffix)].casefold()
    return None


def copper_gap(layout, nets, bounds=None, search_mm=1.5):
    """Conductor-to-foreign-pad/land/trace distance. Filled zones are a separate check."""
    minimum = search_mm
    for t in layout.tracks:
        if t.net not in nets:
            continue
        center = LineString(t.points)
        if bounds is not None:
            center = center.intersection(box(*bounds))
            if center.is_empty:
                continue
        route = center.buffer(t.width/2, quad_segs=12)
        foreign = np.array([layout.copper[t.layer][i][2] for i in layout.trees[t.layer].query(route.buffer(minimum))
                            if layout.copper[t.layer][i][0] != t.net], dtype=object)
        minimum = min(minimum, float(distance(route, foreign).min(initial=search_mm)))
        if minimum == 0.:
            break
    return minimum


def arc_samples(pts):
    origin, mid, end = map(np.asarray, pts)
    one, two = mid-origin, end-origin
    divisor = 2 * (one[0]*two[1] - one[1]*two[0])
    if abs(divisor) < 1e-12:
        return np.array([origin, mid, end])
    a, b = one @ one, two @ two
    center = origin + np.array([two[1]*a-one[1]*b, one[0]*b-two[0]*a])/divisor
    orientation = [math.atan2(p[1]-center[1], p[0]-center[0]) for p in (origin, mid, end)]
    sweep = (orientation[2]-orientation[0]) % (2*math.pi)
    if (orientation[1]-orientation[0]) % (2*math.pi) > sweep:
        sweep -= 2*math.pi
    radius = float(np.linalg.norm(origin-center))
    step = 2 * math.acos(max(-1, 1-min(.003/radius, 1)))
    t = orientation[0] + np.linspace(0, sweep, max(4, math.ceil(abs(sweep)/step))+1)
    values = center + radius*np.column_stack((np.cos(t), np.sin(t)))
    values[0], values[-1] = origin, end
    return values


def placement(track, offset, mode, axis):
    start, end = track.points
    if np.dot(end-start, axis) < 0:
        start, end = end, start
    vector = end-start
    normal = np.array([-vector[1], vector[0]])/np.linalg.norm(vector)
    heading = vector/np.linalg.norm(vector)
    if mode == "reference":
        return [("line", np.asarray([start, end]))]
    anchors = [start + vector*t + normal*offset*d for t, d in
               ((0, 0), (.09, 0), (.37, 1), (.63, 1), (.91, 0), (1, 0))]
    if mode == "square":
        anchors[2] = anchors[1] + offset*normal
        anchors[3] = anchors[4] + offset*normal
    def line(a, b):
        return ("line", np.asarray([a, b]))
    a, b, c, d, e, f = anchors
    if mode == "tangent":
        try:
            return [line(a, b), *biarc(b, heading, c, heading, .045), line(c, d),
                    *biarc(d, heading, e, heading, .045), line(e, f)]
        except ValueError:
            pass
    return [line(p, q) for p, q in zip(anchors, anchors[1:])]


def pieces_array(pieces, foil):
    values = [arc_samples(pts) if kind == "arc" else np.asarray(pts) for kind, pts in pieces]
    points = np.concatenate([values[0], *(arr[1:] for arr in values[1:])])
    length = np.linalg.norm(np.diff(points, axis=0), axis=1)
    return np.column_stack((points[:-1], points[1:], np.full(len(length), foil), length)), points


def local_alternatives(layout, group, floor, random, include_reference, *,
                       short_escape=False, max_join_deg=None):
    axis = group[0].points[1]-group[0].points[0]
    foil = group[0].layer
    xy_group = np.concatenate([t.points for t in group])
    low, high = xy_group.min(axis=0)-2.5, xy_group.max(axis=0)+2.5
    ids = {t.uid for t in group}
    copper = [layout.copper[foil][i] for i in layout.trees[foil].query(box(*low, *high))
              if layout.copper[foil][i][1] not in ids]
    neighborhood = {t.net: np.array([geo for net, _, geo in copper if net != t.net], dtype=object) for t in group}
    retained, avoided = {}, {}
    if short_escape:
        for track in group:
            original = LineString(track.points)
            contacts = [(shape, track.width/2 - original.distance(shape))
                        for net, _, shape in copper if net == track.net]
            retained[track.uid] = [
                (shape, track.width/2 - min(.035, .8 * depth))
                for shape, depth in contacts if depth > .0002
            ]
            avoided[track.uid] = [
                (shape, track.width/2 + min(.002, -.8 * depth))
                for shape, depth in contacts if depth < -.0002
            ]
    spacing = max(.18, min(.80, floor + max(t.width for t in group)))
    variants = [("reference", 0, 0)] if include_reference else []
    minimum_shift = .18 if short_escape else .55
    max_shift = 2.15 if short_escape else 2.6
    for index in range(12-len(variants)):
        variants.append((("tangent", "diagonal", "tangent", "square")[index % 4],
                         spacing*random.uniform(minimum_shift, max_shift)*(-1 if (index // 2) % 2 else 1),
                         random.uniform(.12, .52)*spacing if index % 5 == 0 else 0))
    raw_length = sum(t.length for t in group)
    vias = [v for t in group for v in layout.vias[t.net]
            if any(math.dist(q, v) < .002 for q in t.points)]
    options = []
    for index, (mode, shift, scatter) in enumerate(variants):
        lane_offset = shift + random.normal(0, scatter, len(group))
        recipes = [placement(t, delta, mode, axis) for t, delta in zip(group, lane_offset)]
        lines = [pieces_array(recipe, foil) for recipe in recipes]
        centerlines = [LineString(points) for _, points in lines]
        shapes = [line.buffer(t.width/2, quad_segs=12) for t, line in zip(group, centerlines)]
        gaps = [float(distance(geo, neighborhood[t.net]).min(initial=1.5))
                for t, geo in zip(group, shapes)]
        lane_gaps = [shapes[a].distance(shapes[b]) for a, b in combinations(range(len(shapes)), 2)]
        lanes = [rows for rows, _ in lines]
        angles = joins(lanes)
        worst_join = max(angles, default=0.)
        preserved_topology = all(
            center.distance(shape) <= distance_limit
            for track, center in zip(group, centerlines)
            for shape, distance_limit in retained.get(track.uid, ())
        ) and all(
            center.distance(shape) >= distance_limit
            for track, center in zip(group, centerlines)
            for shape, distance_limit in avoided.get(track.uid, ())
        )
        inside = (min(gaps + lane_gaps) >= floor - .004
                  and (max_join_deg is None or worst_join <= max_join_deg)
                  and preserved_topology)
        preview_gaps = []
        for track, line in zip(group, centerlines):
            foreign = neighborhood[track.net]
            if len(foreign):
                samples = line_interpolate_point(line, np.linspace(.12, .88, 5), normalized=True)
                preview_gaps.extend(distance(samples[:, None], foreign[None, :]).min(axis=1) - track.width/2)
        f = perceptual_features(lanes, vias, angles, preview_gaps)
        # Local quality is measured at fixed endpoints. A shared displacement
        # should preserve relative spacing, and tangent joins should remain easy
        # to route and inspect. Planar length spread is a proxy, not flight time.
        bend_cost = np.mean(np.square(np.asarray(angles)/45)) if angles else 0.
        length = sum(p[:, 5].sum() for p in lanes)
        quality = float(.65 * bend_cost + .48 * np.std(lane_offset)/spacing + .26*(length-raw_length)/raw_length)
        deficit = max(0., floor - min(gaps+lane_gaps))
        score = (3 if inside else -3) - min(3, quality) - 3*deficit
        options.append(dict(id=f"{mode}-{index:02d}", style=mode, x=f.tolist(), grade=score,
                            passes_local_geometry=inside, min_local_gap_mm=min(gaps+lane_gaps),
                            preserved_topology=preserved_topology,
                            quality_cost=quality, native_reference=mode=="reference",
                            edits=[dict(track=t.uid, net=t.net, pieces=[[name, np.asarray(q).tolist()] for name, q in recipe])
                                   for t, recipe in zip(group, recipes)]))
    return options
