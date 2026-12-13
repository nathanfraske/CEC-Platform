"""Find exposed copper tails beyond same-net, same-layer trace junctions."""

from collections import defaultdict
from functools import lru_cache

from shapely import STRtree, union_all
from shapely.geometry import LineString, box

from cec_assembly_envelope import polygon_from_native


def _mm(point):
    return tuple(value / 1e6 for value in point)


def _bounds(item):
    bounds = item.GetBoundingBox()
    return box(*_mm((bounds.GetLeft(), bounds.GetTop(), bounds.GetRight(), bounds.GetBottom())))


def audit_overshoots(board, rows, pads, *, critical, scope):
    """Report straight-trace overshoots with no downstream copper attachment.

    Only point intersections are junction candidates. Covered collinear traces
    and standalone dangling segments are handled by the other craft and DRC
    checks. All retained copper is considered when scope selects a finding.
    """
    import pcbnew

    straight = defaultdict(list)
    for row in rows:
        straight[row["net"], row["layer_id"]].append(row)
    curved = defaultdict(list)
    vias = defaultdict(list)
    for item in board.GetTracks():
        net = item.GetNetname()
        if item.GetClass() == "PCB_ARC":
            curved[net, int(item.GetLayer())].append(item)
        elif item.GetClass() == "PCB_VIA":
            vias[net].append(item)
    zones = defaultdict(list)
    for zone in board.Zones():
        if not zone.GetIsRuleArea() and zone.IsFilled():
            for layer in zone.GetLayerSet().CuStack():
                if zone.HasFilledPolysForLayer(layer):
                    zones[zone.GetNetname(), int(layer)].append(zone)

    findings = []
    for (net, layer), members in straight.items():
        if len(members) < 2 or scope is not None and not any(row["uuid"] in scope for row in members):
            continue
        lines = [LineString([_mm(row["start"]), _mm(row["end"])]) for row in members]
        line_index = STRtree(lines)
        crossings = defaultdict(list)
        endpoints = defaultdict(list)
        pairs = line_index.query(lines, predicate="intersects")
        for left, right in zip(*pairs):
            if left >= right:
                continue
            join = lines[left].intersection(lines[right])
            if join.geom_type != "Point":
                continue
            for owner, neighbor in ((left, right), (right, left)):
                length = lines[owner].length
                along = lines[owner].project(join)
                if .001 < along < length - .001:
                    crossings[owner].append((along, neighbor, join))
                elif length > .001:
                    endpoints[owner, along].append((neighbor, join))
        # A split exactly at the trunk leaves two opposite rays. Require
        # both an opposite continuation and a transverse member at the join.
        for (owner, along), adjacent in endpoints.items():
            if len(adjacent) < 2:
                continue
            a, b = lines[owner].coords
            dx, dy = b[0] - a[0], b[1] - a[1]
            transverse = []
            for neighbor, join in adjacent:
                c, d = lines[neighbor].coords
                if abs(dx*(d[1]-c[1]) - dy*(d[0]-c[0])) > 1e-9:
                    transverse.append(neighbor)
            if 0 < len(transverse) < len(adjacent):
                crossings[owner].extend((along, i, pt) for i, pt in adjacent)
        if not crossings:
            continue

        tracks = [row["track"] for row in members]
        anchors = [
            *tracks, *curved[net, layer], *zones[net, layer],
            *(pad for pad in pads.get((net, layer), ()) if pad.FlashLayer(layer)),
            *(via for via in vias[net] if via.IsOnLayer(layer) and via.FlashLayer(layer)),
        ]
        anchor_index = STRtree([_bounds(item) for item in anchors])
        layer_name = board.GetLayerName(layer)

        @lru_cache(maxsize=None)
        def physical_shape(index):
            item = anchors[index]
            if item.GetClass() == "ZONE":
                return polygon_from_native(item.GetFilledPolysList(layer))
            polygon = pcbnew.SHAPE_POLY_SET()
            item.TransformShapeToPolygon(polygon, layer, 0, 1000, pcbnew.ERROR_OUTSIDE)
            return polygon_from_native(polygon)

        for owner, choices in crossings.items():
            route = lines[owner]
            row = members[owner]
            for at_start in (True, False):
                eligible = [entry for entry in choices if
                            (entry[0] if at_start else route.length - entry[0]) > .001]
                if not eligible:
                    continue
                along, _, join = (min if at_start else max)(eligible, key=lambda entry: entry[0])
                junctions = {other for pos, other, _ in choices if abs(pos - along) <= .001}
                uuids = sorted({row["uuid"], *(members[other]["uuid"] for other in junctions)})
                if scope is not None and not scope.intersection(uuids):
                    continue
                terminal = tuple(route.coords[0 if at_start else -1])
                tail = LineString([join.coords[0], terminal])
                join_copper = union_all([physical_shape(i) for i in junctions])
                # A round cap can extend past a trunk with its center still
                # in the trunk. Measure the physical tip along the branch axis.
                radius = row["width_mm"] / 2
                tip = [end + radius * (end - start) / tail.length
                       for start, end in zip(join.coords[0], terminal)]
                tip_length = LineString([join.coords[0], tip]).difference(join_copper).length
                if tip_length < .010:
                    continue
                tail_copper = tail.buffer(radius, quad_segs=16)
                exposed = tail_copper.difference(join_copper.buffer(.001))
                contacts = anchor_index.query(exposed)
                if any(i != owner and i not in junctions
                       and exposed.intersects(physical_shape(i)) for i in contacts):
                    continue
                findings.append(dict(
                    type="trace_overshoot_stub", severity="blocking" if net in critical else "advisory",
                    net=net, layer=layer_name, at_mm=[round(v, 6) for v in join.coords[0]],
                    terminal_mm=[round(v, 6) for v in terminal],
                    length_to_junction_mm=round(tail.length, 6),
                    exposed_centerline_mm=round(tail.difference(join_copper).length, 6),
                    exposed_tip_mm=round(tip_length, 6),
                    track_uuid=row["uuid"], track_uuids=uuids, locked=bool(row["track"].IsLocked()),
                    retirement_or_shortcut_authorized=False,
                    message=f"{net} has {tip_length:.3f} mm of exposed trace past a junction on {layer_name}",
                ))
    return findings
