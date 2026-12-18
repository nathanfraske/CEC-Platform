"""Bounded native-terminal/raster parity preflight for a thermal field screen.

This never edits copper or adds graph edges.  A finer, otherwise identical mesh
may recover a lost native contact.  Native component membership is used only to
detect disagreement, never to authorize a local shortcut or certify conductance.
Mesh convergence, package/contact temperatures and operating-scenario coherence
remain separate, unqualified evidence.
"""
from __future__ import annotations

import math
import hashlib
import json
import time

import numpy as np
from scipy.ndimage import label


LIMITS = dict(max_attempts=3, min_pitch_mm=0.05, max_grid_cells=600_000,
              max_net_nodes=1_500_000, max_total_nodes=5_000_000,
              max_estimated_bytes=2 * 1024 ** 3, max_native_items=50_000,
              max_terminal_pads=4096, max_contact_pairs=4096,
              max_drills=10_000, preflight_seconds=30.0)


class PreflightRefusal(RuntimeError):
    def __init__(self, reason, *, evidence=None):
        super().__init__(reason)
        self.evidence = evidence


def _json_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


def make_receipt(board, report, *, parameters):
    """Close one actual completed topology observation for a later solve leaf."""
    import cec_force_current as force
    if report.get('complete') is not True or report.get('native_board_sha256') != _native_epoch(board):
        raise PreflightRefusal('complete_same_native_epoch_topology_required')
    payload = dict(schema=1, native_board_sha256=report['native_board_sha256'],
                   parameters=parameters, topology=report, observer_scripts=force._code_identity())
    return dict(payload, receipt_sha256=_json_digest(payload))


def receive_receipt(board, receipt, *, parameters, deadline=None):
    """Receive a scalar work-unit receipt; rederive native terminal identities.

    The enclosing worker ledger owns provenance and saved-family identity.
    This layer additionally closes the current source/code/parameter epoch,
    exact native terminal denominator and every unchanged hard work bound.
    No geometry object, cached raster mask or electrical edge is received.
    """
    import cec_force_current as force
    _check(deadline)
    payload = {key: value for key, value in receipt.items() if key != 'receipt_sha256'}
    if (type(receipt.get('schema')) is not int or receipt['schema'] != 1
            or receipt.get('receipt_sha256') != _json_digest(payload)
            or receipt.get('observer_scripts') != force._code_identity()
            or receipt.get('native_board_sha256') != _native_epoch(board)
            or _json_digest(receipt.get('parameters')) != _json_digest(parameters)):
        raise PreflightRefusal('thermal_topology_receipt_epoch_or_parameters_changed')
    report = receipt['topology']
    bounds = _limits(report['limits'])
    if (report.get('complete') is not True or report.get('native_identity_verified') is not True
            or report.get('native_board_sha256') != receipt['native_board_sha256']
            or report.get('refinement_changed_copper') is not False
            or report.get('added_graph_shortcuts') is not False
            or not 0 < report['selected_pitch_mm'] <= report['requested_pitch_mm']
            or report['selected_pitch_mm'] < bounds['min_pitch_mm']
            or not 1 <= len(report['attempts']) <= bounds['max_attempts']):
        raise PreflightRefusal('complete_bounded_native_topology_receipt_required')
    final = report['attempts'][-1]
    if (final['pitch_mm'] != report['selected_pitch_mm'] or final['mismatched_nets']
            or final['grid_cells'] > bounds['max_grid_cells']
            or final['estimated_working_bytes'] > bounds['max_estimated_bytes']):
        raise PreflightRefusal('thermal_topology_receipt_final_mesh_incomplete')
    import cec_thermal2d as thermal
    stds = thermal._enabled_std_layers(board, dict(thermal.STD_CU_LAYERS))
    plans, legacy = _native_plan(board, parameters['currents'], parameters['overrides'],
                                 stds, bounds, deadline)
    if set(final['nets']) != set(plans) or report['legacy_unverified_nets'] != legacy:
        raise PreflightRefusal('thermal_topology_receipt_native_denominator_changed')
    for net, plan in plans.items():
        row = final['nets'][net]
        expected = {(side, p['uuid'], p['ref'], p['pad'], tuple(p['layers']),
                     tuple(p['unflashed_layers']), plan['component_by_id'][p['uuid']])
                    for side in ('src', 'sink') for p in plan['sides'][side]}
        actual = {(p['side'], p['uuid'], p['ref'], p['pad'], tuple(p['layers']),
                   tuple(p.get('unflashed_layers', ())), p['native_component'])
                  for p in row['terminals']}
        if (expected != actual or len(actual) != len(row['terminals'])
                or row.get('raster_terminal_complete') is not True
                or row.get('raster_merges_native_components') is not False):
            raise PreflightRefusal('thermal_topology_receipt_terminal_identity_or_parity_changed:' + net)
    _check(deadline)
    return dict(report, exact_scalar_receipt_received=True,
                native_terminal_identity_rederived=True, received_geometry_objects=False)


def _check(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise PreflightRefusal("topology_preflight_deadline")


def _limits(overrides):
    values = dict(LIMITS)
    for key, value in (overrides or {}).items():
        if key not in values or not math.isfinite(float(value)) or value <= 0:
            raise ValueError("invalid thermal topology limit: " + str(key))
        # Callers may tighten work bounds, never silently remove them.
        if ((key == 'min_pitch_mm' and value < values[key]) or
                (key != 'min_pitch_mm' and value > values[key])):
            raise ValueError("thermal topology limit exceeds hard bound: " + key)
        if isinstance(values[key], int) and int(value) != value:
            raise ValueError("thermal topology integer limit required: " + key)
        values[key] = value
    return values


def _uid(item):
    return str(item.m_Uuid.AsString())


def _native_epoch(board):
    """Exact in-memory native serialization; no save or label normalization."""
    import pcbnew
    formatter = pcbnew.STRING_FORMATTER()
    writer = pcbnew.PCB_IO_KICAD_SEXPR()
    writer.FormatBoardToFormatter(formatter, board)
    return hashlib.sha256(formatter.GetString().encode()).hexdigest()


def _native_plan(board, currents, overrides, stds, limits, deadline):
    """Bind every declared physical pad, not merely one convenient pair."""
    wanted = {n for n, amps in currents.items() if amps > 0}
    native_items = list(board.GetTracks()) + list(board.Zones())
    native_items += [p for fp in board.GetFootprints() for p in fp.Pads()]
    if len(native_items) > limits['max_native_items']:
        raise PreflightRefusal('topology_native_item_limit')
    # BOARD.BuildConnectivity()/CONNECTIVITY_DATA.Build() may propagate a pad's
    # net onto an intersecting foreign track. A diagnostic must not rewrite the
    # very conductor identity it is checking. Incremental native inventory
    # supports GetConnectedItems without that net-propagation pass.
    import pcbnew
    conn = pcbnew.CONNECTIVITY_DATA()
    for index, item in enumerate(list(board.GetFootprints()) +
                                 list(board.GetTracks()) + list(board.Zones())):
        if index % 512 == 0:
            _check(deadline)
        conn.Add(item)
    _check(deadline)
    from collections import Counter
    counts = Counter(item.GetNetname() for item in native_items
                     if item.GetClass() != "ZONE" or not item.GetIsRuleArea())
    by_net = {}
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            net = str(pad.GetNetname())
            if net in wanted:
                by_net.setdefault(net, []).append(pad)
    plans, legacy = {}, []
    for net in sorted(wanted):
        _check(deadline)
        ov = (overrides or {}).get(net)
        if ov is None:
            # Run the very same selector on physical references, then require
            # full native bank verification before any automatic injection.
            from cec_thermal2d import _default_src_sink
            refs = {}
            for pad in by_net.get(net, ()):
                ref = str(pad.GetParentFootprint().GetReference())
                refs[ref] = [ref]
            sources, sinks = _default_src_sink(net, {net: refs})
            if not sources or not sinks:
                raise PreflightRefusal('automatic_terminal_bank_unresolved:' + net)
            selected = set(sources + sinks)
            if sum(fp.GetReference() in selected for fp in board.GetFootprints()) != len(selected):
                raise PreflightRefusal('automatic_terminal_bank_ambiguous:' + net)
            ov = dict(refs_src=sources, refs_sink=sinks)
        if not isinstance(ov, dict):
            raise PreflightRefusal('native_terminal_bank_required:' + net)
        sides = {}
        for side in ('src', 'sink'):
            refs = set(ov.get('refs_' + side) or ())
            allowed = ov.get('source_layers' if side == 'src' else 'sink_layers')
            allowed = None if allowed is None else set(allowed)
            from cec_thermal_terminal_selection import pads as select_pads
            selector_key='source_pad_uuids' if side=='src' else 'sink_pad_uuids'
            if selector_key in ov and ov[selector_key] is None:
                raise PreflightRefusal('native_terminal_empty_explicit_pad_scope:' + net)
            try:
                rows=select_pads(board,net,refs,stds,allowed_layers=allowed,
                    pad_uuids=ov.get(selector_key),deadline=deadline,
                    max_pads=limits['max_terminal_pads'])
            except ValueError as exc:
                raise PreflightRefusal('native_terminal_face_unresolved:' + net + ':' + str(exc)) from exc
            sides[side] = rows
        rows = sides['src'] + sides['sink']
        if len(rows) > limits['max_terminal_pads']:
            raise PreflightRefusal('topology_terminal_limit:' + net)
        source_ids = {r['uuid'] for r in sides['src']}
        sink_ids = {r['uuid'] for r in sides['sink']}
        if source_ids & sink_ids:
            raise PreflightRefusal('native_source_sink_pad_overlap:' + net)
        component_by_id = {}
        # Use the actual selected native pads. Library pad UUIDs can repeat
        # on different footprints and must never join disconnected banks.
        native_ids = {int(r['native'].this): r['uuid'] for r in rows}
        for row in rows:
            _check(deadline)
            if row['uuid'] in component_by_id:
                continue
            members = {native_ids[int(it.this)] for it in conn.GetConnectedItems(row['native'])
                       if int(it.this) in native_ids}
            members.add(row['uuid'])
            if not (members & source_ids) or not (members & sink_ids):
                raise PreflightRefusal('native_terminal_disconnected:' + net)
            component = min(members & (source_ids | sink_ids))
            for member in members & (source_ids | sink_ids):
                component_by_id[member] = component
        plans[net] = dict(sides=sides, component_by_id=component_by_id, native_net_items=counts[net])
    return plans, legacy


def _component_labels(masks, vertical, grid, deadline, faces=None):
    """The solver's four-neighbor graph and real positive barrel links only."""
    parent, labels = [], {}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def join(a, b):
        a, b = find(a), find(b)
        if a != b:
            parent[b] = a

    for std, mask in masks.items():
        _check(deadline)
        if faces and std in faces:
            from cec_thermal_faces import components
            values, count = components(mask, faces[std])
        else:
            values, count = label(mask)  # default is 4-neighbor, never 8-neighbor
        offset = len(parent)
        parent.extend(range(offset, offset + count))
        labels[std] = np.where(values, values - 1 + offset, -1)
    for index, (cell, barrels) in enumerate(vertical.items()):
        if index % 512 == 0:
            _check(deadline)
        y, x = divmod(cell, grid.nx)
        if not (0 <= y < grid.ny and 0 <= x < grid.nx):
            raise PreflightRefusal('invalid_native_barrel_cell')
        for barrel in barrels:
            if (not math.isfinite(float(barrel.get('drill_mm', 0))) or
                    float(barrel.get('drill_mm', 0)) <= 0 or
                    not math.isfinite(float(barrel.get('conductance_fraction', 1))) or
                    float(barrel.get('conductance_fraction', 1)) <= 0):
                raise PreflightRefusal('unsupported_native_barrel')
            here = [std for std in barrel['span']
                    if std in labels and labels[std][y, x] >= 0]
            for std in here[1:]:
                join(int(labels[here[0]][y, x]), int(labels[std][y, x]))
    roots = np.array([find(i) for i in range(len(parent))], dtype=np.int64)
    for std, values in labels.items():
        _check(deadline)
        occupied = values >= 0
        values[occupied] = roots[values[occupied]]
    return labels


def _geometry_pairs(board, th):
    enabled = th._enabled_std_layers(board, dict(th.STD_CU_LAYERS))
    pairs = set()
    for item in list(board.GetTracks()) + list(board.Zones()):
        net = str(item.GetNetname())
        if not net:
            continue
        layers = (item.GetLayerSet().Seq() if hasattr(item, 'GetLayerSet')
                  else [item.GetLayer()])
        pairs.update((net, enabled[lid]) for lid in layers if lid in enabled)
    for fp in board.GetFootprints():
        for p in fp.Pads():
            if p.GetNetname():
                layers = {enabled[lid] for lid in p.GetLayerSet().Seq() if lid in enabled}
                # Reserve the full nominal layer set even for trimmed lands.
                pairs.update((str(p.GetNetname()), std) for std in (layers or set(enabled.values())))
    # _zone_polys also represents unnamed zones and any saved filled known
    # layer. Count those conservatively; the estimator cannot omit material
    # which the unchanged thermal raster will process.
    all_layers = dict(th.STD_CU_LAYERS)
    for zone in board.Zones():
        pairs.update((str(zone.GetNetname()), all_layers[lid])
                     for lid in zone.GetLayerSet().Seq() if lid in all_layers)
    return pairs


def _working_memory_reservation(grid, pairs, currents, enabled_layers, limits):
    """Bound the streaming implementation, not the removed dense-all-net cache.

    All geometry is counted. Inactive pairs retain lossless packed occupancy;
    active pairs retain their masks/float widths. Reserve whole-grid scratch
    separately (rasterizer temporaries and one net's unpacked layer masks), plus
    global fields/overlays and the largest electrical/temperature graph. These
    are deliberately conservative reservations, not measured peak RSS.
    """
    active = {(n, layer) for n, layer in pairs if currents.get(n, 0) > 0}
    inactive = pairs - active
    active_layers = {}
    for net, layer in active:
        active_layers.setdefault(net, set()).add(layer)
    largest_graph_layers = max([1] + [len(v) for v in active_layers.values()])
    all_layers = len({layer for _, layer in pairs} | set(enabled_layers))
    pieces = dict(
        global_field_and_overlay_bytes=grid.n * (128 + all_layers),
        active_dense_electrical_bytes=grid.n * 20 * len(active),
        inactive_packed_occupancy_bytes=((grid.n + 7) // 8) * len(inactive),
        stream_temporary_bytes=grid.n * (128 + all_layers),
        graph_workspace_bytes=min(grid.n * largest_graph_layers,
                                  limits['max_net_nodes']) * 400,
        geometry_pair_metadata_bytes=len(pairs) * 512)
    return dict(model='all_copper_streaming_v1', geometry_pairs=len(pairs),
        active_dense_pairs=len(active), inactive_packed_pairs=len(inactive),
        largest_graph_layers=largest_graph_layers, **pieces,
        total_bytes=sum(pieces.values()))


def _plane_terminal_witness(board, net, plan, limits, deadline, metal):
    """Bound plane work by drilled geometry, independent of Kelvin cut pairs.

    This positive-path test only authorizes another raster attempt. Retain
    all explicit terminal, foreign drill and native topology guards.
    """
    import shapely as sh
    import cec_thermal2d as th
    from cec_thermal_domain import outline_shape
    from cec_thermal_planes import drills, bind

    def check():
        _check(deadline)

    try:
        layers = th._enabled_std_layers(board, dict(th.STD_CU_LAYERS))
        if plan["native_net_items"] > limits["max_native_items"]:
            raise ValueError("plane_item_budget")
        holes = drills(board, layers)
        if len(holes) > limits["max_drills"]:
            raise ValueError("plane_drill_budget")
        lower = {}
        vertices = 0
        for key, shape in metal.items():
            if key[0] != net:
                continue
            check()
            vertices += int(sh.get_num_coordinates(shape))
            if vertices > 2000000:
                raise ValueError("plane_vertex_budget")
            # A two-nanometre inward guard on the inscribed metal can
            # remove positive witnesses, never grant a bridge across a gap.
            guarded = shape.buffer(-2e-6, quad_segs=4)
            if guarded.is_empty or not guarded.is_valid or not shape.covers(guarded):
                raise ValueError("uncertified_inward_envelope:" + key[1])
            lower[key] = guarded
        _, evidence = bind(net, plan, lower, holes, layers, outline_shape(board), check)
        check()
        return dict(kind="drilled_plane_terminal_connectivity", net=net,
                    geometry_only=True, conductance_or_ampacity_qualified=False,
                    complete_drill_inventory_count=len(holes), guard_nm=2,
                    vertices=vertices, proof=evidence)
    except (ValueError, sh.errors.GEOSException) as exc:
        raise PreflightRefusal("physical_terminal_connectivity_unproved:" + net + ":" + str(exc)) from exc


def _use_plane_witness(plan, metal):
    import cec_kelvin_copper_cut as copper

    # A tightened per-net budget must not itself enable the plane fallback.
    return (metal is not None and copper.MAX_NET_ITEMS >= copper.DEFAULT_MAX_NET_ITEMS
            and plan.get("native_net_items", 0) > copper.MAX_NET_ITEMS)


def _physical_terminal_witness(board, net, plan, limits, deadline, metal=None):
    """Prove a real positive-material path before general mesh refinement.

    Reuse the native conservative polygon/drill model without a shunt cut.
    Its LOWER model must connect every actual declared terminal. This cannot
    turn a native logical custom-pad island union, point contact, foreign net
    bridge, unmodeled barrel or real hole into conducting material. Additional
    copper graphics cannot invalidate a positive existence proof; they are
    conservatively omitted, with clearance owned by independent native DRC.
    The returned proof only authorizes retrying the unchanged rasterizer.
    """
    import cec_kelvin_copper_cut as copper

    # Large plane banks use the complete sheet inventory already built by
    # select_grid. Never raise the independent two-sided Kelvin cut budgets.
    if _use_plane_witness(plan, metal):
        return _plane_terminal_witness(board, net, plan, limits, deadline, metal)

    work = copper._Work(deadline)
    work.scan_limit = min(copper.MAX_BOARD_ITEMS, limits['max_native_items'])
    pads, tracks, zones = [], [], []
    count = 0
    for fp in board.GetFootprints():
        count += 1
        for pad in fp.Pads():
            work.tick()
            pads.append(pad)
            count += 1
            if count > work.scan_limit:
                raise PreflightRefusal('physical_terminal_inventory_limit:' + net)
    for collection, target in ((board.GetTracks(), tracks), (board.Zones(), zones)):
        for item in collection:
            work.tick()
            count += 1
            if count > work.scan_limit:
                raise PreflightRefusal('physical_terminal_inventory_limit:' + net)
            if item.GetClass() != 'ZONE' or not item.GetIsRuleArea():
                target.append(item)
    enabled = tuple(board.GetEnabledLayers().CuStack())
    if not enabled or len(enabled) > 64:
        raise PreflightRefusal('physical_terminal_invalid_copper_stack:' + net)
    items = [item for item in [*pads, *tracks] if str(item.GetNetname()) == net]
    own_zones = [zone for zone in zones if str(zone.GetNetname()) == net]
    if len(items) + len(own_zones) > copper.MAX_NET_ITEMS:
        from collections import Counter
        raise PreflightRefusal('physical_terminal_net_item_limit:' + net, evidence=dict(
            net=net, item_limit=copper.MAX_NET_ITEMS, items=len(items)+len(own_zones),
            by_kind=dict(Counter(o.GetClass() for o in [*items, *own_zones])),
            terminal_uuids=sorted({r['uuid'] for side in plan['sides'].values() for r in side})))
    keys = [copper._key(item) for item in [*items, *own_zones]]
    if len(keys) != len(set(keys)):
        raise PreflightRefusal('physical_terminal_ambiguous_conductor_identity:' + net)
    terminals = {}
    for side in ('src', 'sink'):
        for row in plan['sides'][side]:
            terminals[row['uuid']] = row['native']
    if not terminals or len(terminals) > limits['max_terminal_pads']:
        raise PreflightRefusal('physical_terminal_inventory_required:' + net)
    try:
        drilled = {}
        for item in [*pads, *tracks]:
            work.tick()
            if copper._simple_drill(item, enabled):
                key = copper._key(item)
                if key in drilled:
                    raise copper.Unknown('ambiguous_physical_drill_identity')
                drilled[key] = item
        if len(drilled) > limits['max_drills']:
            raise copper.Unknown('physical_terminal_drill_limit')
        scanned = len(drilled)
        drilled = copper._local_drills(items, own_zones, drilled, enabled, work)
        source = next(iter(terminals.values()))
        proof = copper._model(items, drilled, own_zones, enabled, source, source,
                              list(terminals.values()), False, work, cut_enabled=False)
        copper._validate_linear_epochs(work)
        expected = {copper._key(item) for item in terminals.values()}
        import json
        reached = {json.dumps(item, sort_keys=True) for item in proof['reached_authority']}
        if reached != expected:
            raise copper.Unknown('physical_terminal_lower_bound_disconnected')
        return dict(kind='complete_native_lower_copper_terminal_connectivity',
                    net=net, terminals=[copper.identity(item) for item in terminals.values()],
                    complete_drill_inventory_count=scanned, retained_drills=len(drilled), native_items=count,
                    arc_envelopes=work.arc_envelopes,
                    approximation_error_nm=copper.ERROR_NM, numerical_guard_nm=copper.GUARD_NM,
                    exact_linear_identity_verified=True, cut_enabled=False, native_lower_model=proof,
                    geometry_only=True, conductance_or_ampacity_qualified=False,
                    unmodeled_additional_graphic_copper_omitted_from_positive_existence_proof=True)
    except copper.Unknown as exc:
        raise PreflightRefusal('physical_terminal_connectivity_unproved:' + net + ':' + str(exc)) from exc


def _recovery_witnesses(board, th, net, grid, labels, limits, deadline, plan=None, metal=None):
    """Certify the supported lost-contact class without granting a shortcut.

    A shared integer endpoint of two straight tracks contains their minimum
    half-width disk. Require that disk to be free of *all* actual drill shapes.
    This is a positive geometric explanation for retrying a mesh, not a new
    resistor edge or ampacity/barrel qualification. A same-net flashed via
    still disqualifies the disk. Only a separate drilled-bank proof can
    then authorize a retry.
    """
    import pcbnew
    endpoints, by_track, holes = {}, {}, []
    for item in board.GetTracks():
        _check(deadline)
        if item.Type() == pcbnew.PCB_VIA_T:
            if item.GetDrillValue() > 0:
                holes.append((item, item.GetEffectiveHoleShape()))
            continue
        if item.Type() != pcbnew.PCB_TRACE_T or str(item.GetNetname()) != net:
            continue
        std = th.STD_CU_LAYERS.get(item.GetLayer())
        if std not in labels or item.GetWidth() <= 0:
            continue
        for point in (item.GetStart(), item.GetEnd()):
            endpoints.setdefault((std, int(point.x), int(point.y)), []).append(item)
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if pad.HasHole():
                holes.append((pad, pad.GetEffectiveHoleShape()))
    if len(holes) > limits['max_drills'] or any(h is None for _, h in holes):
        raise PreflightRefusal('unsupported_recovery_drill_inventory:' + net)

    def track_labels(track, std):
        key = _uid(track)
        if key not in by_track:
            a, b = track.GetStart(), track.GetEnd()
            mask, _ = th._rasterize_tracks([(a.x/1e6, a.y/1e6,
                b.x/1e6, b.y/1e6, track.GetWidth()/1e6)], grid)
            by_track[key] = {int(v) for v in np.unique(labels[std][mask]) if v >= 0}
        return by_track[key]

    witnesses, examined = [], 0
    refused_cap = None
    for (std, x, y), tracks in endpoints.items():
        for i, a in enumerate(tracks):
            for b in tracks[i+1:]:
                examined += 1
                _check(deadline)
                if examined > limits['max_contact_pairs']:
                    raise PreflightRefusal('topology_contact_pair_limit')
                if _uid(a) == _uid(b):
                    continue
                ca, cb = track_labels(a, std), track_labels(b, std)
                if not ca or not cb or ca & cb:
                    continue
                radius = min(int(a.GetWidth()), int(b.GetWidth())) // 2
                if radius <= 0:
                    raise PreflightRefusal('unsupported_zero_material_contact:' + net)
                disk = pcbnew.SHAPE_CIRCLE(pcbnew.VECTOR2I(x, y), radius)
                for index, (item, hole) in enumerate(holes):
                    if index % 512 == 0:
                        _check(deadline)
                    if hole.Collide(disk, 0):
                        from cec_kelvin_copper_cut import identity
                        pos = item.GetPosition()
                        if item.Type() == pcbnew.PCB_VIA_T:
                            size = [item.GetDrillValue()] * 2
                        else:
                            drill = item.GetDrillSize()
                            size = [drill.x, drill.y]
                        evidence = dict(net=net, layer=std, layer_name=board.GetLayerName(a.GetLayer()),
                            point_nm=[x, y], cap_radius_nm=radius,
                            tracks=[dict(uuid=_uid(t), width_nm=t.GetWidth())
                                    for t in sorted((a, b), key=_uid)],
                            drill=dict(identity(item), center_nm=[pos.x, pos.y], size_nm=size),
                            complete_drill_inventory_count=len(holes),
                            scope='shared_track_cap_recovery_refused_not_a_short_or_open_verdict')
                        if (plan is None or item.Type() != pcbnew.PCB_VIA_T
                                or item.GetNetname() != net or not item.IsOnLayer(a.GetLayer())
                                or not item.FlashLayer(a.GetLayer())):
                            raise PreflightRefusal('lost_contact_intersects_actual_drill:' + net,
                                                   evidence=evidence)
                        # Even a same-net via invalidates the disk proof.
                        # Keep scanning for other holes before trying a separate
                        # lower-bound proof of the entire terminal bank.
                        refused_cap = refused_cap or evidence
                if refused_cap is not None:
                    continue
                witnesses.append(dict(kind='native_shared_straight_track_endpoint_cap',
                    layer=std, point_nm=[x, y], cap_radius_nm=radius,
                    track_uuids=sorted([_uid(a), _uid(b)]),
                    track_widths_nm=[int(a.GetWidth()), int(b.GetWidth())],
                    complete_drill_inventory_count=len(holes),
                    actual_hole_intersections=0, geometry_only=True,
                    conductance_or_ampacity_qualified=False))
    if refused_cap is not None:
        try:
            proof = _physical_terminal_witness(board, net, plan, limits, deadline, metal)
        except PreflightRefusal as exc:
            refused_cap['independent_proof_refusal'] = str(exc)
            if exc.evidence:
                refused_cap['independent_proof_evidence'] = exc.evidence
            raise PreflightRefusal('lost_contact_intersects_actual_drill:' + net,
                                   evidence=refused_cap) from exc
        return [dict(proof, rejected_cap=refused_cap)]
    if not witnesses:
        if plan is not None:
            return [_physical_terminal_witness(board, net, plan, limits, deadline, metal)]
        raise PreflightRefusal('unsupported_native_raster_contact_class:' + net)
    return witnesses


def _raster(board, th, grid, nets, stackup, include_traces, deadline):
    """Reconstruct, do not dilate/patch, the production current masks."""
    masks = {}
    stds = dict(th.STD_CU_LAYERS)
    for (net, std), polys in th._zone_polys(board, stds, nets=nets).items():
        _check(deadline)
        if net in nets and stackup.get(std, 0) > 0:
            mask = th._rasterize_polys(polys, grid)
            if mask.any():
                masks.setdefault(net, {})[std] = mask
    if include_traces:
        for (net, std), segments in th._track_segs(board, stds).items():
            _check(deadline)
            if net in nets and stackup.get(std, 0) > 0:
                mask, _ = th._rasterize_tracks(segments, grid)
                old = masks.setdefault(net, {}).get(std)
                masks[net][std] = mask if old is None else old | mask
    pad_map = th._pad_cells(board, grid, stds, area=True, nets=nets)
    for net, refs in pad_map.items():
        _check(deadline)
        for cells in refs.get('__pads__', {}).values():
            for std, cell in cells:
                if stackup.get(std, 0) <= 0:
                    continue
                by_layer = masks.setdefault(net, {})
                mask = by_layer.get(std)
                if mask is None:
                    mask = np.zeros((grid.ny, grid.nx), dtype=bool)
                    by_layer[std] = mask
                mask.ravel()[cell] = True
    return masks, th._collect_vertical_connectors(board, grid, stds)


def _compare(board, th, grid, plans, masks, vertical, limits, deadline, recovery_cache=None, metal=None, diagnostics=None):
    total_nodes, results, mismatch = 0, {}, []
    for net, plan in plans.items():
        _check(deadline)
        own = masks.get(net, {})
        nodes = sum(int(mask.sum()) for mask in own.values())
        total_nodes += nodes
        if nodes > limits['max_net_nodes'] or total_nodes > limits['max_total_nodes']:
            raise PreflightRefusal('topology_node_limit')
        from cec_thermal_faces import face_widths
        faces, evidence = {}, {}
        for std, mask in own.items():
            if mask.any():
                faces[std], evidence[std] = face_widths(metal.get((net, std)), mask, grid,
                                                        lambda: _check(deadline))
        labels = _component_labels(own, vertical.get(net, {}), grid, deadline, faces)
        sides, terminal_rows, missing = {}, [], False
        raster_to_native = {}
        for side in ('src', 'sink'):
            sides[side] = set()
            for row in plan['sides'][side]:
                cells = th._pad_cell_set(row['native'], grid)
                own_labels, count = set(), 0
                for std in row['layers']:
                    for c in cells:
                        values = labels.get(std)
                        if values is None or int(values.ravel()[c]) < 0:
                            missing = True
                        else:
                            label_id = int(values.ravel()[c])
                            own_labels.add(label_id)
                            count += 1
                            raster_to_native.setdefault(label_id, set()).add(
                                plan['component_by_id'][row['uuid']])
                if not own_labels:
                    missing = True
                sides[side] |= own_labels
                terminal_rows.append(dict(uuid=row['uuid'], ref=row['ref'], pad=row['pad'],
                    side=side, native_component=plan['component_by_id'][row['uuid']],
                    layers=row['layers'], unflashed_layers=row['unflashed_layers'],
                    represented_cells=count,
                    raster_components=sorted(own_labels)))
        common = sides['src'] & sides['sink']
        complete = (not missing and bool(common) and
                    sides['src'] <= common and sides['sink'] <= common)
        false_merge = any(len(group) > 1 for group in raster_to_native.values())
        if false_merge:
            complete = False
        results[net] = dict(native_terminal_connected=True, raster_terminal_complete=complete,
                            sheet_contacts=evidence,
                            raster_merges_native_components=false_merge, nodes=nodes,
                            terminals=terminal_rows)
        if not complete:
            # Preserve exactly which physical terminals lost their counterpart
            # even when no supported proof can authorize another mesh attempt.
            pads_by_id = {r['uuid']: r['native'] for side in plan['sides'].values() for r in side}
            for terminal in terminal_rows:
                components = set(terminal['raster_components'])
                terminal['unmatched_components'] = sorted(components - common)
                terminal['unrepresented'] = not components
                if terminal['unmatched_components'] or missing:
                    terminal['unmatched_layers'] = []
                    pad = pads_by_id[terminal['uuid']]
                    cells = sorted(th._pad_cell_set(pad, grid))
                    for layer in terminal['layers']:
                        _check(deadline)
                        values = labels.get(layer)
                        bad = [c for c in cells if values is None or int(values.flat[c]) not in common]
                        if bad:
                            iy, ix = divmod(bad[0], grid.nx)
                            terminal['unmatched_layers'].append(dict(layer=layer, cells=len(bad),
                                first_center_mm=[float(grid.xc[ix]), float(grid.yc[iy])]))
            if diagnostics is not None:
                import cec_kelvin_copper_cut as copper
                plane = _use_plane_witness(plan, metal)
                diagnostics['unresolved_mesh'] = dict(net=net, pitch_mm=grid.grid_mm,
                    native_net_items=plan['native_net_items'],
                    physical_proof_method='drilled_sheet' if plane else 'individual_contacts',
                    physical_proof_item_limit=limits['max_native_items'] if plane else copper.MAX_NET_ITEMS,
                    missing_cells=missing, **results[net])
            if false_merge:
                raise PreflightRefusal('raster_merges_native_terminal_components:' + net)
            if recovery_cache is not None and net in recovery_cache:
                witnesses = recovery_cache[net]
            else:
                witnesses = _recovery_witnesses(board, th, net, grid, labels, limits, deadline,
                                                plan=plan, metal=metal)
                if (recovery_cache is not None and all('rejected_cap' not in w and w['kind'] in (
                        'complete_native_lower_copper_terminal_connectivity',
                        'drilled_plane_terminal_connectivity') for w in witnesses)):
                    # Only immutable geometry proofs are mesh-independent.
                    # verify_epoch() brackets every attempt and the cache is
                    # private to this single native board/process/deadline.
                    recovery_cache[net] = witnesses
            results[net]['recovery_contact_witnesses'] = witnesses
            mismatch.append(net)
            if diagnostics is not None:
                diagnostics.pop('unresolved_mesh', None)
    return results, mismatch, total_nodes


def select_grid(board, th, *, currents, overrides, stackup, grid_mm,
                include_traces=True, area_injection=True, ideal_pad_faces=False,
                deadline=None, limits=None):
    """Choose a bounded mesh before any electrical or temperature solve.

    Returned ``complete`` means the checked *terminal topology* was represented,
    not that the finite-volume conductance, real load scenario or temperature was
    qualified. No current is changed, no copper is painted and no shortcut added.
    """
    started = time.monotonic()
    bounds = _limits(limits)
    if not math.isfinite(grid_mm) or grid_mm <= 0:
        raise ValueError('thermal grid pitch must be finite and positive')
    stop = min(deadline if deadline is not None else math.inf,
               started + bounds['preflight_seconds'])
    report = dict(schema=1, complete=False, requested_pitch_mm=grid_mm,
                  selected_pitch_mm=None, attempts=[], limits=bounds,
                  refinement_changed_copper=False, added_graph_shortcuts=False,
                  native_scope='selected terminal component parity and local metal faces',
                  local_material_conductance_qualified=False,
                  grid_convergence_verified=False, numerical_qualification=False,
                  inherited_deadline_monotonic=deadline, preflight_deadline_monotonic=stop)
    try:
        _check(stop)
        epoch = _native_epoch(board)
        report['native_board_sha256'] = epoch

        def verify_epoch():
            _check(stop)
            if _native_epoch(board) != epoch:
                raise PreflightRefusal('native_geometry_changed_during_topology_preflight')

        stds = th._enabled_std_layers(board, dict(th.STD_CU_LAYERS))
        plans, legacy = _native_plan(board, currents, overrides, stds, bounds, stop)
        verify_epoch()
        report['legacy_unverified_nets'] = legacy
        report['native_terminal_nets'] = sorted(plans)
        report['automatic_terminal_nets'] = sorted(set(plans) - set(overrides or {}))
        if plans and (not area_injection or ideal_pad_faces):
            raise PreflightRefusal('unsupported_legacy_terminal_discretization')
        from cec_thermal_faces import conductors
        from cec_filled_geometry import InvalidNativeFill
        try:
            report['arc_envelopes'] = []
            metal = conductors(board, stds, plans, include_traces, lambda: _check(stop),
                               arc_evidence=report['arc_envelopes']) if plans else {}
        except InvalidNativeFill as exc:
            report['invalid_native_fill'] = exc.finding
            raise PreflightRefusal('invalid_native_fill:' + exc.finding['net']) from exc
        pairs = _geometry_pairs(board, th)
        bbox = th._board_geometry(board)
        pitch = grid_mm
        recovery_cache = {}
        for attempt in range(int(bounds['max_attempts'])):
            _check(stop)
            grid = th.Grid(*bbox, pitch)
            reservation = _working_memory_reservation(grid, pairs, currents,
                                                       stds.values(), bounds)
            estimated = reservation['total_bytes']
            report['working_memory_reservation'] = dict(pitch_mm=pitch,
                grid_cells=grid.n, **reservation)
            if grid.n > bounds['max_grid_cells']:
                raise PreflightRefusal('topology_grid_cell_limit')
            if estimated > bounds['max_estimated_bytes']:
                raise PreflightRefusal('topology_working_memory_limit')
            if pitch < bounds['min_pitch_mm']:
                raise PreflightRefusal('topology_minimum_pitch_limit')
            if not plans:
                # No topology claim, but all-copper memory is still bounded for
                # component-only and legacy automatic-endpoint field screens.
                report.update(complete=True, selected_pitch_mm=pitch,
                    status='not_applicable_no_declared_native_terminal_bank')
                return report
            masks, vertical = _raster(board, th, grid, set(plans), stackup,
                                      include_traces, stop)
            verify_epoch()
            results, mismatch, nodes = _compare(board, th, grid, plans, masks, vertical,
                                                bounds, stop, recovery_cache, metal, report)
            _check(stop)
            verify_epoch()
            report['attempts'].append(dict(index=attempt, pitch_mm=pitch,
                grid_cells=grid.n, estimated_working_bytes=estimated, nodes=nodes,
                working_memory_reservation=reservation,
                nets=results, mismatched_nets=mismatch))
            del masks, vertical
            if not mismatch:
                report.update(complete=True, selected_pitch_mm=pitch,
                    native_identity_verified=True,
                    status='native_terminal_parity_at_refined_grid' if attempt
                    else 'native_terminal_parity_at_requested_grid')
                break
            # Halving is a convenient first proposal, not a physical law.
            # On a larger board it can overshoot an unchanged hard resource
            # limit although an intermediate finer mesh fits. Choose the first
            # bounded bisection proposal that fits BOTH the cell and memory
            # reservation. It still rerasterizes all source geometry and must
            # pass the identical native-terminal parity test on the next turn.
            proposed = pitch / 2.0
            for _ in range(16):
                _check(stop)
                trial = th.Grid(*bbox, proposed)
                trial_memory = _working_memory_reservation(trial, pairs, currents,
                                                            stds.values(), bounds)
                if (trial.n <= bounds['max_grid_cells'] and
                        trial_memory['total_bytes'] <= bounds['max_estimated_bytes']):
                    break
                proposed = (proposed + pitch) / 2.0
            pitch = proposed
        if not report['complete']:
            raise PreflightRefusal('topology_refinement_attempt_limit')
    except PreflightRefusal as exc:
        report.update(status='unknown', refusal=str(exc))
        if exc.evidence is not None:
            report['refusal_evidence'] = exc.evidence
    except Exception as exc:
        report.update(status='unknown', refusal='native_topology_preflight_error',
                      error_type=type(exc).__name__, error=str(exc))
    finally:
        report['elapsed_s'] = time.monotonic() - started
    return report
