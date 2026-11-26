"""Independent *local* replacement-current boundary-cut certificate.

This is not whole-net ampacity or a terminal/barrel qualification.  The cut
is derived from the two actual native copper sets, never a constructor's
expected contour, lease, terminal list, net/ref naming convention or path.
Every Source boundary port must have an unchanged full-rated-width collar;
every Source connection between those ports must survive on one face.  An
incomplete cut is unknown, not an invitation to waive a narrow interface.

Call in a separately killable sub-ten-second process.  The cooperative
deadline here does not make an uninterruptible native/GEOS call killable.
"""
from __future__ import annotations

import hashlib
import math
import time

from .identity import digest, require


def _sha(shape):
    return hashlib.sha256(shape.wkb).hexdigest()


def _pieces(shape):
    """Connected zero/one-dimensional cut components, without buffer repair."""
    if shape.is_empty:
        return []
    if shape.geom_type in ('Point', 'LineString', 'LinearRing'):
        return [shape]
    if shape.geom_type in ('MultiPoint', 'MultiLineString', 'GeometryCollection'):
        return [part for child in shape.geoms for part in _pieces(child)]
    raise ValueError('replacement_corridor_non_linear_boundary_cut')


def _bound_native(before, after, net, layer, deadline):
    """No terminal/process changes; only this face/net's track/pour may change."""
    import cec_native_construction_frame as frame
    import cec_copper_echo as syntax
    from .bulk_receiving import _without

    roots = [frame.nodes(board, deadline) for board in (before, after)]
    old, new = [nodes for _, nodes in roots]
    items = [{str(item.m_Uuid.AsString()): item
              for item in [*board.GetTracks(), *board.Zones()]}
             for board in (before, after)]
    changed = []
    for key in sorted(old.keys() | new.keys()):
        first, last = old.get(key), new.get(key)
        if first is not None and last is not None and syntax._freeze(first) == syntax._freeze(last):
            continue
        changed.append(key)
        for row, lookup in ((first, items[0]), (last, items[1])):
            if row is None:
                continue
            require(row[0] in ('segment', 'arc', 'zone'),
                    'replacement_corridor_terminal_via_or_non_copper_changed:' + key)
            item = lookup[key]
            require(item.GetNetname() == net and len(item.GetLayerSet().CuStack()) == 1
                    and item.IsOnLayer(layer),
                    'replacement_corridor_outside_net_or_face_changed:' + key)
            if row[0] == 'zone':
                require(not item.GetIsRuleArea(), 'replacement_corridor_rule_area_changed')
                fields = {'uuid', 'name', 'polygon', 'filled_polygon', 'fill_segments'}
                require(any(source[0] == 'zone' and _without(source, fields) == _without(row, fields)
                            for source in old.values()),
                        'replacement_corridor_zone_process_or_authorship_changed:' + key)
        if first is not None and last is not None:
            require(first[0] == last[0], 'replacement_corridor_primitive_class_changed')
            if first[0] in ('segment', 'arc'):
                require(_without(first, {'start', 'mid', 'end', 'width'}) ==
                        _without(last, {'start', 'mid', 'end', 'width'}),
                        'replacement_corridor_track_process_or_authorship_changed')

    def metadata(root, nodes):
        owned = {id(node) for node in nodes.values()}
        return syntax._freeze([node for node in root if id(node) not in owned])

    require(metadata(*roots[0]) == metadata(*roots[1]),
            'replacement_corridor_board_rules_nets_or_process_changed')
    # Native syntax freezes decimal atoms as Decimal, not binary JSON floats.
    native_digest = lambda value: hashlib.sha256(repr(value).encode()).hexdigest()
    return dict(changed_native_uuids=changed,
                source_native_sha256=native_digest(syntax._freeze(roots[0][0])),
                candidate_native_sha256=native_digest(syntax._freeze(roots[1][0])),
                unchanged_native_sha256=native_digest({key: syntax._freeze(old[key])
                    for key in sorted(old.keys() - set(changed))}),
                pads_vias_drills_process_and_non_target_geometry_unchanged=True)


def _material(board, net, layer, work):
    import cec_kelvin_copper_cut as native
    from shapely.ops import unary_union

    pads, tracks, zones, copper_layers = native._inventory(board, work)
    items = [*tracks, *pads]
    require(len(items) <= 16384 and len(list(board.Zones())) <= 256,
            'replacement_corridor_native_inventory_bound')
    holes = []
    terminal_shapes = []
    bounds = {False: [], True: []}
    upper_by_uuid = {}
    for item in items:
        work.tick()
        drilled = (item.GetClass() == 'PCB_VIA' or item.GetClass() == 'PAD'
                   and (item.GetDrillSize().x > 0 or item.GetDrillSize().y > 0))
        if drilled:
            native._simple_drill(item, copper_layers)
            holes.append(native._hole(item, True, work))
        if item.GetNetname() != net or not item.IsOnLayer(layer):
            continue
        for upper in (False, True):
            bounds[upper].append(native._shape(item, layer, upper, work))
        upper_by_uuid[str(item.m_Uuid.AsString())] = bounds[True][-1]
        if item.GetClass() in ('PAD', 'PCB_VIA'):
            terminal_shapes.append(dict(uuid=str(item.m_Uuid.AsString()), kind=item.GetClass(),
                shape=bounds[True][-1]))
    for zone in zones:
        work.tick()
        if zone.GetNetname() != net or zone.GetIsRuleArea() or not zone.IsOnLayer(layer):
            continue
        require(zone.IsFilled() and zone.HasFilledPolysForLayer(layer),
                'replacement_corridor_actual_native_fill_required')
        for upper in (False, True):
            bounds[upper].append(native._filled_shape(zone, layer, upper, work))
        upper_by_uuid[str(zone.m_Uuid.AsString())] = bounds[True][-1]
    # Lower copper uses upper drills; upper copper uses lower drills so
    # completeness cannot silently lose material at an uncertain hole edge.
    lower_holes = [native._hole(item, False, work) for item in items
        if item.GetClass() == 'PCB_VIA' or item.GetClass() == 'PAD'
        and (item.GetDrillSize().x > 0 or item.GetDrillSize().y > 0)]
    result = {False: unary_union(bounds[False]).difference(unary_union(holes)),
              True: unary_union(bounds[True]).difference(unary_union(lower_holes))}
    require(all(shape.is_valid for shape in result.values()),
            'replacement_corridor_invalid_native_copper')
    return result, terminal_shapes, upper_by_uuid


def _certificate(before, after, net, layer_name, width_mm, work, diagnostics):
    import cec_kelvin_copper_cut as native
    from shapely.ops import unary_union
    from .completed_power import _erode

    require(isinstance(net, str) and net, 'replacement_corridor_named_net_required')
    require(type(width_mm) in (int, float) and math.isfinite(width_mm) and width_mm > 0,
            'replacement_corridor_positive_authoritative_width_required')
    layer = before.GetLayerID(layer_name)
    require(layer >= 0 and before.IsLayerEnabled(layer)
            and after.GetLayerID(layer_name) == layer and after.IsLayerEnabled(layer),
            'replacement_corridor_enabled_matching_face_required')
    binding = _bound_native(before, after, net, layer, work.deadline)
    diagnostics['binding'] = binding
    # UUIDs are stable across the two boards, geometry is not. Never share
    # native helpers' UUID-keyed caches/epochs across Source and candidate.
    geometry_work = [native._Work(work.deadline), native._Work(work.deadline)]
    (source, terminals, source_items), (candidate, _, candidate_items) = [
        _material(board, net, layer, own_work)
        for board, own_work in zip((before, after), geometry_work)]
    require(sum(row.vertices for row in geometry_work) <= native.MAX_VERTICES,
            'replacement_corridor_combined_native_vertex_bound')
    for own_work in geometry_work:
        native._validate_linear_epochs(own_work)
    diagnostics['unchanged_unqualified_interfaces'] = [
        dict(uuid=row['uuid'], kind=row['kind'], native_upper_bounds_mm=[v / 1e6 for v in row['shape'].bounds],
             terminal_or_barrel_capacity_qualified=False) for row in terminals]
    work.tick()
    # Retain the actual material delta for evidence, but do not use floating
    # union slivers as an arbitrary spatial selector. The COMPLETE native
    # support of every changed primitive bounds all physical differences.
    delta = unary_union([source[upper].symmetric_difference(candidate[upper])
                         for upper in (False, True)])
    if delta.is_empty:
        return dict(complete=True, local_replacement_ok=True, no_native_material_delta=True,
                    binding=binding, ports=[], source_port_connections=[])
    support = unary_union([lookup[key] for key in binding['changed_native_uuids']
                           for lookup in (source_items, candidate_items) if key in lookup])
    require(not support.is_empty, 'replacement_corridor_native_delta_without_changed_support')
    # A fixed, deterministic two-width collar derives solely from complete
    # changed native geometry/current authority. No constructor contour/search.
    region = support.buffer(2 * width_mm * 1e6, resolution=32, join_style=2)
    require(region.is_valid, 'replacement_corridor_invalid_derived_support')
    diagnostics.update(required_width_mm=width_mm, changed_primitive_support_sha256=_sha(support),
                       replacement_support_sha256=_sha(region), replacement_support_bounds_mm=[
                           v / 1e6 for v in region.bounds])
    work.tick()
    outside = []
    for upper in (False, True):
        a, b = source[upper].difference(region), candidate[upper].difference(region)
        # All changed primitive upper supports are INSIDE this cut. Every
        # remaining primitive is exactly Source-bound by _bound_native. This
        # is stronger than floating equality of two differently ordered GEOS
        # unions, which can leave numerical slivers on identical outer edges.
        require(support.difference(region).is_empty,
                'replacement_corridor_native_outside_support_not_bound')
        outside.append(dict(upper=upper, source_sha256=_sha(a), candidate_sha256=_sha(b)))
    touched = [dict(uuid=row['uuid'], kind=row['kind']) for row in terminals
               if row['shape'].intersects(region)]
    diagnostics['unknown_interfaces_in_derived_cut'] = touched
    require(not touched, 'replacement_corridor_complete_boundary_ports_unknown_terminal_or_barrel_in_cut:'
            + ','.join(row['uuid'] for row in touched))
    source_core, radius = _erode(source[False], width_mm * 1e6 / 2)
    candidate_core, _ = _erode(candidate[False], width_mm * 1e6 / 2)
    shared_core, _ = _erode(source[False].intersection(candidate[False]), width_mm * 1e6 / 2)
    boundary = region.boundary
    source_cut, candidate_cut = source_core.intersection(boundary), candidate_core.intersection(boundary)
    require(source_cut.difference(shared_core).is_empty
            and candidate_cut.difference(shared_core).is_empty,
            'replacement_corridor_unchanged_rated_boundary_collar_unknown')
    ports = _pieces(shared_core.intersection(boundary))
    require(2 <= len(ports) <= 256, 'replacement_corridor_complete_boundary_ports_unknown')
    # Inspect EVERY raw (upper-bound) Source boundary crossing, not selected
    # endpoints. A narrow/unrated extra branch cannot disappear from the cut.
    raw_ports = _pieces(source[True].intersection(boundary))
    require(raw_ports and all(any(raw.intersects(port) for port in ports) for raw in raw_ports),
            'replacement_corridor_unrated_or_incomplete_source_boundary_port')
    # Source topology is the ACTUAL copper relation, not just its rated core.
    # Otherwise a narrow inherited link joining two wide subgraphs could be
    # silently omitted while each subgraph still had its own rated port pair.
    source_parts = native._parts(source[False].intersection(region))
    source_upper_parts = native._parts(source[True].intersection(region))
    candidate_parts = native._parts(candidate_core.intersection(region))
    require(max(len(source_parts), len(source_upper_parts), len(candidate_parts)) <= 2048,
            'replacement_corridor_core_component_bound')

    def contacts(parts):
        rows = []
        for port in ports:
            rows.append({index for index, part in enumerate(parts) if part.intersects(port)})
            work.tick()
        return rows

    old, old_upper, new = contacts(source_parts), contacts(source_upper_parts), contacts(candidate_parts)
    require(all(old) and all(new), 'replacement_corridor_boundary_port_not_rated')
    demands = {(a, b) for a in range(len(ports)) for b in range(a + 1, len(ports))
               if old[a] & old[b]}
    upper_demands = {(a, b) for a in range(len(ports)) for b in range(a + 1, len(ports))
                     if old_upper[a] & old_upper[b]}
    require(demands == upper_demands,
            'replacement_corridor_source_boundary_connectivity_native_bounds_disagree')
    require({port for pair in demands for port in pair} == set(range(len(ports))),
            'replacement_corridor_source_boundary_connectivity_incomplete')
    missing = [(a, b) for a, b in sorted(demands) if not new[a] & new[b]]
    work.tick()
    return dict(complete=True, local_replacement_ok=not missing, binding=binding,
        derived_from='complete_changed_native_primitive_upper_support_plus_fixed_two_width_collar',
        delta_sha256=_sha(delta), changed_primitive_support_sha256=_sha(support),
        replacement_support_sha256=_sha(region),
        unchanged_outside_geometry=outside, required_width_mm=width_mm,
        conservative_radius_nm=radius, native_raw_boundary_ports=len(raw_ports),
        complete_source_boundary_ports=True, unchanged_full_width_collars=True,
        ports=[dict(index=index, cut_sha256=_sha(port), bounds_nm=list(port.bounds))
               for index, port in enumerate(ports)],
        source_port_connections=[list(pair) for pair in sorted(demands)],
        source_port_connectivity_basis='actual_native_copper_lower_upper_agreement_not_rated_core',
        missing_candidate_port_connections=[list(pair) for pair in missing],
        source_core_sha256=_sha(source_core), candidate_core_sha256=_sha(candidate_core),
        candidate_rated_local_components=len(candidate_parts))


def qualify(before, after, net, layer_name, width_mm, *, deadline):
    """Low-level local proof; width must come from unchanged Source authority.

    Native live-board inputs are useful for isolated tests. Use ``receive``
    for literal saved-board authorship, companion and rating bindings. Neither
    API supplies whole-net qualification or grants an acceptance-gate waiver.
    """
    import cec_kelvin_copper_cut as native
    from shapely.errors import ShapelyError
    started = time.monotonic()
    result = dict(complete=False, local_replacement_ok=False, whole_net_rated=False,
        scope='local_per_face_replacement_current_boundary_cut_only', net=net, layer=layer_name,
        source_terminal_and_barrel_capacity='unknown_unqualified',
        missing_certificate_is_not_a_located_bottleneck_diagnosis=True,
        terminal_capacity_qualified=False, barrel_capacity_credited=False,
        parallel_capacity_summed=False, entire_current_per_path=True,
        thermal_qualification=False, native_clearance_and_kelvin_received_separately=True,
        whole_net_qualification_still_required=True, gate_waiver=False, release_authority=False,
        errors=[])
    work = native._Work(min(deadline, started + 8.))
    try:
        result.update(_certificate(before, after, net, layer_name, width_mm, work, result))
        native._validate_linear_epochs(work)
        if not result['local_replacement_ok']:
            result['errors'].append('replacement_corridor_source_port_connection_lost')
    except (ValueError, TypeError, KeyError, RuntimeError, ShapelyError) as exc:
        result.update(complete=False, local_replacement_ok=False)
        result['errors'].append(str(exc))
    result['elapsed_s'] = round(time.monotonic() - started, 6)
    return result


def receive(source, candidate, *, net, layer, board_hint):
    """One saved-board/face leaf; no constructor-supplied geometric authority."""
    from pathlib import Path
    from .bulk_receiving import _boards
    from .completed_power import _model
    import cec_force_current as force

    started = time.monotonic()
    try:
        paths = [Path(source), Path(candidate)]
        require(all(path.stat().st_size <= 32 * 1024 * 1024 for path in paths),
                'replacement_corridor_saved_board_size_bound')
        input_hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]
        companions = force._sidecars(source)
        require(companions == force._sidecars(candidate),
                'replacement_corridor_source_rules_or_companions_changed')
        old, new = _boards(source, candidate)
        a, _, _ = _model(old, net, board_hint)
        b, _, _ = _model(new, net, board_hint)
        require(digest(a) == digest(b), 'replacement_corridor_current_or_terminal_authority_changed')
        require(layer in a['required_by_layer_mm'], 'replacement_corridor_unpermitted_face')
        result = qualify(old, new, net, layer, a['required_by_layer_mm'][layer], deadline=started + 8.)
        require(input_hashes == [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]
                and companions == force._sidecars(source) == force._sidecars(candidate),
                'replacement_corridor_saved_inputs_changed_during_proof')
        result.update(source_sha256=input_hashes[0], candidate_sha256=input_hashes[1],
                      source_current_and_process_authority=a,
                      source_companions=companions)
        return result
    except (ValueError, TypeError, KeyError, RuntimeError) as exc:
        return dict(complete=False, local_replacement_ok=False, whole_net_rated=False,
                    errors=[str(exc)], release_authority=False,
                    elapsed_s=round(time.monotonic() - started, 6))
