"""Independent saved-board invariants for an entire edited functional region.

No constructor receipts authorize physical outcomes. Read actual saved source
and candidate geometry, preserve complete native component/process/rule/net
definitions, and commission the retained independent physical receivers.
"""
from __future__ import annotations

import time
import json
from pathlib import Path

from .identity import require
from .native import _native


def _boards(source,candidate):
    pcbnew,quiet=_native()
    boards=[]
    import cec_additive_route_receiving as native
    import cec_return_plane_preview as authors
    names={'segment':'PCB_TRACK','arc':'PCB_ARC','via':'PCB_VIA','zone':'ZONE','pad':'PAD'}
    for path in(source,candidate):
        root,_=native._nodes(path);literal={}
        table={r[1]:json.loads(r[2])for r in root if isinstance(r,list)and len(r)==3 and r[0]=='net'}
        def walk(node):
            if not isinstance(node,list)or not node:return
            if node[0]in names:
                key=next((r[1].strip('"')for r in node if isinstance(r,list)and len(r)==2 and r[0]=='uuid'),None)
                if key is not None:
                    net=next((r[1]for r in node if isinstance(r,list)and len(r)>=2 and r[0]=='net'),None)
                    name=''if net is None else json.loads(net)if net.startswith('"')else table.get(net,'')
                    require(key not in literal,'bulk_ambiguous_literal_saved_authorship')
                    literal[key]=(names[node[0]],name)
            for row in node:
                if isinstance(row,list):walk(row)
        walk(root);board=pcbnew.LoadBoard(str(path))
        require(authors._authorship(board).keys()==literal.keys()
                and all(row[:2]==literal[key]for key,row in authors._authorship(board).items()),
                'bulk_saved_loader_changed_literal_authored_net_or_primitive')
        boards.append(board)
    return tuple(boards)


def _native_nodes(board):
    import cec_native_construction_frame as frame
    return frame.nodes(board,time.monotonic()+8.)


def _without(node,fields):
    import cec_copper_echo as syntax
    return syntax._freeze([r for r in node if not(isinstance(r,list)and r and r[0]in fields)])


def _result(call):
    started=time.monotonic()
    try:
        return dict(ok=True,complete=True,errors=[],**call(),elapsed_s=round(time.monotonic()-started,6),
                    release_authority=False)
    except (ValueError,TypeError,KeyError,RuntimeError)as exc:
        return dict(ok=False,complete=False,errors=[str(exc)],elapsed_s=round(time.monotonic()-started,6),
                    release_authority=False)



def _saved_group_layout(path):
    """Validate saved group metadata before a malformed graph reaches KiCad."""
    import cec_additive_route_receiving as native
    require(Path(path).stat().st_size<=32*1024*1024,'bulk_saved_group_board_size_bound')
    root,top=native._nodes(path);actual=set();stack=[(root,None,None)]
    while stack:
        node,parent_tag,dimension_label_alias=stack.pop()
        if not isinstance(node,list):continue
        uuid_rows=[r for r in node if isinstance(r,list)and len(r)==2 and r[0]=='uuid']
        require(all(type(r[1])is str for r in uuid_rows),'bulk_saved_native_uuid_scalar_required')
        keys=[r[1].strip('"')for r in uuid_rows]
        require(len(keys)<=1,'bulk_ambiguous_saved_native_uuid')
        for key in keys:
            # Native PCB dimensions inherit their embedded PCB_TEXT identity:
            # KiCad itself emits the parent UUID again on its single direct
            # gr_text child. This is one addressable drawing, not two items.
            # Never generalize that alias to pads, groups, siblings or other
            # nested primitives, nor to two labels under one dimension.
            alias=(node[0]=='gr_text'and key==dimension_label_alias)
            require(key and(key not in actual or alias),'bulk_ambiguous_saved_native_uuid')
            actual.add(key)
        require(len(actual)<=65536,'bulk_saved_group_native_inventory_bound')
        labels=[row for row in node if isinstance(row,list)and row and row[0]=='gr_text']
        label=labels[0]if parent_tag=='kicad_pcb'and node[0]=='dimension'and len(labels)==len(keys)==1 else None
        stack.extend((row,node[0],keys[0]if row is label else None)
                     for row in node if isinstance(row,list))
    groups={key:node for key,node in top.items()if node[0]=='group'}
    require(len(groups)<=1024,'bulk_saved_group_inventory_bound')
    owners={};indegree={key:0 for key in groups};edges={key:[]for key in groups}
    for key,node in groups.items():
        require(len(node)>1 and type(node[1])is str,'bulk_saved_group_name_scalar_required')
        name=json.loads(node[1])if node[1].startswith('"')else node[1]
        require(type(name)is str and len(name)<=4096 and '\x00'not in name,
                'bulk_bounded_saved_group_name_required')
        rows=[r for r in node if isinstance(r,list)and r and r[0]=='members']
        require(len(rows)<=1,'bulk_unique_saved_group_members_required')
        require(all(type(member)is str and member for row in rows for member in row[1:]),
                'bulk_saved_group_member_scalar_required')
        members=native._members(node)
        require(len(members)<=8192 and members<=actual and key not in members,
                'bulk_saved_group_requires_actual_native_members')
        for member in members:
            require(member not in owners,'bulk_saved_group_member_has_multiple_parents')
            owners[member]=key
            if member in groups:edges[key].append(member);indegree[member]+=1
    ready=[key for key,value in indegree.items()if not value];visited=0
    while ready:
        key=ready.pop();visited+=1
        for child in edges[key]:
            indegree[child]-=1
            if not indegree[child]:ready.append(child)
    require(visited==len(groups),'bulk_saved_group_membership_cycle')
    return groups


def _group_scalar_identity(value):
    """Native quoting changes do not change the interpreted metadata value."""
    if isinstance(value,list):return tuple(_group_scalar_identity(row)for row in value)
    return json.loads(value)if isinstance(value,str)and value.startswith('"')else value


def receive(source,candidate,*,process_authority=None):
    """Exact full native conservation, with poses/copper/subtractive outlines.

    Normalize each candidate footprint back to its actual Source pose on a
    private loaded board. Compare its ENTIRE native definition, including all
    pads, local geometry, values, properties, masks, drills, locks and models.
    Everything outside edited copper and explicitly verified growth-only Source
    reservations remains literal source authority. Restrictions never weaken.
    """
    verified_process=None
    def check():
        import cec_copper_echo as syntax
        import cec_force_current as force
        saved_groups=_saved_group_layout(candidate)
        old,new=_boards(source,candidate)
        require(force._sidecars(source)==force._sidecars(candidate),'bulk_source_rules_or_companions_changed')
        roots=[];nodes=[]
        for board in(old,new):
            root,byid=_native_nodes(board);roots.append(root);nodes.append(byid)
        a,b=nodes
        from . import local_vip
        local_vip.preserve_untyped_scope(old,new,a,b,
            typed_additions=verified_process is not None and bool(verified_process._local_vias))
        from . import outline_edit
        edge_rows=lambda rows:{key:syntax._freeze(node)for key,node in rows.items()
                              if outline_edit.edge_node(node)}
        outline_changed=edge_rows(a)!=edge_rows(b)
        # A pose edit can also move footprint-owned Edge.Cuts even when the
        # outer board drawings are byte-identical. Observe before restoring
        # poses for component-definition conservation.
        pcbnew,_quiet=_native()
        source_fps={str(fp.m_Uuid.AsString()):fp for fp in old.GetFootprints()}
        candidate_fps={str(fp.m_Uuid.AsString()):fp for fp in new.GetFootprints()}
        native_pose=lambda fp:(tuple(fp.GetPosition()),fp.GetOrientationDegrees(),fp.IsFlipped())
        outline_changed=outline_changed or any(
            key in candidate_fps and native_pose(fp)!=native_pose(candidate_fps[key])
            and any(obj.GetLayer()==pcbnew.Edge_Cuts for obj in fp.GraphicalItems())
            for key,fp in source_fps.items())
        outline_receipt=(outline_edit.receive(old,new,a,b,time.monotonic()+8.)
                         if outline_changed else dict(changed=False))
        require(saved_groups.keys()=={key for key,node in b.items()if node[0]=='group'},
                'bulk_saved_loader_changed_group_inventory')
        fps=[{str(f.m_Uuid.AsString()):f for f in board.GetFootprints()}for board in(old,new)]
        require(fps[0].keys()==fps[1].keys(),'bulk_component_inventory_changed')
        moved=[]
        for key,fp in fps[0].items():
            child=fps[1][key]
            require(child.IsFlipped()==fp.IsFlipped(),'bulk_component_side_or_process_changed')
            pose=lambda f:(tuple(f.GetPosition()),f.GetOrientationDegrees())
            if pose(fp)!=pose(child):moved.append(fp.GetReference())
            child.SetOrientationDegrees(fp.GetOrientationDegrees());child.SetPosition(fp.GetPosition())
        _,normalized=_native_nodes(new)
        for key in fps[0]:
            require(syntax._freeze(a[key])==syntax._freeze(normalized[key]),
                    'bulk_native_component_or_pad_definition_changed:'+key)
        allowed={'segment','arc','via','zone'}
        for key in a.keys()|b.keys():
            first,last=a.get(key),b.get(key)
            kind=(first or last)[0]
            if kind=='footprint':continue
            if outline_edit.edge_node(first)or outline_edit.edge_node(last):
                # Received above, before footprint pose normalization can
                # hide a moved footprint-owned substrate cutout.
                require(first is None or outline_edit.edge_node(first),'bulk_outline_uuid_reused_for_non_edge')
                require(last is None or outline_edit.edge_node(last),'bulk_outline_uuid_reused_for_non_edge')
                continue
            if kind=='group':
                # Names and memberships are derived layout metadata. Native
                # terminals, ratings and physical receivers supply authority.
                require(last is None or last[0]=='group','bulk_native_group_uuid_reused_for_material')
                if last is not None:
                    require(key in saved_groups and _group_scalar_identity(saved_groups[key])==
                            _group_scalar_identity(last),'bulk_saved_loader_changed_group_metadata:'+key)
                continue
            if kind not in allowed:
                require(first is not None and last is not None
                        and syntax._freeze(first)==syntax._freeze(last),'bulk_native_non_copper_changed:'+key)
                continue
            if first is not None and last is not None:
                require(first[0]==last[0],'bulk_native_copper_class_changed:'+key)
            if kind=='zone':
                def rule(node):return any(isinstance(r,list)and r and r[0]=='keepout'for r in node)
                if any(rule(n)for n in(first,last)if n is not None):
                    require(first is not None and last is not None
                            and (syntax._freeze(first)==syntax._freeze(last)
                                 or verified_process is not None
                                 and verified_process.accepts_source_rule_growth(key,last)),
                            'bulk_rule_area_changed:'+key)
                elif first is not None and last is not None:
                    require(_without(first,{'name','polygon','filled_polygon','fill_segments'})==
                            _without(last,{'name','polygon','filled_polygon','fill_segments'}),
                            'bulk_zone_process_or_authorship_changed:'+key)
                elif last is not None:
                    require(any(n[0]=='zone'and _without(n,{'uuid','name','net','polygon','filled_polygon','fill_segments'})==
                        _without(last,{'uuid','name','net','polygon','filled_polygon','fill_segments'})for n in a.values())
                        or verified_process is not None and verified_process.accepts(key,last),
                        'bulk_new_zone_requires_source_process_template:'+key)
            elif kind=='via':
                fields={'at'}if first is not None and last is not None else {'uuid','at','net'}
                if first is not None and last is not None:
                    require(_without(first,fields)==_without(last,fields),'bulk_via_process_or_net_changed:'+key)
                elif last is not None:
                    require(any(n[0]=='via'and _without(n,fields)==_without(last,fields)for n in a.values())
                            or verified_process is not None and verified_process.accepts(key,last),
                            'bulk_new_via_requires_source_process_template:'+key)
            elif first is not None and last is not None:
                require(_without(first,{'start','mid','end','width','layer'})==
                        _without(last,{'start','mid','end','width','layer'}),
                        'bulk_track_authorship_or_process_changed:'+key)
        # Complete top-level settings/net table/stack/metadata are immutable.
        def metadata(root,byid):
            owned={id(n)for n in byid.values()}
            return syntax._freeze([n for n in root if id(n)not in owned])
        require(metadata(roots[0],a)==metadata(roots[1],b),'bulk_native_rules_nets_or_board_metadata_changed')
        changed=[u for u in a.keys()|b.keys()if u not in a or u not in b or syntax._freeze(a[u])!=syntax._freeze(b[u])]
        return dict(scope='whole_region_native_definition_conservation',moved_references=sorted(moved),
                    changed_native_items=len(changed),netlist_and_pad_definitions_preserved=True,
                    complete_native_process_and_rules_preserved=True,
                    substrate=outline_receipt,
                    derived_layout_groups_received=len(saved_groups),
                    group_metadata_grants_engineering_authority=False)
    def checked():
        nonlocal verified_process
        if process_authority is None:return check()
        from . import process_authority as authority
        verified_process=authority.verify(source,candidate,process_authority)
        try:
            result=check();result['process_authority']=verified_process.receipt()
            return result
        finally:verified_process.revalidate()
    return _result(checked)


def bulk_partitions(source,candidate,*,board_hint):
    def check():
        import cec_native_partition_pair as partitions
        import cec_force_current as force
        old,new=_boards(source,candidate)
        deadline=time.monotonic()+8.
        bounds=dict(items=16384,polygons=4096,vertices=200000)
        inventories=[partitions._inventory(board,deadline,bounds)for board in(old,new)]
        require(sum(r['vertices']for r in inventories)<=bounds['vertices']
                and sum(r['polygons']for r in inventories)<=bounds['polygons'],
                'bulk_terminal_partition_total_fill_complexity_bound')
        def terminal(item):
            owner=item.GetParentFootprint()
            return (force._uid(owner),str(owner.GetReference()),force._uid(item),
                    str(item.GetNumber()),str(item.GetNetname()))
        terminals=[];parts=[]
        for inventory in inventories:
            rows={};groups={}
            for key,item in inventory['live'].items():
                partitions._tick(deadline)
                if item.GetClass()!='PAD':continue
                identity=terminal(item)
                require(identity not in rows,'bulk_ambiguous_semantic_terminal_identity')
                rows[identity]=key
                groups.setdefault(inventory['component_of'][key],set()).add(identity)
            terminals.append(rows)
            parts.append(list(groups.values()))
        require(terminals[0].keys()==terminals[1].keys(),
                'bulk_saved_terminal_net_or_component_identity_changed')
        # Conductors and derived zone annotations may be wholly replaced.
        # Preserve the actual source terminal relations through the completed
        # physical island graph, never through a common zone UUID or location.
        demoted=[part for part in parts[0]if not any(part<=other for other in parts[1])]
        partitions._tick(deadline)
        require(not demoted,'bulk_saved_source_terminal_partition_lost')
        return dict(scope='all_saved_native_terminal_connectivity_partitions',
            partitions=dict(preserved=True,terminal_count=len(terminals[0]),
                source_component_count=len(parts[0]),candidate_component_count=len(parts[1]),
                source_fill_island_count=inventories[0]['polygons'],
                candidate_fill_island_count=inventories[1]['polygons'],
                whole_zone_uuid_connectivity_credit=False,
                retired_copper_and_zone_identity_preservation_required=False,
                actual_native_island_graphs=True,current_capacity_qualified=False))
    return _result(check)


def bulk_bypass(source,candidate,*,board_hint):
    def check():
        import cec_constraints as constraints
        import cec_force_current as force
        old,new=_boards(source,candidate)
        with force._thermal_hint(board_hint):
            results=[constraints._device_bypass_assignment(board,project_max_mm=3.5)for board in(old,new)]
        def contract(value):
            # Native PAD equality includes its absolute pose. Pose is an
            # independently received edit, not a change to manufacturer
            # bypass obligations. Retain exact native terminal identity and
            # EVERY scalar/list/dict contract field, without serializing SWIG
            # handles or discarding multi-cap obligations on the same pin.
            if value is None or type(value)in(str,int,float,bool):return value
            if type(value)in(list,tuple):return [contract(v)for v in value]
            if type(value)is dict:return {k:contract(v)for k,v in value.items()}
            require(hasattr(value,'GetClass')and value.GetClass()=='PAD',
                    'known_native_terminal_bypass_contract_required')
            return dict(native_class='PAD',uuid=str(value.m_Uuid.AsString()),
                footprint_uuid=str(value.GetParentFootprint().m_Uuid.AsString()),
                pin=str(value.GetNumber()),net=str(value.GetNetname()))
        def obligations(result):
            rows={r['id']:contract(r)for r in result['requirements']}
            require(len(rows)==len(result['requirements']),'unique_complete_device_bypass_obligations_required')
            return rows
        require(obligations(results[0])==obligations(results[1]),'bulk_device_bypass_requirements_changed')
        def assigned(result):
            return {r['requirement']['id']:r['cap_ref']
                    for r in result['assigned'].values()}
        first,last=map(assigned,results)
        lost=sorted(k for k,v in first.items()if last.get(k)!=v)
        require(not lost,'bulk_source_device_bypass_assignment_lost_or_changed:'+','.join(lost))
        return dict(scope='immutable_device_specific_bypass_requirements_and_known_assignments',
                    requirement_count=len(obligations(results[0])),preserved_assignments=len(first),
                    inherited_missing_requirements=contract(results[0]['missing']),
                    candidate_missing_requirements=contract(results[1]['missing']),full_decoupling_qualified=not results[1]['missing'])
    return _result(check)


def bulk_returns(source,candidate,*,board_hint):
    import cec_ground_return_preservation as ground
    old,new=_boards(source,candidate)
    return ground.receive(old,new,timeout_s=8.)


def bulk_mechanical(source,candidate,*,board_hint):
    """Native moved-body courtyards and board bounds; assembly stays separate."""
    started=time.monotonic();deadline=started+8.
    result=dict(ok=False,complete=False,errors=[],scope='native_moved_footprint_courtyards_and_board_edge',
                release_authority=False,assembly_and_height_qualification=False)
    try:
        import cec_escape_pose_frontier as frontier
        pcbnew,quiet=_native();old,new=_boards(source,candidate)
        first={str(fp.m_Uuid.AsString()):fp for fp in old.GetFootprints()}
        last={str(fp.m_Uuid.AsString()):fp for fp in new.GetFootprints()}
        require(first.keys()==last.keys(),'bulk_mechanical_source_component_inventory_changed')
        pose=lambda fp:(tuple(fp.GetPosition()),fp.GetOrientationDegrees()%360,fp.IsFlipped())
        moved=[key for key in first if pose(first[key])!=pose(last[key])]
        from . import outline_edit
        import cec_copper_echo as syntax
        before_nodes,after_nodes=_native_nodes(old)[1],_native_nodes(new)[1]
        edges=lambda nodes:{key:syntax._freeze(node)for key,node in nodes.items()
                            if outline_edit.edge_node(node)}
        outline_changed=edges(before_nodes)!=edges(after_nodes)
        if not moved and not outline_changed:
            return dict(result,ok=True,complete=True,moved_references=[],
                source_native_component_geometry_unchanged=True,elapsed_s=time.monotonic()-started)
        outline=pcbnew.SHAPE_POLY_SET();source_outline=pcbnew.SHAPE_POLY_SET()
        require(new.GetBoardPolygonOutlines(outline,False)and outline.OutlineCount()>0
                and old.GetBoardPolygonOutlines(source_outline,False)and source_outline.OutlineCount()>0,
                'complete_native_board_outline_required_for_moved_footprints')
        # A shrink can strand a stationary body too. Recheck its containment,
        # but only moved bodies can introduce a new courtyard pair conflict.
        checked=list(first)if outline_changed else moved
        refs=[last[key].GetReference()for key in moved]
        courtyards=frontier.courtyard_screen(new,refs)
        from . import mechanical_policy
        mechanical_context=mechanical_policy.context(source,board_hint)
        source_props={str(k):str(v)for k,v in old.GetProperties().asdict().items()}
        candidate_props={str(k):str(v)for k,v in new.GetProperties().asdict().items()}
        require(source_props.get('CEC_ASSEMBLY_POLICY')==candidate_props.get('CEC_ASSEMBLY_POLICY'),
                'bulk_mechanical_declared_assembly_policy_changed')
        missing=[];outside=[];planar=[];rigid_overhang=[]
        for key in checked:
            require(time.monotonic()<deadline,'bulk_mechanical_observation_deadline')
            before,after=first[key],last[key]
            face=pcbnew.B_Cu if after.IsFlipped()else pcbnew.F_Cu
            a,b=before.GetCourtyard(face),after.GetCourtyard(face)
            if not a.OutlineCount()or not b.OutlineCount():
                if mechanical_policy.exact_planar(before,after,before_nodes[key],after_nodes[key],mechanical_context):
                    planar.append(after.GetReference());continue
                missing.append(after.GetReference());continue
            # Existing edge-mounted source geometry is not fabricated away.
            # A changed pose may not add new courtyard material beyond the
            # actual substrate or its literal pre-existing overhang.
            old_out=a.CloneDropTriangulation();old_out.BooleanSubtract(source_outline)
            new_out=b.CloneDropTriangulation();new_out.BooleanSubtract(outline)
            new_out.BooleanSubtract(old_out)
            if new_out.OutlineCount():
                observed=mechanical_policy.rigid_edge_overhang(before,after,before_nodes[key],after_nodes[key],
                    source_outline,outline,mechanical_context)
                if observed is None:
                    observed=mechanical_policy.co_moving_edge_overhang(before,after,before_nodes[key],after_nodes[key],
                        source_outline,outline,mechanical_context)
                if observed:rigid_overhang.append(observed)
                else:outside.append(after.GetReference())
        # Missing selected courtyards are exempt only for the same proven
        # Source-exact planar graphics, never arbitrary zero-height names.
        courtyards['missing_selected']=[ref for ref in courtyards.get('missing_selected',[])if ref not in planar]
        courtyards['ok']=not courtyards['conflicts']and not courtyards['missing_selected']
        result.update(complete=not missing,ok=not missing and not outside and courtyards['ok'],
            moved_references=sorted(refs),native_courtyards=courtyards,
            outline_changed=outline_changed,
            edge_checked_references=sorted(last[key].GetReference()for key in checked),
            missing_source_or_candidate_courtyards=sorted(missing),new_board_overhang_refs=sorted(outside),
            source_exact_approved_planar_graphics=sorted(planar),
            source_exact_rigid_permitted_edge_overhangs=rigid_overhang,
            mechanical_policy_authority=mechanical_context['authority'])
        if missing:result['errors'].append('moved_footprint_mechanical_geometry_unknown')
        if outside:result['errors'].append('moved_footprint_new_board_edge_overhang')
        if courtyards['conflicts']:result['errors'].append('moved_footprint_native_courtyard_conflicts')
    except (ValueError,TypeError,KeyError,RuntimeError,OSError)as exc:
        result['errors'].append(str(exc))
    result['elapsed_s']=time.monotonic()-started
    return result


def bulk_fill(source,candidate,*,board_hint):
    def check():
        from . import fill_plan
        from cec_native_frozen_zone_access import _zones
        _,new=_boards(source,candidate);expected=_zones(new)
        # Literal retained source fill is checked before native compilation;
        # the generated subset must independently converge to the saved fill.
        result=fill_plan.compile(source,new,time.monotonic()+8.)
        require(_zones(new)==expected,'bulk_saved_fill_differs_from_independent_native_compilation')
        return dict(scope='independent_completed_snapshot_native_fill_replay',fill=result)
    return _result(check)


def bulk_power_material(source,candidate,*,board_hint):
    """Old material may be retired; completed native rated paths own acceptance."""
    from .completed_power import receive
    return receive(source,candidate,board_hint=board_hint)
