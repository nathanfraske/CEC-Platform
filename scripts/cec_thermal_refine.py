"""Nested thermal checks around a coupled board peak at fixed electrical loss.

Every child mesh uses physical element intersections, new drilled rim samples
and the enclosing temperature field. No derived temperature replaces a raw one.
"""

import math
import numpy as np
import shapely as sh

import cec_thermal_phase as phase

FACTORS = (2, 3, 4)
GUARD = 4
RAYS = 32
MAX_CELLS = 150_000
MAX_ELEMENTS = 500_000
MAX_INTERSECTIONS = 2_000_000


def _local_losses(losses, region, holes):
    """Bound the work before creating GEOS polygons or allocating candidate pairs."""
    x, y, u, v = region.bounds
    ids = {hole.uuid for hole in holes}
    result = {}
    remaining = MAX_ELEMENTS
    for net, (mesh, q, wall) in losses.items():
        vertices = mesh["elements"]
        # Include elements whose centroid lies outside the region.
        take = []
        for i in range(0, len(q), 65536):
            a, b = vertices[i : i + 65536].transpose(2, 0, 1)
            hits = (
                (a.max(axis=1) > x)
                & (b.max(axis=1) > y)
                & (a.min(axis=1) < u)
                & (b.min(axis=1) < v)
            )
            remaining -= int(hits.sum())
            if remaining < 0:
                raise ValueError("local_element_budget")
            take.append(i + np.flatnonzero(hits))
        index = np.concatenate(take) if take else np.empty(0, int)
        keys = [i for i, w in enumerate(mesh["walls"]) if w[-1] in ids]
        local = dict(
            x=mesh["x"][index],
            layer=mesh["layer"][index],
            elements=vertices[index],
            walls=[mesh["walls"][i] for i in keys],
        )
        result[net] = local, q[index], np.asarray(wall)[keys]
    return result


def _deposit(g, box, mesh, joule, *, components=None, splits=None):
    """Transfer a constant P1 element loss density by physical overlap in mm²."""
    p = mesh["elements"]
    layer = mesh["layer"].astype(int) * g.n
    total = np.zeros(g.total)
    if not len(p):
        return total, 0.0
    nx, ny = g.dims
    low, high = p.min(axis=1), p.max(axis=1)
    lo = np.floor((low - g.origin) / g.step).astype(int)
    hi = np.floor((high - g.origin) / g.step).astype(int)
    contained = ((lo == hi) & (lo >= 0) & (hi < g.dims)).all(axis=1)
    if contained.any():
        # A connected triangle inside one cell cannot span two separated
        # pieces of drilled substrate. Use its own fragment's host.
        dest = g.planar(mesh["x"][contained]) + layer[contained]
        np.add.at(total, dest, joule[contained])
    expected = float(joule[contained].sum())
    lo = np.maximum(lo, 0)
    hi = np.minimum(hi, [nx - 1, ny - 1])
    dims = np.maximum(hi - lo + 1, 0)
    count = dims[:, 0] * dims[:, 1]
    hits = np.flatnonzero((count > 0) & ~contained)
    if count[hits].sum() > MAX_INTERSECTIONS:
        raise ValueError("local_intersection_budget")
    # Explicit intersection also bounds the loss of each clipped triangle.
    # Do not renormalize partial triangles to the power of a complete element.
    for start in range(0, len(hits), 4096):
        pick = hits[start : start + 4096]
        n = count[pick]
        if n.sum() > 250000:
            raise ValueError("local_intersection_batch_budget")
        triangles = sh.polygons(p[pick])
        area = sh.area(triangles)
        if (area <= 0).any():
            raise ValueError("local_degenerate_element")
        clipped = area.copy()
        edge = ((low[pick] < box.bounds[:2]) | (high[pick] > box.bounds[2:])).any(axis=1)
        clipped[edge] = sh.area(sh.intersection(triangles[edge], box))
        expected += float(joule[pick] @ (clipped / area))
        row = np.repeat(np.arange(len(pick)), n)
        offset = np.arange(len(row)) - np.repeat(n.cumsum() - n, n)
        j, i = np.divmod(offset, dims[pick[row], 0])
        i += lo[pick[row], 0]
        j += lo[pick[row], 1]
        dest = j * nx + i
        squares = g.boxes(i, j)
        portions = sh.area(sh.intersection(triangles[row], squares))
        assigned = g.cuts.assigned[dest] if g.cuts is not None else np.zeros(len(dest), bool)
        src = pick[row]
        direct = ~assigned & (portions > 0)
        cells = dest[direct] + layer[src[direct]]
        watts = joule[src[direct]] * portions[direct] / area[row[direct]]
        np.add.at(total, cells, watts)
        if components is not None:
            # Intersection of a triangle with this rectangular window
            # is connected. Never assume the same of an entire clipped net.
            low_id = np.full(len(pick), g.total)
            high_id = np.full(len(pick), -1)
            loaded = watts > 1e-12
            labels = components[cells[loaded]]
            np.minimum.at(low_id, row[direct][loaded], labels)
            np.maximum.at(high_id, row[direct][loaded], labels)
        for k in np.flatnonzero(assigned & (portions > 0)):
            w = 0.0
            for host, part in g.cuts.groups[dest[k]]:
                shared = part.intersection(triangles[row[k]]).area
                w += shared
                cell = host + layer[src[k]]
                power = joule[src[k]] * shared / area[row[k]]
                total[cell] += power
                if components is not None and power > 1e-12:
                    low_id[row[k]] = min(low_id[row[k]], components[cell])
                    high_id[row[k]] = max(high_id[row[k]], components[cell])
            portions[k] = w
        if components is not None:
            split = high_id > low_id
            splits["elements"] += int(split.sum())
            splits["loaded_W"] += float(joule[pick[split]] @ (clipped[split] / area[split]))
            for i in pick[split][: max(0, 4 - len(splits["examples"]))]:
                splits["examples"].append(
                    dict(centroid_mm=mesh["x"][i].tolist(), layer=g.layers[int(mesh["layer"][i])])
                )
        received = np.bincount(row, weights=portions, minlength=len(pick))
        if not np.allclose(received, clipped, rtol=1e-7, atol=1e-14):
            raise ValueError("local_element_area_mismatch")
    if not math.isclose(float(total.sum()), expected, rel_tol=1e-9, abs_tol=1e-12):
        raise ValueError("local_element_watt_mismatch")
    return total, expected


def _interpolate(field, start, n, offset, factor, *, clip_outline=False):
    """Bilinear guard temperatures at child centers, excluding parent voids."""
    xy = (
        np.asarray(start)[:, None] + np.asarray(offset)[:, None] + np.arange(n) + 0.5
    ) / factor - 0.5
    base = np.floor(xy).astype(int)
    if not clip_outline and (np.any(base < 0) or np.any(base[:, -1] + 1 >= field.shape[:0:-1])):
        raise ValueError("local_guard_outside_parent")
    x, y = base
    u, v = xy - base
    num = np.zeros((len(field), n, n))
    den = np.zeros_like(num)
    for i, wx in enumerate((1 - u, u)):
        for j, wy in enumerate((1 - v, v)):
            u0, v0 = x + i, y[:, None] + j
            rows, cols = field.shape[1:]
            values = field[:, v0.clip(0, rows - 1), u0.clip(0, cols - 1)]
            weights = wy[:, None] * wx
            valid = np.isfinite(values) & (u0 >= 0) & (u0 < cols) & (v0 >= 0) & (v0 < rows)
            num += np.where(valid, values, 0.0) * weights
            den += valid * weights
    return np.divide(num, den, where=den > 0, out=np.full_like(num, np.nan)).ravel()


def _windows(grid, center):
    # Keep the physical interior approximately fixed across all three pitches.
    radius_cells = (math.isqrt(MAX_CELLS // len(grid.layers)) - 1) // 2 - GUARD
    radius = min(3.0, radius_cells * min(grid.step) / max(FACTORS))
    row, col = divmod(center % grid.n, grid.dims[0])
    for factor in FACTORS:
        step = np.asarray(grid.step) / factor
        half = round(radius / min(step))
        n = 2 * (half + GUARD) + 1
        if half < 4 or n * n * len(grid.layers) > MAX_CELLS:
            raise ValueError("local_window_budget")
        start = np.array([col, row]) * factor + factor // 2 - n // 2
        yield factor, step, start, n


def _measure(
    model,
    local,
    holes,
    sources,
    scenario,
    field,
    losses,
    fraction,
    frame,
    step,
    start,
    n,
    offset,
    factor,
    layer,
    *,
    clip_outline=False,
    min_rise_K=0.0,
):
    wall = scenario["t_plating_um"]
    H, box, drilled = phase._operator(
        model,
        local,
        holes,
        frame,
        step,
        start,
        n,
        RAYS,
        wall,
        guard=GUARD,
        clip_outline=clip_outline,
    )
    g = H["grid"]
    inside = np.zeros((len(field), n, n), bool)
    inside[:, GUARD:-GUARD, GUARD:-GUARD] = True
    free = H["mask"] & inside.ravel()
    guard = _interpolate(field, start, n, offset, factor, clip_outline=clip_outline)
    loads = scenario.get("component_power", {})
    splits = dict(elements=0, loaded_W=0.0, examples=[])

    def deposit(grid, window, mesh, joule):
        return _deposit(grid, window, mesh, joule, components=H["copper_components"], splits=splits)

    power, sheet = phase._project(H, box, sources, loads, losses, deposit=deposit)
    temp, energy = phase._solve(
        H, power, guard, free, scenario["h_eff"], fraction, min_rise_K=min_rise_K
    )
    peak = int(np.argmax(np.where(free, temp, -np.inf)))
    case = dict(
        offset_cells=offset,
        peak_mm=g.point(peak),
        peak_layer=g.layers[peak // g.n],
        rise_K=float(temp[peak]),
        energy=energy,
        split_lateral_elements=splits,
        thermal_cut_cells=H["cut_cells"],
        mixed_wall_cells=phase._mixed(H, drilled, model["z"], wall, sheet, temp, free, layer),
    )
    # Change only the transfer rule in one paired solve.
    if factor == FACTORS[-1] and offset == (0, 0):
        try:
            reference, _ = phase._project(H, box, sources, loads, losses)
            alternate, e = phase._solve(
                H, reference, guard, free, scenario["h_eff"], fraction, min_rise_K=min_rise_K
            )
            centroid = float(alternate[free].max())
            case["centroid_control"] = dict(
                rise_K=centroid, energy=e, change_K=centroid - case["rise_K"]
            )
        except (ValueError, ArithmeticError, ImportError, sh.errors.GEOSException) as exc:
            # The overlap solve already succeeded. Preserve that peak, and
            # continue the other phases even if this control was refused.
            case["centroid_refusal"] = f"{type(exc).__name__}: {exc}"
    return case


def refine_peak(
    model,
    foils,
    sources,
    scenario,
    grid,
    field,
    losses,
    fraction,
    log,
    *,
    allow_edge=False,
    min_rise_K=0.0,
):
    """Resolve the hottest cell using the final coupled iteration's electrical field."""
    center = int(np.nanargmax(field))
    raw = float(field.ravel()[center])
    layer = grid.layers[center // grid.n]
    levels = []
    findings = set()
    result = dict(
        method="nested_frozen_element_overlap_v1",
        raw_rise_K=raw,
        complete=False,
        levels=levels,
        rays=RAYS,
        guard_cells=GUARD,
    )
    try:
        windows = list(_windows(grid, center))
        lo = np.min([step * start for _, step, start, n in windows], axis=0) + grid.origin
        hi = (
            np.max([step * (start + n + 0.5) for _, step, start, n in windows], axis=0)
            + grid.origin
        )
        region = sh.box(*(lo - 0.01), *(hi + 0.01))
        edge = not model["domain"].covers(region)
        if edge and not allow_edge:
            raise ValueError("local_window_at_board_edge")
        options = {}
        if allow_edge:
            result["clipped_to_outline"] = edge
            options = dict(clip_outline=edge, min_rise_K=min_rise_K)
        holes = [h for h in model["holes"] if region.intersects(h.bore)]
        local = {name: g.intersection(region) for name, g in foils.items()}
        frozen = _local_losses(losses, region, holes)
        previous = None
        for factor, step, start, n in windows:
            log("local peak", factor, "spacing mm", step.tolist())
            level = dict(factor=factor, spacing_mm=step.tolist(), window_cells=n, cases=[])
            levels.append(level)
            for offset in phase.PHASES:
                frame = grid.origin + step * offset
                case = _measure(
                    model,
                    local,
                    holes,
                    sources,
                    scenario,
                    field,
                    frozen,
                    fraction,
                    frame,
                    step,
                    start,
                    n,
                    offset,
                    factor,
                    layer,
                    **options,
                )
                level["cases"].append(case)
                if case["split_lateral_elements"]["elements"]:
                    findings.add("local_lateral_copper_fragmented")
                if "centroid_refusal" in case:
                    result["reason"] = case["centroid_refusal"]
                    findings.update(("centroid_control_unassessed", "local_refinement_unassessed"))
                if case["peak_layer"] != layer:
                    findings.add("local_peak_layer_changed")
                if math.dist(case["peak_mm"], grid.point(center)) > max(1.0, 2 * max(grid.step)):
                    findings.add("local_hotspot_moved")
                if abs(case.get("centroid_control", {}).get("change_K", 0.0)) > 1:
                    findings.add("local_loss_transfer_change")
            values = np.array([c["rise_K"] for c in level["cases"]])
            level.update(worst_rise_K=float(values.max()), spread_K=float(np.ptp(values)))
            if level["spread_K"] > 1:
                findings.add("local_phase_temperature_change")
            if previous is not None:
                level["changes_K"] = (values - previous).tolist()
                if np.max(np.abs(values - previous)) > 1:
                    findings.add("local_pitch_temperature_change")
            previous = values
        result["finest_change_from_raw_K"] = float(previous[0]) - raw
        if np.max(np.abs(previous - raw)) > 1:
            findings.add("local_peak_differs_from_board")
        result["complete"] = "centroid_control_unassessed" not in findings
    except (ValueError, ArithmeticError, ImportError, sh.errors.GEOSException) as exc:
        result["reason"] = f"{type(exc).__name__}: {exc}"
        findings.add("local_refinement_unassessed")
    result["findings"] = sorted(findings)
    log("local peak review", result["findings"], result.get("reason", ""))
    return result
