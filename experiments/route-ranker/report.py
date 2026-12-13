"""Compare replay effort and draw the actual copper selected by the ranker."""

import argparse
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.collections import LineCollection
import numpy as np
import pcbnew as k

from cec_hf_channel import native_line
from geometry import cost_baselines, predict
from receipts import read, write


TITLES = {"aux-rx0": "AUX RX0 · pair shortcut", "aux-tx3": "AUX TX3 · launch to capacitors",
          "ddr-dqs0": "DDR3 DQS0 · strobe window", "rank2-escape": "DDR3 rank 2 · FPGA escape"}
METHODS = {"wire": "Length + vias", "geometry": "Geometry score",
           "procedural": "Procedural model", "reference": "Reference-trained model"}
COLORS = ["#58d0e6", "#fcbd75", "#e67ca0", "#b3ce76", "#ad9de8"]


def scoring(x, grade, allowed, weights):
    ranking = np.argsort(-predict(x, weights), axis=1, kind="stable")
    seen = np.take_along_axis(allowed, ranking, axis=1)
    position = np.argmax(seen, axis=1) + 1
    designer = np.take_along_axis(grade, ranking, axis=1) == 3.0
    return dict(n=len(position), first_compatible=float(np.mean(position == 1)),
                checks_to_first_compatible=float(np.mean(position)),
                designer_first=float(np.mean(designer[:, 0])),
                designer_rank_mean=float(np.mean(np.argmax(designer, axis=1)+1)))


def transfer(samples, models):
    x, grade, allowed = (samples["hold_"+name] for name in ("x", "grade", "pass"))
    out = {name: scoring(x, grade, allowed, w) for name, w in models.items()}
    baseline = cost_baselines(x)
    for i, label in enumerate(("wire", "geometry")):
        order = np.argsort(-baseline[..., i], axis=1, kind="stable")
        yes = np.take_along_axis(allowed, order, axis=1)
        top = np.take_along_axis(grade, order, axis=1) == 3.0
        out[label] = dict(n=len(x), first_compatible=float(np.mean(yes[:, 0])),
                          checks_to_first_compatible=float(np.mean(np.argmax(yes, axis=1)+1)),
                          designer_first=float(np.mean(top[:, 0])),
                          designer_rank_mean=float(np.mean(np.argmax(top, axis=1)+1)))
    return out


def artwork(case, cache, row):
    marker = (case["case"], row["native"])
    if marker in cache:
        return cache[marker]
    board = k.LoadBoard(row["native"])
    nets = set(case["nets"])
    selected, sites, obstacles = [], [], []
    local = case["case"] == "rank2-escape"
    foil_filter = "In2.Cu" if case["case"] == "ddr-dqs0" else None
    for item in board.GetTracks():
        net = item.GetNetname()
        if isinstance(item, k.PCB_VIA):
            pt = item.GetPosition()
            mark = (pt.x / 1e6, pt.y / 1e6, net)
            if net in nets:
                sites.append(mark)
            elif local:
                obstacles.append(mark)
        elif net in nets and (not foil_filter or board.GetLayerName(item.GetLayer()) == foil_filter):
            line = np.asarray(native_line(item, k, chord_mm=.004).coords)
            selected.append((net, line))
    for pad in board.GetPads():
        pt = pad.GetPosition()
        name = pad.GetNetname()
        if local or name in nets:
            obstacles.append((pt.x / 1e6, pt.y / 1e6, name))
    if local:
        sites = [p for p in sites if p[1] > 75 and p[0] < 97]
    points = np.asarray([(x, y) for x, y, _ in sites]) if local else np.concatenate([p for _, p in selected])
    if not len(points):
        points = np.concatenate([p for _, p in selected])
    cache[marker] = selected, sites, obstacles, points
    return cache[marker]


def diagram(cases, path, model_name):
    fig, axes = plt.subplots(len(cases), 3, figsize=(13, 3.2*len(cases)), squeeze=False)
    bg, light, pale, hard, okay = "#111d29", "#eef4f8", "#bac9d4", "#ffa692", "#a6e0b3"
    fig.patch.set_facecolor(bg)
    cache = {}
    for index, case in enumerate(cases):
        by_name = {row["name"]: row for row in case["options"]}
        method = case["methods"][model_name]
        names = [case["baseline"], method["first_pick"], case["manual"]]
        rows = [by_name[name] for name in names]
        figures = [artwork(case, cache, row) for row in rows]
        points = np.concatenate([figure[-1] for figure in figures])
        lower, upper = points.min(axis=0), points.max(axis=0)
        margin = np.maximum(.8, (upper-lower)*.045)
        colors = dict(zip(case["nets"], COLORS))
        for column, (ax, row, drawing) in enumerate(zip(axes[index], rows, figures)):
            traces, vias, foreign, _ = drawing
            ax.set_facecolor("#152531")
            for net, color in colors.items():
                paths = [pp for n, pp in traces if n == net]
                ax.add_collection(LineCollection(paths, colors=color, linewidths=1.15, alpha=.89))
                loc = [(x, y) for x, y, n in vias if n == net]
                if loc:
                    xx, yy = np.asarray(loc).T
                    ax.scatter(xx, yy, s=8, c=color, zorder=4)
            others = [(x, y) for x, y, n in foreign if n not in colors]
            if others:
                xx, yy = np.asarray(others).T
                ax.scatter(xx, yy, s=4, c="#8298a8", alpha=.3, zorder=1)
            ax.set_xlim(lower[0]-margin[0], upper[0]+margin[0])
            ax.set_ylim(upper[1]+margin[1], lower[1]-margin[1])
            ax.set_aspect("equal", adjustable="datalim")
            ax.set_xticks([])
            ax.set_yticks([])
            for spine in ax.spines.values():
                spine.set_visible(False)
            title = ("Before repair", "Model’s first choice", "Hand-refined reference")[column]
            text = {"aux-rx0": f"{row['mean_length_mm']:.1f} mm per leg", "aux-tx3": f"{row['mean_length_mm']:.1f} mm per leg"}
            if "loop_area_mm2" in row:
                text["ddr-dqs0"] = f"{row['loop_area_mm2']:.1f} mm² loop"
            if "min_inner_foil_clearance_mm" in row:
                text["rank2-escape"] = f"{row['min_inner_foil_clearance_mm']:.4f} mm bore clearance"
            if index == 0:
                ax.set_title(title, color=light, fontsize=12, pad=10)
            prefix = TITLES[case["case"]] + "\n" if column == 0 else ""
            reasons = {"requested repair length benchmark": "misses shortcut target",
                       "native DRC or opens": f"{row['native_errors']} DRC errors",
                       "unproved return at moved transition": "missing return witness",
                       "loop area or coupled fraction": "misses coupling target",
                       "0.20 mm inner-foil bore clearance": "bore too close",
                       "DDR timing profiles": "DDR timing fails"}
            match = "passes replay" if row["accepted"] else reasons.get(row["reject"][0], "fails replay")
            ax.set_xlabel(prefix + text[case["case"]] + " · " + match, color=okay if row["accepted"] else hard,
                          fontsize=10, labelpad=8)
    fig.suptitle("Virtex-7 routing pilot", color=light, fontsize=22, fontweight="semibold", y=.98)
    fig.text(.5, .948, "Native copper projected across layers. Each row uses the same scale.", color=pale,
             fontsize=11, ha="center")
    fig.subplots_adjust(top=.898, bottom=.060, left=.045, right=.975, hspace=.38, wspace=.09)
    fig.savefig(path, dpi=190, facecolor=bg)
    plt.close(fig)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results", required=True, type=Path)
    p.add_argument("--refs", required=True, type=Path)
    p.add_argument("--procedural", required=True, type=Path)
    p.add_argument("--reference", required=True, type=Path)
    a = p.parse_args()
    cases = read(a.results)["cases"]
    methods = tuple(METHODS)
    totals = {name: dict(checks=sum(c["methods"][name]["native_checks"] for c in cases),
                         first_pass=sum(c["methods"][name]["first_pass"] for c in cases),
                         reached=sum(c["methods"][name]["winner"] is not None for c in cases),
                         drc_seconds=sum(c["methods"][name]["sequential_drc_seconds"] for c in cases))
              for name in methods}
    with (np.load(a.refs) as source, np.load(a.procedural) as proc, np.load(a.reference) as ref):
        off_board = transfer(source, {"procedural": proc, "reference": ref})
    write(a.results.parent / "comparison.json", dict(native_totals=totals, separate_board_holdout=off_board))
    diagram(cases, a.results.parent / "routing-comparison.png", "reference")


if __name__ == "__main__":
    main()
