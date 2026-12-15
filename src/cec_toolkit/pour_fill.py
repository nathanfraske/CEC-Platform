"""Measure authored versus saved fill, without inventing trace or barrel bridges."""

import json
import math
from pathlib import Path

from .paths import native_path, sha


def _xy(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(v) for v in value)):
        raise ValueError("A pour point must contain two finite millimetre coordinates")
    return tuple(map(float, value))


def _outline(polyset, k):
    from shapely import union_all
    from shapely.geometry import Polygon

    copy = k.SHAPE_POLY_SET(polyset)
    # Authored reservations already carry explicit cutouts. Read them separately.

    def ring(chain):
        return [(chain.CPoint(i).x / 1e6, chain.CPoint(i).y / 1e6)
                for i in range(chain.PointCount())]

    pieces = []
    for i in range(copy.OutlineCount()):
        shell = Polygon(ring(copy.COutline(i)))
        holes = [Polygon(ring(copy.CHole(i, j))) for j in range(copy.HoleCount(i))]
        if not shell.is_valid or any(not hole.is_valid for hole in holes):
            raise ValueError("Invalid native pour outline; it was not repaired for the audit")
        pieces.append(shell.difference(union_all(holes)))
    return union_all(pieces)


def _parts(geometry):
    from shapely import get_parts

    return sorted((p for p in get_parts(geometry) if p.geom_type == "Polygon"),
                  key=lambda p: (-p.area, p.bounds, p.wkb))


def _profile(value, identity):
    if value is None:
        return []
    if (not isinstance(value, dict)
            or set(value) - {"format", "board_sha256", "connections"}
            or value.get("format") != "cec.pour-fill.v1"):
        raise ValueError("Use a cec.pour-fill.v1 profile")
    if "board_sha256" in value and value["board_sha256"] != identity:
        raise ValueError("Pour profile board SHA does not match the saved native board")
    rows = value.get("connections", [])
    if not isinstance(rows, list):
        raise ValueError("Pour connections must be an array")
    ids = []
    for row in rows:
        if (not isinstance(row, dict) or set(row) - {
                "id", "net", "layer", "source", "sink", "path_mm", "min_fill_fraction", "min_neck_mm"}
                or not all(isinstance(row.get(key), str) and row[key]
                           for key in ("id", "net", "layer"))):
            raise ValueError("Each pour connection needs id, net, layer and two endpoints")
        for side in ("source", "sink"):
            endpoint = row.get(side)
            if not isinstance(endpoint, dict) or set(endpoint) not in ({"point_mm"}, {"uuid"}):
                raise ValueError("Each pour endpoint must select point_mm or a pad/via uuid")
            if "point_mm" in endpoint:
                _xy(endpoint["point_mm"])
            elif not isinstance(endpoint["uuid"], str) or not endpoint["uuid"]:
                raise ValueError("A pour terminal UUID must be a nonempty string")
        if "min_neck_mm" in row:
            width = row["min_neck_mm"]
            if type(width) not in (int, float) or not math.isfinite(width) or width <= 0:
                raise ValueError("min_neck_mm must be finite and positive")
        if "min_fill_fraction" in row:
            ratio = row["min_fill_fraction"]
            if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 <= ratio <= 1:
                raise ValueError("min_fill_fraction must be between zero and one")
        ids.append(row["id"])
    if len(ids) != len(set(ids)):
        raise ValueError("Pour connection ids must be unique")
    return rows


def _field(board, k, layer, net):
    from shapely import union_all
    from shapely.geometry import box
    from cec_hf_channel import FilledPlane
    from .return_paths import _Plane

    lid = board.GetLayerID(layer)
    zones = [z for z in board.Zones() if not z.GetIsRuleArea()
             and z.IsOnLayer(lid) and z.GetNetname() == net]
    authored = union_all([_outline(z.Outline(), k) for z in zones])
    row = dict(layer=layer, net=net, zone_count=len(zones),
               zone_uuids=[z.m_Uuid.AsString() for z in zones],
               authored_area_mm2=float(authored.area), filled_area_mm2=None,
               filled_inside_authored_mm2=None, fill_fraction=None,
               unfilled_area_mm2=None, component_count=None,
               significant_component_count=None, components=[], status="unverified")
    if not zones:
        row.update(status="no_authored_pour", filled_area_mm2=0.,
                   filled_inside_authored_mm2=0., unfilled_area_mm2=0., component_count=0,
                   significant_component_count=0)
        return row, []
    if any(not z.IsFilled() or z.NeedRefill() for z in zones):
        row["status"] = "unfilled_or_stale"
        return row, []
    saved = FilledPlane(board, layer, net, k)
    # Use the same hole-preserving reader as the return-path audit. Never
    # buffer(0), stitch polygons or union traces/pads to close a missing pour.
    if saved.islands:
        bounds = [p.bounds for p in saved.islands]
        window = box(min(p[0] for p in bounds), min(p[1] for p in bounds),
                     max(p[2] for p in bounds), max(p[3] for p in bounds))
        pieces = _parts(union_all(_Plane(saved).components(window)))
    else:
        pieces = []
    filled = union_all(pieces)
    inside = filled.intersection(authored).area
    row.update(status="measured", filled_area_mm2=float(filled.area),
               filled_inside_authored_mm2=float(inside),
               unfilled_area_mm2=float(authored.difference(filled).area),
               fill_fraction=float(inside / authored.area) if authored.area else None,
               filled_outside_authored_mm2=float(filled.difference(authored).area),
               component_count=len(pieces),
               significant_component_count=sum(p.area >= 1e-6 for p in pieces),
               sub_floor_area_mm2=sum(p.area for p in pieces if p.area < 1e-6),
               components=[dict(id=i, area_mm2=float(p.area), bounds_mm=p.bounds)
                           for i, p in enumerate(pieces)])
    return row, pieces


def _endpoint(value, board, k, net, layer, items, pieces):
    from shapely.geometry import Point
    from cec_bga_breakout import footprint_geometry
    from .return_paths import _stitch_land

    if "point_mm" in value:
        xy = _xy(value["point_mm"])
        point = Point(xy)
        return dict(position_mm=xy, component_ids=[i for i, p in enumerate(pieces) if p.covers(point)],
                    kind="point", boundary_only=any(p.boundary.covers(point) for p in pieces))
    item = items.get(value["uuid"])
    if not isinstance(item, (k.PAD, k.PCB_VIA)) or item.GetNetname() != net:
        raise ValueError("Pour terminal UUID is absent, not a pad/via, or on the wrong net")
    lid = board.GetLayerID(layer)
    xy = (item.GetPosition().x / 1e6, item.GetPosition().y / 1e6)
    if not item.IsOnLayer(lid) or not item.FlashLayer(lid):
        return dict(uuid=value["uuid"], kind=item.GetClass(), position_mm=xy,
                    component_ids=[], status="terminal_not_on_layer")
    land = (_stitch_land(item, lid, k) if isinstance(item, k.PCB_VIA) or item.HasHole()
            else footprint_geometry(item, lid, set()))
    contacts = [] if land is None else [i for i, p in enumerate(pieces)
                                      if p.intersection(land).area > 1e-8]
    return dict(uuid=value["uuid"], kind=item.GetClass(), position_mm=xy, component_ids=contacts,
                contact_basis="positive-area native metal land overlap, not centroid projection")


def _probe(pieces, points, explicit):
    from shapely import union_all
    from shapely.geometry import LineString, Point
    from cec_hf_channel import line_parts

    line = LineString(points)
    if not line.is_simple or line.length <= 1e-9:
        raise ValueError("Pour probe must be a nonzero, non-self-intersecting path")
    intervals = []
    for part in line_parts(line.intersection(union_all(pieces))):
        a, b = (line.project(Point(part.coords[i])) for i in (0, -1))
        intervals.append(tuple(sorted((a, b))))
    merged = []
    for a, b in sorted(intervals):
        if b - a <= 1e-9:
            continue
        if merged and a <= merged[-1][1] + 1e-9:
            merged[-1][1] = max(b, merged[-1][1])
        else:
            merged.append([a, b])
    gaps = []
    cursor = 0.
    for a, b in merged:
        if a > cursor + 1e-9:
            gaps.append([cursor, a])
        cursor = max(cursor, b)
    if cursor < line.length - 1e-9:
        gaps.append([cursor, line.length])
    return dict(kind="specified_path" if explicit else "straight_probe_only",
                path_mm=points, length_mm=line.length, filled_sections=len(merged),
                breaks=len(gaps), unfilled_intervals_mm=gaps,
                unfilled_length_mm=sum(b - a for a, b in gaps),
                note="Probe gaps do not imply disconnection: a continuous pour may go around a void.")


def audit_pour_fill(path, layers=None, profile=None, *, sheet_profile=None, loaded=()):
    import pcbnew as k
    from cec_swig_guard import pin

    pin()
    path = Path(path)
    identity = sha(path)
    requests = _profile(profile, identity)
    board = k.LoadBoard(str(path))
    valid = {board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
    selected = list(layers) if layers is not None else sorted(valid)
    if not selected or len(set(selected)) != len(selected) or not set(selected) <= valid:
        raise ValueError("Select distinct enabled native copper layers")
    if any(row["layer"] not in selected for row in requests):
        raise ValueError("Every requested pour connection must be on a selected foil")
    fields = {(name, z.GetNetname()) for name in selected for z in board.Zones()
              if z.IsOnLayer(board.GetLayerID(name)) and not z.GetIsRuleArea()}
    fields.update((r["layer"], r["net"]) for r in requests)
    measured = {}
    for layer, net in sorted(fields):
        try:
            measured[layer, net] = _field(board, k, layer, net)
        except Exception as error:
            field = dict(layer=layer, net=net, status="unverified_geometry",
                         error=f"{type(error).__name__}: {error}")
            field.update(getattr(error, "finding", {}))
            from cec_filled_geometry import InvalidNativeFill, invalid_outlines
            if isinstance(error, InvalidNativeFill):
                lid = board.GetLayerID(layer)
                failures = (finding for z in board.Zones()
                            if z.GetNetname() == net and z.IsOnLayer(lid) and not z.GetIsRuleArea()
                            for finding in invalid_outlines(z, layer, z.GetFilledPolysList(lid)))
                examples = []
                count = 0
                for finding in failures:
                    count += 1
                    if len(examples) < 64:
                        examples.append(finding)
                field.update(invalid_outline_count=count, invalid_outlines=examples)
            measured[layer, net] = (field, [])
    from cec_thermal_terminal_selection import scoped_pad_id
    items = {}
    for item in [*board.GetPads(), *board.GetTracks()]:
        keys = [item.m_Uuid.AsString()]
        if isinstance(item, k.PAD):
            keys.append(scoped_pad_id(item))
        for key in keys:
            # An unqualified duplicate can never choose the last pad silently.
            items[key] = item if key not in items else None
    from .pour_lanes import estimate_width, survey

    connections = []
    widths = {}
    for request in requests:
        field, pieces = measured[request["layer"], request["net"]]
        row = {key: request[key] for key in ("id", "net", "layer")}
        if field["status"] not in ("measured", "no_authored_pour"):
            row.update(status="unverified_fill", continuous=None)
        else:
            endpoints = [_endpoint(request[side], board, k, request["net"], request["layer"], items, pieces)
                         for side in ("source", "sink")]
            common = sorted(set(endpoints[0]["component_ids"]) & set(endpoints[1]["component_ids"]))
            key = (request["layer"], request["net"],
                   json.dumps([request["source"], request["sink"]], sort_keys=True))
            if key not in widths:
                def reaches(cores):
                    ends = [_endpoint(request[side], board, k, request["net"], request["layer"], items, cores)
                            for side in ("source", "sink")]
                    return bool(set(ends[0]["component_ids"]) & set(ends[1]["component_ids"]))

                try:
                    widths[key] = (estimate_width(pieces, common, reaches) if len(widths) < 96
                                   else dict(status="unassessed", reason="endpoint_estimate_budget"))
                except Exception as error:
                    widths[key] = dict(status="unassessed", reason=f"{type(error).__name__}: {error}")
            row["disk_path_width"] = widths[key]
            row.update(source=endpoints[0], sink=endpoints[1], common_component_ids=common,
                       continuous=bool(common), status="continuous" if common else "separate_or_uncovered")
            enough = (field.get("fill_fraction") is not None
                      and field["fill_fraction"] >= request.get("min_fill_fraction", 0))
            row["meets_requested_fill_fraction"] = enough
            if "min_neck_mm" in request:
                # Can a disk of the specified width move within a single saved
                # component between the two contacts? Keep the terminal metal
                # test for annular lands. A drilled centre need not be covered.
                width = request["min_neck_mm"]
                cores = [core for i in common for core in
                         _parts(pieces[i].buffer(-width / 2, quad_segs=32))
                         if not core.is_empty and core.area > 0]
                reach = [_endpoint(request[side], board, k, request["net"], request["layer"], items, cores)
                         for side in ("source", "sink")]
                row["min_neck_mm"] = width
                row["meets_neck_screen"] = bool(set(reach[0]["component_ids"]) & set(reach[1]["component_ids"]))
            if "path_mm" in request:
                points = [_xy(point) for point in request["path_mm"]]
                if (len(points) < 2 or math.dist(points[0], endpoints[0]["position_mm"]) > 1e-6
                        or math.dist(points[-1], endpoints[1]["position_mm"]) > 1e-6):
                    raise ValueError("An explicit pour probe must run between the selected endpoints")
            else:
                points = [endpoint["position_mm"] for endpoint in endpoints]
            if math.dist(points[0], points[-1]) > 1e-9 or len(points) > 2:
                row["probe"] = _probe(pieces, points, "path_mm" in request)
        connections.append(row)
    rows = [value[0] for value in measured.values()]
    unverified = sum(row["status"] not in ("measured", "no_authored_pour") for row in rows)
    summary = dict(fields=len(rows), unverified_fields=unverified,
                   fragmented_fields=sum(row.get("significant_component_count", 0) is not None
                                         and row.get("significant_component_count", 0) > 1 for row in rows),
                   empty_fields=sum(row.get("component_count") == 0 for row in rows),
                   connections_requested=len(connections),
                   connections_continuous=sum(row.get("continuous") is True for row in connections),
                   connections_failed=sum(row.get("continuous") is False
                                          or row.get("meets_neck_screen") is False
                                          or row.get("meets_requested_fill_fraction") is False for row in connections),
                   connections_unverified=sum(row.get("continuous") is None for row in connections))
    lanes = survey(board, k, path, measured, set(loaded) | {q["net"] for q in requests})
    if sheet_profile is not None:
        from .pour_flow import attach_imported

        attach_imported(lanes, sheet_profile, identity, board)
    summary.update(lane_coverage=lanes["coverage"], lane_advisories=len(lanes["advisories"]),
                   lane_electrical_status=lanes["electrical_status"],
                   flow_advisories=sum(len(mode["advisories"]) for mode in lanes.get("fields_by_mode", [])))
    if sha(path) != identity:
        raise ValueError("Board changed during the saved-pour audit")
    return dict(format="cec.pour-fill-report.v1", board_sha256=identity,
                complete=not unverified, summary=summary, fields=rows, connections=connections, power_lanes=lanes,
                within_declared_intent=bool(connections) and not (unverified or summary["connections_failed"]),
                endpoint_coverage="declared" if connections else "unassessed",
                geometry_basis="Actual saved zone fill and native voids; no trace, pad or via bridges added.",
                component_area_review_floor_mm2=1e-6,
                limitations="Local necks and field observations are advisory. No ampacity, thermal or fabrication "
                            "qualification. No electrical source/load is inferred.",
                release_authority=False)


def run(workspace, args, out):
    profile = (json.loads(native_path(args["profile"], workspace).read_text(encoding="utf-8-sig"))
               if "profile" in args else None)
    sheet = native_path(args["sheet_profile"], workspace) if "sheet_profile" in args else None
    result = audit_pour_fill(native_path(args["board"], workspace), args.get("layers"), profile,
                             sheet_profile=sheet)
    destination = out / "pour-fill.json"
    destination.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return dict(board_sha256=result["board_sha256"], complete=result["complete"],
                within_declared_intent=result["within_declared_intent"],
                summary=result["summary"], report=str(destination))
