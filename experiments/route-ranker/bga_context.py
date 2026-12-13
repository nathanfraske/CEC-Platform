"""Join native BGA escape tracks to package pads and, when supplied, schematic pins."""

from collections import defaultdict
from hashlib import sha256
import re
from pathlib import Path
from xml.etree import ElementTree

import numpy as np

from native_geometry import xy
from receipts import capture, digest
from windows import power_net


def schematic_pins(schematic, cache):
    path = Path(schematic)
    # Each root may include several sheets. Keep each exported netlist with
    # the native project files and identify the exported bytes in the record.
    inputs = sorted({path, *path.parent.glob("*.kicad_sch"), *path.parent.glob("*.sch")})
    key = sha256("".join(digest(file) for file in inputs).encode()).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    netlist = cache / (key + ".xml")
    if not netlist.is_file():
        capture(["kicad-cli", "sch", "export", "netlist", "--format", "kicadxml", "-o", str(netlist), str(path)],
                cache / (key + ".log"))
    pins = {}
    for net in ElementTree.parse(netlist).findall("./nets/net"):
        for node in net.findall("node"):
            pins[node.attrib["ref"], node.attrib["pin"]] = dict(net=net.attrib["name"],
                         function=node.get("pinfunction"), direction=node.get("pintype"))
    return pins, {"path": str(path), "sha256": digest(path), "netlist_sha256": digest(netlist),
                  "sheet_hashes": {file.name: digest(file) for file in inputs}, "pin_count": len(pins),
                  "status": "populated" if pins else "empty-netlist"}


def supplied_pins(path):
    """Read a pinned KiCad S-expression netlist supplied with a legacy layout."""
    import json

    from cec_copper_echo import _parse, _TOKEN

    path = Path(path)
    parsed = _parse(_TOKEN.findall(path.read_text(encoding="utf-8")))
    def field(parts, key):
        node = next((row for row in parts if isinstance(row, list) and row[0]==key), None)
        if node is None or len(node)<2:
            return None
        token = node[1]
        return json.loads(token) if token.startswith('"') else token
    nets = next((x for x in parsed if isinstance(x,list) and x[0]=="nets"), ["nets"])
    result = {}
    for net in nets[1:]:
        name = field(net, "name")
        for part in net[1:]:
            if isinstance(part,list) and part[0]=="node":
                ref, pin = (field(part, tag) for tag in ("ref", "pin"))
                if ref and pin and name:
                    result[ref,pin] = dict(net=name, function=field(part,"pinfunction"), direction=field(part,"pintype"))
    return result, dict(path=str(path), netlist_sha256=digest(path), pin_count=len(result),
                        status="supplied-netlist" if result else "empty-netlist")


def kind_for(net):
    value = net.upper()
    patterns = ((r"DQS|LDQS|UDQS", "strobe"), (r"(?:DDR|RAM).*?(?:DQ|DM|DMI)\d+", "data"),
                (r"(?:DDR|RAM).*?(?:CK[0-9]?|CLK)(?:[^A-Z0-9]|$)", "memory-clock"),
                (r"(?:DDR|RAM).*?(?:CA|ADDR|BA|A)[_\[.]?\d+|(?:DDR|RAM).*?(?:ODT|CKE|CS[#_])", "command-address"),
                (r"PCIE|SATA|SERDES|\bMGT", "serial-interface"))
    return next((label for pattern, label in patterns if re.search(pattern, value)), "signal")


def mate_name(net):
    """Recognize explicitly named P/N legs, with an optional lane suffix."""
    match = re.fullmatch(r"(.+[_.])([PpNn])(\d*)", net)
    if not match:
        return None
    base, leg, lane = match.groups()
    return base + {"P": "N", "N": "P", "p": "n", "n": "p"}[leg] + lane


def escape_groups(layout, maximum, random, pins, min_balls=300, *, route_context=False):
    indexed = defaultdict(list)
    for track in layout.tracks:
        if len(track.points) == 2 and .19 <= track.length <= 8:
            for p in track.points:
                indexed[(track.net, *np.round(p, 3))].append(track)
    packages, examples = [], []
    for footprint in layout.board.GetFootprints():
        ref = footprint.GetReference()
        pads = [p for p in footprint.Pads() if re.fullmatch(r"[A-Z]{1,3}[0-9]{1,2}", p.GetNumber())]
        if len(pads) < min_balls:
            continue
        local = [tuple(np.round(xy(p.GetFPRelativePosition()), 3)) for p in pads]
        xs, ys = (sorted(set(p[axis] for p in local)) for axis in range(2))
        if min(len(xs), len(ys)) < 10 or len(xs)*len(ys) > 4*len(local):
            continue
        xpos, ypos = ({v: i for i, v in enumerate(values)} for values in (xs, ys))
        widths = [b-a for v in (xs, ys) for a, b in zip(v, v[1:]) if b-a > .12]
        pitch = float(np.median(widths)) if widths else None
        entries = []
        for index, pad in enumerate(pads):
            pos = xy(pad.GetPosition())
            net = pad.GetNetname()
            if not net or power_net(net):
                continue
            ball = pad.GetNumber()
            a, b = xpos[local[index][0]], ypos[local[index][1]]
            depth = min(a, b, len(xs)-1-a, len(ys)-1-b)
            s = pins.get((ref, ball))
            matched = bool(s and s["net"].lstrip("/") == net.lstrip("/"))
            for track in indexed[(net, *np.round(pos, 3))]:
                end = max(track.points, key=lambda p: np.linalg.norm(p-np.array(pos)))
                touching = [list(v) for v in layout.vias[net] if np.linalg.norm(end-v) < .004]
                entries.append((track, dict(ref=ref, ball=ball, net=net, role=kind_for(s["net"] if matched else net),
                    schematic_pin=s, schematic_net_matches=matched, ball_depth=depth,
                    local_mm=local[index], pos_mm=pos, termination_via_centers_mm=touching)))
        packages.append(dict(ref=ref, part=footprint.GetValue(), balls=len(pads), pitch_mm=pitch,
                             connected_escape_records=len(entries), matched_records=sum(r["schematic_net_matches"] for _, r in entries)))
        used = set()
        # Same-foil adjacent escapes remain one case. Prefer the same memory
        # role and retain deeper pads in the sample whenever feasible.
        order = sorted(random.permutation(len(entries)), key=lambda i: -entries[i][1]["ball_depth"])
        for index in order:
            first, details = entries[index]
            if first.uid in used:
                continue
            near = [(other, meta) for other, meta in entries if other.uid not in used and other.net != first.net and
                    other.layer == first.layer and .10 <= np.linalg.norm(np.array(meta["local_mm"])-details["local_mm"]) < 2.2*(pitch or 1)]
            near.sort(key=lambda x: (x[1]["role"] != details["role"],
                                    np.linalg.norm(np.array(x[1]["local_mm"])-details["local_mm"])))
            if not near:
                continue
            group = [(first, details), near[0]]
            case_kind = "fanout"
            if route_context:
                mate = mate_name(first.net)
                matching = next((item for item in near if item[0].net == mate), None)
                if matching:
                    group = [(first, details), matching]
                    case_kind = "pair"
                elif details["role"] in ("data", "command-address"):
                    # Match same-foil runs from the same part of the array.
                    # Keep distinct nets and similar escape directions.
                    direction = first.points[1] - first.points[0]
                    direction /= np.linalg.norm(direction)
                    companions = {first.net}
                    group = [(first, details)]
                    for other, metadata in near:
                        vector = other.points[1] - other.points[0]
                        vector /= np.linalg.norm(vector)
                        if (metadata["role"] == details["role"] and other.net not in companions
                                and abs(direction @ vector) > .92):
                            companions.add(other.net)
                            group.append((other, metadata))
                        if len(group) == 4:
                            break
                    if len(group) < 3:
                        group = [(first, details), near[0]]
                    else:
                        case_kind = "bus"
            used.update(t.uid for t, _ in group)
            examples.append((case_kind, tuple(t for t, _ in group),
                             dict(package=ref, pads=[p for _, p in group])))
            if len(examples) == maximum:
                return examples, packages
    return examples, packages
