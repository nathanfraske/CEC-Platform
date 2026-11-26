"""Read-only interference evidence for a complete, already constructed frame.

UUIDs declare the caller's introduced/modified copper inventory; they grant no
geometry exemption.  This is a foreign-copper/rule-area diagnostic, NOT a
placement, drill-spacing, fabrication, material, current, or release gate.
It never fills, saves, removes, moves, or reconstructs native board items.
"""
from __future__ import annotations

import math
import time

from cec_pipeline.legacy import bootstrap

bootstrap()
import pcbnew as p
import cec_fr as fr
import cec_native_rule_areas as areas
import cec_native_via_obstruction_stack as via_stack


def _uid(item):
    value = str(item.m_Uuid.AsString())
    if not value:
        raise ValueError('native_identity_unavailable')
    return value


def _rows(index):
    return index['rows'] if isinstance(index, dict) else index


def _audit_index(board_items, face, code, copper):
    """Do not mistake the fast adapter's silently skipped shape for clearance."""
    present = {(row[2] or {}).get('uuid') for row in _rows(copper)}
    unknown = []
    for item, graphic in board_items:
        try:
            npth = (item.GetClass() == 'PAD'
                    and item.GetAttribute() == p.PAD_ATTRIB_NPTH and item.HasHole())
            expected = npth or (item.IsOnLayer(face)
                and (graphic or item.GetNetCode() != code))
            if expected and _uid(item) not in present:
                unknown.append(dict(uuid=_uid(item), reason='native_shape_omitted_from_index'))
        except Exception as exc:
            unknown.append(dict(reason='native_shape_inventory_unknown', error=str(exc)))
    for row in _rows(copper):
        if row[1] is None or (row[2] or {}).get('native_identity_unavailable'):
            unknown.append(dict(uuid=(row[2] or {}).get('uuid'),
                                reason='native_shape_bounds_or_identity_unknown'))
    return unknown


def inspect(board, copper_uuids, clearance_nm, *, owners=None, timeout_s=3.,
            max_blockers_per_layer=64):
    """Inspect all explicit live tracks/arcs and actual circular via faces.

    Call only after ALL sibling copper/poses have been applied in RAM. Caches
    live for this immutable call alone. Timeouts are cooperative between native
    calls; callers needing a hard wall-clock deadline must bound their worker.
    A positive zone observation is never filtered or silently waived. Missing
    fills, native adapters, identities, UUIDs, or time make evidence incomplete.
    Same-net drill spacing is deliberately NOT proved by copper exemption.
    """
    result = dict(schema=1, complete=False, items=[], hard_blockers=[],
        zone_blockers_raw=[], unknowns=[], errors=[],
        scope='explicit_live_foreign_copper_and_native_permission_areas_only',
        input_inventory_is_caller_declared_not_Source_delta_verified=True,
        same_net_copper_exempt=True, own_net_drill_spacing_checked=False,
        all_drill_process_edge_clearance_and_native_DRC_received=False,
        protected_zone_findings_waived=False, material_or_current_authority=False,
        via_admitted=False, release_authority=False,
        deadline_is_cooperative_between_native_calls=True)
    started = time.monotonic()
    requested = list(copper_uuids) if type(copper_uuids) is list else []
    result['requested_copper_uuids'] = requested
    result['observed_copper_uuids'] = []
    result['completed_copper_uuids'] = []
    try:
        if (type(copper_uuids) is not list or len(copper_uuids) > 256
                or any(type(k) is not str or not k or len(k) > 128 for k in copper_uuids)
                or len(set(copper_uuids)) != len(copper_uuids)
                or type(clearance_nm) is not int or not 0 < clearance_nm <= 10000000
                or type(timeout_s) not in (int, float) or not math.isfinite(timeout_s)
                or not 0 < timeout_s <= 5.
                or type(max_blockers_per_layer) is not int
                or not 1 <= max_blockers_per_layer <= 128):
            raise ValueError('bounded_explicit_cohort_diagnostic_required')
        labels = {} if owners is None else owners
        if (type(labels) is not dict or len(labels) > 32768
                or any(type(k) is not str or not k or type(v) is not str
                    or not v or len(v) > 256 for k, v in labels.items())):
            raise ValueError('bounded_UUID_owner_labels_required')
        deadline = started + timeout_s

        def budget():
            if time.monotonic() >= deadline:
                raise TimeoutError('cohort_interference_deadline')

        tracks = list(board.GetTracks())
        if len(tracks) > 16384:
            raise ValueError('native_copper_inventory_bound')
        live = {_uid(q): q for q in tracks}
        if len(live) != len(tracks):
            raise ValueError('ambiguous_actual_copper_uuid')
        faces = list(board.GetEnabledLayers().CuStack())
        if not 1 <= len(faces) <= 32:
            raise ValueError('bounded_enabled_copper_layers_required')
        board_items = [(q, False) for q in tracks]
        for fp in board.GetFootprints():
            budget()
            board_items.extend((q, False) for q in fp.Pads())
            board_items.extend((q, True) for q in fp.GraphicalItems())
        board_items.extend((q, True) for q in board.GetDrawings())
        if len(board_items) > 32768:
            raise ValueError('native_material_inventory_bound')
        zones = list(board.Zones())
        if len(zones) > 4096:
            raise ValueError('native_zone_inventory_bound')
        resolver = fr._foreign_clearance_resolver(board)
        indexes, stack_cache, rule_cache = {}, {}, {}
        native_minimum = int(getattr(board.GetDesignSettings(), 'm_MinClearance', 0))
        result['live_copper_count'] = len(tracks)
        result['enabled_faces'] = [board.GetLayerName(f) for f in faces]

        def snapshot(face, code):
            key = (int(face), code)
            if key not in indexes:
                budget()
                zi, ci = fr._identified_foreign_shape_indexes(board, face, {code})
                unknown = _audit_index(board_items, face, code, ci)
                ordinary = []
                for zone in zones:
                    budget()
                    if (zone.GetIsRuleArea() or zone.GetNetCode() == code
                            or not zone.IsOnLayer(face)
                            or fr._zone_is_route_reservation(board, zone, face)):
                        continue
                    try:
                        poly = zone.GetFilledPolysList(face)
                        if not zone.IsFilled() or poly.OutlineCount() <= 0:
                            raise ValueError('ordinary_foreign_zone_fill_unavailable')
                        ordinary.append((poly, poly.BBox(), dict(kind='ordinary_filled_zone',
                            uuid=_uid(zone), net=zone.GetNetname(), name=zone.GetZoneName(),
                            layer=board.GetLayerName(face), protected_reservation=False,
                            geometry_basis='current_native_positive_fill'),
                            max(int(zone.GetLocalClearance()), resolver(zone, face))))
                    except Exception as exc:
                        unknown.append(dict(uuid=_uid(zone), kind='zone', error=str(exc)))
                indexes[key] = (zi, ci, ordinary, unknown)
            budget()
            return indexes[key]

        def record_hits(item_row, face_row, hits):
            for raw in hits:
                hit = dict(raw)
                hit.update(subject_uuid=item_row['uuid'], subject_net=item_row['net'],
                    subject_owner=labels.get(item_row['uuid']), other_uuid=hit.get('uuid'),
                    other_net=hit.get('net'), other_owner=labels.get(hit.get('uuid'),
                        labels.get(hit.get('footprint_uuid'))),
                    layer=board.GetLayerName(face_row['layer_id']))
                if (hit.get('contact') == 'geometry_unknown'
                        or hit.get('native_identity_unavailable') or not hit.get('uuid')):
                    face_row['unknowns'].append(hit)
                elif hit.get('kind') in ('zone', 'ordinary_filled_zone'):
                    hit['protected_reservation'] = hit.get('kind') == 'zone'
                    hit['waived'] = False
                    face_row['zone_blockers_raw'].append(hit)
                    result['zone_blockers_raw'].append(hit)
                else:
                    face_row['hard_blockers'].append(hit)
                    result['hard_blockers'].append(hit)

        for key in copper_uuids:
            row = dict(uuid=key, owner=labels.get(key), complete=False, faces=[])
            result['items'].append(row)
            try:
                budget()
                item = live[key]
                result['observed_copper_uuids'].append(key)
                kind, code = item.GetClass(), int(item.GetNetCode())
                if kind not in ('PCB_TRACK', 'PCB_ARC', 'PCB_VIA') or code <= 0:
                    raise ValueError('actual_netted_native_track_arc_or_via_required')
                row.update(kind=kind, net=item.GetNetname())
                isvia = kind == 'PCB_VIA'
                active = [f for f in faces if item.IsOnLayer(f)] if isvia else [item.GetLayer()]
                if not active or any(f not in faces for f in active):
                    raise ValueError('actual_enabled_copper_face_required')
                widths = {int(f): int(item.GetWidth(f) if isvia else item.GetWidth()) for f in active}
                if min(widths.values()) <= 0:
                    raise ValueError('actual_positive_native_copper_width_required')
                stacks = {}
                if isvia:
                    # The retained diagnostic owns circular full-stack queries.
                    # Distinct native face diameters are queried independently;
                    # only each actual participating face is taken from its run.
                    for width in sorted(set(widths.values())):
                        budget()
                        stacks[width] = via_stack.inspect(board, item.GetPosition(), width,
                            max(clearance_nm, native_minimum,
                                *(resolver(item, f) for f in active)), code,
                            timeout_s=min(5., deadline-time.monotonic()),
                            max_blockers_per_layer=max_blockers_per_layer,
                            shape_cache=stack_cache)
                for face in active:
                    layer = dict(layer_id=int(face), layer=board.GetLayerName(face),
                        width_nm=widths[int(face)], complete=False, hard_blockers=[],
                        zone_blockers_raw=[], unknowns=[], truncated=False)
                    row['faces'].append(layer)
                    try:
                        budget()
                        zi, ci, ordinary, unknown = snapshot(face, code)
                        layer['unknowns'].extend(unknown)
                        width = widths[int(face)]
                        clearance = max(clearance_nm, native_minimum, resolver(item, face))
                        layer['effective_clearance_nm'] = clearance
                        shape = item.GetEffectiveShape(face)
                        if shape is None:
                            raise ValueError('actual_native_shape_unavailable')
                        shape.BBox()
                        if isvia:
                            at = item.GetPosition()
                            if shape.Type() != p.SH_CIRCLE:
                                raise ValueError('unsupported_non_circular_native_via_land')
                            expected = p.SHAPE_CIRCLE(at, width//2).BBox()
                            actual = shape.BBox()
                            if (actual.GetX(), actual.GetY(), actual.GetWidth(), actual.GetHeight()) != (
                                    expected.GetX(), expected.GetY(), expected.GetWidth(), expected.GetHeight()):
                                raise ValueError('native_via_width_shape_mismatch')
                            proof = stacks[width]
                            observed = next((f for f in proof['layers'] if f['layer_id'] == int(face)), None)
                            if observed is None:
                                raise ValueError('via_face_inventory_unavailable')
                            layer['unknowns'].extend(observed.get('unknown_native_shapes', []))
                            layer['unknowns'].extend(dict(error=e) for e in proof['errors'])
                            if observed.get('error'):
                                layer['unknowns'].append(dict(error=observed['error']))
                            layer['truncated'] = observed['truncated']
                            if not observed['complete']:
                                layer['unknowns'].append(dict(reason='via_native_face_inventory_incomplete'))
                            hits = [h for h in observed['blockers']
                                    if h.get('kind') != 'native_track_rule_area']
                            # A track-only prohibition is NOT a via prohibition.
                            # Reuse the exact permission-area engine at zero
                            # invented boundary clearance, then label its cause.
                            via_rows = [(r['shape'], r['shape'].BBox(),
                                dict(r['identity'], kind='native_track_rule_area'), 0)
                                for r in areas.areas(board, 'vias', cache=rule_cache)
                                if face in r['layers']]
                            rule_hits = fr._snapshot_foreign_blockers(at, at, width, 0,
                                via_rows, [], limit=max_blockers_per_layer+1, _native_shape=shape)
                            for hit in rule_hits:
                                hit['kind'] = 'native_via_rule_area'
                            hits += rule_hits
                            start = end = at
                        else:
                            start, end = item.GetStart(), item.GetEnd()
                            hits = fr._snapshot_foreign_blockers(start, end, width, clearance,
                                zi, ci, limit=max_blockers_per_layer+1, _native_shape=shape)
                        hits += fr._snapshot_foreign_blockers(start, end, width, clearance,
                            ordinary, [], limit=max_blockers_per_layer+1, _native_shape=shape)
                        if len(hits) > max_blockers_per_layer:
                            layer['truncated'] = True
                        record_hits(row, layer, hits[:max_blockers_per_layer])
                        budget()
                        layer['complete'] = not layer['unknowns'] and not layer['truncated']
                    except Exception as exc:
                        layer['unknowns'].append(dict(error=type(exc).__name__+':'+str(exc)))
                row['complete'] = len(row['faces']) == len(active) and all(f['complete'] for f in row['faces'])
                if row['complete']:
                    result['completed_copper_uuids'].append(key)
            except Exception as exc:
                row['error'] = type(exc).__name__+':'+str(exc)
            for face in row['faces']:
                for unknown in face['unknowns']:
                    result['unknowns'].append(dict(unknown, subject_uuid=key, layer=face['layer']))
            if row.get('error'):
                result['unknowns'].append(dict(subject_uuid=key, error=row['error']))
        result['complete'] = (len(result['completed_copper_uuids']) == len(copper_uuids)
                              and not result['unknowns'] and time.monotonic() < deadline)
    except Exception as exc:
        result['errors'].append(type(exc).__name__+':'+str(exc))
    result['incomplete_copper_uuids'] = [k for k in requested if k not in result['completed_copper_uuids']]
    result['hard_interference_detected'] = bool(result['hard_blockers'])
    result['raw_zone_interference_detected'] = bool(result['zone_blockers_raw'])
    result['no_hard_foreign_interference_observed'] = bool(result['complete'] and not result['hard_blockers'])
    result['elapsed_s'] = time.monotonic()-started
    return result
