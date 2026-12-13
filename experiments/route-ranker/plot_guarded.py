"""Draw physically matched comparisons from the native SI and DRC receipts."""

import argparse
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.collections import LineCollection
import numpy as np

from plot_suite import view
from receipts import read


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results",required=True,type=Path)
    p.add_argument("--plans",required=True,type=Path)
    p.add_argument("--out",required=True,type=Path)
    a=p.parse_args()
    cases=read(a.results)["cases"]
    plans={c["id"]:c for c in read(a.plans)["cases"]}
    fig,axes=plt.subplots(len(cases),2,figsize=(12.5,3.5*len(cases)),squeeze=False)
    bg,white,gray="#11202b","#eff8ff","#9fb6c6"
    fig.patch.set_facecolor(bg)
    colors=["#60d5e9","#ffc580","#ef89b0","#a7dc81"]
    for i,case in enumerate(cases):
        name=case["id"]
        before_id="previous-pick" if name=="i2s-screenshot" else "source"
        after_id=case["methods"]["continued"]["passing_candidate"]
        rows={r["id"]:r for r in case["candidates"]}
        y=case["window_mm"]
        for column,(ax,id_) in enumerate(zip(axes[i],(before_id,after_id))):
            ax.set(xlim=(y[0]-.05,y[2]+.05),ylim=(y[3]+.05,y[1]-.05),xticks=[],yticks=[])
            ax.set_aspect("equal",adjustable="datalim")
            ax.set_facecolor("#192e3e")
            for spine in ax.spines.values():
                spine.set_visible(False)
            if not id_:
                ax.set_xlabel("No candidate passed",color="#f3a681")
                continue
            row=rows[id_]
            copper,neighbors,pads,vias=view(row,case)
            ax.add_collection(LineCollection(neighbors,colors="#668294",linewidth=.55,alpha=.38))
            for locations,size in ((pads,9),(vias,12)):
                if locations:
                    xx,yy=np.array(locations).T
                    ax.scatter(xx,yy,s=size,c="#95a9b6",alpha=.45,zorder=2)
            for c,paths in enumerate(copper.values()):
                ax.add_collection(LineCollection(paths,colors=colors[c%4],linewidth=1.75,zorder=4))
            if column==0:
                for turn in row["si"]["turns"]:
                    if turn["fails"]:
                        xx,yy=np.array(turn["at_nm"])/1e6
                        ax.scatter(xx,yy,s=63,facecolors="none",edgecolors="#fd9473",linewidths=1.2,zorder=6)
            if i==0:
                ax.set_title(("Starting route","Selected under the SI policy")[column],color=white,fontsize=12,pad=10)
            subtitle={"i2s-screenshot":"Screenshot · I²S","ddr5-shared-corridor":"DDR5 · four-signal corridor",
                      "ddr5-relocated-via-bank":"DDR5 · three-via row"}[name]
            if column==0:
                if name=="i2s-screenshot":
                    count=sum(r["fails"] for r in row["si"]["turns"])
                    note=f" · {count} right-angle joins"
                else:
                    note=""
                ax.set_xlabel(subtitle+note,color=white,fontsize=11,labelpad=6)
            else:
                option=next(x for x in plans[name]["candidates"] if x["id"]==id_)
                details=read(Path(option["plan"]))
                if name=="ddr5-relocated-via-bank":
                    loc=np.array([m["new_mm"] for m in details["moves"]])
                    ax.scatter(*loc.T,s=54,facecolors="none",edgecolors="#d6f4e1",linewidths=1.05,zorder=6)
                    displacement=max(np.linalg.norm(np.asarray(p["new_mm"])-p["old_mm"]) for p in details["moves"])
                    note=f"Row shifted {displacement*1000:.0f} µm · no new DRC errors"
                elif name=="ddr5-shared-corridor":
                    note=f"{details['trunk_length_mm']:.2f} mm common trunk · no new DRC errors"
                else:
                    count=len(row["si"]["arcs"])
                    note=f"{count} tangent arcs · zero DRC errors or opens"
                ax.set_xlabel(note,color="#aceab8",fontsize=10,labelpad=6)
    fig.suptitle("High-speed route comparisons",color=white,fontsize=22,fontweight="semibold",y=.976)
    fig.text(.5,.930,"Copper layers overlaid at the same scale within each comparison",color=gray,ha="center",fontsize=11)
    fig.subplots_adjust(top=.870,bottom=.055,left=.035,right=.970,hspace=.33,wspace=.10)
    fig.savefig(a.out,dpi=185,facecolor=bg)


if __name__=="__main__":
    main()
