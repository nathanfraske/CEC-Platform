"""Materialize grouped high-speed repair options for a native comparison."""

import argparse
from itertools import combinations
from pathlib import Path
import re

import numpy as np

from group_plans import clearance, corridor, replace_corner, serializable, via_inventory, via_row, write_plan
from si_policy import geometry_screen
from suite import SCHEMA
from receipts import digest, read, write
from windows import BoardWindows


def case_row(name, nets, bounds, source, policy, options, out):
    rows=[dict(id="source",board=str(source),rank=False)]
    for key,layout,plan,details in options:
        base=Path(layout.board.GetFileName())
        target=out/name/key/"board.kicad_pcb"
        write_plan(base,layout,plan,target)
        signed=serializable(plan)|details|dict(source_board=str(base),source_sha256=digest(base))
        write(target.parent/"plan.json",signed)
        rows.append(dict(id=key,board=str(target),plan=str(target.parent/"plan.json")))
    return dict(id=name,nets=list(nets),window_mm=list(map(float,bounds)),drc_baseline="source",
                candidates=rows,si_policy=policy)


def i2s_case(suite_result, out):
    case=next(c for c in read(suite_result)["cases"] if c["id"].startswith("jangtrinh"))
    original=Path(next(r["board"] for r in case["candidates"] if r["id"]==case["drc_baseline"]))
    earlier=next(r for r in case["candidates"] if r["id"]==case["methods"]["general"]["first_pick"])
    source=BoardWindows(original)
    nets=case["nets"]
    # Include the B.Cu elbow visible just left of the old scored window.
    bounds=list(case["window_mm"])
    bounds[0]-=.95
    policy={"class":"fast_edge","by_net":{"I2S_LRCLK":{"max_turn_deg":35.,"min_radius_widths":1.75}}}
    outcome=geometry_screen(source.board,nets,policy,bounds)
    target=[item for item in outcome["turns"] if item["fails"] and item["kind"]=="free"]
    if len(target)!=3:
        raise ValueError("The wider screenshot fixture should include three sharp joins")
    replacements=[]
    for radius in (.24,.37,.50,.66,.88):
        patch=replace_corner(source,target,radius)
        gap=clearance(source,patch)
        replacements.append((f"radius-{round(radius*100):02d}",source,patch,dict(local_clearance_mm=gap,requested_radius_mm=radius)))
    result=case_row("i2s-screenshot",nets,bounds,original,policy,replacements,out)
    result["candidates"].insert(1,dict(id="previous-pick", board=earlier["board"]))
    return result


def whole_trunk(layout, out, seed):
    # Do not fit the seed choices to the learned scores. Prefer four adjacent
    # routed memory lines and useful trunk length, then examine copper room.
    random=np.random.default_rng(seed)
    groups=[tiles for _,tiles in layout.span_groups(550,random) if len(tiles)>=3 and
            all("DDR5" in t.net.upper() for t in tiles) and min(t.length for t in tiles)>=3.5]
    for group in sorted(groups,key=lambda g:(-len(g),-min(t.length for t in g))):
        trials=[]
        for shift, pitch, a, b in ((0.,1.,.26,.72),(-.20,1.,.24,.73),(.20,1.,.24,.73),
                                  (-.34,1.03,.28,.70),(.34,1.03,.28,.70),(0.,.88,.31,.72)):
            try:
                patch,note=corridor(layout,group,shift,pitch,a,b)
                gap=clearance(layout,patch)
                trials.append((patch,note|dict(local_clearance_mm=gap)))
            except ValueError:
                continue
        clean=[z for z in trials if z[1]["local_clearance_mm"]>=.117]
        if len(clean)<2:
            continue
        options=sorted(clean,key=lambda t:-t[1]["local_clearance_mm"])[:3]
        bad=sorted(trials,key=lambda t:t[1]["local_clearance_mm"])[0]
        if bad[1]["local_clearance_mm"]<.117:
            options.append(bad)
        pts=np.concatenate([t.points for t in group])
        # Include the old joins immediately outside the edited segment.
        bounds=[*(pts.min(axis=0)-.45),*(pts.max(axis=0)+.45)]
        data=[(f"spine-{i:02d}",layout,patch,notes) for i,(patch,notes) in enumerate(options)]
        return case_row("ddr5-shared-corridor",[t.net for t in group],bounds,Path(layout.board.GetFileName()),
                        {"class":"fast_edge"},data,out)
    raise ValueError(f"No DDR5 group with a native rerouting corridor among {len(groups)} candidates")


def banks(layout, out):
    def selected(s):
        return bool(re.search(r"DDR5.*(?:\.CA|\.DQ|DQS|CLK)",s,re.I))
    available=via_inventory(layout,selected,minimum_length=.31)
    footprint=layout.board.FindFootprintByReference("U4")
    origin=np.array([footprint.GetPosition().x,footprint.GetPosition().y])/1e6
    available=[q for q in available if np.linalg.norm(q[1]-origin)<18.]
    groups=[]
    for degrees in (0.,45.,90.,135.):
        axis=np.array([np.cos(np.deg2rad(degrees)),np.sin(np.deg2rad(degrees))])
        normal=np.array([-axis[1],axis[0]])
        for item,center,ends in available:
            subset=[v for v in available if abs((v[1]-center)@normal)<.21 and abs((v[1]-center)@axis)<5.0]
            subset=sorted(subset,key=lambda x:abs((center-x[1])@axis))[:7]
            for local in combinations(subset,3):
                if len({v[0].GetNetname() for v in local})!=3:
                    continue
                positions=np.array([pos for _,pos,_ in local])
                if np.diff(sorted(positions@axis)).min()<.51 or np.ptp(positions@axis)>8.:
                    continue
                scatter=float(np.ptp(positions@normal))
                if scatter<=.24:
                    groups.append((scatter,degrees,axis,normal,local))
    if not groups:
        raise ValueError(f"No 3-seat near-aligned group among {len(available)} vias")
    visited=set()
    found=[]
    for before,degrees,axis,normal,group in sorted(groups,key=lambda r:r[0]):
        identity=(degrees,*sorted(v.m_Uuid.AsString() for v,_,_ in group))
        if identity in visited:
            continue
        visited.add(identity)
        trials=[]
        for align,amount in ((1.,0.),(1.,-.03),(1.,.03),(.6,0.),(1.,-.06),(1.,.06)):
            try:
                patch=via_row(layout,group,axis,align,amount)
                if max(np.linalg.norm(m["new_mm"]-m["old_mm"]) for m in patch.moves)<.014:
                    continue
                gap=clearance(layout,patch)
                after=float(np.ptp([m["new_mm"]@normal for m in patch.moves]))
                trials.append((patch,dict(local_clearance_mm=gap,row_bearing_deg=degrees,row_spread_before_mm=before,row_spread_after_mm=after)))
            except ValueError:
                continue
        clean=[x for x in trials if x[1]["local_clearance_mm"]>=.10 and x[1]["row_spread_after_mm"]<.002]
        if not clean:
            continue
        options=sorted(clean,key=lambda x:-x[1]["local_clearance_mm"])[:3]
        if len(options)<3:
            other=sorted([x for x in trials if not any(x is y for y in options)],key=lambda p:-p[1]["local_clearance_mm"])
            options.extend(other[:3-len(options)])
        cloud=np.array([p for _,p,ends in group]+[a for _,_,ends in group for _,a in ends])
        bounds=[*(cloud.min(axis=0)-.21),*(cloud.max(axis=0)+.21)]
        data=[(f"via-row-{i:02d}",layout,patch,notes) for i,(patch,notes) in enumerate(options)]
        found.append((len(clean),before,group,bounds,data))
        if len(clean)>=2:
            break
    if found:
        _,_,group,bounds,data=max(found,key=lambda x:(x[0],x[1]))
        return case_row("ddr5-relocated-via-bank",[t.GetNetname() for t,_,_ in group],bounds,Path(layout.board.GetFileName()),
                        {"class":"fast_edge"},data,out)
    raise ValueError(f"No relocatable group of three DDR5 vias among {len(available)} via seats")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--history",required=True,type=Path)
    p.add_argument("--reference",required=True,type=Path)
    p.add_argument("--out",required=True,type=Path)
    p.add_argument("--without-banks", action="store_true")
    a=p.parse_args()
    a.out.mkdir(parents=True,exist_ok=True)
    items=[i2s_case(a.history,a.out)]
    src=BoardWindows(a.reference)
    recipes=[lambda:whole_trunk(src,a.out,82111)]
    if not a.without_banks:
        recipes.append(lambda:banks(src,a.out))
    for make in recipes:
        items.append(make())
        print(items[-1]["id"],len(items[-1]["nets"]),len(items[-1]["candidates"]),flush=True)
        write(a.out/"suite.json",dict(schema=SCHEMA,cases=items))


if __name__=="__main__":
    main()
