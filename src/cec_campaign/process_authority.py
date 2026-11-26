"""Pinned native process ancestry for the two bulk missing-template checks.

This receives process preservation, not fabrication/current/geometry fitness.
No constructor Boolean, arbitrary dimensions, inferred rating, or profile hint
is a material witness. Every witness is a complete actual saved native record.
"""
from __future__ import annotations
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from .identity import require


class FilePin(TypedDict):
    path: str
    sha256: str
    companions: dict[str, str | None]


class ZoneIntent(TypedDict):
    uuid: str
    authority: str
    template_uuid: str
    name: str
    net: str
    native_layer: str
    outline_nm: list[list[list[int]]]
    net_role: Literal['ground', 'supply']
    allowed_signal_layers: list[str]
    allow_native_refill: bool
    # New-zone ownership only; never changes an existing Source zone or any
    # clearance, fill-mode, current, layer, stack or manufacturing constraint.
    assigned_priority: NotRequired[int]


class ViaIntent(TypedDict):
    uuid: str
    authority: str
    template_uuid: str
    net: str
    at_nm: list[int]
    diameter_nm: int
    drill_nm: int


class RuleAreaGrowthIntent(TypedDict):
    uuid: str
    outline_nm: list[list[list[int]]]


class ProcessAuthority(TypedDict):
    schema: Literal[1]
    source: FilePin
    candidate: FilePin
    donors: dict[str, FilePin]
    profile: dict[str, str]
    new_zones: list[ZoneIntent]
    new_vias: NotRequired[list[ViaIntent]]
    local_pofv_vias: NotRequired[list[dict]]
    rule_area_growths: NotRequired[list[RuleAreaGrowthIntent]]
    compile_scope: NotRequired[Literal['all_zones', 'new_zones_only']]


def _hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def pin(path) -> FilePin:
    """Capture a caller-selected source. Selection itself grants no rating."""
    import cec_force_current as force
    path=Path(path).resolve()
    return dict(path=str(path),sha256=_hash(path),companions=force._sidecars(path))


def _validate_pin(binding,expected=None):
    import cec_force_current as force
    require(type(binding)is dict and set(binding)=={'path','sha256','companions'},'process_exact_source_pin_schema_required')
    require(type(binding['path'])is str and 0<len(binding['path'])<=4096,'process_bounded_source_path_required')
    raw=Path(binding['path']);path=raw.resolve()
    require(not raw.is_symlink() and path.is_file() and path.stat().st_nlink==1,'process_regular_alias_free_source_required')
    require(path.stat().st_size<=32*1024*1024,'process_source_size_bound')
    require(expected is None or path==Path(expected).resolve(),'process_pin_path_binding_mismatch')
    require(_hash(path)==binding['sha256'],'process_source_hash_mismatch')
    require(type(binding['companions'])is dict and len(binding['companions'])<=256,'process_bounded_companion_pin_required')
    require(force._sidecars(path)==binding['companions'],'process_source_companion_pin_mismatch')
    return path


def _field(node,key):
    return [r for r in node[1:] if isinstance(r,list) and r and r[0]==key]


def _scalar(node,key):
    rows=_field(node,key)
    require(len(rows)==1 and len(rows[0])==2,'process_unique_native_scalar:'+key)
    value=rows[0][1]
    return json.loads(value) if value.startswith('"') else value


def _without(node,fields):
    import cec_copper_echo as syntax
    return syntax._freeze([r for r in node if not(isinstance(r,list) and r and r[0]in fields)])


def _metadata(root,byid):
    import cec_copper_echo as syntax
    owned={id(n) for n in byid.values()}
    return syntax._freeze([n for n in root if id(n)not in owned])


def _rule(node):
    return bool(_field(node,'keepout'))


def _zone_process(node,*,omit_priority=False):
    # `fill yes` is the compiled-cache presence bit, not the fill algorithm
    # configuration. Only that Boolean may change with explicit refill intent;
    # every nested thermal/hatch/island/clearance parameter remains exact.
    fields={'uuid','name','net','layer','polygon','filled_polygon','fill_segments'}
    if omit_priority:fields.add('priority')
    rows=[]
    for row in node:
        if isinstance(row,list) and row and row[0]in fields:continue
        if isinstance(row,list) and row and row[0]=='fill':
            row=['fill',*[v for v in row[1:] if not(type(v)is str and v in {'yes','no'})]]
        rows.append(row)
    import cec_copper_echo as syntax
    return syntax._freeze(rows)


def _zone_priority(node):
    rows=_field(node,'priority')
    require(len(rows)<=1,'process_unique_native_zone_priority_required')
    value=Decimal(_scalar(node,'priority')) if rows else Decimal(0)
    require(value.is_finite() and value==value.to_integral_value() and 0<=value<=100000,
            'process_bounded_native_zone_priority_required')
    return int(value)


def _zone_layers(node):
    """Read actual native single- or multi-layer zone ownership, not a hint.

    Existing plural-layer Source zones remain literal process authority. This
    does not authorize incoming multilayer reassignment or drop any layer.
    """
    single,multiple=_field(node,'layer'),_field(node,'layers')
    require(len(single)+len(multiple)==1,'process_unique_native_zone_layer_record_required')
    row=(single or multiple)[0]
    require((len(row)==2 if single else 2<=len(row)<=33)
            and all(type(value)is str and value.startswith('"')for value in row[1:]),
            'process_literal_native_zone_layers_required')
    values=tuple(json.loads(value)for value in row[1:])
    require(all(type(value)is str and value for value in values)
            and len(set(values))==len(values),'process_distinct_native_zone_layers_required')
    return values


def outline_nm(node):
    contours=[]
    for polygon in _field(node,'polygon'):
        rows=_field(polygon,'pts');require(len(rows)==1,'process_literal_zone_contour_required')
        contour=[]
        for row in rows[0][1:]:
            require(isinstance(row,list) and len(row)==3 and row[0]=='xy','process_literal_zone_vertex_required')
            numbers=[Decimal(v)*1000000 for v in row[1:]]
            require(all(v.is_finite() and v==v.to_integral_value() for v in numbers),'process_exact_native_nm_vertex_required')
            contour.append([int(v) for v in numbers])
        require(3<=len(contour)<=200000,'process_zone_contour_vertex_bound');contours.append(contour)
    require(contours and sum(map(len,contours))<=200000,'process_native_zone_outline_required')
    return contours


def _literal_process(path,nodes):
    import cec_additive_route_receiving as literal
    _,saved=literal._nodes(path)
    for key,node in saved.items():
        fields=({'uuid','net','at'} if node[0]=='via' else
                {'filled_polygon','fill_segments'} if node[0]=='zone' else None)
        if fields is not None:
            require(key in nodes and _without(node,fields)==_without(nodes[key],fields),
                    'process_saved_loader_changed_complete_'+node[0]+'_process:'+key)


def _profile(board,root,packet):
    """A declared Source basis is mandatory; no unknown profile fallback."""
    import cec_fab_profile as fab
    require(type(packet)is dict and set(packet)=={'kind','property','value'},'process_explicit_source_profile_binding_required')
    require(all(type(v)is str and v for v in packet.values()),'process_source_profile_unqualified')
    props={str(k):str(v) for k,v in board.GetProperties().asdict().items()}
    require(props.get(packet['property'])==packet['value'],'process_source_profile_binding_mismatch')
    setup=next((r for r in root if isinstance(r,list) and r and r[0]=='setup'),None)
    require(setup is not None and _field(setup,'stackup'),'process_complete_native_stackup_required')
    if 'CEC_FAB_PROFILE'in props:
        name=fab.board_profile_name(board)
        require(name is not None and packet==dict(kind='registered',property='CEC_FAB_PROFILE',value=name),'process_source_profile_unqualified')
        profile=fab.get_profile(name);roles=profile['roles']
        require(board.GetCopperLayerCount()==profile['layers'] and all(props.get(k)==v for k,v in fab.board_properties(name).items()),'process_source_layer_roles_or_profile_properties_unqualified')
        general=next((r for r in root if isinstance(r,list) and r and r[0]=='general'),None)
        require(general is not None and Decimal(_scalar(general,'thickness'))==Decimal(str(profile['board_thickness_mm'])),'process_source_native_board_thickness_unqualified')
        stackup=_field(setup,'stackup')[0]
        physical=[r for r in stackup[1:] if isinstance(r,list) and r and r[0]=='layer']
        copper=[r for r in physical if _field(r,'type') and _scalar(r,'type')=='copper']
        require(tuple(json.loads(r[1]) for r in copper)==fab.COPPER_LAYERS,'process_source_native_copper_stack_unqualified')
        for row in copper:
            layer=json.loads(row[1]);expected=fab.copper_thickness_mm(name,layer)
            require(Decimal(_scalar(row,'thickness'))==Decimal(str(expected)),'process_source_native_copper_stack_unqualified')
        dielectrics=[r for r in physical if _field(r,'type') and _scalar(r,'type')in {'prepreg','core'}]
        values=[(_scalar(r,'type'),Decimal(_scalar(r,'thickness')),_scalar(r,'material'),Decimal(_scalar(r,'epsilon_r'))) for r in dielectrics]
        expected=[(kind,Decimal(str(thickness)),material,Decimal(str(epsilon))) for kind,thickness,material,epsilon in profile['dielectrics']]
        require(values==expected,'process_source_native_dielectric_stack_unqualified')
        return tuple(roles)
    require(packet['kind']=='native_stackup','process_source_profile_unqualified')
    # An explicit pinned legacy native stackup can preserve its actual same-net
    # layer assignments. It cannot invent missing layer-role authority.
    return None


def _compatible(source,donor):
    from . import bulk_receiving as bulk
    import cec_copper_echo as syntax
    import cec_force_current as force
    a,b=bulk._boards(source,donor);ar,an=bulk._native_nodes(a)
    _,raw=bulk._native_nodes(b);_literal_process(donor,raw)
    old={str(f.m_Uuid.AsString()):f for f in a.GetFootprints()}
    other={str(f.m_Uuid.AsString()):f for f in b.GetFootprints()}
    require(old.keys()==other.keys(),'process_authority_component_family_mismatch')
    for key,fp in old.items():
        child=other[key];require(fp.IsFlipped()==child.IsFlipped(),'process_authority_component_face_mismatch')
        child.SetOrientationDegrees(fp.GetOrientationDegrees());child.SetPosition(fp.GetPosition())
    br,bn=bulk._native_nodes(b)
    require(all(syntax._freeze(an[k])==syntax._freeze(bn[k]) for k in old),'process_authority_complete_component_definition_mismatch')
    require(_metadata(ar,an)==_metadata(br,bn),'process_authority_complete_metadata_setup_profile_or_net_table_mismatch')
    rules=lambda rows:{k:syntax._freeze(n) for k,n in rows.items() if n[0]=='zone' and _rule(n)}
    require(rules(an)==rules(bn),'process_authority_native_rule_areas_mismatch')
    sides=[force._sidecars(p) for p in (source,donor)]
    require(all(sides[0].get(k)==sides[1].get(k) for k in ('.kicad_pro','.kicad_dru','.kicad_prl')),'process_authority_process_companions_mismatch')
    return bn


def _nm(value):
    number=Decimal(str(value))*1000000
    require(number.is_finite() and number==number.to_integral_value(),
            'process_exact_integer_nm_dimension_required')
    return int(number)


def _via_intent_rows(rows):
    require(type(rows)is list and len(rows)<=256,'process_via_intent_inventory_required')
    result={}
    for row in rows:
        require(type(row)is dict and set(row)==set(ViaIntent.__annotations__),
                'process_exact_via_intent_schema_required')
        require(all(type(row[k])is str and 0<len(row[k])<=4096
                    for k in ('uuid','authority','template_uuid','net')),
                'process_via_intent_native_scalars_required')
        require(type(row['at_nm'])is list and len(row['at_nm'])==2
                and all(type(v)is int and abs(v)<=2000000000 for v in row['at_nm']),
                'process_via_intent_integer_nm_position_required')
        require(all(type(row[k])is int and 0<row[k]<=100000000
                    for k in ('diameter_nm','drill_nm')),
                'process_via_intent_integer_nm_dimensions_required')
        require(row['uuid']not in result,'process_duplicate_via_intent')
        result[row['uuid']]=row
    return result


def _ordinary_via(board,via,node,diameter,drill):
    """Actual full circular through stack; never an exception-group opt-in."""
    import pcbnew as p
    require(via is not None and via.GetClass()=='PCB_VIA'
            and via.GetViaType()==p.VIATYPE_THROUGH
            and via.TopLayer()==p.F_Cu and via.BottomLayer()==p.B_Cu,
            'process_explicit_via_requires_full_ordinary_through_span')
    stack=via.Padstack();layers=list(board.GetEnabledLayers().CuStack())
    secondary=via.GetSecondaryDrillSize();tertiary=via.GetTertiaryDrillSize()
    require(stack.Mode()==p.PADSTACK.MODE_NORMAL and not _field(node,'padstack'),
            'process_explicit_via_custom_padstack_not_supported')
    require(via.GetPrimaryDrillShape()==p.PAD_DRILL_SHAPE_CIRCLE
            and tuple(via.GetPrimaryDrillSize())==(drill,drill)
            and via.GetDrillValue()==drill
            and via.GetPrimaryDrillStartLayer()==p.F_Cu
            and via.GetPrimaryDrillEndLayer()==p.B_Cu
            and secondary is None and tertiary is None
            and via.GetBackdrillMode()==p.BACKDRILL_MODE_NO_BACKDRILL
            and all(not via.IsBackdrilledOrPostMachined(l) for l in layers),
            'process_explicit_via_requires_one_circular_full_through_drill')
    require(all(via.IsOnLayer(l) and via.GetWidth(l)==diameter
                and stack.Shape(l)==p.PAD_SHAPE_CIRCLE
                and tuple(stack.Size(l))==(diameter,diameter)
                and tuple(stack.Offset(l))==(0,0) for l in layers),
            'process_explicit_via_requires_uniform_all_layer_circular_lands')


def _verify_via_intents(source,old,new,cn,sn,donors,profile_binding,intents):
    """Dimension authority only; pad containment, DRC and current stay external."""
    if not intents:return {},[]
    import cec_fab_profile as fab
    import cec_route_dimensions as dimensions
    import cec_copper_echo as syntax
    from . import bulk_receiving as bulk
    require(profile_binding['kind']=='registered',
            'process_explicit_via_requires_registered_factory_profile')
    profile=fab.get_profile(profile_binding['value'])
    require(profile is not None and profile.get('pofv')is True,
            'process_explicit_via_factory_dimension_authority_required')
    floors={k:_nm(v) for k,v in dimensions.source_board_limits(old,source).items()
            if k in {'via_diameter','via_drill','annular'}}
    factory={k:_nm(profile[k]) for k in ('pofv_drill_min_mm','pofv_drill_max_mm','pofv_annular_min_mm')}
    # Restrict this size extension to ungrouped ordinary objects. No new via
    # may inherit a scoped exception, directly or through a nested group.
    groups=bulk._saved_group_layout(new.GetFileName())
    grouped=set()
    for group in groups.values():
        for members in _field(group,'members'):grouped.update(v.strip('"') for v in members[1:])
    items={t.m_Uuid.AsString():t for t in new.GetTracks()}
    witnesses={};matches=[]
    for key,row in intents.items():
        require(key not in sn and key in cn and cn[key][0]=='via',
                'process_via_intent_requires_new_incoming_via:'+key)
        require(key not in grouped,'process_explicit_via_group_membership_not_supported:'+key)
        node=cn[key];position=_field(node,'at')
        require(len(position)==1 and len(position[0])==3
                and [_nm(v) for v in position[0][1:]]==row['at_nm']
                and _scalar(node,'net')==row['net']
                and _nm(_scalar(node,'size'))==row['diameter_nm']
                and _nm(_scalar(node,'drill'))==row['drill_nm'],
                'process_via_intent_native_binding_mismatch:'+key)
        d,h=row['diameter_nm'],row['drill_nm']
        _ordinary_via(new,items.get(key),node,d,h)
        template=donors.get(row['authority'],{}).get(row['template_uuid'])
        require(template is not None and template[0]=='via',
                'process_actual_native_via_template_required:'+key)
        require(_without(template,{'uuid','net','at','size','drill'})==
                _without(node,{'uuid','net','at','size','drill'}),
                'process_complete_explicit_via_treatment_or_span_mismatch:'+key)
        require(d>=floors['via_diameter'] and h>=floors['via_drill']
                and d-h>=2*floors['annular'] and d>h,
                'process_explicit_via_source_ordinary_floor_violation:'+key)
        require(factory['pofv_drill_min_mm']<=h<=factory['pofv_drill_max_mm']
                and d-h>=2*factory['pofv_annular_min_mm'],
                'process_explicit_via_registered_factory_floor_violation:'+key)
        witnesses[key]=syntax._freeze(node)
        matches.append(dict(uuid=key,authority=row['authority'],template_uuid=row['template_uuid'],
            net=row['net'],at_nm=row['at_nm'],diameter_nm=d,drill_nm=h,
            template_diameter_nm=_nm(_scalar(template,'size')),
            template_drill_nm=_nm(_scalar(template,'drill')),source_ordinary_floors_nm=floors,
            registered_factory_bounds_nm=factory,complete_other_native_attributes_copied=True,
            via_in_pad_fit_qualified=False,current_qualified=False,release_authority=False))
    return witnesses,matches


def _verify_rule_area_growths(old,new,sn,cn,rows):
    """Only explicit strict enlargement of existing restrictive Source regions.

    No restriction, layer, process, identity or other non-polygon attribute may
    change. Native positive geometry proves containment without a tolerance.
    This does not qualify the reason for the reservation or any copper under it.
    """
    import cec_copper_echo as syntax
    require(type(rows)is list and len(rows)<=16,'process_bounded_rule_growth_inventory_required')
    require(all(type(row)is dict and set(row)==set(RuleAreaGrowthIntent.__annotations__)
                for row in rows),'process_exact_rule_growth_schema_required')
    require(all(type(row['uuid'])is str and 0<len(row['uuid'])<=128 for row in rows),
            'process_rule_growth_uuid_required')
    intents={row['uuid']:row for row in rows}
    require(len(intents)==len(rows),'process_unique_rule_growth_inventory_required')
    if not rows:return {},[]  # Legacy unlisted changes are still refused by bulk.
    changed={key for key in sn.keys()|cn.keys()
        if any(node is not None and node[0]=='zone'and _rule(node)
               for node in(sn.get(key),cn.get(key)))
        and (key not in sn or key not in cn or syntax._freeze(sn[key])!=syntax._freeze(cn[key]))}
    require(changed==intents.keys(),'process_exact_changed_rule_growth_inventory_required')
    native_old={str(z.m_Uuid.AsString()):z for z in old.Zones()}
    native_new={str(z.m_Uuid.AsString()):z for z in new.Zones()}
    witnesses={};reports=[]
    for key,row in intents.items():
        first,last=sn.get(key),cn.get(key)
        require(first is not None and last is not None and first[0]==last[0]=='zone'
                and _rule(first)and _rule(last),'process_existing_source_rule_growth_only')
        require(_without(first,{'polygon'})==_without(last,{'polygon'}),
                'process_rule_growth_restrictions_or_native_attributes_changed')
        points=row['outline_nm']
        require(type(points)is list and len(points)==1 and type(points[0])is list
            and 3<=len(points[0])<=32768
            and all(type(point)is list and len(point)==2
                    and all(type(value)is int and abs(value)<=10**10 for value in point)
                    for point in points[0]),'process_rule_growth_integer_nm_contour_required')
        require(points==outline_nm(last),'process_rule_growth_outline_binding_mismatch')
        source_shape=native_old[key].Outline();candidate_shape=native_new[key].Outline()
        for shape in(source_shape,candidate_shape):
            require(shape.OutlineCount()==1 and shape.HoleCount(0)==0 and shape.ArcCount()==0
                    and not shape.IsSelfIntersecting()and shape.Area()>0,
                    'process_rule_growth_simple_positive_hole_free_polygon_required')
        loss=source_shape.CloneDropTriangulation();loss.BooleanSubtract(candidate_shape)
        gain=candidate_shape.CloneDropTriangulation();gain.BooleanSubtract(source_shape)
        require(loss.OutlineCount()==0,'process_rule_growth_cannot_erase_any_source_reservation')
        require(gain.OutlineCount()>0 and gain.Area()>0,'process_rule_growth_must_strictly_enlarge')
        witnesses[key]=syntax._freeze(last)
        reports.append(dict(uuid=key,source_area_contained=True,strict_growth=True,
            restrictions_and_other_native_attributes_exact=True,
            source_area_nm2=source_shape.Area(),candidate_area_nm2=candidate_shape.Area(),
            added_area_nm2=gain.Area(),native_removed_outlines=0,
            all_source_restrictions_retained=True,geometry_qualified=False,
            current_qualified=False,release_authority=False))
    return witnesses,reports


class _Verified:
    def __init__(self,pins,witnesses,matches,profile,roles,compiler,via_dimensions=None,local_vias=None,zone_priorities=None,rule_growth_witnesses=None,rule_growths=None,literal_family_identity=False):
        self._pins=pins;self._witnesses=witnesses;self._matches=matches
        self._profile=profile;self._roles=roles;self._compiler=compiler
        self._via_dimensions=via_dimensions or []
        self._local_vias=local_vias or []
        self._zone_priorities=zone_priorities or []
        self._rule_growth_witnesses=rule_growth_witnesses or {}
        self._rule_growths=rule_growths or []
        self._literal_family_identity=literal_family_identity

    def accepts(self,key,node):
        import cec_copper_echo as syntax
        return key in self._witnesses and syntax._freeze(node)==self._witnesses[key]

    def accepts_source_rule_growth(self,key,node):
        import cec_copper_echo as syntax
        return key in self._rule_growth_witnesses and syntax._freeze(node)==self._rule_growth_witnesses[key]

    def revalidate(self):
        for binding in self._pins:_validate_pin(binding)

    def receipt(self):
        return dict(scope='native_process_template_conservation_only',actual_native_template_matches=deepcopy(self._matches),
                    pinned_inputs=deepcopy(self._pins),source_profile_binding=deepcopy(self._profile),
                    source_layer_roles_qualified=self._roles is not None,
                    same_net_and_layer_only_without_role_authority=self._roles is None,
                    complete_compatible_native_process_context=True,
                    independent_native_fill_replay=not self._literal_family_identity,
                    independent_native_fill_compiler=deepcopy(self._compiler),
                    literal_entire_board_family_identity=self._literal_family_identity,
                    independent_native_fill_replay_not_required_reason=(
                        'byte-identical complete Source board and all companion hashes; no generated geometry'
                        if self._literal_family_identity else None),
                    raw_KiCad_full_batch_fixed_point_claimed=False,
                    explicit_ordinary_via_dimension_intents=deepcopy(self._via_dimensions),
                    explicit_factory_local_vip_intents=deepcopy(self._local_vias),
                    explicit_new_zone_priority_intents=deepcopy(self._zone_priorities),
                    explicit_source_rule_area_growth_intents=deepcopy(self._rule_growths),
                    current_qualified=False,geometry_qualified=False,release_authority=False)


def verify(source,candidate,packet: ProcessAuthority):
    """Read actual saved records; returns no caller-constructible approvals."""
    from . import bulk_receiving as bulk
    import cec_copper_echo as syntax
    require(type(packet)is dict,'process_typed_authority_packet_required')
    raw=json.dumps(packet,allow_nan=False);require(len(raw.encode())<=2*1024*1024,'process_authority_packet_size_bound')
    packet=json.loads(raw)
    required={'schema','source','candidate','donors','profile','new_zones'}
    require(required<=set(packet)<=required|{'new_vias','local_pofv_vias','rule_area_growths','compile_scope'} and type(packet['schema'])is int and packet['schema']==1,'process_authority_packet_schema_required')
    compile_scope=packet.get('compile_scope','all_zones')
    require(type(compile_scope)is str and compile_scope in {'all_zones','new_zones_only'},
            'process_explicit_native_zone_compile_scope_required')
    via_intents=_via_intent_rows(packet.get('new_vias',[]))
    _validate_pin(packet['source'],source);_validate_pin(packet['candidate'],candidate)
    require(type(packet['donors'])is dict and len(packet['donors'])<=8,'process_authority_inventory_bound')
    pins=[packet['source'],packet['candidate']]
    try:
        bulk._saved_group_layout(source);bulk._saved_group_layout(candidate)
        old,new=bulk._boards(source,candidate);sr,sn=bulk._native_nodes(old);_,cn=bulk._native_nodes(new)
        _literal_process(source,sn);_literal_process(candidate,cn);roles=_profile(old,sr,packet['profile'])
        rule_growth_witnesses,rule_growths=_verify_rule_area_growths(
            old,new,sn,cn,packet.get('rule_area_growths',[]))
        donors={'source':sn}
        for key,binding in packet['donors'].items():
            require(type(key)is str and 0<len(key)<=128 and key!='source','process_donor_id_required')
            path=_validate_pin(binding);pins.append(binding);donors[key]=_compatible(source,path)
        incoming={k:n for k,n in cn.items() if k not in sn and n[0]=='zone' and not _rule(n)}
        if compile_scope=='new_zones_only':
            require(bool(incoming),'process_new_zone_compile_requires_actual_new_zones')
            require(all(key in cn and syntax._freeze(node)==syntax._freeze(cn[key])
                        for key,node in sn.items() if node[0]=='zone'),
                    'process_new_zone_compile_requires_all_source_zones_literal')
        rows=packet['new_zones'];require(type(rows)is list and len(rows)<=128,'process_zone_intent_inventory_required')
        require(all(type(r)is dict for r in rows),'process_zone_intent_record_required')
        intents={r['uuid']:r for r in rows}
        require(len(intents)==len(rows) and intents.keys()==incoming.keys(),'process_exact_new_zone_intent_inventory_required')
        witnesses={};matches=[];zone_priorities=[];layers=list(old.GetEnabledLayers().CuStack())
        ground_layers={lid for lid,role in zip(layers,roles or ()) if role=='GND'}
        ground_nets={_scalar(n,'net') for values in donors.values() for n in values.values()
                     if n[0]=='zone' and not _rule(n)
                     and any(old.GetLayerID(layer)in ground_layers for layer in _zone_layers(n))}
        for key,row in intents.items():
            required_zone_fields=set(ZoneIntent.__annotations__)-{'assigned_priority'}
            require(required_zone_fields<=set(row)<=set(ZoneIntent.__annotations__),'process_exact_zone_intent_schema_required')
            require(all(type(row[name])is str for name in ('uuid','authority','template_uuid','name','net','native_layer')) and all(row[name] for name in ('uuid','authority','template_uuid','net','native_layer')),'process_zone_intent_native_scalars_required')
            contours=row['outline_nm']
            require(type(contours)is list and all(type(ring)is list and all(type(point)is list and len(point)==2 and all(type(v)is int for v in point) for point in ring) for ring in contours),'process_zone_intent_integer_nm_contours_required')
            node=incoming[key]
            require(row['name']==_scalar(node,'name') and row['net']==_scalar(node,'net') and row['native_layer']==_scalar(node,'layer') and row['outline_nm']==outline_nm(node),'process_zone_net_layer_name_or_outline_binding_mismatch')
            require(row['allow_native_refill']is True,'process_zone_fill_recompilation_not_authorized')
            require(row['net_role']in {'ground','supply'} and type(row['allowed_signal_layers'])is list and all(type(v)is str for v in row['allowed_signal_layers']),'process_zone_net_role_required')
            template=donors.get(row['authority'],{}).get(row['template_uuid'])
            require(template is not None and template[0]=='zone' and not _rule(template),'process_actual_native_zone_template_required')
            if roles is not None:require((row['net_role']=='ground')==(row['net']in ground_nets),'process_zone_role_conflicts_with_actual_source_ground_net')
            same=_scalar(template,'net')==row['net'] and _scalar(template,'layer')==row['native_layer']
            if not same:
                require(roles is not None,'process_source_layer_roles_required_for_reassignment')
                lid=old.GetLayerID(row['native_layer']);require(lid in layers,'process_zone_layer_not_enabled')
                role=roles[layers.index(lid)];tokens=set(role.split('/'))
                require(row['net_role']=='ground' and tokens=={'GND'} or row['net_role']=='supply' and ('PWR'in tokens or 'SIG'in tokens and row['native_layer']in row['allowed_signal_layers']),'process_zone_layer_role_not_authorized')
            if 'assigned_priority'in row:
                priority=row['assigned_priority']
                require(type(priority)is int and 0<=priority<=100000,'process_explicit_new_zone_priority_bounded_integer_required')
                require(_zone_priority(node)==priority,'process_explicit_new_zone_priority_binding_mismatch')
                require(_zone_process(template,omit_priority=True)==_zone_process(node,omit_priority=True),'process_complete_zone_process_mismatch')
                zone_priorities.append(dict(uuid=key,authority=row['authority'],template_uuid=row['template_uuid'],
                    template_priority=_zone_priority(template),assigned_priority=priority,
                    complete_other_native_process_attributes_copied=True,
                    ownership_intent_not_clearance_or_current_authority=True,
                    independent_source_plane_geometry_current_and_joins_receiving_required=True,
                    current_qualified=False,release_authority=False))
            else:require(_zone_process(template)==_zone_process(node),'process_complete_zone_process_mismatch')
            witnesses[key]=syntax._freeze(node)
            # A declared ownership-priority change is not an exact complete
            # native template match; disclose it separately in the receipt.
            if _zone_process(template)==_zone_process(node):
                matches.append(dict(uuid=key,kind='zone',authority=row['authority'],template_uuid=row['template_uuid']))
        via_witnesses,via_dimensions=_verify_via_intents(source,old,new,cn,sn,donors,packet['profile'],via_intents)
        from . import local_vip
        local_witnesses,local_vias=local_vip.verify(source,old,new,sn,cn,
            packet.get('local_pofv_vias',[]),packet['profile'])
        require(not via_witnesses.keys()&local_witnesses.keys(),'process_via_intent_cannot_mix_ordinary_and_scoped_authority')
        via_witnesses.update(local_witnesses)
        witnesses.update(via_witnesses)
        # An inherited small Source VIP is not a factory floor exemption for
        # arbitrary exact-template clones. Scoped barrels require typed rows;
        # every other incoming via keeps ordinary Source/project dimensions.
        import cec_existing_local_pofv_pad_rule as local_rule
        scoped_context=bool(packet.get('local_pofv_vias'))or any(g.GetName()==local_rule.GROUP for g in old.Groups())
        if scoped_context:
            import cec_route_dimensions as dimensions
            ordinary={k:_nm(v)for k,v in dimensions.source_board_limits(old,source).items()
                if k in {'via_diameter','via_drill','annular'}}
        for key,node in cn.items():
            if key in sn or node[0]!='via':continue
            if key in via_witnesses:continue
            if scoped_context:
                d,h=_nm(_scalar(node,'size')),_nm(_scalar(node,'drill'))
                require(d>=ordinary['via_diameter']and h>=ordinary['via_drill']
                        and d-h>=2*ordinary['annular'],
                        'process_unlisted_via_keeps_source_ordinary_floors:'+key)
            found=next(((name,uid) for name,values in donors.items() for uid,n in values.items() if n[0]=='via' and _without(n,{'uuid','net','at'})==_without(node,{'uuid','net','at'})),None)
            require(found is not None,'process_complete_native_via_process_mismatch:'+key)
            witnesses[key]=syntax._freeze(node);matches.append(dict(uuid=key,kind='via',authority=found[0],template_uuid=found[1]))
        # A byte-identical imported family needs no newly generated cache.
        # Recompiling it would confuse preservation of an actual reviewed
        # Source with migration to this compiler's serialization/fill epoch.
        # This is not a fill certificate: disclose the identity-only basis.
        literal_identity=(packet['source']['sha256']==packet['candidate']['sha256']
                          and packet['source']['companions']==packet['candidate']['companions'])
        if literal_identity:
            return _Verified(pins,witnesses,matches,packet['profile'],roles,None,
                via_dimensions,local_vias,zone_priorities,rule_growth_witnesses,
                rule_growths,literal_family_identity=True)
        before={k:syntax._freeze(n) for k,n in cn.items() if n[0]=='zone'}
        # Reproduce the declared shared native compiler, not KiCad's known
        # nondeterministic raw full-batch schedule. Actual polygon equality
        # remains mandatory; a constructor's success Boolean is no witness.
        import cec_zone_fill
        selected=[z for z in new.Zones() if not z.GetIsRuleArea()
                  and (compile_scope=='all_zones' or z.m_Uuid.AsString()in incoming)]
        compile_receipt=cec_zone_fill.compile_selected(new,selected,
            timeout_s=8.,initialize_selected=True)
        compile_receipt.update(compile_scope=compile_scope,
            selected_zone_uuids=sorted(z.m_Uuid.AsString()for z in selected),
            all_source_zones_literal_before_replay=compile_scope=='new_zones_only',
            source_zone_refill_authorized=compile_scope=='all_zones')
        require(compile_receipt['stable'],'process_independent_native_fill_replay_unstable')
        _,filled=bulk._native_nodes(new)
        require(all(key in filled and syntax._freeze(filled[key])==value
                    for key,value in via_witnesses.items()),
                'process_native_fill_changed_explicit_via_attributes')
        require(before=={k:syntax._freeze(n) for k,n in filled.items() if n[0]=='zone'},'process_independent_native_fill_replay_mismatch')
        return _Verified(pins,witnesses,matches,packet['profile'],roles,compile_receipt,
            via_dimensions,local_vias,zone_priorities,rule_growth_witnesses,rule_growths)
    finally:
        for binding in pins:_validate_pin(binding)
