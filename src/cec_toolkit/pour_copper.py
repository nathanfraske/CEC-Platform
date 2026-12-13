"""Audit redundant route strokes and apparent islands on saved copper foils."""

from collections import Counter, defaultdict

from .paths import sha


def _inventory(k, board, layer, nets):
    from cec_bga_breakout import footprint_geometry
    from .junction_repair import copper_shape
    from .return_paths import _stitch_land

    copper = defaultdict(list)
    tracks = []
    for item in board.GetTracks():
        if item.GetNetname() not in nets or not item.IsOnLayer(layer):
            continue
        if isinstance(item, k.PCB_VIA):
            role, shape = "via", _stitch_land(item, layer, k)
        else:
            role, shape = "track", copper_shape(item, layer, k)
            tracks.append((item, shape))
        if shape is not None and not shape.is_empty:
            copper[item.GetNetname()].append((item, role, shape))
    for pad in board.GetPads():
        if pad.GetNetname() not in nets or not pad.IsOnLayer(layer) or not pad.FlashLayer(layer):
            continue
        if pad.GetAttribute() == k.PAD_ATTRIB_NPTH:
            continue
        shape = _stitch_land(pad, layer, k) if pad.HasHole() else footprint_geometry(pad, layer, set())
        if shape is not None and not shape.is_empty:
            copper[pad.GetNetname()].append((pad, "pad", shape))
    for drawing in board.GetDrawings():
        if (not drawing.IsOnLayer(layer) or not hasattr(drawing, "GetNetname")
                or drawing.GetNetname() not in nets):
            continue
        shape = footprint_geometry(drawing, layer, set())
        if not shape.is_empty:
            copper[drawing.GetNetname()].append((drawing, "graphic", shape))
    return copper, tracks


def _foil(k, board, name):
    from shapely import STRtree, box
    from cec_hf_channel import FilledPlane
    from cec_filled_geometry import InvalidNativeFill
    from .return_paths import _Plane, _uuid

    layer = board.GetLayerID(name)
    nets = {
        zone.GetNetname() for zone in board.Zones()
        if not zone.GetIsRuleArea() and zone.IsOnLayer(layer) and zone.GetNetCode() > 0
    }
    copper, tracks = _inventory(k, board, layer, nets)
    planes, unavailable = {}, []
    for net in sorted(nets):
        try:
            planes[net] = _Plane(FilledPlane(board, name, net, k))
        except InvalidNativeFill as exc:
            # A fragment elsewhere on the same net and foil could still be
            # connected through this zone. Withhold the entire field.
            unavailable.append(dict(exc.finding, status="unverified_geometry"))
    trees = {
        net: STRtree([shape for _, _, shape in entries]) for net, entries in copper.items()
    }
    backed = []
    for track, shape in tracks:
        if shape.is_empty or track.GetNetname() not in planes:
            continue
        net = track.GetNetname()
        # Union only the physically touching filled polygons. Holes and
        # thermal gaps remain voids. A centreline hit alone is insufficient.
        local = planes[net].components(shape.envelope.buffer(0.005))
        if any(piece.covers(shape) for piece in local):
            backed.append(dict(
                uuid=_uuid(track), net=net, bounds_mm=shape.bounds,
                width_mm=track.GetWidth() / 1e6, length_mm=track.GetLength() / 1e6,
                locked=track.IsLocked(), grouped=bool(track.GetParentGroup()),
                has_solder_mask=track.HasSolderMask(),
            ))

    fragments = []
    for net, plane in planes.items():
        if not plane.filled.islands:
            continue
        bounds = [poly.bounds for poly in plane.filled.islands]
        window = box(min(b[0] for b in bounds), min(b[1] for b in bounds),
                     max(b[2] for b in bounds), max(b[3] for b in bounds))
        for piece in plane.components(window):
            attachments = []
            candidates = trees[net].query(piece, predicate="intersects") if net in trees else ()
            for index in candidates:
                item, role, shape = copper[net][index]
                if piece.intersection(shape).area > 1e-8:
                    attachments.append(dict(uuid=_uuid(item), kind=role))
            fragments.append(dict(
                net=net, bounds_mm=piece.bounds, area_mm2=piece.area,
                attachments=sorted(attachments, key=lambda item: item["uuid"]),
                requires_review=not attachments,
            ))

    return dict(
        unverified_fields=unavailable,
        tracks_covered=sorted(backed, key=lambda row: (row["net"], row["uuid"])),
        filled_components=fragments,
        attachment_kinds=dict(Counter(a["kind"] for p in fragments for a in p["attachments"])),
    )


def audit_pour_copper(path, layers):
    """Observe filled copper. Use refill and native receiving before retiring tracks."""
    import pcbnew as k
    from cec_swig_guard import pin

    pin()
    identity = sha(path)
    board = k.LoadBoard(str(path))
    valid = {board.GetLayerName(layer) for layer in board.GetEnabledLayers().CuStack()}
    if not layers or len(set(layers)) != len(layers) or not set(layers) <= valid:
        raise ValueError("Select distinct enabled copper layers by KiCad name")
    reports = {name: _foil(k, board, name) for name in layers}
    if sha(path) != identity:
        raise ValueError("Board changed while measuring saved copper")
    summary = {
        name: dict(
            unverified_fields=len(report["unverified_fields"]),
            covered_tracks=len(report["tracks_covered"]),
            filled_components=len(report["filled_components"]),
            components_without_contacts=sum(p["requires_review"] for p in report["filled_components"]),
        )
        for name, report in reports.items()
    }
    complete = not any(report["unverified_fields"] for report in reports.values())
    return dict(board_sha256=identity, layers=reports, summary=summary, complete=complete)
