"""Drilled laminate gap control volumes coupled to nonmatching fitted foil faces."""

import math
import numpy as np
import shapely as sh
from scipy import sparse as sp

from cec_thermal2d import K_FR4, OZ_M
from cec_thermal_cut_cells import CutCells
from cec_thermal_joints import _check
from cec_thermal_layered import Grid, strips
from cec_thermal_planes import pierce
from cec_thermal_volume import laplacian


def moments(p, lower, upper):
    """Integrate the three linear hat functions over triangle/rectangle pairs.

    Clip in reference coordinates. The determinant in that frame is a
    fraction of the original area, even for long, thin physical triangles.
    """
    count = len(p)
    vertices = np.zeros((count, 7, 3))
    vertices[:, :3] = np.eye(3)
    n = np.full(count, 3)
    index = np.arange(7)
    rows = np.arange(count)[:, None]
    for axis, bound, direction in ((0, lower, 1), (0, upper, -1), (1, lower, 1), (1, upper, -1)):
        dist = np.einsum("ijk,ik->ij", vertices, p[:, :, axis] - bound[:, axis, None]) * direction
        valid = index[None, :] < n[:, None]
        previous = np.where(index[None, :] == 0, n[:, None] - 1, index[None, :] - 1)
        d = dist[rows, previous]
        cross = valid & (((d < 0) & (dist > 0)) | ((d > 0) & (dist < 0)))
        inside = valid & (dist >= 0)
        size = np.cumsum(inside.astype(int) + cross, axis=1)
        n = size[:, -1]
        _check(n.max(initial=0) <= 7, "volume_clip_size")
        dest = np.zeros_like(vertices)
        i, j = np.nonzero(inside)
        dest[i, size[i, j] - 1] = vertices[i, j]
        i, j = np.nonzero(cross)
        v = vertices[i, previous[i, j]]
        t = d[i, j] / (d[i, j] - dist[i, j])
        dest[i, size[i, j] - 1 - inside[i, j]] = v + t[:, None] * (vertices[i, j] - v)
        vertices = dest
    a = vertices[:, :1]
    b, c = vertices[:, 1:-1], vertices[:, 2:]
    ab, ac = b - a, c - a
    fraction = ab[:, :, 1] * ac[:, :, 2] - ab[:, :, 2] * ac[:, :, 1]
    fraction[np.arange(2, 7) >= n[:, None]] = 0
    _check(fraction.min(initial=0) >= -1e-12, "volume_clip_orientation")
    return np.einsum("ij,ijk->ik", np.maximum(0, fraction) / 3, a + b + c)


def overlaps(g, p):
    """Yield cell, triangle and exact integrated area weights (mm²)."""
    a, b = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
    area = (a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]) / 2
    low = np.floor((p.min(axis=1) - g.origin) / g.step).astype(int).clip(0, np.array(g.dims) - 1)
    high = np.floor((p.max(axis=1) - g.origin) / g.step).astype(int).clip(0, np.array(g.dims) - 1)
    dims = high - low + 1
    count = dims[:, 0] * dims[:, 1]
    _check(count.sum() <= 16000000 and count.max(initial=0) <= 65536, "volume_overlap_budget")
    for start in range(0, len(p), 8192):
        take = slice(start, start + 8192)
        num = count[take]
        _check(num.sum() <= 180000, "volume_overlap_batch")
        k = np.repeat(np.arange(len(num)), num)
        tri = k + start
        offsets = np.arange(len(k)) - (num.cumsum() - num)[k]
        y, x = np.divmod(offsets, dims[tri, 0])
        ij = low[tri] + np.column_stack([x, y])
        ids = ij[:, 1] * g.dims[0] + ij[:, 0]
        w = np.full((len(k), 3), 1 / 3)
        m = num[k] > 1
        w[m] = moments(p[tri[m]], g.origin + ij[m] * g.step, g.origin + (ij[m] + 1) * g.step)
        _check(
            all(
                np.allclose(np.bincount(k, weights=column), 1 / 3, rtol=0, atol=2e-9)
                for column in w.T
            ),
            "volume_overlap_partition",
        )
        use = w.sum(axis=1) > 0
        ids, w, tri = ids[use], w[use], tri[use]
        if g.cuts.groups:
            hits = g.cuts.assigned[ids]
            xy = np.einsum("ij,ijk->ik", w[hits], p[tri[hits]]) / w[hits].sum(axis=1)[:, None]
            ids[hits] = g.cuts.locate(ids[hits], xy)
        yield ids, tri, w * area[tri, None]


def substrate(model, size):
    layers = list(model["z"])
    holes = model["holes"]
    _check(
        len(layers) >= 2 and all(list(h.span) == layers for h in holes),
        "volume_through_drills_required",
    )
    domain = model["domain"]
    g = Grid(domain, layers, size)
    # Use the same drilled cut-cell adjacency test, but integrate area
    # geometrically so that uncovered resin cannot become negative.
    material, _ = pierce(domain, holes, layers[0])
    sx, sy = [strips(material, g.frame, g.step, g.dims, 16, i)[0].ravel() for i in range(2)]
    area = np.zeros(g.n)
    sh.prepare(material)
    for first in range(0, g.n, 4096):
        cells = np.arange(first, min(g.n, first + 4096))
        j, i = np.divmod(cells, g.dims[0])
        boxes = g.boxes(i, j)
        full = sh.contains_properly(material, boxes)
        area[cells[full]] = g.area * 1e6
        partial = ~full & sh.intersects(material, boxes)
        if partial.any():
            area[cells[partial]] = sh.area(sh.intersection(material, boxes[partial]))
    _check(math.isclose(area.sum(), material.area, rel_tol=1e-9), "volume_substrate_area")
    active = area > 0
    g.cuts = CutCells(g, domain, holes, active, sx, sy)
    cells = np.flatnonzero(active & ~g.cuts.assigned)
    host = np.full(g.n, -1, dtype=np.int32)
    host[cells] = np.arange(len(cells))
    area = g.cuts.aggregate(area)[cells] * 1e-6
    edges = []
    for axis, step, faces in [(0, 1, sx), (1, g.dims[0], sy)]:
        i = np.flatnonzero(faces > 0)
        _check(np.all(host[i] >= 0) and np.all(host[i + step] >= 0), "volume_gap_support")
        edges.append((host[i], host[i + step], faces[i] * g.step[1 - axis] / g.step[axis]))
    return g, host, cells, area, edges


def assemble(model, solids, offsets, size, h, top, log, *, z_pitch=None, depth_factor=1):
    """Drilled finite volumes in each gap. Keep XY and depth controls independent."""
    layers = list(model["z"])
    gaps = np.array([model["gaps"][a, b] for a, b in zip(layers, layers[1:])]) * 1e-3
    cu = np.array([model["oz"][layer] * OZ_M for layer in layers])
    _check(
        np.isfinite(h)
        and h > 0
        and 0 <= top <= 1
        and gaps.min() > 0
        and np.allclose(
            np.diff(list(model["z"].values())), gaps + (cu[:-1] + cu[1:]) / 2, rtol=0, atol=1e-10
        ),
        "volume_stack_or_cooling",
    )
    grid, host, cells, area, edges = substrate(model, size)
    metal = sum(s.n for s in solids)
    # Bound the normal distance to the surface before attaching narrow
    # copper. A single cell through a thick gap forces all heat to travel
    # half the board thickness before it can spread sideways.
    dz_target = size if z_pitch is None else z_pitch
    _check(
        math.isfinite(dz_target) and dz_target > 0 and depth_factor in (1, 2),
        "volume_depth_resolution",
    )
    ratio = gaps * 1000 / dz_target
    _check(ratio.max() <= 256, "volume_depth_budget")
    counts = np.maximum(1, np.ceil(ratio - 1e-12).astype(int)) * depth_factor
    resin = len(cells) * int(counts.sum())
    _check(metal + resin <= 2400000, "volume_dielectric_node_budget")
    first = np.cumsum(counts) - counts
    last = first + counts - 1
    dz = gaps / counts
    grid.gap_sections = counts.tolist()
    grid.gap_depths_mm = (dz * 1000).tolist()
    grid.z_planes = [
        (k, model["z"][layers[k]] + cu[k] / 2 + (j + 0.5) * dz[k])
        for k, count in enumerate(counts)
        for j in range(count)
    ]
    series_reduction = 0.0
    cooling = np.zeros(metal + resin)
    missing = np.tile(area, (len(layers), 1))
    by_gap = metal + np.arange(resin, dtype=np.int32).reshape(-1, len(cells))
    links = []

    def connect(i, j, g):
        links.append((i.astype(np.int32, copy=False), j.astype(np.int32, copy=False), g))

    for i, (k, _) in enumerate(grid.z_planes):
        for x, y, v in edges:
            connect(by_gap[i, x], by_gap[i, y], K_FR4 * dz[k] * v)
        if i > first[k]:
            connect(by_gap[i - 1], by_gap[i], K_FR4 * area / dz[k])
    # Compress repeated vertex/host links before assembling the global matrix.
    for index, layer in enumerate(layers):
        rows = []
        for solid, offset in zip(solids, offsets, strict=True):
            for name, p, a, b in solid.surfaces:
                if layer != name:
                    continue
                rows.append((p, a + offset, b + offset))
        side_h = h * top if index == 0 else h * (1 - top)
        if rows:
            p, a, b = [np.concatenate(v) for v in zip(*rows)]
            cols, high, low, vals = [], [], [], []
            for ids, tri, w in overlaps(grid, p):
                c = host[ids]
                _check(np.all(c >= 0), "volume_dielectric_host:" + layer)
                cols.append(np.repeat(c, 3))
                high.append(a[tri].ravel())
                low.append(b[tri].ravel())
                vals.append(w.ravel() * 1e-6)
            ids = np.concatenate(cols)
            weights = np.concatenate(vals)
            missing[index] -= np.bincount(ids, weights=weights, minlength=len(area))
            _check(missing[index].min() >= -1e-14, "volume_foil_outside_substrate:" + layer)
            missing[index] = np.maximum(0, missing[index])
            for gap, face in ((index - 1, high), (index, low)):
                nodes = np.concatenate(face)
                if 0 <= gap < len(gaps):
                    contact = sp.csr_matrix(
                        (weights, (ids, nodes)), shape=(len(area), metal)
                    ).tocoo()
                    connect(
                        by_gap[first[gap] if gap == index else last[gap], contact.row],
                        contact.col,
                        contact.data * (2 * K_FR4 / dz[gap]),
                    )
                else:
                    np.add.at(cooling, nodes, weights * side_h)
        # Only the uncovered projected area crosses a resin-filled foil
        # level. No fictitious z link between unflashed copper layers.
        if index in (0, len(layers) - 1):
            surface = 0 if index == 0 else -1
            # Eliminate the free outer resin surface between the outer
            # control volume and the specified ambient film.
            distance = dz[surface] / 2 + cu[index]
            eff = side_h / (1 + side_h * distance / K_FR4)
            cooling[by_gap[surface]] += missing[index] * eff
            series_reduction += missing[index].sum() * (side_h - eff)
        else:
            distance = (dz[index - 1] + dz[index]) / 2 + cu[index]
            connect(
                by_gap[last[index - 1]], by_gap[first[index]], missing[index] * K_FR4 / distance
            )
    _check(
        math.isclose(cooling.sum() + series_reduction, h * area.sum(), rel_tol=1e-8),
        "volume_cooling_area",
    )
    i, j, v = [np.concatenate(group) for group in zip(*links)]
    L = laplacian(len(cooling), i, j, v)
    blocks = [s.L for s in solids] + [sp.csr_matrix((resin, resin))]
    A = L + sp.block_diag(blocks, format="csr") + sp.diags(cooling)
    A.eliminate_zeros()
    _check(
        sp.csgraph.connected_components(A, directed=False, return_labels=False) == 1,
        "volume_heat_island",
    )
    log("volume heat", len(cooling), "nodes", metal, "metal", A.nnz, "entries")
    return A, cooling, grid, cells
