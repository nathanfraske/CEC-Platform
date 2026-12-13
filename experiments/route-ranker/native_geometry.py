"""Read-only geometry previews from native KiCad board files."""

from collections import defaultdict
import math
import numpy as np
import pcbnew as k
from scipy.spatial import cKDTree

from cec_hf_channel import native_line
from cec_swig_guard import pin
from geometry import perceptual_features

pin()


def xy(p):
    return p.x / 1e6, p.y / 1e6


def samples(rows, spacing):
    counts = np.maximum(1, np.ceil(rows[:, 5] / spacing)).astype(int)
    index = np.repeat(np.arange(len(rows)), counts)
    station = (np.arange(len(index)) - np.repeat(np.cumsum(counts) - counts, counts) + .5) / counts[index]
    return rows[index, :2] + (rows[index, 2:4] - rows[index, :2]) * station[:, None], index


def joins(lanes):
    tangents = defaultdict(list)
    for lane, rows in enumerate(lanes):
        for a, b, c, d, foil, length in rows:
            if length < 1e-7:
                continue
            vector = np.array((c-a, d-b)) / max(math.hypot(c-a, d-b), 1e-8)
            tangents[lane, foil, round(a, 6), round(b, 6)].append(vector)
            tangents[lane, foil, round(c, 6), round(d, 6)].append(-vector)
    return [math.degrees(math.acos(np.clip(-np.dot(a, b), -1, 1)))
            for values in tangents.values() if len(values) == 2
            for a, b in [values]]


def clip_tracks(rows, bounds):
    """Clip straight chords to an axis-aligned window, preserving row indices."""
    p = rows[:, :2]
    dr = rows[:, 2:4] - p
    low, high = np.asarray(bounds[:2]), np.asarray(bounds[2:])
    moving = np.abs(dr) > 1e-12
    safe = np.where(moving, dr, 1.)
    a, b = (low-p)/safe, (high-p)/safe
    start = np.maximum(0., np.where(moving, np.minimum(a,b), -np.inf).max(axis=1))
    stop = np.minimum(1., np.where(moving, np.maximum(a,b), np.inf).min(axis=1))
    good = (stop - start > 1e-9) & np.all(moving | ((p >= low) & (p <= high)), axis=1)
    xy_start = p[good] + dr[good]*start[good, None]
    xy_stop = p[good] + dr[good]*stop[good, None]
    clipped = np.column_stack((xy_start, xy_stop, rows[good, 4], np.linalg.norm(xy_stop-xy_start, axis=1)))
    return clipped, good


class Native:
    def __init__(self, board_path, nets, reference_map=None):
        self.board = k.LoadBoard(str(board_path))
        self.nets = nets
        self.board_path = board_path
        self.layer_names = [self.board.GetLayerName(ly) for ly in self.board.GetEnabledLayers().CuStack()]
        self.layers = {ly: i for i, ly in enumerate(self.board.GetEnabledLayers().CuStack())}
        lanes, widths = defaultdict(list), defaultdict(list)
        vias, foreign = [], defaultdict(list)
        for item in self.board.GetTracks():
            net = item.GetNetname()
            if isinstance(item, k.PCB_VIA):
                center = xy(item.GetPosition())
                drill = item.GetDrill()/1e6
                if net in nets:
                    vias.append(dict(net=net, center=center, drill=drill,
                                     land=item.GetWidth(k.F_Cu)/1e6, uuid=item.m_Uuid.AsString()))
                else:
                    # Bores span both connected and unflashed foils. This is a
                    # preview, so use the bore there and the land on the outer foils.
                    for foil in range(len(self.layers)):
                        active_radius = item.GetWidth(k.F_Cu)/2e6 if foil in (0, len(self.layers)-1) else drill/2
                        foreign[foil].append(np.array([(*center, active_radius)]))
                continue
            if item.GetLayer() not in self.layers or item.GetLength() <= 0:
                continue
            foil = self.layers[item.GetLayer()]
            points = np.asarray(native_line(item, k, chord_mm=.004).coords)
            length = np.linalg.norm(np.diff(points, axis=0), axis=1)
            width = item.GetWidth()/1e6
            rows = np.column_stack((points[:-1], points[1:], np.full(len(length), foil), length))
            if net in nets:
                lanes[net].append(rows)
                widths[net].append(np.full(len(rows), width/2))
            else:
                stations, _ = samples(rows, .42)
                foreign[foil].append(np.column_stack((stations, np.full(len(stations), width/2))))
        self.active = [name for name in nets if lanes[name]]
        self.lanes = [np.concatenate(lanes[name]) for name in self.active]
        self.widths = [np.concatenate(widths[name]) for name in self.active]
        self.vias = vias
        self.anchors = []
        self.ports = defaultdict(list)
        for pad in self.board.GetPads():
            name = pad.GetNetname()
            center = xy(pad.GetPosition())
            if name in nets:
                self.anchors.append(center)
                self.ports[name].append((pad.GetParentFootprint().GetReference(), pad.GetNumber(), center))
                continue
            size = pad.GetSize()
            radius = min(size.x, size.y)/2e6
            for ly, foil in self.layers.items():
                if pad.IsOnLayer(ly):
                    foreign[foil].append(np.array([(*center, radius)]))
        self.trees = {}
        for foil, vals in foreign.items():
            points = np.concatenate(vals)
            self.trees[foil] = (cKDTree(points[:, :2]), points[:, 2])
        zones = defaultdict(list)
        self.refmap = {}
        for plane in self.board.Zones():
            if plane.GetIsRuleArea() or not plane.IsFilled():
                continue
            for ly in self.layers:
                if plane.IsOnLayer(ly):
                    zones[self.board.GetLayerName(ly), plane.GetNetname()].append((ly, plane))
        for index, name in enumerate(self.layer_names):
            if reference_map is not None:
                declared = reference_map.get(name, [])
            else:
                adjacent = self.layer_names[max(0,index-1):index] + self.layer_names[index+1:index+2]
                declared = [{"layer": layer, "net": "GND"} for layer in adjacent if (layer, "GND") in zones]
            selected = [zones[r["layer"], r["net"]] for r in declared if zones[r["layer"], r["net"]]]
            if selected:
                self.refmap[index] = selected

    def window(self, bounds):
        if bounds is None:
            return self.lanes, self.widths, self.active, [v["center"] for v in self.vias]
        lanes, widths, active = [], [], []
        for net, rows, sizes in zip(self.active, self.lanes, self.widths):
            region, kept = clip_tracks(rows, bounds)
            if len(region):
                lanes.append(region)
                widths.append(sizes[kept])
                active.append(net)
        vias = [v["center"] for v in self.vias if all(bounds[i] <= v["center"][i] <= bounds[i+2] for i in range(2))]
        return lanes, widths, active, vias

    def preview(self, lanes=None, vias=None, widths=None):
        lanes = self.lanes if lanes is None else lanes
        vias = [v["center"] for v in self.vias] if vias is None else vias
        widths = self.widths if widths is None else widths
        if not lanes:
            raise ValueError(f"No routed members of {self.nets} in {self.board_path}")
        near, missed = [], []
        for rows, sizes in zip(lanes, widths):
            points, which = samples(rows, .45)
            foils = rows[which, 4].astype(int)
            for foil in np.unique(foils):
                check = foils == foil
                local = points[check]
                if foil in self.trees:
                    tree, radius = self.trees[foil]
                    d, ids = tree.query(local, k=min(6, len(radius)))
                    gap = (d - radius[ids]).min(axis=1) if d.ndim == 2 else d - radius[ids]
                    near.extend(gap - sizes[which[check]])
                if foil in self.refmap:
                    # Sample the stored fill through PCBNew, including no-build islands.
                    for p in local[::max(1, len(local)//40)]:
                        vector = k.VECTOR2I(round(p[0]*1e6), round(p[1]*1e6))
                        missed.append(not all(any(z.HitTestFilledArea(layer, vector) for layer, z in bank)
                                              for bank in self.refmap[foil]))
        angles = joins(lanes)
        return perceptual_features(lanes, vias, angles, near, missed), np.asarray(near), np.asarray(missed), angles
