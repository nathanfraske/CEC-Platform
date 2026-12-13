"""Check nearby return copper at native KiCad signal-via transitions."""

import argparse
from collections import Counter, defaultdict
from functools import lru_cache
from itertools import product
import json
import math
from pathlib import Path
import re

from .paths import sha


COINCIDENCE_MM = 0.000002


def _profile(data, enabled):
    def positive(key, default=None):
        value = data.get(key, default)
        if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{key} must be a finite positive number")
        return value

    refs = data.get("references")
    if not isinstance(refs, dict) or not refs:
        raise ValueError("references must map signal layers to their reference foils")
    mapping = {}
    for layer, items in refs.items():
        if layer not in enabled or not isinstance(items, list) or not items:
            raise ValueError(f"Expected reference foils for an enabled signal layer: {layer}")
        normalized = []
        for item in items:
            item = {"layer": item, "net": "GND"} if isinstance(item, str) else item
            if not isinstance(item, dict) or set(item) != {"layer", "net"}:
                raise ValueError(f"Expected a reference layer and net for {layer}")
            ref, net = item["layer"], item["net"]
            if (not isinstance(ref, str) or ref not in enabled or ref == layer
                    or not isinstance(net, str) or not net):
                raise ValueError(f"Invalid reference foil for {layer}: {item}")
            normalized.append((ref, net))
        mapping[layer] = tuple(dict.fromkeys(normalized))
    distance = positive("max_via_distance_mm")
    window = positive("launch_window_mm", distance)
    launch = positive("min_launch_mm", 0.05)
    if launch > window:
        raise ValueError("min_launch_mm must fit within launch_window_mm")
    return mapping, distance, window, launch, positive("min_contact_mm2", 0.0001)


def _xy(point):
    return (point.x / 1e6, point.y / 1e6)


def _uuid(item):
    if item.GetClass()=="PAD":
        from cec_thermal_terminal_selection import scoped_pad_id
        return scoped_pad_id(item)
    return item.m_Uuid.AsString()


def _post_machined(via, layers):
    operation = getattr(via, "IsBackdrilledOrPostMachined", None)
    return operation is not None and any(operation(layer) for layer in layers)


def _footprint_extent(item):
    # Keep the native box alive when reading its extent. Its vector subobjects
    # are borrowed through SWIG, so an inline GetBoundingBox().GetSize() is unsafe.
    box = item.GetBoundingBox()
    position = item.GetPosition()
    return max(abs(position.x - box.GetLeft()), abs(box.GetRight() - position.x),
               abs(position.y - box.GetTop()), abs(box.GetBottom() - position.y)) / 1e6


def _clip(shape, window):
    from cec_filled_geometry import clip_rectangle

    return clip_rectangle(shape, window.bounds, window, "reference")[0]


class _Plane:
    """Resolve locally connected plane components, including saved fill holes."""

    def __init__(self, filled):
        from shapely.geometry import Polygon

        self.filled = filled
        self.metal = []
        for shell, holes in zip(filled.islands, filled.holes):
            polygon = Polygon(shell.exterior, [hole.exterior for hole in holes.geometries])
            self.metal.append(polygon if polygon.is_valid else None)

    def components(self, window):
        from shapely import union_all
        from .forks import parts

        pieces = []
        for i in self.filled.tree.query(window, predicate="intersects"):
            section = self._section(i, window)
            pieces.extend(piece for piece in parts(section) if piece.geom_type == "Polygon")
        result = parts(union_all(pieces)) if len(pieces) > 1 else pieces
        return sorted(result, key=lambda piece: (piece.bounds, piece.wkb))

    def _section(self, i, window):
        from shapely import union_all

        if self.metal[i] is not None:
            return _clip(self.metal[i], window)
        # An unfractured contour can still contain a hole touching its shell.
        # Subtract those native voids locally instead of repairing the board.
        section = _clip(self.filled.islands[i], window)
        holes = self.filled.holes[i]
        hits = holes.query(section, predicate="intersects")
        return section.difference(union_all(holes.geometries.take(hits))) if len(hits) else section


def _first_backed(arm, components, minimum):
    from shapely.geometry import Point
    from .forks import parts

    found = []
    for index, copper in enumerate(components):
        for overlap in parts(arm.intersection(copper)):
            if overlap.length >= minimum:
                start = min(arm.project(Point(overlap.coords[i])) for i in (0, -1))
                found.append((start, index, overlap.length))
    return min(found, default=None)


def _arms(item, center, window, graph, line_for, via_centers):
    """Follow each actual departure across short fillets to the next branch or barrel."""
    from shapely.geometry import LineString
    from shapely.ops import substring

    cut = line_for(_uuid(item))
    station = cut.project(center)
    offset = cut.distance(center)
    window -= offset
    if window <= COINCIDENCE_MM:
        return
    for edge in (0.0, cut.length):
        if abs(station - edge) <= COINCIDENCE_MM:
            continue
        end = station + math.copysign(min(window, abs(station - edge)), edge - station)
        initial = substring(cut, station, end)
        points = list(initial.coords)
        visited = {_uuid(item)}
        remaining = window - initial.length
        traces = [_uuid(item)]
        while remaining > COINCIDENCE_MM and points[-1] not in via_centers:
            options = [uid for uid in graph[points[-1]] if uid not in visited]
            if len(options) != 1:
                break
            uid = options[0]
            edge_line = line_for(uid)
            if edge_line.coords[0] != points[-1]:
                edge_line = edge_line.reverse()
            section = substring(edge_line, 0, min(remaining, edge_line.length))
            points.extend(list(section.coords)[1:])
            traces.append(uid)
            visited.add(uid)
            remaining -= section.length
        yield LineString(points), traces, offset


def _launch_arms(tracks, point, window, graph, line_for, via_centers):
    # A short fillet and its tail can both touch the same via land. Walk from
    # the nearest contact first and avoid counting the tail as a second launch.
    accounted = set()
    for track in sorted(tracks, key=lambda item: (line_for(_uuid(item)).distance(point), _uuid(item))):
        if _uuid(track) in accounted:
            continue
        for arm, uids, offset in _arms(track, point, window, graph, line_for, via_centers):
            yield arm, uids, offset
            accounted.update(uids)


def _stitch_land(item, layer, k):
    from shapely.geometry import Point
    from cec_pipeline.dense_pack.channels import polyset
    from .forks import buffer

    if not item.IsOnLayer(layer) or not item.FlashLayer(layer):
        return None
    if isinstance(item, k.PCB_VIA):
        drill = item.GetDrillValue()
        diameter = item.GetWidth(layer)
        if not 0 < drill < diameter:
            return None
        center = Point(_xy(item.GetPosition()))
        return buffer(center, diameter / 2e6).difference(buffer(center, drill / 2e6))
    hole = k.SHAPE_POLY_SET()
    if not item.TransformHoleToPolygon(hole, 0, 50, k.ERROR_OUTSIDE):
        return None
    return polyset(item.GetEffectivePolygon(layer)).difference(polyset(hole))


def _terminal_pad_witness(pads, components, center, reach, minimum_area, k):
    """Measure real flashed SMD land over one reference component near a launch.

    This is a pad-field geometry observation, not an invented trace beyond a
    terminal or a package/connector impedance model. Callers must first prove
    direct native via/arm contact with each eligible same-net pad.
    """
    from shapely.geometry import Point
    from cec_pipeline.dense_pack.channels import polyset

    window = Point(center).buffer(reach, quad_segs=48)
    options = []
    for pad, layer in pads:
        if pad.GetAttribute() != k.PAD_ATTRIB_SMD or not pad.FlashLayer(layer):
            continue
        land = polyset(pad.GetEffectivePolygon(layer)).intersection(window)
        for index, component in enumerate(components):
            projected = land.intersection(component)
            area = projected.area
            if area >= minimum_area:
                witness = projected.representative_point()
                options.append((projected.distance(Point(center)), -area, _uuid(pad),
                                dict(component=index, pad_uuid=_uuid(pad),
                                     pad=pad.GetParentFootprint().GetReference()+'.'+pad.GetNumber(),
                                     projected_area_mm2=round(area, 8),
                                     nearest_backing_mm=round(projected.distance(Point(center)), 6),
                                     position_mm=list(witness.coords[0]),
                                     assessment='native_terminal_land_to_saved_reference_fill')))
    return min(options, key=lambda row: row[:3])[3] if options else None


def _nearby_paths(refs, launches, candidates, land_for, minimum):
    """A barrel joins only the same-net filled components its lands overlap."""
    from shapely.geometry import box

    parents = {}

    def root(node):
        while node in parents:
            node = parents[node]
        return node

    witnesses = []
    for distance, uid, net, center, label in candidates:
        contacts = []
        for (layer, ref_net), islands in refs.items():
            if net != ref_net or not islands:
                continue
            land = land_for(uid, layer)
            if land is None:
                continue
            bounds = box(*land.bounds)
            for index, foil in enumerate(islands):
                if foil.intersects(bounds):
                    area = _clip(foil, bounds).intersection(land).area
                    if area >= minimum:
                        contacts.append(((layer, net, index), area))
        if contacts:
            first = contacts[0][0]
            for node, _ in contacts[1:]:
                if root(node) != root(first):
                    parents[root(node)] = root(first)
        witnesses.append({
            "uuid": uid,
            "label": label,
            "position_mm": center,
            "distance_mm": round(distance, 6),
            "contacts": [dict(layer=foil, net=n, component=i, overlap_mm2=round(a, 8))
                         for (foil, n, i), a in contacts],
        })
    connected = bool(launches) and len({root(node) for node in launches}) == 1
    return connected, witnesses


def audit_fence(board_path, profile):
    """Measure grounded stitch spacing along a declared fence path.

    A witness must contact filled copper on both specified foils. Measure one
    connected guard/return component pair so disconnected islands cannot form a
    fictitious continuous fence. The result is geometric, not an EM isolation claim.
    """
    from hashlib import sha256
    from pathlib import Path

    import pcbnew as k
    from shapely.geometry import LineString, Point, box

    import cec_swig_guard
    from cec_hf_channel import FilledPlane

    points = profile["path_mm"]
    line = LineString(points)
    reach, maximum = float(profile["reach_mm"]), float(profile["max_gap_mm"])
    floor = float(profile.get("min_contact_mm2", .0001))
    guard, return_foil = profile["guard_layer"], profile["return_layer"]
    net = profile.get("net", "GND")
    if not line.is_valid or not line.is_simple or line.is_ring or not all(
        math.isfinite(v) and v > 0 for v in (line.length, reach, maximum, floor)
    ) or guard == return_foil:
        raise ValueError("Fence review requires a valid open path, two foils and positive limits")
    cec_swig_guard.pin()
    path = Path(board_path)
    board = k.LoadBoard(str(path))
    window = box(*line.buffer(reach + .7).bounds)
    films = [_Plane(FilledPlane(board, foil, net, k)).components(window) for foil in (guard, return_foil)]
    groups = defaultdict(list)
    for item in board.GetTracks():
        if not isinstance(item, k.PCB_VIA) or item.GetNetname() != net:
            continue
        center = Point(_xy(item.GetPosition()))
        offset = center.distance(line)
        if offset > reach:
            continue
        contacts = []
        for foil, copper in zip((guard, return_foil), films):
            land = _stitch_land(item, board.GetLayerID(foil), k)
            overlaps = [(i, p.intersection(land).area) for i, p in enumerate(copper)] if land is not None else []
            contacts.append([(i, area) for i, area in overlaps if area >= floor])
        for (g, area_g), (r, area_r) in product(*contacts):
            groups[g, r].append(dict(via_uuid=_uuid(item), position_mm=[center.x, center.y],
                                     along_mm=line.project(center), lateral_mm=offset,
                                     guard_overlap_mm2=area_g, return_overlap_mm2=area_r))
    ranked = []
    for component, contacts in groups.items():
        ordered = sorted(contacts, key=lambda v: (v["along_mm"], v["via_uuid"]))
        stations = [0., *(r["along_mm"] for r in ordered), line.length]
        gap = max(b-a for a, b in zip(stations, stations[1:]))
        ranked.append((gap, component, ordered))
    gap, components, witnesses = min(ranked, default=(line.length, None, []))
    return dict(board_sha256=sha256(path.read_bytes()).hexdigest(), guard_layer=guard, return_layer=return_foil,
                net=net, max_gap_mm=gap, max_allowed_mm=maximum, passes=bool(witnesses) and gap <= maximum,
                path_length_mm=line.length, connected_components=components, stitches=witnesses)


def audit_return_paths(board_path, profile):
    """Measure a bounded same-net return through actual saved fill and flashed lands."""
    import pcbnew as k
    import cec_swig_guard

    cec_swig_guard.pin()
    from shapely import STRtree
    from shapely.geometry import Point, box
    from cec_hf_channel import FilledPlane, native_line

    board_hash = sha(board_path)
    board = k.LoadBoard(str(board_path))
    layers = {board.GetLayerName(layer): layer for layer in board.GetEnabledLayers().CuStack()}
    mapping, reach, window, min_launch, min_contact = _profile(profile, layers)
    terminal_reach = profile.get('terminal_pad_reach_mm')
    terminal_area = profile.get('terminal_pad_min_area_mm2')
    if terminal_reach is not None:
        if (type(terminal_reach) not in (int, float) or not math.isfinite(terminal_reach)
                or not 0 < terminal_reach <= window or type(terminal_area) not in (int, float)
                or not math.isfinite(terminal_area) or terminal_area <= 0):
            raise ValueError('Terminal-pad assessment needs positive reach within the launch window and a positive minimum projected area')
    selected = re.compile(profile.get("net_pattern", ".+"))
    references = sorted(set().union(*mapping.values()))
    ref_nets = {net for _, net in references}
    planes, fills = {}, []
    for layer, net in references:
        try:
            plane = FilledPlane(board, layer, net, k)
        except ValueError as error:
            field = dict(layer=layer, net=net, status="unavailable", reason=str(error))
            field.update(getattr(error, "finding", {}))
            fills.append(field)
        else:
            if plane.islands:
                planes[layer, net] = _Plane(plane)
            fills.append(dict(layer=layer, net=net,
                              status="saved" if plane.islands else "no_saved_fill",
                              zones=plane.zone_count, islands=len(plane.islands)))

    graph = defaultdict(lambda: defaultdict(list))
    centers = defaultdict(set)
    items, signals, stitch_ids = {}, [], []
    via_types = (k.PCB_VIA, k.PAD)
    for item in [*board.GetTracks(), *board.GetPads()]:
        net = item.GetNetname()
        uid = _uuid(item)
        if isinstance(item, via_types):
            if net in ref_nets and (
                isinstance(item, k.PCB_VIA)
                or isinstance(item, k.PAD) and item.GetAttribute() == k.PAD_ATTRIB_PTH
            ) and not _post_machined(item, layers.values()):
                items[uid] = item
                stitch_ids.append(uid)
            if net not in ref_nets and selected.search(net) and isinstance(item, k.PCB_VIA):
                signals.append(item)
                centers[net].add(_xy(item.GetPosition()))
        elif selected.search(net) and net not in ref_nets:
            items[uid] = item
            ends = {_xy(item.GetStart()), _xy(item.GetEnd())}
            for endpoint in ends:
                graph[net, item.GetLayer()][endpoint].append(uid)

    @lru_cache(maxsize=None)
    def line_for(uid):
        return native_line(items[uid], k)

    @lru_cache(maxsize=None)
    def land_for(uid, layer):
        return _stitch_land(items[uid], layers[layer], k)

    from .design_returns import anchored_planes, anchor_issue
    board.BuildConnectivity()
    conn = board.GetConnectivity()
    groups = profile.get("groups")
    anchor_checks, group_for, evidence, permitted = [], {}, {}, {}
    if groups is None:
        groups = {"shared": dict(anchors=profile.get("anchors", {}), signals=[])}
    elif "anchors" in profile or not groups:
        raise ValueError("Choose common anchors or named reference groups")
    for name, group in groups.items():
        evidence[name], checks, permitted[name] = anchored_planes(
            board, conn, planes, group["anchors"], layers, min_contact, k)
        anchor_checks.extend(dict(row, group=name) for row in checks)
        for net in group["signals"]:
            if net in group_for:
                raise ValueError("Ambiguous return group for " + net)
            group_for[net] = name

    def reference_group(net):
        if "groups" in profile and net not in group_for:
            raise ValueError("No physical return group for " + net)
        return group_for.get(net, "shared")

    stitch_ids.sort()
    stitch_points = [Point(_xy(items[uid].GetPosition())) for uid in stitch_ids]
    tree = STRtree(stitch_points)
    from cec_pipeline.dense_pack.channels import polyset
    pad_records = defaultdict(list)
    for pad in board.GetPads():
        if pad.GetAttribute() != k.PAD_ATTRIB_SMD or not selected.search(pad.GetNetname()):
            continue
        for lid in layers.values():
            if pad.IsOnLayer(lid) and pad.FlashLayer(lid):
                pad_records[pad.GetNetname(), lid].append((pad, polyset(pad.GetEffectivePolygon(lid))))
    rows = []
    for signal in sorted(signals, key=lambda item: (item.GetNetname(), _xy(item.GetPosition()),
                                                    _uuid(item))):
        net = signal.GetNetname()
        center = _xy(signal.GetPosition())
        point = Point(center)
        tracks = defaultdict(list)
        contact_layers = set()
        for item in conn.GetConnectedTracks(signal):
            if item.GetNetname() == net and not isinstance(item, k.PCB_VIA):
                tracks[item.GetLayer()].append(item)
        contact_layers.update(tracks)
        for pad in conn.GetConnectedPads(signal):
            if pad.GetNetname() == net:
                contact_layers.update(lid for lid in layers.values()
                                      if signal.IsOnLayer(lid) and pad.IsOnLayer(lid)
                                      and pad.FlashLayer(lid))
        if len(contact_layers) < 2:
            continue

        used = [name for name, lid in layers.items() if lid in contact_layers]
        declared = sorted({ref for name in used for ref in mapping.get(name, ())})
        # Include full departure windows and candidate annuli in the local plane clip.
        # Candidate center distance remains governed by the requested review reach.
        nearby = [stitch_ids[int(i)] for i in tree.query(point, predicate="dwithin", distance=reach)]
        allowed = permitted[reference_group(net)]
        nearby = [uid for uid in nearby if items[uid].GetNetname() not in allowed
                  or int(items[uid].this) in allowed[items[uid].GetNetname()]]
        local_halfwidth = max(window, reach) + max(
            (_footprint_extent(items[uid]) for uid in nearby), default=0.0,
        )
        x, y = center
        local = box(x - local_halfwidth, y - local_halfwidth, x + local_halfwidth, y + local_halfwidth)
        copper = {ref: planes[ref].components(local) for ref in declared if ref in planes}
        launches, launch_nodes = [], set()
        for name in used:
            lid = layers[name]
            arms = list(_launch_arms(tracks[lid], point, window, graph[net, lid], line_for,
                                     centers[net]))
            if not arms:
                eligible = []
                signal_land = _stitch_land(signal, lid, k)
                if terminal_reach is not None and signal_land is not None:
                    eligible = [(pad, lid) for pad, land in pad_records[net, lid]
                                if land.intersection(signal_land).area >= min_contact]
                terminal_rows = []
                for ref in mapping.get(name, ()):
                    witness = _terminal_pad_witness(eligible, copper.get(ref, ()), center,
                                                    terminal_reach, terminal_area, k) if eligible else None
                    if witness:
                        launch_nodes.add((*ref, witness['component']))
                        terminal_rows.append(dict(signal_layer=name, reference_layer=ref[0],
                                                  reference_net=ref[1], status='pad_backed',
                                                  track_uuids=[], **witness))
                    else:
                        terminal_rows.append(dict(signal_layer=name, reference_layer=ref[0],
                                                  reference_net=ref[1], status='pad_only_or_no_track_departure'))
                launches.extend(terminal_rows or [dict(signal_layer=name, status='pad_only_or_no_track_departure')])
            for arm, uids, offset in arms:
                for ref in mapping.get(name, ()):
                    witness = _first_backed(arm, copper.get(ref, ()), min_launch)
                    row = dict(signal_layer=name, reference_layer=ref[0], reference_net=ref[1],
                               track_uuids=uids)
                    if witness is None:
                        # Trace-centerline traversal stops at terminal edges or
                        # centers. Do not omit the actual pad's projected metal.
                        end = Point(arm.coords[-1])
                        last_track = line_for(uids[-1]).buffer(items[uids[-1]].GetWidth()/2e6)
                        eligible = [(pad, lid) for pad, land in pad_records[net, lid]
                                    if land.buffer(COINCIDENCE_MM).intersects(end)
                                    and land.intersection(last_track).area >= min_contact]
                        pad_witness = _terminal_pad_witness(eligible, copper.get(ref, ()), center,
                                                          terminal_reach, terminal_area, k) if terminal_reach is not None else None
                        if pad_witness:
                            launch_nodes.add((*ref, pad_witness['component']))
                            row.update(status='pad_backed', **pad_witness)
                        else:
                            row["status"] = "no_saved_fill" if ref not in copper else "no_local_backing"
                    else:
                        start, index, covered = witness
                        launch_nodes.add((*ref, index))
                        row.update(status="backed", component=index,
                                   distance_from_via_mm=round(offset + start, 6),
                                   backed_mm=round(covered, 6), position_mm=arm.interpolate(start).coords[0])
                    launches.append(row)

        candidates = []
        for uid in nearby:
            item = items[uid]
            xy = _xy(item.GetPosition())
            label = (f"{item.GetParentFootprint().GetReference()}.{item.GetNumber()}"
                     if isinstance(item, k.PAD) else uid)
            candidates.append((math.dist(center, xy), uid, item.GetNetname(), xy, label))
        connected, witnesses = _nearby_paths(copper, launch_nodes, sorted(candidates), land_for,
                                             min_contact)
        reasons = []
        if any(name not in mapping for name in used):
            reasons.append("reference_mapping_missing")
        if any(ref not in planes for ref in declared):
            reasons.append("reference_fill_missing")
        if len({ref[1] for ref in declared}) > 1:
            reasons.append("reference_net_transfer")
        if _post_machined(signal, layers.values()):
            reasons.append("signal_barrel_postmachined")
        if any(row["status"] not in ("backed", "pad_backed") for row in launches):
            reasons.append("launch_evidence_missing")
        if len(launch_nodes) > 1 and not connected:
            reasons.append("no_local_copper_path")
        status = reasons[0] if reasons else (
            "shared_reference" if len(launch_nodes) == 1 else "stitched_reference"
        )
        rows.append(dict(net=net, via_uuid=_uuid(signal), position_mm=center, signal_layers=used,
                         status=status, review_reasons=reasons,
                         local_halfwidth_mm=round(local_halfwidth, 6),
                         launches=launches, candidate_stitches=witnesses))

    # Include unchanged signal runs when a reference zone or nearby stitch moves.
    # These are projected centreline gaps, separate from via return connectivity.
    projected = []
    max_gap = profile.get("max_reference_gap_mm", 0.)
    if type(max_gap) not in (float, int) or not math.isfinite(max_gap) or max_gap < 0:
        raise ValueError("max_reference_gap_mm must be finite and nonnegative")
    for uid, item in items.items():
        if isinstance(item, via_types):
            continue
        layer = item.GetLayerName()
        line = line_for(uid)
        for ref in mapping.get(layer, (None,)):
            plane = planes.get(ref)
            if plane is None:
                gaps = [(0., line.length)]
                reason = "reference_fill_missing" if ref else "reference_mapping_missing"
            else:
                gaps = plane.filled.missing(line)
                plane.filled.verify(line, gaps)
                reason = "projected_reference_gap"
            group = reference_group(item.GetNetname())
            anchor = anchor_issue(evidence[group], ref, line)
            projected.append(dict(net=item.GetNetname(), layer=layer, track_uuid=uid,
                reference=ref, return_group=group, length_mm=line.length,
                gaps=[dict(start_mm=a, end_mm=b, length_mm=b-a,
                           at_mm=list(line.interpolate((a+b)/2).coords[0])) for a,b in gaps],
                status=anchor or (reason if plane is None or any(b-a > max_gap+1e-8 for a,b in gaps) else "covered")))
    # Evaluate each declared budget on a net/foil pair. Splitting one
    # continuous unsupported run into segments cannot make the gap disappear.
    total_gap = Counter()
    for row in projected:
        key = row["net"], row["layer"], row["reference"]
        total_gap[key] += sum(gap["length_mm"] for gap in row["gaps"])
    for row in projected:
        row["total_gap_mm"] = total_gap[row["net"], row["layer"], row["reference"]]
        if row["gaps"] and row["status"] == "covered" and row["total_gap_mm"] > max_gap + 1e-8:
            row["status"] = "projected_reference_gap"
    if sha(board_path) != board_hash:
        raise ValueError("Board changed during the return-path audit")
    return dict(
        board_sha256=board_hash,
        profile=dict(references={foil: [dict(layer=r, net=n) for r, n in v] for foil, v in mapping.items()},
                     net_pattern=selected.pattern, max_via_distance_mm=reach, launch_window_mm=window,
                     min_launch_mm=min_launch, min_contact_mm2=min_contact,
                     **(dict(terminal_pad_reach_mm=terminal_reach,
                             terminal_pad_min_area_mm2=terminal_area) if terminal_reach is not None else {})),
        complete=all(field["status"] == "saved" for field in fills),
        reference_fills=fills, anchor_checks=anchor_checks, projected_runs=projected, max_reference_gap_mm=max_gap,
        summary=dict(projected_runs=len(projected),
                     projection_reviews=sum(q["status"] != "covered" for q in projected),
                     selected_signal_vias=len(signals), transitions=len(rows),
                     via_without_distinct_planar_layers=len(signals) - len(rows),
                     by_status=dict(sorted(Counter(row["status"] for row in rows).items())),
                     review_reasons=dict(sorted(Counter(reason for row in rows
                                                       for reason in row["review_reasons"]).items())),
                     terminal_pad_launches=sum(launch['status']=='pad_backed'
                                              for row in rows for launch in row['launches'])),
        limitations=("Saved zone copper and native flashed nearby barrels, clipped to a local window. "
                     "An explicitly profiled pad-field assessment measures actual same-net SMD land "
                     "over saved reference copper; it is not a package or connector impedance model. "
                     "Unassessed pad-only launches, capacitive plane transfers, standalone plated connector "
                     "transitions and post-machined barrels require separate review. Copper contacts "
                     "do not qualify impedance, current distribution or fabricated tolerances."),
        transitions=rows,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.output and args.output.resolve() in (args.board.resolve(), args.profile.resolve()):
        parser.error("--output must differ from the board and profile inputs")
    report = audit_return_paths(args.board, json.loads(args.profile.read_text(encoding="utf-8-sig")))
    result = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.write_text(result, encoding="utf-8")
    else:
        print(result, end="")


if __name__ == "__main__":
    main()
