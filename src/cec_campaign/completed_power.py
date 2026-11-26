"""Receive replacement conductors from completed native copper and source ratings.

The old location/area of a pour is not a current requirement.  A replacement
may remove it completely when a connected conservative native copper core
carries the entire unchanged current between the authoritative terminals.
No parallel sharing or vertical barrel capacity is inferred by this proof.
"""
from __future__ import annotations

import hashlib
import math
import time

from .identity import digest, require


def _terminal(pad):
    fp=pad.GetParentFootprint()
    return dict(uuid=str(pad.m_Uuid.AsString()),footprint_uuid=str(fp.m_Uuid.AsString()),
                ref=str(fp.GetReference()),pad=str(pad.GetNumber()),net=str(pad.GetNetname()))


def _zone_inventory(board):
    return {str(z.m_Uuid.AsString()):dict(net=str(z.GetNetname()),
        outline=z.Outline().Format(),layers=tuple(int(l)for l in z.GetLayerSet().CuStack()),
        fill=tuple((int(l),bool(z.HasFilledPolysForLayer(l)),z.GetFilledPolysList(l).Format())
                   for l in z.GetLayerSet().CuStack()))
        for z in board.Zones()if not z.GetIsRuleArea()and z.GetNetname()and z.GetNetname()!='GND'}


def changed_pour_nets(before,after):
    a,b=map(_zone_inventory,(before,after))
    return sorted({row['net']for key in a.keys()|b.keys()if a.get(key)!=b.get(key)
                   for row in(a.get(key),b.get(key))if row})


def transport_terminals(pads,*,board_hint=None):
    """Resolve actual manufacturer pin functions, never infer loads from refdes.

    A source/sink *component* declaration can include both VIN and an enable
    on the same net. Its control/measurement land is not another aggregate
    load. Keep unknown packages/pins conservative; all terminal connectivity
    and local branch/process requirements still receive separate checks.
    """
    import cec_device_power_roles as roles
    return roles.transport_terminals(pads,board_hint=board_hint)


def _conductor_requirements(board,net,authority,profile,board_hint):
    import cec_constraints as constraints
    import cec_fab_profile as fab
    import cec_fab_check as factory
    import cec_route_dimensions as dimensions
    # Formal routing roles are unchanged process authority. Ordinary SIG
    # faces may carry a supply; dedicated reference planes cannot provide
    # an alternative rated path simply because they are enabled copper.
    enabled=set(fab.enabled_copper_layers(board))
    layers=tuple(layer for layer in fab.routing_layers(board,hint=board_hint,include_power=True)
                 if layer in enabled and fab.copper_layer_role(
                     board,layer,hint=board_hint,profile_name=profile)!='GND')
    require(layers,'replacement_current_permitted_routing_faces_missing')
    rises=[30.,constraints._param('trace-width-high-current','rise_c',30.)]
    if 'rise_c'in authority:rises.append(authority['rise_c'])
    require(all(type(value)in(int,float)and math.isfinite(value)and value>0 for value in rises),
            'positive_source_current_temperature_rise_required')
    rise=min(rises)
    ipc=dimensions.current_trace_widths(authority,layers,profile,rise_c=rise)
    limits=dimensions.source_board_limits(board,board.GetFileName())
    fabrication=fab.get_profile(profile)
    require(fabrication.get('vendor')in factory.PROFILES,'replacement_current_process_profile_missing')
    process={layer:factory.profile_rules(factory.PROFILES[fabrication['vendor']],
        fab.stackup_oz(profile)[layer],fabrication)['track']for layer in layers}
    widths={layer:max(float(value),limits['track_width'],float(process[layer]))
            for layer,value in ipc.items()}
    # CEC's separate conformance rule ratifies the project track/via sizes.
    # Bind that exact authority, but do not invent a zone-neck minimum from
    # an interactive track default. Actual routed features must still pass
    # their stronger track/via rule and native custom constraints separately.
    project=dimensions.NetclassTable.from_board_path(board.GetFileName()).resolve(net)
    return dict(required_by_layer_mm=widths,ipc_by_layer_mm=ipc,rise_c=rise,
        permitted_routing_layers=layers,
        layer_roles={layer:fab.copper_layer_role(board,layer,hint=board_hint,profile_name=profile)
                     for layer in fab.enabled_copper_layers(board)},
        source_process_floors_mm=limits,fabrication_track_floors_mm=process,
        project_track_via_spec=project,project_track_via_minima_received_separately=True)


def _model(board,net,board_hint):
    import cec_current_topology as topology
    import cec_fab_profile as fab
    import cec_route_dimensions as dimensions
    domains=topology.board_current_domains(board,board_hint=board_hint)
    domain=domains.get(net)
    if domain and domain.get('complete'):
        authority=topology.current_contract_for_net(net,board_hint,domains)
        sources=set(domain['source_refs']);sinks=set(domain['sink_refs'])
        role='whole_current_source_sink'
    else:
        # A distributed supply has an executable budget but no declared
        # directional terminals. Carry its WHOLE budget to every terminal;
        # never invent lower branch currents or parallel current allocation.
        supplies=topology.distributed_supply_contracts(board,board_hint,include_nets=[net])
        row=supplies['contracts'].get(net)
        require(row is not None,'replacement_pour_current_authority_missing:'+net)
        authority=row['current_authority'];sources=sinks=None
        role='whole_current_all_terminal'
    require(type(authority)is dict and type(authority.get('amps'))in(int,float)
            and math.isfinite(authority['amps'])and authority['amps']>0,
            'positive_unchanged_replacement_current_required:'+net)
    profile=fab.active_profile_name(board,hint=board_hint)
    require(profile is not None,'replacement_current_fabrication_profile_missing')
    conductor=_conductor_requirements(board,net,authority,profile,board_hint)
    pads=[p for fp in board.GetFootprints()for p in fp.Pads()if p.GetNetname()==net]
    pads,nontransport=transport_terminals(pads,board_hint=board_hint)
    src=[p for p in pads if sources is None or p.GetParentFootprint().GetReference()in sources]
    dst=[p for p in pads if sinks is None or p.GetParentFootprint().GetReference()in sinks]
    require(src and dst,'complete_replacement_current_terminals_required:'+net)
    return dict(net=net,current_authority=authority,profile=profile,**conductor,
                role=role,source_terminals=sorted((_terminal(p)for p in src),key=lambda r:r['uuid']),
                sink_terminals=sorted((_terminal(p)for p in dst),key=lambda r:r['uuid']),
                manufacturer_nontransport_terminals=nontransport),src,dst


def _erode(shape,radius_nm):
    # GEOS represents round arcs with chords. Enlarge the radius so even
    # each chord's nearest point excludes the required full radius. Native
    # lower copper bounds and an additional integer guard precede this step.
    radius=math.ceil((radius_nm+2)/math.cos(math.pi/128))
    return shape.buffer(-radius,resolution=32,join_style=1),radius


def qualify(board,net,model,source_pads,sink_pads,*,deadline):
    """Native lower-bound rolling-width certificate, independently per face.

    Every source/sink pair needs one full-current path; capacities on different
    faces/branches are never summed. A pad contributes its real face copper,
    not a guessed pad-centre or an ideal inter-layer stitch.
    """
    import cec_kelvin_copper_cut as native
    from shapely.ops import unary_union
    work=native._Work(deadline);rows=[];covered=set()
    demands={(str(a.m_Uuid.AsString()),str(b.m_Uuid.AsString()))
             for a in source_pads for b in sink_pads if a!=b}
    require(demands,'distinct_replacement_current_terminals_required')
    all_pads=[p for fp in board.GetFootprints()for p in fp.Pads()]
    all_items=[*board.GetTracks(),*all_pads]
    require(len(all_items)<=16384,'bounded_completed_current_inventory_required')
    drilled=[p for p in all_items if(p.GetClass()=='PCB_VIA'
        or p.GetClass()=='PAD'and(p.GetDrillSize().x>0 or p.GetDrillSize().y>0))]
    for layer_name,width_mm in model['required_by_layer_mm'].items():
        work.tick();layer=board.GetLayerID(layer_name)
        if layer<0 or not board.IsLayerEnabled(layer):continue
        pads=[p for p in source_pads+sink_pads if p.IsOnLayer(layer)]
        if not pads:continue
        shapes=[];ids=[]
        for item in all_items:
            work.tick()
            if item.GetNetname()==net and item.IsOnLayer(layer):
                shapes.append(native._shape(item,layer,False,work));ids.append(str(item.m_Uuid.AsString()))
        for zone in board.Zones():
            work.tick()
            if zone.GetNetname()==net and not zone.GetIsRuleArea()and zone.IsOnLayer(layer):
                require(zone.IsFilled()and zone.HasFilledPolysForLayer(layer),
                        'completed_current_requires_actual_native_fill:'+net)
                shapes.append(native._filled_shape(zone,layer,False,work));ids.append(str(zone.m_Uuid.AsString()))
        if not shapes:continue
        material=unary_union(shapes)
        holes=[native._hole(p,True,work)for p in drilled]
        if holes:material=material.difference(unary_union(holes))
        require(material.is_valid,'invalid_completed_native_current_union')
        core,radius=_erode(material,width_mm*1e6/2)
        components=native._parts(core);contacts={};contact_limits=[]
        for pad in pads:
            terminal=native._shape(pad,layer,False,work)
            terminal_core,_=_erode(terminal,width_mm*1e6/2)
            if terminal_core.is_empty:
                contact_limits.append(dict(**_terminal(pad),
                    reason='terminal_not_covered_by_full_width_certificate',
                    required_width_mm=width_mm,
                    native_contact_bounds_mm=[v/1e6 for v in terminal.bounds],
                    local_contact_or_barrel_capacity_qualified=False))
            contacts[str(pad.m_Uuid.AsString())]={i for i,part in enumerate(components)
                if not terminal_core.is_empty and part.intersection(terminal_core).area>0}
        connected={pair for pair in demands if contacts.get(pair[0],set())&contacts.get(pair[1],set())}
        covered.update(connected)
        rows.append(dict(layer=layer_name,required_width_mm=width_mm,conservative_radius_nm=radius,
            native_conductor_uuids=sorted(ids),material_lower_sha256=hashlib.sha256(material.wkb).hexdigest(),
            rated_core_sha256=hashlib.sha256(core.wkb).hexdigest(),rated_components=len(components),
            terminal_contact_proof_limits=contact_limits,
            satisfied_terminal_pairs=[list(pair)for pair in sorted(connected)]))
    native._validate_linear_epochs(work)
    missing=sorted(demands-covered)
    return dict(ok=not missing,complete=True,model=model,faces=rows,
        missing_full_current_terminal_pairs=[list(p)for p in missing],
        terminal_contact_proof_limits=[dict(layer=row['layer'],**contact)
            for row in rows for contact in row['terminal_contact_proof_limits']],
        missing_certificate_is_not_a_located_bottleneck_diagnosis=True,
        entire_current_per_path=True,parallel_capacity_summed=False,barrel_capacity_credited=False,
        source_material_location_preserved=False,capacity_basis='native_lower_copper_full_IPC_width_continuous_core',
        clearance_and_kelvin_received_separately=True,component_thermal_qualification=False,release_authority=False)


def receive(source,candidate,*,board_hint):
    from .bulk_receiving import _boards
    result=dict(ok=False,complete=False,errors=[],release_authority=False)
    started=time.monotonic();deadline=started+8.
    try:
        old,new=_boards(source,candidate);nets=changed_pour_nets(old,new);proofs=[]
        for net in nets:
            require(time.monotonic()<deadline,'completed_replacement_current_deadline')
            a,_,_=_model(old,net,board_hint);b,src,dst=_model(new,net,board_hint)
            require(digest(a)==digest(b),'replacement_current_or_terminal_authority_changed:'+net)
            proofs.append(qualify(new,net,b,src,dst,deadline=deadline))
        result.update(ok=all(p['ok']for p in proofs),complete=True,
            scope='independent_completed_replacement_power_conductors',changed_power_pour_nets=nets,
            nets=proofs,no_changed_power_pours=not nets,all_changed_pour_current_paths_qualified=bool(nets)and all(p['ok']for p in proofs),
            thermal_and_native_clearance_gates_required=True)
        if not result['ok']:
            result['errors'].append('replacement_full_current_path_not_certified')
            if any(p['terminal_contact_proof_limits']for p in proofs):
                result['errors'].append('terminal_contact_capacity_proof_required')
    except (ValueError,TypeError,KeyError,RuntimeError)as exc:
        result['errors'].append(str(exc))
    result['elapsed_s']=round(time.monotonic()-started,6)
    return result
