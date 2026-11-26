"""Conservative same-net through-via placement and 0/45/90 reconnection on native KiCad copper.

Proposals only. This screen is not KiCad DRC: it uses the supplied probe clearance,
retargets incident segments, and will not infer permission to move locked/grouped
copper or detach an unmodelled branch. Full native DRC remains mandatory.
"""
from __future__ import annotations
from math import hypot,isfinite
import pcbnew as p


def lattice_paths(a,b):
    dx,dy=b[0]-a[0],b[1]-a[1]
    if not dx or not dy or abs(dx)==abs(dy):return [[a,b]]
    k=min(abs(dx),abs(dy));u=(k if dx>0 else -k,k if dy>0 else -k)
    return [[a,[a[0]+u[0],a[1]+u[1]],b],[a,[b[0]-u[0],b[1]-u[1]],b]]


class NativeSites:
    def __init__(self,board,via_uuid,mode,clearance_mm,window_nets=(),net_clearance_mm=None):
        if (mode not in ('move','add') or isinstance(clearance_mm,bool) or
            not isinstance(clearance_mm,(int,float)) or not isfinite(clearance_mm) or
            not 0<clearance_mm<=5):raise ValueError('invalid placement policy')
        if net_clearance_mm is None:net_clearance_mm={}
        if not isinstance(net_clearance_mm,dict):raise ValueError('net clearances must be a mapping')
        if any(not isinstance(k,str) or not k.strip() or isinstance(v,bool) or
               not isinstance(v,(int,float)) or not isfinite(v) or not 0<v<=5
               for k,v in net_clearance_mm.items()):raise ValueError('invalid net clearance policy')
        self.net_clearances={k:round(v*1e6) for k,v in net_clearance_mm.items()}
        self.b=board;self.mode=mode;self.c=round(clearance_mm*1e6);self.win=set(window_nets)
        self.layers=list(map(int,board.GetEnabledLayers().CuStack()));self.tracks=list(board.GetTracks())
        self.zones=list(board.Zones());self.items=self.tracks+list(board.GetPads())
        self.v=next((i for i in self.tracks if i.GetClass()=='PCB_VIA' and i.m_Uuid.AsString()==via_uuid),None)
        if self.v is None or self.v.GetViaType()!=p.VIATYPE_THROUGH or self.v.IsLocked() or self.v.GetParentGroup():raise ValueError('unlocked ungrouped through-via template required')
        self.net=self.v.GetNetname()
        if not self.net:raise ValueError('named native via required')
        self.c=max(self.c,self.net_clearances.get(self.net,0))
        self._maxc=max([self.c,*self.net_clearances.values()])
        self.uid=via_uuid;self.pos=self.v.GetPosition();self.start=[self.pos.x,self.pos.y]
        self.diam=max(self.v.GetWidth(l) for l in self.layers)
        self.outline=p.SHAPE_POLY_SET()
        if not board.GetBoardPolygonOutlines(self.outline,False) or not self.outline.OutlineCount():raise ValueError('closed physical board outline required')
        self.ruleareas=[z for z in self.zones if z.GetIsRuleArea()]
        self.zshapes=[(z,l,z.GetFilledPolysList(l)) for z in self.zones if not z.GetIsRuleArea()
                      for l in self.layers if z.IsOnLayer(l)]
        self.item_boxes=[]
        for item in self.items:
            bb=item.GetBoundingBox();bb.Inflate(self._maxc)
            bounds=(bb.GetLeft(),bb.GetTop(),bb.GetRight(),bb.GetBottom())
            if item.GetClass()=='PAD' and item.GetDrillSize().x:
                hole=item.GetEffectiveHoleShape().BBox();hole.Inflate(self._maxc)
                bounds=(min(bounds[0],hole.GetLeft()),min(bounds[1],hole.GetTop()),
                        max(bounds[2],hole.GetRight()),max(bounds[3],hole.GetBottom()))
            self.item_boxes.append((item,item.m_Uuid.AsString(),item.GetNetname(),item.GetClass(),
                                    bounds))
        if any(not z.IsFilled() for z in self.zones if not z.GetIsRuleArea()):raise ValueError('saved filled board required')
        self.contacts={}; self.incident=[]; self._old_zone_layers=set()
        if mode=='move':
            for i in self.items:
                if i.m_Uuid.AsString()==self.uid or i.GetNetname()!=self.net:continue
                for l in self.layers:
                    if not i.IsOnLayer(l) or not i.GetEffectiveShape(l).Collide(self.v.GetEffectiveShape(l),0):continue
                    if i.GetClass()!='PCB_TRACK' or self.pos not in (i.GetStart(),i.GetEnd()):
                        raise ValueError('move would detach pad, barrel, arc, or interior contact')
                    if i.IsLocked() or i.GetParentGroup():
                        raise ValueError('incident track must be unlocked and ungrouped')
                    self.contacts[l]=max(self.contacts.get(l,0),i.GetWidth())
                    remote=i.GetEnd() if i.GetStart()==self.pos else i.GetStart()
                    if remote==self.pos:raise ValueError('zero length incident track')
                    self.incident.append((i,l,[remote.x,remote.y]))
            self._old_zone_layers={l for z,l,s in self.zshapes if z.GetNetname()==self.net and s.Collide(self.v.GetEffectiveShape(l),0)}
            for track,l,remote in self.incident:
                self._check_incident_contacts(track,l,remote)

    def _check_incident_contacts(self,track,layer,remote):
        """Only authored endpoint junctions may survive segment replacement.

        Every old via endpoint branch is retargeted, but an interior tee/cross,
        collinear overlap, or incidental pad/barrel/arc contact cannot be
        silently removed. The other endpoint remains native and unchanged.
        """
        shape=track.GetEffectiveShape(layer);far=p.VECTOR2I(*remote)
        for other in self.items:
            if other in (track,self.v) or other.GetNetname()!=self.net or not other.IsOnLayer(layer):continue
            if not shape.Collide(other.GetEffectiveShape(layer),0):continue
            if other.GetClass()=='PCB_TRACK':
                a,b=other.GetStart(),other.GetEnd()
                shared=[q for q in (a,b) if q in (self.pos,far)]
                if len(shared)!=1:raise ValueError('incident track has interior or overlapping branch contact')
                junction=shared[0]
                own=far if junction==self.pos else self.pos
                away=b if a==junction else a
                u=(own.x-junction.x,own.y-junction.y);v=(away.x-junction.x,away.y-junction.y)
                if u[0]*v[1]==u[1]*v[0] and u[0]*v[0]+u[1]*v[1]>0:
                    raise ValueError('incident track has collinear overlapping branch contact')
            elif other.GetClass() in ('PAD','PCB_VIA'):
                if not other.GetEffectiveShape(layer).Collide(p.SHAPE_CIRCLE(far,1),0):
                    raise ValueError('incident track has interior pad or barrel contact')
            else:raise ValueError('incident track has unsupported arc or copper contact')

    def _blocked(self,shape,layers,skip_old,via):
        windows=set()
        for l in layers:
            for z in self.ruleareas:
                if z.IsOnLayer(l) and z.Outline().Collide(shape,self.c):return 'rule area',windows
            for z,ll,poly in self.zshapes:
                if l==ll and z.GetNetname()!=self.net and poly.Collide(shape,max(self.c,self.net_clearances.get(z.GetNetname(),0))):
                    if via and z.GetNetname() in self.win:windows.add((z.GetNetname(),int(l)))
                    else:return 'protected pour: '+z.GetNetname(),windows
        bb=shape.BBox();x0,y0,x1,y1=bb.GetLeft(),bb.GetTop(),bb.GetRight(),bb.GetBottom()
        for i,uid,net,kind,(u,v,w,h) in self.item_boxes:
            if w<x0 or h<y0 or u>x1 or v>y1:continue
            if skip_old and uid==self.uid:continue
            same=net==self.net
            if same and not (via and kind in ('PAD','PCB_VIA')):continue
            clearance=max(self.c,self.net_clearances.get(net,0))
            for l in layers:
                if i.IsOnLayer(l) and i.GetEffectiveShape(l).Collide(shape,clearance):
                    return 'existing pad/via' if same else 'routed copper: '+i.GetNetname(),windows
            if i.GetClass()=='PAD' and i.GetDrillSize().x and i.GetEffectiveHoleShape().Collide(shape,clearance):return 'pad drill',windows
        return None,windows

    def site(self,at_nm):
        if len(at_nm)!=2 or any(type(k)!=int or abs(k)>2_000_000_000 for k in at_nm):raise ValueError('bounded integer native nm required')
        at=list(at_nm);pt=p.VECTOR2I(*at);disk=p.SHAPE_CIRCLE(pt,self.diam//2)
        if at==self.start:return {'blocked':'original seat'}
        if not self.outline.Contains(pt) or self.outline.CollideEdge(pt,None,round(self.diam/2+self.c)):return {'blocked':'board edge'}
        reason,windows=self._blocked(disk,self.layers,self.mode=='move',True)
        if reason:return {'blocked':reason}
        same_layers={l for z,l,s in self.zshapes if z.GetNetname()==self.net and s.Contains(pt)}
        if self.mode=='add' and len(same_layers)<2:return {'blocked':'fewer than two native same-net fill contacts'}
        if self.mode=='move' and self._old_zone_layers-same_layers-self.contacts.keys():
            return {'blocked':'lost existing pour contact'}
        ops=[dict(kind='via',template_uuid=self.uid,at_nm=at) if self.mode=='add' else dict(kind='via_move',uuid=self.uid,at_nm=at)]
        length=0.;replacement_length=0.
        for track,l,remote in self.incident:
            width=track.GetWidth();paths=lattice_paths(remote,at)
            for path in paths:
                if any(a==b for a,b in zip(path,path[1:])):continue
                legs=[p.SHAPE_SEGMENT(p.VECTOR2I(*a),p.VECTOR2I(*b),width) for a,b in zip(path,path[1:])]
                # Replace the actual incident segment. Keeping its old endpoint
                # plus a bridge creates dangling stubs and can lose branch intent.
                if any(self._blocked(s,[l],True,False)[0] for s in legs):continue
                if any(not self.outline.Contains(p.VECTOR2I(*j)) for j in path):continue
                outside=False
                for a,b in zip(path,path[1:]):
                    sweep=p.SHAPE_POLY_SET()
                    p.SHAPE_SEGMENT(p.VECTOR2I(*a),p.VECTOR2I(*b),width+2*self.c).TransformToPolygon(sweep,1000,p.ERROR_OUTSIDE)
                    sweep.BooleanSubtract(self.outline)
                    if sweep.Area()>0:outside=True;break
                if outside:continue
                path_length=sum(hypot(b[0]-a[0],b[1]-a[1]) for a,b in zip(path,path[1:]))/1e6
                replacement_length+=path_length
                length+=path_length-hypot(remote[0]-self.start[0],remote[1]-self.start[1])/1e6
                ops.append(dict(kind='track_path',uuid=track.m_Uuid.AsString(),
                                layer=self.b.GetLayerName(l),width_nm=width,points_nm=path))
                break
            else:return {'blocked':'no screened 45-degree route back to existing branch'}
        return dict(at_nm=at,operations=ops,added_route_mm=length,replacement_route_mm=replacement_length,antipad_layer_count=len(windows),
                    allowed_window_intersections=sorted(windows),contact_layers=sorted(same_layers))
