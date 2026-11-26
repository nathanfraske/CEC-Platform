"""Board-independent placement intent, native pad extraction and child gates.

All coordinates are millimetres in an explicit, caller-selected XY frame.
Distances are placement proxies, never routed length, inductance or SI proof.
No native dependency is imported until ``extract_native`` is called.
JSON schema v1 examples live in tests and child-evidence, not in this library.
"""
from __future__ import annotations

import copy
import hashlib
import math
from pathlib import Path

SCHEMA_VERSION = 1


def _point(p):
    if len(p) != 2 or not all(math.isfinite(float(x)) for x in p):
        raise ValueError("finite two-dimensional point required")
    return [float(p[0]), float(p[1])]


def _rotate(p, degrees):
    a = math.radians(degrees)
    return [math.cos(a) * p[0] - math.sin(a) * p[1],
            math.sin(a) * p[0] + math.cos(a) * p[1]]


def _point_segment(p, a, b):
    dx, dy = b[0]-a[0], b[1]-a[1]
    t = ((p[0]-a[0])*dx + (p[1]-a[1])*dy)/(dx*dx+dy*dy) if dx or dy else 0
    t = max(0, min(1, t))
    q = [a[0]+t*dx, a[1]+t*dy]
    return math.dist(p, q)


def _inside(p, ring):
    inside = False
    for a, b in zip(ring, ring[1:]+ring[:1]):
        if (a[1] > p[1]) != (b[1] > p[1]) and p[0] < (b[0]-a[0])*(p[1]-a[1])/(b[1]-a[1])+a[0]:
            inside = not inside
    return inside


def copper_gap(pad_a, pad_b):
    """Minimum XY gap of actual copper regions, not body/EP centroid distance.

    Uses all extracted layers as XY projection; caller still checks face and
    via depth. Holes are excluded from copper. None means geometry unknown.
    """
    aa = [p for rows in pad_a.get("polygons", {}).values() for p in rows]
    bb = [p for rows in pad_b.get("polygons", {}).values() for p in rows]
    if not aa or not bb:
        return None
    best = math.inf
    for a in aa:
        for b in bb:
            def contains(poly, p):
                return _inside(p, poly["outer"]) and not any(_inside(p, h) for h in poly.get("holes", []))
            if any(contains(a, p) for p in b["outer"]) or any(contains(b, p) for p in a["outer"]):
                return 0.0
            rings_a = [a["outer"]] + a.get("holes", [])
            rings_b = [b["outer"]] + b.get("holes", [])
            for ra in rings_a:
                for rb in rings_b:
                    for p, q in zip(ra, ra[1:]+ra[:1]):
                        for u, v in zip(rb, rb[1:]+rb[:1]):
                            # Proper segment crossing, including large shapes
                            # whose vertices all lie outside the other shape.
                            cross = lambda x, y, z: (y[0]-x[0])*(z[1]-x[1])-(y[1]-x[1])*(z[0]-x[0])
                            if cross(p,q,u)*cross(p,q,v) < 0 and cross(u,v,p)*cross(u,v,q) < 0:
                                return 0.0
                            best = min(best, _point_segment(p,u,v), _point_segment(q,u,v), _point_segment(u,p,q), _point_segment(v,p,q))
    return best


def validate_intent(intent, snapshot=None):
    """Return structured errors, including overlapping group ownership.

    Ownership inference is deliberately separate from intent validation.
    Callers may use partial intent; unknown references/pads are never ignored.
    """
    errors = []
    if intent.get("schema_version", 1) != SCHEMA_VERSION:
        errors.append({"code": "unsupported_schema"})
    seen = {}
    ids = set()
    for group in intent.get("groups", []):
        ident = group.get("id")
        if not ident or ident in ids:
            errors.append({"code": "duplicate_or_missing_group_id", "group": ident})
        ids.add(ident)
        if group.get("kind", "rigid") not in ("rigid", "flexible"):
            errors.append({"code": "invalid_group_kind", "group": ident})
        for part in group.get("members", []):
            if part in seen and not group.get("allow_shared", False):
                errors.append({"code": "ambiguous_group_membership", "part": part,
                               "groups": [seen[part], ident]})
            seen[part] = ident
            if snapshot and part not in snapshot["parts"]:
                errors.append({"code": "unknown_part", "part": part})
        if group.get("quadrant") not in (None, "NW", "NE", "SW", "SE"):
            errors.append({"code": "invalid_quadrant", "group": ident})
        if group.get("quadrant") and len(group.get("bounds", intent.get("bounds", []))) != 4:
            errors.append({"code": "quadrant_bounds_required", "group": ident})
        if group.get("lane", {}).get("axis", "x") not in ("x", "y"):
            errors.append({"code": "invalid_lane_axis", "group": ident})
        if group.get("mirror") and group.get("kind", "rigid") == "rigid":
            errors.append({"code": "rigid_mirror_requires_native_transform", "group": ident})
    for rel in intent.get("relationships", []):
        if not rel.get("pairs"):
            errors.append({"code": "missing_sensitive_pairs", "relationship": rel.get("id")})
        for pair in rel.get("pairs", []):
            try:
                a, b = _endpoints(rel, pair)
                for endpoint in (a, b):
                    if snapshot:
                        _pad(snapshot, endpoint)
            except (KeyError, TypeError, ValueError) as exc:
                errors.append({"code": "invalid_pair_endpoint", "relationship": rel.get("id"),
                               "detail": str(exc)})
    return {"valid": not errors, "errors": errors}


def resolve_ownership(snapshot, intent):
    """Resolve explicit owners; report ambiguous net-derived owners as such.

    Inference requires a caller-provided owner candidate list. Shared power
    and return nets must be excluded explicitly; no net names are special.
    No nearest-body heuristic silently chooses an electrical owner.
    """
    excluded = set(intent.get("ownership", {}).get("excluded_nets", []))
    candidates = intent.get("ownership", {}).get("owner_candidates", [])
    output = []
    for declaration in intent.get("ownership", {}).get("children", []):
        child = declaration["child"]
        if child not in snapshot["parts"]:
            output.append({"child": child, "status": "missing_child", "candidates": []})
            continue
        owner = declaration.get("owner")
        if owner is not None:
            status = "explicit" if owner in snapshot["parts"] and owner != child else "invalid_owner"
            output.append({"child": child, "owner": owner, "status": status,
                           "candidates": [owner]})
            continue
        nets = {p.get("net") for p in snapshot["parts"][child]["pads"].values()}
        nets -= excluded | {"", None}
        matches = []
        for ref in declaration.get("candidates", candidates):
            if ref == child or ref not in snapshot["parts"]:
                continue
            shared = nets & {p.get("net") for p in snapshot["parts"][ref]["pads"].values()}
            if shared:
                matches.append({"owner": ref, "shared_nets": sorted(shared)})
        output.append({"child": child, "status": "unique_net_candidate" if len(matches) == 1
                       else ("ambiguous" if matches else "unresolved"),
                       "owner": matches[0]["owner"] if len(matches) == 1 else None,
                       "candidates": matches})
    return output


def _pad(snapshot, endpoint):
    pad = snapshot["parts"][endpoint["part"]]["pads"][str(endpoint["pad"])]
    lands = [pad] + pad.get("additional_lands", [])
    if "land_index" in endpoint:
        return lands[int(endpoint["land_index"])]
    if any(math.dist(pad["xy"], p["xy"]) > 1e-7 for p in lands[1:]):
        raise ValueError("multiple physical lands: explicit land_index required")
    return pad


def _endpoints(rel, pair):
    if "a" in pair and "b" in pair:
        return pair["a"], pair["b"]
    return ({"part": rel["owner"], "pad": str(pair["owner_pad"])},
            {"part": rel["child"], "pad": str(pair["child_pad"])})


def transform_snapshot(snapshot, poses):
    """Apply real rigid XY rotations/translations to every numbered pad/contour.

    A face flip is NOT an XY reflection: native flip and fresh extraction are
    required to preserve numbered lands. Caller-supplied re-extracted parts
    may instead be passed directly to evaluate_relationships.
    """
    result = copy.deepcopy(snapshot)
    for ref, pose in poses.items():
        old = snapshot["parts"][ref]
        if pose.get("face", old["face"]) != old["face"]:
            raise ValueError("face change requires native flip and re-extraction")
        origin = _point(pose.get("origin", old["origin"]))
        angle = float(pose.get("angle_deg", old.get("angle_deg", 0)))
        delta = angle - old.get("angle_deg", 0)

        def move(xy):
            x, y = _rotate([xy[0] - old["origin"][0], xy[1] - old["origin"][1]], delta)
            return [origin[0] + x, origin[1] + y]

        part = result["parts"][ref]
        part["origin"], part["angle_deg"] = origin, angle
        for pad in part["pads"].values():
            for land in [pad] + pad.get("additional_lands", []):
                land["xy"] = move(land["xy"])
                for contours in land.get("polygons", {}).values():
                    for contour in contours:
                        contour["outer"] = [move(p) for p in contour["outer"]]
                        contour["holes"] = [[move(p) for p in hole] for hole in contour.get("holes", [])]
        for contour in part.get("courtyard", []):
            contour["outer"] = [move(p) for p in contour["outer"]]
            contour["holes"] = [[move(p) for p in hole] for hole in contour.get("holes", [])]
    return result


def evaluate_relationships(snapshot, intent, poses=None):
    """Check named pad pairs, explicit face rules, return topology and loop proxy.

    Each relationship can name ``pairs`` with role/max_mm/same_net; arbitrary
    chain endpoints use {a:{part,pad},b:{part,pad}}. A bypass can require
    supply+return roles and constrain loop_proxy_mm. Via depth and count are
    explicit assumptions; missing cross-face assumptions are unqualified.
    """
    if poses:
        snapshot = transform_snapshot(snapshot, poses)
    validation = validate_intent(intent, snapshot)
    rows = []
    for rel in intent.get("relationships", []):
        row = {"id": rel.get("id"), "kind": rel.get("kind", "generic"),
               "pairs": [], "violations": [], "unknowns": []}
        roles = set()
        planar = 0.0
        crossing_count = 0
        ends = []
        for pair in rel.get("pairs", []):
            try:
                a, b = _endpoints(rel, pair)
                pa, pb = _pad(snapshot, a), _pad(snapshot, b)
                fa, fb = snapshot["parts"][a["part"]]["face"], snapshot["parts"][b["part"]]["face"]
            except (KeyError, ValueError, TypeError) as exc:
                row["violations"].append({"code": "missing_endpoint", "detail": str(exc)})
                continue
            center_distance = math.dist(pa["xy"], pb["xy"])
            gap = copper_gap(pa, pb) if pair.get("metric") == "copper_gap" else None
            if pair.get("metric") == "copper_gap" and gap is None:
                row["unknowns"].append({"code": "pad_geometry_unknown", "role": pair.get("role")})
            d = gap if gap is not None else center_distance
            planar += center_distance
            cross = fa != fb
            crossing_count += int(cross)
            role = pair.get("role", "signal")
            roles.add(role)
            item = {"a": a, "b": b, "role": role, "distance_mm": d,
                    "center_distance_mm": center_distance, "copper_gap_mm": gap,
                    "metric": pair.get("metric", "center"),
                    "cross_face": cross, "nets": [pa.get("net"), pb.get("net")]}
            row["pairs"].append(item)
            ends.append((pa["xy"], pb["xy"]))
            limit = pair.get("max_mm", rel.get("max_pair_mm"))
            if limit is not None and d > float(limit) + 1e-9:
                row["violations"].append({"code": "pair_distance", "role": role,
                                          "actual_mm": d, "limit_mm": float(limit)})
            if pair.get("same_net", False) and (not pa.get("net") or pa.get("net") != pb.get("net")):
                row["violations"].append({"code": "net_mismatch", "role": role})
            required = pair.get("required_face", rel.get("required_face", "either"))
            if required not in ("same", "opposite", "either"):
                row["violations"].append({"code": "invalid_face_rule"})
            elif (required == "same" and cross) or (required == "opposite" and not cross):
                row["violations"].append({"code": "face_constraint", "role": role})
        for role in rel.get("required_roles", ["supply", "return"] if rel.get("kind") == "bypass" else []):
            if role not in roles:
                row["violations"].append({"code": "missing_role", "role": role})
        # Two-pair closed perimeter accounts for both component/owner pad pitch,
        # so very short supply pickup cannot hide a distant ground return.
        span = sum(math.dist(ends[0][i], ends[1][i]) for i in (0, 1)) if len(ends) == 2 and rel.get("kind") == "bypass" else 0.0
        penalty = 0.0
        if crossing_count:
            depth = rel.get("via_depth_mm", snapshot.get("stack", {}).get("board_thickness_mm"))
            count = rel.get("via_count", crossing_count)
            if depth is None:
                row["unknowns"].append({"code": "cross_face_depth_unknown"})
            else:
                penalty = float(depth) * float(count) * float(rel.get("via_penalty_factor", 1.0))
        loop = planar + span + penalty
        row.update(planar_sum_mm=planar, pad_pitch_closure_mm=span,
                   cross_face_penalty_mm=penalty, loop_proxy_mm=loop)
        limit = rel.get("max_loop_proxy_mm")
        if limit is not None and loop > float(limit) + 1e-9:
            row["violations"].append({"code": "loop_proxy", "actual_mm": loop, "limit_mm": limit})
        row["status"] = "blocked" if row["violations"] else ("unqualified" if row["unknowns"] else "within_declared_limits")
        rows.append(row)
    ownership = resolve_ownership(snapshot, intent)
    unresolved = any(r["status"] not in ("explicit", "unique_net_candidate") for r in ownership)
    return {"schema_version": SCHEMA_VERSION, "validation": validation,
            "ownership": ownership, "relationships": rows,
            "blocked": not validation["valid"] or any(r["status"] == "blocked" for r in rows),
            "within_intent": validation["valid"] and not unresolved and all(r["status"] == "within_declared_limits" for r in rows),
            "qualification": "Placement proxy only; native DRC, 3D, route/SI/PDN/thermal gates remain independent."}


def propose_templates(snapshot, intent):
    """Return deterministic explicit poses for rigid, lane/grid, child or mirror templates.

    Mirrors/symmetry rearrange package origins and preserve faces/pad chirality.
    ``offsets`` are owner-relative origins; ``pad_local`` constraints instead
    solve an exact named child pad relative to an owner pad. No snapping to an
    owner body centroid is substituted for a sensitive-pad instruction.
    """
    validation = validate_intent(intent, snapshot)
    if not validation["valid"]:
        return {"proposals": [], "errors": validation["errors"]}
    proposals = []
    for group in intent.get("groups", []):
        members = group.get("members", [])
        if not members:
            continue
        anchor = group.get("anchor", {})
        ref = anchor.get("part", members[0])
        origin = snapshot["parts"][ref]["origin"]
        point = _pad(snapshot, {"part": ref, "pad": anchor["pad"]})["xy"] if "pad" in anchor else origin
        target = anchor.get("target", point)
        if group.get("quadrant"):
            x, y, X, Y = group.get("bounds", intent.get("bounds", []))
            q = group["quadrant"]
            target = [x + (X-x) * (.25 if q[1] == "W" else .75),
                      y + (Y-y) * (.25 if q[0] == "N" else .75)]
        target = _point(target)
        rotation = float(group.get("rotation_deg", 0))
        poses = {}
        for member in members:
            p = snapshot["parts"][member]
            offset = _rotate([p["origin"][i] - point[i] for i in (0, 1)], rotation)
            poses[member] = {"origin": [target[i] + offset[i] for i in (0, 1)],
                             "angle_deg": p.get("angle_deg", 0) + rotation, "face": p["face"]}
        if group.get("kind", "rigid") == "flexible":
            for member, offset in group.get("offsets", {}).items():
                if member not in poses:
                    raise ValueError("offset member outside group")
                poses[member]["origin"] = [target[i] + float(offset[i]) for i in (0, 1)]
            grid = group.get("grid")
            if grid:
                columns = int(grid.get("columns", len(members)))
                if columns <= 0:
                    raise ValueError("positive grid columns required")
                pitch = grid.get("pitch", [1, 1])
                for i, member in enumerate(members):
                    poses[member]["origin"] = [target[0] + (i % columns)*pitch[0], target[1] + (i // columns)*pitch[1]]
            lane = group.get("lane")
            if lane:
                axis = 0 if lane["axis"] == "x" else 1
                for i, member in enumerate(members):
                    poses[member]["origin"][axis] = lane.get("start", target[axis]) + i*lane["pitch"]
                    poses[member]["origin"][1-axis] = lane["coordinate"]
            for member, angle in group.get("member_angles_deg", {}).items():
                if member not in poses:
                    raise ValueError("rotation member outside group")
                poses[member]["angle_deg"] = float(angle)
            for rule in group.get("pad_local", []):
                current = transform_snapshot(snapshot, poses)
                owner = _pad(current, rule["owner"])["xy"]
                child = _pad(current, rule["child"])["xy"]
                member = rule["child"]["part"]
                offset = rule.get("offset", [0, 0])
                poses[member]["origin"] = [poses[member]["origin"][i] + owner[i] + offset[i] - child[i] for i in (0, 1)]
        symmetry = group.get("symmetry")
        if symmetry:
            axis = 0 if symmetry["axis"] == "x" else 1
            for first, second in symmetry["pairs"]:
                poses[second]["origin"] = list(poses[first]["origin"])
                poses[second]["origin"][axis] = 2*symmetry["coordinate"] - poses[first]["origin"][axis]
        mirror = group.get("mirror")
        if mirror:
            axis = 0 if mirror["axis"] == "x" else 1
            for pose in poses.values():
                pose["origin"][axis] = 2*mirror["coordinate"] - pose["origin"][axis]
        proposals.append({"group": group["id"], "poses": poses,
                          "evaluation": evaluate_relationships(snapshot, intent, poses),
                          "mirror_policy": "origin-arrangement only; no pad-number reflection/face flip"})
    return {"proposals": proposals, "errors": []}


def propose_child_positions(snapshot, relationship, child, offsets, angles_deg=(0, 90, 180, 270)):
    """Enumerate child-only pad-local trials, ranked by paired loop proxy.

    The first declared pair touching ``child`` is its numbered-pad anchor.
    Offsets are relative to that exact other endpoint, not a body centroid.
    Geometry/native admission is intentionally left to the frontier overseer.
    """
    anchor = None
    for pair in relationship.get("pairs", []):
        a, b = _endpoints(relationship, pair)
        if a["part"] == child and b["part"] != child:
            anchor = (a, b)
            break
        if b["part"] == child and a["part"] != child:
            anchor = (b, a)
            break
    if anchor is None:
        raise ValueError("no explicit numbered pair anchors this child")
    child_endpoint, owner_endpoint = anchor
    owner_point = _pad(snapshot, owner_endpoint)["xy"]
    proposals = []
    for angle in angles_deg:
        pose = {"origin": list(snapshot["parts"][child]["origin"]),
                "angle_deg": float(angle), "face": snapshot["parts"][child]["face"]}
        oriented = transform_snapshot(snapshot, {child: pose})
        point = _pad(oriented, child_endpoint)["xy"]
        for offset in offsets:
            offset = _point(offset)
            trial = copy.deepcopy(pose)
            trial["origin"] = [pose["origin"][i] + owner_point[i] + offset[i] - point[i] for i in (0, 1)]
            result = evaluate_relationships(snapshot, {"relationships": [relationship]}, {child: trial})
            proposals.append({"poses": {child: trial}, "evaluation": result,
                              "anchor": {"owner": owner_endpoint, "child": child_endpoint, "offset": offset},
                              "requires_geometry_gate": "Native DRC and full assembly checks; proximity alone is not admission."})
    return sorted(proposals, key=lambda p: (not p["evaluation"]["within_intent"],
                  p["evaluation"]["relationships"][0]["loop_proxy_mm"]))


def extract_native(board_path, frame=(1, 0, 0, 1, 0, 0)):
    """Lazily extract numbered native copper contours, nets, faces and courtyards.

    ``frame`` is [a,b,c,d,tx,ty]. It must be a rigid orthonormal transform
    (reflection allowed), never a rescaling. Stack thickness is native data.
    Native SWIG registry is pinned locally without importing project helpers.
    """
    import sys
    import pcbnew as k
    # Some dependent native extensions replace SWIG's process-global capsule.
    # Retain module+capsule for this extraction/process lifetime.
    for name, module in list(sys.modules.items()):
        if name.startswith("swig_runtime_data") and module is not None:
            _NATIVE_PINS.extend([module, getattr(module, "type_pointer_capsule", None)])
    a, b, c, d, tx, ty = map(float, frame)
    if not (abs(a*a+c*c-1) < 1e-7 and abs(b*b+d*d-1) < 1e-7 and abs(a*b+c*d) < 1e-7):
        raise ValueError("rigid frame required; rescaling is forbidden")
    def point(v):
        x, y = v.x/1e6, v.y/1e6
        return [a*x+b*y+tx, c*x+d*y+ty]
    def contours(poly):
        result = []
        for i in range(poly.OutlineCount()):
            chain = poly.Outline(i)
            holes = []
            for j in range(poly.HoleCount(i)):
                hole = poly.Hole(i, j)
                holes.append([point(hole.CPoint(n)) for n in range(hole.PointCount())])
            result.append({"outer": [point(chain.CPoint(n)) for n in range(chain.PointCount())], "holes": holes})
        return result
    path = Path(board_path)
    if not path.is_file():
        raise FileNotFoundError(path)
    board = k.LoadBoard(str(path))
    if board is None:
        raise ValueError("native board could not be loaded: " + str(path))
    parts = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if ref in parts:
            raise ValueError("duplicate native reference: " + ref)
        pads = {}
        for pad in fp.Pads():
            number = pad.GetNumber()
            if not number:
                continue
            polygons = {}
            for layer, face in ((k.F_Cu, "F"), (k.B_Cu, "B")):
                if pad.IsOnLayer(layer):
                    polygons[face] = contours(pad.GetEffectivePolygon(layer))
            row = {"xy": point(pad.GetPosition()), "net": pad.GetNetname(),
                   "polygons": polygons, "through": bool(pad.GetDrillSize().x)}
            if number in pads:
                # Split EP paste apertures may share a pad number. Copper
                # islands are retained; a different center is not silently lost.
                pads[number].setdefault("additional_lands", []).append(row)
            else:
                pads[number] = row
        angle = math.degrees(math.atan2(c, a)) + fp.GetOrientationDegrees() * (1 if a*d-b*c < 0 else -1)
        parts[ref] = {"origin": point(fp.GetPosition()), "angle_deg": angle,
                      "native_angle_deg": fp.GetOrientationDegrees(), "native_xy": [fp.GetPosition().x/1e6, fp.GetPosition().y/1e6],
                      "face": "B" if fp.IsFlipped() else "F", "value": fp.GetValue(),
                      "footprint": fp.GetFPIDAsString(), "pads": pads,
                      "courtyard": contours(fp.GetCourtyard(fp.GetLayer()))}
    thickness = board.GetDesignSettings().GetBoardThickness()/1e6
    return {"schema_version": SCHEMA_VERSION, "source": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "frame": list(frame),
            "stack": {"board_thickness_mm": thickness}, "parts": parts}


_NATIVE_PINS = []
