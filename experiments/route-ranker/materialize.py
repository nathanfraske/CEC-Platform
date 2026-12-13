"""Turn selected corpus alternatives into independent, editable KiCad projects."""

import argparse
from pathlib import Path
import shutil

import numpy as np
import pcbnew as pcb

from cec_timed_copper import native
from receipts import digest, read, write
from suite import SCHEMA, identifier


def make_board(source, option, layer, dest):
    board = pcb.LoadBoard(str(source))
    indexed = {t.m_Uuid.AsString(): t for t in board.GetTracks()}
    for operation in option["edits"]:
        track = indexed[operation["track"]]
        net = track.GetNetname()
        if net != operation["net"] or board.GetLayerName(track.GetLayer()) != layer or type(track) is not pcb.PCB_TRACK:
            raise ValueError("The source track differs from the corpus edit")
        width = track.GetWidth()
        steps = operation["pieces"]
        targets = [np.rint(np.asarray(coords)*1e6).astype(int).tolist() for _, coords in steps]
        previous = (track.GetStart(), track.GetEnd())
        if sorted([targets[0][0], targets[-1][-1]]) != sorted([[x.x,x.y] for x in previous]):
            raise ValueError("Alternative did not preserve its fixed anchors")
        if any(a[-1] != b[0] for a,b in zip(targets,targets[1:])):
            raise ValueError("Discontinuous alternative")
        board.Remove(track)
        for (method, _), points in zip(steps, targets):
            board.Add(native(board, net, dict(type=method, layer=layer, points=points, width=width)))
    if not pcb.SaveBoard(str(dest), board):
        raise OSError(f"Could not save {dest}")


def select_cases(records):
    """Select a small native holdout by class and local label diversity."""
    chosen, used = [], set()
    for domain, kind in (("general","pair"), ("general","bus"), ("general","fanout"),
                         ("general","single"), ("bga","fanout")):
        possible = []
        for board in records:
            if board["family"] in used or board.get("mode","general") != domain:
                continue
            if domain=="general" and board.get("catalog_drc_errors")!=0:
                continue
            for case in board["cases"]:
                alternatives = [x for x in case["options"] if not x["native_reference"]]
                viable = sum(x["passes_local_geometry"] for x in alternatives)
                if case["kind"] == kind and 1 < viable < len(alternatives)-1:
                    styles = len({o["style"] for o in alternatives if o["passes_local_geometry"]})
                    memory = sum(p["schematic_net_matches"] and p["role"] in {"data", "strobe", "memory-clock", "command-address"}
                                 for p in case.get("pins",{}).get("pads",[]))
                    possible.append((-memory, -styles, board["id"], case["id"], board, case))
        if possible:
            *_,board,case = min(possible, key=lambda r:r[:4])
            chosen.append((board,case))
            used.add(board["family"])
    return chosen


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--corpus", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--case", action="append", default=[])
    p.add_argument("--all", action="store_true", help="Materialize every generated alternative in the selected cases")
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    descriptions = read(a.corpus/"manifest.json")["boards"]
    eligible = [read(a.corpus/"boards"/(b["id"]+".json")) for b in descriptions if b.get("split")=="test" or a.case]
    if a.case:
        requested = set(a.case)
        chosen = [(b,c) for b in eligible for c in b["cases"] if c["id"] in requested]
        if {c["id"] for _,c in chosen}!=requested:
            raise ValueError("Unknown corpus case ID")
    else:
        chosen = select_cases(eligible)
    manifest = []
    for record, case in chosen:
        source = Path(record["board"])
        if digest(source)!=record["source_hashes"][".kicad_pcb"]:
            raise ValueError(f"Corpus board changed: {source}")
        name = identifier(case["id"].replace("~",".window-"))
        options = [x for x in case["options"] if not x["native_reference"]]
        picks = options if a.all else [x for allowed in (True,False) for x in
                 sorted([o for o in options if o["passes_local_geometry"]==allowed],
                        key=lambda o:(o["quality_cost"],o["id"]))[:3]]
        choices = []
        points = np.concatenate([np.asarray(pts) for opt in picks for op in opt["edits"] for _,pts in op["pieces"]])
        bounds = [*(points.min(axis=0)-.07), *(points.max(axis=0)+.07)]
        for option in [None,*picks]:
            identifier_ = "designer" if option is None else option["id"]
            folder = a.out / name / identifier_
            folder.mkdir(parents=True,exist_ok=True)
            target = folder/"board.kicad_pcb"
            if option is None:
                shutil.copyfile(source,target)
            else:
                make_board(source,option,case["signal_layer"],target)
            for suffix in (".kicad_pro",".kicad_dru"):
                local=source.with_suffix(suffix)
                if local.is_file():
                    shutil.copyfile(local,target.with_suffix(suffix))
            choices.append(dict(id=identifier_, board=str(target.relative_to(a.out)), rank=option is not None,
                                local_label=option["passes_local_geometry"] if option else None,
                                provenance=dict(source_sha256=record["source_hashes"][".kicad_pcb"],
                                                upstream=record["url"], license=record["license"])))
        manifest.append(dict(id=name, kind=case["kind"], domain=record.get("mode","general"), family=record["family"],
                             nets=case["nets"], window_mm=bounds, drc_baseline="designer", candidates=choices))
        print(name, case["kind"], len(picks), flush=True)
    if not manifest:
        raise ValueError("No matching holdout windows")
    write(a.out/"suite.json", dict(schema=SCHEMA,cases=manifest))


if __name__=="__main__":
    main()
