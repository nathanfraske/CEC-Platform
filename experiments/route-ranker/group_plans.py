"""Build tangent common corridors and coordinated via-bank alternatives."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
import math
import shutil

import numpy as np
import pcbnew as k
from shapely import distance
from shapely.geometry import LineString, Point

from cec_bga_breakout import rounded_path
from cec_bus_spine import biarc, unit
from cec_timed_copper import native
from native_geometry import xy
from windows import pieces_array


@dataclass
class Edit:
    retired: list
    paths: list
    moves: list


def key(item):
    return item.m_Uuid.AsString()


def vector(pos):
    return k.VECTOR2I(*np.rint(np.asarray(pos)*1e6).astype(int).tolist())


def line(a, b):
    if np.linalg.norm(np.asarray(a)-b) < .000002:
        return []
    return [("line", [a,b])]


def path_record(layout, track, pieces):
    return dict(net=track.GetNetname(), layer=layout.board.GetLayerName(track.GetLayer()),
                width=track.GetWidth(), pieces=pieces)


def replace_corner(layout, witnesses, radius):
    """Round independent free joins while preserving the two external anchors."""
    items={key(t):t for t in layout.board.GetTracks()}
    retired, paths = [], []
    for row in witnesses:
        if set(row["uuids"]) & set(retired):
            raise ValueError("Adjacent corners must be rounded as one connected chain")
        before, after = [items[x] for x in row["uuids"]]
        if any(type(t) is not k.PCB_TRACK for t in (before,after)) or before.GetWidth()!=after.GetWidth():
            raise ValueError("This repair needs two straight, equal-width tracks")
        corner = np.asarray(row["at_nm"])/1e6
        def other(item):
            return max((xy(item.GetStart()),xy(item.GetEnd())), key=lambda pt:math.dist(pt,corner))
        result = rounded_path([other(before),corner,other(after)],radius,.001)
        if result is None:
            raise ValueError("The adjacent segments cannot fit the requested corner")
        pieces = [("arc" if kind=="A" else "line", pts) for kind,*pts in result[0]]
        paths.append(path_record(layout,before,pieces))
        retired.extend(row["uuids"])
    return Edit(retired,paths,[])


def corridor(layout, group, center_shift, pitch_scale, station_a=.27, station_b=.69):
    """Reserve one lane-ordered trunk with tangent launches on a common foil."""
    axis = unit(group[0].points[1]-group[0].points[0])
    normal=np.array([-axis[1],axis[0]])
    oriented=[(t,*sorted(t.points,key=lambda p:p@axis)) for t in group]
    ordered=sorted(oriented,key=lambda row:(row[1]@normal+row[2]@normal)/2)
    original=np.array([(a@normal+b@normal)/2 for _,a,b in ordered])
    pitch=float(np.median(np.diff(original)))
    lower=max(float(a@axis) for _,a,_ in ordered)
    upper=min(float(b@axis) for _,_,b in ordered)
    if upper-lower<1.5 or pitch<.13:
        raise ValueError("No useful shared trunk")
    u=lower+station_a*(upper-lower)
    v=lower+station_b*(upper-lower)
    middle=float(np.mean(original))+center_shift
    rows=[]
    for i,(track,a,b) in enumerate(ordered):
        heading=unit(b-a)
        offset=middle+(i-(len(ordered)-1)/2)*pitch*pitch_scale
        p,q=u*axis+offset*normal,v*axis+offset*normal
        # Use the native heading at both fixed contact points.
        minimum=track.width*1.5
        pieces=[*biarc(a,heading,p,axis,minimum),*line(p,q),*biarc(q,axis,b,heading,minimum)]
        rows.append(dict(net=track.net, layer=layout.board.GetLayerName(layout.layers[track.layer]),
                         width=round(track.width*1e6), pieces=pieces))
    return Edit([t.uid for t in group],rows,[]), dict(pitch_mm=pitch*pitch_scale,trunk_length_mm=v-u,center_shift_mm=center_shift)


def via_inventory(layout, is_net, minimum_length=.48):
    nodes=defaultdict(list)
    for item in layout.board.GetTracks():
        if isinstance(item,k.PCB_VIA) or not is_net(item.GetNetname()):
            continue
        a,b=xy(item.GetStart()),xy(item.GetEnd())
        nodes[item.GetNetname(),a].append((item,b))
        nodes[item.GetNetname(),b].append((item,a))
    available=[]
    for via in layout.board.GetTracks():
        if not isinstance(via,k.PCB_VIA) or not is_net(via.GetNetname()):
            continue
        pos=xy(via.GetPosition())
        ends=nodes[via.GetNetname(),pos]
        if (len(ends)==2 and all(type(t) in (k.PCB_TRACK,k.PCB_ARC) for t,_ in ends)
                and ends[0][0].GetLayer()!=ends[1][0].GetLayer()
                and min(math.dist(pos,anchor) for _,anchor in ends)>minimum_length):
            available.append((via,np.asarray(pos),ends))
    return available


def via_row(layout, members, axis, pull, translation):
    """Reseat a bank on a common row and reconnect both ends of each barrel."""
    heading=np.eye(2)[axis] if isinstance(axis,int) else unit(np.asarray(axis))
    normal=np.array([-heading[1],heading[0]])
    center=float(np.median([p@normal for _,p,_ in members]))
    retired, paths, moves=[],[],[]
    for via,old,ends in members:
        new=old + normal*(pull*(center-old@normal)+translation)
        for item, anchor in ends:
            anchor=np.asarray(anchor)
            chord=unit(old-anchor)
            headings=[chord,chord]
            if isinstance(item,k.PCB_ARC):
                c=np.asarray(xy(item.GetCenter()))
                mid=np.asarray(xy(item.GetMid()))
                for i,p in enumerate((anchor,old)):
                    d=p-c
                    tangent=unit(np.array([-d[1],d[0]]))
                    towards=mid-p if i==0 else p-mid
                    headings[i]=tangent if tangent@towards>0 else -tangent
            taper=biarc(anchor,headings[0],new,headings[1],item.GetWidth()/1e6*1.5)
            retired.append(key(item))
            paths.append(path_record(layout,item,taper))
        moves.append(dict(uuid=key(via),net=via.GetNetname(),old_mm=old,new_mm=new,object=via))
    return Edit(retired,paths,moves)


def polygons(layout, plan):
    rows=[]
    layer_ids={layout.board.GetLayerName(foil):i for i,foil in enumerate(layout.layers)}
    for path in plan.paths:
        foil=layer_ids[path["layer"]]
        _, pts=pieces_array(path["pieces"],foil)
        rows.append((path["net"],foil,LineString(pts).buffer(path["width"]/2e6,quad_segs=12)))
    for move in plan.moves:
        via=move["object"]
        for i,ly in enumerate(layout.layers):
            if via.IsOnLayer(ly) and via.FlashLayer(ly):
                rows.append((move["net"],i,Point(move["new_mm"]).buffer(via.GetWidth(ly)/2e6,quad_segs=16)))
    return rows


def clearance(layout, plan, cap=.65):
    """Local solid-copper screen before native refill. Measure only moved objects."""
    gone=set(plan.retired)|{move["uuid"] for move in plan.moves}
    rows=polygons(layout,plan)
    gap=cap
    for net,foil,shape in rows:
        candidates=[layout.copper[foil][i] for i in layout.trees[foil].query(shape.buffer(cap))]
        surrounding=np.array([s for n,uid,s in candidates if n!=net and uid not in gone],dtype=object)
        gap=min(gap,float(distance(shape,surrounding).min(initial=cap)))
    for (a,la,x),(b,lb,y) in combinations(rows,2):
        if a!=b and la==lb:
            gap=min(gap,x.distance(y))
    return gap


def serializable(plan):
    return dict(retired=plan.retired,
                paths=[{**p,"pieces":[[kind,np.asarray(points).tolist()] for kind,points in p["pieces"]]} for p in plan.paths],
                moves=[{k:np.asarray(v).tolist() if k in ("old_mm","new_mm") else v
                        for k,v in row.items() if k!="object"} for row in plan.moves])


def write_plan(source, layout, plan, output):
    """Apply only these native UUID edits on a separate board copy."""
    if output.resolve()==source.resolve():
        raise ValueError("Choose a new output board")
    board=k.LoadBoard(str(source))
    native_items={key(it):it for it in board.GetTracks()}
    for uid in plan.retired:
        board.Remove(native_items[uid])
    for move in plan.moves:
        item=native_items[move["uuid"]]
        if not isinstance(item,k.PCB_VIA) or xy(item.GetPosition())!=tuple(move["old_mm"]):
            raise ValueError("Via differs from the planned source")
        item.SetPosition(vector(move["new_mm"]))
    for path in plan.paths:
        for kind,coords in path["pieces"]:
            points=np.rint(np.asarray(coords)*1e6).astype(int).tolist()
            record=dict(type=kind,layer=path["layer"],points=points,width=path["width"])
            board.Add(native(board,path["net"],record))
    output.parent.mkdir(parents=True,exist_ok=True)
    if not k.SaveBoard(str(output),board):
        raise OSError(f"Unable to save {output}")
    for suffix in (".kicad_pro",".kicad_dru"):
        project=source.with_suffix(suffix)
        if project.is_file():
            shutil.copyfile(project,output.with_suffix(suffix))
