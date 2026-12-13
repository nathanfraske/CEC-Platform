"""Draw ranked native alternatives with matched viewports and DRC annotations."""

import argparse
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.collections import LineCollection
import numpy as np
import pcbnew as k

from cec_hf_channel import native_line
from native_geometry import xy
from receipts import read


def view(row, case):
    layout = k.LoadBoard(row["board"])
    bounds = case["window_mm"]
    def near(p):
        return all(bounds[i]-.5 <= p[i] <= bounds[i+2]+.5 for i in range(2))
    selected = {n:[] for n in case["nets"]}
    tracks = []
    vias = []
    for item in layout.GetTracks():
        if isinstance(item, k.PCB_VIA):
            loc = xy(item.GetPosition())
            if near(loc):
                vias.append(loc)
            continue
        a, z = xy(item.GetStart()), xy(item.GetEnd())
        if any(max(a[i],z[i]) < bounds[i]-.9 or min(a[i],z[i]) > bounds[i+2]+.9 for i in range(2)):
            continue
        line = np.array(native_line(item,k,chord_mm=.004).coords)
        net = item.GetNetname()
        if net in selected:
            selected[net].append(line)
        else:
            tracks.append(line)
    pads = [xy(pad.GetPosition()) for pad in layout.GetPads() if near(xy(pad.GetPosition()))]
    return selected, tracks, pads, vias


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("result",type=Path)
    p.add_argument("output",type=Path)
    p.add_argument("--method",default="general")
    a = p.parse_args()
    cases = read(a.result)["cases"]
    cases = [c for c in cases if c["window_mm"] and c["drc_baseline"]]
    if not cases:
        raise ValueError("A comparison drawing needs a checked baseline and a route window")
    bg, fg = "#132331", "#f2f6fa"
    pitch = ["#67d5e7", "#ffbf79", "#f084ac", "#9cdb86", "#bbacee"]
    titles = {"pair":"USB pair", "bus":"Parallel signals", "single":"Motion signal", "fanout":"Via fan-out"}
    fig, grid = plt.subplots(len(cases),3,figsize=(12.4,2.8*len(cases)),squeeze=False)
    fig.patch.set_facecolor(bg)
    for i,case in enumerate(cases):
        rows = {x["id"]:x for x in case["candidates"]}
        picks = (case["drc_baseline"],case["methods"]["geometry"]["first_pick"],case["methods"][a.method]["first_pick"])
        cache = {key:view(rows[key],case) for key in dict.fromkeys(picks) if key}
        x,y,z,w = case["window_mm"]
        for column,(ax,key) in enumerate(zip(grid[i],picks)):
            ax.set_facecolor("#192d3c")
            ax.set_xlim(x-.08,z+.08)
            ax.set_ylim(w+.08,y-.08)
            ax.set_aspect("equal",adjustable="datalim")
            ax.set_xticks([])
            ax.set_yticks([])
            for spine in ax.spines.values():
                spine.set_visible(False)
            if not key:
                ax.set_xlabel("No eligible alternative",color=fg)
                continue
            row = rows[key]
            copper, tracks, pads, vias = cache[key]
            ax.add_collection(LineCollection(tracks,colors="#5f7d92",linewidth=.62,alpha=.34))
            for loci, color in ((pads,"#8b9daa"),(vias,"#94a8b8")):
                if loci:
                    xx, yy = np.array(loci).T
                    ax.scatter(xx, yy, s=7, c=color, alpha=.45,zorder=2)
            for number, paths in enumerate(copper.values()):
                ax.add_collection(LineCollection(paths,colors=pitch[number%len(pitch)],linewidth=1.65,zorder=4))
            if i==0:
                ax.set_title(("Designer’s route","Geometry score’s first pick","Model’s first pick")[column],color=fg,fontsize=11,pad=10)
            if column==0:
                label="676-ball DDR5 fan-out" if case["id"].startswith("antmicro-") else titles[case["kind"]]
                ax.set_xlabel(label,color=fg,fontsize=10,labelpad=5)
            else:
                passing=row["native_check"]=="pass"
                count=row.get("new_drc_errors",row.get("native_receipt",{}).get("errors",0))
                opens=row.get("new_native_opens",0)
                label=("No new DRC errors or opens" if passing else f"{count} new errors · {opens} new opens")
                ax.set_xlabel(label,color="#a4e7b2" if passing else "#ffa98b",fontsize=10,labelpad=5)
    fig.suptitle("Native KiCad holdouts",color=fg,fontsize=22,fontweight="semibold",y=.985)
    fig.text(.5,.953,"Actual copper at five held-out sites. Background lines show nearby routing.",color="#b8ccd9",ha="center",fontsize=10)
    fig.subplots_adjust(left=.045,right=.978,bottom=.055,top=.908,wspace=.12,hspace=.34)
    fig.savefig(a.output,dpi=190,facecolor=bg)


if __name__=="__main__":
    main()
