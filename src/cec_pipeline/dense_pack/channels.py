"""Bounded simultaneous, same-face copper corridors for critical pad pairs.

A reserved path is a hypothetical fully swept trace, not routed copper or SI
evidence. Foreign copper, board cutouts, physical drills and track keepouts
remain obstacles. Local via fanout and reference checks are separate observers.
"""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
import hashlib, itertools, math
from shapely.geometry import Polygon, MultiPolygon, LineString, Point, box
from shapely import affinity
from shapely.ops import unary_union
from shapely.strtree import STRtree

def file_sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def polyset(p):
    def ring(c):
        return [(c.CPoint(i).x/1e6,c.CPoint(i).y/1e6) for i in range(c.PointCount())]
    polys=[]
    for j in range(p.OutlineCount()):
        outer=ring(p.COutline(j))
        if len(outer)>=3:
            holes=[ring(p.CHole(j,i)) for i in range(p.HoleCount(j))]
            sh=Polygon(outer,[r for r in holes if len(r)>=3])
            if not sh.is_valid:sh=sh.buffer(0)
            if not sh.is_empty:polys.append(sh)
    return unary_union(polys)

@dataclass
class Element:
    name:str
    net:str
    geo:object
    kind:str='copper'

class Index:
    def __init__(self,els):
        self.elements=els;self.tree=STRtree([e.geo for e in els])
    def query(self,g):
        return [self.elements[int(i)] for i in self.tree.query(g)]

def read_native(path):
    import pcbnew as k
    b=k.LoadBoard(str(Path(path).resolve()));ps=k.SHAPE_POLY_SET()
    if not b.GetBoardPolygonOutlines(ps,False):raise ValueError('no closed board outline')
    outline=polyset(ps);layers=[k.F_Cu,k.B_Cu];copper={l:[] for l in layers};holes=[];pads={}
    def add(l,n,name,g,kind='copper'):
        if not g.is_empty:copper[l].append(Element(name,n,g,kind))
    def drill(p):
        sx,sy=p.GetDrillSize().x/1e6,p.GetDrillSize().y/1e6
        if min(sx,sy)<=0:return
        # Conservative circular bound also encloses rotated slots.
        center=p.GetPosition();holes.append(Element('drill','',Point(center.x/1e6,center.y/1e6).buffer(max(sx,sy)/2,quad_segs=32),'drill'))
    for fp in b.GetFootprints():
        for p in fp.Pads():
            key=fp.GetReference()+':'+p.GetNumber();net=p.GetNetname();drill(p)
            for l in layers:
                if not p.IsOnLayer(l):continue
                g=polyset(p.GetEffectivePolygon(l));add(l,net,key,g)
                if p.GetNumber():pads.setdefault(key,{}).setdefault(l,[]).append((net,g))
    for t in b.GetTracks():
        for l in layers:
            if t.IsOnLayer(l):add(l,t.GetNetname(),'existing track/via',polyset(t.GetEffectivePolygon(l)))
        if isinstance(t,k.PCB_VIA):
            q=t.GetPosition();holes.append(Element('via drill','',Point(q.x/1e6,q.y/1e6).buffer(t.GetDrillValue()/2e6,quad_segs=32),'drill'))
    for z in b.Zones():
        for l in layers:
            if not z.IsOnLayer(l):continue
            if z.GetIsRuleArea():
                if z.GetDoNotAllowTracks():add(l,'',z.GetZoneName(),polyset(z.Outline()),'keepout')
            elif z.IsFilled():add(l,z.GetNetname(),'filled zone',polyset(z.GetFilledPolysList(l)))
    return {'sha256':file_sha(path),'outline':outline,'pads':pads,'index':{b.GetLayerName(l):Index(copper[l]+holes) for l in layers},'layer_id':{b.GetLayerName(l):l for l in layers}}

def paths(p,q,step,band):
    """Direct 0/45/90 candidates plus parallel-track doglegs; no free-angle shortcuts."""
    def jog(a,b,order):
        dx=b[0]-a[0];dy=b[1]-a[1];h=min(abs(dx),abs(dy))
        v=(math.copysign(h,dx),math.copysign(h,dy))
        return [a,(a[0]+v[0],a[1]+v[1]) if order else (b[0]-v[0],b[1]-v[1]),b]
    def clean(v):
        out=[]
        for xy in v:
            s=tuple(round(n,6) for n in xy)
            if not out or s!=out[-1]:out.append(s)
        i=1
        while i<len(out)-1:
            a,b,c=out[i-1:i+2];u,v=b[0]-a[0],b[1]-a[1];w,z=c[0]-b[0],c[1]-b[1]
            if abs(u*z-v*w)<1e-7 and u*w+v*z>=0:out.pop(i)
            else:i+=1
        return tuple(out)
    variations=set(clean(jog(p,q,o)) for o in (True,False))
    variations.add(clean([p,(p[0],q[1]),q]));variations.add(clean([p,(q[0],p[1]),q]))
    for axis in (0,1):
        for i in range(-band,band+1):
            for base in (p,q):
                z=round(base[axis]/step)*step+i*step
                a=list(p);a[axis]=z
                for v in (True,False):
                    variants=[p]+jog(tuple(a),q,v)
                    variations.add(clean(variants))
                a=list(q);a[axis]=z
                for v in (True,False):variations.add(clean(jog(p,tuple(a),v)+[q]))
    return sorted([v for v in variations if len(v)>1],key=lambda v:(round(LineString(v).length+.06*(len(v)-2),5),v))

def anchors(shape,holes,width):
    """Sample supported pad copper, not just the drilled center or rectangle centroid."""
    r=shape.minimum_rotated_rectangle
    if r.geom_type!='Polygon':return []
    ring=list(r.exterior.coords);edges=sorted([(math.dist(a,b),a,b) for a,b in zip(ring,ring[1:])],reverse=True)
    c=shape.centroid;cx,cy=c.x,c.y;points=[(cx,cy),tuple(shape.representative_point().coords[0])]
    # Major/minor axes. Keep >= half the trace width of pad copper behind the tip.
    for size,a,b in (edges[0],edges[-1]):
        if size<1e-7:continue
        for side in (-1,1):
            off=max(0,(size-width)/2-.01)*side;points.append((cx+off*(b[0]-a[0])/size,cy+off*(b[1]-a[1])/size))
    return list(dict.fromkeys((round(x,6),round(y,6)) for x,y in points if shape.covers(Point(x,y)) and not any(g.covers(Point(x,y)) for g in holes)))

def corridor(layout,request,held):
    pins=request['pads'];run={'id':request['id'],'pins':pins,'class':request['class'],'release_admitted':False}
    if any(p not in layout['pads'] for p in pins):raise ValueError('missing pad: '+str(pins))
    a,b=[layout['pads'][p] for p in pins]
    nets={n for pp in (a,b) for ls in pp.values() for n,g in ls}
    if len(nets)!=1 or not next(iter(nets)):raise ValueError('endpoints must share a named native net: '+str(pins))
    net=next(iter(nets));run['net']=net
    best=None;conflicts={};same=False;tried=0
    w=request['width_mm'];clr=request['clearance_mm'];edge=request['edge_mm'];hole=request['hole_mm']
    if any(not math.isfinite(v) or v<=0 for v in (w,clr,edge,hole)):raise ValueError('physical dimensions must be finite and positive')
    for lname in request['layers']:
        if lname not in layout['layer_id']:raise ValueError('channel screen supports outer faces only')
        l=layout['layer_id'][lname]
        if l not in a or l not in b:continue
        same=True
        if len(a[l])!=1 or len(b[l])!=1:raise ValueError('ambiguous physical pad number; specify unique lands')
        aa,bb=a[l][0][1],b[l][0][1]
        p=tuple(aa.representative_point().coords[0]);q=tuple(bb.representative_point().coords[0]);length=math.dist(p,q)
        if length<1e-5:continue
        bound=box(min(p[0],q[0])-6,min(p[1],q[1])-6,max(p[0],q[0])+6,max(p[1],q[1])+6)
        obstacles=layout['index'][lname].query(bound)+[r for ly,r in held if ly==lname]
        # In-bound tracks never leave this window; no distant obstacles are missed.
        forbidden=[(o.name,o.geo,(hole if o.kind=='drill' else clr)+w/2) for o in obstacles if o.kind!='copper' or o.net!=net]
        free_outline=layout['outline'].buffer(-edge-w/2+1e-9)
        physical_holes=[o.geo for o in obstacles if o.kind=='drill']
        pairs=sorted(itertools.product(anchors(aa,physical_holes,w),anchors(bb,physical_holes,w)),key=lambda ab:math.dist(*ab))
        for start,end in pairs:
            if best is not None and math.dist(start,end)>=best[0]:continue
            s,t=Point(start),Point(end)
            bad=next((name for name,g,m in forbidden if min(g.distance(s),g.distance(t))<m-1e-9),None)
            if bad is not None:conflicts[bad]=conflicts.get(bad,0)+1;continue
            for pts in paths(start,end,.25,12):
                line=LineString(pts);tried+=1
                if best is not None and line.length>=best[0]:continue
                if not line.is_simple or not bound.covers(line.buffer(w/2+max(clr,hole))) or not free_outline.covers(line):continue
                bad=next((name for name,g,m in forbidden if line.distance(g)<m-1e-9),None)
                if bad is not None:conflicts[bad]=conflicts.get(bad,0)+1;continue
                best=(line.length,lname,pts)
                break
    run.update(paths_tested=tried,blockers=sorted(conflicts,key=conflicts.get,reverse=True)[:5],reference_evidence='not_verified_by_corridor')
    if best is not None:
        mm,ly,pts=best;run.update(status='planar_witness',layer=ly,length_mm=round(mm,4),bends=len(pts)-2,xy_mm=pts)
        held.append((ly,Element('reserved:'+run['id'],net,LineString(pts).buffer(w/2+.003,quad_segs=12))))
    else:run['status']='no_planar_witness_in_budget' if same else 'layer_transfer_required'
    return run
