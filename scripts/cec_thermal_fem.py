"""Boundary-fitted DC sheet finite elements with explicit barrel ports.

A linear triangle has a constant potential gradient. Land loads integrate its
three linear basis functions over the intersection with the *drilled* pad.
Planes are never stitched by projected overlap or shared net identity.
"""

import math
from collections import defaultdict
import numpy as np
import shapely as sh
from scipy import sparse as sp
from scipy.sparse import linalg as sla
from cec_thermal2d import ALPHA_CU, OZ_M, RHO_CU

MAX_TRIANGLES = 7000000


def triangulate(part, size, budget, *, seeds=None):
    import triangle as tri

    if not part.is_valid or part.geom_type != "Polygon" or part.area <= 0:
        raise ValueError("invalid_plane_component")
    if 2 * part.area / size**2 > budget or sh.get_num_coordinates(part) > budget + 2:
        raise ValueError("sheet_triangle_budget")
    rings = sh.get_rings(part)
    removed = 0.0
    if len(rings) > 1:
        # A long crack with sub-ulp opening may have no representable
        # interior point. Enlarge only such voids, never fill them in.
        holes = sh.polygons(rings[1:])
        tiny = sh.area(holes) < sh.length(holes) * 1e-7
        if np.any(tiny):
            holes[tiny] = sh.buffer(holes[tiny], 1e-5, quad_segs=3)
            trial = sh.Polygon(rings[0], [h.exterior for h in holes])
            if not trial.is_valid or not part.covers(trial):
                raise ValueError("unresolved_subgrid_void")
            removed = part.area - trial.area
            if removed < 0 or removed > 1e-5 * part.area:
                raise ValueError("void_conditioning_budget")
            part = trial
    rings = sh.get_rings(sh.segmentize(part, size))
    corners, idx = sh.get_coordinates(rings, return_index=True)
    start = np.r_[0, np.flatnonzero(np.diff(idx)) + 1]
    end = np.r_[start[1:], len(idx)]
    keep = np.ones(len(idx), bool)
    keep[end - 1] = False
    xy = corners[keep]
    first = start - np.arange(len(start))
    n = len(xy)
    dest = np.arange(n, dtype=np.int32) + 1
    dest[np.r_[first[1:], n] - 1] = first
    geom = dict(vertices=xy, segments=np.column_stack([np.arange(n, dtype=np.int32), dest]))
    if seeds is not None and len(seeds):
        if not sh.contains_xy(part, *seeds.T).all():
            raise ValueError("refinement_seed_outside_copper")
        geom["vertices"] = np.vstack([xy, seeds])
    if len(rings) > 1:
        inner = sh.polygons(rings[1:])
        seeds = sh.point_on_surface(inner)
        if not sh.contains(inner, seeds).all():
            raise ValueError("unproved_hole_seeds")
        geom["holes"] = sh.get_coordinates(seeds)
    # Preserve all input segments (including the complete perimeter of each
    # electrical port). Bound Steiner points even on very small edge features.
    extra = len(geom["vertices"]) - n
    room = max(0, (budget - n - 2 * len(rings)) // 2 - extra)
    if room == 0:
        raise ValueError("sheet_triangle_budget")
    result = tri.triangulate(geom, f"pQYYq12a{size * size / 2:.12f}S{room}")
    points, faces = result["vertices"], result["triangles"]
    if len(faces) > budget or len(points) >= n + extra + room:
        raise ValueError("sheet_triangle_budget")
    if not np.array_equal(points[:n], xy) or len(result["segments"]) != n:
        raise ValueError(
            f"boundary_vertices_changed:{part.bounds}:{n}:{len(result['segments'])}:{np.array_equal(points[:n], xy)}"
        )
    p = points[faces]
    left = p[:, 1] - p[:, 0]
    right = p[:, 2] - p[:, 0]
    det = left[:, 0] * right[:, 1] - left[:, 1] * right[:, 0]
    if np.any(det <= 0) or not math.isclose(
        float(det.sum()) / 2, part.area, rel_tol=1e-9, abs_tol=1e-12
    ):
        raise ValueError("mesh_area_or_orientation_mismatch")
    return p, faces, det, np.r_[first, n], len(points), removed


def land_load(p, det, faces, land):
    """Exact area and first moment for piecewise-linear shape functions."""
    x, y, r, t = land.bounds
    hits = np.flatnonzero(
        (p[:, :, 0].max(axis=1) >= x)
        & (p[:, :, 0].min(axis=1) <= r)
        & (p[:, :, 1].max(axis=1) >= y)
        & (p[:, :, 1].min(axis=1) <= t)
    )
    cuts = sh.intersection(sh.polygons(p[hits]), land)
    area = sh.area(cuts)
    use = area > 0
    area = area[use]
    if not len(area) or not math.isclose(area.sum(), land.area, rel_tol=1e-8, abs_tol=1e-14):
        raise ValueError("load_area_mismatch")
    ids = hits[use]
    a, b, c = p[ids].transpose(1, 0, 2)
    u = sh.get_coordinates(sh.centroid(cuts[use])) - a
    ab = b - a
    ac = c - a
    v = (u[:, 0] * ac[:, 1] - u[:, 1] * ac[:, 0]) / det[ids]
    w = (ab[:, 0] * u[:, 1] - ab[:, 1] * u[:, 0]) / det[ids]
    weights = np.column_stack([1 - v - w, v, w]) * area[:, None]
    if weights.min() < -1e-12:
        raise ValueError("load_moment_outside_element")
    return faces[ids].ravel(), weights.ravel()


def _wall_probe(ports, z, layer):
    """A floating land on one ring is equipotential with its barrel.

    Sample the already condensed constant-resistivity interval. Do not
    split it or change the axial loss projection just to measure a voltage.
    """
    if not ports:
        raise ValueError("unresolved_probe_barrel")
    names = sorted(ports, key=z.get)
    below = [n for n in names if z[n] <= z[layer]]
    above = [n for n in names if z[n] >= z[layer]]
    a = below[-1] if below else names[0]
    b = above[0] if above else names[-1]
    t = (z[layer] - z[a]) / (z[b] - z[a]) if a != b else 0.0
    return np.array([ports[a], ports[b]]), np.array([1 - t, t])


def build(model, net, size, log, *, keep_elements=False):
    if not math.isfinite(size) or not 0.025 <= size <= 5:
        raise ValueError("invalid_target_edge")
    z = model["z"]
    order = list(z)
    n = 0
    count = 0
    data = defaultdict(list)
    terminals = {}
    ports = defaultdict(dict)
    skipped = 0
    removals = []
    probes = {}
    on_wall = []
    sheet_ranges = []
    for j, (layer, part, rings, lands) in enumerate(model["sheets"][net]):
        taps = model.get("probes", {}).get(net, {}).get(j, {})
        if len(rings) == 1 and not lands:
            # A dangling sheet incident to only one equipotential wall ring
            # has identically zero DC current. The wall still spans that foil.
            skipped += 1
            for name, (uid, _) in taps.items():
                on_wall.append((name, uid, layer, next(iter(rings.values()))))
            continue
        p, f, det, first, num, removed = triangulate(part, size, MAX_TRIANGLES - count)
        if removed:
            removals.append(dict(layer=layer, removed_mm2=removed))
        node = np.arange(num, dtype=np.int32)
        for index, uid in rings.items():
            node[first[index] : first[index + 1]] = first[index]
        unique, inverse = np.unique(node, return_inverse=True)
        mapping = inverse.astype(np.int32) + n
        faces = mapping[f]
        if len(unique) < 2:
            raise ValueError("mesh_degenerate_sheet")
        for index, uid in rings.items():
            ports[uid][layer] = int(mapping[first[index]])
        for uid, land in lands.items():
            terminals[uid] = land_load(p, det, faces, land)
        for name, (uid, land) in taps.items():
            probes[name] = uid, layer, "land", land_load(p, det, faces, land)
        n += len(unique)
        sheet_ranges.append((j, count, count + len(f)))
        count += len(f)
        # Cotangent form. Store local quadratic coefficients separately
        # to recover positive element energy and Joule heating after solve.
        b = p[:, 1] - p[:, 0]
        c = p[:, 2] - p[:, 0]
        ab = (c * c).sum(axis=1) / (2 * det)
        ac = (b * b).sum(axis=1) / (2 * det)
        bc = -(b * c).sum(axis=1) / (2 * det)
        data["coef"].append(np.column_stack([ab, ac, bc]))
        data["area"].append(det * 0.5)
        data["faces"].append(faces)
        data["x"].append(p.mean(axis=1))
        if keep_elements:
            # The electrical ring nodes are equipotential. Keep real XY corners
            # before condensation for thermal area transfer on the finest pitch.
            data["elements"].append(p)
        data["layer"].append(np.full(len(p), order.index(layer), np.int16))
        if len(f) > 100000:
            log(net, layer, "triangles", len(f), "nodes", n)
    walls = []
    for h in model["holes"]:
        if h.uuid not in ports:
            continue
        seq = sorted(ports[h.uuid], key=z.get)
        for a, b in zip(seq, seq[1:]):
            walls.append(
                (
                    ports[h.uuid][a],
                    ports[h.uuid][b],
                    order.index(a),
                    order.index(b),
                    (z[b] - z[a]) / (h.perimeter * 1e-3),
                    *h.xy,
                    h.uuid,
                )
            )
    for name, uid, layer, bore in on_wall:
        probes[name] = uid, layer, "single_ring", _wall_probe(ports[bore], z, layer)
    if not count or not terminals:
        raise ValueError("empty_sheet_mesh")
    log(net, "triangles", count, "nodes", n, "barrel intervals", len(walls))
    mesh = {k: np.concatenate(v) for k, v in data.items()}
    mesh.update(
        sheet_ranges=sheet_ranges,
        terminals=terminals,
        probes=probes,
        removals=removals,
        walls=walls,
        n=n,
        skipped=skipped,
        foil_m=np.array([model["oz"][k] * OZ_M for k in order]),
        layers=order,
    )
    return mesh


def boundary(mesh, overrides, amps, scheme="area"):
    if scheme not in ("area", "equal_pad"):
        raise ValueError("unsupported_source_model")
    rhs = np.zeros(mesh["n"])
    banks = defaultdict(list)
    used = set()
    for side, sign in (("src", 1.0), ("sink", -1.0)):
        total = 0.0
        for row in overrides[side + "_branches_A"]:
            ids = sorted(row["pad_uuids"])
            current = row["amps"]
            if (
                not ids
                or not math.isfinite(current)
                or current <= 0
                or used.intersection(ids)
                or len(set(ids)) != len(ids)
            ):
                raise ValueError("invalid_or_overlapping_contact_bank")
            used.update(ids)
            total += current
            terms = [mesh["terminals"][uid] for uid in ids]
            index = np.concatenate([x for x, y in terms])
            w = np.concatenate([y if scheme == "area" else y / y.sum() for x, y in terms])
            if not np.isfinite(w).all() or w.sum() <= 0:
                raise ValueError("missing_current_area")
            w = w / w.sum()
            np.add.at(rhs, index, sign * current * w)
            banks[side].append((dict(refs=row["refs"], pad_uuids=ids, amps=current), index, w))
        if not math.isclose(total, amps, rel_tol=1e-10):
            raise ValueError("branch_current_mismatch")
    if used != set(mesh["terminals"]):
        raise ValueError("missing_current_terminal")
    return rhs, banks


def matrix(mesh, scale, wall_g):
    f = mesh["faces"]
    a, b, c = mesh["coef"].T
    edge = np.column_stack([a + c, b + c, -c]) * scale[:, None]
    rows = f[:, [0, 0, 1]].ravel()
    cols = f[:, [1, 2, 2]].ravel()
    vals = edge.ravel()
    if len(wall_g):
        rows = np.r_[rows, np.array([w[0] for w in mesh["walls"]], np.int32)]
        cols = np.r_[cols, np.array([w[1] for w in mesh["walls"]], np.int32)]
        vals = np.r_[vals, wall_g]
    g = sp.csr_matrix((vals, (rows, cols)), shape=(mesh["n"],) * 2)
    g = g + g.T
    g = g - sp.diags(g.diagonal())
    g.eliminate_zeros()
    if sp.csgraph.connected_components(g, directed=False, return_labels=False) != 1:
        raise ValueError("disconnected_fem_conductor")
    return sp.diags(np.asarray(g.sum(axis=1)).ravel()) - g


def solve_spd(A, b, *, start=None, rtol=1e-9, backend="auto", pre=None):
    if backend == "direct" or (backend == "auto" and len(b) < 50000):
        v = sla.spsolve(A, b)
    else:
        if backend != "amg":
            import cvxopt as cv
            from cvxopt import cholmod

            lower = sp.tril(A, format="coo")
            mat = cv.spmatrix(
                lower.data, lower.row.astype(np.int64), lower.col.astype(np.int64), A.shape
            )
            factor = cholmod.symbolic(mat)
            cholmod.numeric(mat, factor)

            def apply(x):
                v = cv.matrix(x)
                cholmod.solve(factor, v)
                return np.asarray(v).ravel().copy()

            return apply(b), None
        if pre is None:
            import pyamg

            hierarchy = pyamg.ruge_stuben_solver(A, max_coarse=200, keep=False)
            pre = hierarchy.aspreconditioner()
        import inspect

        tol = "rtol" if "rtol" in inspect.signature(sla.cg).parameters else "tol"
        v, code = sla.cg(A, b, x0=start, atol=0, M=pre, maxiter=350, **{tol: rtol})
        if code:
            raise ValueError(f"field_iteration_did_not_converge:{code}")
    if not np.isfinite(v).all():
        raise ValueError("nonfinite_field")
    return v, pre


def system(mesh, wall_um, temp, wall_temp):
    """The same physical DC operator for prescribed and shared interface currents."""
    if not math.isfinite(wall_um) or not 0 < wall_um <= 100:
        raise ValueError("invalid_plated_wall")
    t = mesh["foil_m"][mesh["layer"]]
    rho = RHO_CU * (1 + ALPHA_CU * (temp - 20.0))
    ratio = np.asarray([w[4] for w in mesh["walls"]])
    wr = RHO_CU * (1 + ALPHA_CU * (wall_temp - 20.0)) * ratio / (wall_um * 1e-6)
    if np.any(rho <= 0) or np.any(wr <= 0):
        raise ValueError("invalid_resistivity")
    return matrix(mesh, t / rho, 1 / wr), rho, wr


def solve(mesh, bc, wall_um, temp, wall_temp, *, previous=None, pre=None, backend="auto"):
    rhs, _ = bc
    A, rho, wr = system(mesh, wall_um, temp, wall_temp)
    ref = int(np.flatnonzero(rhs < 0)[0])
    keep = np.arange(len(rhs)) != ref
    v = np.zeros(len(rhs))
    v[keep], pre = solve_spd(
        A[keep][:, keep].tocsr(),
        rhs[keep],
        start=previous[keep] if previous is not None else None,
        backend=backend,
        pre=pre,
    )
    return account(mesh, bc, A, rho, wr, v, pre)


def account(mesh, bc, A, rho, wr, v, pre=None):
    """Recover losses using the actual currents delivered to these electrodes."""
    rhs, banks = bc
    f = mesh["faces"]
    t = mesh["foil_m"][mesh["layer"]]
    residual = float(np.linalg.norm(A @ v - rhs))
    delta = v[f[:, 1:]] - v[f[:, 0:1]]
    a, b, c = mesh["coef"].T
    u, w = delta.T
    heat = (u * u * a + w * w * b + 2 * c * u * w) * t / rho
    if heat.min() < -1e-13:
        raise ValueError("negative_element_loss")
    heat = np.maximum(heat, 0)
    barrel_A = np.asarray([(v[p] - v[q]) for p, q, *_ in mesh["walls"]]) / wr
    wall = barrel_A**2 * wr
    loss = float(heat.sum() + wall.sum())
    power = float(rhs @ v)
    if residual > 1e-6 * np.linalg.norm(rhs) or not math.isclose(
        loss, power, rel_tol=1e-6, abs_tol=1e-10
    ):
        raise ValueError(f"electrical_balance_error:{residual}:{power}:{loss}")
    potentials = {
        side: [dict(meta, mean_mV=float((v[i] @ weights) * 1e3)) for meta, i, weights in rows]
        for side, rows in banks.items()
    }
    pad_mv = {
        uid: float(v[i] @ weights * 1e3 / weights.sum())
        for uid, (i, weights) in mesh["terminals"].items()
    }
    taps = {}
    for name, (uid, layer, basis, (i, weights)) in mesh.get("probes", {}).items():
        local = float(v[i] @ weights * 1e3 / weights.sum())
        taps[name] = dict(
            uuid=uid,
            layer=layer,
            basis=basis,
            tap_minus_bank_mV={
                side: [local - bank["mean_mV"] for bank in rows]
                for side, rows in potentials.items()
            },
        )
    # Pointwise currents at sharp corners or microscopic elements are
    # mesh dependent. Report energy and area over fixed physical regions.
    tiny = mesh["area"] < 1e-9
    if float(heat[tiny].sum()) > max(1e-4 * loss, 1e-12):
        raise ValueError("unresolved_subgrid_element_loss")
    x, y = np.floor(mesh["x"]).astype(np.int64).T
    nx, ny = int(np.ptp(x)) + 1, int(np.ptp(y)) + 1
    key = (mesh["layer"].astype(np.int64) * ny + (y - y.min())) * nx + (x - x.min())
    regions, inv = np.unique(key, return_inverse=True)
    totals = np.bincount(inv, weights=heat)
    peak = int(np.argmax(totals))
    index = regions[peak]
    hot = dict(
        origin_mm=[int(x.min() + index % nx), int(y.min() + (index // nx) % ny)],
        layer=mesh["layers"][index // (nx * ny)],
        W=float(totals[peak]),
        area_mm2=float(mesh["area"][inv == peak].sum()),
        basis="1 mm bins by element centroid, sheet losses only",
    )
    heavy = np.argsort(abs(barrel_A))[::-1][:10]
    audit = dict(
        conditioned_voids=mesh["removals"],
        nodes=mesh["n"],
        contact_support_span_mV=float(
            np.ptp(v[np.concatenate([i for i, _ in mesh["terminals"].values()])]) * 1e3
        ),
        triangles=len(f),
        area_mm2=float(mesh["area"].sum()),
        unloaded_single_ring_sheets=mesh["skipped"],
        barrel_intervals=len(wr),
        sheet_W=float(heat.sum()),
        barrel_W=float(wall.sum()),
        total_W=loss,
        terminal_W=power,
        energy_error_W=power - loss,
        kcl_residual_A=residual,
        highest_loss_bin=hot,
        sub_1e_9_mm2_element_loss_W=float(heat[tiny].sum()),
        point_density_qualified=False,
        largest_barrel_currents=[
            dict(
                uuid=mesh["walls"][i][-1],
                amps=float(barrel_A[i]),
                from_layer=mesh["layers"][mesh["walls"][i][2]],
                to_layer=mesh["layers"][mesh["walls"][i][3]],
                at_mm=mesh["walls"][i][5:7],
            )
            for i in heavy
        ],
        bank_potentials=potentials,
        open_circuit_taps=taps,
        pad_mean_mV=pad_mv,
    )
    return audit, v, heat, wall, pre
