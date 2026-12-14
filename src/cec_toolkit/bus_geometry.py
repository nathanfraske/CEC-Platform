"""Native station, process and reference checks for source-synchronous paths."""

from collections import defaultdict
from itertools import groupby
import math

import numpy as np
import shapely as sh

from .bus_budget import scalar


def xy(p):
    return (p.x / 1e6, p.y / 1e6)


def axis(track):
    if track.GetClass() != "PCB_ARC":
        return sh.LineString([xy(track.GetStart()), xy(track.GetEnd())])
    from cec_arc_copper import _circle

    x, y, r, a, sweep = _circle(track)
    # Through-three-points arc, chord sag <= 50 nm. Keep uncertainty on both edges.
    n = max(2, math.ceil(abs(sweep) / min(0.15, math.sqrt(8 * 50 / r))))
    if n > 20000:
        raise ValueError("arc_sampling_budget")
    t = np.linspace(a, a + sweep, n + 1)
    return sh.LineString(np.c_[x + r * np.cos(t), y + r * np.sin(t)] / 1e6)


def unmatched(native, net, ids, extra):
    """Prove that a skipped stroke adds no copper beyond existing landings."""
    import pcbnew as k
    from .return_mesh import _shape

    lands = [pad for group in native.pads.values() for pad in group if pad.GetNetname() == net]
    lands.extend(
        native.tracks[u] for u in sorted(set(ids)) if isinstance(native.tracks[u], k.PCB_VIA)
    )
    covered, unresolved = [], []
    for uid in extra:
        item = native.tracks[uid]
        if not isinstance(item, k.PCB_VIA):
            lid = item.GetLayer()
            try:
                # Circumscribe the swept centerline, including chord sag and
                # rounding. Only guaranteed flashed land may cover this envelope.
                sag = 0.000051 if item.GetClass() == "PCB_ARC" else 0.000001
                radius = (item.GetWidth() / 2e6 + sag) / math.cos(math.pi / 128)
                swept = axis(item).buffer(radius, quad_segs=32)
                metal = {
                    land.m_Uuid.AsString(): _shape(land, lid, k)
                    for land in lands
                    if land.IsOnLayer(lid) and land.FlashLayer(lid)
                }
                hit = {key: shape for key, shape in metal.items() if shape.intersects(swept)}
                if hit and sh.union_all(list(hit.values())).covers(swept):
                    covered.append(
                        dict(uuid=uid, land_uuids=sorted(hit), layer=item.GetLayerName())
                    )
                    continue
            except (ValueError, sh.errors.GEOSException):
                pass
        unresolved.append(uid)
    return covered, unresolved


def full_walk(native, net, leg, inventory):
    """A second measurement convention, only for a single unbranched physical walk.

    A pad contact can enter the route before the end of the drawn centerline.
    Test whether every primitive can be traversed exactly once between proven
    terminals. Never choose a short route between multiple reachable tips.
    """
    import time
    import pcbnew as k
    from cec_kelvin_copper_cut import _Work, Unknown
    from .return_mesh import _shape
    from .signal_graph import SignalGraph, _overlap

    pads = [native.endpoint(net, dict(net=net, **leg), s)[0] for s in ("source", "sink")]
    depths = {native.board.GetLayerID(name): z for name, z in native.depths.items()}
    graph = SignalGraph(
        native.board, k, [native.tracks[u] for u in sorted(inventory)], pads, depths
    )
    # Collapse unused vertical portions only for endpoint-degree counting.
    # The actual walk below retains every traversed foil and barrel interval.
    degree = defaultdict(list)
    planar = set()
    for i, e in enumerate(graph.edges):
        if e.foil == "barrel":
            continue
        planar.add(i)
        for node in (e.start, e.end):
            via = graph.vias.get(node)
            key = via.m_Uuid.AsString() if via is not None else node
            degree[key].append(node)
    tips = [nodes[0] for nodes in degree.values() if len(nodes) == 1]
    if len(tips) != 2 or any(len(nodes) > 2 for nodes in degree.values()):
        raise ValueError("branch_or_missing_tip")
    nodes = []
    delay = 0.0
    for pad, side in zip(pads, ("source", "sink")):
        if pad.HasHole():
            raise ValueError("terminal_barrel_unmodeled")
        name = leg.get(side + "_layer", pad.GetParentFootprint().GetLayerName())
        lid = native.board.GetLayerID(name)
        land = _shape(pad, lid, k)
        contacts = []
        for tip in tips:
            via = graph.vias.get(tip)
            if via is not None:
                try:
                    touches = _overlap(pad, via, lid, _Work(time.monotonic() + 2)) > 1e-9
                except Unknown as exc:
                    raise ValueError("unresolved_tip_annulus") from exc
            else:
                touches = tip[0] == lid and land.contains(sh.Point(tip[1] / 1e6, tip[2] / 1e6))
            if touches:
                contacts.append((lid, *tip[1:]))
        if len(contacts) != 1:
            raise ValueError("ambiguous_or_missing_terminal_tip")
        node = contacts[0]
        nodes.append(node)
        delay += math.dist(xy(pad.GetPosition()), (node[1] / 1e6, node[2] / 1e6)) * native.rate(
            net, name
        )
    selected = graph.walk(*nodes)
    edges = [graph.edges[i] for i in selected]
    ids = [u for u, _ in groupby(e.uid for e in edges if e.uid)]
    if not planar <= set(selected) or set(ids) != set(inventory) or len(ids) != len(set(ids)):
        raise ValueError("incomplete_physical_walk")
    for e in edges:
        rate = native.barrel_rate if e.foil == "barrel" else native.rate(net, e.foil)
        delay += rate * e.mm
    return spans(native, net, leg, ids, dict(status="ok", board_ps=delay)), ids


def spans(native, net, leg, ids, measured):
    if measured["status"] != "ok":
        raise ValueError("unmeasured_flight")
    start, end = [native.endpoint(net, dict(net=net, **leg), s)[0] for s in ("source", "sink")]
    layer = leg.get("source_layer", start.GetParentFootprint().GetLayerName())
    sink = leg.get("sink_layer", end.GetParentFootprint().GetLayerName())
    here = xy(start.GetPosition())
    route = [uid for uid, _ in groupby(ids)]
    if len(route) != len(set(route)):
        raise ValueError("revisited_primitive")
    result = []

    def add(length, rate, foil, uid=None, **kwargs):
        if length:
            result.append(dict(mm=length, ps=length * rate, layer=foil, uid=uid, **kwargs))

    for i, uid in enumerate(route):
        t = native.tracks[uid]
        if t.GetClass() == "PCB_VIA":
            pt = xy(t.GetPosition())
            add(math.dist(here, pt), native.rate(net, layer), layer)
            after = native.tracks[route[i + 1]] if i + 1 < len(route) else None
            if after and after.GetClass() == "PCB_VIA":
                raise ValueError("stacked_or_offset_barrel")
            target = after.GetLayerName() if after else sink
            if target == layer:
                raise ValueError("ambiguous_barrel")
            z = native.depths
            depth = sorted(
                z[foil] for foil in native.layers if t.IsOnLayer(native.board.GetLayerID(foil))
            )
            active = sorted((z[layer], z[target]))
            if not set(active) <= set(depth):
                raise ValueError("barrel_outside_span")
            add(
                active[1] - active[0],
                native.barrel_rate,
                "barrel",
                uid,
                at_mm=pt,
                foils=[layer, target],
                stubs_mm=[active[0] - depth[0], depth[-1] - active[1]][
                    :: 1 if z[target] > z[layer] else -1
                ],
            )
            here, layer = pt, target
            continue
        if layer != t.GetLayerName():
            raise ValueError("missing_foil_transition")
        a, b = xy(t.GetStart()), xy(t.GetEnd())
        if math.dist(here, b) < math.dist(here, a):
            a, b = b, a
        add(math.dist(here, a), native.rate(net, layer), layer)
        add(
            t.GetLength() / 1e6,
            native.rate(net, layer),
            layer,
            uid,
            a=a,
            b=b,
            width_mm=t.GetWidth() / 1e6,
            straight=t.GetClass() == "PCB_TRACK",
        )
        here = b
    if layer != sink:
        raise ValueError("unsupported_terminal_barrel")
    add(math.dist(here, xy(end.GetPosition())), native.rate(net, layer), layer)
    # Partial primitives, off-centre taps and pad shortcuts require independent
    # ordered stations. Never distribute the residual along a different route.
    if not result or abs(sum(x["ps"] for x in result) - measured["board_ps"]) > 0.03:
        raise ValueError("station_delay_mismatch")
    return result


def process_gaps(items, growth, review):
    """Swept strokes on one layer. Registration cannot close a same-foil gap."""
    if not items:
        return []
    lines = [x["line"] for x in items]
    tree = sh.STRtree(lines)
    max_width = max(x["width"] for x in items)
    found = []
    for i, j in zip(
        *tree.query(
            lines, predicate="dwithin", distance=max_width + max(review, 2 * growth) + 0.0001
        )
    ):
        if i >= j:
            continue
        a, b = items[i], items[j]
        gap = lines[i].distance(lines[j]) - (a["width"] + b["width"]) / 2
        if gap > max(review, 2 * growth) + 0.0001:
            continue
        same = a["net"] == b["net"]
        if same and gap <= 0.0001 and (a["order"] is None or abs(a["order"] - b["order"]) <= 1):
            continue
        near = sh.shortest_line(lines[i], lines[j])
        bypass = None
        if same:
            if a["order"] is not None:
                stations = []
                for x, pt in zip([a, b], near.coords):
                    stations.append(x["start"] + x["line"].project(sh.Point(pt)))
                bypass = abs(stations[1] - stations[0])
            if gap > 0:
                # An intervening bend often occupies the entire apparent end-cap gap.
                # Suppress it only if one other stroke covers the full open segment.
                pa, pb = np.asarray(near.coords)
                u = (pb - pa) / near.length
                left = sh.Point(pa + u * a["width"] / 2)
                segment = sh.LineString([left, pb - u * b["width"] / 2])
                if any(
                    k not in (i, j)
                    and items[k]["net"] == a["net"]
                    and lines[k].buffer(items[k]["width"] / 2 - 0.0001).covers(segment)
                    for k in tree.query(left, predicate="dwithin", distance=max_width / 2)
                ):
                    continue
            if gap <= 0.0001 and bypass is not None and bypass <= 2 * max(a["width"], b["width"]):
                # NativeFlight still vetoes shorts, cycles and actual swept shortcuts.
                continue
        found.append(
            dict(
                net=a["net"],
                other=b["net"],
                uuids=[a["uid"], b["uid"]],
                at_mm=tuple(near.centroid.coords[0]),
                gap_mm=gap,
                along_path_mm=bypass,
                closure_possible=gap - 0.0001 <= 2 * growth,
                remaining_gap_mm=gap - 2 * growth,
            )
        )
    return found


def _ground(native, layout):
    import pcbnew as k
    from .return_mesh import Copper

    copper = Copper(native.board, k, layout["ground"])
    holes = copper.holes.geometries
    perforations = sh.union_all(holes)
    sheets = {}
    refs = {r for group in layout["references"].values() for r in group}
    if not refs or refs - set(native.layers) or set(layout["references"]) - set(native.layers):
        raise ValueError("unknown_reference_layers")
    for ref in refs:
        shape = copper.sheets.get((layout["ground"], ref), sh.Polygon())
        shape = shape.intersection(copper.domain).difference(perforations)
        sh.prepare(shape)
        sheets[ref] = shape
    trees = {r: sh.STRtree(sh.get_parts(geom)) for r, geom in sheets.items()}
    stitches = []
    for t in copper.drills:
        if not isinstance(t, k.PCB_VIA) or t.GetNetname() != layout["ground"]:
            continue
        contacted = []
        for ref in refs:
            lid = native.board.GetLayerID(ref)
            if not t.IsOnLayer(lid) or not t.FlashLayer(lid):
                continue
            # A flashed but isolated donut is insufficient. Look beyond the land
            # on the same connected sheet before listing a candidate stitch.
            radius = t.GetWidth(lid) / 2e6
            pt = sh.Point(xy(t.GetPosition()))
            tree = trees[ref]
            if any(
                tree.geometries[idx].intersects(pt.buffer(radius + 0.01).boundary)
                for idx in tree.query(pt.buffer(radius), "intersects")
            ):
                contacted.append(ref)
        if contacted:
            stitches.append((xy(t.GetPosition()), t.m_Uuid.AsString(), set(contacted)))
    return sheets, stitches


def assess(native, p, routes, issues):
    from shapely.ops import substring

    layout = p["layout"]
    for key in (
        "breakout_mm",
        "max_stitch_mm",
        "edge_growth_mm",
        "review_gap_mm",
        "registration_mm",
        "reference_edge_mm",
    ):
        scalar(layout[key])
    refs = layout["references"]
    try:
        sheets, stitches = _ground(native, layout)
        reference_error = None
    except (ValueError, RuntimeError, sh.errors.GEOSException) as exc:
        reference_error = str(exc)
        sheets, stitches = {}, []
        issues.append(dict(type="bus_reference_hold", reason=reference_error, severity="blocking"))
    lines = defaultdict(list)
    main, launches, projection = {}, {}, {}
    for net, route in routes.items():
        length = sum(s["mm"] for s in route)
        trim = layout["breakout_mm"]
        at = 0
        totals = defaultdict(float)
        launches[net] = []
        gaps = []
        for i, s in enumerate(route):
            layer, uid = s["layer"], s["uid"]
            start = at
            at += s["mm"]
            if layer == "barrel":
                groups = [set(refs.get(foil, [])) for foil in s["foils"]]
                options = sorted(
                    (math.dist(s["at_mm"], pt), ident, sorted(faces))
                    for pt, ident, faces in stitches
                    if all(g & faces for g in groups)
                )
                nearest = (
                    dict(distance_mm=options[0][0], uuid=options[0][1], foils=options[0][2])
                    if options
                    else None
                )
                launches[net].append(
                    dict(
                        via_uuid=uid,
                        at_mm=s["at_mm"],
                        foils=s["foils"],
                        unused_barrel_mm=s["stubs_mm"],
                        nearest_ground_candidate=nearest,
                    )
                )
                if not nearest or nearest["distance_mm"] > layout["max_stitch_mm"]:
                    issues.append(
                        dict(
                            type="bus_launch_review",
                            net=net,
                            via_uuid=uid,
                            at_mm=s["at_mm"],
                            reason="ground_transfer_unproven",
                            candidate=nearest,
                        )
                    )
                continue
            if not uid:
                continue
            line = axis(native.tracks[uid])
            if math.dist(s["a"], line.coords[0]) > math.dist(s["a"], line.coords[-1]):
                line = sh.reverse(line)
            lines[layer].append(
                dict(net=net, line=line, width=s["width_mm"], order=i, start=start, uid=uid)
            )
            a, b = max(0, trim - start), min(s["mm"], length - trim - start)
            if b <= a + 1e-9:
                continue
            totals[layer] += b - a
            part = substring(line, a / s["mm"], b / s["mm"], normalized=True)
            radius = s["width_mm"] / 2 + 0.00005
            narrow = part.buffer(radius)
            wide = part.buffer(
                radius
                + layout["reference_edge_mm"]
                + layout["registration_mm"]
                + layout["edge_growth_mm"]
            )
            options = refs.get(layer, [])
            direct = [r for r in options if r in sheets and sheets[r].covers(narrow)]
            clear = [r for r in direct if sheets[r].covers(wide)]
            if not clear:
                gaps.append(
                    dict(
                        layer=layer,
                        uuid=uid,
                        at_mm=tuple(part.centroid.coords[0]),
                        direct=direct,
                        reason="edge_envelope" if direct else "projection_unproven",
                        mm=b - a,
                    )
                )
        projection[net] = dict(review_mm=sum(r["mm"] for r in gaps), spans=gaps)
        main[net] = dict(totals)
        if gaps:
            worst = min(gaps, key=lambda g: (bool(g["direct"]), -g["mm"]))
            issues.append(dict(type="bus_reference_hold", net=net, **worst, count=len(gaps)))
        if not totals:
            issues.append(
                dict(type="bus_reference_hold", net=net, reason="no_trunk_after_breakout")
            )
    for lane in p["lanes"]:
        group = [*lane["dqs"], *lane["dq"], lane["dm"]]
        layers = sorted({foil for n in group for foil in main.get(n, {})})
        if len(layers) > 1:
            issues.append(
                dict(type="bus_mixed_foils", net=lane["dqs"][0], layers=layers, lane=lane["id"])
            )
    # Discover neighbouring signal pairs even when they were left out of the
    # byte profile. Never infer bypass length without an ordered native path.
    extra = defaultdict(list)
    if layout.get("survey_other_pairs", True) or p["legs"].keys() - routes.keys():
        for t in native.board.GetTracks():
            name = t.GetNetname()
            if (
                name not in routes
                and (
                    name in p["legs"]
                    or layout.get("survey_other_pairs", True)
                    and name.endswith(("_P", "_N", "-P", "-N"))
                )
                and t.GetClass() in ("PCB_TRACK", "PCB_ARC")
            ):
                extra[name].append(t)
        for name, tracks in extra.items():
            if name not in p["legs"] and name[:-1] + ("N" if name[-1] == "P" else "P") not in extra:
                continue
            for t in tracks:
                try:
                    line = axis(t)
                except ValueError as exc:
                    issues.append(
                        dict(
                            type="bus_topology_hold",
                            net=name,
                            reason=str(exc),
                            uuid=t.m_Uuid.AsString(),
                        )
                    )
                    continue
                lines[t.GetLayerName()].append(
                    dict(
                        net=name,
                        line=line,
                        width=t.GetWidth() / 1e6,
                        order=None,
                        uid=t.m_Uuid.AsString(),
                    )
                )
    close = []
    for layer, items in lines.items():
        for row in process_gaps(items, layout["edge_growth_mm"], layout["review_gap_mm"]):
            close.append(dict(layer=layer, **row))
            if row["closure_possible"]:
                issues.append(
                    dict(type="bus_etch_closure", layer=layer, severity="blocking", **row)
                )
    outside = {}
    for row in sorted(close, key=lambda r: r["gap_mm"]):
        if row["net"] not in p["legs"] and not row["closure_possible"]:
            outside.setdefault(row["net"], row)
    for row in outside.values():
        issues.append(dict(type="bus_unmodeled_gap", **row))
    return dict(
        main_run_mm=main,
        launches=launches,
        reference_error=reference_error,
        projection=projection,
        process_pairs=sorted(close, key=lambda r: r["gap_mm"]),
        arc_gap_error_mm=0.0001,
        scope="Routed strokes and optional named pairs only. Separate relative registration at references. Ground candidates do not prove a return loop.",
    )
