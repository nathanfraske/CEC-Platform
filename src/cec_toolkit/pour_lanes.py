"""Discover local cuts from saved material. All dimensions in mm.

Delaunay sites propose opposing edges. Only projected, locally minimal cuts
on the original boundary survive. A localized aperture can occur on a
globally connected sheet. Neither proximity nor a cut assigns current.
"""

from collections import defaultdict
import json
import math

import numpy as np
import shapely as sh

# Work limits bound Delaunay memory and the number of expensive geometry queries.
MAX_SITES = 32000
MAX_BOARD_SITES = 240000
MAX_CUTS = 1600
SAMPLE_MM = 0.25
MIN_WIDTH = 0.01
MAX_GAP = 0.6
MAX_WITNESSES = 128


def _sites(poly):
    return int(sh.get_num_coordinates(poly)) + math.ceil(poly.length / SAMPLE_MM)


def _cuts(poly):
    from scipy.spatial import Delaunay

    xy = []
    nxt = []
    for ring in sh.get_rings(poly):
        coords = sh.get_coordinates(sh.segmentize(ring, SAMPLE_MM))[:-1]
        start = len(nxt)
        xy.append(coords)
        nxt.extend(range(start + 1, start + len(coords)))
        nxt.append(start)
    xy = np.concatenate(xy)
    after = np.asarray(nxt)
    before = np.argsort(after)
    tri = Delaunay(xy).simplices
    # Each directed edge in a triangle proposes a vertex against the
    # opposite vertex and the two original segments incident there.
    i, j = tri.ravel(), np.roll(tri, 1, axis=1).ravel()
    i, j = np.tile(i, 2), np.r_[j, before[j]]
    a = xy[i]
    b = xy[j]
    c = xy[after[j]]
    s = c - b

    def dot(x, y):
        return np.einsum("ij,ij->i", x, y)

    t = np.clip(dot(a - b, s) / np.maximum(dot(s, s), 1e-24), 0, 1)
    q = b + s * t[:, None]
    d = q - a
    # Neither end can slide along an incident edge to shorten the cut.
    tol = 1e-10
    ok = (
        (dot(d, d) >= MIN_WIDTH**2)
        & (dot(d, xy[before[i]] - a) <= tol)
        & (dot(d, xy[after[i]] - a) <= tol)
    )
    ok &= (t > 1e-9) | (dot(d, xy[before[j]] - b) >= -tol)
    ok &= (t < 1 - 1e-9) | (dot(d, xy[after[after[j]]] - c) >= -tol)
    if not ok.any():
        return []
    p, q = a[ok], q[ok]
    mid = (p + q) / 2
    # Deduplicate reverse witnesses before validating the open disk. Use
    # rounding only for grouping. Never round or offset the actual material.
    u = np.unique(np.round(mid, 6), axis=0, return_index=True)[1]
    if len(u) > MAX_CUTS * 4:
        raise ValueError("boundary_candidate_budget")
    p, q, mid = p[u], q[u], mid[u]
    widths = np.linalg.norm(q - p, axis=1)
    centers = sh.points(mid)
    rim = poly.boundary
    inside = sh.contains(poly, centers)
    good = sh.distance(centers, rim) >= widths / 2 - 1e-8
    # Reject spokes inside another island later against the complete field.
    good &= inside | (widths <= MAX_GAP)
    if good.sum() > MAX_CUTS:
        raise ValueError("boundary_cut_budget")
    cuts = []
    groups = defaultdict(list)
    for idx in np.flatnonzero(good):
        x, y = sorted((tuple(p[idx]), tuple(q[idx])))
        v = (np.asarray(y) - x) / widths[idx]
        group = (
            bool(inside[idx]),
            round(widths[idx], 6),
            *v.round(5),
            round(float(v @ mid[idx]), 5),
        )
        groups[group].append(idx)
    # Use the center of a parallel plateau. Do not combine separate necks.
    for indices in groups.values():
        ordered = sorted(indices, key=lambda i: tuple(mid[i]))
        for ids in np.split(
            ordered,
            np.where(np.linalg.norm(np.diff(mid[ordered], axis=0), axis=1) > SAMPLE_MM + 1e-6)[0]
            + 1,
        ):
            i = ids[0]
            center = (mid[ids[0]] + mid[ids[-1]]) / 2
            ends = np.array([p[i], q[i]]) + center - mid[i]
            if len(ids) > 1 and (
                max(sh.distance(sh.points(ends), rim)) > 1e-8
                or rim.distance(sh.Point(center)) < widths[i] / 2 - 1e-8
                or poly.contains(sh.Point(center)) != inside[i]
            ):
                center, ends = mid[i], np.array([p[i], q[i]])
            cuts.append((center, float(widths[i]), bool(inside[i]), ends))
    return sorted(cuts, key=lambda c: (c[1], *c[0]))


def _shoulders(poly, center, width, ends):
    # Both sides must open into broader metal. Exclude rounded ends,
    # a constant-width strip and the tip of a one-sided relief.
    normal = (ends[1] - ends[0]) / width
    tangent = np.array([-normal[1], normal[0]])
    rays = np.array(
        [
            tangent,
            tangent + 0.65 * normal,
            tangent - 0.65 * normal,
            tangent + 1.2 * normal,
            tangent - 1.2 * normal,
        ]
    )
    sizes = []
    for sign in (-1, 1):
        targets = center + sign * width * np.vstack(
            [rays * d for d in (0.45, 0.75, 1.5, 2.25, 3.0)]
        )
        lines = sh.linestrings(np.stack([np.tile(center, (len(targets), 1)), targets], axis=1))
        reachable = sh.contains(poly, lines)
        if not reachable.any():
            return None
        clear = sh.distance(poly.boundary, sh.points(targets[reachable]))
        sizes.append(float(clear.max() * 2))
        if sizes[-1] < width * 1.1:
            return None
    return sizes


def _blockers(board, k, layer):
    # Include drilled holes even on a foil on which the land is unflashed.
    lid = board.GetLayerID(layer)
    items = []
    shapes = []
    from cec_assembly_envelope import polygon_from_native

    for item in [*board.GetTracks(), *board.GetPads()]:
        via = isinstance(item, k.PCB_VIA)
        if not via and not isinstance(item, k.PAD):
            continue
        if not item.IsOnLayer(lid) and (via or not item.HasHole()):
            continue
        pos = item.GetPosition()
        at = (pos.x / 1e6, pos.y / 1e6)
        if via:
            diameter = item.GetWidth(lid) if item.FlashLayer(lid) else item.GetDrillValue()
            shape = sh.Point(at).buffer(diameter / 2e6, quad_segs=16)
            label = "via"
        else:
            if item.IsOnLayer(lid) and item.FlashLayer(lid):
                # A land may have custom graphics. Avoid substituting its box.
                p = k.SHAPE_POLY_SET()
                item.TransformShapeToPolygon(p, lid, 0, 1000, k.ERROR_INSIDE)
            elif item.HasHole():
                p = k.SHAPE_POLY_SET()
                if not item.TransformHoleToPolygon(p, 0, 1000, k.ERROR_OUTSIDE):
                    continue
            else:
                continue
            shape = polygon_from_native(p)
            label = item.GetParentFootprint().GetReference() + "." + item.GetNumber()
        if shape.is_empty or not shape.is_valid:
            continue
        items.append(
            dict(
                kind="via" if via else "pad",
                name=label,
                at_mm=at,
                net=item.GetNetname(),
                uuid=item.m_Uuid.AsString(),
            )
        )
        shapes.append(shape)
    return sh.STRtree(shapes), items


def _obstruction(center, gap, ends, tree, items, net):
    # Search across the interruption. Group a bank of adjacent vias on
    # one side with a second obstacle bounding the other side.
    point = sh.Point(center)
    n = (ends[1] - ends[0]) / gap
    tangent = np.array([-n[1], n[0]])
    nearby = []
    for i in tree.query(point, predicate="dwithin", distance=1.0):
        item = items[i]
        if item["net"] == net:
            continue
        delta = np.asarray(item["at_mm"]) - center
        side = float(delta @ tangent)
        if abs(side) < 0.05 or abs(delta @ n) > abs(side) * 1.6:
            continue
        distance = tree.geometries[i].distance(point)
        if distance < gap / 2 - 1e-5:
            continue
        nearby.append((side, distance, item))
    if not nearby or not min(v[0] for v in nearby) < 0 < max(v[0] for v in nearby):
        return []
    if not any(row["kind"] == "via" for _, _, row in nearby):
        return []
    return [
        dict(row, clearance_to_gap_center_mm=dist)
        for _, dist, row in sorted(nearby, key=lambda t: (t[1], t[-1]["uuid"]))
    ]


def _section_support(poly, site):
    """Keep other islands on the same net out of the branch comparison."""
    a = int(site["section_axis"] == "y")
    b = 1 - a
    anchor = site["at_mm"]
    if site["type"] == "pour_lane_interruption":
        # Sample the arms beside the obstruction rather than inside its gap.
        def score(item):
            return item["kind"] == "pad", abs(item["at_mm"][a] - site["at_mm"][a])

        anchor = max(site["obstruction_candidates"], key=score)["at_mm"]
    ends = [list(anchor), list(anchor)]
    ends[0][b] -= 6
    ends[1][b] += 6
    section = poly.intersection(sh.LineString(ends))
    site["section_anchor_mm"] = anchor
    site["same_component_intervals_mm"] = [
        [line.bounds[b], line.bounds[b + 2]] for line in sh.get_parts(section) if line.length > 1e-8
    ]


def _measure(poly, net, layer, component, field, blockers):
    sh.prepare(poly)
    cuts = _cuts(poly)
    rows = []
    for center, width, inside, ends in cuts:
        point = sh.Point(center)
        rec = dict(
            at_mm=center.tolist(),
            endpoints_mm=ends.tolist(),
            component=component,
            layer=layer,
            net=net,
        )
        if inside:
            shoulder = _shoulders(poly, center, width, ends)
            if not shoulder:
                continue
            # Report topological significance independently of narrowness.
            slit = sh.LineString(ends).buffer(1e-5, cap_style="square")
            areas = sorted(
                [p.area for p in sh.get_parts(poly.difference(slit)) if p.area > 1e-8], reverse=True
            )
            separates = len(areas) > 1
            if separates and areas[1] < max(0.05, width * width * 0.25):
                continue
            rec.update(
                type="pour_throat",
                width_mm=width,
                shoulder_widths_mm=shoulder,
                smaller_side_mm2=areas[1] if separates else None,
                separates_component=separates,
                contraction=min(shoulder) / width,
                section_axis="x"
                if abs(ends[1, 1] - ends[0, 1]) >= abs(ends[1, 0] - ends[0, 0])
                else "y",
            )
        else:
            if field.distance(point) < width / 2 - 1e-8:
                continue
            # Distinct local arms of ONE connected polygon. Never infer an
            # open or a broken parallel connection from a projection alone.
            local = sh.get_parts(poly.intersection(point.buffer(max(0.60, 2 * width))))
            nearest = [
                {
                    i
                    for i, g in enumerate(local)
                    if g.area >= 0.015 and g.distance(sh.Point(e)) < 1e-7
                }
                for e in ends
            ]
            if not all(nearest) or set.intersection(*nearest):
                continue
            nearby = _obstruction(center, width, ends, *blockers(), net)
            if not nearby:
                continue
            rec.update(
                type="pour_lane_interruption",
                gap_mm=width,
                global_continuity=True,
                obstruction_candidates=nearby,
                native_uuids=[v["uuid"] for v in nearby],
                section_axis="x"
                if abs(ends[1, 1] - ends[0, 1]) >= abs(ends[1, 0] - ends[0, 0])
                else "y",
            )
        _section_support(poly, rec)
        rows.append(rec)
    return rows


def _declarations(path):
    sibling = path.with_name("pcb-intent.json")
    roles = defaultdict(set)
    if not sibling.is_file():
        return roles
    try:
        infos = json.loads(sibling.read_text(encoding="utf-8-sig")).get("connections", {})
        for row in infos.values():
            if row.get("role") in ("power", "return", "kelvin", "supply", "ground"):
                roles[row["net"]].add(row["role"])
                if row.get("force"):
                    roles[row["net"]].add("force")
    except (ValueError, TypeError, KeyError, AttributeError):
        # Used only for prioritizing bounded work. Never grant coverage from it.
        return defaultdict(set)
    return roles


def _rank(row):
    if row["type"] == "pour_lane_interruption":
        return (0, row["gap_mm"])
    return (1 if row["separates_component"] else 2, row["width_mm"])


def _keep(rows):
    # Suppress repeated samples on one flat throat. The order is stable.
    kept = []
    for row in sorted(rows, key=lambda r: (_rank(r), r["at_mm"])):
        if any(
            r["type"] == row["type"]
            and r["component"] == row["component"]
            and abs(_rank(r)[1] - _rank(row)[1]) < 1e-5
            and math.dist(r["at_mm"], row["at_mm"]) < max(0.05, _rank(row)[1] / 2)
            for r in kept
        ):
            continue
        kept.append(row)
        if len(kept) > MAX_WITNESSES:
            break
    return kept


def survey(board, k, path, measured, requested=()):
    """Every selected positive field is eligible, including Kelvin force nets."""
    from cec_thermal2d import STD_CU_LAYERS

    roles = _declarations(path)
    priority = set(requested)
    order = sorted(measured, key=lambda key: (key[1] not in priority, key[1] not in roles, key))
    inventory = {}
    rows = []
    remaining = MAX_BOARD_SITES
    observations = []
    for layer, net in order:
        data, pieces = measured[layer, net]
        field = dict(
            layer=layer,
            net=net,
            roles=sorted(roles[net]),
            status="scanned",
            issues=[],
            components_scanned=0,
            selected_sites=[],
            electrical_status="unassessed",
        )
        rows.append(field)
        if data["status"] != "measured":
            field.update(status="unassessed", issues=[data["status"]])
            continue
        if not pieces:
            field["status"] = "empty"
            continue

        def blockers():
            if layer not in inventory:
                inventory[layer] = _blockers(board, k, layer)
            return inventory[layer]

        cuts = []
        geometry = sh.GeometryCollection(pieces)
        for i, part in enumerate(pieces):
            if part.area < 0.05:
                field["below_area_floor"] = field.get("below_area_floor", 0) + 1
                continue
            cost = _sites(part)
            if cost > MAX_SITES or cost > remaining:
                field["issues"].append(
                    dict(
                        component=i,
                        reason="component_site_limit" if cost > MAX_SITES else "board_site_limit",
                    )
                )
                continue
            remaining -= cost
            try:
                cuts.extend(_measure(part, net, layer, i, geometry, blockers))
                field["components_scanned"] += 1
            except Exception as exc:
                field["issues"].append(dict(component=i, reason=f"{type(exc).__name__}: {exc}"))
        if field.get("below_area_floor"):
            field["issues"].append("components_below_area_floor")
        kept = _keep(cuts)
        if len(kept) > MAX_WITNESSES:
            field["issues"].append("witness_limit")
            kept = kept[:MAX_WITNESSES]
        if field["issues"]:
            field["status"] = "partial" if field["components_scanned"] else "unassessed"
        for row in kept:
            row.update(
                severity="advisory", zone_uuids=data["zone_uuids"], electrical_status="unassessed"
            )
        series = [r for r in kept if r.get("separates_component")]
        field["minimum_detected_separating_width_mm"] = min(
            (r["width_mm"] for r in series), default=None
        )
        field["selected_sites"] = kept
        observations.extend(kept)
    incomplete = sum(r["status"] in ("partial", "unassessed") for r in rows)
    return dict(
        fields=rows,
        coverage="partial" if incomplete else "screened" if rows else "unassessed",
        native_layer_names={
            STD_CU_LAYERS.get(lid, str(lid)): board.GetLayerName(lid)
            for lid in board.GetEnabledLayers().CuStack()
        },
        unassessed_or_partial_fields=incomplete,
        advisories=advisories(observations),
        electrical_status="unassessed",
        minimum_width_mm=MIN_WIDTH,
        sampling_mm=SAMPLE_MM,
        area_floor_mm2=0.05,
        gap_search_mm=MAX_GAP,
        scope="Local saved-fill cuts. Minimum among detected separating sites, not a global width proof. "
        "Nearby foreign lands and holes are candidates. No attribution of cause or electrical open. "
        "No inferred current, ampacity, process clearance or release authority.",
        release_authority=False,
    )


def advisories(observations):
    groups = defaultdict(list)
    for row in observations:
        if row["type"] == "pour_lane_interruption" or (
            row["separates_component"]
            and row["contraction"] >= 1.3
            and row["smaller_side_mm2"] >= max(0.25, 2 * row["width_mm"] ** 2)
        ):
            groups[row["net"], row["layer"], row["type"]].append(row)
    return [r for group in groups.values() for r in sorted(group, key=_rank)[:3]]


def estimate_width(pieces, common, resolve):
    """Bracket the widest disk path, including the endpoint access constraint."""
    shape = [pieces[i] for i in common]
    if not shape:
        return dict(status="disconnected", lower_mm=0.0, upper_mm=0.0)
    if sum(sh.get_num_coordinates(s) for s in shape) > MAX_SITES:
        return dict(status="unassessed", reason="component_site_limit")
    low = 0.0
    high = max(min(g.bounds[2] - g.bounds[0], g.bounds[3] - g.bounds[1]) for g in shape)
    for _ in range(24):
        if high - low <= 0.001:
            break
        mid = (low + high) / 2
        cores = [
            p
            for g in shape
            for p in sh.get_parts(g.buffer(-mid / 2, quad_segs=32))
            if p.geom_type == "Polygon" and not p.is_empty and p.area > 0
        ]
        if cores and resolve(cores):
            low = mid
        else:
            high = mid
    return dict(
        status="estimated",
        lower_mm=low,
        upper_mm=high,
        basis="Saved-fill disk erosion with both declared contacts. May be limited by endpoint clearance.",
    )
