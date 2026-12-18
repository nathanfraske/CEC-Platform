"""Drilled native sheets for large, explicitly bound electrothermal studies.

The native graph and the independent drilled-polygon graph must each bind
every selected pad. Neither graph is allowed to create edges in the other.
"""

from dataclasses import dataclass
import math
import time
import numpy as np
import shapely as sh


@dataclass
class Drill:
    uuid: str
    net: str
    xy: tuple
    span: tuple
    contacts: tuple
    bore: object
    perimeter: float  # mm at the declared nominal diameter, zero for NPTH


def drills(board, layers):
    import pcbnew as k
    from cec_assembly_envelope import polygon_from_native
    from cec_thermal_terminal_selection import scoped_pad_id

    order = list(board.GetEnabledLayers().CuStack())
    seen = set()
    holes = []
    for obj in [*board.GetTracks(), *board.GetPads()]:
        via = isinstance(obj, k.PCB_VIA)
        if not via and not (isinstance(obj, k.PAD) and obj.HasHole()):
            continue
        uid = obj.m_Uuid.AsString() if via else scoped_pad_id(obj)
        if uid in seen:
            raise ValueError("duplicate_drill_identity:" + uid)
        seen.add(uid)
        pt = obj.GetPosition()
        xy = (pt.x / 1e6, pt.y / 1e6)
        if via:
            d = obj.GetDrillValue() / 1e6
            hole = sh.Point(xy).buffer(d / 2 / math.cos(math.pi / 32), quad_segs=8)
            span = tuple(i for i in order if obj.IsOnLayer(i))
            perimeter = math.pi * d
        else:
            p = k.SHAPE_POLY_SET()
            if not obj.TransformHoleToPolygon(p, 0, 1000, k.ERROR_OUTSIDE):
                raise ValueError("invalid_pad_bore:" + uid)
            hole = polygon_from_native(p)
            span = tuple(order)
            a, b = sorted(n / 1e6 for n in obj.GetDrillSize())
            perimeter = math.pi * a + 2 * (b - a) if obj.GetAttribute() == k.PAD_ATTRIB_PTH else 0.0
        if hole.geom_type != "Polygon" or not hole.is_valid or hole.area <= 0 or len(span) < 2:
            raise ValueError("invalid_drill:" + uid)
        flashes = tuple(
            layers[i] for i in span if perimeter and obj.IsOnLayer(i) and obj.FlashLayer(i)
        )
        holes.append(
            Drill(
                uid, obj.GetNetname(), xy, tuple(layers[i] for i in span), flashes, hole, perimeter
            )
        )
    if len(holes) > 10000:
        raise ValueError("drill_inventory_limit")
    return holes


def _pad_shape(pad, lid):
    import pcbnew as k
    from cec_assembly_envelope import polygon_from_native

    p = k.SHAPE_POLY_SET()
    pad.TransformShapeToPolygon(p, lid, 0, 1000, k.ERROR_INSIDE)
    shape = polygon_from_native(p)
    if not shape.is_valid or shape.area <= 0:
        raise ValueError("invalid_contact_land")
    return shape


def pierce(metal, holes, layer, net=None):
    """Subtract all relevant drills, including other nets, unflashed foil and NPTH."""
    selected = [h for h in holes if layer in h.span]
    if not selected:
        return metal, {}
    bores = np.array([h.bore for h in selected], dtype=object)
    sh.prepare(metal)
    hits = sh.intersects(metal, bores)
    keys = {}
    if net is not None:
        live = np.array([h.net == net and layer in h.contacts for h in selected])
        has_ring = sh.contains_properly(metal, bores[live])
        if not has_ring.all():
            i = np.flatnonzero(live)[np.flatnonzero(~has_ring)[0]]
            raise ValueError(f"unproved_drill_ring:{net}:{layer}:{selected[i].uuid}")
        for i in np.flatnonzero(live):
            h = selected[i]
            keys[h.bore.bounds] = h.uuid
        # An unflashed or foreign plated barrel intersecting metal is
        # ambiguous. Do not silently treat it as an insulating hole.
        for i in np.flatnonzero(hits & ~live):
            if selected[i].perimeter:
                raise ValueError(f"unresolved_bore_contact:{net}:{layer}:{selected[i].uuid}")
    if not hits.any():
        return metal, keys
    punches = sh.MultiPolygon(bores[hits].tolist())
    if not punches.is_valid:
        raise ValueError("overlapping_drills:" + layer)
    drilled = metal.difference(punches)
    if not drilled.is_valid:
        raise ValueError("invalid_pierced_metal:" + layer)
    return drilled, keys


def bind(net, plan, metals, holes, layers, domain, check):
    """Label connected components before electrical meshing or contact loading."""
    if "component_by_id" in plan and len(set(plan["component_by_id"].values())) != 1:
        raise ValueError("multiple_native_current_components:" + net)
    pieces = []
    owner = {}
    parent = []

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    lids = {name: lid for lid, name in layers.items()}
    bores = {h.uuid: h.bore for h in holes}
    attached = {}
    terminals = {}
    for side, pads in plan["sides"].items():
        for row in pads:
            if len(row["layers"]) != 1:
                raise ValueError("single_terminal_face_required:" + row["uuid"])
            layer = row["layers"][0]
            geom = _pad_shape(row["native"], lids[layer])
            terminals[row["uuid"]] = (row, side, layer, geom)
    for layer in layers.values():
        check()
        shape = metals.get((net, layer))
        if shape is None:
            if any(h.net == net and layer in h.contacts for h in holes):
                raise ValueError("missing_flashing:" + net + ":" + layer)
            continue
        if not domain.covers(shape):
            shape = shape.intersection(domain)
        shape, ports = pierce(shape, holes, layer, net)
        remaining = set(ports.values())
        for part in sh.get_parts(shape):
            if part.geom_type != "Polygon" or part.area <= 0:
                raise ValueError("unsupported_sheet_geometry:" + net + ":" + layer)
            idx = len(pieces)
            parent.append(idx)
            rings = sh.get_rings(part)[1:]
            contacts = {}
            for j, box in enumerate(sh.bounds(rings)):
                uid = ports.get(tuple(box))
                if uid is None:
                    continue
                if uid not in remaining:
                    raise ValueError("duplicate_bore:" + uid)
                if not sh.Polygon(rings[j]).equals(bores[uid]):
                    raise ValueError("unproved_bore_perimeter:" + uid)
                remaining.remove(uid)
                contacts[j + 1] = uid
                if uid in owner:
                    parent[root(idx)] = root(owner[uid])
                owner[uid] = idx
            lands = {}
            for uid, (row, side, face, geom) in terminals.items():
                if face != layer or not geom.intersects(part):
                    continue
                region = geom.intersection(part)
                if not region.area > 1e-10:
                    continue
                if uid in attached:
                    raise ValueError("split_terminal:" + uid)
                attached[uid] = idx
                lands[uid] = region
            if (
                len(lands) > 1
                and sum(g.area for g in lands.values()) - sh.union_all(list(lands.values())).area
                > 1e-9
            ):
                raise ValueError("overlapping_terminal_lands:" + net + ":" + layer)
            pieces.append((layer, part, contacts, lands))
        if remaining:
            raise ValueError("unmatched_drilled_ring:" + net + ":" + layer + ":" + min(remaining))
    if set(attached) != set(terminals) or not terminals:
        raise ValueError("terminal_metal_missing:" + net)
    ids = {root(i) for i in attached.values()}
    if len(ids) != 1:
        lost = [
            (row["ref"], row["pad"], root(attached[key]))
            for key, (row, _, _, _) in terminals.items()
        ]
        raise ValueError(f"drilled_copper_terminal_open:{net}:{lost}")
    used = [p for i, p in enumerate(pieces) if root(i) in ids]
    info = dict(
        native_items=plan["native_net_items"],
        metal_components=len(pieces),
        active_components=len(used),
        unused_components=len(pieces) - len(used),
        plated_rings=sum(len(p[2]) for p in used),
        selected_pads=[
            dict(uuid=uid, ref=row["ref"], pad=row["pad"], side=side, layer=layer)
            for uid, (row, side, layer, _) in terminals.items()
        ],
        proof="native pad membership and independent flashed, drilled sheet components",
    )
    return used, info


def voltage_taps(board, model, layers, selectors):
    """Locate open-circuit voltage probes without enlarging a current bank."""
    from cec_thermal_terminal_selection import scoped_pad_id

    if len(selectors) > 32 or len(selectors) != len(set(selectors)):
        raise ValueError("expected_up_to_32_unique_tap_pads")
    if not selectors:
        return {}
    pads = {}
    for pad in board.GetPads():
        name = pad.GetParentFootprint().GetReference() + "." + pad.GetNumber()
        if name in selectors:
            pads.setdefault(name, []).append(pad)
    probes = {}
    for name in selectors:
        if len(pads.get(name, ())) != 1:
            raise ValueError("missing_or_ambiguous_voltage_tap:" + name)
        pad = pads[name][0]
        net = pad.GetNetname()
        faces = [i for i in layers if pad.IsOnLayer(i) and pad.FlashLayer(i)]
        if net not in model["sheets"] or len(faces) != 1 or pad.HasHole():
            raise ValueError("single_face_tap_on_loaded_net_required:" + name)
        layer = layers[faces[0]]
        shape, _ = pierce(_pad_shape(pad, faces[0]), model["holes"], layer)
        hits = []
        for j, (face, part, _, _) in enumerate(model["sheets"][net]):
            if face == layer and part.intersects(shape):
                land = part.intersection(shape)
                if land.area > 0:
                    hits.append((j, land))
        if len(hits) != 1 or not math.isclose(hits[0][1].area, shape.area, rel_tol=1e-8):
            raise ValueError("voltage_tap_outside_active_sheet:" + name)
        j, land = hits[0]
        probes.setdefault(net, {}).setdefault(j, {})[name] = (scoped_pad_id(pad), land)
    return probes


def extract(path, scenario, log, *, deadline=None, tap_pads=()):
    import pcbnew as k
    import cec_thermal2d as th
    import cec_thermal_raster_topology as tt
    from cec_thermal_domain import outline_shape, stack
    from cec_thermal_faces import conductors
    from cec_current_binding import resolve

    def check():
        if deadline and time.monotonic() > deadline:
            raise TimeoutError("native_sheet_deadline")

    board = k.LoadBoard(str(path))
    epoch = tt._native_epoch(board)
    layers = th._enabled_std_layers(board, dict(th.STD_CU_LAYERS))
    domain = outline_shape(board)
    oz, gaps, origin = stack(
        path, board, layers, scenario.get("stackup_oz"), scenario.get("dielectric_mm"), th.OZ_M
    )
    if any(v not in ("native", "specified") for v in origin.values()):
        raise ValueError("mesh_requires_full_stack")
    z = th._layer_z_centers({n: oz[n] for n in layers.values()}, gaps)
    amps, requested, _ = resolve(board, scenario["net_currents"], scenario["src_sink_override"])
    if (
        amps != scenario["net_currents"]
        or set(requested) != set(amps)
        or any(a <= 0 for a in amps.values())
    ):
        raise ValueError("exact_native_net_names_and_positive_explicit_contacts_required")
    plans, _ = tt._native_plan(board, amps, requested, layers, tt.LIMITS, deadline or math.inf)
    holes = drills(board, layers)
    log("native", len(holes), "holes", len(plans), "nets")
    arcs = []
    fill_audit = {}
    metal = conductors(board, layers, amps, True, check, arc_evidence=arcs, fill_audit=fill_audit)
    log("loaded sheets", len(metal))
    proof = {}
    sheets = {}
    for net, plan in plans.items():
        sheets[net], proof[net] = bind(net, plan, metal, holes, layers, domain, check)
        log("proved", net, len(sheets[net]), proof[net]["plated_rings"])
    if tt._native_epoch(board) != epoch:
        raise ValueError("native_geometry_changed")
    model = dict(
        sheets=sheets,
        proof=proof,
        holes=holes,
        z=z,
        domain=domain,
        oz=oz,
        gaps=gaps,
        stack_basis=origin,
        arc_envelopes=arcs,
        fill_audit=fill_audit,
        native_epoch=epoch,
        metal=metal,
    )
    model["probes"] = voltage_taps(board, model, layers, tap_pads)
    return model


def heat_geometry(path, model, component_power, log, *, deadline=None):
    """Actual thermal conductors. Keep passive planes even when no DC is requested."""
    import pcbnew as k
    import cec_thermal2d as th
    import cec_thermal_raster_topology as tt
    from cec_thermal_faces import conductors

    def check():
        if deadline and time.monotonic() > deadline:
            raise TimeoutError("thermal_geometry_deadline")

    board = k.LoadBoard(str(path))
    if tt._native_epoch(board) != model["native_epoch"]:
        raise ValueError("different_thermal_board")
    layers = th._enabled_std_layers(board, dict(th.STD_CU_LAYERS))
    all_nets = {
        obj.GetNetname()
        for seq in (board.GetTracks(), board.GetPads(), board.Zones())
        for obj in seq
    }
    inactive = all_nets - set(model["sheets"])
    audit = {layer: row.copy() for layer, row in model["fill_audit"].items()}
    metal = conductors(
        board, layers, inactive, True, check, arc_evidence=model["arc_envelopes"], fill_audit=audit
    )
    metal.update(model["metal"])
    log("passive and active", len(metal), "fields")
    foils = {}
    for layer in model["z"]:
        check()
        pieces = [g for (net, name), g in metal.items() if name == layer]
        merged = sh.union_all(pieces)
        overlap = sum(g.area for g in pieces) - merged.area
        if overlap > 1e-7:
            raise ValueError(f"cross_net_copper_overlap:{layer}:{overlap}")
        if not model["domain"].covers(merged):
            merged = merged.intersection(model["domain"])
        foil, _ = pierce(merged, model["holes"], layer)
        foils[layer] = foil
        log("heat", layer, round(foil.area, 3), sh.get_num_coordinates(foil))
    sources = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if ref not in component_power:
            continue
        lid = fp.GetLayer()
        if ref in sources or lid not in layers:
            raise ValueError("ambiguous_heat_source:" + ref)
        layer = layers[lid]
        shapes = [_pad_shape(p, lid) for p in fp.Pads() if p.IsOnLayer(lid) and p.FlashLayer(lid)]
        source = sh.union_all(shapes).intersection(foils[layer])
        if source.area <= 0:
            raise ValueError("uncovered_heat_source:" + ref)
        sources[ref] = (layer, source)
    if set(sources) != set(component_power):
        raise ValueError("missing_heat_source")
    if tt._native_epoch(board) != model["native_epoch"]:
        raise ValueError("changed_thermal_geometry")
    model["all_fill_audit"] = audit
    return foils, sources
