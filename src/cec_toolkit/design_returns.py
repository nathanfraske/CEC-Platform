"""Verify the saved reference island underneath each run has a return contact."""

from .intent_flow import names, require


def resolve_anchors(required, references, selectors):
    """Compile human selectors into the identities used on the received board."""
    require(
        isinstance(required, dict) and set(required) == references,
        "Declare physical return anchors on every reference net",
    )
    result = {}
    for net, pins in required.items():
        selected = []
        for pin in names(pins, net + ".anchors"):
            rows = selectors.get(pin, ())
            require(
                len(rows) == 1 and rows[0]["net"] == net and rows[0]["layers"],
                f"Missing or ambiguous return anchor {pin} on {net}",
            )
            selected.append(rows[0]["uuid"])
        require(
            len(set(selected)) == len(selected) >= 2,
            f"Return {net} needs at least two distinct endpoint contacts",
        )
        result[net] = selected
    return result


def anchored_planes(board, conn, planes, anchors, layers, min_contact, k):
    """Find continuous filled metal with direct contact to a connected land.

    Use native connectivity from the specified equipment pads. A shared zone
    object, projected overlap or a nearby track cannot certify an island.
    """
    from shapely import STRtree, total_bounds
    from shapely.geometry import box
    from cec_pipeline.dense_pack.channels import polyset
    from cec_thermal_terminal_selection import scoped_pad_id
    from .return_paths import _stitch_land, _post_machined

    pads = {scoped_pad_id(p): p for p in board.GetPads() if p.GetNetname() in anchors}
    result = {}
    checks = []
    allowed = {}
    for net, ids in anchors.items():
        require(
            len(names(ids, net)) >= 2
            and all(i in pads and pads[i].GetNetname() == net for i in ids),
            "Unresolved native reference contacts for " + net,
        )
        base = pads[ids[0]]
        # KiCad exposes vias as PCB_TRACK in GetConnectedItems. Select
        # the typed owners from the board by native address.
        connected = {int(item.this) for item in conn.GetConnectedItems(base)}
        connected.add(int(base.this))
        metal = [
            i
            for i in [*board.GetPads(), *board.GetTracks()]
            if isinstance(i, (k.PAD, k.PCB_VIA))
            and i.GetNetname() == net
            and int(i.this) in connected
        ]
        reached = {scoped_pad_id(i) for i in metal if isinstance(i, k.PAD)}
        absent = sorted(set(ids) - reached)
        allowed[net] = {int(i.this) for i in metal}
        for ref, plane in planes.items():
            layer, rail = ref
            if rail != net:
                continue
            lid = layers[layer]
            window = box(*total_bounds(plane.filled.tree.geometries)).buffer(0.01)
            parts = plane.components(window)
            tree = STRtree(parts)
            witnessed = set()
            for obj in metal:
                if (
                    not obj.IsOnLayer(lid)
                    or not obj.FlashLayer(lid)
                    or _post_machined(obj, layers.values())
                ):
                    continue
                if isinstance(obj, k.PCB_VIA) or obj.HasHole():
                    contact = _stitch_land(obj, lid, k)
                else:
                    contact = polyset(obj.GetEffectivePolygon(lid))
                if contact is None or contact.is_empty:
                    continue
                for index in tree.query(contact, predicate="intersects"):
                    if (
                        index not in witnessed
                        and contact.intersection(parts[index]).area >= min_contact
                    ):
                        witnessed.add(int(index))
            unverified = STRtree([p for i, p in enumerate(parts) if i not in witnessed])
            result[ref] = (absent, unverified)
            checks.append(
                dict(
                    layer=layer,
                    net=net,
                    anchors=ids,
                    disconnected=absent,
                    components=len(parts),
                    witnessed_components=sorted(witnessed),
                )
            )
    return result, checks, allowed


def anchor_issue(evidence, ref, line):
    if ref in evidence:
        missing, unverified = evidence[ref]
        if missing:
            return "reference_anchor_open"
        for index in unverified.query(line, predicate="intersects"):
            if unverified.geometries[index].intersection(line).length > 1e-8:
                return "reference_island_without_anchor"
    return None
