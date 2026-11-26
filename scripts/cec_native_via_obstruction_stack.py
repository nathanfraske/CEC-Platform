"""Bounded read-only copper-layer causes, never through-via admission.

The ordinary via guard deliberately fails fast. Its first F.Cu obstruction
is not the complete set of obstacles to a through hole. This diagnostic
queries every enabled face without deleting the first blocker. Fabrication,
pad/assembly exclusion, drills, reservations and returns remain independent
guards; an empty layer stack is explicitly NOT permission to place a via.
"""
import math
import time
import pcbnew
import cec_fr as fr


def inspect(board, at, diameter_nm, clearance_nm, net_code, *, timeout_s=1.,
            max_blockers_per_layer=64, shape_cache=None):
    result = dict(complete=False, layers=[], errors=[],
        scope='all_enabled_native_foreign_copper_layers_only',
        all_guard_categories_complete=False, via_admitted=False,
        empty_layer_stack_is_not_via_clearance_or_process_authority=True)
    try:
        if (type(diameter_nm) is not int or not 0 < diameter_nm <= 10000000
                or type(clearance_nm) is not int or not 0 <= clearance_nm <= 10000000
                or type(net_code) is not int or net_code <= 0
                or type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or not 0 < timeout_s <= 5.
                or type(max_blockers_per_layer) is not int or not 1 <= max_blockers_per_layer <= 128):
            raise ValueError('bounded_native_via_layer_diagnostic_required')
        deadline = time.monotonic()+timeout_s
        faces = list(board.GetEnabledLayers().CuStack())
        if not 1 <= len(faces) <= 32:
            raise ValueError('bounded_enabled_native_copper_layers_required')
        if sum(1 for fp in board.GetFootprints() for p in fp.Pads())+len(list(board.GetTracks())) > 16384:
            raise ValueError('native_via_layer_material_inventory_bound')
        cache = {} if shape_cache is None else shape_cache
        circle = pcbnew.SHAPE_CIRCLE(at, diameter_nm//2)
        for face in faces:
            row = dict(layer_id=int(face), layer=board.GetLayerName(face), complete=False, blockers=[], truncated=False)
            result['layers'].append(row)
            if time.monotonic() >= deadline:
                row['error'] = 'native_via_layer_diagnostic_deadline'
                continue
            try:
                key = ('via_layer_failure_stack', int(face), int(net_code))
                if key not in cache:
                    # The optional cache belongs exclusively to an immutable
                    # read-only caller transaction, never a routing mutation.
                    unknown=[]
                    # The fast snapshot historically skips a few unsupported
                    # pad/graphic adapters. That is not a complete diagnostic
                    # inventory: audit those native shapes independently.
                    items=[p for fp in board.GetFootprints() for p in fp.Pads()]
                    items+=list(board.GetTracks())
                    items+=[g for fp in board.GetFootprints() for g in fp.GraphicalItems()]
                    items+=list(board.GetDrawings())
                    for item in items:
                        try:
                            if item.GetClass()=='PAD' and item.HasHole():
                                # Drilled walls exist on every face, including
                                # own-net PTHs and NPTHs with no copper shape.
                                hole=item.GetEffectiveHoleShape()
                                if hole is None:raise ValueError('native_hole_shape_missing')
                                hole.BBox()
                            is_graphic=not hasattr(item,'GetNetCode')
                            if not item.IsOnLayer(face) or not is_graphic and item.GetNetCode()==net_code:
                                continue
                            shape=item.GetEffectiveShape() if is_graphic else item.GetEffectiveShape(face)
                            if shape is None:raise ValueError('native_shape_missing')
                            shape.BBox()
                        except Exception as exc:
                            try:uid=item.m_Uuid.AsString()
                            except Exception:uid=None
                            unknown.append(dict(uuid=uid,error_type=type(exc).__name__))
                    cache[key] = (fr._identified_foreign_shape_indexes(board, face, {net_code}),unknown)
                (zones, copper), unknown = cache[key]
                hits = fr._snapshot_foreign_blockers(at, at, diameter_nm, clearance_nm,
                    zones, copper, limit=max_blockers_per_layer+1, _native_shape=circle)
                row['truncated'] = len(hits) > max_blockers_per_layer
                row['blockers'] = hits[:max_blockers_per_layer]
                row['unknown_native_shapes']=unknown[:128]
                row['complete'] = not unknown and not row['truncated'] and not any(
                    h.get('contact') == 'geometry_unknown' or h.get('native_identity_unavailable') for h in hits)
            except Exception as exc:
                row['error'] = type(exc).__name__+':'+str(exc)
        result['complete'] = len(result['layers']) == len(faces) and all(r['complete'] for r in result['layers'])
        result['queried_enabled_copper_layers'] = [r['layer'] for r in result['layers'] if r['complete']]
        result['distinct_copper_blocker_uuids'] = sorted({h['uuid'] for r in result['layers'] for h in r['blockers'] if h.get('uuid')})
        result['first_layer_only_is_not_a_sole_blocker_proof'] = True
    except Exception as exc:
        result['errors'].append(type(exc).__name__+':'+str(exc))
    return result


def preflight(board, via_uuids, clearance_nm, *, plane_policy='strict', timeout_s=3.):
    """Read-only post-construction landing screen for actual new/moved vias.

    Call AFTER all copper/poses have been constructed, before saving.  This
    reuses the ordinary full via guard and complete all-face obstruction
    inventory; it is not a new collision engine.  Only uniform circular full
    through lands are covered.  UUIDs identify live objects, never permission
    to skip a face, infer fabrication authority, or reuse an existing hole in
    final receiving.  Final true-absence/process/native DRC remain required.

    ``private_antipad_debt`` explicitly defers ONLY ordinary foreign zones.
    Protected/reserved zones, all non-plane copper, holes and rule areas are
    still checked.  No admission/current/material authority follows a pass.
    For Source-positive reservation geometry, use the existing frozen-zone
    context around this call; no cached final antipad proves true absence.
    """
    result=dict(complete=False,ok=False,rows=[],errors=[],plane_policy=plane_policy,
        scope='actual_live_uniform_through_via_early_landing_preflight',
        process_or_fabrication_authority=False,material_or_current_authority=False,
        final_true_absent_process_and_native_DRC_required=True,release_authority=False)
    try:
        if (type(via_uuids)is not list or not 1<=len(via_uuids)<=128
                or any(type(k)is not str or not k for k in via_uuids)
                or len(set(via_uuids))!=len(via_uuids)
                or type(clearance_nm)is not int or not 0<clearance_nm<=10000000
                or plane_policy not in ('strict','private_antipad_debt')
                or type(timeout_s)not in (int,float)or not math.isfinite(timeout_s)
                or not 0<timeout_s<=5.):
            raise ValueError('bounded_explicit_live_via_preflight_required')
        deadline=time.monotonic()+timeout_s
        items=list(board.GetTracks());live={str(q.m_Uuid.AsString()):q for q in items}
        if len(live)!=len(items):raise ValueError('ambiguous_actual_copper_uuid')
        faces=list(board.GetEnabledLayers().CuStack())
        if not 1<=len(faces)<=32:raise ValueError('bounded_enabled_native_copper_layers_required')
        clearance=fr._foreign_clearance_resolver(board)
        for key in via_uuids:
            row=dict(uuid=key,complete=False,clear=False,ordinary_plane_debt=[])
            result['rows'].append(row)
            try:
                if time.monotonic()>=deadline:raise ValueError('via_preflight_deadline')
                via=live[key]
                if (via.GetClass()!='PCB_VIA' or via.GetViaType()!=pcbnew.VIATYPE_THROUGH
                        or via.TopLayer()!=pcbnew.F_Cu or via.BottomLayer()!=pcbnew.B_Cu
                        or set(via.GetLayerSet().CuStack())!=set(faces)
                        or via.Padstack().Mode()not in(pcbnew.PADSTACK.MODE_NORMAL,pcbnew.PADSTACK.MODE_FRONT_INNER_BACK)
                        or via.GetNetCode()<=0 or via.GetDrillValue()<=0):
                    raise ValueError('actual_uniform_circular_full_through_via_required')
                widths={int(face):int(via.GetWidth(face))for face in faces}
                if len(set(widths.values()))!=1 or min(widths.values())<=via.GetDrillValue():
                    raise ValueError('uniform_actual_through_lands_required')
                diameter=next(iter(widths.values()));at=via.GetPosition();code=int(via.GetNetCode())
                effective_clearance=max(clearance_nm,
                    int(getattr(board.GetDesignSettings(),'m_MinClearance',0)),
                    *(clearance(via,face)for face in faces))
                expected=pcbnew.SHAPE_CIRCLE(at,diameter//2).BBox()
                for face in faces:
                    shape=via.GetEffectiveShape(face)
                    box=shape.BBox()
                    if (shape.Type()!=pcbnew.SH_CIRCLE or
                            (box.GetX(),box.GetY(),box.GetWidth(),box.GetHeight())!=
                            (expected.GetX(),expected.GetY(),expected.GetWidth(),expected.GetHeight())):
                        raise ValueError('actual_native_via_circle_required_on_every_face')
                row.update(at_nm=[at.x,at.y],net=via.GetNetname(),diameter_nm=diameter,
                    drill_nm=via.GetDrillValue(),requested_clearance_nm=clearance_nm,
                    actual_bound_clearance_nm=effective_clearance,
                    enabled_faces=[board.GetLayerName(f)for f in faces])
                # existing_via_uuid identifies the live object for self-hole
                # exclusion ONLY.  Every foreign face and other hole remains
                # checked; ordinary floors are independently received later.
                guard_report={}
                full=fr._via_spot_clear(board,at,diameter,effective_clearance,{code},
                    drill_nm=via.GetDrillValue(),net_code=code,existing_via_uuid=key,
                    report=guard_report)
                row['ordinary_full_guard']=guard_report
                remaining=deadline-time.monotonic()
                if remaining<=0:raise ValueError('via_preflight_deadline')
                stack=inspect(board,at,diameter,effective_clearance,code,timeout_s=min(5.,remaining))
                row['all_face_inventory']=stack
                ordinary=[];unknown=[]
                for zone in board.Zones():
                    if zone.GetIsRuleArea()or zone.GetNetCode()==code:continue
                    for face in faces:
                        if not zone.IsOnLayer(face)or fr._zone_is_route_reservation(board,zone,face):continue
                        identity=dict(kind='ordinary_filled_zone',uuid=str(zone.m_Uuid.AsString()),
                            net=zone.GetNetname(),layer=board.GetLayerName(face))
                        if plane_policy=='private_antipad_debt':
                            row['ordinary_plane_debt'].append(identity)
                            continue
                        try:
                            shape=zone.GetFilledPolysList(face)
                            if not zone.IsFilled()or shape.OutlineCount()<=0:
                                raise ValueError('ordinary_foreign_plane_fill_unavailable')
                            ordinary.append((shape,shape.BBox(),identity,max(zone.GetLocalClearance(),clearance(zone,face))))
                        except Exception as exc:unknown.append(dict(identity,error=type(exc).__name__+':'+str(exc)))
                circle=pcbnew.SHAPE_CIRCLE(at,diameter//2)
                row['ordinary_plane_blockers']=fr._snapshot_foreign_blockers(at,at,diameter,
                    effective_clearance,ordinary,[],limit=129,_native_shape=circle)
                row['ordinary_plane_unknown']=unknown
                row['complete']=stack['complete']and not unknown and time.monotonic()<deadline
                row['clear']=bool(row['complete']and full and not row['ordinary_plane_blockers']
                    and not any(q['blockers']for q in stack['layers']))
            except Exception as exc:
                row['error']=type(exc).__name__+':'+str(exc)
        result['complete']=len(result['rows'])==len(via_uuids)and all(r['complete']for r in result['rows'])
        result['ok']=result['complete']and all(r['clear']for r in result['rows'])
    except Exception as exc:
        result['errors'].append(type(exc).__name__+':'+str(exc))
    return result


def enrich_pair_refusal(board, pair, result, *, max_fields=2, timeout_s=1.):
    """Attach a bounded parent-state stack after the route has rolled back.

    Only sampled failed transition fields are covered, not the full search
    domain or the temporary failed fan-in geometry. This does not rerun the
    search or alter a refusal, successful route, board, or admission predicate.
    """
    if not result.get('refused'):
        return
    portal = result.get('portal_evidence')
    if not isinstance(portal, dict):
        return
    geometry = portal.get('signal_via') or {}
    if type(geometry.get('diameter_mm')) not in (int, float):
        return
    try:
        if type(max_fields) is not int or not 1 <= max_fields <= 4 or not 0 < timeout_s <= 2.:
            raise ValueError('bounded_pair_refusal_layer_diagnostic_required')
        candidates, seen = [], set()
        for label, screen in (portal.get('screened') or {}).items():
            for witness in [*(screen.get('reason_diverse_rejected') or ()), *(screen.get('nearest_rejected') or ())]:
                transition = witness.get('transition') or {}
                row = witness.get('portal') or {}
                if not transition or not row.get('p') or not row.get('n'):
                    continue
                points = tuple(tuple(float(v) for v in row[k]) for k in ('p', 'n'))
                if any(len(p) != 2 or any(not math.isfinite(v) for v in p) for p in points):
                    continue
                if points in seen:
                    continue
                seen.add(points)
                candidates.append(dict(label=label, points=points, first_guard_failure=transition))
                break
        if not candidates:
            return
        r = dict(complete=True, scope='sampled_failed_fields_on_rolled_back_native_parent', fields=[],
            sampled_fields_only=True, full_search_domain_not_claimed=True,
            first_guard_failure_is_not_a_sole_blocker_proof=True,
            factory_drill_return_and_retirement_authority_not_granted=True)
        portal['matched_transition_native_failure_stacks'] = r
        deadline = time.monotonic()+timeout_s
        cache = {}
        for candidate in candidates[:max_fields]:
            member_rows = []
            for key, point in zip(('p', 'n'), candidate['points']):
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    member_rows.append(dict(member=key, complete=False, error='layer_stack_diagnostic_budget_exhausted'))
                    continue
                code = board.GetNetcodeFromNetname(pair[key])
                proof = inspect(board, pcbnew.VECTOR2I_MM(*point), round(geometry['diameter_mm']*1e6),
                    round(float(pair['clearance'])*1e6), int(code), timeout_s=min(1., remaining), shape_cache=cache)
                member_rows.append(dict(member=key, point_mm=point, complete=proof['complete'], stack=proof))
            r['fields'].append(dict(label=candidate['label'], first_guard_failure=candidate['first_guard_failure'],
                                    members=member_rows))
        r['complete'] = all(m['complete'] for field in r['fields'] for m in field['members'])
        r['sample_count'] = len(r['fields'])
    except Exception as exc:
        portal['matched_transition_native_failure_stacks'] = dict(complete=False,
            error=type(exc).__name__+':'+str(exc), diagnostic_only=True)
