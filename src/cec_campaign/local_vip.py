"""Explicit factory POFV lands under an existing literal Source group rule.

No ordinary floor, rule, pad, current requirement or Source object changes.
Group names are not authority: every newly scoped barrel has an exact typed
Source/template/owner binding which independent receiving rederives.
"""
from __future__ import annotations
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import time
import uuid
from typing import TypedDict, Literal

from .identity import require


class LocalVIPIntent(TypedDict):
    uuid: str
    authority: Literal['source']
    template_uuid: str
    group_uuid: str
    owner_footprint_uuid: str
    owner_pad_uuid: str
    profile: str
    net: str
    at_nm: list[int]
    diameter_nm: int
    drill_nm: int


def uid(item):return str(item.m_Uuid.AsString())


def rows(values):
    require(type(values)is list and len(values)<=256,'local_vip_bounded_explicit_inventory_required')
    result={}
    for row in values:
        require(type(row)is dict and set(row)==set(LocalVIPIntent.__annotations__),
                'local_vip_exact_intent_schema_required')
        require(all(type(row[k])is str and 0<len(row[k])<=4096 for k in
                    ('uuid','authority','template_uuid','group_uuid','owner_footprint_uuid','owner_pad_uuid','profile','net')),
                'local_vip_exact_native_scalars_required')
        for key in ('uuid','template_uuid','group_uuid','owner_footprint_uuid','owner_pad_uuid'):
            try:valid=str(uuid.UUID(row[key]))==row[key]
            except ValueError:valid=False
            require(valid,'local_vip_canonical_uuid_required')
        require(row['authority']=='source','local_vip_literal_source_template_required')
        require(type(row['at_nm'])is list and len(row['at_nm'])==2
                and all(type(v)is int and abs(v)<=2000000000 for v in row['at_nm']),
                'local_vip_exact_integer_position_required')
        require(all(type(row[k])is int and 0<row[k]<=1000000 for k in ('diameter_nm','drill_nm')),
                'local_vip_exact_integer_dimensions_required')
        require(row['uuid']not in result,'local_vip_duplicate_incoming_uuid')
        result[row['uuid']]=deepcopy(row)
    return result


def _context(source):
    from . import process_authority as process,bulk_receiving as bulk
    from .native import _native
    import cec_fab_profile as fab
    import cec_existing_local_pofv_pad_rule as legacy
    import cec_copper_echo as syntax
    binding=process.pin(source);process._validate_pin(binding)
    bulk._saved_group_layout(source)
    p,_=_native();board=p.LoadBoard(str(source));root,nodes=bulk._native_nodes(board)
    profile=fab.board_profile_name(board)
    require(profile in fab.PROFILES,'local_vip_registered_source_profile_required')
    factory=fab.get_profile(profile)
    require(factory.get('pofv')is True,'local_vip_registered_filled_capped_factory_required')
    process._profile(board,root,dict(kind='registered',property='CEC_FAB_PROFILE',value=profile))
    setup=next(row for row in root if isinstance(row,list)and row and row[0]=='setup')
    require(process._field(setup,'filling')==[['filling','yes']]
            and process._field(setup,'capping')==[['capping','yes']],
            'local_vip_actual_source_filled_capped_process_required')
    path=Path(source).with_suffix('.kicad_dru')
    require(path.is_file()and path.stat().st_size<=65536,'local_vip_existing_source_rule_required')
    content='\n'.join(line for line in path.read_text().splitlines()if not line.lstrip().startswith('#'))
    rule=legacy._local_rule(syntax._parse(syntax._TOKEN.findall('('+content+')')))
    require(rule is not None and len(rule)==6 and rule[2]==['condition','"'+legacy.CONDITION+'"'],
            'local_vip_existing_exact_source_group_rule_required')
    limits={}
    for field in rule[3:]:
        require(len(field)==3 and field[0]=='constraint'and field[1]in legacy.BARREL_CONSTRAINTS
                and field[1]not in limits and type(field[2])is list and len(field[2])==2
                and field[2][0]=='min'and field[2][1].endswith('mm'),
                'local_vip_existing_exact_source_group_rule_required')
        number=Decimal(field[2][1][:-2])*1000000
        require(number.is_finite()and number==number.to_integral_value()and 0<number<=1000000,
                'local_vip_exact_source_rule_dimensions_required')
        limits[field[1]]=int(number)
    require(set(limits)==legacy.BARREL_CONSTRAINTS and
            limits['hole_size']>=round(factory['pofv_drill_min_mm']*1e6)and
            limits['annular_width']>=round(factory['pofv_annular_min_mm']*1e6),
            'local_vip_source_rule_outside_registered_factory')
    groups=[g for g in board.Groups()if g.GetName()==legacy.GROUP]
    require(len(groups)<=1 and all(g.GetParentGroup()is None for g in groups),
            'local_vip_unambiguous_unnested_source_scope_required')
    if groups:
        require(all(q.GetClass()=='PCB_VIA'for q in groups[0].GetItems()),
                'local_vip_source_scope_requires_vias_only')
    return dict(binding=binding,board=board,nodes=nodes,profile=profile,limits=limits,
                source_group=groups[0]if groups else None)


def _owner(context,board,row):
    """An unchanged complete native Source package, not a ref/pad-size hint."""
    from . import bulk_receiving as bulk
    import pcbnew as p
    import cec_copper_echo as syntax
    source=context['board'];source_fps={uid(f):f for f in source.GetFootprints()}
    current_fps={uid(f):f for f in board.GetFootprints()}
    key=row['owner_footprint_uuid']
    require(key in source_fps and key in current_fps,'local_vip_actual_source_owner_required')
    _,native=bulk._native_nodes(board)
    require(syntax._freeze(native[key])==syntax._freeze(context['nodes'][key]),
            'local_vip_complete_source_owner_pose_or_definition_changed')
    matches=[q for q in current_fps[key].Pads()if uid(q)==row['owner_pad_uuid']]
    require(len(matches)==1,'local_vip_literal_source_pad_required')
    pad=matches[0]
    require(pad.GetNetname()==row['net']and pad.GetNetCode()>0
            and pad.GetAttribute()==p.PAD_ATTRIB_SMD and not pad.HasHole()
            and tuple(pad.GetLayerSet().CuStack())in((p.F_Cu,),(p.B_Cu,))
            and pad.GetShape()in(p.PAD_SHAPE_RECT,p.PAD_SHAPE_ROUNDRECT,p.PAD_SHAPE_CIRCLE,p.PAD_SHAPE_OVAL),
            'local_vip_assigned_same_net_standard_single_face_SMD_required')
    require(row['profile']==context['profile'],'local_vip_source_profile_mismatch')
    d,h=row['diameter_nm'],row['drill_nm'];limits=context['limits']
    import cec_fab_profile as fab
    require(d>=limits['via_diameter']and h>=limits['hole_size']and d-h>=2*limits['annular_width']
            and fab.pofv_dimensions(fab.get_profile(context['profile']),d/1e6,h/1e6)[0],
            'local_vip_dimensions_outside_source_rule_or_factory')
    # ERROR_OUTSIDE land minus ERROR_INSIDE actual pad: a certificate, never
    # a bounding box, center-only test or the general inspector's 1-um tol.
    land=p.PCB_VIA(board);land.SetPosition(p.VECTOR2I(*row['at_nm']));land.SetWidth(d)
    face=next(iter(pad.GetLayerSet().CuStack()));outside=p.SHAPE_POLY_SET()
    land.TransformShapeToPolygon(outside,face,0,1,p.ERROR_OUTSIDE)
    outside.BooleanSubtract(pad.GetEffectivePolygon(face,p.ERROR_INSIDE))
    require(outside.OutlineCount()==0,'local_vip_complete_native_land_not_inside_source_pad')
    # No second, partially overlapped land gets ownership through this one.
    circle=p.SHAPE_CIRCLE(p.VECTOR2I(*row['at_nm']),(d+1)//2)
    owners=[q for fp in board.GetFootprints()for q in fp.Pads()
        if any(q.GetEffectiveShape(layer).Collide(circle,0)for layer in q.GetLayerSet().CuStack())]
    require(len(owners)==1 and uid(owners[0])==uid(pad),'local_vip_unique_actual_surface_owner_required')
    return pad


def _all_ids(board):
    return {uid(q)for q in [*board.GetFootprints(),*board.GetTracks(),*board.Zones(),
        *board.GetDrawings(),*board.Groups(),*(q for fp in board.GetFootprints()
        for q in [*fp.Pads(),*fp.GetFields(),*fp.GraphicalItems()])]}


def _template(context,row):
    from . import process_authority as process
    source=context['board'];nodes=context['nodes']
    require(row['template_uuid']in nodes and nodes[row['template_uuid']][0]=='via',
            'local_vip_actual_source_via_template_required')
    via=next(q for q in source.GetTracks()if uid(q)==row['template_uuid'])
    node=nodes[row['template_uuid']]
    process._ordinary_via(source,via,node,via.GetWidth(via.TopLayer()),via.GetDrillValue())
    require(all(not process._field(node,key)or process._field(node,key)==[[key,'yes']]
                for key in('filling','capping')),'local_vip_source_template_overrides_filled_capped_process')
    return via


class _Permit:
    def __init__(self,binding,row):self.binding=deepcopy(binding);self.row=deepcopy(row)


def inspect_guard(permit,board,at,diameter_nm,drill_nm,net_code):
    """Re-derive all authority; neither a Boolean nor a fabricated token works."""
    from . import process_authority as process
    try:
        require(type(permit)is _Permit,'local_vip_verified_guard_context_required')
        process._validate_pin(permit.binding)
        row=rows([permit.row])[permit.row['uuid']]
        require(tuple(at)==tuple(row['at_nm'])and diameter_nm==row['diameter_nm']
                and drill_nm==row['drill_nm'],'local_vip_guard_geometry_binding_mismatch')
        context=_context(permit.binding['path']);pad=_owner(context,board,row)
        require(pad.GetNetCode()==net_code,'local_vip_guard_net_binding_mismatch')
        import cec_route_dimensions as dimensions
        require(dimensions.board_limits(board)==dimensions.board_limits(context['board']),
                'local_vip_ordinary_board_floors_changed')
        _template(context,row)
        return dict(source=context['binding'],owner_pad_uuid=uid(pad),profile=context['profile'],
            existing_rule_only=True,ordinary_floors_unchanged=True,native_containment_error_nm=1,
            current_qualified=False,release_authority=False)
    except (ValueError,TypeError,AttributeError,KeyError,RuntimeError):return None


def construct(source,board,values,*,deadline,prior_values=None):
    """Explicit native local VIP batch; mutation is rolled back on refusal."""
    import pcbnew as p
    import cec_fr as guard
    import cec_existing_local_pofv_pad_rule as legacy
    from . import process_authority as process,bulk_receiving as bulk
    intents=rows(values);require(intents,'local_vip_nonempty_construction_required')
    prior=rows([]if prior_values is None else prior_values)
    require(not intents.keys()&prior.keys(),'local_vip_prior_and_new_intents_must_be_disjoint')
    context=_context(source);before=_all_ids(board);source_ids=_all_ids(context['board'])
    if prior:
        _,current_nodes=bulk._native_nodes(board)
        verify(source,context['board'],board,context['nodes'],current_nodes,list(prior.values()),
            dict(kind='registered',property='CEC_FAB_PROFILE',value=context['profile']),literal_saved=False)
    group_ids={row['group_uuid']for row in intents.values()}
    require(len(group_ids)==1,'local_vip_one_exact_scope_group_required');group_id=next(iter(group_ids))
    original=context['source_group']
    require((original is None and group_id not in source_ids)or(original is not None and uid(original)==group_id),
            'local_vip_scope_group_source_binding_mismatch')
    current=[g for g in board.Groups()if g.GetName()==legacy.GROUP or uid(g)==group_id]
    require(len(current)<=1 and (not current or uid(current[0])==group_id and current[0].GetName()==legacy.GROUP
            and current[0].GetParentGroup()is None),'local_vip_unambiguous_live_scope_required')
    require(bool(current)or group_id not in before,'local_vip_live_scope_uuid_collision')
    inherited={uid(q)for q in original.GetItems()}if original is not None else set()
    require(not prior or all(row['group_uuid']==group_id for row in prior.values()),
            'local_vip_prior_scope_group_mismatch')
    require(not current or {uid(q)for q in current[0].GetItems()}==inherited|prior.keys(),
            'local_vip_live_scope_must_equal_received_source_before_batch')
    for row in intents.values():
        require(time.monotonic()<deadline,'local_vip_construction_deadline')
        require(row['uuid']not in before|source_ids and row['uuid']!=group_id,
                'local_vip_only_explicit_new_native_uuid_required')
        _owner(context,board,row);_template(context,row)
    group=current[0]if current else None;created_group=False;added=[]
    try:
        for row in intents.values():
            require(time.monotonic()<deadline,'local_vip_construction_deadline')
            at=p.VECTOR2I(*row['at_nm']);detail={}
            require(guard._edge_leg_clear(board,at,at,row['diameter_nm']//2),'local_vip_native_edge_guard_refused')
            require(guard._via_spot_clear(board,at,row['diameter_nm'],200000,{board.FindNet(row['net']).GetNetCode()},
                drill_nm=row['drill_nm'],net_code=board.FindNet(row['net']).GetNetCode(),
                factory_vip_context=_Permit(context['binding'],row),report=detail),
                'local_vip_native_all_layer_guard_refused:'+json.dumps(detail,sort_keys=True))
            via=_template(context,row).Duplicate();via.SetParent(board);via.m_Uuid.Clone(p.KIID(row['uuid']))
            via.SetPosition(at);via.SetNet(board.FindNet(row['net']));via.SetWidth(row['diameter_nm']);via.SetDrill(row['drill_nm'])
            board.Add(via);added.append(via)
        if group is None:
            group=p.PCB_GROUP(board);group.m_Uuid.Clone(p.KIID(group_id));group.SetName(legacy.GROUP);board.Add(group);created_group=True
        for via in added:group.AddItem(via)
        process._validate_pin(context['binding'])
        return dict(local_pofv_vias=list(intents.values()),added_uuids=[uid(q)for q in added]+([group_id]if created_group else []),
            actual_source_rule_profile_owner_and_native_seats_received=True,
            saved_independent_process_DRC_and_connectivity_required=True,current_qualified=False,release_authority=False)
    except Exception:
        for via in added:
            if group is not None and group.ContainsItem(via):group.RemoveItem(via)
            board.Delete(via)
        if created_group:board.Delete(group)
        raise


def verify(source,old,new,sn,cn,values,profile_binding,*,literal_saved=True):
    """Saved native independent proof for ONLY exact explicitly scoped new vias."""
    from . import process_authority as process
    import cec_existing_local_pofv_pad_rule as legacy
    import cec_copper_echo as syntax
    import cec_additive_route_receiving as literal
    intents=rows(values)
    if not intents:return {},[]
    context=_context(source)
    require(profile_binding==dict(kind='registered',property='CEC_FAB_PROFILE',value=context['profile']),
            'local_vip_exact_registered_source_profile_binding_required')
    group_ids={row['group_uuid']for row in intents.values()};require(len(group_ids)==1,'local_vip_one_exact_scope_group_required')
    group_id=next(iter(group_ids));original=context['source_group'];source_ids=_all_ids(old)
    require((original is None and group_id not in source_ids)or(original is not None and uid(original)==group_id),
            'local_vip_scope_group_source_binding_mismatch')
    groups=[g for g in new.Groups()if g.GetName()==legacy.GROUP or uid(g)==group_id]
    require(len(groups)==1 and uid(groups[0])==group_id and groups[0].GetName()==legacy.GROUP
            and groups[0].GetParentGroup()is None,'local_vip_exact_unnested_native_scope_required')
    inherited={uid(q)for q in original.GetItems()}if original is not None else set()
    require({uid(q)for q in groups[0].GetItems()}==inherited|intents.keys()
            and all(q.GetClass()=='PCB_VIA'for q in groups[0].GetItems()),
            'local_vip_exact_explicit_new_and_retained_source_scope_inventory_required')
    require(all(key in cn and syntax._freeze(sn[key])==syntax._freeze(cn[key])for key in inherited),
            'local_vip_retained_source_scope_material_changed')
    saved_nodes=literal._nodes(new.GetFileName())[1]if literal_saved else cn
    native={uid(q):q for q in new.GetTracks()};witnesses={};matches=[]
    for key,row in intents.items():
        require(key not in source_ids and key in cn and cn[key][0]=='via','local_vip_only_explicit_new_native_uuid_required')
        node=cn[key];via=native[key];_owner(context,new,row);template=_template(context,row)
        saved=saved_nodes.get(key)
        require(saved is not None and saved[0]=='via'and process._scalar(saved,'net')==row['net']
                and [[process._nm(v)for v in entry[1:]]for entry in process._field(saved,'at')]==[row['at_nm']]
                and process._nm(process._scalar(saved,'size'))==row['diameter_nm']
                and process._nm(process._scalar(saved,'drill'))==row['drill_nm'],
                'local_vip_literal_saved_binding_mismatch')
        require(list(via.GetPosition())==row['at_nm']and via.GetNetname()==row['net']
                and via.GetWidth(via.TopLayer())==row['diameter_nm']and via.GetDrillValue()==row['drill_nm'],
                'local_vip_saved_native_dimension_net_or_position_binding_mismatch')
        process._ordinary_via(new,via,node,row['diameter_nm'],row['drill_nm'])
        require(process._without(context['nodes'][uid(template)],{'uuid','net','at','size','drill'})==
                process._without(node,{'uuid','net','at','size','drill'}),
                'local_vip_complete_source_treatment_or_span_mismatch')
        require(via.GetParentGroup()is not None and groups[0].ContainsItem(via),
                'local_vip_actual_direct_group_membership_required')
        witnesses[key]=syntax._freeze(node)
        matches.append(dict(**row,complete_native_source_treatment_copied=True,complete_source_owner_unchanged=True,
            strict_native_containment_error_nm=1,existing_source_rule_sha256=context['binding']['companions']['.kicad_dru'],
            ordinary_source_floors_unchanged=True,factory_order_selection_and_tolerance_not_qualified=True,
            current_qualified=False,release_authority=False))
    process._validate_pin(context['binding'])
    return witnesses,matches


def packet(source,candidate,values):
    """Workbench receiving packet; no changed-net/layer zone authority guessed."""
    from . import process_authority as process,bulk_receiving as bulk
    context=_context(source);old=context['board'];new=__import__('pcbnew').LoadBoard(str(candidate))
    _,native=bulk._native_nodes(new);ground_layers={layer for layer,role in
        zip(old.GetEnabledLayers().CuStack(),__import__('cec_fab_profile').get_profile(context['profile'])['roles'])if role=='GND'}
    ground_nets={process._scalar(node,'net')for node in context['nodes'].values()if node[0]=='zone'
        and not process._rule(node)and old.GetLayerID(process._scalar(node,'layer'))in ground_layers}
    zones=[]
    for key,node in native.items():
        if key in context['nodes']or node[0]!='zone'or process._rule(node):continue
        matches=[(identity,parent)for identity,parent in context['nodes'].items()if parent[0]=='zone'
            and not process._rule(parent)and process._zone_process(parent)==process._zone_process(node)
            and process._scalar(parent,'net')==process._scalar(node,'net')
            and process._scalar(parent,'layer')==process._scalar(node,'layer')]
        require(matches,'local_vip_workbench_requires_exact_same_net_layer_source_zone_template')
        net=process._scalar(node,'net')
        zones.append(dict(uuid=key,authority='source',template_uuid=matches[0][0],name=process._scalar(node,'name'),
            net=net,native_layer=process._scalar(node,'layer'),outline_nm=process.outline_nm(node),
            net_role='ground'if net in ground_nets else'supply',allowed_signal_layers=[],allow_native_refill=True))
    return dict(schema=1,source=process.pin(source),candidate=process.pin(candidate),donors={},
        profile=dict(kind='registered',property='CEC_FAB_PROFILE',value=context['profile']),
        new_zones=zones,local_pofv_vias=list(rows(values).values()))


def preserve_untyped_scope(old,new,sn,cn,*,typed_additions=False):
    """Names cannot create/extend/move factory exemptions without typed proof.

    Existing legacy factory scopes remain valid unchanged. Do not reclassify
    their old authority as the new fully-contained-pad bootstrap authority.
    """
    import cec_existing_local_pofv_pad_rule as legacy
    import cec_copper_echo as syntax
    import pcbnew as p
    groups=[[g for g in board.Groups()if g.GetName()==legacy.GROUP]for board in(old,new)]
    if not any(groups):return
    # Preserve the actual Source owner of inherited scoped lands. Source
    # off-pad legacy scopes remain legacy authority, not a new owner guess.
    for group in groups[0]:
        for via in group.GetItems():
            if via.GetClass()!='PCB_VIA':continue
            circle=p.SHAPE_CIRCLE(via.GetPosition(),(via.GetWidth(via.TopLayer())+1)//2)
            for fp in old.GetFootprints():
                if any(pad.GetEffectiveShape(layer).Collide(circle,0)
                        for pad in fp.Pads()for layer in pad.GetLayerSet().CuStack()):
                    key=uid(fp)
                    require(key in cn and syntax._freeze(sn[key])==syntax._freeze(cn[key]),
                            'local_vip_inherited_actual_source_owner_must_remain_literal')
    if typed_additions:return
    require(len(groups[0])==len(groups[1])==1,'local_vip_scope_creation_or_removal_requires_typed_authority')
    first,last=groups[0][0],groups[1][0];key=uid(first)
    parents=lambda board,group:{uid(g)for g in board.Groups()if g.ContainsItem(group)}
    require(uid(last)==key and syntax._freeze(sn[key])==syntax._freeze(cn[key])
            and parents(old,first)==parents(new,last),
            'local_vip_scope_changes_require_typed_authority')
    require(all(uid(q)in cn and syntax._freeze(sn[uid(q)])==syntax._freeze(cn[uid(q)])
                for q in first.GetItems()),'local_vip_inherited_scoped_material_must_remain_literal')
    from . import process_authority as process
    import cec_route_dimensions as dimensions
    floors={k:process._nm(v)for k,v in dimensions.source_board_limits(old,old.GetFileName()).items()
        if k in {'via_diameter','via_drill','annular'}}
    for key,node in cn.items():
        if key in sn or node[0]!='via':continue
        d,h=process._nm(process._scalar(node,'size')),process._nm(process._scalar(node,'drill'))
        require(d>=floors['via_diameter']and h>=floors['via_drill']and d-h>=2*floors['annular'],
                'local_vip_untyped_new_via_keeps_source_ordinary_floors')
