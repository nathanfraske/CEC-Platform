"""Bounded native reference-field authoring for an agent-owned layout pass.

This proposes/applies readable same-face reference positions, not admission.
It never moves parts/copper, changes strings, suppresses a reference, or
erases functional ink. Unseated references remain exactly as supplied.
"""
from __future__ import annotations

import math
import time


def _polygon(item,layer):
    import pcbnew as p
    import cec_assembly_envelope as envelope
    poly=p.SHAPE_POLY_SET()
    if hasattr(item,'TransformTextToPolySet'):
        item.TransformTextToPolySet(poly,0,1000,p.ERROR_OUTSIDE)
    else:
        item.TransformShapeToPolygon(poly,layer,0,1000,p.ERROR_OUTSIDE,False)
    poly.Simplify()
    return envelope.polygon_from_native(poly)


def _state(field):
    return dict(at_nm=list(field.GetPosition()),angle_deg=field.GetTextAngle().AsDegrees(),
        size_nm=list(field.GetTextSize()),stroke_nm=field.GetTextThickness(),
        mirrored=field.IsMirrored(),visible=field.IsVisible(),
        hjust=int(field.GetHorizJustify()),vjust=int(field.GetVertJustify()))


def _stamp(field,row):
    import pcbnew as p
    field.SetPosition(p.VECTOR2I(*row['at_nm']))
    field.SetTextAngle(p.EDA_ANGLE(row['angle_deg'],p.DEGREES_T))
    field.SetTextSize(p.VECTOR2I(*row['size_nm']))
    field.SetTextThickness(row['stroke_nm'])
    field.SetMirrored(row['mirrored'])
    field.SetVisible(row['visible'])
    field.SetHorizJustify(row['hjust'])
    field.SetVertJustify(row['vjust'])


def _mask_openings(board,face):
    """Conservative actual pads/mask graphics plus every native drilled hole."""
    import pcbnew as p
    import cec_assembly_envelope as envelope
    mask=p.F_Mask if face==p.F_SilkS else p.B_Mask
    cu=p.F_Cu if face==p.F_SilkS else p.B_Cu
    rows=[]
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if pad.IsOnLayer(mask):
                poly=p.SHAPE_POLY_SET()
                pad.TransformShapeToPolygon(poly,cu,int(pad.GetSolderMaskExpansion(mask)),1000,p.ERROR_OUTSIDE)
                rows.append(envelope.polygon_from_native(poly))
            if pad.HasHole():
                poly=p.SHAPE_POLY_SET()
                pad.GetEffectiveHoleShape().TransformToPolygon(poly,1000,p.ERROR_OUTSIDE)
                rows.append(envelope.polygon_from_native(poly))
    for via in board.GetTracks():
        if via.GetClass()!='PCB_VIA' or not via.IsOnLayer(cu):
            continue
        if not via.IsTented(face):
            poly=p.SHAPE_POLY_SET()
            via.TransformShapeToPolygon(poly,cu,int(via.GetSolderMaskExpansion()),1000,p.ERROR_OUTSIDE)
            rows.append(envelope.polygon_from_native(poly))
        poly=p.SHAPE_POLY_SET()
        via.GetEffectiveHoleShape().TransformToPolygon(poly,1000,p.ERROR_OUTSIDE)
        rows.append(envelope.polygon_from_native(poly))
    for item in [*board.GetDrawings(),*(q for fp in board.GetFootprints()
                 for q in [*fp.GraphicalItems(),*fp.GetFields()])]:
        if item.GetLayer()==mask and (not hasattr(item,'IsVisible')or item.IsVisible()):
            rows.append(_polygon(item,mask))
    return rows


def reflow(board,*,height_mm=1.,stroke_mm=.15,clearance_mm=.15,edge_mm=.2,
           grid_mm=.1,max_gap_mm=2.,include_hidden=False,protected_field_uuids=(),
           passes=2,timeout_s=6.):
    """Finite local field seats with literal-stay fallback and explicit debt.

    All other live references remain obstacles while an owner is moved. Thus
    an unseated original cannot later invalidate an accepted neighbour. The
    pass may be incomplete on its deadline; unvisited/currently unseated
    fields are retained and reported, never hidden to improve the score.
    """
    import pcbnew as p
    import cec_assembly_envelope as envelope
    import cec_board_geometry as geometry
    from shapely import affinity
    from shapely.ops import unary_union
    from shapely.prepared import prep
    from shapely.strtree import STRtree

    values=(height_mm,stroke_mm,clearance_mm,edge_mm,grid_mm,max_gap_mm,timeout_s)
    if (any(type(q)not in(int,float)or not math.isfinite(q)or q<=0 for q in values)
            or timeout_s>8 or type(passes)is not int or not 1<=passes<=4
            or type(include_hidden)is not bool):
        raise ValueError('bounded_explicit_reference_layout_parameters_required')
    start=time.monotonic()
    deadline=start+timeout_s
    uid=lambda q:q.m_Uuid.AsString()
    protected=set(protected_field_uuids)
    fps=list(board.GetFootprints())
    if len(fps)>2048:
        raise ValueError('reference_layout_footprint_budget')
    originals={uid(fp.Reference()):_state(fp.Reference())for fp in fps}
    grouped={uid(q)for group in board.Groups()for q in group.GetItems()}
    fields={uid(fp.Reference()):fp.Reference()for fp in fps}
    owners={uid(fp.Reference()):fp for fp in fps}
    eligible={key:field for key,field in fields.items()if key not in protected|grouped
        and not field.IsLocked()and field.GetLayer()in(p.F_SilkS,p.B_SilkS)
        and field.GetFont()is None and (field.IsVisible()or include_hidden)}
    material=envelope.polygon_from_native(geometry.outline_material(board))
    material=prep(material.buffer(-edge_mm-.003,join_style=2))
    quantum=max(1,round(grid_mm*1e6))
    bodies={}
    for fp in fps:
        poly=fp.GetCourtyard(fp.GetLayer())
        if poly.OutlineCount():
            shape=envelope.polygon_from_native(poly)
            if shape.is_valid and not shape.is_empty:
                bodies[uid(fp)]=shape
    fixed={}
    body_trees={}
    body_ids={}
    for face in(p.F_SilkS,p.B_SilkS):
        cu=p.F_Cu if face==p.F_SilkS else p.B_Cu
        parts=[fp for fp in fps if fp.GetLayer()==cu and uid(fp)in bodies]
        body_ids[face]=[uid(fp)for fp in parts]
        body_shapes=[bodies[key]for key in body_ids[face]]
        body_trees[face]=STRtree(body_shapes)
        ink=[]
        for item in [*board.GetDrawings(),*(q for fp in fps
                     for q in [*fp.GraphicalItems(),*fp.GetFields()])]:
            if (item.GetLayer()==face and uid(item)not in eligible
                    and(not hasattr(item,'IsVisible')or item.IsVisible())):
                ink.append(_polygon(item,face))
        fixed[face]=prep(unary_union([*ink,*body_shapes,*_mask_openings(board,face)]).buffer(
            clearance_mm+.003,join_style=2))
    live={key:_polygon(field,field.GetLayer())for key,field in eligible.items()if field.IsVisible()}
    accepted={}
    unresolved={}
    completed=True
    trial_count=0
    for iteration in range(passes):
        for key in sorted(eligible,key=lambda k:(-len(eligible[k].GetText()),owners[k].GetReference())):
            if time.monotonic()>=deadline:
                completed=False
                break
            field=eligible[key]
            owner=owners[key]
            face=field.GetLayer()
            body=bodies.get(uid(owner))
            if body is None:
                unresolved[key]='no_saved_owner_courtyard'
                continue
            source_state=_state(field)
            # Retain all other CURRENT glyphs, including literal stays.
            others=[shape for other,shape in live.items()if other!=key and eligible[other].GetLayer()==face]
            other_tree=STRtree(others)
            own_index=body_ids[face].index(uid(owner)) if uid(owner)in body_ids[face]else None
            if own_index is None:
                unresolved[key]='reference_not_on_owner_face'
                continue
            x0,y0,x1,y1=body.bounds
            candidates=[]
            for angle in(0,90):
                style=dict(at_nm=[0,0],angle_deg=angle,
                    size_nm=[round(height_mm*1e6)]*2,stroke_nm=round(stroke_mm*1e6),
                    mirrored=face==p.B_SilkS,visible=True,
                    hjust=int(p.GR_TEXT_H_ALIGN_CENTER),vjust=int(p.GR_TEXT_V_ALIGN_CENTER))
                _stamp(field,style)
                glyph=_polygon(field,face)
                a,b,c,d=glyph.bounds
                centers=[tuple(v/1e6 for v in source_state['at_nm'])]
                for gap in sorted({clearance_mm+.01,min(max_gap_mm,.6),max_gap_mm}):
                    for fraction in(0.,.25,.5,.75,1.):
                        x=x0+fraction*(x1-x0)
                        y=y0+fraction*(y1-y0)
                        centers.extend(((x,y0-gap-d),(x,y1+gap-b),(x0-gap-c,y),(x1+gap-a,y)))
                for center in centers:
                    at=tuple(round(v*1e6/quantum)*quantum for v in center)
                    distance=math.dist((at[0]/1e6,at[1]/1e6),(body.centroid.x,body.centroid.y))
                    candidates.append((distance+(.4 if angle else 0),angle,at,glyph,style))
            _stamp(field,source_state)
            seen=set()
            found=None
            for _,angle,at,glyph,style in sorted(candidates,key=lambda q:q[:3]):
                if time.monotonic()>=deadline:
                    completed=False
                    break
                token=(angle,at)
                if token in seen:
                    continue
                seen.add(token)
                trial_count+=1
                def valid(shape):
                    if (not material.covers(shape)or fixed[face].intersects(shape)
                            or shape.distance(body)>max_gap_mm):
                        return False
                    expanded=shape.buffer(clearance_mm+.003,join_style=2)
                    if len(other_tree.query(expanded,predicate='intersects')):
                        return False
                    nearest=body_trees[face].query_nearest(shape,all_matches=True)
                    return len(nearest)==1 and nearest[0]==own_index
                predicted=affinity.translate(glyph,at[0]/1e6,at[1]/1e6)
                if not valid(predicted):
                    continue
                row=dict(style,at_nm=list(at))
                # The translated origin glyph is only a cheap proposal filter.
                # Native upright/owner transforms are measured at the actual
                # pose before accepting and reserving any seat.
                _stamp(field,row)
                shape=_polygon(field,face)
                if not valid(shape):
                    continue
                found=(row,shape)
                break
            if found is None:
                _stamp(field,source_state)
                unresolved[key]='no_clear_local_same_face_seat'
            else:
                row,shape=found
                _stamp(field,row)
                live[key]=shape
                accepted[key]=row
                unresolved.pop(key,None)
        if not completed:
            break
    changes=[]
    for key in sorted(accepted):
        now=_state(fields[key])
        if now!=originals[key]:
            changes.append(dict(field_uuid=key,footprint_uuid=uid(owners[key]),
                reference=owners[key].GetReference(),before=originals[key],after=now,
                layer=board.GetLayerName(fields[key].GetLayer())))
    # Unvisited fields are debt, even if their old positions happen to look OK.
    for key in eligible.keys()-accepted.keys():
        unresolved.setdefault(key,'not_seated_in_completed_budget')
    return dict(complete=completed,eligible=len(eligible),seated=len(accepted),
        changed=len(changes),restored_hidden=sum(not q['before']['visible']for q in changes),
        changes=changes,unresolved=[dict(field_uuid=k,reference=owners[k].GetReference(),reason=v)
            for k,v in sorted(unresolved.items())],candidate_trials=trial_count,
        parameters=dict(height_mm=height_mm,stroke_mm=stroke_mm,clearance_mm=clearance_mm,
            edge_mm=edge_mm,grid_mm=grid_mm,max_gap_mm=max_gap_mm,include_hidden=include_hidden,passes=passes),
        elapsed_s=time.monotonic()-start,source_strings_layers_material_and_functional_ink_unchanged=True,
        no_reference_hidden=True,independent_native_DRC_visual_and_association_receiving_required=True,
        release_authority=False)


def seat_board_text(board,uuids,*,height_mm=1.,stroke_mm=.15,clearance_mm=.15,
                    edge_mm=.2,grid_mm=.5,timeout_s=4.):
    """Seat explicitly selected nonfunctional board text on real material.

    Selection is deliberate: this never guesses that a pin/key/polarity label
    is decoration. It does not edit text, sides, angles, parts or copper. Native
    edge DRC alone can miss text wholly beyond the board, so containment is
    checked against the actual material, not distance to the nearest edge.
    """
    import pcbnew as p
    import cec_assembly_envelope as envelope
    import cec_board_geometry as geometry
    from shapely import affinity
    from shapely.ops import unary_union
    from shapely.prepared import prep

    values=(height_mm,stroke_mm,clearance_mm,edge_mm,grid_mm,timeout_s)
    selected=list(uuids)
    if (any(type(q)not in(int,float)or not math.isfinite(q)or q<=0 for q in values)
            or timeout_s>8 or len(selected)>64 or len(selected)!=len(set(selected))):
        raise ValueError('bounded_explicit_board_text_selection_required')
    uid=lambda q:q.m_Uuid.AsString()
    drawings={uid(q):q for q in board.GetDrawings()}
    grouped={uid(q)for group in board.Groups()for q in group.GetItems()}
    if any(key not in drawings or drawings[key].GetClass()!='PCB_TEXT'
           or drawings[key].GetLayer()not in(p.F_SilkS,p.B_SilkS)
           or drawings[key].IsLocked()or key in grouped
           or drawings[key].GetFont()is not None for key in selected):
        raise ValueError('explicit_unlocked_ungrouped_native_silk_board_text_required')
    started=time.monotonic()
    deadline=started+timeout_s
    raw_material=envelope.polygon_from_native(geometry.outline_material(board))
    material=prep(raw_material.buffer(-edge_mm-.003,join_style=2))
    x0,y0,x1,y1=raw_material.bounds
    quantum=max(1,round(grid_mm*1e6))
    xs=range(math.ceil(x0*1e6/quantum)*quantum,math.floor(x1*1e6/quantum)*quantum+1,quantum)
    ys=range(math.ceil(y0*1e6/quantum)*quantum,math.floor(y1*1e6/quantum)*quantum+1,quantum)
    if len(xs)*len(ys)>50000:
        raise ValueError('board_text_candidate_budget_exceeded')
    changes=[]
    unresolved=[]
    for key in selected:
        if time.monotonic()>=deadline:
            unresolved.append(dict(uuid=key,reason='deadline_not_visited'))
            continue
        text=drawings[key]
        face=text.GetLayer()
        cu=p.F_Cu if face==p.F_SilkS else p.B_Cu
        old=_state(text)
        ink=[]
        for item in [*board.GetDrawings(),*(q for fp in board.GetFootprints()
                for q in [*fp.GraphicalItems(),*fp.GetFields()])]:
            if (uid(item)!=key and item.GetLayer()==face
                    and(not hasattr(item,'IsVisible')or item.IsVisible())):
                ink.append(_polygon(item,face))
        bodies=[envelope.polygon_from_native(fp.GetCourtyard(fp.GetLayer()))
            for fp in board.GetFootprints()if fp.GetLayer()==cu
            and fp.GetCourtyard(fp.GetLayer()).OutlineCount()]
        fixed=prep(unary_union([*ink,*bodies,*_mask_openings(board,face)]).buffer(
            clearance_mm+.003,join_style=2))
        size=old['size_nm']
        factor=max(1.,height_mm*1e6/min(size))
        style=dict(old,at_nm=[0,0],size_nm=[round(q*factor)for q in size],
            stroke_nm=max(old['stroke_nm'],round(stroke_mm*1e6)))
        _stamp(text,style)
        glyph=_polygon(text,face)
        _stamp(text,old)
        candidates=sorted(((x,y)for x in xs for y in ys),
            key=lambda at:(math.dist(at,old['at_nm']),at))
        found=None
        for at in candidates:
            if time.monotonic()>=deadline:
                break
            proposal=affinity.translate(glyph,at[0]/1e6,at[1]/1e6)
            if not material.covers(proposal)or fixed.intersects(proposal):
                continue
            _stamp(text,dict(style,at_nm=list(at)))
            actual=_polygon(text,face)
            if material.covers(actual)and not fixed.intersects(actual):
                found=_state(text)
                break
        if found is None:
            _stamp(text,old)
            unresolved.append(dict(uuid=key,reason='no_clear_inside_material_seat'))
        elif found!=old:
            changes.append(dict(uuid=key,text=text.GetText(),layer=board.GetLayerName(face),
                before=old,after=found))
    return dict(changes=changes,unresolved=unresolved,complete=not unresolved,
        source_strings_sides_angles_parts_and_copper_unchanged=True,
        independent_native_and_factory_receiving_required=True,
        elapsed_s=time.monotonic()-started,release_authority=False)
