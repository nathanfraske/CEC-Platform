import json
import math
import re
from collections import Counter, defaultdict

from .paths import native_path, sha
from .receiving import inventory, examine


def inspect(workspace, args, out):
    data = inventory(
        native_path(args["board"], workspace), set(args["nets"]) if "nets" in args else None
    )
    (out / "pad-groups.json").write_text(json.dumps(data, indent=2) + "\n")
    return {key: value for key, value in data.items() if key != "open_pad_groups"}


def drc(workspace, args, out):
    return examine(native_path(args["board"], workspace), out, parity=True)


def rows(workspace, args, out):
    import pcbnew

    path = native_path(args["board"], workspace)
    b = pcbnew.LoadBoard(str(path))
    fp = {item.GetReference(): item for item in b.GetFootprints()}
    row_results = []
    for row in json.loads(native_path(args["profile"], workspace).read_text())["rows"]:
        refs = row["references"]
        if len(refs) < 2 or len(set(refs)) != len(refs) or row["axis"] not in ("x", "y"):
            raise ValueError(
                "Each ordered row needs at least two unique references and axis x or y"
            )
        parts = [fp[r] for r in refs]
        if len({p.GetLayer() for p in parts}) != 1:
            raise ValueError("Every member of a row must be on its declared face")
        coords = [(p.GetPosition().x / 1e6, p.GetPosition().y / 1e6) for p in parts]
        i = int(row["axis"] == "y")
        delta = [q[i] - p[i] for p, q in zip(coords, coords[1:])]
        pitch = float(row["pitch_mm"])
        tol = float(row["tolerance_mm"])
        if pitch <= 0 or tol < 0:
            raise ValueError("Positive pitch and nonnegative tolerance required")
        direction = 1 if coords[-1][i] >= coords[0][i] else -1
        error = max(abs(d * direction - pitch) for d in delta)
        transverse = [p[1 - i] for p in coords]
        span = max(transverse) - min(transverse)
        row_results.append(
            dict(
                references=refs,
                face=parts[0].GetLayerName(),
                coordinates_mm=coords,
                worst_pitch_error_mm=error,
                transverse_span_mm=span,
                within=error <= tol + 1e-9 and span <= tol + 1e-9,
            )
        )
    if not row_results:
        raise ValueError("Supply at least one placement row")
    return dict(
        board_sha256=sha(path), rows=row_results, within=all(r["within"] for r in row_results)
    )


def bends(workspace, args, out):
    import pcbnew as k
    from .junctions import measure

    path = native_path(args["board"], workspace)
    b = k.LoadBoard(str(path))
    selected = re.compile(args.get("net_regex", ".*"))
    threshold = args.get("threshold_deg", 5.0)
    if not 0 < threshold <= 180:
        raise ValueError("Choose a threshold in (0, 180] degrees")
    departure_limit = args.get("departure_review_deg", 60.0)
    if not 0 <= departure_limit <= 180:
        raise ValueError("Choose a departure review angle between 0 and 180 degrees")
    nodes = defaultdict(list)
    vias = defaultdict(list)
    pads = defaultdict(list)
    for p in b.GetPads():
        pads[p.GetNetCode()].append(p)
    for t in b.GetTracks():
        if not selected.search(t.GetNetname()):
            continue
        if isinstance(t, k.PCB_VIA):
            pos = t.GetPosition()
            vias[t.GetNetCode(), pos.x, pos.y].append(t)
            continue
        ends = [t.GetStart(), t.GetEnd()]
        for first, (a, z) in enumerate((ends, ends[::-1])):
            dx, dy = z.x - a.x, z.y - a.y
            if isinstance(t, k.PCB_ARC):
                center = t.GetCenter()
                rx, ry = a.x - center.x, a.y - center.y
                dx, dy = -ry, rx
                mid = t.GetMid()
                if dx * (mid.x - a.x) + dy * (mid.y - a.y) < 0:
                    dx, dy = -dx, -dy
            nodes[t.GetNetCode(), t.GetLayer(), a.x, a.y].append((t, dx, dy))
    audit_forks = args.get("fork_overlap", False)
    landings = {} if audit_forks else None
    departures = measure(b, nodes, selected, departure_limit, k, landing_nodes=landings)
    free_branches = {
        (r["net"], r["layer"], *r["at_nm"]) for r in departures if r["kind"] == "branch"
    }
    counts = Counter()
    findings = []
    for (net, layer, x, y), edges in nodes.items():
        v = k.VECTOR2I(x, y)
        if any(via.IsOnLayer(layer) for via in vias[net, x, y]) or any(
            p.IsOnLayer(layer) and p.HitTest(v) for p in pads[net]
        ):
            counts["pad_or_via"] += 1
        elif (edges[0][0].GetNetname(), b.GetLayerName(layer), x, y) in free_branches:
            counts["branch"] += 1
        elif len(edges) != 2:
            counts["branch" if len(edges) > 2 else "open_endpoint"] += 1
        else:
            (a, ax, ay), (z, bx, by) = edges
            if (ax, ay) == (0, 0) or (bx, by) == (0, 0):
                counts["degenerate"] += 1
                continue
            turn = math.degrees(math.atan2(abs(ax * by - ay * bx), -(ax * bx + ay * by)))
            if turn + 1e-8 >= threshold:
                findings.append(
                    dict(
                        net=a.GetNetname(),
                        layer=b.GetLayerName(layer),
                        at_nm=[x, y],
                        turn_deg=round(turn, 5),
                        native_uuids=[a.m_Uuid.AsString(), z.m_Uuid.AsString()],
                    )
                )
            counts["free_junctions"] += 1
    detail = dict(
        board_sha256=sha(path),
        threshold_deg=threshold,
        counts=dict(counts),
        bends=findings,
        departure_review_deg=departure_limit,
        departures=departures,
    )
    result = dict(
        board_sha256=detail["board_sha256"],
        threshold_deg=threshold,
        counts=dict(counts),
        abrupt=len(findings),
        departure_groups=len(departures),
        acute_departures=sum(row["review"] for row in departures),
    )
    if audit_forks:
        from .forks import measure_overlaps

        audit = measure_overlaps(b, nodes, landings, departures, args.get("root_overlap_mm", 1.0), k)
        audit["board_sha256"] = detail["board_sha256"]
        (out / "fork-overlap.json").write_text(json.dumps(audit, indent=2) + "\n")
        detail["fork_overlap"] = result["fork_overlap"] = dict(
            report="fork-overlap.json", **audit["counts"]
        )
    (out / "bends.json").write_text(json.dumps(detail, indent=2) + "\n")
    return result
