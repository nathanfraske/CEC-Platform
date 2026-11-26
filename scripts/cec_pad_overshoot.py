"""Explicit pad-overshoot cleanup guard, not a whole-region reconstruction ban.

Only advises on NON-entry-side free tails/caps; no board/reference catalog.
An unrelated reconstructive workflow may own broader geometry separately.
"""
import math
import pcbnew as p
from shapely.geometry import LineString,Point,Polygon
from shapely.ops import unary_union

def polygon(item,face,error=p.ERROR_OUTSIDE):
    out=p.SHAPE_POLY_SET();item.TransformShapeToPolygon(out,face,0,1,error,False);return out

def geometry(poly):
    def ring(q):return [(q.CPoint(j).x,q.CPoint(j).y) for j in range(q.PointCount())]
    out=unary_union([Polygon(ring(poly.COutline(i)),[ring(poly.CHole(i,j)) for j in range(poly.HoleCount(i))]) for i in range(poly.OutlineCount())])
    if not out.is_valid:raise ValueError('invalid_native_polygon')
    return out

def point(q):return int(q.x),int(q.y)
def identity(q):return (q.GetClass(),q.GetParentFootprint().m_Uuid.AsString(),q.m_Uuid.AsString()) if q.GetClass()=='PAD' else (q.GetClass(),q.m_Uuid.AsString())

def clone(track,ends):
    q=track.Duplicate();q.m_Uuid.Clone(track.m_Uuid);q.SetStart(p.VECTOR2I(*ends[0]));q.SetEnd(p.VECTOR2I(*ends[1]));return q

def cap_inside(track,at,pad):
    q=clone(track,[at,at]);spill=polygon(q,track.GetLayer());spill.BooleanSubtract(polygon(pad,track.GetLayer(),p.ERROR_INSIDE));return not spill.OutlineCount()

def propose(board,track,pad,index,tick=lambda:None):
    """Remove only material beyond the actual NON-entry exit plane.

    Safe but intentionally incomplete: diagonal/lateral edge ambiguity,
    functional corners/branches and intentional annuli earn no proposal.
    Native polygon authorization never comes from an axis-aligned bbox.
    """
    tick();face=track.GetLayer()
    if (track.GetClass()!='PCB_TRACK' or track.IsLocked() or track.GetParentGroup() is not None
            or track.HasSolderMask() or track.GetWidth()<=0 or not track.GetNetname()
            or track.GetNetname()!=pad.GetNetname() or not pad.IsOnLayer(face)):
        raise ValueError('native_track_net_layer_or_ownership_refusal')
    if pad.HasHole() or pad.GetAttribute()!=p.PAD_ATTRIB_SMD:raise ValueError('intentional_THT_or_nonSMD_material')
    if face not in (p.F_Cu,p.B_Cu) or 'SENSE' in track.GetNetname() and face!=p.F_Cu:raise ValueError('reserved_layer_or_Kelvin_face')
    land=geometry(polygon(pad,face,p.ERROR_INSIDE))
    if land.geom_type!='Polygon' or land.interiors or not land.equals(land.convex_hull):raise ValueError('one_native_convex_hole_free_pad_required')
    ends=[point(track.GetStart()),point(track.GetEnd())];terminal=ends[index];far=ends[1-index]
    if land.covers(Point(far)):raise ValueError('c_entry_side_or_functional_corner_far_endpoint_already_inside_pad')
    length=math.dist(far,terminal)
    if length<=10000:raise ValueError('insufficient_source_span')
    ux,uy=(terminal[0]-far[0])/length,(terminal[1]-far[1])/length
    project=lambda q:(q[0]-far[0])*ux+(q[1]-far[1])*uy
    xs=[project(q) for q in land.exterior.coords];raylength=max(xs+[length])+1000000
    ray=LineString([far,(far[0]+ux*raylength,far[1]+uy*raylength)])
    inside=ray.intersection(land)
    if inside.geom_type!='LineString' or inside.length<=0:raise ValueError('no_positive_native_centerline_pad_traversal')
    entry,exit=sorted(project(q) for q in (inside.coords[0],inside.coords[-1]))
    if not 0<entry<exit or length<=entry:raise ValueError('no_incoming_external_approach_then_pad_entry')
    category='a_true_through_pad_overshoot' if length>exit else 'b_inside_pad_endpoint_NONentry_cap_spill'
    if cap_inside(track,terminal,pad):raise ValueError('already_contained_no_excess_cap')
    # Search only backwards on the exact original centreline. Width and the
    # incoming endpoint never change; no neck/current qualification inferred.
    previous=0.;hit=None
    for i in range(1,math.ceil(min(length,8000000)/10000)+1):
        tick();distance=min(length-10000,i*10000)
        at=tuple(round(terminal[k]+(far[k]-terminal[k])*distance/length) for k in (0,1))
        if cap_inside(track,at,pad):hit=distance;break
        previous=distance
    if hit is None:raise ValueError('no_unchanged_width_native_pad_port')
    low,high=previous,hit
    while high-low>1:
        tick();mid=(low+high)/2;at=tuple(round(terminal[k]+(far[k]-terminal[k])*mid/length) for k in (0,1))
        if cap_inside(track,at,pad):high=mid
        else:low=mid
    distance=high+1000
    newat=tuple(round(terminal[k]+(far[k]-terminal[k])*distance/length) for k in (0,1))
    if not cap_inside(track,newat,pad):raise ValueError('native_port_not_contained')
    if distance<10000:raise ValueError('sub_10um_cosmetic_change_not_requested')
    replacement=list(ends);replacement[index]=newat;new=clone(track,replacement)
    v=(terminal[0]-far[0],terminal[1]-far[1]);w=(newat[0]-far[0],newat[1]-far[1])
    if v[0]*w[1]!=v[1]*w[0]:raise ValueError('integer_rounding_not_exact_collinear')
    oldpoly=polygon(track,face);newpoly=polygon(new,face)
    removed=oldpoly.CloneDropTriangulation();removed.BooleanSubtract(newpoly)
    outside=removed.CloneDropTriangulation();outside.BooleanSubtract(polygon(pad,face,p.ERROR_INSIDE))
    lost=geometry(outside)
    if lost.is_empty or lost.area<=0:raise ValueError('no_actual_outside_pad_excess_material')
    def halfspace(lo,hi):
        extent=length+max(abs(q) for q in xs)+2000000
        def world(s,t):return far[0]+ux*s-uy*t,far[1]+uy*s+ux*t
        return Polygon([world(lo,-extent),world(hi,-extent),world(hi,extent),world(lo,extent)])
    # Strictly no entry-side/lateral edit: all removed external material must
    # be beyond the far boundary encountered by the actual incoming ray.
    if not halfspace(exit,raylength+length+2000000).covers(lost):raise ValueError('c_entry_or_lateral_edge_material_would_be_cut')
    incoming_loss=geometry(removed).intersection(halfspace(-length-2000000,entry))
    if not incoming_loss.is_empty:raise ValueError('incoming_external_copper_not_exactly_preserved')
    contacts=[]
    for q in list(board.GetTracks())+[q for f in board.GetFootprints() for q in f.Pads()]:
        tick()
        if identity(q)==identity(track) or not q.IsOnLayer(face):continue
        shape=q.GetEffectiveShape(face);before=shape.Collide(track.GetEffectiveShape(face),0);after=shape.Collide(new.GetEffectiveShape(face),0)
        if before or after:
            if q.GetNetname()!=track.GetNetname():raise ValueError('foreign_native_contact')
            if before!=after:raise ValueError('actual_functional_contact_set_would_change')
            contacts.append(list(identity(q)))
        if identity(q)==identity(pad):continue
        overlap=outside.CloneDropTriangulation();overlap.BooleanIntersection(polygon(q,face))
        if overlap.OutlineCount():raise ValueError('functional_branch_corner_or_annulus_on_removed_NONentry_material')
    for z in board.Zones():
        tick()
        if z.GetIsRuleArea() or not z.IsOnLayer(face):continue
        if not z.IsFilled() or not z.HasFilledPolysForLayer(face):raise ValueError('saved_zone_fill_unknown')
        overlap=outside.CloneDropTriangulation();overlap.BooleanIntersection(z.GetFilledPolysList(face))
        if overlap.OutlineCount():raise ValueError('saved_zone_owns_removed_material')
    return dict(classification=category,uuid=track.m_Uuid.AsString(),pad_identity=list(identity(pad)),net=track.GetNetname(),layer=p.LayerName(face),width_nm=track.GetWidth(),endpoint_index=index,old_points_nm=ends,points_nm=replacement,native_entry_distance_nm=entry,native_NONentry_exit_distance_nm=exit,trimmed_nm=math.dist(terminal,newat),incoming_external_copper_exactly_preserved=True,removed_outside_pad_material_entirely_beyond_NONentry_exit_plane=True,no_external_branch_corner_via_annulus_or_zone_on_removed_material=True,actual_contacts_preserved=sorted(contacts),outside_excess_removed_area_mm2=lost.area/1e12)
