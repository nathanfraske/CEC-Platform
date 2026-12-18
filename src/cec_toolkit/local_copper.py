"""Local checks for solid power landings and branches that rejoin on one foil.

The pour-only continuity check in pour_fill remains independent. A shape
opportunity here never establishes a current rating or authorizes an edit.
"""

from collections import Counter, defaultdict
from itertools import combinations
import json
import math

import shapely as sh

from .paths import sha
from .pour_fill import _outline, _parts


def uid(item):
    return item.m_Uuid.AsString()


def point(item):
    p = item.GetPosition()
    return p.x / 1e6, p.y / 1e6


def roles_for(path):
    intent = path.with_name("pcb-intent.json")
    roles = defaultdict(set)
    if intent.exists():
        declaration = json.loads(intent.read_text(encoding="utf-8-sig"))
        for connection in declaration.get("connections", {}).values():
            if connection.get("net") and connection.get("role"):
                roles[connection["net"]].add(connection["role"])
    return roles


def regions(zone, layer, k, name):
    """Preserve native splits and voids. Ignore neither stale nor invalid fills."""
    from cec_filled_geometry import polygons

    if not zone.IsFilled() or zone.NeedRefill():
        raise ValueError("stale zone " + uid(zone))
    saved = zone.GetFilledPolysList(layer)
    return [p for _, p in polygons(zone, name, saved)]


def records_on(board, k, layer, nets=None):
    from cec_route_loops import _slice

    routes, barrels = [], []
    for item in board.GetTracks():
        if nets is not None and item.GetNetname() not in nets:
            continue
        (barrels if isinstance(item, k.PCB_VIA) else routes).append(item)
    pads = [
        p
        for p in board.GetPads()
        if p.GetAttribute() != k.PAD_ATTRIB_NPTH and (nets is None or p.GetNetname() in nets)
    ]
    return _slice(k, layer, routes, barrels, pads)


def objects(board):
    return {uid(item): item for item in [*board.GetPads(), *board.GetTracks(), *board.Zones()]}


def branch_group(records, seeds):
    """Find an entire physical component, including side taps off the rim of the pocket."""
    tree = sh.STRtree([r.shape for r in records])
    todo = [i for i, r in enumerate(records) if r.uuid in seeds]
    if set(seeds) != {records[i].uuid for i in todo} or not todo:
        raise ValueError("missing loop members")
    seen = set(todo)
    for i in todo:
        for j in tree.query(records[i].shape, predicate="intersects"):
            if j not in seen:
                seen.add(j)
                todo.append(j)
    return [records[i] for i in sorted(seen)]


def single_span(group, centers, inset=0.01):
    """A simple deletion is unsafe if a pad, via or off-axis branch would be skipped."""
    lands = [r for r in group if r.kind != "trace"]
    if len(lands) < 2:
        raise ValueError("two or more anchors required")
    a, b = max(combinations(lands, 2), key=lambda ab: math.dist(*(centers[r.uuid] for r in ab)))
    line = sh.LineString([centers[a.uuid], centers[b.uuid]])
    if not line.length or any(not line.intersects(r.shape.buffer(-inset)) for r in lands):
        raise ValueError("a branch anchor is outside the direct corridor")
    return a, b


def via_recontacts(group, obj, rim):
    """Locate an extra approach touching the ring away from the intended launch.

    The hole can split a single trace into two contacts. Require a separate
    patch from copper which does not reach the via center. Consider only
    loops with a trace on the rim of this pocket.
    """
    result = []
    for land in group:
        if land.kind != "barrel" or land.label:
            continue
        center = sh.Point(point(obj[land.uuid]))
        bore = center.buffer(obj[land.uuid].GetDrillValue() / 2e6, quad_segs=64)
        annulus = land.shape.difference(bore)
        traces = [r for r in group if r.kind == "trace" and r.shape.intersects(annulus)]
        on_axis = {r.uuid for r in traces if r.shape.covers(center)}
        if not on_axis:
            continue
        patches = _parts(annulus.intersection(sh.union_all([r.shape for r in traces])))
        if len(patches) < 2:
            continue
        for patch in patches:
            hits = {r.uuid for r in traces if r.shape.intersection(patch).area > 1e-9}
            if not hits.intersection(rim) or hits.intersection(on_axis):
                continue
            result.append(
                dict(
                    via_uuid=land.uuid,
                    at_mm=list(center.coords[0]),
                    track_uuids=sorted(hits),
                    launch_uuids=sorted(on_axis),
                    secondary_contact_mm2=patch.area,
                )
            )
    return result


def grouped_landings(rows):
    """Count unique area once even if several lands see the same missing copper."""
    grouped = defaultdict(list)
    result = []
    for row in rows:
        if row["type"] == "open_power_shoulder":
            grouped[row["layer"], row["zone"], row["trace"]].append(row)
        else:
            result.append(row)
    for key, local in sorted(grouped.items()):
        gap = sh.union_all([r.pop("_gap") for r in local])
        entry = dict(max(local, key=lambda r: r["area_mm2"]))
        entry.update(
            contacts=sorted({i for r in local for i in r["contacts"]}),
            native_uuids=sorted({i for r in local for i in r["native_uuids"]}),
            area_mm2=gap.area,
            depth_mm=max(r["depth_mm"] for r in local),
            bounds_mm=list(gap.bounds),
            overlapping_probes=len(local),
        )
        result.append(entry)
    return result


def landing_gap(envelope, existing, obstacles, clearance, min_area, min_depth):
    """Only consider an open bay touching the outer edge of a local contact hull."""
    missing = envelope.difference(existing)
    parts = []
    for p in _parts(missing):
        # A boolean split can move the clipped chord by a fraction of a
        # database unit. Count the mouth on the source edge at 1 nm resolution.
        if (
            p.area < min_area
            or p.boundary.intersection(envelope.boundary.buffer(1e-6)).length < min_depth
        ):
            continue
        # An internal antipad or moat is not an open shoulder.
        if obstacles and any(p.distance(g) < clearance - 1e-7 for g in obstacles):
            continue
        # The furthest point is often in the middle of a straight chord.
        samples = sh.get_coordinates(sh.segmentize(p.exterior, min_depth / 3))
        far = float(sh.distance(sh.points(samples), existing).max())
        if far >= min_depth:
            parts.append((p, far))
    return parts


def _row(kind, net, name, ids, geo, roles, **data):
    p = geo.representative_point()
    return dict(
        type=kind,
        net=net,
        layer=name,
        at_mm=[round(p.x, 6), round(p.y, 6)],
        native_uuids=sorted(ids),
        roles=sorted(roles.get(net, ())),
        bounds_mm=list(geo.bounds),
        automatic_edit=False,
        **data,
    )


def edge_notches(outline, policy):
    """Find small bays in an authored contour, even without an explicit feed.

    A hull here identifies a *mouth*, never a proposed replacement plane.
    Skip holes, multi-contour shapes, and large setbacks.
    """
    if outline.geom_type != "Polygon" or outline.is_empty:
        return
    shell = sh.Polygon(outline.exterior)
    hull = shell.convex_hull
    for bay in _parts(hull.difference(shell)):
        if bay.area < policy["area_mm2"]:
            continue
        xmin, ymin, xmax, ymax = bay.bounds
        if max(xmax - xmin, ymax - ymin) > policy["span_mm"]:
            continue
        mouth = bay.boundary.intersection(hull.boundary)
        if mouth.geom_type != "LineString" or mouth.length < policy["depth_mm"]:
            continue
        yield bay, mouth


def _field_notches(z, outline, name, roles, policy, parts, metal, tree, fills, planes, keepouts):
    net = z.GetNetname()
    clearance = max(z.GetLocalClearance() / 1e6, policy["clearance_mm"])
    for bay, mouth in edge_notches(outline, policy):
        window = bay.buffer(clearance + policy["depth_mm"])
        ends = [sh.Point(pt) for pt in (mouth.coords[0], mouth.coords[-1])]
        if not any(all(p.distance(i) <= policy["depth_mm"] for i in ends) for p in parts):
            continue
        obstacles = list(keepouts)
        copper = []
        for j in tree.query(window, predicate="intersects"):
            other, item = metal[j]
            (copper if other == net else obstacles).append(item.shape)
        for j in planes.query(window, predicate="intersects"):
            other, patch = fills[j]
            (copper if other.GetNetname() == net else obstacles).append(patch.intersection(window))
        if any(bay.distance(g) < clearance - 1e-7 for g in obstacles):
            continue
        # Include the two banks of the bay to measure its unfilled depth.
        existing = sh.union_all(copper)
        if existing.is_empty:
            continue
        for gap, depth in landing_gap(
            bay, existing, [], clearance, policy["area_mm2"], policy["depth_mm"]
        ):
            if gap.intersection(mouth.buffer(1e-6)).length < policy["depth_mm"]:
                continue
            yield _row(
                "open_pour_notch",
                net,
                name,
                [uid(z)],
                gap,
                roles,
                zone=uid(z),
                area_mm2=gap.area,
                depth_mm=depth,
                mouth_mm=list(mouth.coords),
            )


def _zone_review(board, k, layer, name, roles, policies, issues, errors):
    from cec_route_loops import _polygons

    zones = [z for z in board.Zones() if z.IsOnLayer(layer) and not z.GetIsRuleArea()]
    if not zones:
        return 0
    inventory = records_on(board, k, layer)
    metal = [(net, row) for net, items in inventory.items() for row in items]
    all_tree = sh.STRtree([item.shape for _, item in metal])
    fills = []
    areas = []
    for z in zones:
        try:
            for part in regions(z, layer, k, name):
                fills.append((z, part))
                areas.append(part)
        except ValueError as exc:
            errors.append(dict(layer=name, net=z.GetNetname(), zone=uid(z), error=str(exc)))
    planes = sh.STRtree(areas)
    keepouts = [
        _outline(z.Outline(), k)
        for z in board.Zones()
        if z.GetIsRuleArea() and z.IsOnLayer(layer) and z.GetDoNotAllowZoneFills()
    ]
    examined = set()
    scanned = set()
    # Check a via on a separated lobe only when it has no same-layer route
    # or pad, and no overlapping continuation in a second same-net zone.
    for index, (z, part) in enumerate(fills):
        net = z.GetNetname()
        near = [
            metal[i][1] for i in all_tree.query(part, predicate="intersects") if metal[i][0] == net
        ]
        if len(near) == 1 and near[0].kind == "barrel" and not near[0].label:
            via = near[0]
            if any(
                j != index and fills[j][0].GetNetname() == net
                for j in planes.query(part.union(via.shape), predicate="intersects")
            ):
                continue
            if any(
                metal[j][0] == net and metal[j][1].uuid != via.uuid
                for j in all_tree.query(via.shape, predicate="intersects")
            ):
                continue
            excess = part.difference(via.shape)
            if excess.area >= policies["area_mm2"]:
                issues.append(
                    _row(
                        "one_via_pour_lobe",
                        net,
                        name,
                        [uid(z), via.uuid],
                        excess,
                        roles,
                        zone=uid(z),
                        via=via.uuid,
                        area_mm2=excess.area,
                        split=len([1 for y, _ in fills if y is z]) > 1,
                    )
                )
        if not roles.get(net, set()).intersection({"power", "return", "guard", "bypass"}):
            continue
        if z.GetPadConnection() != k.ZONE_CONNECTION_FULL:
            continue
        if uid(z) not in scanned:
            scanned.add(uid(z))
            try:
                outline = _outline(z.Outline(), k)
                issues.extend(
                    _field_notches(
                        z,
                        outline,
                        name,
                        roles,
                        policies,
                        [p for other, p in fills if other is z],
                        metal,
                        all_tree,
                        fills,
                        planes,
                        keepouts,
                    )
                )
            except ValueError as exc:
                errors.append(dict(layer=name, net=net, zone=uid(z), error=str(exc)))
        # Look for a terminal outside the zone served by a short trace
        # from a terminal in it. Never take a hull of a plane or net.
        radius = policies["span_mm"]
        clearance = max(z.GetLocalClearance() / 1e6, policies["clearance_mm"])
        for link in near:
            if (
                link.kind != "trace"
                or max(link.shape.bounds[i + 2] - link.shape.bounds[i] for i in range(2)) > radius
            ):
                continue
            ends = [
                metal[i][1]
                for i in all_tree.query(link.shape, predicate="intersects")
                if metal[i][0] == net and metal[i][1].kind != "trace"
            ]
            if not ends:
                continue
            for outer in ends:
                if part.covers(outer.shape.centroid):
                    continue
                local = outer.shape.centroid.buffer(radius)
                targets = [
                    metal[j][1]
                    for j in all_tree.query(local, predicate="intersects")
                    if metal[j][0] == net
                    and metal[j][1].kind != "trace"
                    and part.intersects(metal[j][1].shape)
                    and outer.uuid != metal[j][1].uuid
                    and outer.shape.centroid.distance(metal[j][1].shape.centroid) <= radius
                ]
                for anchor in targets:
                    key = uid(z), outer.uuid, anchor.uuid, link.uuid
                    if key in examined:
                        continue
                    examined.add(key)
                    hull = outer.shape.union(anchor.shape).convex_hull
                    window = hull.buffer(max(clearance, link.width_mm))
                    current = [part.intersection(window)]
                    obstacles = list(keepouts)
                    for j in all_tree.query(window, predicate="intersects"):
                        other, item = metal[j]
                        (current if other == net else obstacles).append(item.shape)
                    for j in planes.query(window, predicate="intersects"):
                        if j != index:
                            other, patch = fills[j]
                            (current if other.GetNetname() == net else obstacles).append(
                                patch.intersection(window)
                            )
                    copper = sh.union_all(current)
                    if not any(
                        q.covers(outer.shape.centroid) and q.covers(anchor.shape.centroid)
                        for q in _polygons(copper)
                    ):
                        continue
                    for gap, depth in landing_gap(
                        hull,
                        copper,
                        obstacles,
                        clearance,
                        policies["area_mm2"],
                        policies["depth_mm"],
                    ):
                        issues.append(
                            _row(
                                "open_power_shoulder",
                                net,
                                name,
                                key,
                                gap,
                                roles,
                                area_mm2=gap.area,
                                depth_mm=depth,
                                zone=uid(z),
                                contacts=[outer.uuid, anchor.uuid],
                                trace=link.uuid,
                                _gap=gap,
                            )
                        )
    return len(zones)


DEFAULTS = dict(span_mm=2.0, clearance_mm=0.15, area_mm2=0.025, depth_mm=0.10)


def audit(path, *, layers=None, policy=None, loops=None):
    import pcbnew as k
    from cec_route_loops import audit_board

    start = sha(path)
    board = k.LoadBoard(str(path))
    roles = roles_for(path)
    control = {**DEFAULTS, **(policy or {})}
    if control.keys() != DEFAULTS.keys() or any(
        type(x) not in (int, float) or not math.isfinite(x) or x <= 0 for x in control.values()
    ):
        raise ValueError("Invalid local copper search parameters")
    enabled = {board.GetLayerName(layer): layer for layer in board.GetEnabledLayers().CuStack()}
    names = list(layers) if layers is not None else list(enabled)
    if not names or len(set(names)) != len(names) or any(n not in enabled for n in names):
        raise ValueError("Choose distinct enabled copper layers")
    issues, errors = [], []
    count = 0
    for name in names:
        count += _zone_review(board, k, enabled[name], name, roles, control, issues, errors)
    issues = grouped_landings(issues)
    if loops is None:
        loops = audit_board(board)
    if not loops.get("complete"):
        errors.append(dict(error="incomplete physical loop inventory"))
    groups = {}
    candidates = []
    obj = objects(board)
    for loop in loops.get("planar", []):
        layer, net = loop["layer"], loop["net"]
        if layer not in names:
            continue
        key = (layer, net)
        if key not in groups:
            groups[key] = records_on(board, k, enabled[layer], {net}).get(net, [])
        group = branch_group(groups[key], loop["track_uuids"])
        terminals = [r for r in group if r.kind != "trace"]
        row = dict(
            net=net,
            layer=layer,
            at_mm=loop["at_mm"],
            track_uuids=loop["track_uuids"],
            terminals=[r.label or r.uuid for r in terminals],
            roles=sorted(roles.get(net, ())),
            enclosed_area_mm2=loop["enclosed_area_mm2"],
            via_recontacts=via_recontacts(group, obj, set(loop["track_uuids"])),
            saved_fill=loop.get("saved_fill"),
            automatic_edit=False,
        )
        try:
            ends = single_span(group, {r.uuid: point(obj[r.uuid]) for r in terminals})
            row["ends"] = [r.uuid for r in ends]
            row["member_uuids"] = sorted(r.uuid for r in group)
        except ValueError as exc:
            row["hold"] = str(exc)
        candidates.append(row)
    if sha(path) != start:
        raise ValueError("Board changed during copper review")
    return dict(
        board_sha256=start,
        complete=not errors,
        unresolved=errors,
        settings=control,
        declared_nets=len(roles),
        layers=names,
        observations=issues,
        loops=candidates,
        summary=dict(
            zone_faces=count,
            by_rule=dict(Counter(r["type"] for r in issues)),
            planar_loops=len(candidates),
            loops_with_via_recontact=sum(bool(r["via_recontacts"]) for r in candidates),
            straight_candidates=sum("ends" in r for r in candidates),
        ),
        scope="Local solid landings, single-via lobes and explicit planar loops. Opportunity screen only. "
        "No loop removal, clearance, thermal, signal or current qualification.",
        release_authority=False,
    )
