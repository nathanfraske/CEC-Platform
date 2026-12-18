#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Nathan M. Fraske
#
# Static connectivity audit for generated .kicad_sch files, without kicad-cli.
# Reconstructs every placed pin's absolute position from the sheet cache and
# checks the geometry that KiCad ERC cares about and that bit us before:
#
#   - no_connect must sit exactly on a pin             (else: no_connect_dangling)
#   - label must sit on a pin or wire segment       (else: label_dangling)
#   - each wire endpoint must hit a pin, a label, or    (else: unconnected_wire_endpoint)
#     another wire endpoint or a junction on a through wire
#   - every wire end / label / no_connect is on the 1.27 mm grid (else: endpoint_off_grid)
#
# Exit 0 if all audited sheets are clean, 1 otherwise. This is a regression guard
# for the generators, NOT a replacement for `kicad-cli sch erc`.
#
#   python3 scripts/audit-sch.py [sheet.kicad_sch ...]   # default: hubs + modules
from collections import Counter
import glob
import math
import os
import re
import sys

from cec_sch_lint import first_string, iter_children, prop_value

G = 1.27
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def symbol_geometry(block, instance):
    """Include common drawing elements and just the placed unit/body style."""
    def selector(tag):
        m = re.search(r'\(' + tag + r'\s+(\d+)\)', instance)
        return int(m[1]) if m else 1

    unit, style = selector('unit'), selector('(?:body_style|convert)')
    for tag, child in iter_children(block):
        if tag == 'symbol':
            suffix = re.search(r'_(\d+)_(\d+)$', first_string(child) or '')
            if not suffix:
                raise ValueError(f"invalid embedded unit name: {first_string(child)}")
            if int(suffix[1]) in (0, unit) and int(suffix[2]) in (0, style):
                yield child
        elif tag in ('pin', 'rectangle'):
            yield child


def pins(block):
    # A number may be repeated. Formatting and the length of a pin name
    # must not determine whether a physical connection point exists.
    for m in re.finditer(r'\(pin\s+\w+\s+\w+\s*\(at\s+(-?[\d.]+)\s+(-?[\d.]+)\s+\d+\)', block):
        yield float(m[1]), float(m[2])


def on_interior(point, seg):
    """Strict interior in KiCad's integer coordinate space, including diagonals."""
    x, y, ax, ay, bx, by = (round(v * 1_000_000) for v in (*point, *seg))
    return ((x - ax) * (by - ay) == (y - ay) * (bx - ax)
            and (x - ax) * (x - bx) + (y - ay) * (y - by) < 0)


def sym_body_box(block):
    """Body bounding box from rectangles only (drawn outline) — wire keep-out."""
    xs, ys = [], []
    for m in re.finditer(r'\(rectangle\s*\(start\s+(-?[\d.]+)\s+(-?[\d.]+)\)\s*\(end\s+(-?[\d.]+)\s+(-?[\d.]+)\)', block):
        xs += [float(m.group(1)), float(m.group(3))]
        ys += [float(m.group(2)), float(m.group(4))]
    return (min(xs), max(xs), min(ys), max(ys)) if xs else None

def seg_hits_box(x1, y1, x2, y2, box, pad=-0.2):
    """True if axis-aligned segment intersects rect box (shrunk by pad so a wire
    grazing the body edge to reach a pin is allowed)."""
    bx0, bx1, by0, by1 = box[0]-pad, box[1]+pad, box[2]-pad, box[3]+pad
    if abs(y1-y2) < 1e-6:
        if not (by0 <= y1 <= by1): return False
        lo, hi = sorted((x1, x2)); return not (hi <= bx0 or lo >= bx1)
    if abs(x1-x2) < 1e-6:
        if not (bx0 <= x1 <= bx1): return False
        lo, hi = sorted((y1, y2)); return not (hi <= by0 or lo >= by1)
    return False

def ongrid(x, y):
    pitch = round(G * 1_000_000)
    return all(round(v * 1_000_000) % pitch == 0 for v in (x, y))

def R(v):
    return round(v, 6)

def sym_extent(block):
    """Local bounding box (minx,maxx,miny,maxy) from pins + body rectangles."""
    xs, ys = [], []
    for x, y in pins(block):
        xs.append(x)
        ys.append(y)
    for m in re.finditer(r'\(rectangle\s*\(start\s+(-?[\d.]+)\s+(-?[\d.]+)\)\s*\(end\s+(-?[\d.]+)\s+(-?[\d.]+)\)', block):
        xs += [float(m.group(1)), float(m.group(3))]
        ys += [float(m.group(2)), float(m.group(4))]
    if not xs:
        return (0, 0, 0, 0)
    return (min(xs), max(xs), min(ys), max(ys))

def sheet_refs(text):
    """(sheet ...) blocks of a schematic -> [(sheet_symbol_uuid, sheetfile)].
    The round-4 hierarchical projects reference leaves this way; a flat
    schematic returns []."""
    out = []
    for tag, sheet in iter_children(text.strip()):
        if tag != "sheet":
            continue
        u = re.search(r'\(uuid\s+"?([0-9a-fA-F-]{36})"?\)', sheet)
        f = prop_value(sheet, "Sheetfile")
        if u and f:
            out.append((u.group(1), f))
    return out


def expected_paths_for_dir(paths):
    """Hierarchy-aware instance-path expectations for one board directory.

    KiCad symbol instances carry the SHEET-INSTANCE chain: '/<root sch uuid>'
    for symbols in the root file, '/<root uuid>/<sheet symbol uuid>' one
    level down, and so on (calibrated against the committed hub-standard
    sch/pcb pair and the generated hub-enterprise 2-level tree). Returns
    {abspath: set(valid instance paths)}; a file outside any hierarchy maps
    to its legacy flat expectation '/<own uuid>'."""
    info = {}
    for p in paths:
        t = open(p, encoding="utf-8").read()
        top = re.search(r'\(uuid\s+"?([0-9a-fA-F-]{36})"?\)', t)
        info[p] = (top.group(1) if top else "", sheet_refs(t))
    referenced = {os.path.join(os.path.dirname(p), f)
                  for p, (_u, refs) in info.items() for _su, f in refs}
    expected = {}
    frontier = []
    for p, (u, _refs) in info.items():
        if p not in referenced:                    # a root (flat or hier)
            expected.setdefault(p, set()).add("/" + u)
            frontier.append((p, "/" + u, {p}))
    while frontier:
        parent, ppath, seen = frontier.pop()
        for su, f in info[parent][1]:
            child = os.path.join(os.path.dirname(parent), f)
            if child not in info:
                continue
            if child in seen:
                raise ValueError(f"recursive sheet reference: {child}")
            cpath = ppath + "/" + su
            if cpath not in expected.get(child, set()):
                expected.setdefault(child, set()).add(cpath)
                frontier.append((child, cpath, seen | {child}))
    return expected


def audit(path, want_paths=None):
    s = open(path, encoding="utf-8").read()
    # --- KiCad structural invariants (a violation here is what crashes the GUI
    #     on save, even though ERC/connectivity look fine) ---
    top = re.search(r'\(uuid\s+"?([0-9a-fA-F-]{36})"?\)', s)
    top_uuid = top.group(1) if top else None
    bare_uuid = re.findall(r'\(uuid\s+[0-9a-fA-F][0-9a-fA-F-]{35}\s*\)', s)  # unquoted
    inst = re.findall(r'\(project "([^"]*)"\s*\(path "([^"]+)"\s*\(reference "([^"]+)"', s)
    ok_paths = want_paths if want_paths else {"/" + (top_uuid or "")}
    inst_bad = [(proj, p, ref) for (proj, p, ref) in inst
                if p not in ok_paths or proj == ""]
    # Every instantiated symbol must have its definition cached in the sheet's
    # (lib_symbols ...) block. A missing one renders as a "??" placeholder box in
    # eeschema (pins/graphics absent), even though connectivity/instances look ok.
    placed = list(iter_children(s.strip()))
    embedded = {}
    for tag, lib in placed:
        if tag == 'lib_symbols':
            for kind, block in iter_children(lib):
                if kind == 'symbol':
                    key = first_string(block)
                    if key in embedded:
                        return None, [f"duplicate cached symbol: {key}"]
                    embedded[key] = block
    missing_lib_symbol = []
    pin_pts = set()
    boxes = []
    body_boxes = []
    for tag, tail in placed:
        if tag != 'symbol':
            continue
        fields = dict(iter_children(tail))
        libid = first_string(fields['lib_id'])
        if libid not in embedded:
            missing_lib_symbol.append(libid)
            continue
        ox, oy, rot = map(float, fields['at'][3:-1].split())
        blk = "\n".join(symbol_geometry(embedded[libid], tail))
        ca, sa = math.cos(math.radians(rot)), math.sin(math.radians(rot))
        # Hand layouts rotate/mirror symbols, so transform every local coord
        # (pins AND extents) by mirror-then-rotate, not just the pins.
        mir = re.search(r'\(mirror (\w+)\)', tail)
        mir = mir.group(1) if mir else None
        def place(lx, ly):
            if mir == 'y': lx = -lx
            elif mir == 'x': ly = -ly
            return (R(ox + (lx*ca - ly*sa)), R(oy - (lx*sa + ly*ca)))
        def abox(ext):                      # rotate the 4 corners -> AA bbox
            x0, x1, y0, y1 = ext
            pts = [place(x0, y0), place(x1, y0), place(x0, y1), place(x1, y1)]
            xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
            return (min(xs), max(xs), min(ys), max(ys))
        for lx, ly in pins(blk):
            pin_pts.add(place(lx, ly))
        if libid.partition(":")[0] in ("power", "cec-power"):
            continue
        ref = prop_value(tail, "Reference")
        bx = abox(sym_extent(blk))
        boxes.append((ref or "?", bx[0], bx[1], bx[2], bx[3]))
        bb = sym_body_box(blk)
        if bb:
            body_boxes.append(abox(bb))
    wends = []
    segs = []
    labels, hier_pts, sheet_pin_pts, ncs, junctions = [], [], [], [], []
    anchors = dict(label=labels, global_label=hier_pts, hierarchical_label=hier_pts,
                   no_connect=ncs, junction=junctions)

    def anchor(block):
        at = dict(iter_children(block))['at']
        return tuple(R(float(v)) for v in at[3:-1].split()[:2])

    for tag, item in placed:
        if tag == 'wire':
            pts = dict(iter_children(item))['pts']
            start, end = [tuple(R(float(v)) for v in xy[3:-1].split())
                          for t, xy in iter_children(pts) if t == 'xy']
            wends.extend((start, end))
            segs.append((*start, *end))
        elif tag in anchors:
            anchors[tag].append(anchor(item))
        elif tag == 'sheet':
            sheet_pin_pts.extend(anchor(p) for t, p in iter_children(item) if t == 'pin')
    wc = Counter(wends); lset = set(labels) | set(hier_pts) | set(sheet_pin_pts)
    through = {p for p in junctions if any(on_interior(p, seg) for seg in segs)}
    overlaps = []
    for i in range(len(boxes)):
        for j in range(i+1, len(boxes)):
            a, b = boxes[i], boxes[j]
            # <= so edge-adjacent boxes (0-area touch, normal in dense hand
            # layouts) aren't flagged; only real positive-area overlap counts.
            if not (a[2] <= b[1] or b[2] <= a[1] or a[4] <= b[3] or b[4] <= a[3]):
                overlaps.append(f"{a[0]}&{b[0]}")
    wire_through_body = [seg for seg in segs
                         if any(seg_hits_box(*seg, b) for b in body_boxes)]
    res = {
        "no_connect_dangling": [p for p in ncs if p not in pin_pts],
        "label_dangling": [p for p in labels if p not in wc and p not in pin_pts
                           and not any(on_interior(p, seg) for seg in segs)],
        "unconnected_wire_endpoint": [p for p in wends if p not in pin_pts and p not in lset and wc[p] < 2
                                       and p not in through],
        "endpoint_off_grid": [p for p in (wends+labels+ncs+junctions) if not ongrid(*p)],
        "symbol_overlap": overlaps,
        "wire_through_body": wire_through_body,
        "instance_path_mismatch": inst_bad,   # crashes KiCad on save
        "bare_uuid": bare_uuid,               # KiCad 10 writes UUIDs quoted
        "missing_lib_symbol": missing_lib_symbol,  # renders as "??" in eeschema
    }
    return res, []

def main(argv):
    targets = argv[1:] or (sorted(glob.glob(f"{ROOT}/hubs/*/*.kicad_sch")) +
                           sorted(glob.glob(f"{ROOT}/modules/*/*.kicad_sch")))
    # hierarchy-aware instance-path expectations, resolved per board directory
    by_dir = {}
    for p in targets:
        by_dir.setdefault(os.path.dirname(os.path.abspath(p)), []).append(
            os.path.abspath(p))
    expected = {}
    for d, ps in by_dir.items():
        # include non-target siblings so roots are identified correctly even
        # when a single file is audited in isolation
        allps = sorted(set(ps) | set(glob.glob(os.path.join(d, "*.kicad_sch"))))
        expected.update(expected_paths_for_dir(allps))
    status = 0
    for path in targets:
        res, errs = audit(path, want_paths=expected.get(os.path.abspath(path)))
        name = os.path.relpath(path, ROOT)
        if errs:
            print(f"FAIL {name}: {errs}"); status = 1; continue
        bad = {k: len(v) for k, v in res.items() if v}
        if bad:
            print(f"FAIL {name}: {bad}")
            for k, v in res.items():
                for p in v[:4]:
                    print(f"      {k} @ {p}")
            status = 1
        else:
            print(f"ok   {name}  (pins/labels/wires/no-connects connected, on-grid)")
    return status

if __name__ == "__main__":
    sys.exit(main(sys.argv))
