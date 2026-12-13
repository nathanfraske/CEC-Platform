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
    return {key: value for key, value in data.items() if key not in ("open_pad_groups", "open_contacts")}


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


def _route_geometry(board, k):
    """Index native route geometry by UUID, independent of item order and net codes."""

    def xy(point):
        return point.x, point.y

    layers = tuple(board.GetEnabledLayers().CuStack())
    result = {}
    for item in board.GetTracks():
        if isinstance(item, k.PCB_VIA):
            geometry = (
                "via",
                xy(item.GetPosition()),
                item.GetDrill(),
                item.GetViaType(),
                tuple((layer, item.GetWidth(layer)) for layer in layers if item.IsOnLayer(layer)),
            )
        else:
            start, end = xy(item.GetStart()), xy(item.GetEnd())
            points = (start, xy(item.GetMid()), end) if isinstance(item, k.PCB_ARC) else (start, end)
            geometry = item.GetLayer(), item.GetWidth(), min(points, points[::-1])
        result[item.m_Uuid.AsString()] = (item.GetNetname(), geometry)
    return result


def _changed_route_nets(before, after, k):
    previous, current = _route_geometry(before, k), _route_geometry(after, k)
    changed = set()
    for uid in previous.keys() | current.keys():
        a, b = previous.get(uid), current.get(uid)
        if a != b:
            changed.update(record[0] for record in (a, b) if record is not None)
    return changed


def bends(workspace, args, out):
    import pcbnew as k
    import cec_swig_guard
    from .junctions import measure, planar_nodes

    cec_swig_guard.pin()
    path = native_path(args["board"], workspace)
    b = k.LoadBoard(str(path))
    if not b:
        raise ValueError("KiCad could not open the routed board")
    baseline_hash = None
    changed = None
    if "baseline_board" in args:
        baseline = native_path(args["baseline_board"], workspace)
        before = k.LoadBoard(str(baseline))
        if not before:
            raise ValueError("KiCad could not open the bend-audit baseline")
        baseline_hash = sha(baseline)
        changed = _changed_route_nets(before, b, k)
    expression = re.compile(args["net_regex"]) if "net_regex" in args else None

    def selected(name):
        if expression is not None and expression.search(name):
            return True
        return name in changed if changed is not None else expression is None

    threshold = args.get("threshold_deg", 5.0)
    if not 0 < threshold <= 180:
        raise ValueError("Choose a threshold in (0, 180] degrees")
    departure_limit = args.get("departure_review_deg", 60.0)
    if not 0 <= departure_limit <= 180:
        raise ValueError("Choose a departure review angle between 0 and 180 degrees")
    nodes = planar_nodes(b, selected, k)
    vias = defaultdict(list)
    pads = defaultdict(list)
    for p in b.GetPads():
        pads[p.GetNetCode()].append(p)
    for t in b.GetTracks():
        if not selected(t.GetNetname()):
            continue
        if isinstance(t, k.PCB_VIA):
            pos = t.GetPosition()
            vias[t.GetNetCode(), pos.x, pos.y].append(t)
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
    if changed is not None:
        detail.update(baseline_board_sha256=baseline_hash, changed_nets=sorted(changed))
        result.update(baseline_board_sha256=baseline_hash, changed_net_count=len(changed))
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
