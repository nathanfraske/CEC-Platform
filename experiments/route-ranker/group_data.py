"""Continue training on jointly planned corridors and movable via rows from real boards."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import time

import numpy as np

from geometry import FEATURES
from receipts import digest, read, write
from corpus import seed_for


def describe(layout, plan, floor, row_pitch=None):
    from geometry import perceptual_features
    from group_plans import clearance
    from native_geometry import joins
    from windows import pieces_array

    foils={layout.board.GetLayerName(i):j for j,i in enumerate(layout.layers)}
    groups=defaultdict(list)
    for p in plan.paths:
        rows,points=pieces_array(p["pieces"],foils[p["layer"]])
        groups[p["net"]].append(rows)
    copper=[np.concatenate(items) for items in groups.values()]
    bends=joins(copper)
    gap=clearance(layout,plan)
    new=[m["new_mm"] for m in plan.moves]
    shape=perceptual_features(copper,new,bends,[gap-.10])
    worst=max(bends,default=0.)
    row_error=row_pitch or 0.
    quality=float(1.8*row_error + .50*shape[10] + .40*shape[2] + .20*shape[1] + .40*(worst/90.)**2)
    passes=gap>=floor-.004 and worst<=45.75
    score=(3 if passes else -3)-min(3.,quality)-2.*max(0.,floor-gap)
    return dict(x=shape.tolist(),grade=score,quality=quality,allowed=passes,max_turn_deg=worst,copper_gap_mm=gap)


def joint_cases(layout, groups, floor, limit):
    from group_plans import Edit, corridor
    from windows import placement

    result=[]
    choices=((0.,1.),(-.1,1.),(.1,1.),(-.21,1.06),(.21,1.06),(-.3,.96),(.3,.96),
             (0.,.94),(.2,1.1),(-.2,1.1),(.1,.88),(-.1,.88))
    for group in groups:
        trials=[]
        try:
            for i,(offset,scale) in enumerate(choices):
                if i in (3,7,10):
                    axis=group[0].points[1]-group[0].points[0]
                    paths=[dict(net=t.net,layer=layout.board.GetLayerName(layout.layers[t.layer]),
                                width=round(t.width*1e6),pieces=placement(t,offset,"square",axis)) for t in group]
                    plan=Edit([t.uid for t in group],paths,[])
                else:
                    plan,_=corridor(layout,group,offset,scale)
                trials.append(describe(layout,plan,floor))
        except ValueError:
            continue
        result.append(dict(nets=[t.net for t in group],domain="shared-corridor",kind="bus",options=trials))
        if len(result)==limit:
            break
    return result


def row_cases(layout, floor, limit):
    from group_plans import via_inventory, via_row
    from windows import power_net

    rows=via_inventory(layout,lambda n:bool(n) and not power_net(n))
    if len(rows)<3:
        return []
    loc=np.array([p for _,p,_ in rows])
    output=[]
    seen=set()
    settings=((1.,0.),(1.,.04),(1.,-.04),(1.,.08),(1.,-.08),(1.,.13),(1.,-.13),
              (.65,0.),(.45,.03),(.50,-.03),(.20,.02),(0.,0.))
    for degrees in (0.,45.,90.,135.):
        axis=np.array([np.cos(np.deg2rad(degrees)),np.sin(np.deg2rad(degrees))])
        normal=np.array([-axis[1],axis[0]])
        for i,p in enumerate(loc):
            across=np.abs((loc-p)@normal)
            along=np.abs((loc-p)@axis)
            near=np.flatnonzero((across<.25)&(along<4.2))
            near=near[np.argsort(along[near],kind="stable")[:3]]
            identity=(degrees,*sorted(near))
            group=[rows[j] for j in near]
            if (len({via.GetNetname() for via,_,_ in group})<3 or identity in seen
                    or np.ptp(loc[near]@normal)<.025 or np.diff(np.sort(loc[near]@axis)).min()<.46):
                continue
            seen.add(identity)
            options=[]
            try:
                for factor,shift in settings:
                    plan=via_row(layout,group,axis,factor,shift)
                    scatter=float(np.ptp([m["new_mm"]@normal for m in plan.moves]))
                    options.append(describe(layout,plan,floor,scatter))
            except ValueError:
                continue
            output.append(dict(nets=[via.GetNetname() for via,_,_ in group],domain="via-row",kind="fanout",options=options))
            if len(output)==limit:
                return output
    return output


def worker(task):
    from windows import BoardWindows

    board,out,implementation=task
    filename=out/(board["id"]+".json")
    path=Path(board["board"])
    sha=digest(path)
    if sha!=board["source_hashes"][".kicad_pcb"]:
        raise ValueError(f"Changed source {path}")
    rules_hashes={p.suffix:digest(p) for p in (path.with_suffix(".kicad_pro"),path.with_suffix(".kicad_dru")) if p.is_file()}
    identity=[sha,rules_hashes,implementation,board["split"],board["split_family"]]
    if filename.is_file():
        prior=read(filename)
        if prior.get("identity")==identity:
            return prior
    layout=BoardWindows(path)
    random=np.random.default_rng(seed_for(board["id"]+"-joint-v1"))
    project=path.with_suffix(".kicad_pro")
    classes=read(project).get("net_settings",{}).get("classes",[]) if project.exists() else []
    floor=max(layout.board.GetDesignSettings().m_MinClearance/1e6,
              next((r.get("clearance",0) for r in classes if r.get("name")=="Default"),0), .06)
    groups=[g for _,g in layout.span_groups(65,random) if len(g)>=2 and min(t.length for t in g)>2.5]
    groups=sorted(groups,key=lambda g:(-len(g),-min(t.length for t in g)))
    packages=board.get("mode")=="bga"
    cases=joint_cases(layout,groups,floor,8 if packages else 3)+row_cases(layout,floor,12 if packages else 4)
    for case in cases:
        order=random.permutation(12)
        case["options"]=[case["options"][i] for i in order]
    info=dict(id=board["id"],family=board["split_family"],split=board["split"],cases=cases,
              board_sha256=sha,identity=identity)
    write(filename, info)
    return info


def pack(prior, fresh):
    arrays=dict(prior)
    totals={}
    for split in ("train","validation","test"):
        cases=[(row,c,i) for row in fresh if row["split"]==split for i,c in enumerate(row["cases"])]
        totals[split]=dict(Counter(c["domain"] for _,c,_ in cases))
        if not cases:
            continue
        new={
            "x":np.array([[p["x"] for p in c["options"]] for _,c,_ in cases],np.float32),
            "grade":np.array([[p["grade"] for p in c["options"]] for _,c,_ in cases],np.float32),
            "quality":np.array([[p["quality"] for p in c["options"]] for _,c,_ in cases],np.float32),
            "allowed":np.array([[p["allowed"] for p in c["options"]] for _,c,_ in cases]),
            "kind":np.array([c["kind"] for _,c,_ in cases]),
            "domain":np.array([c["domain"] for _,c,_ in cases]),
            "case":np.array([r["id"]+f"~joint-{i:02}" for r,c,i in cases]),
            "family":np.array([r["family"] for r,_,_ in cases]),
        }
        for key,value in new.items():
            full=split+"_"+key
            arrays[full]=np.concatenate((arrays[full],value),axis=0)
    assert not any(set(arrays[a+"_family"]) & set(arrays[b+"_family"])
                   for a,b in (("train","test"),("train","validation"),("test","validation")))
    return arrays,totals


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline",type=Path,required=True)
    p.add_argument("--manifest",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--workers",type=int,default=8)
    a=p.parse_args()
    a.out.mkdir(parents=True,exist_ok=True)
    rows=a.out/"board-plans"
    rows.mkdir(exist_ok=True)
    manifest=read(a.manifest)
    if manifest["corpus_sha256"]!=digest(a.baseline):
        raise ValueError("Baseline manifest does not match its dataset")
    local=Path(__file__).resolve().parent
    source={p:digest(local/p) for p in ("group_data.py","group_plans.py","native_geometry.py","windows.py","geometry.py")}
    tasks=[(b,rows,source) for b in manifest["boards"] if b.get("split")]
    start=time.perf_counter()
    fresh=[]
    with ProcessPoolExecutor(a.workers) as pool:
        for i,row in enumerate(pool.map(worker,tasks),start=1):
            fresh.append(row)
            if i%40==0:
                print(i, "boards", sum(len(r["cases"]) for r in fresh), "new windows",flush=True)
    with np.load(a.baseline,allow_pickle=False) as source:
        arrays,counts=pack(source,fresh)
    if tuple(arrays["features"])!=FEATURES:
        raise ValueError("Feature schema changed")
    data=a.out/"joint-windows.npz"
    np.savez_compressed(data,**arrays)
    total={s:len(arrays[s+"_x"]) for s in ("train","validation","test")}
    out=dict(baseline_sha256=manifest["corpus_sha256"],corpus_sha256=digest(data),new_windows=counts,
             total_windows=total,candidates_per_window=12,seconds=time.perf_counter()-start,
             implementation=source,screen="same-foil copper gap and planned local angle with independent native DRC")
    write(a.out/"joint-manifest.json",out)
    print(out,flush=True)


if __name__=="__main__":
    main()
