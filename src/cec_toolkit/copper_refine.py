"""Build private candidates from native copper review witnesses. No promotion."""

import json
import math
import shutil

import shapely as sh
from shapely.ops import nearest_points

from .local_copper import (
    audit,
    branch_group,
    objects,
    point,
    records_on,
    regions,
    roles_for,
    single_span,
    uid,
)
from .paths import native_path, project_files, sha
from .pour_fill import _outline


def _polygon(zone, geom):
    from shapely.geometry.polygon import orient

    geom = sh.set_precision(geom, 1e-6)
    if geom.geom_type != "Polygon" or geom.is_empty or not geom.is_valid:
        raise ValueError("Repair would create an invalid or multipart outline")
    geom = orient(geom, sign=1)
    p = zone.Outline()
    p.RemoveAllContours()
    index = p.NewOutline()
    for i, ring in enumerate([geom.exterior, *geom.interiors]):
        hole = p.NewHole(index) if i else -1
        for x, y in list(ring.coords)[:-1]:
            p.Append(round(x * 1e6), round(y * 1e6), index, hole)
    zone.SetNeedRefill(True)


def crop_single_lobe(outline, clipped, retained):
    """Cut across empty clearance between separated fills. Never bisect the surviving field."""
    left, right = nearest_points(clipped, retained)
    sep = left.distance(right)
    if sep <= 0:
        raise ValueError("No separating space")
    nx, ny = (right.x - left.x) / sep, (right.y - left.y) / sep
    center = (left.x + right.x) / 2, (left.y + right.y) / 2
    extent = outline.length * 2
    half = sh.Polygon(
        [
            (center[0] + extent * (nx * x - ny * y), center[1] + extent * (ny * x + nx * y))
            for x, y in [(0, 1), (0, -1), (1, -1), (1, 1)]
        ]
    )
    kept = outline.intersection(half)
    if half.intersects(clipped) or not half.covers(retained):
        raise ValueError("Cannot separate without moving useful copper")
    return kept


def route_span(board, k, row, spec, by_id):
    layer, net = board.GetLayerID(row["layer"]), row["net"]
    records = records_on(board, k, layer, {net})[net]
    group = branch_group(records, row["track_uuids"])
    if sorted(x.uuid for x in group) != row.get("member_uuids"):
        raise ValueError("Loop membership changed")
    if any(r.locked for r in group if r.kind == "trace"):
        raise ValueError("Locked trace")
    if any(z.IsOnLayer(layer) and z.GetNetname() == net for z in board.Zones()):
        raise ValueError("Shared plane needs separate path analysis")
    width = spec["width_mm"]
    if type(width) not in (int, float) or not math.isfinite(width) or width <= 0:
        raise ValueError("Invalid width")
    lands = {r.uuid: r for r in group if r.kind != "trace"}
    centers = {s: point(by_id[s]) for s in lands}
    a, b = single_span(group, centers)
    offsets = spec.get("pad_offsets_mm", {})
    if not set(offsets).issubset({a.label, b.label}) or "" in offsets:
        raise ValueError("Only terminal pads may be offset")
    ends = []
    for r in (a, b):
        dx, dy = offsets.get(r.label, [0, 0])
        p = centers[r.uuid]
        q = (p[0] + dx, p[1] + dy)
        if not r.shape.buffer(-0.01).covers(sh.Point(q)):
            raise ValueError("Route end would miss terminal")
        ends.append(q)
    line = sh.LineString(ends)
    patch = line.buffer(width / 2)
    for other in records:
        if other.uuid in lands:
            if not line.intersects(other.shape.buffer(-0.01)):
                raise ValueError("Lost tap")
        elif other.uuid not in row["member_uuids"] and patch.intersects(other.shape):
            raise ValueError("Unexpected side contact")
    retired = [by_id[r.uuid] for r in group if r.kind == "trace"]
    before = sum(t.GetLength() / 1e6 for t in retired)
    if line.length >= before:
        raise ValueError("No shorter connection")
    new = k.PCB_TRACK(board)
    new.SetLayer(layer)
    new.SetNet(board.FindNet(net))
    new.SetWidth(round(width * 1e6))
    new.SetStart(k.VECTOR2I(*[round(v * 1e6) for v in ends[0]]))
    new.SetEnd(k.VECTOR2I(*[round(v * 1e6) for v in ends[1]]))
    from cec_native_items import discard_items

    retired_ids = sorted(uid(t) for t in retired)
    discard_items(board, retired)
    board.Add(new)
    return dict(
        type="single_span",
        net=net,
        layer=row["layer"],
        anchors=sorted(lands),
        retired=retired_ids,
        added=uid(new),
        old_mm=before,
        length_mm=line.length,
        width_mm=width,
        ends=ends,
    )


def _eligible(zone, layer, k):
    if (
        zone.IsLocked()
        or zone.GetIsRuleArea()
        or zone.GetPadConnection() != k.ZONE_CONNECTION_FULL
        or list(zone.GetLayerSet().CuStack()) != [layer]
        or zone.Outline().OutlineCount() != 1
    ):
        raise ValueError("Requires unlocked single-layer solid zone with one authored outline")


def _landing(board, k, layer, zone, rows, by_id, outline):
    net = zone.GetNetname()
    group = records_on(board, k, layer, {net})[net]
    records = {r.uuid: r for r in group}
    ids = set()
    for row in rows:
        ids.update(row["contacts"])
        ids.add(row["trace"])
    traces = {r["trace"] for r in rows}
    # Include both ends of each short feed. Removing a trace must never leave
    # an annulus contacting the new zone by only a sliver.
    for t in traces:
        if by_id[t].IsLocked() or isinstance(by_id[t], k.PCB_ARC):
            raise ValueError("Curved or locked link requires separate review")
        ids.update(
            r.uuid for r in group if r.kind != "trace" and records[t].shape.intersects(r.shape)
        )
    shapes = [records[s].shape for s in sorted(ids)]
    hull = sh.union_all(shapes).convex_hull
    if not hull.intersects(outline):
        raise ValueError("Feed does not meet zone")
    if any(hull.intersects(sh.Polygon(ring)) for ring in outline.interiors):
        raise ValueError("Explicit zone cutout")
    for z in board.Zones():
        if z.GetIsRuleArea() and z.IsOnLayer(layer) and z.GetDoNotAllowZoneFills():
            if hull.intersects(_outline(z.Outline(), k)):
                raise ValueError("Copper keepout")
    return outline.union(hull), traces, [s for s in sorted(ids - traces)]


def modify(board, k, report, plan, roles):
    if not report["complete"] or plan.get("board_sha256") != report["board_sha256"]:
        raise ValueError("Require a complete review of the exact board")
    if set(plan) != {"board_sha256", "actions"} or not plan["actions"]:
        raise ValueError("Provide explicit actions")
    by_id = objects(board)
    pending = {}
    results = []
    used = set()
    for spec in plan["actions"]:
        kind, net, name = spec["kind"], spec["net"], spec["layer"]
        layer = board.GetLayerID(name)
        if not roles.get(net) or sorted(roles[net]) != sorted(spec["roles"]):
            raise ValueError("Review exact design roles first")
        if kind == "single_span":
            if roles[net] - {"sense", "low_speed", "control"}:
                raise ValueError("Do not collapse power, clocks, Kelvin, buses or pair paths")
            rows = [
                r
                for r in report["loops"]
                if r["net"] == net and r["layer"] == name and spec["seed"] in r["track_uuids"]
            ]
            if len(rows) != 1 or set(rows[0].get("member_uuids", [])) & used:
                raise ValueError("Ambiguous or already changed route")
            result = route_span(board, k, rows[0], spec, by_id)
            used.update(result["retired"])
            results.append(result)
            continue
        if roles[net] - {"guard", "return", "bypass", "power"}:
            raise ValueError("Only explicitly selected power and return fields")
        zid = spec["zone"]
        z = by_id[zid]
        _eligible(z, layer, k)
        if z.GetNetname() != net:
            raise ValueError("Wrong field")
        geom = pending.get(zid, _outline(z.Outline(), k))
        rows = [
            r
            for r in report["observations"]
            if r["zone"] == zid and r["net"] == net and r["layer"] == name
        ]
        change = dict(type=kind, net=net, layer=name, zone=zid)
        if kind == "expand":
            feed = spec["feed"]
            selections = [r for r in rows if r.get("trace") == feed]
            if not selections or feed in used:
                raise ValueError("No matching open landing")
            proposed, traces, lands = _landing(board, k, layer, z, selections, by_id, geom)
            change.update(retired=sorted(traces), anchors=lands)
            from cec_native_items import discard_items

            discard_items(board, [by_id[s] for s in traces])
            used.update(traces)
        elif kind == "trim_lobe":
            via = spec["via"]
            found = [r for r in rows if r.get("via") == via and r["split"]]
            if len(found) != 1 or zid in pending:
                raise ValueError("No isolated single-via fragment")
            parts = regions(z, layer, k, name)
            pos = sh.Point(point(by_id[via]))
            dead = [p for p in parts if p.covers(pos)]
            if len(dead) != 1:
                raise ValueError("Via not in fragment")
            keep = sh.union_all([p for p in parts if not p.covers(pos)])
            proposed = crop_single_lobe(geom, dead[0], keep)
            change.update(via=via, removed_lobe_mm2=found[0]["area_mm2"])
        else:
            raise ValueError("Unknown repair kind")
        change["outline_delta_mm2"] = proposed.area - geom.area
        pending[zid] = proposed
        results.append(change)
    for zid, geo in pending.items():
        _polygon(by_id[zid], geo)
    return results


def _barrel_contacts(board, k, via, cache):
    """Count other *flashed* copper contacts, excluding the plated land itself."""
    net = via.GetNetname()
    touched = []
    for layer in board.GetEnabledLayers().CuStack():
        if not via.IsOnLayer(layer) or not via.FlashLayer(layer):
            continue
        name = board.GetLayerName(layer)
        if (net, layer) not in cache:
            metal = records_on(board, k, layer, {net}).get(net, [])
            foil = [
                p
                for z in board.Zones()
                if z.IsOnLayer(layer) and z.GetNetname() == net and not z.GetIsRuleArea()
                for p in regions(z, layer, k, name)
            ]
            cache[net, layer] = metal, foil
        metal, foil = cache[net, layer]
        disk = next((r.shape for r in metal if r.uuid == uid(via)), None)
        if disk is None:
            continue
        ring = disk.difference(sh.Point(point(via)).buffer(via.GetDrillValue() / 2e6))
        contacts = [r.shape for r in metal if r.kind == "trace" or r.label]
        if any(g.intersects(ring) and g.intersection(ring).area > 0 for g in foil + contacts):
            touched.append(name)
    return touched


def support(candidate, k, changes):
    """Check saved metal. Source outline area and a clean ratsnest are insufficient."""
    board = k.LoadBoard(str(candidate))
    items = objects(board)
    checks = []
    cache = {}
    for change in changes:
        evidence = {}
        layer = board.GetLayerID(change["layer"])
        net = change["net"]
        if change["type"] == "single_span":
            rows = records_on(board, k, layer, {net})[net]
            trace = next(r for r in rows if r.uuid == change["added"])
            lands = [r for r in rows if r.uuid in change["anchors"]]
            ok = len(lands) == len(change["anchors"]) and all(
                trace.shape.intersection(r.shape).area > 0 for r in lands
            )
        else:
            zone = items[change["zone"]]
            filled = regions(zone, layer, k, change["layer"])
            if change["type"] == "trim_lobe":
                via = items[change["via"]]
                touched = _barrel_contacts(board, k, via, cache)
                evidence["remaining_contacts"] = touched
                ok = len(touched) >= 2 and not any(p.covers(sh.Point(point(via))) for p in filled)
            else:
                pins = [sh.Point(point(items[i])) for i in change["anchors"]]
                ok = any(all(p.covers(a) for a in pins) for p in filled)
        checks.append(
            dict(net=net, layer=change["layer"], type=change["type"], verified=ok, **evidence)
        )
    return checks


def run(workspace, args, out):
    import pcbnew as k
    from .receiving import examine

    source = native_path(args["board"], workspace)
    policy = {
        key: args[key] for key in ("span_mm", "area_mm2", "clearance_mm", "depth_mm") if key in args
    }
    report = audit(source, layers=args.get("layers"), policy=policy)
    path = out / "local-copper.json"
    path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    result = dict(
        board_sha256=report["board_sha256"],
        summary=report["summary"],
        complete=report["complete"],
        state="review",
        report=str(path),
        release_authority=False,
    )
    if "plan" not in args:
        return result
    plan = json.loads(native_path(args["plan"], workspace).read_text(encoding="utf-8-sig"))
    if not report["complete"]:
        result.update(state="incomplete_input", unresolved=report["unresolved"])
        return result
    family, external = project_files(source)
    project = out / "project"
    for f in family:
        target = project / f.relative_to(source.parent)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, target)
    candidate = project / source.name
    if sha(candidate) != report["board_sha256"]:
        raise ValueError("Input changed during planning")
    native = k.LoadBoard(str(candidate))
    edits = modify(native, k, report, plan, roles_for(candidate))
    if not k.SaveBoard(str(candidate), native):
        raise ValueError("Failed to save private copper candidate")
    check = examine(candidate, out, refill=True)
    checks = support(candidate, k, edits)
    after = audit(candidate, layers=report["layers"], policy=policy)
    verified = (
        check["state"] == "native_checks_passed"
        and not check["drc"]
        and after["complete"]
        and all(s["verified"] for s in checks)
    )
    if sha(source) != report["board_sha256"] or sha(candidate) != after["board_sha256"]:
        raise ValueError("Copper changed during verification")
    after_path = out / "after-copper.json"
    after_path.write_text(json.dumps(after, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return dict(
        result,
        candidate=str(candidate),
        candidate_sha256=after["board_sha256"],
        native=check,
        changes=edits,
        checks=checks,
        after=str(after_path),
        external_references=external,
        complete=after["complete"],
        state="private_candidate" if verified else "private_with_findings",
    )
