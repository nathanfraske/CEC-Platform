"""Exchange a per-net, geometry-guarded patch of native KiCad segments and three-point arcs.

Coordinates and widths are integer nanometres. A patch can be applied to another
routing revision if its selected nets and pad positions still match the source.
Other nets can change since export. This tool copies physical geometry, independent
of KiCad object UUIDs. Existing vias participate in the guards and are never rebuilt.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil

import pcbnew


def pack(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def digest(value):
    return sha256(pack(value).encode()).hexdigest()


def xy(point):
    return [int(point.x), int(point.y)]


def describe(board, item):
    if isinstance(item, pcbnew.PCB_VIA):
        ld = [key for key in board.GetEnabledLayers().CuStack() if item.IsOnLayer(key)]
        widths = [[board.GetLayerName(key), int(item.GetWidth(key))] for key in ld]
        return {"type": "via", "at": xy(item.GetPosition()), "drill": item.GetDrill(),
                "style": int(item.GetViaType()), "remove_unused": item.GetRemoveUnconnected(),
                "keep_ends": item.GetKeepStartEnd(), "widths": widths}
    points = [xy(item.GetStart()), xy(item.GetEnd())]
    if isinstance(item, pcbnew.PCB_ARC):
        points.insert(1, xy(item.GetMid()))
    return {"type": "arc" if len(points) == 3 else "line", "points": min(points, points[::-1]),
            "width": item.GetWidth(), "layer": item.GetLayerName()}


def inventory(board):
    copper, pads = defaultdict(lambda: defaultdict(list)), defaultdict(list)
    for tr in board.GetTracks():
        copper[tr.GetNetname()][pack(describe(board, tr))].append(tr)
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if pad.GetNetname():
                pads[pad.GetNetname()].append([fp.GetReference(),pad.GetNumber(),xy(pad.GetPosition()),
                    xy(pad.GetSize(pad.GetLayer())),pad.GetLayerName(),pad.GetOrientationDegrees()])
    return copper, {net: digest(sorted(items)) for net, items in pads.items()}


def counts(table, net):
    return Counter({key:len(items) for key,items in table.get(net, {}).items()})


def seal(counter):
    return digest(sorted(counter.items()))


def export(source, candidate, output, expression):
    boards = [pcbnew.LoadBoard(str(p.resolve())) for p in (source, candidate)]
    (before,pads), (after,newpads) = [inventory(board) for board in boards]
    eligible = re.compile(expression)
    changes = {}
    for net in sorted(set(before)|set(after)|set(pads)|set(newpads)):
        left,right = counts(before,net),counts(after,net)
        if pads.get(net)!=newpads.get(net):
            raise ValueError(f"Pad geometry changed on {net}")
        if left == right:
            continue
        if not eligible.fullmatch(net):
            raise ValueError(f"Unselected copper changed on {net}")
        drop,add = [list(map(json.loads, sorted(delta.elements()))) for delta in (left-right,right-left)]
        if any(r["type"]=="via" for r in drop+add):
            raise ValueError(f"Via geometry changed on {net}; this file exchanges tracks and arcs")
        changes[net] = {"source": seal(left), "target": seal(right), "pads": pads.get(net),
                        "drop": drop, "add": add}
    if not changes:
        raise ValueError("No selected copper differences")
    result = {"format":"cec-native-tracks-1", "unit":"nanometre",
              "source_board_sha256":sha256(source.read_bytes()).hexdigest(),
              "target_board_sha256":sha256(candidate.read_bytes()).hexdigest(), "nets":changes}
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(result, indent=2, ensure_ascii=False)+"\n")
    return changes


def native(board, net, record):
    kind = record["type"]
    if kind not in ("arc","line"):
        raise ValueError(f"Unsupported primitive {kind}")
    layer=board.GetLayerID(record["layer"])
    if not board.GetEnabledLayers().Contains(layer):
        raise ValueError(f"Patch layer missing: {record['layer']}")
    piece = pcbnew.PCB_ARC(board) if kind == "arc" else pcbnew.PCB_TRACK(board)
    vector = [pcbnew.VECTOR2I(*pt) for pt in record["points"]]
    if len(vector) != (3 if kind=="arc" else 2):
        raise ValueError(f"Invalid {kind}")
    piece.SetStart(vector[0])
    if kind == "arc":
        piece.SetMid(vector[1])
    piece.SetEnd(vector[-1])
    piece.SetLayer(layer)
    piece.SetWidth(record["width"])
    piece.SetNet(board.FindNet(net))
    return piece


def apply(source, patch, output, selected=None, refill=False):
    data=json.loads(patch.read_text())
    if data.get("format")!="cec-native-tracks-1" or data.get("unit")!="nanometre":
        raise ValueError("Unsupported patch format or unit")
    wanted=set(selected) if selected else set(data["nets"])
    if not wanted <= data["nets"].keys():
        raise ValueError("Requested net missing from patch")
    if output.resolve()==source.resolve():
        raise ValueError("Choose a separate output board")
    board=pcbnew.LoadBoard(str(source.resolve()))
    existing,pads=inventory(board)
    old={n: seal(counts(existing,n)) for n in existing}
    action=[]
    for net in sorted(wanted):
        block=data["nets"][net]
        if block["pads"]!=pads.get(net) or old.get(net) not in (block["source"],block["target"]):
            raise ValueError(f"Source geometry mismatch on {net}")
        if old[net]!=block["target"]:
            action.append(net)
    keep=[]
    for net in action:
        block=data["nets"][net]
        for item in block["drop"]:
            found=existing[net][pack(item)].pop()
            board.Remove(found)
            keep.append(found)
        for item in block["add"]:
            board.Add(native(board,net,item))
    if refill:
        pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    output.parent.mkdir(parents=True,exist_ok=True)
    pcbnew.SaveBoard(str(output.resolve()),board)
    for ext in (".kicad_pro",".kicad_dru"):
        path=source.with_suffix(ext)
        if path.is_file() and path.resolve()!=output.with_suffix(ext).resolve():
            shutil.copy2(path,output.with_suffix(ext))
    saved=pcbnew.LoadBoard(str(output.resolve()))
    actual,actual_pads=inventory(saved)
    expected={**old,**{n:data["nets"][n]["target"] for n in wanted}}
    if actual_pads!=pads or {n:seal(counts(actual,n)) for n in actual}!=expected:
        raise RuntimeError("Reloaded native geometry failed verification")
    return action


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    commands=cli.add_subparsers(required=True,dest="action")
    out=commands.add_parser("export")
    for name in ("source","candidate","patch"):
        out.add_argument(name,type=Path)
    out.add_argument("--net-regex",default=".*")
    inc=commands.add_parser("apply")
    for name in ("source","patch","output"):
        inc.add_argument(name,type=Path)
    inc.add_argument("--nets",nargs="+")
    inc.add_argument("--refill",action="store_true")
    args=cli.parse_args()
    if args.action=="export":
        result=export(args.source,args.candidate,args.patch,args.net_regex)
        print(f"{len(result)} nets, {sum(len(r['drop']) for r in result.values())} removed, "
              f"{sum(len(r['add']) for r in result.values())} added")
    else:
        result=apply(args.source,args.patch,args.output,args.nets,args.refill)
        print(f"{len(result)} changed nets verified after native reload")


if __name__=="__main__":
    main()
