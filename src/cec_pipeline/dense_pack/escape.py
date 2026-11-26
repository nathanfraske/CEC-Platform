"""Bounded local pad escape witnesses, NOT routing or electrical admission.

All distances are mm. Shapely is required; pcbnew is imported only by load_native.
Intent JSON fields match EscapeIntent. No reference/net name is special-cased.
"""
from dataclasses import dataclass, field, asdict
from typing import Optional
import math,time
from shapely.geometry import Point,LineString,Polygon,box
from shapely.ops import unary_union
from shapely.strtree import STRtree

def _grow(shape,r):
 """Circumscribed round approximation: never shrink requested positive radius."""
 return shape.buffer(r/math.cos(math.pi/128),quad_segs=32) if r>0 else shape

@dataclass
class Copper:
 id:str
 net:str
 layer:str
 shape:object

@dataclass
class Pad:
 id:str
 net:str
 lands:dict
 drill:object=None
 through:bool=False

@dataclass
class Reference:
 net:str
 layer:str
 shape:object
 connected:Optional[bool]=None

@dataclass
class BoardGeometry:
 pads:dict
 copper:list=field(default_factory=list)
 drills:list=field(default_factory=list)
 keepouts:dict=field(default_factory=dict)
 boundary:object=None
 references:list=field(default_factory=list)
 layers:tuple=('F.Cu','B.Cu')
 metadata:dict=field(default_factory=dict)

@dataclass
class EscapeIntent:
 width_mm:float=.15
 clearance_mm:float=.15
 drill_clearance_mm:float=0.
 min_copper_edge_clearance_mm:float=0.
 allowed_layers:tuple=('F.Cu','B.Cu')
 allow_vias:bool=True
 max_vias:int=1
 via_diameter_mm:float=.6
 via_drill_mm:float=.3
 minimum_annulus_mm:float=.15
 layer_pairs:tuple=(('F.Cu','B.Cu'),)
 require_reference:bool=False
 reference_net:Optional[str]=None
 reference_layers:tuple=()
 reference_margin_mm:float=0.

@dataclass
class SearchBudget:
 angles:int=16
 departure_lengths_mm:tuple=(.75,1.25,2.)
 max_candidates:int=256
 max_seconds:float=2.
 endpoint_clearance_mm:float=.10
 destination_stub_mm:float=.5
 max_witnesses:int=4

@dataclass
class EscapeResult:
 status:str
 witnesses:list
 reasons:list
 budget:dict
 limits:tuple=('Local finite escape witnesses only; not full routes or routability proof',
 'No impedance/current/thermal/return-current signoff; no autoroute or native writes',
 'blocked means finite configured domain exhausted, not mathematical impossibility',
 'INDIVIDUAL witnesses only: different-pad witnesses are not mutually simultaneous routing proof')
 def to_dict(self):return asdict(self)

def escape_intent_from_dict(fields):
 d=dict(fields)
 for k in ('allowed_layers','reference_layers'):
  if k in d:d[k]=tuple(d[k])
 if 'layer_pairs' in d:d['layer_pairs']=tuple(tuple(x) for x in d['layer_pairs'])
 return EscapeIntent(**d)

def pad_keys(g,reference,number):
 """All physical pads for a ref/number; duplicates are NOT silently conflated."""
 return [key for key,meta in g.metadata.get('pad_keys',{}).items() if meta['reference']==reference and meta['number']==str(number)]

def project_escape_intent(project,design_rule_class=None,net=None,overrides=None):
 """Resolve declared or project-assigned rule class; never invent net-specific policy.

 Overrides may make geometric minima stricter, never lower project minima/class
 width. Permissions/max-vias/return intent come from caller's role declaration.
 Returns (EscapeIntent, auditable rule receipt). Custom .kicad_dru expressions
 are not evaluated here and require native final DRC; receipt says so.
 """
 import json,hashlib,fnmatch
 from pathlib import Path
 data=json.loads(Path(project).read_text()) if not isinstance(project,dict) else project
 ns=data.get('net_settings',{});classes={c['name']:c for c in ns.get('classes',[])};rules=data.get('board',{}).get('design_settings',{}).get('rules',{})
 if design_rule_class is None:
  names=list(ns.get('netclass_assignments',{}).get(net,[]))
  names += [p['netclass'] for p in ns.get('netclass_patterns',[]) if net is not None and fnmatch.fnmatchcase(net,p['pattern'])]
  design_rule_class=min(names,key=lambda n:classes[n].get('priority',2147483647)) if names else 'Default'
 if design_rule_class not in classes:raise ValueError('unknown project rule class: '+str(design_rule_class))
 c=classes[design_rule_class];fields=dict(overrides or {})
 for field,value in dict(width_mm=max(c.get('track_width',0),rules.get('min_track_width',0)),clearance_mm=max(c.get('clearance',0),rules.get('min_clearance',0)),drill_clearance_mm=rules.get('min_hole_clearance',0),min_copper_edge_clearance_mm=rules.get('min_copper_edge_clearance',0),via_diameter_mm=max(c.get('via_diameter',0),rules.get('min_via_diameter',0)),via_drill_mm=max(c.get('via_drill',0),rules.get('min_through_hole_diameter',0)),minimum_annulus_mm=rules.get('min_via_annular_width',0)).items():fields[field]=max(float(fields.get(field,0)),float(value))
 return escape_intent_from_dict(fields),dict(design_rule_class=design_rule_class,net=net,project_sha256=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest(),class_rules=c,board_rules=rules,custom_rules='NOT evaluated; final native DRC required')

class EscapeIndex:
 """Reusable per-board/layer STRtree; query candidates only, exact shape checks next."""
 def __init__(self,g):
  self.g=g;self.rows={};self.trees={};self.query_count=0;self.tested_obstacles=0
  for layer in g.layers:
   rows=[(c.id,c.net,c.shape,'copper') for c in g.copper if c.layer==layer]
   rows += [(p.id,p.net,s,'pad') for p in g.pads.values() for l,s in p.lands.items() if l==layer]
   rows += [('keepout:'+str(i),None,s,'keepout') for i,s in enumerate(g.keepouts.get(layer,[]))]
   rows += [('drill:'+str(i),None,s,'drill') for i,s in enumerate(g.drills)]
   self.rows[layer]=rows;self.trees[layer]=STRtree([r[2] for r in rows]) if rows else None
 def clear(self,shape,layer,net,clearance,drill_clearance=0.,edge_clearance=0.):
  if self.g.boundary is not None and not self.g.boundary.covers(_grow(shape,edge_clearance)):return False,'board_edge'
  q=_grow(shape,max(clearance,drill_clearance));tree=self.trees.get(layer);self.query_count+=1
  if tree is None:return True,None
  for i in tree.query(q):
   name,n,ob,kind=self.rows[layer][int(i)];self.tested_obstacles+=1
   if kind in ('pad','copper') and n==net:continue
   test=_grow(shape,drill_clearance if kind=='drill' else clearance)
   if test.intersection(ob).area>1e-10:return False,name
  return True,None
 def clear_sweep(self,centerline,radius,layer,net,clearance,drill_clearance=0.,edge_clearance=0.):
  """Exact line/point-to-polygon distances avoid rounded-buffer false blocking
  at equality (e.g. .2 trace/.2 pad gap/.2 clearance). STRtree is broadphase only.
  """
  boundary=self.g.boundary
  if boundary is not None and (not boundary.covers(centerline) or centerline.distance(boundary.boundary)<radius+edge_clearance-1e-9):return False,'board_edge'
  q=box(*centerline.bounds).buffer(radius+max(clearance,drill_clearance));tree=self.trees.get(layer);self.query_count+=1
  if tree is None:return True,None
  for i in tree.query(q):
   name,n,ob,kind=self.rows[layer][int(i)];self.tested_obstacles+=1
   if kind in ('pad','copper') and n==net:continue
   gap=drill_clearance if kind=='drill' else clearance
   if centerline.distance(ob)<radius+gap-1e-9:return False,name
  return True,None

def _reference(g,intent,swept):
 if not intent.require_reference:return True,None
 if not intent.reference_net:return None,'reference_net_not_declared'
 refs=[r for r in g.references if r.net==intent.reference_net and (not intent.reference_layers or r.layer in intent.reference_layers)]
 if not refs:return None,'reference_geometry_unavailable'
 required=_grow(swept,intent.reference_margin_mm)
 known={r.layer for r in refs if r.connected is True}
 if any(unary_union([r.shape for r in refs if r.connected is True and r.layer==l]).covers(required) for l in known):return True,None
 if any(r.connected is None for r in refs):return None,'reference_connectivity_unknown'
 return False,'no_connected_reference_under_local_escape'

def native_reference_islands(net,layer,shape,contacts):
 """A touched copper island does not document connectivity of its neighbors.
 A region with no observed reference pad may connect by another layer: unknown.
 This is a geometric local reference observation, not a return-current solve.
 """
 pieces=shape.geoms if shape.geom_type=='MultiPolygon' else [shape]
 return [Reference(net,layer,island,True if any(island.intersection(p).area>1e-10 for p in contacts) else None) for island in pieces if island.geom_type=='Polygon' and not island.is_empty]

def check_joint_witnesses(a,b,intent_a=None,intent_b=None):
 """Mutual geometry of two ALREADY individually legal witnesses only.

 Does not make their remote endpoints connected, nor prove a return route.
 Existing scene/reference checks must have passed individually first.
 """
 ia=intent_a or EscapeIntent();ib=intent_b or EscapeIntent()
 def material(w):
  out=[]
  for s in w['segments']:out.append((s['layer'],_grow(LineString([s['start'],s['end']]),s['width_mm']/2),'trace'))
  for v in w['vias']:
   for l in v.get('occupied_layers',v['layers']):out.append((l,_grow(Point(v['center']),v['diameter_mm']/2),'via'))
  return out
 hits=[]
 for la,sa,ka in material(a):
  for lb,sb,kb in material(b):
   if la==lb and a['net']!=b['net'] and _grow(sa,max(ia.clearance_mm,ib.clearance_mm)).intersection(sb).area>1e-10:hits.append(dict(layer=la,a=ka,b=kb,reason='mutual_copper_clearance'))
 for w,other,ownintent in ((a,b,ia),(b,a,ib)):
  for v in w['vias']:
   hole=_grow(Point(v['center']),v['drill_mm']/2+max(ia.drill_clearance_mm,ib.drill_clearance_mm))
   for layer,shape,kind in material(other):
    if layer in v.get('occupied_layers',v['layers']) and hole.intersection(shape).area>1e-10:hits.append(dict(layer=layer,a='via_drill',b=kind,reason='mutual_drill_clearance'))
 return dict(mutually_clear=not hits,conflicts=hits,scope='Two submitted local witnesses only; requires individual board/ref proof; NOT a connected route or return-path proof')

def check_escape(g,pad_id,intent=None,budget=None,index=None):
 intent=intent or EscapeIntent();budget=budget or SearchBudget();index=index or EscapeIndex(g)
 started=time.monotonic();query_start=index.query_count;obstacle_start=index.tested_obstacles;count=0;witnesses=[];reasons=set();unknown=set();truncated=False
 if pad_id not in g.pads:raise KeyError(pad_id)
 if intent.width_mm<=0 or min(intent.clearance_mm,intent.drill_clearance_mm,intent.min_copper_edge_clearance_mm)<0:raise ValueError('invalid trace dimensions/clearances')
 if intent.max_vias<0 or intent.via_drill_mm<=0 or intent.via_diameter_mm<=0:raise ValueError('invalid via policy/dimensions')
 if budget.angles<1 or budget.max_candidates<1 or budget.max_seconds<=0:raise ValueError('invalid search budget')
 pad=g.pads[pad_id];width=intent.width_mm;radius=width/2
 rules=g.metadata.get('native_rules',{})
 drill_clearance=max(intent.drill_clearance_mm,rules.get('drill_clearance_mm',0.))
 edge_clearance=max(intent.min_copper_edge_clearance_mm,rules.get('min_copper_edge_clearance_mm',0.))
 if g.boundary is None:unknown.add('board_boundary_unavailable')
 # Start on actual eroded copper, NEVER the center of an unplated drill.
 for layer,land in pad.lands.items():
  if layer not in intent.allowed_layers:continue
  anchors=land.buffer(-radius/math.cos(math.pi/128),quad_segs=32)
  for drill in g.drills:anchors=anchors.difference(_grow(drill,radius+drill_clearance))
  if anchors.is_empty:
   # Width exactly equal to a rectangular land yields a zero-area line/point
   # medial set, which polygon erosion drops. Verify this explicit candidate
   # instead of falsely claiming no anchor. Do not shrink the trace width.
   seed=land.representative_point();cap=seed.buffer(radius,quad_segs=64)
   if land.buffer(1e-7).covers(cap) and not any(_grow(d,drill_clearance).intersection(cap).area>1e-10 for d in g.drills):seeds=[seed]
   else:reasons.add('no_width_legal_copper_anchor:'+layer);continue
  else:seeds=[anchors.representative_point()]
  if pad.drill is not None:
   # Annulus departure samples around all sides, not just a hole center.
   for a in range(budget.angles):
    t=2*math.pi*a/budget.angles;cx,cy=land.centroid.coords[0]
    span=max(land.bounds[2]-land.bounds[0],land.bounds[3]-land.bounds[1])
    ray=LineString([(cx,cy),(cx+span*math.cos(t),cy+span*math.sin(t))]).intersection(anchors)
    if not ray.is_empty:seeds.append(ray.representative_point())
  for seed in seeds:
   sx,sy=seed.coords[0]
   for ai in range(budget.angles):
    angle=2*math.pi*ai/budget.angles;unit=(math.cos(angle),math.sin(angle))
    for length in budget.departure_lengths_mm:
     if count>=budget.max_candidates or time.monotonic()-started>budget.max_seconds:truncated=True;break
     count+=1
     end=(sx+length*unit[0],sy+length*unit[1]);line=LineString([(sx,sy),end]);trace=_grow(line,radius)
     if _grow(land,budget.endpoint_clearance_mm).intersects(_grow(Point(end),radius)):
      reasons.add('endpoint_not_clear_of_source_land');continue
     ok,why=index.clear_sweep(line,radius,layer,pad.net,intent.clearance_mm,drill_clearance,edge_clearance)
     if not ok:reasons.add('departure:'+str(why));continue
     refok,why=_reference(g,intent,trace)
     if refok is None:unknown.add(why)
     if refok is False:reasons.add(why);continue
     witness=dict(pad=pad_id,net=pad.net,segments=[dict(layer=layer,start=[sx,sy],end=list(end),width_mm=width)],vias=[],reference_verified=refok if intent.require_reference else None,reference_required=intent.require_reference,local_only=True)
     if refok and g.boundary is not None:witnesses.append(witness)
     # Via is an ADDITIONAL demonstrated alternative, never inferred from an
     # existing SMT pad or a mere empty center point. Full land and hole checked.
     if intent.allow_vias and intent.max_vias>=1:
      if intent.via_diameter_mm/2-intent.via_drill_mm/2<intent.minimum_annulus_mm-1e-9:
       reasons.add('via_annulus_below_minimum');continue
      for pair in intent.layer_pairs:
       if layer not in pair or len(pair)!=2 or pair[0]==pair[1]:continue
       other=pair[1] if pair[0]==layer else pair[0]
       if other not in intent.allowed_layers or other not in g.layers:continue
       via=_grow(Point(end),intent.via_diameter_mm/2)
       span=g.layers[min(g.layers.index(l) for l in pair):max(g.layers.index(l) for l in pair)+1]
       if not all(index.clear_sweep(Point(end),intent.via_diameter_mm/2,l,pad.net,intent.clearance_mm,drill_clearance,edge_clearance)[0] for l in span):reasons.add('via_land_or_drill_clipping');continue
       dest=(end[0]+budget.destination_stub_mm*unit[0],end[1]+budget.destination_stub_mm*unit[1]);stub=_grow(LineString([end,dest]),radius)
       if not index.clear_sweep(LineString([end,dest]),radius,other,pad.net,intent.clearance_mm,drill_clearance,edge_clearance)[0]:reasons.add('destination_stub_blocked');continue
       rr,why=_reference(g,intent,trace.union(stub).union(via))
       if rr is None:unknown.add(why)
       if rr is False:reasons.add(why);continue
       if rr and g.boundary is not None:
        witnesses.append(dict(pad=pad_id,net=pad.net,segments=witness['segments']+[dict(layer=other,start=list(end),end=list(dest),width_mm=width)],vias=[dict(center=list(end),diameter_mm=intent.via_diameter_mm,drill_mm=intent.via_drill_mm,layers=list(pair),occupied_layers=list(span))],reference_verified=True if intent.require_reference else None,reference_required=intent.require_reference,local_only=True))
     if len(witnesses)>=budget.max_witnesses:break
    if truncated or len(witnesses)>=budget.max_witnesses:break
   if truncated or len(witnesses)>=budget.max_witnesses:break
  if truncated or len(witnesses)>=budget.max_witnesses:break
 if g.metadata.get('unmodeled_geometry'):unknown.add('native_geometry_incomplete')
 for w in witnesses:w['effective_clearances_mm']=dict(copper=intent.clearance_mm,drill=drill_clearance,edge=edge_clearance)
 status=('unknown' if g.metadata.get('unmodeled_geometry') else 'legal') if witnesses else ('unknown' if unknown or truncated else 'blocked')
 return EscapeResult(status,witnesses[:budget.max_witnesses],sorted(reasons|unknown),dict(candidates=count,max_candidates=budget.max_candidates,elapsed_seconds=round(time.monotonic()-started,6),max_seconds=budget.max_seconds,time_budget_semantics='soft wall limit checked before each candidate; not hard realtime',truncated=truncated,spatial_queries=index.query_count-query_start,obstacles_tested=index.tested_obstacles-obstacle_start,angles=budget.angles,lengths_mm=list(budget.departure_lengths_mm)))

def _native_polygons(ps):
 def ring(chain):return [(chain.CPoint(i).x/1e6,chain.CPoint(i).y/1e6) for i in range(chain.PointCount())]
 result=[]
 for i in range(ps.OutlineCount()):
  outer=ring(ps.COutline(i));holes=[ring(ps.CHole(i,j)) for j in range(ps.HoleCount(i))]
  if len(outer)>=3:
   p=Polygon(outer,holes)
   if not p.is_valid:p=p.buffer(0)
   if not p.is_empty:result.append(p)
 return unary_union(result)

def load_native(path,pcbnew_module=None):
 """Read-only KiCad adapter. Export failures taint status UNKNOWN, never omitted.

 Pad lands use effective native polygons; real drills/slots separate. Track
 widths, arcs, existing via lands/pairs and filled zones are actual geometry.
 Zone connectivity is proved only by same-net land contact on that layer.
 """
 import hashlib
 from pathlib import Path
 k=pcbnew_module
 if k is None:import pcbnew as k
 board=k.LoadBoard(str(path));unsupported=[]
 enabled=board.GetEnabledLayers()
 layers=[l for l in range(64) if enabled.Contains(l) and k.IsCopperLayer(l)]
 # Native IDs need not be physical stack order (KiCad10 B.Cu may be ID2).
 layers=sorted(layers,key=lambda l:(0 if board.GetLayerName(l)=='F.Cu' else 2 if board.GetLayerName(l)=='B.Cu' else 1,l))
 names={l:board.GetLayerName(l) for l in layers};pads={};drills=[];copper=[];keepouts={};refs=[];keys={}
 for f in board.GetFootprints():
  for ordinal,p in enumerate(f.Pads()):
   identity=f.GetReference()+':'+p.GetNumber()+':'+str(ordinal);lands={}
   for l in layers:
    if p.GetLayerSet().Contains(l):
     try:lands[names[l]]=_native_polygons(p.GetEffectivePolygon(l))
     except Exception as exc:unsupported.append(dict(kind='pad',id=identity,error=str(exc)))
   drill=None;ds=p.GetDrillSize();dx,dy=ds.x/1e6,ds.y/1e6
   if min(dx,dy)>0:
    pos=p.GetPosition();cx,cy=pos.x/1e6,pos.y/1e6;theta=math.radians(-p.GetOrientationDegrees());axis=(math.cos(theta),math.sin(theta)) if dx>=dy else (-math.sin(theta),math.cos(theta));s=abs(dx-dy)/2
    drill=_grow(LineString([(cx-s*axis[0],cy-s*axis[1]),(cx+s*axis[0],cy+s*axis[1])]),min(dx,dy)/2) if s>1e-9 else _grow(Point(cx,cy),dx/2)
    drills.append(drill)
   if p.GetAttribute()==k.PAD_ATTRIB_NPTH:lands={}
   if lands:
    pads[identity]=Pad(identity,p.GetNetname(),lands,drill,drill is not None)
    keys[identity]=dict(reference=f.GetReference(),number=p.GetNumber(),ordinal=ordinal,net_class=p.GetNetClassName())
 for t in board.GetTracks():
  try:
   net=t.GetNetname();identity=str(t.m_Uuid.AsString())
   if isinstance(t,k.PCB_VIA):
    pos=t.GetPosition();ctr=Point(pos.x/1e6,pos.y/1e6);drills.append(_grow(ctr,t.GetDrillValue()/2e6))
    for l in layers:
     if t.IsOnLayer(l):copper.append(Copper(identity,net,names[l],_grow(ctr,t.GetWidth()/2e6)))
   else:
    if isinstance(t,k.PCB_ARC):
     # Do not replace an arc by a chord; use native polygon conversion.
     ps=t.GetEffectiveShape().TransformToPolygon(0,1000,k.ERROR_INSIDE)
     shape=_native_polygons(ps)
    else:
     a,b=t.GetStart(),t.GetEnd();shape=_grow(LineString([(a.x/1e6,a.y/1e6),(b.x/1e6,b.y/1e6)]),t.GetWidth()/2e6)
    copper.append(Copper(identity,net,names[t.GetLayer()],shape))
  except Exception as exc:unsupported.append(dict(kind='track_or_via',error=str(exc)))
 for z in board.Zones():
  for l in layers:
   if not z.GetLayerSet().Contains(l):continue
   try:
    if z.GetIsRuleArea():
     if z.GetDoNotAllowTracks() or z.GetDoNotAllowVias():keepouts.setdefault(names[l],[]).append(_native_polygons(z.Outline()))
    else:
     shape=_native_polygons(z.GetFilledPolysList(l))
     if shape.is_empty:
      unsupported.append(dict(kind='unfilled_zone',net=z.GetNetname(),layer=names[l]));continue
     copper.append(Copper('zone',z.GetNetname(),names[l],shape))
     refs.extend(native_reference_islands(z.GetNetname(),names[l],shape,[p.lands[names[l]] for p in pads.values() if p.net==z.GetNetname() and names[l] in p.lands]))
   except Exception as exc:unsupported.append(dict(kind='zone',error=str(exc)))
 boundary=None
 try:
  ps=k.SHAPE_POLY_SET();board.GetBoardPolygonOutlines(ps,False);boundary=_native_polygons(ps)
  if boundary.is_empty:boundary=None
 except Exception as exc:unsupported.append(dict(kind='boundary',error=str(exc)))
 settings=board.GetDesignSettings();rules={}
 for attr,key in [('m_CopperEdgeClearance','min_copper_edge_clearance_mm'),('m_HoleClearance','drill_clearance_mm')]:
  try:rules[key]=float(getattr(settings,attr))/1e6
  except Exception:pass
 return BoardGeometry(pads,copper,drills,keepouts,boundary,refs,tuple(names[l] for l in layers),dict(path=str(path),sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest(),pad_keys=keys,native_rules=rules,unmodeled_geometry=unsupported,adapter='native effective pads/actual widths/drills; conservative track+via keepouts; filled-zone reference connectivity local only'))
