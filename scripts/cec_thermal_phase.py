"""Grid-origin sensitivity of a local multilayer hot spot at fixed electrical losses.

The enclosing board supplies temperatures on a two-cell guard. The interior
is a new solve on native geometry. No shifted result replaces a board field.
"""

import math

import numpy as np
import shapely as sh

import cec_thermal_layered as heat

PHASES = ((0, 0), (0.5, 0), (0, 0.5), (0.5, 0.5))
GUARD = 2
MAX_CELLS = 120_000
REPLAY_K = 0.05


def _footprint(model, foils, grid, center):
    """The hottest temperature unknown represents a cell, not a point sensor."""
    layer = grid.layers[center // grid.n]
    p = np.asarray(grid.point(center))
    half = np.asarray(grid.step) * 0.5
    box = sh.box(*(p - half), *(p + half))
    point = sh.Point(p)
    sheets = {}
    for net, parts in model.get("sheets", {}).items():
        pieces = [shape for name, shape, _, _ in parts if name == layer and shape.intersects(box)]
        area = sum(shape.intersection(box).area for shape in pieces)
        if area > 0:
            sheets[net] = dict(
                cell_fraction=area / box.area,
                center_in_metal=any(shape.contains(point) for shape in pieces),
            )
    return dict(
        bounds_mm=box.bounds,
        foil_fraction=foils[layer].intersection(box).area / box.area,
        center_in_foil=foils[layer].contains(point),
        loaded_sheets=sheets,
    )


def _boundary(field, start, size, phase):
    """Interpolate guard data, ignoring voids without assigning them ambient."""
    i, j = start
    parts = [
        field[:, j + dy : j + dy + size, i + dx : i + dx + size]
        for dy in range(int(phase[1] > 0) + 1)
        for dx in range(int(phase[0] > 0) + 1)
    ]
    # Only unshifted and half-cell offsets, hence equal weights.
    den = np.isfinite(parts).sum(axis=0)
    return np.divide(
        np.nansum(parts, axis=0), den, out=np.full_like(parts[0], np.nan), where=den > 0
    ).ravel()


def _window(model, foils, grid, center):
    step = np.asarray(grid.step)
    radius = max(5, math.ceil(5 / step.min()))
    n = 2 * (radius + GUARD) + 1
    if n * n * len(grid.layers) > MAX_CELLS:
        raise ValueError("phase_cell_budget")
    row, col = divmod(center % grid.n, grid.dims[0])
    start = np.array([col, row]) - n // 2
    if (start < 0).any() or (start + n >= grid.dims).any():
        raise ValueError("phase_window_at_board_edge")
    lo = np.asarray(grid.origin) + start * step
    roi = sh.box(*lo, *(lo + step * (n + 1)))
    if not model["domain"].covers(roi):
        raise ValueError("phase_window_crosses_outline")
    holes = [h for h in model["holes"] if roi.intersects(h.bore)]
    local = {name: foil.intersection(roi) for name, foil in foils.items()}
    return n, start, holes, local


def _operator(
    model, local, holes, frame, step, start, n, rays, wall_um, *, guard=GUARD, clip_outline=False
):
    lo = frame + start * step
    hi = lo + step * n
    box = domain = sh.box(*lo, *hi)
    if clip_outline:
        domain = model["domain"].intersection(box)
        if domain.is_empty or not domain.is_valid or domain.area == 0:
            raise ValueError("invalid_clipped_outline")
    inner = sh.box(*(lo + step * guard), *(hi - step * guard))
    included = []
    for hole in holes:
        if box.contains_properly(hole.bore):
            included.append(hole)
        elif box.intersects(hole.bore):
            # Never remove a partial plated link from the free interior.
            if len(hole.contacts) >= 2 and inner.intersects(hole.bore):
                raise ValueError("phase_wall_crosses_guard:" + hole.uuid)
            domain = domain.difference(hole.bore)
    if not clip_outline and domain.bounds != box.bounds:
        raise ValueError("phase_window_bounds_changed")
    foils = {name: foil.intersection(box) for name, foil in local.items()}
    sub = dict(model, holes=included, domain=domain)
    window = (frame, step, start, (n, n))
    H = heat.assemble(
        sub,
        foils,
        {},
        max(step),
        rays,
        wall_um,
        lambda *args: None,
        window=window,
        clip_outline=clip_outline,
    )
    return H, box, included


def _project(H, box, sources, loads, losses, *, deposit=None):
    """Re-bin physical centroids, wall losses and clipped land watts, never a heat image."""
    g = H["grid"]
    mask = H["mask"]
    watts = np.zeros(g.total)
    sheet = {}
    expected = 0.0
    for ref, power in loads.items():
        layer, land = sources[ref]
        clipped = land.intersection(box)
        if clipped.area > 0:
            cells, share = heat.contact(g, clipped, layer, mask[: g.n])
            partial = power * clipped.area / land.area
            np.add.at(watts, cells, partial * share)
            expected += partial
    x, y, u, v = box.bounds
    for name, (mesh, joule, wall) in losses.items():
        if deposit is None:
            a, b = mesh["x"].T
            select = (a >= x) & (a < u) & (b >= y) & (b < v)
            idx = g.planar(mesh["x"][select]) + g.n * mesh["layer"][select].astype(int)
            sheet[name] = np.bincount(idx, weights=joule[select], minlength=g.total)
            expected += joule[select].sum()
        else:
            sheet[name], clipped_watts = deposit(g, box, mesh, joule)
            expected += clipped_watts
        watts += sheet[name]
        for row, w in zip(mesh["walls"], wall, strict=True):
            if row[-1] in H["rim"]:
                cells, share = H["rim"][row[-1]]
                for layer in row[2:4]:
                    np.add.at(watts, layer * g.n + cells, share * 0.5 * w)
                expected += w
    if np.any(watts[~mask] != 0) or not math.isclose(
        watts.sum(), expected, abs_tol=1e-12, rel_tol=1e-9
    ):
        raise ValueError("unresolved_phase_deposition")
    return watts, sheet


def _solve(H, watts, guard, free, h, fraction, *, min_rise_K=0.0):
    mask = H["mask"]
    A, cooling = heat.cooling_operator(H, h, fraction)
    interior = free[mask]
    fixed = ~interior
    t = guard[mask]
    if not interior.any() or not fixed.any() or not np.isfinite(t[fixed]).all():
        raise ValueError("phase_boundary_unresolved")
    rhs = watts[mask][interior] - A[interior][:, fixed] @ t[fixed]
    t[interior], _ = heat.solve_spd(
        A[interior][:, interior], rhs, backend="cholmod" if len(rhs) >= 4000 else "direct"
    )
    residual = float(np.linalg.norm((A @ t - watts[mask])[interior]))
    edge = A[interior][:, fixed]
    export = float(t[interior] @ (-edge.sum(axis=1).A1) + (edge @ t[fixed]).sum())
    supplied = float(watts[free].sum())
    cooled = float(cooling[mask][interior] @ t[interior])
    balance = supplied - cooled - export
    if (
        not np.isfinite(t).all()
        or t.min() < min_rise_K - 1e-7
        or residual > 1e-8
        or abs(balance) > 1e-8 * max(1, abs(supplied))
    ):
        raise ValueError("phase_balance_error")
    result = np.full(mask.shape, np.nan)
    result[mask] = t
    return result, dict(
        input_W=supplied, faces_W=cooled, guard_W=export, residual_W=balance, l2_residual_W=residual
    )


def _mixed(H, holes, z, wall_um, sheet, temp, free, layer):
    """Witness co-located sheet losses and barrel flux, not electrical contact."""
    g = H["grid"]
    shift = g.layers.index(layer) * g.n
    rows = []
    for hole in holes:
        if hole.uuid not in H["rim"] or layer not in hole.contacts:
            continue
        cells, share = H["rim"][hole.uuid]
        here = shift + cells
        if not free[here].any():
            continue
        for a, b in zip(hole.contacts, hole.contacts[1:]):
            if layer not in (a, b):
                continue
            other = b if layer == a else a
            end = g.layers.index(other) * g.n + cells
            conductance = (
                (heat.K_CU - heat.K_FR4) * hole.perimeter * wall_um * 1e-9 / abs(z[a] - z[b])
            )
            flow = conductance * share * (temp[here] - temp[end])
            for name, q in sheet.items():
                if name == hole.net:
                    continue
                shared = free[here] & (q[here] > 0)
                if shared.any():
                    rows.append(
                        dict(
                            uuid=hole.uuid,
                            wall_net=hole.net,
                            xy_mm=hole.xy,
                            from_layer=layer,
                            to_layer=other,
                            sheet_net=name,
                            shared_cell_sheet_W=float(q[here][shared].sum()),
                            shared_cell_wall_W=float(flow[shared].sum()),
                        )
                    )
    rows.sort(key=lambda v: abs(v["shared_cell_wall_W"]), reverse=True)
    return dict(count=len(rows), largest=rows[:8])


def review(model, foils, sources, scenario, grid, field, watts, losses, rays, fraction):
    """Keep the raw solve even if the local numerical challenge is unavailable."""
    cases = []
    findings = []
    center = int(np.nanargmax(field))
    raw = float(field.ravel()[center])
    layer = grid.layers[center // grid.n]
    result = dict(
        method="local_frozen_loss_half_cell_v1",
        complete=False,
        cases=cases,
        raw_rise_K=raw,
        findings=findings,
        replay_tolerance_K=REPLAY_K,
    )
    try:
        result["raw_peak_cell"] = _footprint(model, foils, grid, center)
        n, start, holes, local = _window(model, foils, grid, center)
        step = np.asarray(grid.step)
        wall = scenario["t_plating_um"]
        result.update(window_cells=n, guard_cells=GUARD)
        inside = np.zeros((len(grid.layers), n, n), bool)
        inside[:, GUARD:-GUARD, GUARD:-GUARD] = True
        for phase in PHASES:
            frame = grid.origin + step * phase
            H, box, drilled = _operator(model, local, holes, frame, step, start, n, rays, wall)
            g = H["grid"]
            free = H["mask"] & inside.ravel()
            guard = _boundary(field, start, n, phase)
            power, sheet = _project(H, box, sources, scenario.get("component_power", {}), losses)
            if phase == (0, 0):
                original = _boundary(watts.reshape(field.shape), start, n, phase)
                if not np.array_equal(
                    np.isfinite(guard[inside.ravel()]), H["mask"][inside.ravel()]
                ):
                    raise ValueError("phase_replay_material_mismatch")
                if np.abs(power[free] - original[free]).sum() > 1e-8:
                    raise ValueError("phase_replay_power_mismatch")
            temp, energy = _solve(H, power, guard, free, scenario["h_eff"], fraction)
            peak = int(np.argmax(np.where(free, temp, -np.inf)))
            rise = float(temp[peak])
            cases.append(
                dict(
                    offset_cells=phase,
                    peak_mm=g.point(peak),
                    peak_layer=g.layers[peak // g.n],
                    rise_K=rise,
                    energy=energy,
                    thermal_cut_cells=H["cut_cells"],
                    mixed_wall_cells=_mixed(H, drilled, model["z"], wall, sheet, temp, free, layer),
                )
            )
            if phase == (0, 0):
                result["replay_error_K"] = float(np.max(abs(temp[free] - guard[free])))
                if result["replay_error_K"] > REPLAY_K:
                    raise ValueError("phase_replay_temperature_mismatch")
        values = [raw] + [case["rise_K"] for case in cases]
        result.update(complete=True, spread_K=max(values) - min(values), worst_rise_K=max(values))
        if result["spread_K"] > 1.0:
            findings.append("grid_phase_temperature_change")
        if any(c["peak_layer"] != layer for c in cases):
            findings.append("grid_phase_layer_changed")
        if any(
            math.dist(c["peak_mm"], grid.point(center)) > max(1.0, 2 * max(step)) for c in cases
        ):
            findings.append("grid_phase_hotspot_moved")
    except (ValueError, ImportError, ArithmeticError, sh.errors.GEOSException) as exc:
        findings.append("grid_phase_unassessed")
        result["reason"] = f"{type(exc).__name__}: {exc}"
    return result
