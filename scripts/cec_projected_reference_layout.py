"""Agent-owned, bounded opposite-face reference construction, not admission.

Native Reference fields stay visible and authoritative. New nonfunctional
guides are footprint children, so subsequent native part moves/flips carry
the reference and its guide together rather than leaving a stale root map.
"""
import math
import time

from cec_reference_layout import _mask_openings,_polygon,_stamp,_state


def _body(fp):
    """Exact single closed Fab body when unambiguous; otherwise native court."""
    import pcbnew as p
    import cec_assembly_envelope as envelope
    from shapely.geometry import LineString,box
    from shapely.ops import polygonize,unary_union
    court=envelope.polygon_from_native(fp.GetCourtyard(fp.GetLayer()))
    if court.geom_type!='Polygon' or not court.is_valid or court.interiors:
        raise ValueError('one_closed_native_projection_body_required')
    fab=p.B_Fab if fp.IsFlipped()else p.F_Fab
    lines=[]
    for item in fp.GraphicalItems():
        if item.GetLayer()!=fab or item.GetClass()!='PCB_SHAPE' or item.IsAnyFill():
            continue
        if item.GetShape()==p.SHAPE_T_RECT:
            a,z=item.GetStart(),item.GetEnd()
            lines.append(box(min(a.x,z.x)/1e6,min(a.y,z.y)/1e6,
                max(a.x,z.x)/1e6,max(a.y,z.y)/1e6).boundary)
        elif item.GetShape()==p.SHAPE_T_SEGMENT:
            lines.append(LineString([(q.x/1e6,q.y/1e6)for q in(item.GetStart(),item.GetEnd())]))
        else:
            return court,'native_courtyard'
    if lines:
        boundary=unary_union(lines)
        shapes=list(polygonize(boundary))
        if (len(shapes)==1 and not shapes[0].interiors and court.covers(shapes[0])
                and boundary.hausdorff_distance(shapes[0].boundary)<.000002):
            return shapes[0],'exact_unambiguous_native_Fab_body'
    return court,'native_courtyard'


def project_references(board,owner_uuids,*,include_hidden=False,height_mm=1.,
                       stroke_mm=.15,clearance_mm=.15,edge_mm=.2,
                       grid_mm=.1,max_gap_mm=2.,timeout_s=6.):
    """Project selected real bodies, with aperture-only guide interruptions.

    No arbitrary guide clipping, text hiding, string edits or part/copper
    mutations. A failed seat leaves its original field untouched and adds
    nothing. A complete private output still needs independent receiving.
    """
    import pcbnew as p
    import cec_assembly_envelope as envelope
    import cec_board_geometry as geometry
    from shapely import affinity
    from shapely.geometry import LineString
    from shapely.ops import nearest_points,unary_union
    from shapely.prepared import prep
    from shapely.strtree import STRtree

    selected=list(owner_uuids)
    values=(height_mm,stroke_mm,clearance_mm,edge_mm,grid_mm,max_gap_mm,timeout_s)
    if (any(type(q)not in(int,float)or not math.isfinite(q)or q<=0 for q in values)
            or timeout_s>8 or type(include_hidden)is not bool or len(selected)>256
            or len(selected)!=len(set(selected))):
        raise ValueError('bounded_explicit_projected_reference_parameters_required')
    started=time.monotonic();deadline=started+timeout_s
    uid=lambda q:q.m_Uuid.AsString()
    fps={uid(q):q for q in board.GetFootprints()}
    if not set(selected)<=set(fps):
        raise ValueError('exact_native_projection_owner_UUIDs_required')
    material=envelope.polygon_from_native(geometry.outline_material(board))
    usable=prep(material.buffer(-edge_mm-.003,join_style=2))
    quantum=max(1,round(grid_mm*1e6));guard=clearance_mm+.003
    fixed={};openings={};new_ink={p.F_SilkS:[],p.B_SilkS:[]}
    for face in(p.F_SilkS,p.B_SilkS):
        cu=p.F_Cu if face==p.F_SilkS else p.B_Cu
        openings[face]=unary_union(_mask_openings(board,face))
        ink=[_polygon(q,face)for q in [*board.GetDrawings(),*(v for fp in fps.values()
            for v in [*fp.GraphicalItems(),*fp.GetFields()])]
            if q.GetLayer()==face and(not hasattr(q,'IsVisible')or q.IsVisible())]
        bodies=[envelope.polygon_from_native(fp.GetCourtyard(fp.GetLayer()))
            for fp in fps.values()if fp.GetLayer()==cu and fp.GetCourtyard(fp.GetLayer()).OutlineCount()]
        fixed[face]=unary_union([*ink,*bodies,openings[face]])
    projected={}
    for key,fp in fps.items():
        try:projected[key]=_body(fp)
        except ValueError:pass
    records=[];unresolved=[]
    for key in selected:
        if time.monotonic()>=deadline:
            unresolved.append(dict(owner_uuid=key,reason='deadline_not_visited'));continue
        fp=fps[key];field=fp.Reference();old=_state(field);old_layer=field.GetLayer()
        if (key not in projected or field.IsLocked()or field.GetFont()is not None
                or old_layer not in(p.F_SilkS,p.B_SilkS)
                or(not field.IsVisible()and not include_hidden)):
            unresolved.append(dict(owner_uuid=key,reference=fp.GetReference(),reason='ineligible_native_field_or_body'));continue
        face=p.F_SilkS if fp.IsFlipped()else p.B_SilkS
        if old_layer==face:
            unresolved.append(dict(owner_uuid=key,reference=fp.GetReference(),reason='already_opposite_face'));continue
        body,basis=projected[key];x0,y0,x1,y1=body.bounds
        clip=openings[face].buffer(guard+stroke_mm/2,join_style=2)
        segments=[];collapsed_fragment=False
        for a,z in zip(body.exterior.coords,list(body.exterior.coords)[1:]):
            kept=LineString([a,z]).difference(clip)
            for line in [kept]if kept.geom_type=='LineString'else list(kept.geoms):
                if line.is_empty:continue
                if line.geom_type=='LineString'and len(line.coords)==2 and line.length>0:
                    segment=[[round(v*1e6)/1e6 for v in point]for point in line.coords]
                    if segment[0]==segment[1]:collapsed_fragment=True
                    else:segments.append(segment)
        directions={round(math.atan2(z[1]-a[1],z[0]-a[0])%math.pi,8)for a,z in segments}
        if collapsed_fragment or len(segments)<2 or len(directions)<2:
            unresolved.append(dict(owner_uuid=key,reference=fp.GetReference(),reason='no_usable_aperture_interrupted_guide'));continue
        guides=unary_union([LineString(q).buffer(stroke_mm/2)for q in segments])
        blocked=prep(unary_union([fixed[face],*new_ink[face]]).buffer(guard,join_style=2))
        if not usable.covers(guides)or blocked.intersects(guides):
            unresolved.append(dict(owner_uuid=key,reference=fp.GetReference(),reason='projected_guide_not_clear'));continue
        others=[shape for other,(shape,_)in projected.items()if other!=key]
        other_tree=STRtree(others)
        trials=[]
        try:
            for angle in(0,90):
                style=dict(old,at_nm=[0,0],angle_deg=angle,size_nm=[round(height_mm*1e6)]*2,
                    stroke_nm=round(stroke_mm*1e6),mirrored=face==p.B_SilkS,visible=True,
                    hjust=int(p.GR_TEXT_H_ALIGN_CENTER),vjust=int(p.GR_TEXT_V_ALIGN_CENTER))
                field.SetLayer(face);_stamp(field,style);glyph=_polygon(field,face)
                a,b,c,d=glyph.bounds
                centers=[(body.centroid.x,body.centroid.y)]
                for gap in sorted({.3,.6,1.,min(2.,max_gap_mm),max_gap_mm}):
                    for fraction in(0.,.25,.5,.75,1.):
                        x=x0+fraction*(x1-x0);y=y0+fraction*(y1-y0)
                        centers.extend(((x,y0-gap-d),(x,y1+gap-b),(x0-gap-c,y),(x1+gap-a,y)))
                for xy in centers:
                    at=tuple(round(q*1e6/quantum)*quantum for q in xy)
                    trials.append((math.dist((at[0]/1e6,at[1]/1e6),(body.centroid.x,body.centroid.y))
                        +(.25 if angle else 0),angle,at,glyph,style))
        finally:
            field.SetLayer(old_layer);_stamp(field,old)
        chosen=None;seen=set()
        def test(shape):
            if (not usable.covers(shape)or blocked.intersects(shape)
                    or shape.distance(body)>max_gap_mm
                    or len(other_tree.query(shape.buffer(guard),predicate='intersects'))):
                return None
            if body.buffer(-(stroke_mm/2+guard),join_style=2).covers(shape):
                leader=None
            else:
                if guides.distance(shape)<guard:return None
                start,end=nearest_points(body,shape.envelope.buffer(guard+stroke_mm/2,join_style=2))
                if start.distance(end)<.000002:return None
                leader=[[q.x,q.y]for q in(start,end)]
            ink=unary_union([guides,shape,*([LineString(leader).buffer(stroke_mm/2)]if leader else[])])
            if (not usable.covers(ink)or blocked.intersects(ink)
                    or leader and len(other_tree.query(LineString(leader).buffer(guard+stroke_mm/2),predicate='intersects'))):
                return None
            return ink,leader
        for _,angle,at,glyph,style in sorted(trials,key=lambda q:q[:3]):
            if time.monotonic()>=deadline:break
            if(angle,at)in seen:continue
            seen.add((angle,at))
            if test(affinity.translate(glyph,at[0]/1e6,at[1]/1e6))is None:continue
            row=dict(style,at_nm=list(at))
            try:
                field.SetLayer(face);_stamp(field,row)
                actual=test(_polygon(field,face))
            except Exception:
                field.SetLayer(old_layer);_stamp(field,old)
                raise
            if actual is not None:
                chosen=row,actual;break
            field.SetLayer(old_layer);_stamp(field,old)
        if chosen is None:
            field.SetLayer(old_layer);_stamp(field,old)
            unresolved.append(dict(owner_uuid=key,reference=fp.GetReference(),reason='no_readable_opposite_face_seat'));continue
        state,(ink,leader)=chosen
        made=[];old_graphics={uid(q)for q in fp.GraphicalItems()}
        try:
            for a,z in [*segments,*([leader]if leader else[])]:
                item=p.PCB_SHAPE(fp);item.SetShape(p.SHAPE_T_SEGMENT);item.SetLayer(face)
                item.SetStart(p.VECTOR2I(*[round(q*1e6)for q in a]))
                item.SetEnd(p.VECTOR2I(*[round(q*1e6)for q in z]))
                item.SetWidth(round(stroke_mm*1e6));fp.Add(item);made.append(uid(item))
        except Exception:
            for item in list(fp.GraphicalItems()):
                if uid(item)not in old_graphics:fp.Remove(item)
            field.SetLayer(old_layer);_stamp(field,old)
            raise
        new_ink[face].append(ink)
        records.append(dict(owner_uuid=key,reference=fp.GetReference(),field_uuid=uid(field),
            source_layer=board.GetLayerName(old_layer),target_layer=board.GetLayerName(face),
            before=old,after=state,projection_basis=basis,body_xy_mm=list(map(list,body.exterior.coords)),
            guide_segments_xy_mm=segments,leader_xy_mm=leader,new_graphic_uuids=made,
            aperture_removed_guide_length_mm=max(0.,body.length-sum(math.dist(a,z)for a,z in segments)),
            footprint_child_guides_follow_owner=True,reference_visible=True))
    return dict(records=records,unresolved=unresolved,visited=len(records)+len(unresolved),
        selected=len(selected),elapsed_s=time.monotonic()-started,
        parameters=dict(height_mm=height_mm,stroke_mm=stroke_mm,clearance_mm=clearance_mm,
            edge_mm=edge_mm,grid_mm=grid_mm,max_gap_mm=max_gap_mm,include_hidden=include_hidden),
        references_hidden=0,parts_copper_rules_and_source_functional_ink_unchanged=True,
        independent_saved_native_and_factory_receiving_required=True,release_authority=False)
