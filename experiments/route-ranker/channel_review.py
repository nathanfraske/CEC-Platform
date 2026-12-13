"""Measure saved reference-copper coverage and relative flight for guarded examples."""

import argparse
from collections import defaultdict
from pathlib import Path
import re

import numpy as np
import pcbnew as k
from shapely.geometry import LineString

from cec_hf_channel import FilledPlane, native_line
from cec_toolkit.return_paths import audit_return_paths
from native_geometry import clip_tracks
from receipts import digest, read, write


def measured(board, names, refs, bounds):
    """Use full native planar length per foil and centerline coverage in the edit window."""
    phase=defaultdict(lambda:defaultdict(float))
    sample=defaultdict(lambda:[0.,0.])
    ground={}
    for item in board.GetTracks():
        name=item.GetNetname()
        if name not in names or isinstance(item,k.PCB_VIA):
            continue
        layer=board.GetLayerName(item.GetLayer())
        phase[name][layer]+=item.GetLength()/1e6
        if layer not in refs:
            continue
        curve=np.asarray(native_line(item,k,chord_mm=.001).coords)
        pts=np.column_stack((curve[:-1],curve[1:],np.zeros(len(curve)-1),np.linalg.norm(np.diff(curve,axis=0),axis=1)))
        rows,_=clip_tracks(pts,bounds)
        if not len(rows):
            continue
        for plane in refs[layer]:
            if plane not in ground:
                ground[plane]=FilledPlane(board,plane,"GND",k)
            field=ground[plane]
            tag=f"{layer} to {plane}"
            sample[tag][0]+=float(rows[:,5].sum())
            for track in rows:
                line=LineString([track[:2],track[2:4]])
                sample[tag][1]+=sum(b-a for a,b in field.missing(line))
    return phase,{g:dict(projected_mm=x[0],missing_mm=x[1]) for g,x in sample.items()}


def review(case, source, selected, moved):
    mapping={"F.Cu":["In1.Cu"], "In2.Cu":["In1.Cu","In3.Cu"],"In4.Cu":["In3.Cu","In5.Cu"]}
    source_path,new_path=(Path(r["native_receipt"]["checked"]) for r in (source,selected))
    old,new=(k.LoadBoard(str(path)) for path in (source_path,new_path))
    args=(set(case["nets"]),mapping,case["window_mm"])
    mm0,gnd0=measured(old,*args)
    mm1,gnd1=measured(new,*args)
    if not all(n in mm0 and n in mm1 for n in case["nets"]):
        raise ValueError("Unbound edited nets")
    delta={n:sum(mm1[n].values())-sum(mm0[n].values()) for n in case["nets"]}
    # This receipt records a PCB-only change. Via positions moved laterally
    # and retain the same barrels, so the vertical-length delta is zero.
    record=dict(before_sha256=digest(source_path),after_sha256=digest(new_path),reference_map=mapping,
                total_planar_change_mm=delta,range_of_planar_change_mm=float(np.ptp(list(delta.values()))),
                reference_projection_before=gnd0,reference_projection_after=gnd1)
    if moved:
        profile=dict(net_pattern="^(?:"+"|".join(re.escape(n) for n in case["nets"])+")$",
                     references=mapping,max_via_distance_mm=1.8,launch_window_mm=1.8,min_launch_mm=.08)
        reports=[audit_return_paths(path,profile) for path in (source_path,new_path)]
        record["moved_via_returns"]=[dict(before=[r for r in reports[0]["transitions"] if r["via_uuid"]==key],
                                           after=[r for r in reports[1]["transitions"] if r["via_uuid"]==key]) for key in moved]
    return record


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results",required=True,type=Path)
    p.add_argument("--plans",required=True,type=Path)
    p.add_argument("--out",required=True,type=Path)
    a=p.parse_args()
    report={}
    plans={c["id"]:c for c in read(a.plans)["cases"]}
    for case in read(a.results)["cases"]:
        if not case["id"].startswith("ddr5-"):
            continue
        winner=case["methods"]["continued"]["passing_candidate"]
        if not winner:
            continue
        by_id={r["id"]:r for r in case["candidates"]}
        proposal=next(r for r in plans[case["id"]]["candidates"] if r["id"]==winner)
        moved=[r["uuid"] for r in read(Path(proposal["plan"]))["moves"]]
        report[case["id"]]=review(case,by_id[case["drc_baseline"]],by_id[winner],moved)|{"candidate":winner}
        write(a.out,report)
        print(case["id"],winner,report[case["id"]]["range_of_planar_change_mm"],flush=True)


if __name__=="__main__":
    main()
