"""Allocate tangent tuning folds in rectangular bus corridors and verify the saved native result."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

import numpy as np
import pcbnew as pcb
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix
from shapely import STRtree
from shapely.geometry import LineString, box

from cec_bga_breakout import LocalCopper
from cec_hf_channel import FilledPlane, native_line
from cec_hf_pair_geometry import fold_choices
from cec_timed_copper import export, native


@dataclass
class Choice:
    channel: str
    uid: str
    corridor: str
    layer: str
    net: str
    shift: float
    footprint: object
    records: list
    area: float
    count: int


class Extent:
    def __init__(self, board):
        self.board = board

    def GetBoundingBox(self, *_):
        return self.board.GetBoardEdgesBoundingBox()

    def GetLayer(self):
        return pcb.F_Cu

    def Pads(self):
        return ()


def intersect_targets(profile, before):
    refs = {g["reference"] for g in profile["groups"]}
    rows = defaultdict(list)
    for r in before["comparisons"]:
        rows[r["member"]].append(r)
    bounds, skipped = {}, {}
    for name, constraints in rows.items():
        channel = profile["channels"][name]
        if all(r["status"] == "within" for r in constraints):
            continue
        if name in refs or len(channel["legs"]) != 1:
            skipped[name] = "paired conductor or shared reference held fixed"
        elif any(r["status"] == "unresolved" for r in constraints):
            skipped[name] = "a declared path is unresolved"
        else:
            lo = max(r["required_relative_shift_ps"][0] for r in constraints)
            hi = min(r["required_relative_shift_ps"][1] for r in constraints)
            low, high = channel.get("shift_ps", [0, 0])
            a, b = max(0, lo, low), min(hi, high)
            if a <= b and b > 0:
                bounds[name] = (a, b)
            else:
                skipped[name] = (
                    "requires shortening, reference movement, or a wider editable interval"
                )
    return bounds, skipped


def shape_record(layer, width, kind, points):
    return dict(
        type=kind,
        width=width,
        layer=layer,
        points=[[round(x * 1e6), round(y * 1e6)] for x, y in points],
    )


def options_for_segment(native_board, field, refplanes, track, name, bounds, corridor):
    """Replace a subspan, retaining the original width, foil, entry and exit tangents."""
    board = native_board.board
    n, ly = track.GetNetname(), track.GetLayerName()
    rate, width = native_board.rate(n, ly), track.GetWidth() / 1e6
    intended = native_board.widths[native_board.key(n, ly)]
    if intended is None or abs(width - intended) > 0.0005:
        return
    uid = track.m_Uuid.AsString()
    a, z = [np.array([v.x, v.y]) / 1e6 for v in (track.GetStart(), track.GetEnd())]
    span_total = np.linalg.norm(z - a)
    direction = (z - a) / span_total
    normal = np.array([-direction[1], direction[0]])
    lo, hi = bounds
    mid = (lo + hi) / 2
    margin = max(width * 2.5, corridor["clearance_mm"] + width + 0.05)
    region = box(*corridor["bounds_mm"])
    foil = board.GetLayerID(ly)
    radius = width / 2
    for span in sorted(corridor["spans_mm"], reverse=True):
        free = span_total - 2 * margin - span
        if free < 0:
            continue
        for shift in dict.fromkeys((mid, min(hi, lo + 0.08))):
            if shift <= 1e-6:
                continue
            forms = fold_choices(
                [span],
                shift / rate,
                width,
                corridor["min_fold_edge_gap_mm"],
                corridor["max_amplitude_mm"],
                corridor["min_radius_mm"],
                corridor.get("max_periods", 2),
            )
            for form in forms:
                for frac in (0.5, 0.0, 1.0, 0.25, 0.75):
                    start = a + direction * (margin + frac * free)
                    finish = start + direction * span
                    for side in corridor.get("sides", [-1, 1]):
                        records, points = [], []
                        for p in form["primitives"]:
                            coords = [
                                start + x * direction + side * y * normal for x, y in p["points"]
                            ]
                            rec = shape_record(
                                ly, track.GetWidth(), "line" if p["kind"] == "L" else "arc", coords
                            )
                            shape = native_line(native(board, n, rec), pcb, 0.0005)
                            points.extend(list(shape.coords)[1:] if points else list(shape.coords))
                            records.append(rec)
                        center = LineString(points)
                        copper = center.buffer(radius + 0.001, quad_segs=12)
                        if not region.covers(copper) or not field.material.covers(
                            copper.buffer(field.edge)
                        ):
                            continue
                        if field.blocker(n, center, radius, "track", foil, {uid}, ()):
                            continue
                        # Old same-net neighbors, including terminating vias, can create a short parallel path.
                        clearance = max(field.copper, corridor["clearance_mm"])
                        if any(
                            o.uid != uid
                            and o.kind == "copper"
                            and o.layer == foil
                            and o.shape.distance(center)
                            < radius + max(clearance, o.clearance) + 0.001
                            for o in field.nearby(center, radius + clearance + 0.002)
                        ):
                            continue
                        if any(p.missing(center) for p in refplanes):
                            continue
                        records.insert(0, shape_record(ly, track.GetWidth(), "line", [a, start]))
                        records.append(shape_record(ly, track.GetWidth(), "line", [finish, z]))
                        yield Choice(
                            name,
                            uid,
                            corridor["name"],
                            ly,
                            n,
                            shift,
                            copper.buffer(clearance / 2 + 0.001),
                            records,
                            form["envelope_area_mm2"],
                            1,
                        )


def choose(options):
    """Maximum number of newly passing comparisons, then the smallest reserved copper area."""
    if not options:
        return []
    channels, layers = defaultdict(list), defaultdict(list)
    for i, o in enumerate(options):
        channels[o.channel].append(i)
        layers[o.layer].append(i)
    groups = list(channels.values())
    for ids in layers.values():
        shapes = [options[i].footprint for i in ids]
        xs, ys = STRtree(shapes).query(shapes, predicate="intersects")
        groups.extend(
            [ids[x], ids[y]]
            for x, y in zip(xs, ys)
            if x < y and options[ids[x]].channel != options[ids[y]].channel
        )
    rr = [r for r, js in enumerate(groups) for _ in js]
    cols = [j for js in groups for j in js]
    matrix = coo_matrix((np.ones(len(rr)), (rr, cols)), shape=(len(groups), len(options))).tocsr()
    priority = 1 + sum(max(options[i].area for i in ids) for ids in channels.values())
    cost = [o.area - priority * o.count for o in options]
    sol = milp(
        cost,
        integrality=np.ones(len(options)),
        bounds=Bounds(0, 1),
        constraints=LinearConstraint(matrix, -np.inf, 1),
    )
    if not sol.success:
        raise ValueError(f"Corridor assignment failed: {sol.message}")
    return [o for o, yes in zip(options, sol.x) if yes > 0.5]


def expand_corridors(cfg, profile):
    """Expand row-major rectangular arrays, translating optional per-cell channel/group assignments."""
    result = [dict(c) for c in cfg.get("corridors", [])]
    groups = {g["name"]: g["members"] for g in profile["groups"]}
    for array in cfg.get("arrays", []):
        rows, cols = array["rows"], array["columns"]
        if any(type(v) is not int or v < 1 for v in (rows, cols)):
            raise ValueError("Array row and column counts must be positive integers")
        ox, oy = array["origin_mm"]
        w, h = array["cell_size_mm"]
        dr, dc = array["row_step_mm"], array["column_step_mm"]
        if (
            min(w, h) <= 0
            or len(dr) != 2
            or len(dc) != 2
            or not all(math.isfinite(v) for v in (ox, oy, w, h, *dr, *dc))
        ):
            raise ValueError("Invalid array dimensions or pitches")
        cells = array.get("cells")
        if cells is not None and len(cells) != rows * cols:
            raise ValueError("Provide one row-major assignment per cell")
        rects = []
        for i in range(rows):
            for j in range(cols):
                x, y = ox + i * dr[0] + j * dc[0], oy + i * dr[1] + j * dc[1]
                bounds = [x, y, x + w, y + h]
                rects.append(box(*bounds))
                item = dict(array["template"], name=f"{array['name']}[{i},{j}]", bounds_mm=bounds)
                if cells is not None:
                    cell = cells[i * cols + j]
                    if set(cell) - {"channels", "groups"}:
                        raise ValueError("A cell assignment accepts only channels and groups")
                    item.pop("channels", None)
                    item.pop("groups", None)
                    item.update(cell)
                result.append(item)
        xs, ys = STRtree(rects).query(rects, predicate="intersects")
        if any(x < y and rects[x].intersection(rects[y]).area > 1e-10 for x, y in zip(xs, ys)):
            raise ValueError(f"Overlapping cell interiors in array {array['name']}")
    for region in result:
        selected = list(region.get("channels", ()))
        for name in region.get("groups", ()):
            if name not in groups:
                raise ValueError(f"Unknown group {name}")
            selected.extend(m if isinstance(m, str) else m["channel"] for m in groups[name])
        region["channels"] = list(dict.fromkeys(selected))
        if not selected:
            raise ValueError(f"No channels or groups selected for {region['name']}")
    if len({r["name"] for r in result}) != len(result):
        raise ValueError("Give every expanded corridor a unique name")
    return result


def enumerate_choices(native_board, profile, before, traces, cfg, bounds):
    b = native_board.board
    corridors = expand_corridors(cfg, profile)
    if cfg.get("format") != "cec-bus-corridors-1" or not corridors:
        raise ValueError("Supply a cec-bus-corridors-1 file with at least one corridor")
    field = LocalCopper(
        b, Extent(b), dict(reach_mm=0, diameter_mm=0.45, drill_mm=0.25), Path(cfg["_board"])
    )
    options, planes = [], {}
    for r in corridors:
        if len(r["bounds_mm"]) != 4 or not all(math.isfinite(x) for x in r["bounds_mm"]):
            raise ValueError("Expected rectangular corridor bounds in mm")
        x0, y0, x1, y1 = r["bounds_mm"]
        if x1 <= x0 or y1 <= y0:
            raise ValueError("Empty corridor bounds")
        if (
            not r["spans_mm"]
            or min(
                [
                    r["clearance_mm"],
                    r["min_radius_mm"],
                    r["max_amplitude_mm"],
                    r["min_fold_edge_gap_mm"],
                    *r["spans_mm"],
                ]
            )
            <= 0
        ):
            raise ValueError("Use positive corridor dimensions, clearance and bend limits")
        if not set(r.get("sides", [-1, 1])) <= {-1, 1} or not r.get("sides", [-1, 1]):
            raise ValueError("Corridor sides must be -1 or 1")
        region = box(x0, y0, x1, y1)
        if r["layer"] not in native_board.layers:
            raise ValueError("Unknown corridor layer " + r["layer"])
        refs = r["reference_layers"]
        if not refs or r["layer"] in refs or not set(refs) <= set(native_board.layers):
            raise ValueError("Supply one or more distinct adjacent reference foils")
        for ly in refs:
            key = ly, r["reference_net"]
            if key not in planes:
                planes[key] = FilledPlane(b, ly, r["reference_net"], pcb)
        refplanes = [planes[ly, r["reference_net"]] for ly in refs]
        for name in r["channels"]:
            if name not in profile["channels"]:
                raise ValueError(f"Unknown corridor channel {name}")
            if name not in bounds:
                continue
            selections = []
            tracks = (native_board.tracks[uid] for uid in dict.fromkeys(traces[name][0]))
            straight = sorted(
                (t for t in tracks if type(t) is pcb.PCB_TRACK and t.GetLayerName() == r["layer"]),
                key=lambda t: (-t.GetLength(), t.m_Uuid.AsString()),
            )
            cap = r.get("choices_per_channel", 12)
            if not isinstance(cap, int) or cap < 1:
                raise ValueError("choices_per_channel must be a positive integer")
            for t in straight:
                if t.IsLocked() or not region.intersects(native_line(t, pcb)):
                    continue
                for opt in options_for_segment(
                    native_board, field, refplanes, t, name, bounds[name], r
                ):
                    opt.count = sum(
                        row["status"] == "exceeds" and row["member"] == name
                        for row in before["comparisons"]
                    )
                    selections.append(opt)
                    if len(selections) >= cap:
                        break
                if len(selections) >= cap:
                    break
            options.extend(selections)
    return options


def allocate(
    source, profile, sections, corridors_path, dest, before, native_board, traces, run_drc=False
):
    from cec_bus_timing import analyze, json_out

    config = json.loads(corridors_path.read_text())
    if config.get("source_sha256") and config["source_sha256"] != before["native_sha256"]:
        raise ValueError("Corridor map was made for a different board")
    if dest.exists():
        raise FileExistsError(f"Choose a new output directory: {dest}")
    cfg = dict(config, _board=str(source))
    bounds, skipped = intersect_targets(profile, before)
    choices = enumerate_choices(native_board, profile, before, traces, cfg, bounds)
    selected = choose(choices)
    b = native_board.board
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        stage = Path(folder) / "result"
        stage.mkdir()
        out = stage / source.name
        receipts = []
        for c in selected:
            b.Remove(native_board.tracks[c.uid])
            for rec in c.records:
                b.Add(native(b, c.net, rec))
            receipts.append(
                dict(
                    channel=c.channel,
                    net=c.net,
                    layer=c.layer,
                    added_ps=c.shift,
                    source_uuid=c.uid,
                    corridor=c.corridor,
                    envelope_area_mm2=c.area,
                )
            )
        if selected:
            pcb.ZONE_FILLER(b).Fill(b.Zones())
            pcb.SaveBoard(str(out.resolve()), b)
        else:
            shutil.copyfile(source, out)
        for ext in (".kicad_pro", ".kicad_dru"):
            src = source.with_suffix(ext)
            if src.is_file():
                shutil.copyfile(src, out.with_suffix(ext))
        after, saved, _ = analyze(out, profile, sections)
        # Recheck each altered arc against the ground fill on the reloaded candidate.
        planes = {}
        regions = {r["name"]: r for r in expand_corridors(config, profile)}
        for choice in selected:
            r = regions[choice.corridor]
            for ly in r["reference_layers"]:
                key = ly, r["reference_net"]
                if key not in planes:
                    planes[key] = FilledPlane(saved.board, *key, pcb)
                for rec in choice.records[1:-1]:
                    primitive = native(saved.board, choice.net, rec)
                    if planes[key].missing(native_line(primitive, pcb, 0.0005)):
                        raise ValueError(
                            f"Refilled reference discontinuity on {choice.net} above {ly}"
                        )
        from cec_bus_verification import drc_in_stage

        drc_summary = drc_in_stage(source, stage, out) if run_drc else None

        edited = {c.channel for c in selected}
        for old, new in zip(before["comparisons"], after["comparisons"], strict=True):
            if (old["status"] == "within" or old["member"] in edited) and new["status"] != "within":
                raise ValueError(
                    f"Saved candidate misses the promised socket window on {old['member']}"
                )
        for name, old in before["channels"].items():
            if old["status"] == "ok" and after["channels"][name]["status"] != "ok":
                raise ValueError(f"Saved candidate lost its native path on {name}")
        if selected:
            regex = "|".join(re.escape(c.net) for c in selected)
            export(source, out, stage / "copper-patch.json", regex)
        after.update(
            profile_sha256=before["profile_sha256"], sections_sha256=before["sections_sha256"]
        )
        json_out(stage / "after.json", after)
        json_out(
            stage / "allocation.json",
            dict(
                format="cec-bus-allocation-1",
                source_sha256=before["native_sha256"],
                native_sha256=after["native_sha256"],
                corridors_sha256=sha256(corridors_path.read_bytes()).hexdigest(),
                before_counts=before["counts"],
                after_counts=after["counts"],
                self_coupling=after["self_coupling"],
                release_authority=False,
                native_drc=drc_summary,
                selected=receipts,
                skipped=skipped,
                legal_options_by_channel=dict(Counter(o.channel for o in choices)),
                uncovered_additions=[k for k in bounds if k not in edited],
            ),
        )
        out.with_suffix(".kicad_prl").unlink(missing_ok=True)
        os.replace(stage, dest)
