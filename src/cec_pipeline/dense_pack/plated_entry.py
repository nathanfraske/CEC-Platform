"""Optional owned-PTH entry referral; never substitutes for DRC/current/fit gates.

API: observe_plated_entry(board, request, held=()). Request requires pads (2),
layer, width_mm, clearance_mm, hole_mm, edge_mm; optional polyline_mm.
Only uniquely identified circular PTH endpoint drills receive an entry aperture,
and only inside that endpoint's actual native land. Every other drill remains
an obstacle even on the same net. Endpoint voids are subtracted, not made copper.
"""
from pathlib import Path
import json,math
from shapely.geometry import Point,LineString
from shapely.ops import unary_union
from .channels import read_native,polyset,file_sha

TAG='optional_plated_entry_referral_v1'

def evaluate_geometry(outline,endpoints,obstacles,request,held=()):
    """Pure geometry kernel. Endpoint: id,uuid,net,land,hole,center,eligible.
    Obstacle: id,uuid,net,geo,kind(drill/copper/keepout). No default widths.
    """
    w,c,h,e=[float(request[k]) for k in ('width_mm','clearance_mm','hole_mm','edge_mm')]
    if any(not math.isfinite(x) or x<=0 for x in (w,c,h,e)):raise ValueError('positive finite process dimensions required')
    if len(endpoints)!=2 or len({x['uuid'] for x in endpoints})!=2:raise ValueError('two unique physical endpoints required')
    if len({x['net'] for x in endpoints})!=1 or not endpoints[0]['net']:raise ValueError('same named endpoint net required')
    out=dict(observer=TAG,status='no_referral_witness',release_admitted=False,qualified_for_routing=False,current_qualified=False,assembled_fit_qualified=False,primary_gates_unchanged=True,scope='Optional analytic copper-entry geometry only; real holes retained. DRC, native rules, plating/current/thermal/return/assembly gates remain mandatory.')
    if not all(x['eligible'] for x in endpoints):return {**out,'reason':'endpoint_not_unique_circular_plated_through_hole'}
    centers=[tuple(x['center']) for x in endpoints];pts=request.get('polyline_mm',centers)
    if len(pts)<2 or math.dist(pts[0],centers[0])>1e-6 or math.dist(pts[-1],centers[1])>1e-6:raise ValueError('entry path must terminate at exact owned drill centers')
    for a,b in zip(pts,pts[1:]):
        dx,dy=abs(b[0]-a[0]),abs(b[1]-a[1])
        if dx>1e-7 and dy>1e-7 and abs(dx-dy)>1e-6:raise ValueError('0/45/90 path segments required')
    line=LineString(pts)
    if not line.is_simple or line.length<=1e-7:raise ValueError('simple nonzero entry path required')
    sweep=line.buffer(w/2,quad_segs=48);net=endpoints[0]['net'];owned={x['uuid'] for x in endpoints};fail=[];entries=[]
    # Each aperture is checked against its OWN land, not their union.
    for x in endpoints:
        local=sweep.intersection(x['hole'].buffer(h));contained=x['land'].buffer(1e-8).covers(local);annulus=x['land'].difference(x['hole']);overlap=sweep.intersection(annulus).area
        hole_inside=x['land'].buffer(1e-8).covers(x['hole']);positive=overlap>1e-8 and annulus.area>1e-8
        entries.append(dict(id=x['id'],uuid=x['uuid'],own_hole_clearance_exception_inside_own_land=contained,physical_hole_inside_land=hole_inside,positive_annular_overlap_mm2=overlap,annulus_area_mm2=annulus.area))
        if not contained or not positive or not hole_inside:fail.append(x['id']+': invalid_local_plated_entry')
    nearest_drill=None
    for x in obstacles:
        if x['kind']=='drill':
            if x['uuid'] in owned:continue
            distance=sweep.distance(x['geo']);nearest_drill=distance if nearest_drill is None else min(nearest_drill,distance)
            if distance<h-1e-8:fail.append(x['id']+': foreign_drill')
        elif x['kind']!='copper' or x['net']!=net:
            if sweep.distance(x['geo'])<c-1e-8:fail.append(x['id']+': foreign_copper_or_keepout')
    for x in held:
        if x['net']!=net and sweep.distance(x['geo'])<c-1e-8:fail.append(x['id']+': reserved_corridor')
    edge_ok=outline.buffer(-e+1e-8).covers(sweep)
    if not edge_ok:fail.append('board_edge_or_cutout')
    holes=unary_union([x['geo'] for x in obstacles if x['kind']=='drill']+[x['hole'] for x in endpoints]);material=unary_union([sweep]+[x['land'] for x in endpoints]).difference(holes)
    connected=material.geom_type=='Polygon' and all(material.intersection(x['land'].difference(x['hole'])).area>1e-8 for x in endpoints)
    if not connected:fail.append('disconnected_actual_conductor_after_hole_subtraction')
    out.update(status='analytic_plated_entry_witness' if not fail else 'no_referral_witness',witness=not fail,net=net,width_mm=w,path_mm=[list(x) for x in pts],length_mm=line.length,entries=entries,foreign_checks_failed=fail,foreign_hole_clearance_mm=h,nearest_foreign_drill_distance_mm=nearest_drill,edge_ok=edge_ok,actual_conductor_connected=connected,material_area_mm2=material.area,reserved_corridors_checked=len(held))
    return out

def observe_plated_entry(board,request,held=()):
    """Read-only native wrapper. held accepts (layer, channels.Element) tuples.
    Returns a separate tagged report; does not mutate board/probe/baseline gates.
    """
    import pcbnew as k
    board=Path(board).resolve();b=k.LoadBoard(str(board));layout=read_native(board);layer=request['layer']
    if layer not in layout['layer_id']:raise ValueError('supported native outer layer required')
    lid=layout['layer_id'][layer];by={};drills=[]
    for fp in b.GetFootprints():
        for p in fp.Pads():
            key=fp.GetReference()+':'+p.GetNumber();uid=p.m_Uuid.AsString();dx,dy=p.GetDrillSize().x/1e6,p.GetDrillSize().y/1e6;q=p.GetPosition();center=(q.x/1e6,q.y/1e6)
            hole=Point(center).buffer(max(dx,dy)/2,quad_segs=64) if min(dx,dy)>0 else Point().buffer(0)
            if not hole.is_empty:drills.append(dict(id=key,uuid=uid,net=p.GetNetname(),geo=hole,kind='drill')) # circular bound conservatively covers slots
            if key in request['pads']:
                eligible=p.GetAttribute()==k.PAD_ATTRIB_PTH and dx>0 and abs(dx-dy)<1e-9 and p.IsOnLayer(k.F_Cu) and p.IsOnLayer(k.B_Cu) and p.IsOnLayer(lid)
                by.setdefault(key,[]).append(dict(id=key,uuid=uid,net=p.GetNetname(),center=center,hole=hole,land=polyset(p.GetEffectivePolygon(lid)) if p.IsOnLayer(lid) else Point().buffer(0),eligible=eligible))
    for t in b.GetTracks():
        if isinstance(t,k.PCB_VIA):
            q=t.GetPosition();drills.append(dict(id='via',uuid=t.m_Uuid.AsString(),net=t.GetNetname(),geo=Point(q.x/1e6,q.y/1e6).buffer(t.GetDrillValue()/2e6,quad_segs=64),kind='drill'))
    if any(len(by.get(key,[]))!=1 for key in request['pads']):raise ValueError('ambiguous/missing physical pad endpoint')
    obstacles=drills+[dict(id=x.name,uuid='',net=x.net,geo=x.geo,kind=x.kind) for x in layout['index'][layer].elements if x.kind!='drill']
    reserves=[dict(id=x.name,net=x.net,geo=x.geo) for ly,x in held if ly==layer]
    out=evaluate_geometry(layout['outline'],[by[key][0] for key in request['pads']],obstacles,request,reserves);out.update(board=str(board),pcb_sha256=file_sha(board),request=request)
    return out

def main():
    import argparse
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('board');ap.add_argument('request');ap.add_argument('--out');a=ap.parse_args();r=observe_plated_entry(a.board,json.loads(Path(a.request).read_text()));text=json.dumps(r,indent=2)+'\n'
    if a.out:Path(a.out).write_text(text)
    else:print(text,end='')
if __name__=='__main__':main()
