#!/usr/bin/env python3
"""Find long diagonal trunks on explicitly selected low-speed KiCad nets."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from shapely import STRtree
from shapely.affinity import scale
from shapely.geometry import LineString, Point, box

from cec_assembly_envelope import polygon_from_native
from cec_copper_echo import _parse
from cec_drill_margin import Geometry, _read_foil
from cec_fab_native_geometry import MM, _identity


PROTECTED_NAME = re.compile(
    r"(?:^|[/_.-])(?:DDR\w*|SDRAM\w*|PCIE\w*|PEX\w*|SATA\w*|SFP\w*|ETH\w*|"
    r"HDMI\w*|MIPI\w*|LVDS\w*|SERDES\w*|GTX\w*|MGT\w*|RF\d*|DQS\w*|DQ\d+|"
    r"REFCLK\w*|CLK\w*|CLOCK\w*|TCK\w*|STROBE\w*|QSPI\w*|SPI\w*|I2S\w*|"
    r"ADC\w*|DAC\w*|VCC\w*|VDD\w*|VSS\w*|VIN\w*|VBUS\w*|PGND\w*|GND\w*|"
    r"VBAT\w*|VOUT\w*|VTT\w*|VREF\w*|VOS\w*|IREF\w*|SENSE\w*|KELVIN\w*|"
    r"FB\w*|SW\w*|PHASE\w*|DCI\w*|PHY\w*|PWR\w*|SNUB\w*|"
    r"\d+V\d*|V\d+P\d+|USB_(?:D[PM]|TX[PN]|RX[PN]|[XD][IO][NU]T?)|"
    r"(?:AUX|HOST)_(?:TX|RX)\w*)(?:$|[/_.-])", re.IGNORECASE,
)
PROTECTED_CLASS = re.compile(
    r"DDR|SDRAM|PCIE|USB|SATA|ETH|LVDS|DIFF|SERDES|IMPEDANCE|MATCH|TIMED|"
    r"(?:^|\W)(?:HF|RF|POWER|CLOCK)(?:$|\W)|(?:single|se|z)[_ -]?\d+",
    re.IGNORECASE,
)
PROTECTED_GROUP = re.compile(r"timing|timed|tun(?:ed|ing)|match|diff|impedance|clock|\bRF\b", re.I)
LENGTH_TOKEN = re.compile(r"(\d+(?:\.\d*)?|\.\d+)(mm|mil|in|um|nm)", re.I)
CLEARANCE_FIELDS = {"clearance", "hole_clearance", "edge_clearance", "physical_clearance", "physical_hole_clearance"}


def _point(value):
    return value.x, value.y


def _uid(item):
    return item.m_Uuid.AsString()


def _sha(path):
    return sha256(path.read_bytes()).hexdigest()


def _mm_points(points):
    return [[round(x / MM, 6), round(y / MM, 6)] for x, y in points]


def _values(data, key):
    values = data.get(key, [])
    if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
        raise ValueError(f"{key} must be a list of nonempty strings")
    return values


def _profile(data):
    def number(name, default, minimum=0.0):
        value = data.get(name, default)
        if type(value) not in (int, float) or not math.isfinite(value) or value < minimum:
            raise ValueError(f"{name} must be finite and at least {minimum}")
        return value

    names = set(_values(data, "net_names"))
    classes = set(_values(data, "net_classes"))
    patterns = [re.compile(value) for value in _values(data, "net_patterns")]
    if not (names or classes or patterns):
        raise ValueError("Supply explicit low-speed net_names, net_patterns or net_classes")
    if classes & {"Default", ""}:
        raise ValueError("Default nets require explicit names or patterns")
    numbers = dict(
        min_trunk_mm=number("min_trunk_mm", 2.0, 0.01),
        max_added_mm=number("max_added_mm", 1.0),
        max_added_fraction=number("max_added_fraction", 0.20),
        retained_lead_mm=number("retained_lead_mm", 0.30, 0.01),
        chamfer_mm=number("chamfer_mm", 0.25, 0.01),
        clearance_mm=number("clearance_mm", 0.15),
        via_hole_clearance_mm=number("via_hole_clearance_mm", 0.20),
        pth_hole_clearance_mm=number("pth_hole_clearance_mm", 0.30),
        edge_clearance_mm=number("edge_clearance_mm", 0.25),
    )
    return names, classes, patterns, [re.compile(s) for s in _values(data, "protected_patterns")], numbers


def _rule_minima(path):
    if not path.is_file():
        return {}, []
    tokens = re.findall(r'"(?:[^"\\]|\\.)*"|#[^\r\n]*|[()]|[^\s()#]+', path.read_text(encoding="utf-8"))
    pending = [_parse(["(", "rules", *(t for t in tokens if not t.startswith("#")), ")"])]
    minima, unsupported = defaultdict(float), []
    while pending:
        row = pending.pop()
        if len(row) > 2 and row[0] == "constraint" and isinstance(row[1], str) and row[1] in CLEARANCE_FIELDS:
            for part in row[2:]:
                if not isinstance(part, list) or not part or part[0] != "min":
                    continue
                match = LENGTH_TOKEN.fullmatch(part[1]) if len(part) == 2 and isinstance(part[1], str) else None
                if match:
                    unit = {"mm": 1, "mil": .0254, "in": 25.4, "um": .001, "nm": 1e-6}[match[2].lower()]
                    minima[row[1]] = max(minima[row[1]], float(match[1]) * unit)
                else:
                    unsupported.append(repr(part))
        pending.extend(p for p in row if isinstance(p, list))
    return dict(minima), unsupported


@dataclass(frozen=True)
class Run:
    tracks: tuple
    points: tuple


def _runs(items):
    straight = {i for i, t in enumerate(items) if t.GetClass() == "PCB_TRACK"}
    ends, at = {}, defaultdict(list)
    for i, track in enumerate(items):
        pair = _point(track.GetStart()), _point(track.GetEnd())
        ends[i] = pair
        for point in set(pair):
            at[track.GetLayer(), point].append(i)
    seen = set()
    for i in sorted(straight):
        if i in seen:
            continue
        track = items[i]
        layer, width = track.GetLayer(), track.GetWidth()
        a, b = ends[i]
        seen.add(i)
        if min(abs(a[0] - b[0]), abs(a[1] - b[1])) <= 2:
            continue
        run = [i]
        points = [a, b]
        for side in (0, -1):
            while len(at[layer, points[side]]) == 2:
                here = points[side]
                before = points[1 if side == 0 else -2]
                options = [j for j in at[layer, here] if j in straight and j not in seen]
                if len(options) != 1 or items[options[0]].GetWidth() != width:
                    break
                next_i = options[0]
                q = ends[next_i][ends[next_i][0] == here]
                u, v = (here[0] - before[0], here[1] - before[1]), (q[0] - here[0], q[1] - here[1])
                if u[0] * v[0] + u[1] * v[1] <= 0 or abs(u[0] * v[1] - u[1] * v[0]) > math.hypot(*u) * 2:
                    break
                seen.add(next_i)
                run.insert(0 if side == 0 else len(run), next_i)
                points.insert(0 if side == 0 else len(points), q)
        yield Run(tuple(items[j] for j in run), tuple(points))


def _alternatives(start, end, lead, chamfer):
    length = math.dist(start, end)
    if length <= 2 * lead:
        return
    dx, dy = (end[0] - start[0]) / length, (end[1] - start[1]) / length
    a = round(start[0] + dx * lead), round(start[1] + dy * lead)
    b = round(end[0] - dx * lead), round(end[1] - dy * lead)
    sx, sy = (1 if b[0] > a[0] else -1), (1 if b[1] > a[1] else -1)
    cut = min(round(chamfer), abs(b[0] - a[0]) // 3, abs(b[1] - a[1]) // 3)
    if cut <= 0:
        return
    yield (start, a, (b[0] - sx * cut, a[1]), (b[0], a[1] + sy * cut), b, end)
    yield (start, a, (a[0], b[1] - sy * cut), (a[0] + sx * cut, b[1]), b, end)


def _branch_witness(code, ids, original, new, radius, index):
    def get_bounds(line):
        lx, ly, hx, hy = line.bounds
        return box(lx - radius, ly - radius, hx + radius, hy + radius)

    for shape in (original, new):
        for i in index[0].query(get_bounds(shape)):
            foil, _, rule = index[1][i]
            if rule != "copper" or foil.net_code != code or foil.identity["uuid"] in ids:
                continue
            if foil.gap(Geometry({}, shape, code, radius_nm=radius)) <= foil.error_nm + 10:
                return foil.identity["uuid"]
    return None


def _foil_index(layer, items, k):
    geometries = []
    for item in items:
        item_layer = item.IsOnLayer(layer)
        if isinstance(item, k.PCB_VIA) or isinstance(item, k.PAD) and item.HasHole():
            # Drill geometry applies even under a removed annulus or NPTH.
            if not isinstance(item, k.PCB_VIA) or item_layer:
                h = item.GetEffectiveHoleShape()
                if h.Type() != k.SH_SEGMENT or h.GetWidth() <= 0:
                    bounds = item.GetBoundingBox()
                    rect = box(bounds.GetLeft(), bounds.GetTop(), bounds.GetRight(), bounds.GetBottom())
                    geometries.append((Geometry(_identity(item), rect, 0), "unsupported_drill", "area"))
                    continue
                axis = h.GetSeg()
                start, end = _point(axis.A), _point(axis.B)
                points = Point(start) if start == end else LineString((start, end))
                is_pth = isinstance(item, k.PAD) and item.GetAttribute() == k.PAD_ATTRIB_PTH
                geometries.append((Geometry(_identity(item), points, 0, h.GetWidth() / 2),
                                   "pth_hole" if is_pth else "via_hole", "hole"))
        if not item_layer:
            continue
        if isinstance(item, (k.PAD, k.PCB_VIA)) and not item.FlashLayer(layer):
            continue
        if isinstance(item, k.ZONE) and (item.GetIsRuleArea() or item.NeedRefill() or not item.IsFilled()):
            if item.GetIsRuleArea() and not item.GetDoNotAllowTracks():
                continue
            poly = item.Outline()
            bounds = poly.BBox()
            rect = box(bounds.GetLeft(), bounds.GetTop(), bounds.GetRight(), bounds.GetBottom())
            witness = Geometry(_identity(item), rect, 0, native_polygon=poly)
            geometries.append((witness, "keepout" if item.GetIsRuleArea() else "stale_fill", "area"))
        else:
            geometries.extend((foil, "copper", "copper") for foil in _read_foil(item, layer, k))
    return STRtree([geometry.bounds() for geometry, _, _ in geometries]), geometries


def _clearance(polyline, old_middle, code, width, ids, index, outline, floors, unknown):
    if unknown:
        return {"reason": "unsupported_clearance_rule", "rules": unknown}
    radius = width / 2
    legs = [LineString((a, b)) for a, b in zip(polyline[1:-2], polyline[2:-1])]
    middle = LineString(polyline[1:-1])
    branch = _branch_witness(code, ids, old_middle, middle, radius, index)
    if branch:
        return {"reason": "same_net_contact_in_changed_section", "obstacle_uuid": branch}
    if not outline.covers(middle.buffer(radius + floors["edge"] * MM + 10)):
        return {"reason": "edge_clearance"}
    clearance = math.inf
    for leg in legs:
        proposed = Geometry({}, leg, code, radius_nm=radius)
        for i in index[0].query(proposed.bounds(max(floors.values()) * MM + 100)):
            foil, family, kind = index[1][i]
            if kind == "copper" and foil.net_code == code:
                continue
            if kind == "area":
                if proposed.gap(foil) <= 10:
                    return {"reason": family, "obstacle_uuid": foil.identity["uuid"]}
                continue
            gap = (proposed.gap(foil) - foil.error_nm - 10) / MM
            if gap < floors[family]:
                return {"reason": family + "_clearance", "gap_mm": round(gap, 6),
                        "required_mm": floors[family], "obstacle_uuid": foil.identity["uuid"]}
            clearance = min(clearance, gap - floors[family])
    return {"minimum_screened_clearance_margin_mm": round(clearance, 6) if math.isfinite(clearance) else None}


def _pair_partner(net, names):
    for a, b in (("_P", "_N"), ("+", "-"), ("_POS", "_NEG"), ("_DP", "_DM")):
        for suffix, other in ((a, b), (b, a)):
            if net.upper().endswith(suffix) and net[:-len(suffix)].upper() + other in names:
                return True
    return False


def audit(path, data):
    import pcbnew as k
    from cec_swig_guard import pin

    pin()
    path = Path(path).resolve()
    hashes = {file.name: _sha(file) for file in (path, path.with_suffix(".kicad_pro"), path.with_suffix(".kicad_dru")) if file.is_file()}
    names, classes, patterns, exclusions, p = _profile(data)
    board = k.LoadBoard(str(path))
    if not board:
        raise ValueError("Could not read native KiCad board")
    settings = board.GetDesignSettings()
    project_file = path.with_suffix(".kicad_pro")
    project = json.loads(project_file.read_text(encoding="utf-8")) if project_file.is_file() else {}
    project_rules = project.get("board", {}).get("design_settings", {}).get("rules", {})
    custom, unknown = _rule_minima(path.with_suffix(".kicad_dru"))
    class_clearance = max((row.get("clearance", 0) for row in project.get("net_settings", {}).get("classes", [])), default=0.)
    hole = max(project_rules.get("min_hole_clearance", 0), custom.get("hole_clearance", 0),
               custom.get("physical_hole_clearance", 0))
    floors = {
        "copper": max(p["clearance_mm"], settings.m_MinClearance / MM, class_clearance,
                      custom.get("clearance", 0), custom.get("physical_clearance", 0)),
        "via_hole": max(p["via_hole_clearance_mm"], hole),
        "pth_hole": max(p["pth_hole_clearance_mm"], hole),
        "edge": max(p["edge_clearance_mm"], project_rules.get("min_copper_edge_clearance", 0), custom.get("edge_clearance", 0)),
    }
    outline = k.SHAPE_POLY_SET()
    has_outline = board.GetBoardPolygonOutlines(outline, False)
    boundary = scale(polygon_from_native(outline), MM, MM, origin=(0, 0)) if has_outline else None
    if boundary is None or boundary.is_empty or not boundary.is_valid:
        unknown.append("board_outline_unavailable")

    tracks, pads = list(board.GetTracks()), list(board.GetPads())
    footprints = list(board.GetFootprints())
    zones = [*board.Zones(), *(z for fp in footprints for z in fp.Zones())]
    graphics = [*board.GetDrawings(), *(item for fp in footprints for item in fp.GraphicalItems())]
    geometries = [*tracks, *pads, *zones, *graphics]
    per_net, all_names = defaultdict(list), {str(name).upper() for name in board.GetNetsByName()}
    for track in tracks:
        if not isinstance(track, k.PCB_VIA):
            per_net[track.GetNetname()].append(track)
    cap_pads = defaultdict(list)
    for pad in pads:
        if pad.GetParentFootprint().GetReference().upper().startswith("C") and pad.GetNetname():
            cap_pads[pad.GetNetname()].append(Point(_point(pad.GetPosition())))

    indices, findings, excluded, selected = {}, [], {}, []
    for net, items in sorted(per_net.items()):
        class_names = sorted({item.GetNetClassName() for item in items})
        if net not in names and not classes.intersection(class_names) and not any(q.fullmatch(net) for q in patterns):
            continue
        group_names = {group.GetName() for t in items if (group := t.GetParentGroup()) is not None}
        reasons = []
        if not net or PROTECTED_NAME.search(net) or any(q.fullmatch(net) for q in exclusions):
            reasons.append("protected_net_name")
        if any(PROTECTED_CLASS.search(n) for n in class_names) or any(PROTECTED_GROUP.search(n) for n in group_names):
            reasons.append("protected_class_or_group")
        if _pair_partner(net, all_names):
            reasons.append("differential_pair_partner")
        if reasons:
            excluded[net] = reasons
            continue
        selected.append(net)
        for run in _runs(items):
            a, b = run.points[0], run.points[-1]
            length = sum(math.dist(x, y) for x, y in zip(run.points, run.points[1:]))
            if length < p["min_trunk_mm"] * MM:
                continue
            track = run.tracks[0]
            layer, code, width = track.GetLayer(), track.GetNetCode(), track.GetWidth()
            uid = [_uid(t) for t in run.tracks]
            row = dict(net=net, net_classes=class_names, layer=board.GetLayerName(layer), track_uuids=uid,
                       original_points_mm=_mm_points(run.points), width_mm=width / MM,
                       diagonal_length_mm=round(length / MM, 6), alternatives=[])
            findings.append(row)
            original = LineString((a, b))
            if any(pad.distance(original) < p["retained_lead_mm"] * MM + width / 2 for pad in cap_pads[net]):
                row.update(status="protected_component_local", reason="capacitor_terminal_near_trunk")
                continue
            if layer not in indices:
                indices[layer] = _foil_index(layer, geometries, k)
            for candidate in _alternatives(a, b, p["retained_lead_mm"] * MM, p["chamfer_mm"] * MM):
                length_new = sum(math.dist(x, y) for x, y in zip(candidate, candidate[1:]))
                diagonal_new = sum(math.dist(x, y) for x, y in zip(candidate, candidate[1:])
                                   if min(abs(x[0] - y[0]), abs(x[1] - y[1])) > 2)
                added = max(0, length_new - length)
                alt = dict(points_mm=_mm_points(candidate), added_length_mm=round(added / MM, 6),
                           added_length_fraction=round(added / length, 6),
                           remaining_diagonal_mm=round(diagonal_new / MM, 6))
                row["alternatives"].append(alt)
                if added > min(p["max_added_mm"] * MM, p["max_added_fraction"] * length):
                    alt["reason"] = "added_length_limit"
                else:
                    alt.update(_clearance(candidate, LineString((candidate[1], candidate[-2])),
                                          code, width, set(uid), indices[layer], boundary, floors, unknown))
            row["status"] = ("geometry_candidate" if any("reason" not in v for v in row["alternatives"])
                             else "observation_only")

    if any(_sha(path.parent / filename) != identity for filename, identity in hashes.items()):
        raise ValueError("The native board family changed during the audit")
    findings.sort(key=lambda row: (row["status"] != "geometry_candidate", -row["diagonal_length_mm"], row["net"], row["track_uuids"]))
    return dict(schema_version=1, board=str(path), board_sha256=hashes[path.name], family_sha256=hashes,
                mutates_board=False, release_authority=False, settings=p, clearance_floors_mm=floors,
                selected_nets=selected, excluded_nets=excluded, unsupported_clearance_rules=unknown,
                summary=dict(Counter(row["status"] for row in findings)), findings=findings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.output.resolve() in {args.board.resolve(), args.profile.resolve(),
                                  args.board.with_suffix(".kicad_pro").resolve(),
                                  args.board.with_suffix(".kicad_dru").resolve()}:
        parser.error("Output must be separate from the native project and profile")
    data = audit(args.board, json.loads(args.profile.read_text(encoding="utf-8")))
    args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
