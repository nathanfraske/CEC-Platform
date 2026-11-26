"""Inspect native geometry and identify explicit edit selections by UUID."""

import json
from collections import Counter

from .paths import native_path, sha


def select(workspace, args, out):
    import pcbnew as k
    import cec_swig_guard

    cec_swig_guard.pin()
    source = native_path(args["board"], workspace)
    board = k.LoadBoard(str(source))
    kinds = set(args.get("kinds", ()))
    nets = set(args.get("nets", ()))
    refs = set(args.get("references", ()))
    supported = {"footprint", "pad", "track", "arc", "via", "zone", "drawing", "group"}
    if kinds - supported:
        raise ValueError(f"Unknown object kinds: {sorted(kinds - supported)}")
    rows = []

    def add(kind, obj, **fields):
        if kinds and kind not in kinds or refs and fields.get("reference") not in refs:
            return
        if nets and fields.get("net") not in nets:
            return
        rows.append(dict(kind=kind, uuid=obj.m_Uuid.AsString(), **fields))

    def xy(point):
        return [point.x, point.y]

    for fp in board.GetFootprints():
        reference = fp.GetReference()
        add(
            "footprint",
            fp,
            reference=reference,
            layer=fp.GetLayerName(),
            at_nm=xy(fp.GetPosition()),
            rotation_deg=fp.GetOrientationDegrees(),
        )
        for pad in fp.Pads():
            add(
                "pad",
                pad,
                reference=reference,
                pin=pad.GetNumber(),
                net=pad.GetNetname(),
                at_nm=xy(pad.GetPosition()),
            )
    for item in board.GetTracks():
        if isinstance(item, k.PCB_VIA):
            add(
                "via",
                item,
                net=item.GetNetname(),
                at_nm=xy(item.GetPosition()),
                layers=[
                    board.GetLayerName(item.TopLayer()),
                    board.GetLayerName(item.BottomLayer()),
                ],
            )
        else:
            arc = isinstance(item, k.PCB_ARC)
            add(
                "arc" if arc else "track",
                item,
                net=item.GetNetname(),
                layer=item.GetLayerName(),
                start_nm=xy(item.GetStart()),
                end_nm=xy(item.GetEnd()),
                width_nm=item.GetWidth(),
                **({"mid_nm": xy(item.GetMid())} if arc else {}),
            )
    for zone in board.Zones():
        add(
            "zone",
            zone,
            net=zone.GetNetname(),
            name=zone.GetZoneName(),
            layers=[board.GetLayerName(i) for i in zone.GetLayerSet().CuStack()],
        )
    for graphic in board.GetDrawings():
        add("drawing", graphic, layer=graphic.GetLayerName(), native_class=graphic.GetClass())
    for group in board.Groups():
        add(
            "group",
            group,
            name=group.GetName(),
            members=sorted(i.m_Uuid.AsString() for i in group.GetItems()),
        )
    rows.sort(key=lambda row: (row["kind"], row["uuid"]))
    path = out / "objects.json"
    tag = sha(source)
    path.write_text(json.dumps(dict(board_sha256=tag, objects=rows), indent=2) + "\n")
    return dict(
        board_sha256=tag,
        total=len(rows),
        counts=dict(Counter(q["kind"] for q in rows)),
        sample=rows[: args.get("limit", 5)],
        report=str(path),
    )
