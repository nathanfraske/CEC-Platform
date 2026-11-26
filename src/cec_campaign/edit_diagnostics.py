"""Advisory exact native screens for unfinished frames, never edit admission."""
import time

from .native import _native
from .identity import require


def screen(source,board,*,deadline,limit=64):
    import cec_native_construction_frame as frame
    import cec_copper_echo as syntax
    import cec_fr as fr
    import cec_escape_pose_frontier as frontier
    pcbnew,quiet=_native();started=time.monotonic()
    _,old=frame.nodes(source,deadline);_,new=frame.nodes(board,deadline)
    changed={u for u in old.keys()|new.keys()if u not in old or u not in new
             or syntax._freeze(old[u])!=syntax._freeze(new[u])}
    uid=lambda obj:str(obj.m_Uuid.AsString())
    moved_refs=[fp.GetReference()for fp in board.GetFootprints()if uid(fp)in changed]
    shapes=[];queries=[];failures=[]
    local=fr._foreign_clearance_resolver(board);settings=board.GetDesignSettings()
    minimum=int(settings.m_MinClearance);faces=list(board.GetEnabledLayers().CuStack())
    def add(obj,layer,shape,kind,selected,*,hole=False,ref=None,pin=None):
        box=shape.BBox()
        row=dict(owner=uid(obj),kind=kind,ref=ref,pin=pin,layer=board.GetLayerName(layer),
                 net=''if hole else str(obj.GetNetname()),hole=hole)
        gap=int(settings.m_HoleClearance)if hole else max(minimum,int(local(obj,layer)))
        entry=(row,shape,(box.GetLeft(),box.GetTop(),box.GetRight(),box.GetBottom()),gap)
        shapes.append(entry)
        if selected:queries.append(entry)
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            require(time.monotonic()<deadline,'private_native_diagnostics_deadline')
            selected=uid(fp)in changed
            for face in faces:
                if pad.IsOnLayer(face)and pad.GetAttribute()!=pcbnew.PAD_ATTRIB_NPTH:
                    add(pad,face,pad.GetEffectiveShape(face),'pad',selected,ref=fp.GetReference(),pin=pad.GetNumber())
                if pad.HasHole():
                    add(pad,face,pad.GetEffectiveHoleShape(),'hole',selected,hole=True,ref=fp.GetReference(),pin=pad.GetNumber())
    for track in board.GetTracks():
        for face in faces:
            if not track.IsOnLayer(face):continue
            add(track,face,track.GetEffectiveShape(face),'via'if track.GetClass()=='PCB_VIA'else'track',uid(track)in changed)
    for zone in board.Zones():
        if zone.GetIsRuleArea():continue
        for face in faces:
            if zone.HasFilledPolysForLayer(face):
                add(zone,face,zone.GetFilledPolysList(face),'stale_zone_fill',uid(zone)in changed)
    groups={};seen=set();count=0
    for first,shape,bounds,gap in queries:
        require(time.monotonic()<deadline,'private_native_diagnostics_deadline')
        for last,other,box,other_gap in shapes:
            if first['layer']!=last['layer']or first['owner']==last['owner']:continue
            same_net=first['net']and first['net']==last['net']
            process=same_net and {first['kind'],last['kind']}=={'pad','via'}
            if same_net and not process:continue
            distance=0 if process else max(gap,other_gap)
            if any((bounds[0]>box[2]+distance,bounds[2]<box[0]-distance,
                    bounds[1]>box[3]+distance,bounds[3]<box[1]-distance)):continue
            key=(first['layer'],*sorted((first['owner']+first['kind'],last['owner']+last['kind'])))
            if key in seen:continue
            seen.add(key)
            try:hit=shape.Collide(other,distance)
            except (TypeError,RuntimeError)as exc:
                failures.append(str(exc));continue
            if not hit:continue
            kind='same_net_pad_via_process_review'if process else'foreign_copper_or_hole_clearance'
            groups[kind]=groups.get(kind,0)+1;count+=1
            if count<=limit:
                groups.setdefault('findings',[]).append(dict(kind=kind,first=first,second=last,screen_clearance_nm=distance))
    courtyards=frontier.courtyard_screen(board,moved_refs)if moved_refs else None
    return dict(complete=not failures,advisory_only=True,changed_native_items=len(changed),
        all_changed_footprint_pads_included=True,query_shapes=len(queries),native_shapes=len(shapes),
        finding_count=count,groups=groups,truncated=count>limit,observer_errors=failures[:8],
        native_courtyards=courtyards,stale_fills_are_unqualified=True,
        connectivity_checked=False,final_drc_required=True,elapsed_s=round(time.monotonic()-started,6),
        release_authority=False)
