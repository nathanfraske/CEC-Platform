"""Measure differential loop area, separation, same-conductor folds and ground transitions."""

from collections import defaultdict
from hashlib import sha256
import math
from pathlib import Path
import re

import numpy as np
from scipy.optimize import linear_sum_assignment
from scipy.spatial import cKDTree
from shapely import STRtree, get_coordinates, line_interpolate_point, line_locate_point
from shapely.geometry import LineString, MultiLineString
from shapely.ops import linemerge, polygonize, unary_union


def samples(line, step):
    count = max(1, math.ceil(line.length / step))
    stations = (np.arange(count) + 0.5) * line.length / count
    points = line_interpolate_point(line, stations)
    eps = min(step * 0.09, line.length * 0.1)
    tangents = get_coordinates(
        line_interpolate_point(line, np.minimum(line.length, stations + eps))
    ) - get_coordinates(line_interpolate_point(line, np.maximum(0.0, stations - eps)))
    norms = np.linalg.norm(tangents, axis=1)
    tangents /= np.maximum(norms[:, None], 1.0e-12)
    return stations, points, get_coordinates(points), tangents, line.length / count


def joined(lines):
    if not lines:
        return []
    coords = [get_coordinates(line).copy() for line in lines]
    endpoints = np.array([point for arr in coords for point in (arr[0], arr[-1])])
    leaders = list(range(len(endpoints)))

    def root(i):
        while leaders[i] != i:
            leaders[i] = leaders[leaders[i]]
            i = leaders[i]
        return i

    for i, j in cKDTree(endpoints).query_pairs(0.002):
        leaders[root(i)] = root(j)
    clusters = defaultdict(list)
    for i in range(len(endpoints)):
        clusters[root(i)].append(i)
    for cluster in clusters.values():
        common = endpoints[cluster].mean(axis=0)
        for i in cluster:
            coords[i // 2][0 if i % 2 == 0 else -1] = common
    geom = linemerge(MultiLineString(coords))
    return [geom] if isinstance(geom, LineString) else list(geom.geoms)


def oriented(p, n):
    a, b = p.coords[0], p.coords[-1]
    c, d = n.coords[0], n.coords[-1]
    forward = math.dist(a, c) + math.dist(b, d)
    backward = math.dist(a, d) + math.dist(b, c)
    return (forward, n) if forward <= backward else (backward, LineString(n.coords[::-1]))


def projected_area(p, n):
    """Close corresponding physical endpoints. Polygonize intersections so reversals cannot silently cancel lobes."""
    _, n = oriented(p, n)
    pts = [*p.coords, *reversed(n.coords), p.coords[0]]
    ring = LineString(pts)
    origin = np.asarray(pts[0])
    v = np.asarray(pts) - origin
    signed = 0.5 * float(np.sum(v[:-1, 0] * v[1:, 1] - v[1:, 0] * v[:-1, 1]))
    unsigned = 0.0
    for cell in polygonize(unary_union(ring)):
        test = cell.representative_point()
        x, y = test.x, test.y
        winding = 0
        for (xa, ya), (xb, yb) in zip(pts, pts[1:]):
            if (ya <= y < yb) or (yb <= y < ya):
                cross = (xb - xa) * (y - ya) - (x - xa) * (yb - ya)
                if yb > ya and cross > 0:
                    winding += 1
                if yb < ya and cross < 0:
                    winding -= 1
        unsigned += cell.area * abs(winding)
    return signed, unsigned


def separation(p, n, step, limit):
    distances = []
    weights = []
    parallel = 0.0
    length = 0.0
    excess = 0.0
    peak = None
    for source, other in ((p, n), (n, p)):
        sta, points, xy, axis, dl = samples(source, step)
        target = line_locate_point(other, points)
        nearest = get_coordinates(line_interpolate_point(other, target))
        dr = nearest - xy
        ds = np.linalg.norm(dr, axis=1)
        ee = min(step * 0.09, other.length * 0.1)
        ot = get_coordinates(
            line_interpolate_point(other, np.minimum(other.length, target + ee))
        ) - get_coordinates(line_interpolate_point(other, np.maximum(0.0, target - ee)))
        ot /= np.maximum(np.linalg.norm(ot, axis=1)[:, None], 1.0e-12)
        aligned = (np.abs(np.sum(axis * ot, axis=1)) >= 0.94) & (
            np.abs(np.sum(axis * dr, axis=1)) <= 0.35 * ds + 0.001
        )
        distances.extend(ds)
        weights.extend([dl] * len(ds))
        length += source.length
        parallel += np.count_nonzero(aligned & (ds <= limit)) * dl
        excess += np.count_nonzero(ds > limit) * dl
        imax = np.argmax(ds)
        if peak is None or ds[imax] > peak[0]:
            peak = (float(ds[imax]), xy[imax].tolist(), nearest[imax].tolist())
    ds, ws = np.array(distances), np.array(weights)
    order = np.argsort(ds)
    cumulative = np.cumsum(ws[order])
    return dict(
        maximum_center_separation_mm=round(peak[0], 5),
        peak_endpoints_xy_mm=[peak[1], peak[2]],
        mean_center_separation_mm=round(float(np.average(ds, weights=ws)), 5),
        p95_center_separation_mm=round(
            float(ds[order[min(len(ds) - 1, np.searchsorted(cumulative, 0.95 * length))]]), 5
        ),
        conductor_length_over_limit_mm=round(excess, 5),
        conductor_length_within_limit_and_parallel_mm=round(parallel, 5),
        parallel_and_within_fraction=round(parallel / length, 5),
    )


def same_net_folds(line, width, step, gap_limit, along_limit):
    """Sample non-adjacent, locally side-by-side limbs. Each exposed station is counted at most once."""
    stations, points, xy, axis, dl = samples(line, step)
    if np.isscalar(width):
        widths = np.full(len(xy), float(width))
    else:
        widths = np.asarray(width(points), dtype=float)
    radius = float(np.max(widths)) + gap_limit + step * 0.55
    tree = cKDTree(xy)
    near = tree.query_pairs(radius, output_type="ndarray")
    if not len(near):
        return dict(
            exposed_conductor_mm=0.0, antiparallel_conductor_mm=0.0, minimum_detected_edge_gap_mm=None
        )
    i, j = near.T
    dr = xy[j] - xy[i]
    dist = np.linalg.norm(dr, axis=1)
    cos = np.sum(axis[i] * axis[j], axis=1)
    projection = np.sum(dr * axis[i], axis=1)
    separation = np.sqrt(np.maximum(0.0, dist**2 - projection**2))
    gaps = separation - (widths[i] + widths[j]) / 2
    valid = (
        (stations[j] - stations[i] >= np.maximum(along_limit, 2.5 * dist))
        & (np.abs(projection) <= np.minimum(step * 0.64 + 0.20 * dist, 0.45 * dist))
        & (np.abs(cos) >= 0.93)
        & (gaps < gap_limit)
    )

    def exposure(mask):
        return round(len(np.unique(np.r_[i[mask], j[mask]])) * dl, 5)

    return dict(
        exposed_conductor_mm=exposure(valid),
        antiparallel_conductor_mm=exposure(valid & (cos < 0)),
        minimum_detected_edge_gap_mm=round(float(np.min(gaps[valid])), 5) if np.any(valid) else None,
    )


def pair_cost(
    lines, width, gap, step=0.13, min_gap=0.30, pitch_factor=1.5, weights=(0.45, 1.25, 0.12, 0.70)
):
    """Area plus weighted off-pitch length, fold exposure, total length and peak separation."""
    if (
        len(lines) != 2
        or len(weights) != 4
        or min(width, gap, step, min_gap, pitch_factor) <= 0
        or min(weights) < 0
    ):
        raise ValueError(
            "Two planar legs, four nonnegative weights and positive geometric dimensions are required"
        )
    area = projected_area(*lines)[1]
    sep = separation(*lines, step, (width + gap) * pitch_factor)
    folds = sum(same_net_folds(line, width, step, min_gap, 0.60)["exposed_conductor_mm"] for line in lines)
    length = sum(line.length for line in lines)
    other = (sep["conductor_length_over_limit_mm"], folds, length, sep["maximum_center_separation_mm"])
    return dict(
        area_mm2=round(area, 5),
        off_pitch_mm=other[0],
        peak_mm=other[3],
        fold_exposed_mm=round(folds, 5),
        total_mm=round(length, 5),
        cost=round(area + sum(w * x for w, x in zip(weights, other)), 5),
    )


def coupled_return_cap(center, heading_deg, radius, stem, width, edge_gap, minimum_radius, minimum_return_gap):
    """Tangent paired traces turning 180 degrees. Coordinates and dimensional results are in mm."""
    if len(center) != 2 or not all(math.isfinite(x) for x in (*center, heading_deg, radius, stem, width, edge_gap, minimum_radius, minimum_return_gap)):
        raise ValueError("Finite two-dimensional coordinates and dimensions are required")
    if min(radius, stem, width, edge_gap, minimum_radius) <= 0 or minimum_return_gap < 0:
        raise ValueError("Positive cap dimensions and a nonnegative opposing-bundle clearance are required")
    pitch = width + edge_gap
    inner = radius - pitch / 2
    return_gap = 2 * inner - width
    if inner < minimum_radius or return_gap < minimum_return_gap:
        raise ValueError(f"Cap inner radius {inner:.6f} mm and opposing bundle edge gap {return_gap:.6f} mm fall outside the requested limits")
    theta = math.radians(heading_deg)
    forward = np.array([math.cos(theta), math.sin(theta)])
    left = np.array([-forward[1], forward[0]])
    origin = np.asarray(center, dtype=float)

    def path(r):
        start, end = origin - left * r, origin + left * r
        # The incoming and outgoing stems touch the arc tangentially. A positive turn
        # places the inner leg on the left of the incoming direction of propagation.
        return [
            {"kind": "L", "points": [(start - stem * forward).tolist(), start.tolist()]},
            {"kind": "A", "points": [start.tolist(), (origin + r * forward).tolist(), end.tolist()]},
            {"kind": "L", "points": [end.tolist(), (end - stem * forward).tolist()]},
        ]

    outer = radius + pitch / 2
    return {
        "center_pitch_mm": pitch,
        "edge_gap_mm": edge_gap,
        "opposing_bundle_edge_gap_mm": return_gap,
        "centerline": path(radius),
        "inner": {"radius_mm": inner, "length_mm": 2 * stem + math.pi * inner, "path": path(inner)},
        "outer": {"radius_mm": outer, "length_mm": 2 * stem + math.pi * outer, "path": path(outer)},
        "outer_minus_inner_mm": math.pi * pitch,
    }


def fold_profile(span, added):
    """One tangent four-arc tuning period, with optional straight limbs above the quarter-circle limit."""
    if span <= 0 or added <= 0:
        raise ValueError("Span and added physical length must be positive")
    if added > span * (math.pi / 2 - 1):
        return (added + span * (2 - math.pi / 2)) / 2, span / 4, math.pi / 2, True
    lo, hi = 0.0, math.pi / 2
    for _ in range(48):
        th = (lo + hi) / 2
        if th / math.sin(th) < 1 + added / span:
            lo = th
        else:
            hi = th
    th = (lo + hi) / 2
    r = span / (4 * math.sin(th))
    return 2 * r * (1 - math.cos(th)), r, th, False


def fold_window(span, added, periods):
    """Native-compatible 3-point arcs in local XY. All endpoint tangents point in the positive X direction."""
    if not isinstance(periods, int) or periods < 1:
        raise ValueError("Periods must be a positive integer")
    period = span / periods
    height, r, phi, deep = fold_profile(period, added / periods)
    pieces = []

    def item(kind, *pts):
        return dict(kind=kind, points=[[round(x, 9), round(y, 9)] for x, y in pts])

    for i in range(periods):
        left = i * period
        mid = left + period / 2
        right = left + period
        x = r * math.sin(phi / 2)
        y = r * (1 - math.cos(phi / 2))
        u = r * math.sin(phi)
        v = r * (1 - math.cos(phi))
        pieces.append(item("A", (left, 0.0), (left + x, y), (left + u, v)))
        if deep:
            pieces.append(item("L", (left + u, v), (left + u, height - v)))
        pieces.append(item("A", (left + u, height - v), (mid - x, height - y), (mid, height)))
        pieces.append(item("A", (mid, height), (mid + x, height - y), (right - u, height - v)))
        if deep:
            pieces.append(item("L", (right - u, height - v), (right - u, v)))
        pieces.append(item("A", (right - u, v), (right - x, y), (right, 0.0)))
    return dict(
        span_mm=span,
        added_mm=added,
        periods=periods,
        period_mm=period,
        amplitude_mm=height,
        radius_mm=r,
        nominal_centerline_mm=span + added,
        opposing_limb_pitch_mm=period / 2 if deep else None,
        primitives=pieces,
    )


def fold_choices(spans, added, width, min_edge_gap, max_amplitude, min_radius, max_periods=8):
    if min(added, width, min_edge_gap, max_amplitude, min_radius) <= 0 or max_periods < 1 or not spans:
        raise ValueError("Positive dimensions, at least one period and one permitted span are required")
    result = []
    for span in sorted(set(spans)):
        if span <= 0:
            raise ValueError("Fold spans must be positive")
        for periods in range(1, max_periods + 1):
            shape = fold_window(span, added, periods)
            if shape["radius_mm"] < min_radius or shape["amplitude_mm"] > max_amplitude:
                continue
            pitch = shape["opposing_limb_pitch_mm"]
            conservative_pitch = shape["period_mm"] / 2 if periods > 1 or pitch is not None else None
            if conservative_pitch is not None and conservative_pitch - width < min_edge_gap:
                continue
            shape["reserved_half_period_edge_gap_mm"] = (
                None if conservative_pitch is None else conservative_pitch - width
            )
            shape["envelope_area_mm2"] = (span + width) * (shape["amplitude_mm"] + width)
            shape["opposing_limb_edge_gap_mm"] = None if pitch is None else pitch - width
            result.append(shape)
    return sorted(result, key=lambda s: (s["envelope_area_mm2"], s["amplitude_mm"], s["periods"]))


def native_topology(board, selected_nets, k):
    """Check planar detours before contracting copper islands for the barrel graph."""
    from cec_route_shortcuts import shortcuts

    cc = board.GetConnectivity()
    keepers = {}

    def identity(obj):
        return obj.m_Uuid.AsString()

    for t in board.GetTracks():
        if t.GetNetname() in selected_nets:
            keepers[identity(t)] = t
    for f in board.GetFootprints():
        for pad in f.Pads():
            if pad.GetNetname() in selected_nets:
                keepers[identity(pad)] = pad

    def barrel(obj):
        return isinstance(obj, k.PCB_VIA) or (
            isinstance(obj, k.PAD) and obj.GetAttribute() == k.PAD_ATTRIB_PTH
        )

    owner = {uid: uid for uid, t in keepers.items() if not barrel(t)}
    foil = list(board.GetEnabledLayers().CuStack())
    planar_layers = {
        uid: (
            {l for l in foil if keepers[uid].IsOnLayer(l)}
            if isinstance(keepers[uid], k.PAD)
            else {keepers[uid].GetLayer()}
        )
        for uid in owner
    }

    def root(uid):
        while owner[uid] != uid:
            owner[uid] = owner[owner[uid]]
            uid = owner[uid]
        return uid

    contacts = defaultdict(set)
    for uid, t in keepers.items():
        for item in [*cc.GetConnectedTracks(t), *cc.GetConnectedPads(t)]:
            other = identity(item)
            if other not in keepers or other == uid or t.GetNetCode() != item.GetNetCode():
                continue
            if uid in owner and other in owner:
                if planar_layers[uid] & planar_layers[other]:
                    owner[root(uid)] = root(other)
            else:
                contacts[uid].add(other)
                contacts[other].add(uid)

    def group(uid):
        return ("plane", root(uid)) if uid in owner else ("barrel", uid)

    graphs = defaultdict(lambda: defaultdict(set))
    info = defaultdict(set)
    for uid, obj in keepers.items():
        net = obj.GetNetname()
        here = group(uid)
        graphs[net][here]
        if uid in owner:
            info[here].update(board.GetLayerName(l) for l in planar_layers[uid])
        for other in contacts[uid]:
            there = group(other)
            if here != there:
                graphs[net][here].add(there)
                graphs[net][there].add(here)

    def describe(node):
        typ, uid = node
        if typ == "plane":
            return dict(kind="planar copper", layers=sorted(info[node]), representative_uuid=uid)
        item = keepers[uid]
        return dict(kind="plated barrel", xy_mm=[v / 1e6 for v in item.GetPosition()], uuid=uid)

    result = {}
    overlaps = defaultdict(list)
    for contact in shortcuts(keepers.values()):
        overlaps[contact["net"]].append(contact)
    for net, graph in graphs.items():
        parents = {}
        forest = defaultdict(set)
        cycles = []
        for a in sorted(graph):
            if a in parents:
                continue
            parents[a] = None
            todo = [a]
            while todo:
                v = todo.pop()
                for w in sorted(graph[v]):
                    if w not in parents:
                        parents[w] = v
                        forest[v].add(w)
                        forest[w].add(v)
                        todo.append(w)
        for a in sorted(graph):
            for b in sorted(graph[a]):
                if b <= a or b in forest[a]:
                    continue
                ancestors = {}
                node = a
                path = []
                while node is not None:
                    ancestors[node] = len(path)
                    path.append(node)
                    node = parents[node]
                other = []
                node = b
                while node not in ancestors:
                    other.append(node)
                    node = parents[node]
                cycle = [*path[: ancestors[node] + 1], *reversed(other)]
                cycles.append([describe(x) for x in cycle])
        result[net] = dict(
            planar_shortcuts=overlaps[net],
            native_multilayer_cycle_count=len(cycles),
            cycles=cycles,
            branch_nodes=[describe(node) for node, nbs in graph.items() if len(nbs) > 2],
            one_island_barrels=[
                describe(node) for node, nbs in graph.items() if node[0] == "barrel" and len(nbs) <= 1
            ],
        )
    return result


def transition_returns(board, pairs, profile, k):
    """Nearest ground barrel spanning every reference involved in each actual signal-via transition."""
    profile_layers = profile["layers"]
    ground = profile["reference_net"]
    ids = sorted(board.GetEnabledLayers().CuStack(), key=lambda i: (i == k.B_Cu, i))
    z = {i: j for j, i in enumerate(ids)}
    cc = board.GetConnectivity()
    sites = []
    vias = []
    point = lambda item: tuple(x / 1e6 for x in item.GetPosition())
    for item in board.GetTracks():
        if not isinstance(item, k.PCB_VIA):
            continue
        if item.GetNetname() == ground:
            sites.append((point(item), z[item.TopLayer()], z[item.BottomLayer()], item.m_Uuid.AsString()))
        elif item.GetNetname() in pairs:
            vias.append(item)
    for f in board.GetFootprints():
        for p in f.Pads():
            if p.GetNetname() == ground and p.GetAttribute() == k.PAD_ATTRIB_PTH:
                sites.append((point(p), 0, len(z) - 1, f.GetReference() + "." + p.GetNumber()))
    idx = {}
    rows = []
    for t in vias:
        matched = [
            g
            for g in [*cc.GetConnectedTracks(t), *cc.GetConnectedPads(t)]
            if not isinstance(g, k.PCB_VIA) and g.GetNetCode() == t.GetNetCode()
        ]
        layers = sorted(
            {
                l
                for g in matched
                for l in (ids if isinstance(g, k.PAD) else [g.GetLayer()])
                if l in z and g.IsOnLayer(l)
            },
            key=z.get,
        )
        bounds = [
            ref
            for l in layers
            for ref in profile_layers.get(board.GetLayerName(l), {}).get("references", [])
        ]
        if not bounds:
            continue
        lo, hi = min(z[board.GetLayerID(l)] for l in bounds), max(z[board.GetLayerID(l)] for l in bounds)
        if (lo, hi) not in idx:
            valid = [s for s in sites if s[1] <= lo <= hi <= s[2]]
            idx[lo, hi] = (valid, cKDTree([s[0] for s in valid]) if valid else None)
        sites_for_pair, tree = idx[lo, hi]
        near = None
        if tree:
            d, i = tree.query(point(t))
            s = sites_for_pair[i]
            near = dict(distance_mm=round(float(d), 5), position_mm=s[0], identifier=s[3])
        rows.append(
            dict(
                net=t.GetNetname(),
                via_uuid=t.m_Uuid.AsString(),
                position_mm=point(t),
                copper_layers=[board.GetLayerName(l) for l in layers],
                reference_layers=sorted(set(bounds)),
                nearest_spanning_ground_barrel=near,
            )
        )
    return sorted(rows, key=lambda r: (r["net"], r["position_mm"]))


def evaluate(
    board_path,
    config,
    sections,
    step=0.08,
    pitch_factor=1.5,
    fold_gap=0.30,
    fold_along=0.60,
    net_pattern=".*",
):
    import pcbnew as pcb
    from cec_hf_channel import trace_rows

    if min(step, pitch_factor, fold_gap, fold_along) <= 0:
        raise ValueError("Physical distances and pitch factor must be positive")
    b = pcb.LoadBoard(str(board_path))
    b.BuildConnectivity()
    profile_layers = config["layers"]
    pitch = {
        (r["section"], r["target_ohm"]): r["width_mm"] + r["edge_gap_mm"]
        for r in sections["rows"]
        if r["edge_gap_mm"] is not None
    }
    matched = re.compile(net_pattern)
    traces = defaultdict(list)
    all_pairs = set()
    for r in trace_rows(b, config, pcb):
        if r["mate"] is None or not matched.search(r["net"]):
            continue
        all_pairs.update((r["net"], r["mate"]))
        pl = tuple(sorted((r["net"], r["mate"])))
        traces[pl, r["layer"], r["target_ohm"] if "target_ohm" in r else r["target"], r["net"]].append(r)
    rows = []
    for pair, layer, goal in sorted({(p, l, g) for p, l, g, _ in traces}):
        sec = profile_layers.get(layer, {}).get("section")
        if (sec, goal) not in pitch:
            continue
        limit = pitch[sec, goal] * pitch_factor
        legs = [traces[pair, layer, goal, n] for n in pair]
        chains = [joined([r["line"] for r in leg]) for leg in legs]
        items = []
        unmatched = []
        if all(chains):
            costs = [[oriented(a, b)[0] for b in chains[1]] for a in chains[0]]
            ia, ib = linear_sum_assignment(costs)
            for left, right in zip(ia, ib):
                a, bn = chains[0][left], chains[1][right]
                signed, area = projected_area(a, bn)
                ends_value, other = oriented(a, bn)
                endpoint_separations = [math.dist(a.coords[i], other.coords[i]) for i in (0, -1)]
                folds = []
                for chain, leg in zip((a, bn), legs):
                    index = STRtree([r["line"] for r in leg])
                    widths = np.array([r["width"] for r in leg])
                    folds.append(
                        same_net_folds(
                            chain, lambda pts: widths[index.nearest(pts)], step, fold_gap, fold_along
                        )
                    )
                items.append(
                    dict(
                        conductor_lengths_mm=[round(a.length, 5), round(bn.length, 5)],
                        projected_signed_area_mm2=round(signed, 5),
                        projected_unsigned_area_mm2=round(area, 5),
                        endpoint_center_separations_mm=[round(x, 5) for x in endpoint_separations],
                        folds=dict(zip(pair, folds)),
                        **separation(a, bn, step, limit),
                    )
                )
            unmatched = [len(chains[0]) - len(ia), len(chains[1]) - len(ib)]
        else:
            unmatched = list(map(len, chains))
        rows.append(
            dict(
                nets=pair,
                layer=layer,
                nominal_center_pitch_mm=round(pitch[sec, goal], 5),
                separation_limit_mm=round(limit, 5),
                matched_chains=items,
                unmatched_chains=unmatched,
            )
        )
    return dict(
        board_sha256=sha256(Path(board_path).read_bytes()).hexdigest(),
        station_mm=step,
        pitch_factor=pitch_factor,
        fold_gap_mm=fold_gap,
        fold_minimum_along_distance_mm=fold_along,
        layer_pairs=rows,
        transitions=transition_returns(b, all_pairs, config, pcb),
        topology=native_topology(b, all_pairs, pcb),
    )
