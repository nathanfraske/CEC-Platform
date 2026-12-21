"""Layer-resolved steady finite volumes driven by conservative element loads.

The planar stencil integrates strips reaching BOTH cell centres in one
unbroken interval on a given foil. Temperature, unlike potential, may also
spread through dielectric material. SI units except native XY and pitch (mm).
"""

import math
import numpy as np
from scipy import sparse as sp
import shapely as sh
from cec_thermal2d import K_CU, K_FR4, OZ_M
from cec_thermal_fem import solve_spd


def intervals(shape, origin, spacing, ns, rays, axis, offset=(0, 0)):
    """Even-odd scan conversion of validated disjoint polygons, with all holes."""
    if shape.is_empty:
        return (np.array([], dtype=int), np.array([]), np.array([]))
    if not shape.is_valid:
        raise ValueError("invalid_heat_sheet")
    parts = sh.get_parts(shape)
    xy, idx = sh.get_coordinates(sh.get_rings(parts), return_index=True)
    xy = (xy - np.array(origin)) / np.array(spacing)
    same = idx[1:] == idx[:-1]
    a, b = xy[:-1][same], xy[1:][same]
    y = 1 - axis
    low = np.minimum(a[:, y], b[:, y])
    high = np.maximum(a[:, y], b[:, y])
    # Crop integer scan lines in the parent frame. Recentring coordinates
    # first can move a ray lying on a horizontal or vertical edge by one ulp.
    begin, end = offset[y] * rays, (offset[y] + ns) * rays
    first = np.ceil(low * rays - 0.5).astype(np.int64).clip(begin, end)
    last = np.ceil(high * rays - 0.5).astype(np.int64).clip(begin, end)
    n = last - first
    if n.sum() > 10000000:
        raise ValueError("thermal_ray_budget")
    j = np.repeat(np.arange(len(n)), n)
    line = first[j] + np.arange(len(j)) - np.repeat(n.cumsum() - n, n)
    x = a[j, axis] + (b[j, axis] - a[j, axis]) * (
        ((line + 0.5) / rays - a[j, y]) / (b[j, y] - a[j, y])
    )
    order = np.lexsort((x, line))
    if len(order) % 2 or not np.array_equal(line[order[::2]], line[order[1::2]]):
        raise ValueError("unpaired_foil_edges")
    return (
        line[order[::2]] // rays - offset[y],
        x[order[::2]] - offset[axis],
        x[order[1::2]] - offset[axis],
    )


def strips(shape, origin, spacing, dims, rays, axis, offset=(0, 0), *, exterior=None):
    nx, ny = dims[axis], dims[1 - axis]
    rows, lo, hi = intervals(shape, origin, spacing, ny, rays, axis, offset)
    lo, hi = lo.clip(0, nx), hi.clip(0, nx)

    def integrate(start, end, partial):
        diff = np.zeros((ny, nx + 2))
        np.add.at(diff, (rows, start), 1.0)
        np.add.at(diff, (rows, end), -1.0)
        vals = np.cumsum(diff, axis=1)
        if partial:
            np.add.at(vals, (rows, start), start - lo)
            np.add.at(vals, (rows, end), hi - end)
        return vals[:, :nx] / rays

    # Strict interior support at both ends. Point-only contacts carry no strip.
    a = np.floor(lo + 0.5).astype(int)
    b = np.maximum(a, np.ceil(hi - 1.5).astype(int))
    if exterior is not None:
        # A half-cell phase can put a centre exactly on the physical
        # outside edge. Use its one-sided interior trace only there. The
        # entire centre-to-centre strip must still be in one interval.
        # Never extend an interval ending at a slot, void or foil gap.
        for edge, coord in enumerate(exterior):
            x = (coord - origin[axis]) / spacing[axis] - offset[axis]
            i = round(x - 0.5)
            if not 0 <= i < nx or abs(x - i - 0.5) > 1e-10:
                continue
            if edge == 0:
                a[(lo == x) & (hi > i + 1.5)] = i
            else:
                b[(hi == x) & (lo < i - 0.5)] = i
        b = np.maximum(a, b)
    faces = integrate(a, b, False)
    frac = integrate(lo.astype(int), hi.astype(int), True)
    if (faces > 1 + 1e-9).any() or (frac > 1 + 1e-9).any() or (frac < -1e-9).any():
        raise ValueError("thermal_ray_overlap")
    return (faces.T, frac.T) if axis else (faces, frac)


class Grid:
    def __init__(self, domain, order, size, *, window=None, clip_outline=False):
        self.cuts = None
        x, y, u, v = domain.bounds
        self.origin = (x, y)
        if window is None:
            self.dims = (math.ceil((u - x) / size), math.ceil((v - y) / size))
            self.step = ((u - x) / self.dims[0], (v - y) / self.dims[1])
            self.frame = self.origin
            self.offset = (0, 0)
        else:
            self.frame, self.step, self.offset, self.dims = window
            lo = self.frame + np.asarray(self.step) * self.offset
            hi = lo + np.asarray(self.step) * self.dims
            if clip_outline:
                # Keep the original material boundary on a padded lattice.
                # Only the computational window may extend beyond the PCB.
                if (lo > np.array([x, y]) + 1e-12).any() or (hi < np.array([u, v]) - 1e-12).any():
                    raise ValueError("phase_window_truncates_domain")
                self.origin = tuple(lo)
            elif not np.allclose([*lo, *hi], domain.bounds, rtol=0, atol=1e-12):
                raise ValueError("phase_window_bounds_changed")
        self.area = self.step[0] * self.step[1] * 1e-6
        self.n = self.dims[0] * self.dims[1]
        self.layers = order
        self.total = self.n * len(order)
        if self.total > 2400000:
            raise ValueError("layered_heat_cell_budget")

    def planar(self, xy):
        loc = np.floor((np.asarray(xy) - self.frame) / self.step).astype(np.int64) - self.offset
        if np.any(loc < 0) or np.any(loc >= self.dims):
            raise ValueError("heat_site_outside_grid")
        ids = loc[..., 0] + self.dims[0] * loc[..., 1]
        if self.cuts is None:
            return ids
        return self.cuts.locate(np.asarray(ids).ravel(), np.asarray(xy).reshape(-1, 2)).reshape(
            ids.shape
        )

    def point(self, i):
        y, x = divmod(i % self.n, self.dims[0])
        return [
            self.origin[0] + (x + 0.5) * self.step[0],
            self.origin[1] + (y + 0.5) * self.step[1],
        ]

    def boxes(self, i, j):
        """Adjacent cells share identical vertices in the parent scanline frame."""
        x, y = self.frame
        dx, dy = self.step
        u, v = i + self.offset[0], j + self.offset[1]
        return sh.box(x + u * dx, y + v * dy, x + (u + 1) * dx, y + (v + 1) * dy)


def rim_cells(grid, h, mask):
    ring = h.bore.exterior
    points = sh.get_coordinates(
        sh.line_interpolate_point(ring, (np.arange(64) + 0.5) / 64, normalized=True)
    )
    # A flat drill edge exactly on a grid line has material on only one
    # side. Resolve the indexing tie with the exterior limit of the same
    # rim point. Leave the bore polygon, perimeter and contact list intact.
    lines = grid.frame + np.rint((points - grid.frame) / grid.step) * grid.step
    tol = 8 * np.finfo(float).eps * np.maximum(1, np.abs(points) + np.abs(grid.frame))
    tied = (np.abs(points - lines) <= tol).any(axis=1)
    if tied.any():
        p = points[tied]
        radial = p - sh.get_coordinates(h.bore.centroid)[0]
        length = np.linalg.norm(radial, axis=1)
        if (length <= 1e-9).any():
            raise ValueError("undefined_thermal_wall_direction:" + h.uuid)
        limit = radial * (1e-9 / length[:, None])
        if (
            not sh.contains_xy(h.bore, *(p - limit).T).all()
            or sh.intersects_xy(h.bore, *(p + limit).T).any()
        ):
            raise ValueError("unresolved_thermal_wall_side:" + h.uuid)
        points[tied] = p + limit
    projected = grid.planar(points)
    if not mask[projected].all():
        i = np.flatnonzero(~mask[projected])[0]
        raise ValueError(f"unresolved_thermal_wall:{h.uuid}:{points[i].tolist()}")
    cells, counts = np.unique(projected, return_counts=True)
    return cells, counts / counts.sum()


def contact(grid, shape, layer, active):
    """Exact pad overlap for an applied surface heat source."""
    x, y, r, t = shape.bounds
    x0, y0 = grid.origin
    dx, dy = grid.step
    nx, ny = grid.dims
    i, j = np.meshgrid(
        np.arange(max(0, math.floor((x - x0) / dx)), min(nx, math.ceil((r - x0) / dx))),
        np.arange(max(0, math.floor((y - y0) / dy)), min(ny, math.ceil((t - y0) / dy))),
    )
    cells = (j * nx + i).ravel()
    boxes = grid.boxes(i.ravel(), j.ravel())
    area = sh.area(sh.intersection(boxes, shape))
    used = area > 0
    cells, area = cells[used], area[used]
    if grid.cuts is not None:
        cells, area = grid.cuts.distribute(cells, area, shape)
    if not np.all(active[cells]) or not math.isclose(area.sum(), shape.area, rel_tol=1e-8):
        raise ValueError("thermal_contact_overlap_unresolved")
    return cells + grid.layers.index(layer) * grid.n, area / area.sum()


def assemble(model, foils, sources, size, rays, wall_um, log, *, window=None, clip_outline=False):
    from cec_thermal_cut_cells import CutCells, recover_unsampled
    from cec_thermal_planes import pierce

    layers = list(model["z"])
    grid = Grid(model["domain"], layers, size, window=window, clip_outline=clip_outline)
    nx, ny = grid.dims
    step = grid.step
    holes = model["holes"]
    if any(list(h.span) != layers for h in holes):
        raise ValueError("layered_heat_requires_through_drills")
    substrate, _ = pierce(model["domain"], holes, layers[0])

    def sample(shape):
        bounds = model["domain"].bounds if clip_outline else None
        ex, fx = strips(
            shape,
            grid.frame,
            step,
            grid.dims,
            rays,
            0,
            grid.offset,
            exterior=bounds[::2] if bounds else None,
        )
        ey, fy = strips(
            shape,
            grid.frame,
            step,
            grid.dims,
            rays,
            1,
            grid.offset,
            exterior=bounds[1::2] if bounds else None,
        )
        return ex.ravel(), ey.ravel(), ((fx + fy) * 0.5).ravel().clip(0, 1)

    sx, sy, coverage = sample(substrate)
    recovered, fragments = recover_unsampled(grid, substrate, coverage)
    active = coverage > 0
    cuts = grid.cuts = CutCells(grid, model["domain"], holes, active, sx, sy)
    if not cuts.assigned[recovered].all():
        raise ValueError("unproved_unsampled_thermal_host")
    retained = active & ~cuts.assigned
    errs = {}

    def check_area(name, g, f):
        if g.area == 0:
            return
        err = float(f.sum() * grid.area * 1e6 / g.area - 1)
        errs[name] = err
        if abs(err) > 0.02:
            raise ValueError(f"heat_area_disagreement:{name}:{err}")

    check_area("board", substrate, coverage)
    base = np.arange(grid.n)
    cu = np.array([model["oz"][name] * OZ_M for name in layers])
    dz = np.diff(list(model["z"].values()))
    widths = 0.5 * (np.r_[cu[0], dz] + np.r_[dz, cu[-1]])
    rows = []
    cols = []
    values = []

    def add(i, j, v):
        ok = v > 0
        rows.append(np.asarray(i[ok], dtype=np.int32))
        cols.append(np.asarray(j[ok], dtype=np.int32))
        values.append(v[ok])

    lateral_copper = np.zeros((len(layers), grid.n), dtype=bool)
    components = np.empty(lateral_copper.shape, dtype=np.int32)
    previous = None
    for index, name in enumerate(layers):
        ex, ey, frac = sample(foils[name])
        if len(recovered):
            frac[recovered] = sh.area(sh.intersection(foils[name], fragments)) / (grid.area * 1e6)
        check_area(name, foils[name], frac)
        planar = base + index * grid.n
        links = []
        for offset, back, face, aspect in [
            (1, sx, ex, step[1] / step[0]),
            (nx, sy, ey, step[0] / step[1]),
        ]:
            if (face > back + 1e-8).any():
                raise ValueError("unsupported_heat_face:" + name)
            g = (K_FR4 * widths[index] * back + (K_CU - K_FR4) * cu[index] * face) * aspect
            keep = retained & np.roll(retained, -offset)
            supported = (face > 0) & keep
            lateral_copper[index] |= supported | np.roll(supported, offset)
            src = np.flatnonzero(supported)
            links.append((src, src + offset))
            g *= keep
            add(planar, planar + offset, g)
        # Each foil separately. Do not let dielectric or barrel conduction
        # reconnect a sheet split by the transverse strip quadrature.
        i, j = (np.concatenate(group) for group in zip(*links))
        graph = sp.csr_matrix((np.ones(len(i), bool), (i, j)), shape=(grid.n, grid.n))
        _, components[index] = sp.csgraph.connected_components(graph, directed=False)
        components[index] += index * grid.n
        del graph, links, i, j
        if previous is not None:
            # Effective area for a half-foil applies the sampled copper fraction.
            gap = model["gaps"][layers[index - 1], name] * 1e-3

            def half_r(t, f):
                fill = np.clip(f / np.maximum(coverage, 1e-12), 0.0, 1.0)
                return 0.5 * t * (fill / K_CU + (1.0 - fill) / K_FR4)

            per_area = gap / K_FR4 + half_r(cu[index - 1], previous) + half_r(cu[index], frac)
            g = grid.area * coverage * active / per_area
            add(planar - grid.n, planar, cuts.aggregate(g))
        previous = frac
    rim = {}
    for h in holes:
        if len(h.contacts) < 2:
            continue
        cells, share = rim_cells(grid, h, retained)
        rim[h.uuid] = cells, share
        for a, b in zip(h.contacts, h.contacts[1:]):
            depth = model["z"][b] - model["z"][a]
            g = (K_CU - K_FR4) * (h.perimeter * 1e-3 * wall_um * 1e-6) / depth
            add(cells + layers.index(a) * grid.n, cells + layers.index(b) * grid.n, share * g)
    G = sp.csr_matrix(
        (np.concatenate(values), (np.concatenate(rows), np.concatenate(cols))),
        shape=(grid.total, grid.total),
    )
    G = G + G.T
    mask = np.tile(retained, len(layers))
    G = G[mask][:, mask]
    L = sp.diags(np.asarray(G.sum(axis=1)).ravel()) - G
    contacts = {
        ref: contact(grid, shape, layer, retained) for ref, (layer, shape) in sources.items()
    }
    log(
        "thermal",
        len(layers),
        grid.dims,
        int(mask.sum()),
        "active cells",
        "worst area error",
        max(map(abs, errs.values())),
    )
    return dict(
        grid=grid,
        lateral_copper=lateral_copper.ravel(),
        copper_components=components.ravel(),
        L=L,
        mask=mask,
        area=grid.area * cuts.aggregate(coverage),
        cut_cells=dict(
            **cuts.report(grid, coverage),
            recovered_columns=len(recovered),
            recovered_area_mm2=float(coverage[recovered].sum() * grid.area * 1e6),
            recovered_examples_mm=[grid.point(int(k)) for k in recovered[:6]],
        ),
        rim=rim,
        contacts=contacts,
        area_errors=errs,
    )


def spreading(H, mesh, planar, joule):
    """Witness missing in-plane heat paths on a connected, loaded sheet.

    A cell can have active substrate, foil area and positive Joule input
    but no copper conductance to any in-layer neighbour. A narrow diagonal
    can do this at every sampled origin. Check the actual retained operator.
    """
    grid = H["grid"]
    unsupported = ~H["lateral_copper"][planar] & (joule > 0)
    count = 0
    splits = []
    samples = []
    watts = []
    for sheet, start, end in mesh["sheet_ranges"]:
        sites = planar[start:end]
        missing = unsupported[start:end]
        # One isothermal host needs no lateral connection within this
        # sheet. Never join unrelated islands or borrow another layer.
        if not len(sites) or np.all(sites == sites[0]):
            continue
        # Even if every loaded cell has a neighbour, the thermal stencil
        # may represent a single electrical sheet as several disjoint runs.
        active = joule[start:end] > 0
        labels = H["copper_components"][sites[active]]
        if labels.size and labels.min() != labels.max():
            ids, first, inv = np.unique(labels, return_index=True, return_inverse=True)
            power = np.bincount(inv.ravel(), weights=joule[start:end][active])
            largest = np.argsort(-power, kind="stable")
            splits.append(
                dict(
                    sheet=sheet,
                    layer=grid.layers[int(sites[0]) // grid.n],
                    loaded_components=len(ids),
                    outside_largest_W=float(power[largest[1:]].sum()),
                    examples=[
                        dict(cell_mm=grid.point(int(k)), component_W=float(power[t]))
                        for t, k in zip(largest[:3], sites[active][first[largest[:3]]])
                    ],
                )
            )
        if not missing.any():
            continue
        cells, inv = np.unique(sites[missing], return_inverse=True)
        w = np.bincount(inv.ravel(), weights=joule[start:end][missing])
        count += len(cells)
        watts.append(float(w.sum()))
        for i in np.argsort(-w, kind="stable")[:8]:
            k = int(cells[i])
            samples.append(
                dict(
                    sheet=sheet,
                    layer=grid.layers[k // grid.n],
                    cell_mm=grid.point(k),
                    sheet_loss_W=float(w[i]),
                )
            )
    total = math.fsum(watts)
    split = math.fsum(row["outside_largest_W"] for row in splits)
    return dict(
        cells_by_sheet=count,
        unresolved_W=total,
        fraction_of_sheet_loss=total / float(joule.sum()) if total else 0.0,
        examples=sorted(samples, key=lambda x: -x["sheet_loss_W"])[:8],
        split_sheets=len(splits),
        outside_largest_W=split,
        split_examples=sorted(splits, key=lambda x: -x["outside_largest_W"])[:8],
        review=max(total, split) > 1e-12,
    )


def wall_projection(grid, rim, mesh):
    a, b, weights, links = [], [], [], []
    for i, row in enumerate(mesh["walls"]):
        cells, share = rim[row[-1]]
        a.extend(row[2] * grid.n + cells)
        b.extend(row[3] * grid.n + cells)
        weights.extend(share)
        links.extend([i] * len(cells))
    return np.asarray(a, int), np.asarray(b, int), np.asarray(weights), np.asarray(links, int)


def cooling_operator(H, h, top_fraction):
    if not (math.isfinite(h) and h > 0 and 0 <= top_fraction <= 1):
        raise ValueError("positive_combined_h_and_face_split_required")
    mask = H["mask"]
    grid = H["grid"]
    cooling = np.zeros(grid.total)
    cooling[: grid.n] = top_fraction * h * H["area"]
    cooling[-grid.n :] = (1 - top_fraction) * h * H["area"]
    return H["L"] + sp.diags(cooling[mask]), cooling


def solve_temperature(H, watts, h, top_fraction, pre=None, prev=None, backend="amg"):
    mask = H["mask"]
    grid = H["grid"]
    if np.any(watts[~mask] != 0):
        raise ValueError("unresolved_heat_deposition")
    A, cooling = cooling_operator(H, h, top_fraction)
    temp = np.zeros(grid.total)
    temp[mask], pre = solve_spd(
        A, watts[mask], start=prev[mask] if prev is not None else None, pre=pre, backend=backend
    )
    residual = float(np.linalg.norm(A @ temp[mask] - watts[mask]))
    balance = watts.sum() - cooling @ temp
    if (
        not np.isfinite(temp).all()
        or min(temp) < -1e-7
        or abs(balance) > 1e-6 * max(1.0, watts.sum())
        or residual > 1e-6 * max(1e-6, np.linalg.norm(watts))
    ):
        raise ValueError(f"heat_balance_error:{balance}:{residual}")
    exchange = temp * cooling
    energy = dict(
        thermal_input_W=float(watts.sum()),
        top_W=float(exchange[: grid.n].sum()),
        bottom_W=float(exchange[-grid.n :].sum()),
        residual_W=float(balance),
        l2_residual_W=residual,
    )
    return temp, energy, pre


def coupled(
    model,
    foils,
    sources,
    scenario,
    size,
    log,
    *,
    rays=16,
    scheme="area",
    top_fraction=0.5,
    max_iter=12,
    thermal_backend="amg",
    electrical_backend="auto",
    phase_check=False,
    refine=False,
    progress=None,
):
    import cec_thermal_fem as fem

    wall_um = scenario["t_plating_um"]
    H = assemble(model, foils, sources, size, rays, wall_um, log)
    g = H["grid"]
    amb = scenario["ambient"]
    loads = scenario.get("component_power", {})
    powered = np.zeros(g.total)
    for ref, watts in loads.items():
        cells, share = H["contacts"][ref]
        np.add.at(powered, cells, share * watts)
    temp = np.zeros(g.total)
    states = {}
    for name, amps in scenario["net_currents"].items():
        # More spatial resolution on compact switches and localized power feeds.
        area = sum(p.area for _, p, _, _ in model["sheets"][name])
        target = max(0.025, size * (0.125 if area < 100 else 0.5 if area < 5000 else 1.0))
        mesh = fem.build(model, name, target, log, keep_elements=refine)
        bc = fem.boundary(mesh, scenario["src_sink_override"][name], amps, scheme)
        planar = g.planar(mesh["x"]) + mesh["layer"].astype(int) * g.n
        if not H["mask"][planar].all():
            raise ValueError("sheet_loss_outside_thermal_domain:" + name)
        states[name] = (mesh, bc, planar, wall_projection(g, H["rim"], mesh), target)
    prior = None
    pre = None
    history = []
    losses = {}
    for iteration in range(max_iter):
        watts = powered.copy()
        nets = {}
        for name, (mesh, bc, idx, (a, b, share, links), target) in states.items():
            wall_temp = np.bincount(links, weights=share * (temp[a] + temp[b]) / 2)
            row, _, joule, wall, _ = fem.solve(
                mesh, bc, wall_um, amb + temp[idx], amb + wall_temp, backend=electrical_backend
            )
            row["target_edge_mm"] = target
            row["lateral_copper"] = spreading(H, mesh, idx, joule)
            if phase_check or refine:
                losses[name] = mesh, joule, wall
            nets[name] = row
            watts += np.bincount(idx, weights=joule, minlength=len(watts))
            for end in (a, b):
                np.add.at(watts, end, wall[links] * share * 0.5)
        copper = sum(r["total_W"] for r in nets.values())
        injected = copper + sum(loads.values())
        if not math.isclose(injected, watts.sum(), rel_tol=1e-9, abs_tol=1e-10):
            raise ValueError("joule_projection_mismatch")
        rise, energy, pre = solve_temperature(
            H, watts, scenario["h_eff"], top_fraction, pre, temp, thermal_backend
        )
        delta = float(abs(rise - temp).max())
        change = (
            max(abs(row["total_W"] / prior[k]["total_W"] - 1) for k, row in nets.items())
            if prior
            else None
        )
        history.append(
            dict(
                copper_W=copper,
                peak_K=float(rise.max()),
                update_K=delta,
                relative_loss_change=change,
            )
        )
        log(
            "iteration",
            iteration + 1,
            "rise",
            round(rise.max(), 6),
            "change",
            round(delta, 6),
            "copper W",
            round(copper, 6),
        )
        if progress:
            progress(history)
        temp = rise
        if delta <= 0.02 and change is not None and change <= 0.0005:
            break
        prior = nets
    else:
        raise ValueError("electrothermal_iteration_not_converged")
    peak = int(np.argmax(temp))
    full = temp.reshape((len(g.layers), g.dims[1], g.dims[0]))
    summary = dict(
        pitch_mm=size,
        spacing_mm=g.step,
        rays=rays,
        foil_area_errors=H["area_errors"],
        thermal_cut_cells=H["cut_cells"],
        usable=True,
        rise_K=float(temp.max()),
        peak_layer=g.layers[peak // g.n],
        peak_mm=g.point(peak),
        per_layer_rise_K={name: float(full[i].max()) for i, name in enumerate(g.layers)},
        iterations=history,
        energy=dict(**energy, copper_W=copper, component_W=sum(loads.values())),
        fields=nets,
        bank_potentials={n: r["bank_potentials"] for n, r in nets.items()},
        copper_W={n: r["total_W"] for n, r in nets.items()},
        terminal_span_mV={n: r["contact_support_span_mV"] for n, r in nets.items()},
        top_fraction=top_fraction,
        boundary=scheme,
        origin_mm=g.origin,
    )
    map_W = (watts - powered).reshape(len(g.layers), g.n).sum(axis=0)
    indices = np.flatnonzero(map_W > 0)
    x, y = np.divmod(indices, g.dims[0])[::-1]
    ix = np.floor((g.origin[0] + (x + 0.5) * g.step[0]) / 5).astype(int)
    iy = np.floor((g.origin[1] + (y + 0.5) * g.step[1]) / 5).astype(int)
    cols = int(np.ptp(ix)) + 1
    keys, inv = np.unique((iy - iy.min()) * cols + ix - ix.min(), return_inverse=True)
    sums = np.bincount(inv, weights=map_W[indices])
    summary.update(
        currents_A=scenario["net_currents"],
        component_W=sum(loads.values()),
        equivalent_drop_mV={
            net: row["total_W"] * 1000 / scenario["net_currents"][net] for net, row in nets.items()
        },
        copper_bins_W={
            f"{k % cols + ix.min()},{k // cols + iy.min()}": float(v) for k, v in zip(keys, sums)
        },
    )
    field = full.copy()
    field[~H["mask"].reshape(full.shape)] = np.nan
    if phase_check or refine:
        from cec_thermal_phase import review

        summary["phase_review"] = review(
            model, foils, sources, scenario, g, field, watts, losses, rays, top_fraction
        )
        log("peak phase review", summary["phase_review"]["findings"])
    if refine:
        from cec_thermal_refine import refine_peak

        summary["local_refinement"] = refine_peak(
            model, foils, sources, scenario, g, field, losses, top_fraction, log
        )
    return summary, field, watts.reshape(full.shape)
