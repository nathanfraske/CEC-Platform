"""Fitted copper volumes for steady electrothermal comparison.

Use linear triangles in each foil plane, lumped columns between the two
faces, and a periodic radial / arc-length / axial finite volume wall.
Geometric stiffness factors are in metres for both fields. Coordinates
for triangulation and reports are mm. No electrical edges cross resin.
"""

from collections import defaultdict
import math

import numpy as np
import shapely as sh
from scipy import sparse as sp

import cec_thermal_fem as fem
from cec_thermal2d import K_CU, OZ_M, ALPHA_CU, RHO_CU
from cec_thermal_joints import _check

MAX_BOARD_NODES = 1_850_000
MAX_BOARD_TRIANGLES = 1_200_000
MAX_WALL_NODES = 200_000
RADIUS_MM = 3.0


def _near(bounds, centers):
    a, b = np.reshape(bounds, (2, 2))
    return [c for c in centers if (np.maximum(a - c, c - b) <= RADIUS_MM).all()]


def _local(part, size, factor, centers):
    """Refine only copper inside a physical window; preserve every boundary."""
    near = _near(part.bounds, centers)
    if not near or factor == 1:
        return part, None
    fine = size / factor
    _check((2 * RADIUS_MM / fine + 2) ** 2 * len(near) < 500000, "volume_seed_budget")
    # Integer lattice in the board frame. Keep new points away from native
    # contours so that small offsets cannot spawn artificial needle elements.
    a, b = np.reshape(part.bounds, (2, 2))
    seeds = []
    for center in near:
        x, y = np.maximum(a, center - RADIUS_MM), np.minimum(b, center + RADIUS_MM)
        u, v = np.meshgrid(
            *(
                np.arange(math.ceil(low / fine), math.ceil(high / fine)) * fine
                for low, high in zip(x, y, strict=True)
            )
        )
        inside = sh.contains_xy(part, u, v)
        seeds.append(np.column_stack((u[inside], v[inside])))
    seeds = np.unique(np.vstack(seeds), axis=0)
    if len(seeds):
        # Query individual contour segments, not a polygon offset that
        # could erase a narrow feature.
        rings = sh.get_rings(part)
        pts, seq = sh.get_coordinates(rings, return_index=True)
        edges = np.stack([pts[:-1], pts[1:]], axis=1)[np.diff(seq) == 0]
        tree = sh.STRtree(sh.linestrings(edges))
        hit = tree.query(sh.points(seeds), predicate="dwithin", distance=0.12 * fine)[0]
        seeds = np.delete(seeds, np.unique(hit), axis=0)

    def subdivide(ring):
        pts = sh.get_coordinates(ring)
        a, b = pts[:-1], pts[1:]
        near_edge = np.zeros(len(a), bool)
        for c in near:
            near_edge |= np.all(
                (np.minimum(a, b) <= c + RADIUS_MM) & (np.maximum(a, b) >= c - RADIUS_MM), axis=1
            )
        n = np.maximum(
            1, np.ceil(np.linalg.norm(b - a, axis=1) / np.where(near_edge, fine, size)).astype(int)
        )
        i = np.repeat(np.arange(len(n)), n)
        t = (np.arange(len(i)) - (np.cumsum(n) - n)[i]) / n[i]
        return a[i] + (b - a)[i] * t[:, None]

    poly = sh.Polygon(subdivide(part.exterior), [subdivide(h) for h in part.interiors])
    _check(
        poly.is_valid and math.isclose(poly.area, part.area, rel_tol=1e-10, abs_tol=1e-13),
        "volume_contour_changed",
    )
    return poly, seeds


def _wall(hole, ports, z, thickness, pitch, factor, start):
    """Unwrap at nominal perimeter. Only welded, flashed rims share unknowns."""
    ports = sorted(ports, key=lambda x: x[0])
    _check(
        len({row[0] for row in ports}) == len(ports) and len(ports) == 2 * len(hole.contacts),
        "volume_wall_ports:" + hole.uuid,
    )
    bore = hole.bore.exterior
    levels = {}
    points = None
    for depth, xy, nodes in ports:
        order = np.argsort(sh.line_locate_point(bore, sh.points(xy)))
        # Canonicalize also when the first point falls on the seam.
        p = xy[order]
        seam = np.argmin(np.linalg.norm(p - bore.coords[0], axis=1))
        order = np.roll(order, -seam)
        if points is not None:
            _check(
                points.shape == xy.shape and np.allclose(points, xy[order], rtol=0, atol=1e-10),
                "volume_rim_registration:" + hole.uuid,
            )
        else:
            points = xy[order]
        levels[depth] = nodes[order]

    ds = np.linalg.norm(np.roll(points, -1, axis=0) - points, axis=1)
    _check(
        ds.min() > 0 and math.isclose(ds.sum(), bore.length, rel_tol=1e-9),
        "volume_rim_length:" + hole.uuid,
    )
    ds *= hole.perimeter * 1e-3 / ds.sum()
    circum = (ds + np.roll(ds, 1)) / 2
    # Include plating beyond the last flashed annulus. Intermediate
    # unflashed layers never acquire a port.
    ticks = sorted(set([*levels, *z]))
    nz = [max(1, math.ceil((b - a) * 1e3 * factor / pitch)) for a, b in zip(ticks, ticks[1:])]
    nr = 2 if factor >= 3 else 1
    _check((sum(nz) + 1) * (nr + 1) * len(ds) <= MAX_WALL_NODES, "volume_wall_budget")
    depths = np.array(
        [t for a, b, n in zip(ticks, ticks[1:], nz) for t in np.linspace(a, b, n, endpoint=False)]
        + [ticks[-1]]
    )
    dz = np.diff(depths)
    dz_half = (np.r_[0, dz] + np.r_[dz, 0]) / 2
    dr = thickness / nr
    radial = np.full(nr + 1, dr)
    radial[[0, -1]] *= 0.5
    idx = np.full((len(depths), nr + 1, len(ds)), -1, np.int32)
    for d, row in levels.items():
        idx[np.searchsorted(depths, d), 0] = row
    add = idx < 0
    idx[add] = start + np.arange(add.sum())
    _check(
        dz.min() > 0
        and thickness > 0
        and math.isclose(
            float(dz.sum() * circum.sum() * radial.sum()),
            (z[1] - z[0]) * hole.perimeter * 1e-3 * thickness,
            rel_tol=1e-10,
        ),
        "volume_wall_dimensions",
    )
    # Columns in z, radial bridges and periodic arc edges. The wall
    # thickness is measured about the nominal perimeter, including slots.
    axial = radial[None, :, None] * circum / dz[:, None, None]
    across = dz_half[:, None, None] * circum / dr
    around = dz_half[:, None, None] * radial[None, :, None] / ds
    links = [
        (idx[:-1], idx[1:], axial),
        (idx[:, :-1], idx[:, 1:], np.broadcast_to(across, idx[:, :-1].shape)),
        (idx, np.roll(idx, -1, axis=2), around),
    ]
    k, _, j = np.nonzero(add)
    xyz = np.column_stack([points[j], depths[k] * 1000])
    return xyz, links, depths


def laplacian(n, a, b, g):
    graph = sp.csr_matrix((g, (a, b)), shape=(n, n))
    graph = graph + graph.T
    return sp.diags(np.asarray(graph.sum(axis=1)).ravel()) - graph


class Metal:
    """One electrically connected net, or a collection of unpowered metal."""

    def __init__(self, model, net, parts, size, wall_um, factor, centers, remaining):
        self.net = net
        self.layers = list(model["z"])
        self.surfaces = []
        tiny = []
        self.terminals = {}
        self.taps = {}
        self.walls = []
        self.n = 0
        self.triangles = 0
        self.local_count = 0
        self.local_max_mm = 0.0
        centers = [np.array(c, float) for c in centers]
        xyzt, face, coefficient, zlinks = [], [], [], []
        ports = defaultdict(list)
        holes = {h.uuid: h for h in model["holes"]}
        lo, hi = self.layers[0], self.layers[-1]
        ends = (
            model["z"][lo] - model["oz"][lo] * OZ_M / 2,
            model["z"][hi] + model["oz"][hi] * OZ_M / 2,
        )
        _check(
            math.isfinite(wall_um)
            and 0 < wall_um <= 100
            and 0.025 <= size <= 2
            and factor in (1, 2, 3, 4),
            "volume_dimensions",
        )
        for j, (layer, part, rings, lands) in enumerate(parts):
            poly, seeds = _local(part, size, factor, centers)
            p, f, det, first, num, removed = fem.triangulate(poly, size, remaining[1], seeds=seeds)
            _check(not removed, "volume_conditioned_void")
            remaining[1] -= len(f)
            remaining[0] -= num * 2
            _check(remaining[0] >= 0, "volume_node_budget")
            self.triangles += len(f)
            xy = np.full((num, 2), np.nan)
            xy[f] = p
            _check(np.isfinite(xy).all(), "volume_unused_vertex")
            thick = model["oz"][layer] * OZ_M
            z = model["z"][layer]
            _check(thick > 0, "volume_foil_thickness")
            upper = np.arange(num, dtype=np.int32) + self.n
            self.n += 2 * num
            top = upper[f]
            self.surfaces.append((layer, p, top, top + num))
            tiny.extend([det < 2e-9] * 2)
            area = np.bincount(f.ravel(), weights=np.repeat(det / 6, 3)) * 1e-6
            zlinks.append((upper, upper + num, area / thick))
            edge = np.roll(p, -1, axis=1) - p
            lengths = np.linalg.norm(edge, axis=2).max(axis=1)
            if centers:
                loc = p.mean(axis=1)
                selected = np.logical_or.reduce(
                    [np.all(abs(loc - c) <= RADIUS_MM, axis=1) for c in centers]
                )
                self.local_count += int(selected.sum())
                self.local_max_mm = max(self.local_max_mm, float(lengths[selected].max(initial=0)))
            # Cotangent stiffness per triangle, integrated at both z faces.
            a, b = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
            coef = np.column_stack([(b * b).sum(axis=1), (a * a).sum(axis=1), -(a * b).sum(axis=1)])
            coef *= (thick / (4 * det))[:, None]
            for depth, ids in ((z - thick / 2, upper), (z + thick / 2, upper + num)):
                xyzt.append(np.column_stack([xy, np.full(num, depth * 1000)]))
                face.append(ids[f])
                coefficient.append(coef)
                for r, uid in rings.items():
                    region = slice(first[r], first[r + 1])
                    _check(layer in holes[uid].contacts, "volume_unflashed_port:" + uid)
                    ports[uid].append((depth, xy[region], ids[region]))
            for uid, land in lands.items():
                _check(layer in (lo, hi), "volume_internal_terminal")
                self.terminals[uid] = fem.land_load(p, det, top if layer == lo else top + num, land)
            for key, (uid, land) in model.get("probes", {}).get(net, {}).get(j, {}).items():
                _check(layer in (lo, hi), "volume_internal_probe")
                self.taps[key] = (
                    uid,
                    layer,
                    fem.land_load(p, det, top if layer == lo else top + num, land),
                )

        self.foil_nodes = self.n
        self.start_wall = sum(len(a) for a, b, g in zlinks)
        num_edges = self.start_wall
        for uid, rows in ports.items():
            h = holes[uid]
            scale = factor if _near(h.bore.bounds, centers) else 1
            xyz, links, depths = _wall(h, rows, ends, wall_um * 1e-6, size, scale, self.n)
            remaining[0] -= len(xyz)
            _check(remaining[0] >= 0, "volume_node_budget")
            xyzt.append(xyz)
            self.n += len(xyz)
            axial = links[0][0].shape
            stop = num_edges + sum(a.size for a, b, g in links)
            self.walls.append((uid, num_edges, stop, axial, depths))
            num_edges = stop
            zlinks.extend([(a.ravel(), b.ravel(), g.ravel()) for a, b, g in links])
        self.xyz = np.concatenate(xyzt)
        self.f = np.concatenate(face)
        self.coef = np.concatenate(coefficient)
        self.tiny = np.concatenate(tiny)
        self.i, self.j, self.g = (np.concatenate(group) for group in zip(*zlinks))
        self.edge = np.column_stack(
            [self.coef[:, 0] + self.coef[:, 2], self.coef[:, 1] + self.coef[:, 2], -self.coef[:, 2]]
        )
        self.start = np.r_[self.f[:, [0, 0, 1]].ravel(), self.i]
        self.stop = np.r_[self.f[:, [1, 2, 2]].ravel(), self.j]
        self.L = laplacian(self.n, self.start, self.stop, np.r_[self.edge.ravel(), self.g] * K_CU)
        if net is not None:
            _check(
                sp.csgraph.connected_components(self.L, directed=False, return_labels=False) == 1,
                "volume_disconnected:" + net,
            )

    def dc(self, T):
        """One electrical solve state. Its quadratic form also defines the deposited watts."""
        rho = RHO_CU * (1 + ALPHA_CU * (T - 20))
        _check(np.isfinite(rho).all() and np.all(rho > 0), "volume_resistivity")
        sheet = rho[self.f].mean(axis=1)
        column = self.g * 2 / (rho[self.i] + rho[self.j])
        A = laplacian(
            self.n, self.start, self.stop, np.r_[(self.edge / sheet[:, None]).ravel(), column]
        )

        def finish(v, bc, watts):
            rhs, banks = bc
            residual = float(np.linalg.norm(A @ v - rhs))
            u, w = (v[self.f[:, 1:]] - v[self.f[:, 0:1]]).T
            a, b, c = self.coef.T
            loss = (a * u * u + b * w * w + 2 * c * u * w) / sheet
            _check(loss.min() >= -1e-13, "volume_negative_loss")
            loss = np.maximum(0, loss)
            currents = column * (v[self.i] - v[self.j])
            heat = currents**2 / column
            total = float(loss.sum() + heat.sum())
            subgrid = float(loss[self.tiny].sum())
            _check(subgrid <= max(1e-4 * total, 1e-12), "volume_unresolved_subgrid_loss")
            work = float(rhs @ v)
            _check(
                residual <= 1e-6 * np.linalg.norm(rhs)
                and math.isclose(total, work, rel_tol=1e-6, abs_tol=1e-10),
                "volume_electrical_balance",
            )
            # Use the transpose of each resistivity average.
            watts += np.bincount(self.f.ravel(), weights=np.repeat(loss / 3, 3), minlength=self.n)
            for ids in (self.i, self.j):
                watts += np.bincount(ids, weights=heat / 2, minlength=self.n)
            potentials = {
                s: [dict(meta, mean_mV=float(v[i] @ weights * 1000)) for meta, i, weights in rows]
                for s, rows in banks.items()
            }
            taps = {}
            for key, (uid, layer, (i, weights)) in self.taps.items():
                mean = float(v[i] @ weights * 1000 / weights.sum())
                taps[key] = dict(
                    uuid=uid,
                    layer=layer,
                    basis="surface",
                    tap_minus_bank_mV={
                        s: [mean - r["mean_mV"] for r in rows] for s, rows in potentials.items()
                    },
                )
            spans = np.concatenate([i for i, _ in self.terminals.values()])
            walls = []
            for uid, j, k, shape, z in self.walls:
                axial = currents[j : j + math.prod(shape)].reshape(shape)
                sums = axial.sum(axis=(1, 2))
                m = int(np.argmax(abs(sums)))
                walls.append(
                    dict(
                        uuid=uid,
                        barrel_W=float(heat[j:k].sum()),
                        peak_axial_section_A=float(sums[m]),
                        section_z_mm=float((z[m] + z[m + 1]) * 500),
                        axial_steps=shape[0],
                        radial_steps=shape[1] - 1,
                        sectors=shape[2],
                    )
                )
            return dict(
                nodes=self.n,
                prisms=self.triangles,
                sheet_W=float(loss.sum() + heat[: self.start_wall].sum()),
                through_foil_W=float(heat[: self.start_wall].sum()),
                barrel_W=float(heat[self.start_wall :].sum()),
                barrels=walls,
                total_W=total,
                terminal_W=work,
                sub_1e_9_mm2_element_loss_W=subgrid,
                energy_error_W=work - total,
                kcl_residual_A=residual,
                contact_support_span_mV=float(np.ptp(v[spans]) * 1000),
                bank_potentials=potentials,
                open_circuit_taps=taps,
                point_density_qualified=False,
            )

        return A, finish
