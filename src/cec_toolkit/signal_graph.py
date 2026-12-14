"""Unique, native track paths for intent. Never route through a logical net or a device."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise
import math
import time


class Unmeasured(ValueError):
    """Geometry cannot support a unique numerical path."""


def _overlap(pad, via, lid, work):
    """A strictly positive lower bound on land/annulus contact, excluding the bore."""
    from cec_kelvin_copper_cut import _shape, _hole

    if not via.IsOnLayer(lid) or not via.FlashLayer(lid):
        return 0
    disk = _shape(via, lid, False, work)
    hole = _hole(via, True, work)
    if not disk.contains(hole):
        return 0
    land = _shape(pad, lid, False, work)
    if land.geom_type != "Polygon":
        return 0
    return land.intersection(disk.difference(hole)).area / 1e12


def via_only_routes(board, k, candidates):
    """Verify single through-via routes without extrapolating from a via count."""
    if not candidates:
        return {}
    from cec_kelvin_copper_cut import _Work, _simple_drill, Unknown
    from .design_native import uid
    from shapely.errors import GEOSException

    layers = list(board.GetEnabledLayers().CuStack())
    zoned = {z.GetNetname() for z in board.Zones() if not z.GetIsRuleArea()}
    pads = defaultdict(list)
    for p in board.GetPads():
        if p.GetNetname() in candidates:
            pads[p.GetNetname()].append(p)
    routes = {}
    for net, via in candidates.items():
        if not net or net in zoned or len(pads[net]) != 2:
            continue
        try:
            work = _Work(time.monotonic() + 2)
            if not _simple_drill(via, layers):
                continue
            contacts = {}
            copper = k.CONNECTIVITY_DATA()
            if not copper.Add(via):
                continue
            for p in pads[net]:
                faces = [lid for lid in layers if p.IsOnLayer(lid) and p.FlashLayer(lid)]
                if (
                    len(faces) != 1
                    or p.HasHole()
                    or p.GetAttribute() != k.PAD_ATTRIB_SMD
                    or not copper.Add(p)
                ):
                    break
                lid = faces[0]
                area = _overlap(p, via, lid, work)
                if area <= 1e-9:
                    break
                contacts[board.GetLayerName(lid)] = dict(pad_uuid=uid(p), overlap_mm2=area)
            if len(contacts) != 2:
                continue
            reached = {uid(p) for p in copper.GetConnectedItems(via) if p.GetClass() == "PAD"}
            if reached != {uid(p) for p in pads[net]}:
                continue
            routes[net] = dict(
                via_uuid=uid(via),
                contacts=contacts,
                layers=sorted(contacts),
                method="native_continuity_and_flashed_annuli",
            )
        except (Unknown, GEOSException):
            continue
    return routes


def foil_depths(board, k):
    """Native copper midplanes only. Unknown separation stays unknown."""
    from cec_hf_channel import board_stack

    path = board.GetFileName()
    if not path:
        return {}
    order = list(board.GetEnabledLayers().CuStack())
    rows = [r for r in board_stack(path) if r["type"] in ("copper", "prepreg", "core")]
    z, depths = 0.0, {}
    dielectric = False
    for row in rows:
        parts = [part.get("thickness", 0) for part in row["sublayers"]]
        if not parts or any(not math.isfinite(t) or t <= 0 for t in parts):
            return {}
        thickness = math.fsum(parts)
        if row["type"] == "copper":
            if depths and not dielectric:
                return {}
            dielectric = False
            if len(depths) == len(order):
                return {}
            lid = order[len(depths)]
            if row["layer"] not in (k.LayerName(lid), board.GetLayerName(lid)):
                return {}
            depths[lid] = z + thickness / 2
        else:
            dielectric = True
        z += thickness
    return depths if len(depths) == len(order) else {}


@dataclass(frozen=True)
class Piece:
    uid: str | None
    foil: str
    mm: float
    start: tuple
    end: tuple


def _xy(point):
    return point.x, point.y


class SignalGraph:
    """Use the native graph as an independent check on a centerline tree."""

    def __init__(self, board, k, tracks, pads, depths):
        from cec_bus_routing import planar_intervals

        self.graph = defaultdict(list)
        self.edges = []
        self.vias = {}
        self.native = {t.m_Uuid.AsString(): t for t in tracks}
        if len(self.native) != len(tracks):
            raise Unmeasured("duplicate_route_identity")
        self.junctions = {}
        self.k = k
        self.layers = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
        straight, cuts = defaultdict(list), defaultdict(list)
        for pad in pads:
            for lid in self.layers:
                if pad.IsOnLayer(lid) and pad.FlashLayer(lid):
                    cuts[lid].append(pad.GetPosition())
        for t in tracks:
            if isinstance(t, k.PCB_VIA):
                if not depths:
                    raise Unmeasured("missing_native_copper_depths")
                pos = t.GetPosition()
                layers = [lid for lid in self.layers if t.IsOnLayer(lid) and t.FlashLayer(lid)]
                if len(layers) < 2:
                    raise Unmeasured("unresolved_via_faces")
                for lid in layers:
                    cuts[lid].append(pos)
                    self.vias[(lid, *_xy(pos))] = t
                for a, b in pairwise(layers):
                    self.add(t, (a, *_xy(pos)), (b, *_xy(pos)), depths[b] - depths[a])
            elif isinstance(t, k.PCB_ARC):
                lid = t.GetLayer()
                cuts[lid].extend([t.GetStart(), t.GetEnd()])
                self.add(t, (lid, *_xy(t.GetStart())), (lid, *_xy(t.GetEnd())), t.GetLength() / 1e6)
            elif t.GetClass() == "PCB_TRACK":
                if _xy(t.GetStart()) == _xy(t.GetEnd()):
                    raise Unmeasured("degenerate_span")
                straight[t.GetLayer()].append(t)
            else:
                raise Unmeasured("unsupported_routed_item")
        for lid, tracks in straight.items():
            for track, start, end, mm in planar_intervals(tracks, cuts[lid]):
                self.add(track, (lid, *start), (lid, *end), mm)
        if not self.edges:
            raise Unmeasured("no_routed_spans")
        # Parallel arcs, chords and redundant via paths cannot be resolved
        # by selecting the shortest alternative. Refuse disconnected debris too.
        self._join_caps()
        seen = set()
        todo = [self.edges[0].start]
        while todo:
            key = todo.pop()
            if key not in seen:
                seen.add(key)
                todo.extend(other for other, _ in self.graph[key])
        if len(seen) != len(self.graph):
            raise Unmeasured("disconnected_centerlines")
        if len(self.edges) != len(seen) - 1:
            raise Unmeasured("ambiguous_centerline_cycle")

    def add(self, track, start, end, mm):
        if start == end or mm <= 0 or not math.isfinite(mm):
            raise Unmeasured("degenerate_span")
        i = len(self.edges)
        layer = self.layers[start[0]] if start[0] == end[0] else "barrel"
        uid = track.m_Uuid.AsString() if track is not None else None
        self.edges.append(Piece(uid, layer, mm, start, end))
        self.graph[start].append((end, i))
        self.graph[end].append((start, i))

    def _join_caps(self):
        """A near miss of centerlines needs actual overlapping copper on one foil."""
        from shapely import LineString, Point, STRtree
        from shapely.errors import GEOSException
        from cec_kelvin_copper_cut import ERROR_NM, Unknown, _Work, _shape

        # Search only within one polygonization error. Distance is a candidate
        # filter. Require BOTH conservative end caps to contain the entire
        # interval, plus an independent native connection with no other objects.
        tips = sorted(p for p, adj in self.graph.items() if len(adj) == 1 and p not in self.vias)
        if len(tips) < 2:
            return
        points = [Point(p[1:]) for p in tips]
        candidates = defaultdict(list)
        for i, j in zip(*STRtree(points).query(points, predicate="dwithin", distance=ERROR_NM)):
            if i != j and tips[i][0] == tips[j][0]:
                candidates[i].append(j)
        work = _Work(time.monotonic() + 2)
        for i, hits in candidates.items():
            if len(hits) != 1 or hits[0] < i or len(candidates[hits[0]]) != 1:
                continue
            a, b = tips[i], tips[hits[0]]
            pieces = [self.edges[self.graph[point][0][1]] for point in (a, b)]
            if pieces[0].uid == pieces[1].uid:
                continue
            left, right = (self.native[p.uid] for p in pieces)
            if left.GetNetCode() != right.GetNetCode():
                continue
            conn = self.k.CONNECTIVITY_DATA()
            if (
                not conn.Add(left)
                or not conn.Add(right)
                or not any(
                    obj.m_Uuid.AsString() == pieces[1].uid for obj in conn.GetConnectedItems(left)
                )
            ):
                continue
            line = LineString([a[1:], b[1:]])
            try:
                common = _shape(left, a[0], False, work).intersection(
                    _shape(right, a[0], False, work)
                )
                if not common.contains(line) or common.area <= 0:
                    continue
            except (Unknown, GEOSException) as exc:
                raise Unmeasured("unverified_endpoint_overlap") from exc
            self.junctions[len(self.edges)] = dict(
                layer=self.layers[a[0]],
                track_uuids=[p.uid for p in pieces],
                endpoints_nm=[list(a[1:]), list(b[1:])],
                offset_nm=line.length,
                common_copper_mm2=common.area / 1e12,
            )
            # Native centerlines already have their full lengths. The residual
            # lies in BOTH end caps and is reported separately from trace.
            self.add(None, a, b, line.length / 1e6)

    def _land_escape(self, pad, tip, points):
        """Recognize one unbranched straight escape from a pad into its overlapping via."""
        from shapely import LineString
        from shapely.errors import GEOSException
        from cec_kelvin_copper_cut import Unknown, _Work, _shape

        barrels = points & self.vias.keys()
        if len(barrels) != 1 or tip in barrels:
            return None
        barrel = next(iter(barrels))
        steps = self.walk(tip, barrel)
        chain = [self.edges[i] for i in steps]
        stations = {p for edge in chain for p in (edge.start, edge.end)}
        if not points <= stations or any(
            p[0] != tip[0] or len(self.graph[p]) > 2 for p in stations
        ):
            return None
        if any(e.uid is None or self.native[e.uid].GetClass() != "PCB_TRACK" for e in chain):
            return None
        # Annular overlap was proved independently after subtracting the bore.
        # The axis convention accounts for the routed length into the drill.
        via = self.vias[barrel]
        work = _Work(time.monotonic() + 2)
        try:
            envelope = _shape(pad, tip[0], False, work).union(_shape(via, tip[0], False, work))
            if not all(envelope.covers(LineString([e.start[1:], e.end[1:]])) for e in chain):
                return None
        except (Unknown, GEOSException) as exc:
            raise Unmeasured("unverified_land_escape") from exc
        return dict(
            via_uuid=via.m_Uuid.AsString(), track_uuids=list(dict.fromkeys(e.uid for e in chain))
        )

    def contact(self, pad):
        from shapely import Point
        from cec_assembly_envelope import polygon_from_native
        from cec_kelvin_copper_cut import _Work, Unknown
        from shapely.errors import GEOSException

        k = self.k
        if pad.HasHole():
            raise Unmeasured("terminal_barrel_requires_separate_model")
        lands = [lid for lid in self.layers if pad.IsOnLayer(lid) and pad.FlashLayer(lid)]
        if len(lands) != 1:
            raise Unmeasured("ambiguous_contact_foil")
        lid = lands[0]
        poly = k.SHAPE_POLY_SET()
        pad.TransformShapeToPolygon(poly, lid, 0, 1000, k.ERROR_INSIDE)
        land = polygon_from_native(poly)
        if land.is_empty or not land.is_valid or land.geom_type != "Polygon":
            raise Unmeasured("invalid_terminal_geometry")
        x, y = _xy(pad.GetPosition())
        candidates = []
        for node in self.graph:
            layer, u, v = node
            if layer != lid:
                continue
            via = self.vias.get(node)
            if via is not None:
                try:
                    if _overlap(pad, via, lid, _Work(time.monotonic() + 2)) <= 1e-9:
                        continue
                except (Unknown, GEOSException) as exc:
                    raise Unmeasured("unresolved_annulus_geometry") from exc
                method = "flashed_annulus_overlap"
            elif land.covers(Point(u / 1e6, v / 1e6)):
                method = "track_station_in_land"
            else:
                continue
            candidates.append(
                (
                    node,
                    dict(
                        layer=self.layers[lid],
                        xy_mm=[u / 1e6, v / 1e6],
                        pad_center_offset_mm=math.hypot(u - x, v - y) / 1e6,
                        method=method,
                    ),
                )
            )
        # Several consecutive vertices can sit on the same land. Follow a
        # single unbranched run to its actual tip, never choose by distance.
        if len(candidates) > 1:
            points = {point for point, _ in candidates}
            tips = [entry for entry in candidates if len(self.graph[entry[0]]) == 1]
            if len(tips) == 1 and all(len(self.graph[p]) <= 2 for p in points):
                inside = sum(neighbor in points for p in points for neighbor, _ in self.graph[p])
                if inside == 2 * (len(points) - 1):
                    return tips[0]
                tip, evidence = tips[0]
                escape = self._land_escape(pad, tip, points)
                if escape:
                    return tip, dict(evidence, method="unbranched_land_escape", **escape)
        if len(candidates) != 1:
            raise Unmeasured("ambiguous_pad_access" if candidates else "no_verified_pad_access")
        return candidates[0]

    def walk(self, source, sink):
        if source == sink:
            raise Unmeasured("coincident_contact_stations")
        prev = {source: None}
        todo = [source]
        while todo and sink not in prev:
            node = todo.pop()
            for other, i in self.graph[node]:
                if other not in prev:
                    prev[other] = (node, i)
                    todo.append(other)
        result = []
        while sink != source:
            sink, i = prev[sink]
            result.append(i)
        return result[::-1]

    def lengths(self, indices):
        lengths = defaultdict(float)
        vias = set()
        for i in indices:
            edge = self.edges[i]
            if i in self.junctions:
                continue
            if edge.start[0] != edge.end[0]:
                vias.add(edge.uid)
            else:
                lengths[edge.foil] += edge.mm
        trace = math.fsum(lengths.values())
        barrel = math.fsum(
            self.edges[i].mm for i in indices if self.edges[i].start[0] != self.edges[i].end[0]
        )
        return dict(
            trace_mm=trace,
            by_layer_mm=dict(sorted(lengths.items())),
            cap_contacts=[self.junctions[i] for i in indices if i in self.junctions],
            traversed_barrel_mm=barrel,
            path_mm=trace + barrel,
            via_uuids=sorted(vias),
            vias=len(vias),
        )

    def branches(self, active, contacts):
        """Group remaining trace sections by attachment. Do not turn unused barrel tails into trace."""
        remaining = set(range(len(self.edges))) - set(active)
        main = {pt for i in active for pt in (self.edges[i].start, self.edges[i].end)}
        results = []
        while remaining:
            todo = [min(remaining)]
            group, vertices = set(), set()
            while todo:
                i = todo.pop()
                if i not in remaining:
                    continue
                remaining.remove(i)
                group.add(i)
                for pt in (self.edges[i].start, self.edges[i].end):
                    vertices.add(pt)
                    if pt not in main:
                        todo.extend(j for _, j in self.graph[pt] if j in remaining)
            hits = sorted(name for name, point in contacts.items() if point in vertices - main)
            planar = [
                self.edges[i]
                for i in sorted(group)
                if i not in self.junctions and self.edges[i].start[0] == self.edges[i].end[0]
            ]
            results.append(
                dict(
                    pads=hits,
                    cap_contacts=[self.junctions[i] for i in sorted(group) if i in self.junctions],
                    trace_mm=math.fsum(e.mm for e in planar),
                    track_uuids=sorted({e.uid for e in planar}),
                    via_uuids=sorted(
                        {
                            self.edges[i].uid
                            for i in group
                            if self.edges[i].start[0] != self.edges[i].end[0]
                        }
                    ),
                    off_path_barrel_mm=math.fsum(
                        self.edges[i].mm
                        for i in group
                        if self.edges[i].start[0] != self.edges[i].end[0]
                    ),
                    attaches_at=[
                        dict(foil=self.layers[lid], xy_mm=[x / 1e6, y / 1e6])
                        for lid, x, y in sorted(vertices & main)
                    ],
                )
            )
        return results
