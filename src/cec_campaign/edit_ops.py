"""Cheap explicit native editing. No placement, connectivity or DRC admission.

These operators deliberately permit temporary opens, collisions and unrouted
regions. They cannot edit nets, pads, rules or process definitions. Explicit
polygon outline replacement remains private until strict subset receiving.
Whole completed snapshots are received independently by bulk_receiving.
"""
from __future__ import annotations

import math
import time
import uuid

from .identity import require
from . import geometry
from .native import _native

MAX_OPERATIONS = 256
MAX_ITEMS = 8192


def uid(item):
    return str(item.m_Uuid.AsString())


def inventory(board):
    fps=list(board.GetFootprints());tracks=list(board.GetTracks());zones=list(board.Zones())
    items=[*fps,*tracks,*zones,*board.GetDrawings(),*board.Groups()]
    require(len({uid(i)for i in items})==len(items),'unique_private_top_level_uuid_required')
    return {uid(i):i for i in items}



def _group_items(board):
    """Actual native UUIDs, including immutable footprint-owned children."""
    items=inventory(board)
    for fp in board.GetFootprints():
        for child in [*fp.Pads(),*fp.GraphicalItems(),*fp.GetFields()]:
            key=uid(child)
            require(key not in items,'unique_private_group_native_uuid_required')
            items[key]=child
    return items


def _group_name(value):
    require(type(value)is str and len(value)<=4096 and '\x00'not in value,
            'bounded_native_group_name_required')
    return value


def _group_structure(board, *, replacement=None, removed=()):
    """Preflight exact membership before native mutation can create cycles."""
    actual=_group_items(board);removed=set(removed)
    groups={uid(g):[uid(i)for i in g.GetItems()]for g in board.Groups()if uid(g)not in removed}
    if replacement is not None:
        key,members=replacement;groups[key]=members
    live=set(actual)-removed
    if replacement is not None:live.add(replacement[0])
    owners={};indegree={key:0 for key in groups};edges={key:[]for key in groups}
    for key,members in groups.items():
        require(len(set(members))==len(members)
                and set(members)<=live and key not in members,
                'actual_unique_native_group_members_required')
        for member in members:
            require(member not in owners,'native_group_member_has_another_parent')
            owners[member]=key
            if member in groups:edges[key].append(member);indegree[member]+=1
    ready=[key for key,value in indegree.items()if not value];visited=0
    while ready:
        key=ready.pop();visited+=1
        for child in edges[key]:
            indegree[child]-=1
            if not indegree[child]:ready.append(child)
    require(visited==len(groups),'native_group_membership_cycle')
    return actual



def _retire_empty_groups(board,record):
    """KiCad omits empty groups; retire them and parent references explicitly."""
    retired=[]
    while True:
        empty=[g for g in board.Groups()if not list(g.GetItems())]
        if not empty:break
        for group in empty:
            key=uid(group)
            for parent in board.Groups():
                if parent.ContainsItem(group):parent.RemoveItem(group)
            board.Delete(group);retired.append(key)
    if retired:
        record['retired_empty_group_uuids']=sorted(retired)
        record['removed_uuids'].extend(key for key in retired if key not in record['removed_uuids'])


def _exact(op,required,optional=()):
    require(type(op)is dict and set(required)<=op.keys()
            and set(op)<=set(required)|set(optional),'exact_private_edit_fields_required')


def _keys(value,limit=MAX_ITEMS):
    require(type(value)is list and (limit is None or len(value)<=limit) and len(set(value))==len(value)
            and all(type(v)is str and v for v in value),'bounded_unique_explicit_edit_ids_required')
    return value


def _angle(value):
    require(type(value)in(int,float)and math.isfinite(value)and -360<=value<=360,
            'finite_native_edit_rotation_required')
    return value


def _number(value):
    require(type(value)is int and 0<value<=100000000,'positive_bounded_native_dimension_required')
    return value


def _ring(raw,whole_board=False):
    from shapely.geometry import Polygon
    require(type(raw)is list and 3<=len(raw) and (whole_board or len(raw)<=1024),'bounded_native_zone_outline_required')
    points=[geometry.point(p)for p in raw]
    require(len({tuple(p)for p in points})==len(points),'unique_unclosed_native_zone_vertices_required')
    shape=Polygon(points)
    require(shape.is_valid and shape.area>0,'simple_nonzero_native_zone_outline_required')
    return points


def _outline(zone,polygon,holes,whole_board=False):
    from shapely.geometry import Polygon
    outer=_ring(polygon,whole_board);inside=[_ring(h,whole_board)for h in holes]
    require((whole_board or len(inside)<=64) and Polygon(outer,inside).is_valid,
            'valid_native_zone_holes_required')
    shape=zone.Outline();shape.RemoveAllContours();shape.NewOutline()
    for x,y in outer:shape.Append(x,y)
    for index,hole in enumerate(inside):
        shape.NewHole(0)
        for x,y in hole:shape.Append(x,y,0,index)
    zone.UnFill()


def apply(board, operations, *, identity, deadline, source_board=None,prior_local_pofv_vias=None,whole_board=False):
    """Mutate a disposable in-memory frame; publish only after all ops pass."""
    pcbnew,quiet=_native()
    require(type(operations)is list and 1<=len(operations)<=MAX_OPERATIONS,
            'bounded_explicit_bulk_edit_batch_required')
    def selected_ids(value,limit=MAX_ITEMS):
        return _keys(value,None if whole_board else limit)
    report=[];occupied=set(_group_items(board));locked_changed=set()
    scoped=list(prior_local_pofv_vias or [])
    for ordinal,op in enumerate(operations):
        require(time.monotonic()<deadline,'private_edit_batch_deadline')
        items=inventory(board);kind=op.get('kind')if type(op)is dict else None
        locked={key for key,obj in items.items()if obj.IsLocked()}
        record=dict(kind=kind,changed_uuids=[],added_uuids=[],removed_uuids=[])
        def item(key,classes):
            require(type(key)is str and key in items and items[key].GetClass()in classes,
                    'existing_explicit_native_edit_item_required')
            return items[key]
        def fresh(suffix):
            key=str(uuid.uuid5(uuid.NAMESPACE_URL,identity+':'+str(ordinal)+':'+suffix))
            require(key not in occupied,'private_edit_uuid_collision');occupied.add(key)
            record['added_uuids'].append(key)
            return key
        if kind in ('group_create','group_rebind'):
            fields=('kind','name','members')if kind=='group_create'else('kind','uuid','name','members')
            _exact(op,fields);name=_group_name(op['name']);members=selected_ids(op['members'])
            require(kind!='group_create'or members,'new_native_group_requires_members')
            group=None
            if kind=='group_create':key=fresh('group')
            else:group=item(op['uuid'],('PCB_GROUP',));key=uid(group)
            actual=_group_structure(board,replacement=(key,members))
            if group is None:
                group=pcbnew.PCB_GROUP(board);group.m_Uuid.Clone(pcbnew.KIID(key));board.Add(group)
            else:
                for member in list(group.GetItems()):group.RemoveItem(member)
                record['changed_uuids']=[key]
            group.SetName(name)
            for member in members:group.AddItem(actual[member])
            record['group_uuid']=key;record['members']=members;record['name']=name
            record['engineering_authority_granted']=False
        elif kind=='group_remove':
            _exact(op,('kind','uuids'));keys=selected_ids(op['uuids'],1024)
            groups=[item(key,('PCB_GROUP',))for key in keys];selected=set(keys)
            # Retiring metadata detaches members; it never destroys material.
            for parent in list(board.Groups()):
                for member in list(parent.GetItems()):
                    if uid(parent)in selected or uid(member)in selected:parent.RemoveItem(member)
            for group in groups:board.Delete(group)
            record['removed_uuids']=keys;record['engineering_authority_granted']=False
        elif kind=='align':
            _exact(op,('kind','uuids','axis','origin_nm','pitch_nm'),('rotation_deg',))
            keys=selected_ids(op['uuids'],1024);origin=geometry.point(op['origin_nm'])
            require(op['axis']in('x','y'),'literal_bulk_alignment_axis_required')
            pitch=_number(op['pitch_nm']);axis=0 if op['axis']=='x'else 1
            for index,key in enumerate(keys):
                fp=item(key,('FOOTPRINT',));at=list(origin);at[axis]+=index*pitch;geometry.point(at)
                if 'rotation_deg'in op:fp.SetOrientationDegrees(_angle(op['rotation_deg']))
                fp.SetPosition(pcbnew.VECTOR2I(*at));record['changed_uuids'].append(key)
        elif kind=='poses':
            _exact(op,('kind','poses'));poses=op['poses']
            require(type(poses)is list and 1<=len(poses) and (whole_board or len(poses)<=1024),'bounded_bulk_poses_required')
            seen=set()
            for pose in poses:
                _exact(pose,('uuid','at_nm','rotation_deg'))
                fp=item(pose['uuid'],('FOOTPRINT',));require(uid(fp)not in seen,'unique_bulk_pose_required')
                seen.add(uid(fp));at=geometry.point(pose['at_nm']);turn=_angle(pose['rotation_deg'])
                fp.SetOrientationDegrees(turn);fp.SetPosition(pcbnew.VECTOR2I(*at))
                record['changed_uuids'].append(uid(fp))
        elif kind=='transform':
            _exact(op,('kind','uuids','origin_nm','delta_nm','quarter_turns'))
            keys=selected_ids(op['uuids']);origin=geometry.point(op['origin_nm']);delta=geometry.point(op['delta_nm'])
            q=op['quarter_turns'];require(type(q)is int and -3<=q<=3,'integer_quarter_turn_required')
            for key in keys:
                obj=item(key,('FOOTPRINT','PCB_TRACK','PCB_ARC','PCB_VIA','ZONE'))
                if obj.GetClass()=='ZONE':require(not obj.GetIsRuleArea(),'private_edit_copper_zone_required')
                if q:obj.Rotate(pcbnew.VECTOR2I(*origin),pcbnew.EDA_ANGLE(q*90,pcbnew.DEGREES_T))
                obj.Move(pcbnew.VECTOR2I(*delta));record['changed_uuids'].append(key)
        elif kind=='remove_copper':
            _exact(op,('kind','uuids'));keys=selected_ids(op['uuids'])
            selected=[item(key,('PCB_TRACK','PCB_ARC','PCB_VIA','ZONE'))for key in keys]
            require(all(i.GetClass()!='ZONE'or not i.GetIsRuleArea()for i in selected),
                    'private_edit_cannot_remove_rule_areas')
            # Membership is derived metadata. Remove deleted material from
            # every group; empty groups are explicitly retired below because
            # KiCad omits them and would otherwise leave ghost parent IDs.
            annotations=[]
            for group in board.Groups():
                for obj in selected:
                    if group.ContainsItem(obj):
                        annotations.append(uid(group));group.RemoveItem(obj)
            for obj in selected:board.Delete(obj)
            record['removed_uuids']=keys;record['affected_group_uuids']=sorted(set(annotations))
        elif kind=='restore_copper':
            _exact(op,('kind','uuids'));keys=selected_ids(op['uuids'])
            require(source_board is not None,'immutable_source_restore_context_required')
            originals=inventory(source_board);restores=[]
            source_nets=list(source_board.GetNetsByNetcode().values())
            target_nets=list(board.GetNetsByNetcode().values())
            for key in keys:
                require(key not in items and key in originals and originals[key].GetClass()in
                        ('PCB_TRACK','PCB_ARC','PCB_VIA','ZONE'),'missing_actual_source_copper_restore_required')
                original=originals[key]
                require(original.GetClass()!='ZONE'or not original.GetIsRuleArea(),'source_copper_restore_only')
                name=str(original.GetNetname());code=original.GetNetCode()
                require(code==0 and not name or code>0 and bool(name),
                        'source_restore_assigned_or_unassigned_net_required')
                source_matches=[net for net in source_nets if str(net.GetNetname())==name]
                require(len(source_matches)==1 and source_matches[0].GetNetCode()==code,
                        'source_restore_unique_actual_net_required')
                matches=[net for net in target_nets if str(net.GetNetname())==name]
                target=board.FindNet(name)if name else board.FindNet(0)
                require(len(matches)==1 and target is not None
                        and str(target.GetNetname())==name
                        and target.GetNetCode()==matches[0].GetNetCode()
                        and (target.GetNetCode()>0 if name else target.GetNetCode()==0),
                        'source_restore_unique_existing_destination_net_required')
                restores.append((key,original,target,name))
            # Preflight the WHOLE requested restore before adding any item.
            # Netcodes are board-local, never donor identity or net authority.
            for key,original,target,name in restores:
                clone=(pcbnew.Cast_to_ZONE(original.Duplicate(False))
                       if original.GetClass()=='ZONE'else original.Duplicate())
                clone.SetParentGroup(None);clone.SetParent(board)
                clone.m_Uuid.Clone(pcbnew.KIID(key));clone.SetNet(target);board.Add(clone)
                require(str(clone.GetNetname())==name and clone.GetNetCode()==target.GetNetCode(),
                        'restored_native_destination_net_binding_changed')
                # Restore the exact primitive, not obsolete derived group
                # ownership. Groups may have been deliberately rebound/retired.
                record['added_uuids'].append(key);occupied.add(key)
        elif kind=='track_path':
            _exact(op,('kind','uuid','points_nm'),('width_nm','layer'))
            track=item(op['uuid'],('PCB_TRACK',));points=op['points_nm']
            require(type(points)is list and 2<=len(points) and (whole_board or len(points)<=1024),'bounded_explicit_route_points_required')
            points=[geometry.point(p)for p in points]
            require(all(a!=b for a,b in zip(points,points[1:])),'nonzero_native_segment_required')
            if 'width_nm'in op:track.SetWidth(_number(op['width_nm']))
            if 'layer'in op:
                layer=board.GetLayerID(op['layer'])
                require(pcbnew.IsCopperLayer(layer)and board.IsLayerEnabled(layer),'enabled_native_copper_layer_required')
                track.SetLayer(layer)
            copies=[track.Duplicate()for _ in points[2:]]
            track.SetStart(pcbnew.VECTOR2I(*points[0]));track.SetEnd(pcbnew.VECTOR2I(*points[1]))
            record['changed_uuids']=[uid(track)]
            for index,(clone,a,b)in enumerate(zip(copies,points[1:],points[2:])):
                clone.m_Uuid.Clone(pcbnew.KIID(fresh('path:'+str(index))))
                clone.SetStart(pcbnew.VECTOR2I(*a));clone.SetEnd(pcbnew.VECTOR2I(*b));board.Add(clone)
                for group in board.Groups():
                    if group.ContainsItem(track):group.AddItem(clone)
        elif kind=='route':
            _exact(op,('kind','net','layer','width_nm','points_nm'),('template_uuid',))
            net=board.FindNet(op['net']);require(net is not None and bool(op['net']),'existing_authored_route_net_required')
            layer=board.GetLayerID(op['layer'])
            require(pcbnew.IsCopperLayer(layer)and board.IsLayerEnabled(layer),'enabled_native_copper_layer_required')
            width=_number(op['width_nm']);points=op['points_nm']
            require(type(points)is list and 2<=len(points) and (whole_board or len(points)<=1024),'bounded_explicit_route_points_required')
            points=[geometry.point(p)for p in points]
            for index,(a,b)in enumerate(zip(points,points[1:])):
                require(a!=b,'nonzero_native_segment_required')
                track=(item(op['template_uuid'],('PCB_TRACK',)).Duplicate()
                       if 'template_uuid'in op else pcbnew.PCB_TRACK(board))
                track.m_Uuid.Clone(pcbnew.KIID(fresh('track:'+str(index))))
                track.SetStart(pcbnew.VECTOR2I(*a));track.SetEnd(pcbnew.VECTOR2I(*b))
                track.SetLayer(layer);track.SetWidth(width);track.SetNet(net);board.Add(track)
        elif kind=='local_pofv_vias':
            _exact(op,('kind','vias'))
            require(source_board is not None,'immutable_source_local_vip_context_required')
            from . import local_vip
            live={uid(q)for q in board.GetTracks()}
            result=local_vip.construct(source_board.GetFileName(),board,op['vias'],deadline=deadline,
                prior_values=[row for row in scoped if row['uuid']in live])
            scoped.extend(result['local_pofv_vias'])
            record.update(result)
            # Adding a scoped via mutates an existing rule-scope group too.
            # Literal-root publishers must receive that ownership explicitly;
            # otherwise they preserve the old group and orphan the new vias
            # from the factory-qualified exception on save.
            record['affected_group_uuids']=sorted({row['group_uuid'] for row in op['vias']}
                -set(result['added_uuids']))
            occupied.update(result['added_uuids'])
        elif kind in ('via','zone'):
            required=('kind','template_uuid','at_nm')if kind=='via'else('kind','template_uuid','polygon_nm','holes_nm')
            _exact(op,required,('net', 'layer', 'name', 'priority') if kind=='zone' else ('net',))
            original=item(op['template_uuid'],('PCB_VIA',)if kind=='via'else('ZONE',))
            require(kind!='zone'or not original.GetIsRuleArea(),'native_copper_zone_template_required')
            clone=pcbnew.Cast_to_ZONE(original.Duplicate(False))if kind=='zone'else original.Duplicate()
            clone.m_Uuid.Clone(pcbnew.KIID(fresh(kind)))
            if 'net'in op:
                net=board.FindNet(op['net']);require(net is not None and bool(op['net']),'existing_authored_edit_net_required')
                clone.SetNet(net)
            if kind=='via':clone.SetPosition(pcbnew.VECTOR2I(*geometry.point(op['at_nm'])))
            else:
                if 'layer' in op:
                    require(type(op['layer']) is str and bool(op['layer']),
                            'enabled_native_copper_zone_layer_required')
                    require(len(list(original.GetLayerSet().CuStack())) == 1,
                            'single_face_zone_template_required_for_layer_intent')
                    layer=board.GetLayerID(op['layer'])
                    require(pcbnew.IsCopperLayer(layer) and board.IsLayerEnabled(layer),
                            'enabled_native_copper_zone_layer_required')
                    clone.SetLayer(layer)
                if 'name' in op:
                    require(type(op['name']) is str and 0 < len(op['name']) <= 256
                            and all(ord(c) >= 32 for c in op['name']),
                            'bounded_explicit_native_zone_name_required')
                    clone.SetZoneName(op['name'])
                if 'priority' in op:
                    require(type(op['priority']) is int and 0 <= op['priority'] <= 100000,
                            'bounded_explicit_native_zone_priority_required')
                    clone.SetAssignedPriority(op['priority'])
                _outline(clone,op['polygon_nm'],op['holes_nm'],whole_board)
            board.Add(clone)
        elif kind=='board_edges':
            _exact(op,('kind','edges'));edges=op['edges']
            require(type(edges)is list and 1<=len(edges) and (whole_board or len(edges)<=1024),'bounded_explicit_native_edge_geometry_required')
            seen=set()
            for edge in edges:
                _exact(edge,('uuid','start_nm','end_nm'),('mid_nm',))
                obj=item(edge['uuid'],('PCB_SHAPE',))
                require(obj.GetLayer()==pcbnew.Edge_Cuts and obj.GetShape()in
                        (pcbnew.SHAPE_T_SEGMENT,pcbnew.SHAPE_T_ARC),
                        'explicit_board_owned_line_or_arc_edges_required')
                require(uid(obj)not in seen,'unique_explicit_native_edge_geometry_required');seen.add(uid(obj))
                a=geometry.point(edge['start_nm']);b=geometry.point(edge['end_nm'])
                require(a!=b,'nonzero_native_edge_required')
                require(('mid_nm'in edge)==(obj.GetShape()==pcbnew.SHAPE_T_ARC),
                        'literal_midpoint_required_only_for_native_arc')
                if 'mid_nm'in edge:
                    m=geometry.point(edge['mid_nm'])
                    require((m[0]-a[0])*(b[1]-a[1])!=(m[1]-a[1])*(b[0]-a[0]),
                            'noncollinear_native_edge_arc_required')
                    obj.SetArcGeometry(pcbnew.VECTOR2I(*a),pcbnew.VECTOR2I(*m),pcbnew.VECTOR2I(*b))
                else:obj.SetStart(pcbnew.VECTOR2I(*a));obj.SetEnd(pcbnew.VECTOR2I(*b))
                record['changed_uuids'].append(uid(obj))
            record['completed_substrate_subset_receiving_required']=True
            record['engineering_authority_granted']=False
        elif kind=='board_outline':
            _exact(op,('kind','uuids','polygon_nm'))
            keys=selected_ids(op['uuids'],1024);points=_ring(op['polygon_nm'],whole_board)
            require(keys,'explicit_native_outer_edge_items_required')
            selected=[item(key,('PCB_SHAPE',))for key in keys]
            require(all(obj.GetLayer()==pcbnew.Edge_Cuts and obj.GetShape()in
                        (pcbnew.SHAPE_T_SEGMENT,pcbnew.SHAPE_T_ARC)for obj in selected),
                    'explicit_board_owned_line_or_arc_edges_required')
            # Copy native stroke/lock/process, preserving every unselected
            # drawing, footprint-owned cutout and unrelated group member.
            template=selected[0]
            copies=[]
            for index,(a,b)in enumerate(zip(points,points[1:]+points[:1])):
                edge=template.Duplicate();edge.m_Uuid.Clone(pcbnew.KIID(fresh('edge:'+str(index))))
                edge.SetShape(pcbnew.SHAPE_T_SEGMENT)
                edge.SetStart(pcbnew.VECTOR2I(*a));edge.SetEnd(pcbnew.VECTOR2I(*b));copies.append(edge)
            for group in board.Groups():
                if any(group.ContainsItem(obj)for obj in selected):
                    for edge in copies:group.AddItem(edge)
                    for obj in selected:
                        if group.ContainsItem(obj):group.RemoveItem(obj)
            for obj in selected:board.Delete(obj)
            for edge in copies:board.Add(edge)
            record['removed_uuids']=keys
            record['completed_substrate_subset_receiving_required']=True
            record['engineering_authority_granted']=False
        elif kind=='zone_outline':
            _exact(op,('kind','uuid','polygon_nm','holes_nm'))
            zone=item(op['uuid'],('ZONE',));require(not zone.GetIsRuleArea(),'native_copper_zone_required')
            _outline(zone,op['polygon_nm'],op['holes_nm'],whole_board);record['changed_uuids']=[uid(zone)]
        elif kind=='via_move':
            _exact(op,('kind','uuid','at_nm'));via=item(op['uuid'],('PCB_VIA',))
            via.SetPosition(pcbnew.VECTOR2I(*geometry.point(op['at_nm'])))
            record['changed_uuids']=[uid(via)]
        elif kind=='split_tracks':
            _exact(op,('kind','uuids'));keys=selected_ids(op['uuids'])
            for key in keys:
                track=item(key,('PCB_TRACK',));a=list(track.GetStart());b=list(track.GetEnd())
                require(all((x+y)%2==0 for x,y in zip(a,b))and a!=b,'exact_integer_midpoint_required')
                middle=[(x+y)//2 for x,y in zip(a,b)]
                clone=track.Duplicate();clone.m_Uuid.Clone(pcbnew.KIID(fresh('split:'+key)))
                track.SetEnd(pcbnew.VECTOR2I(*middle));clone.SetStart(pcbnew.VECTOR2I(*middle));board.Add(clone)
                for group in board.Groups():
                    if group.ContainsItem(track):group.AddItem(clone)
                record['changed_uuids'].append(key)
        else:raise ValueError('unknown_bulk_edit_operation:'+str(kind))
        _retire_empty_groups(board,record)
        record['changed_locked_layout_uuids']=sorted(locked &
            (set(record['changed_uuids'])|set(record['removed_uuids'])))
        locked_changed.update(record['changed_locked_layout_uuids'])
        report.append(record)
    _group_structure(board)
    # Fills deliberately remain stale authored evidence in private IR. Mark
    # the entire frame dirty, rather than silently treating stale fill as valid.
    return dict(operations=report,operation_count=len(operations),
                edit_integrity_ok=True,connectivity_checked=False,drc_checked=False,
                changed_locked_layout_uuids=sorted(locked_changed),
                explicit_edit_intent_is_layout_authority=True,
                refill_required=True,release_authority=False)
